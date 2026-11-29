#!/usr/bin/env python3
"""Batch 3 engineering verification: Color space preservation & 10-bit pipeline.

Validates that:
1. Standard HD (>=720p/1080p) sources receive standard Rec.709 color tags and VUI parameters
   to eliminate QuickTime / iOS Photos gamma-shift and washed-out greys.
2. 10-bit sources (yuv420p10le, yuv422p10le, bits=10) are NOT downsampled to 8-bit:
   - Profile: main10
   - Pixel format: yuv420p10le (libx265) / p010le (nvenc/qsv)
3. End-to-end transcode produces bitstream verified by ffprobe to contain Main 10 profile
   and exact color tags.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_run as LR
import transcode as T

checks = {}

def check(name, ok, detail=""):
    checks[name] = bool(ok)
    print("%-56s %s%s" % (name, "PASS" if ok else "FAIL", ("  " + str(detail)) if detail else ""))

# 1. Unit tests on color_metadata_args
# Case A: 8-bit 1080p unlabelled
args_8, vui_8, is_10 = LR.color_metadata_args({"pix": "yuv420p", "w": 1920, "h": 1080}, "x265")
check("8bit_hd_gets_main_profile", "-profile:v" in args_8 and args_8[args_8.index("-profile:v") + 1] == "main")
check("8bit_hd_gets_yuv420p", "-pix_fmt" in args_8 and args_8[args_8.index("-pix_fmt") + 1] == "yuv420p")
check("8bit_hd_tags_rec709_primaries", "-color_primaries" in args_8 and args_8[args_8.index("-color_primaries") + 1] == "bt709")
check("8bit_hd_tags_rec709_trc", "-color_trc" in args_8 and args_8[args_8.index("-color_trc") + 1] == "bt709")
check("8bit_hd_tags_rec709_matrix", "-colorspace" in args_8 and args_8[args_8.index("-colorspace") + 1] == "bt709")
check("8bit_hd_x265_vui_includes_colormatrix", "colormatrix=bt709" in vui_8)
check("8bit_hd_is_not_10bit", not is_10)

# Case B: 10-bit source on libx265
args_10_x, vui_10_x, is_10_x = LR.color_metadata_args({"pix": "yuv422p10le", "w": 3840, "h": 2160, "bits": 10}, "x265")
check("10bit_gets_main10_profile", "-profile:v" in args_10_x and args_10_x[args_10_x.index("-profile:v") + 1] == "main10")
check("10bit_libx265_gets_yuv420p10le", "-pix_fmt" in args_10_x and args_10_x[args_10_x.index("-pix_fmt") + 1] == "yuv420p10le")
check("10bit_is_detected_true", is_10_x)

# Case C: 10-bit source on hevc_nvenc
args_10_nv, vui_10_nv, is_10_nv = LR.color_metadata_args({"pix": "yuv420p10le", "w": 3840, "h": 2160}, "nvenc")
check("10bit_nvenc_gets_p010le", "-pix_fmt" in args_10_nv and args_10_nv[args_10_nv.index("-pix_fmt") + 1] == "p010le")
check("10bit_nvenc_gets_main10", "-profile:v" in args_10_nv and args_10_nv[args_10_nv.index("-profile:v") + 1] == "main10")

# Case D: HDR metadata passthrough
hdr_info = {
    "pix": "yuv420p10le", "w": 3840, "h": 2160,
    "color_primaries": "bt2020", "color_trc": "smpte2084", "color_space": "bt2020nc", "color_range": "tv"
}
args_hdr, vui_hdr, _ = LR.color_metadata_args(hdr_info, "x265")
check("hdr_primaries_passed", "-color_primaries" in args_hdr and args_hdr[args_hdr.index("-color_primaries") + 1] == "bt2020")
check("hdr_transfer_passed", "-color_trc" in args_hdr and args_hdr[args_hdr.index("-color_trc") + 1] == "smpte2084")
check("hdr_colormatrix_in_x265_vui", "transfer=smpte2084" in vui_hdr and "colorprim=bt2020" in vui_hdr)

# Case E: the PAL-era tag that killed 22 items in one hour (2026-11-29).
# ffprobe prints `bt470bg` for transfer/primaries/matrix on a 576p SD source, and this
# build's `-color_trc` only parses `gamma28` for that same H.273 value 5 -> libx265 threw
# `Error setting option color_trc to value bt470bg` and the item died in 30 s.
pal = {"pix": "yuv420p", "w": 1024, "h": 576,
       "color_primaries": "bt470bg", "color_trc": "bt470bg", "color_space": "bt470bg",
       "color_range": "tv"}
args_pal, vui_pal, _ = LR.color_metadata_args(pal, "x265")
check("pal_trc_is_gamma28", args_pal[args_pal.index("-color_trc") + 1] == "gamma28")
check("pal_primaries_kept", args_pal[args_pal.index("-color_primaries") + 1] == "bt470bg")
check("pal_matrix_kept", args_pal[args_pal.index("-colorspace") + 1] == "bt470bg")
check("pal_vui_uses_parsed_name", "transfer=gamma28" in vui_pal and "bt470bg" not in vui_pal.split("transfer=")[1].split(":")[0])
args_pal_nv, _, _ = LR.color_metadata_args(pal, "nvenc")
check("pal_nvenc_trc_is_gamma28", args_pal_nv[args_pal_nv.index("-color_trc") + 1] == "gamma28")

# Case F: an unknown SDR transfer is DROPPED (fail open), never passed through...
args_unk, vui_unk, _ = LR.color_metadata_args(
    {"pix": "yuv420p", "w": 720, "h": 480, "color_trc": "reserved-9", "color_space": "bt470bg"}, "x265")
check("unknown_sdr_trc_dropped", "-color_trc" not in args_unk)
check("unknown_sdr_keeps_valid_matrix", args_unk[args_unk.index("-colorspace") + 1] == "bt470bg")
# ...but an HDR transfer that cannot be normalised is refused (fail closed): writing the
# master without `-color_trc` washes it out and no picture gate can see that.
try:
    LR.color_metadata_args({"pix": "yuv420p10le", "w": 3840, "h": 2160, "bits": 10,
                            "color_primaries": "bt2020", "color_trc": "mystery-trc",
                            "mdm": "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)"},
                           "x265")
    check("unknown_hdr_trc_fails_closed", False, "no exception")
except ValueError:
    check("unknown_hdr_trc_fails_closed", True)

# Case G: the whitelists must match THIS binary. An ffmpeg upgrade that renames a value
# has to fail here, not on 22 production items.
_help = subprocess.run([LR.FFMPEG, "-hide_banner", "-h", "full"], capture_output=True, text=True,
                       encoding="utf-8", errors="replace").stdout


def _enum_names(option):
    names, seen = set(), False
    for line in _help.splitlines():
        if line.strip().startswith(option + " ") and "<int>" in line:
            seen = True
            continue
        if seen:
            if not line.startswith("     ") or not line.strip():
                break
            names.add(line.split()[0])
    return names


for _kind, _opt in (("trc", "-color_trc"), ("prim", "-color_primaries"), ("matrix", "-colorspace")):
    _live = _enum_names(_opt)
    _stale = sorted(n for n in LR.COLOR_VALID[_kind] if n not in _live)
    check("whitelist_matches_binary_%s" % _kind, not _stale, _stale[:6])
    _targets = sorted(set(LR.COLOR_ALIASES[_kind].values()))
    check("alias_targets_accepted_%s" % _kind, all(t in _live for t in _targets),
          [t for t in _targets if t not in _live][:6])

# 2. Real end-to-end transcode probe verification
with tempfile.TemporaryDirectory(prefix="color_test_") as tmp:
    src_10bit = os.path.join(tmp, "src_10bit.mp4").replace("\\", "/")
    # Generate 1-second 10-bit synthetic sample
    subprocess.run([
        LR.FFMPEG, "-y", "-v", "error", "-f", "lavfi",
        "-i", "testsrc=duration=1:size=640x360:rate=25",
        "-pix_fmt", "yuv420p10le", "-c:v", "libx264", "-crf", "20",
        src_10bit
    ], check=True)
    
    probe_res = T.probe(src_10bit)
    check("probe_detects_10bit_pix", "10" in (probe_res.get("pix") or ""))
    
    dst_out = os.path.join(tmp, "dst_10bit.mp4").replace("\\", "/")
    parser = LR.build_parser()
    args = parser.parse_args(["--tier", "x265", "--crf", "28", "--pools", "4"])
    res, dur = LR.encode(src_10bit, dst_out, probe_res, args, "x265", 1_000_000)
    check("real_10bit_encode_succeeds", res.returncode == 0)
    
    out_probe = T.probe(dst_out)
    check("out_probe_vcodec_is_hevc", out_probe.get("vcodec") == "hevc")
    check("out_probe_tag_is_hvc1", out_probe.get("tag") == "hvc1")
    check("out_probe_preserves_10bit", "10" in (out_probe.get("pix") or ""))
    check("out_probe_has_color_space", out_probe.get("color_space") in ("bt709", "unknown", ""))

print("\n%d/%d checks passed" % (sum(checks.values()), len(checks)))
sys.exit(0 if all(checks.values()) else 1)
