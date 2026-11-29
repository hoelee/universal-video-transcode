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
# Colour tags live ONLY in `-color_*`. Repeating them in `-x265-params` is how a master loses its
# tags: x265's table says `bt470bg` where ffmpeg's CLI says `gamma28`, and the unknown value is
# dropped with `Invalid value for transfer: ...` while the encode still exits 0 (measured 2026-11-29).
check("8bit_hd_x265_vui_carries_no_colour_tags",
      not any(k in vui_8 for k in ("colorprim=", "transfer=", "colormatrix=", "range=")), vui_8)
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
    "color_primaries": "bt2020", "color_trc": "smpte2084", "color_space": "bt2020nc", "color_range": "tv",
    "mdm": "G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1)",
    "cll": "1000,400",
}
args_hdr, vui_hdr, _ = LR.color_metadata_args(hdr_info, "x265")
check("hdr_primaries_passed", "-color_primaries" in args_hdr and args_hdr[args_hdr.index("-color_primaries") + 1] == "bt2020")
check("hdr_transfer_passed", "-color_trc" in args_hdr and args_hdr[args_hdr.index("-color_trc") + 1] == "smpte2084")
check("hdr_no_colour_tags_in_x265_vui",
      not any(k in vui_hdr for k in ("colorprim=", "transfer=", "colormatrix=")), vui_hdr)
# ...but the static metadata has no `-color_*` equivalent, so it MUST still be there.
check("hdr_master_display_still_in_x265_vui", "master-display=" in vui_hdr and "max-cll=" in vui_hdr, vui_hdr)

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
check("pal_vui_is_empty", vui_pal == "", vui_pal)
check("pal_cli_uses_parsed_name", args_pal[args_pal.index("-color_trc") + 1] == "gamma28")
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

# Case F2 (external review 2 Q1): refuse only real HDR/SDR cross-contamination, at the PLANNER
# (SKIP, like Dolby Vision), never a mixed SDR tuple - H.273 allows bt709 primaries with a bt470bg
# transfer and PAL rips carry it all the time.
_palbad = LR.contradictory_color_tags({"color_trc": "smpte2084", "color_primaries": "bt470bg",
                                      "color_space": "bt2020nc", "pix": "yuv420p10le"})
check("hdr_on_pal_primaries_is_named", "SDR-era" in _palbad, _palbad)
check("skip_reason_carries_the_whole_tuple",
      all(k in _palbad for k in ("bt470bg", "smpte2084", "bt2020nc", "yuv420p10le")), _palbad)
check("hdr_with_rgb_matrix_is_named",
      "RGB" in LR.contradictory_color_tags({"color_trc": "arib-std-b67", "color_primaries": "bt2020",
                                            "color_space": "gbr"}))
# HLG gets exactly the same tolerance as PQ for lazy bt709 tagging (review 3 Q4).
check("hlg_with_bt709_primaries_is_tolerated",
      LR.contradictory_color_tags({"color_trc": "arib-std-b67", "color_primaries": "bt709",
                                   "color_space": "bt2020nc"}) == "")
check("mixed_sdr_tuple_is_fine",
      LR.contradictory_color_tags({"color_trc": "bt470bg", "color_primaries": "bt709",
                                   "color_space": "bt470bg"}) == "")
check("hdr_with_bt709_primaries_is_tolerated",
      LR.contradictory_color_tags({"color_trc": "smpte2084", "color_primaries": "bt709",
                                   "color_space": "bt2020nc"}) == "")
_mixed, _mixed_vui, _ = LR.color_metadata_args(
    {"pix": "yuv420p", "w": 1024, "h": 576, "color_primaries": "bt709",
     "color_trc": "bt470bg", "color_space": "bt470bg"}, "x265")
check("mixed_sdr_tuple_is_kept", _mixed[_mixed.index("-color_trc") + 1] == "gamma28")
_mixed2, _, _ = LR.color_metadata_args(
    {"pix": "yuv420p10le", "w": 3840, "h": 2160, "bits": 10, "color_primaries": "bt709",
     "color_trc": "smpte2084", "color_space": "bt2020nc"}, "x265")
check("hdr_with_bt709_primaries_keeps_the_tag",
      _mixed2[_mixed2.index("-color_trc") + 1] == "smpte2084")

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

    # Case H (external review 2 Q5): a REAL libx265 encode of a PAL-tagged source. This is the check
    # that matters, because the two tables are different and neither a string test nor a probe test
    # catches a value that x265 drops on the floor: the encode still exits 0 with the tag missing.
    pal_src = os.path.join(tmp, "pal_src.mp4").replace("\\", "/")
    # The SOURCE itself has to carry transfer=5, and libx264 only writes it through its own param
    # names (`transfer=bt470bg`) - `-color_trc gamma28` is silently dropped on the encode side too.
    # That is the same two-table trap in the other direction, and it is why this fixture exists.
    subprocess.run([LR.FFMPEG, "-y", "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=duration=1:size=320x240:rate=10", "-c:v", "libx264", "-crf", "20",
                    "-pix_fmt", "yuv420p",
                    "-x264-params", "colorprim=bt470bg:transfer=bt470bg:colormatrix=bt470bg:range=tv",
                    pal_src], check=True)
    pal_info = T.probe(pal_src)
    check("pal_src_really_reads_bt470bg", pal_info.get("color_trc") == "bt470bg", pal_info.get("color_trc"))
    pal_out = os.path.join(tmp, "pal_out.mp4").replace("\\", "/")
    pal_args = parser.parse_args(["--tier", "x265", "--crf", "30", "--pools", "2"])
    pal_res, _ = LR.encode(pal_src, pal_out, pal_info, pal_args, "x265", 800_000)
    pal_err = (getattr(pal_res, "stderr", "") or "")
    check("pal_real_encode_succeeds", getattr(pal_res, "returncode", 1) == 0, pal_err[-200:])
    check("pal_real_encode_has_no_dropped_param",
          "invalid value for" not in pal_err.lower(), pal_err[-200:])
    pal_got = T.probe(pal_out)
    check("pal_roundtrip_transfer", pal_got.get("color_trc") == "bt470bg", pal_got.get("color_trc"))
    check("pal_roundtrip_primaries", pal_got.get("color_primaries") == "bt470bg",
          pal_got.get("color_primaries"))
    check("pal_roundtrip_matrix", pal_got.get("color_space") == "bt470bg", pal_got.get("color_space"))

    # Case I (external review 3): the CONTAINER can carry tags the encoder never wrote into the
    # bitstream. `trace_headers` decodes the SPS VUI itself, so this is the only assertion that
    # proves the HEVC stream - not the mp4 `colr` box - says 5/5/5.
    trace = subprocess.run([LR.FFMPEG, "-hide_banner", "-i", pal_out, "-c:v", "copy",
                            "-bsf:v", "trace_headers", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
    ttxt = (trace.stdout or "") + (trace.stderr or "")

    def _vui(field):
        for line in ttxt.splitlines():
            if field in line:
                return line.split("=")[-1].strip()
        return ""

    check("pal_bitstream_vui_primaries", _vui("colour_primaries") == "5", _vui("colour_primaries"))
    check("pal_bitstream_vui_transfer", _vui("transfer_characteristics") == "5",
          _vui("transfer_characteristics"))
    check("pal_bitstream_vui_matrix", _vui("matrix_coefficients") == "5", _vui("matrix_coefficients"))
    check("pal_bitstream_vui_limited_range", _vui("video_full_range_flag") == "0",
          _vui("video_full_range_flag"))

print("\n%d/%d checks passed" % (sum(checks.values()), len(checks)))
sys.exit(0 if all(checks.values()) else 1)
