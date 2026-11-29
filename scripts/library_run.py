#!/usr/bin/env python3
"""Library re-encode driver: same look, SMALLER file, playable on iPad + Android.

Policy (see references/hevc-conversion-policy.md):
  * classify each source by `bpp` and pick the cheapest tier that keeps the quality:
      lean  (bpp < 0.025) -> `-c:v copy`            video bit-identical, nothing to gain
      mid   (0.025-0.040) -> hevc_nvenc cq 30       ~6.4x realtime
      fat   (> 0.040)     -> libx265 crf 24         ~3x realtime, 9-16% more efficient
  * `-maxrate` = 1.0x the source's **video** bitrate (never the file's total) and a
    post-encode assertion that the output video bitrate did not exceed it
  * quality pinned to a measured number: per-frame SSIM of a sampled window vs the source
  * audio: copy when already AAC, else AAC at the SOURCE's own bitrate (never a fixed 256k)
  * `-fps_mode cfr` + `-pix_fmt yuv420p` + `-tag:v hvc1` on every re-encode

Per file, in order:
  1. copy the source OFF the network share to LOCAL staging (never encode over SMB/WebDAV)
  2. encode locally (tier above)
  3. structural gate + full decode pass + SSIM-vs-source + size assertion, all on the LOCAL output
  4. copy the verified output to the share as <name>.new.mp4
  5. read it back with the WINDOWS CACHE BYPASSED (FILE_FLAG_NO_BUFFERING) and compare SHA-256 with
     the local file, then really DECODE its last seconds (a truncated upload passes every metadata
     and sampled-hash check: `+faststart` puts the index at the head)
  6. ONLY then two-phase-commit it: the original is moved into the same-volume quarantine
     `<dir>/.transcode_trash/<date>/` (never deleted), the new file is published, and any failure
     puts the original straight back
A file that fails at any step leaves the original untouched and is retried next run.
"""
import argparse
import csv
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import transcode as T  # noqa: E402
import tracks as TR  # noqa: E402  (audio/subtitle/attachment carry-over)

FFMPEG = T.FFMPEG
FFPROBE = T.FFPROBE
# A console-less parent (the queues run the engines under pythonw.exe) makes every console-subsystem
# child - ffmpeg, ffprobe - allocate a NEW console and SHOW it: measured 2026-10-11, one visible
# Windows Terminal window per spawned child while two encodes ran. CREATE_NO_WINDOW suppresses that
# (0 on POSIX, where the flag does not exist).
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# The cores THIS run may use for its heavy children (0 = do not restrict). Set from --affinity-mask.
CHILD_MASK = 0


def pin_child(pid):
    """Restrict a freshly spawned child to CHILD_MASK. MUST be called after every spawn.

    Windows does NOT carry an affinity mask across CreateProcess: the child starts with the full
    system mask, unlike Linux where sched_setaffinity IS inherited. The engine's own pinning
    therefore only ever covered itself - measured 2026-10-12, the engine sat at 0xF0F0 while all
    three of its ffmpeg children ran at 0x3FFFFFF (all 26 CPUs): every per-task core selection was
    cosmetic for the encoder, and the gate decodes (SSIM/VMAF) competed with all three encodes.
    Verified by reading ProcessorAffinity back off the child, not by trusting this call's return.
    """
    m = CHILD_MASK
    if not m:
        return False
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.restype = ctypes.c_void_p
        k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        k32.SetProcessAffinityMask.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenProcess(0x0200 | 0x0400, 0, int(pid))   # SET_INFORMATION | QUERY_INFORMATION
        if not h:
            return False                                    # child already gone - nothing to pin
        try:
            return bool(k32.SetProcessAffinityMask(h, ctypes.c_size_t(m)))
        finally:
            k32.CloseHandle(h)
    except Exception:                                               # noqa: BLE001
        return False


def run_pinned(cmd, timeout=None, **kw):
    """subprocess.run() with the child pinned to CHILD_MASK (see pin_child)."""
    kw.setdefault("creationflags", NOWIN)
    # `capture_output` is a subprocess.run() convenience Popen does not accept - expand it here,
    # otherwise every caller that passes it dies with
    # "Popen.__init__() got an unexpected keyword argument 'capture_output'" (measured: all three
    # lanes failed every item within a second of this wrapper being introduced).
    if kw.pop("capture_output", False):
        kw.setdefault("stdout", subprocess.PIPE)
        kw.setdefault("stderr", subprocess.PIPE)
    p = subprocess.Popen(cmd, **kw)
    pin_child(p.pid)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        raise subprocess.TimeoutExpired(cmd, timeout, output=out, stderr=err)
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
ROOT = r"Z:\Class\樊登读书\樊登读书会（每周更新）"
# The work root: ledger.jsonl + gate_policy.json + the per-tier locks + (by default) the scratch dir.
# `--work-dir` re-points ALL of it BEFORE a run starts (see _apply_work_dir below). The constant here
# is the compiled-in DEFAULT, kept so a hand-run engine writes exactly where it always did: an
# existing ledger and an existing gate_policy.json - the only record of what is parked and accepted -
# must never be silently swapped for an empty directory. The control plane passes --work-dir
# explicitly (Batch 3a), which is what makes `settings.work_root` authoritative instead of a number
# the two repositories had to keep in sync.
WORK = r"C:\AI\transcode-run"
STAGE = os.path.join(WORK, "stage")
LEDGER = os.path.join(WORK, "ledger.jsonl")
LOCKF = os.path.join(WORK, "run.lock")
# The tier lock's NAME PATTERN, in one place: `main()` builds the file from it and `capabilities()`
# reports it, so a change here cannot leave the control plane describing a lock nobody writes.
LOCK_TEMPLATE = "run-%s.lock"


def _apply_work_dir(path):
    """Re-point WORK and everything derived from it. Called from main() AFTER argparse.

    Rebound as module globals so every existing call site keeps working unchanged; the ledger, the
    locks and the policy file are all read through those names at call time, never captured at
    import time.
    """
    global WORK, STAGE, LEDGER, LOCKF, POLICY
    WORK = os.path.abspath(path)
    STAGE = os.path.join(WORK, "stage")
    LEDGER = os.path.join(WORK, "ledger.jsonl")
    LOCKF = os.path.join(WORK, "run.lock")
    POLICY = os.path.join(WORK, "gate_policy.json")
VIDEO_EXT = {".mkv", ".mp4", ".mov", ".avi", ".webm", ".flv", ".ts", ".m4v", ".wmv",
             ".mpg", ".mpeg", ".m2ts", ".3gp", ".ogv", ".vob", ".rmvb", ".rm", ".divx"}
DECODE_CHECK = True
TAIL_GATE = True        # 安装前的尾部实包解码；`--no-tail-gate` 是紧急刹车，不是常规开关

# ---- policy (all numbers measured; see references/hevc-conversion-policy.md §10) ----------
CQ_NVENC = 31            # measured: min SSIM 0.989-0.994 at 43-74% of the source video bitrate
CRF_X265 = 26            # measured: min SSIM 0.988-0.993 at 34-67% -- 10-22% smaller than NVENC
                         # at matched SSIM. crf24 = the conservative option (min 0.990-0.994, 43-84%)
NVENC_PRESET = "p7"        # owner default (2026-10-12): the GPU ASIC has spare time, and each step
# up this ladder buys size at the same CQ. Overridable per run with --nvenc-preset; the control
# plane passes its own setting, so this constant is only the fallback for a hand-run engine.
X265_PRESET = "medium"     # ... and the CPU is the contended resource here (three workers run side
# by side), so the x265 default stays `medium`; --x265-preset / the dashboard can move it.
X265_POOLS = 10          # E-cores only (affinity 0x3FF0000)
E_CORE_MASK = 0x3FF0000

# ---- Intel QSV (Batch 4b-1): the PATH exists, the QUALITY NUMBER does not -----------------------
# `hevc_qsv` is a THIRD, independent encoder: its speed dial is `-preset`, an INTEGER 0-7 (read out of
# this build's own `-h encoder=hevc_qsv`), and it has no `-crf` at all - quality goes through
# `-global_quality`, whose scale is NOT x265's crf and NOT nvenc's cq. So this backend gets its own two
# knobs and its own tier (hence its own `run-qsv.lock`: "one <vendor> job at a time" is a HARDWARE rule
# and two different ASICs must not share one lock).
#
# ⚠ Both knobs ship with NO DEFAULT, on purpose. Every gear in this repo was chosen from measurements
# on real hardware, and there is no Intel iGPU on this machine (the self-test reports `no-device`), so
# any number written here would be invented. A run that asks for the tier without both values REFUSES
# with a readable reason instead of encoding at a made-up quality; Batch 4b-2 fills them in on a
# machine that has the hardware.
QSV_PRESET_ENUM = {"veryfast": 7, "faster": 6, "fast": 5, "medium": 4, "slow": 3, "slower": 2,
                   "veryslow": 1}   # name -> this build's integer, so all three tiers accept the SAME
                                    # word in jobs.yaml and the ENGINE does the translation
QSV_PIX_FMT = "nv12"     # `hevc_qsv`'s supported pixel formats start at nv12 - `yuv420p` is not in the
                         # list, and copying x265's `-pix_fmt yuv420p` fails or silently goes software

SSIM_TARGET = 0.985      # per-frame floor vs the source window (480x270 comparison)
SSIM_WINDOW = 60         # seconds sampled for the SSIM gate
BAD_FRAME_SSIM = 0.85    # a frame this far below the source is 'bad' for the share test
MAX_BAD_SHARE = 0.01     # ... and more than this share of them means a systematic defect, not fades
FLAT_LUMA_STD = 3.0      # a source frame flatter than this: SSIM on it means nothing
ALIGN_FINE = 6           # fine offset search STEP: 1 frame, over +-ALIGN_FINE frames. A cfr
                         # duplicate (inserted wherever the encoder dropped a frame) displaces the
                         # whole window by EXACTLY one frame - measured 2026-10-11 on two installed
                         # outputs: 1499/1500 and 1495/1500 frames needed off=-1, which a step-10
                         # sweep cannot see (it cost 1.5-1.7 mean points and refused 14 healthy
                         # encodes in 9.6 h).
ALIGN_PERFRAME = 2       # last resort: score every frame against the best of its +-N neighbours
                         # (the TubeSync engine's CONTENT_SHIFT discriminator), for a window whose
                         # displacement varies instead of being one constant shift.


def _flat_frames(raw_path, n, w=480, h=270, thresh=FLAT_LUMA_STD):
    """Indices of near-flat source frames (fades, black, plain titles) in a raw YUV window.

    SSIM collapses on such frames - two nearly black frames score ~0.25 while their neighbours
    score 0.998 - so a minimum taken over every frame condemns perfectly good encodes (measured on
    this library: the file that failed had 5 of 1500 frames below 0.85, all isolated, at a 0.98
    mean, while the genuine decoder-defect files had 44 of 1499).
    """
    import numpy as np
    fsz = w * h * 3 // 2
    flat = set()
    with open(raw_path, "rb") as f:
        for i in range(n):
            luma = f.read(w * h)
            if len(luma) < w * h:
                break
            if float(np.frombuffer(luma, dtype=np.uint8).std()) < thresh:
                flat.add(i)
            f.seek(fsz - w * h, 1)
    return flat


SIZE_CEIL = 1.0          # output video bitrate must not exceed the source's
CAP_BOUND_SHARE = 0.97   # an encode that spent >= 97% of the ceiling is no longer gear-limited:
                         # below the ceiling a lower CRF buys bits, AT it the encoder is throwing
                         # bits away, so the quality ladder stops being a ladder (owner 2026-10-25)
# THE FLOOR: a verified encode that saves less than this share of the CONTAINER is not worth
# replacing the original for. The ceiling above answers "did it grow?"; this answers "was it worth
# it?" - and until 2026-11-27 only the first question was asked. Measured on five real clips (drone
# 4K, night 4K, an already-delivered 1080p): the savings were 0.9 / 3.1 / 7.7 / 32.1 / 43.7%, and
# the three under 8% were published anyway - 203 s of CPU and 68.5 MB of read to produce 67.9 MB.
# 10.0 is the product promise in one sentence («if it is not at least 10% smaller on disk, your
# original stays where it is»), not an information-theory constant: 5% would still swap the 7.7%
# case, 15% would throw away real 10-14% wins on multi-terabyte archives. Container bytes, NOT
# `growth` (video bitrate), because that is the number the dashboard, the certificate and Explorer
# all show - an audio-heavy carry-over can shrink the video 20% and the container 7%.
# `copy`/remux is exempt at the call sites: it changes the container, not the picture, and its
# ratio is ~100% by construction.
MIN_SAVING_PCT = 10.0
assert 0.0 <= MIN_SAVING_PCT < 100.0, "MIN_SAVING_PCT is a percentage, not a ratio"

QUALITY_STEPS = 2        # on a quality-gate failure, retry with the quality raised this many
                         # steps (cq -2 / crf -2) before giving up; the retry only fires on a
                         # file the cheaper setting could not carry
SSIM_MEAN_MIN = 0.995    # the window-mean bar for a normal encode (owner decision 2026-10-11).
# Measured basis: the aligned means of healthy encodes on this library land at 0.9960-0.9978 (the
# canary plus two x265 items); the pre-fix distribution had 41% of items below 0.995, which is
# pessimistic - the old index pairing depressed every mean by 1.5-1.7 points.
SSIM_MEAN_MIN_REDO = 0.990   # ... and for a RE-DO of a file that already plays everywhere
                         # (HEVC hvc1 + AAC). Owner decision 2026-10-08: measured on this library,
                         # 11 of a pass's attempts died on a mean of 0.9655-0.9795 while files with
                         # WORSE frame minima (0.33-0.90) passed - the bar was splitting a
                         # continuum, not separating defects (0718 马斯克原理 failed with 0.00% of
                         # frames below 0.85 and min 0.887). A re-do's only job is to reclaim the
                         # old settings' bloat, so it must not be stranded with the bigger file for
                         # ever; 0.990 still rejects the genuine stragglers (0.9655, 0.9739).
SSIM_MEAN_MIN_FALLBACK = 0.990   # the SECOND tier, for an item the owner has released from the first
                         # (the accept list): the frame-share test stays the verdict that catches a
                         # defect, but the mean is now enforced here instead of being ignored
                         # entirely. This IS the owner's ladder from 2026-10-11 - a bar of 0.995 for
                         # a normal encode and 0.990 once an item has been released - rather than a
                         # hidden retry counter: after "park after 2 failed rounds" an item stops and
                         # waits for that explicit decision.
VMAF_OBSERVE = True      # compute VMAF inside the gate and PRINT it - never gate on it (owner
                         # decision 2026-10-11). The evidence base is two items (aligned mean 95.85 /
                         # 96.00, min 93.76 / 94.10 against a proposed 95/93: ~zero margin), so this
                         # runs observe-only and accumulates the distribution the bar can be picked
                         # from. See docs/QUALITY-POLICY-PLAN.md 2.4.


def log(*a):
    print(time.strftime("%H:%M:%S") + " " + " ".join(str(x) for x in a), flush=True)


def disp(p):
    """Path for logs/ledger: relative to the library when possible.

    A single-file run can point anywhere (measured: os.path.relpath raises ValueError when the file
    is on D: and the library on Z:), so fall back to the absolute path.
    """
    try:
        return os.path.relpath(p, ROOT)
    except ValueError:
        return p


# ---- owner gate policy (2026-10-10) -----------------------------------------------------------
# Two settings, both owner decisions, kept OUT of the code so they can be changed without touching
# the pipeline:
#
#  * accept  - items for which the FRAME-SHARE test is the verdict and the mean bar is only a
#              warning. The bar was splitting a continuum rather than separating defects: on
#              2026-10-10 eight items failed by 0.2-1.7 thousandths of mean while keeping
#              0.20-0.93 % of frames below the floor, and only one of them (0912 洞见, 1.33 %)
#              actually tripped the frame-share test that is documented as the real defect test.
#              An item that fails the frame-share test is refused even when listed here.
#  * park    - {item: failed quality ROUNDS}. A round is an initial attempt plus its quality+2
#              retry. At PARK_AFTER rounds the item is skipped instead of re-encoded: without this
#              the same eight items burned ~3.3 GPU-hours every pass, forever, and never converted.
POLICY = os.path.join(WORK, "gate_policy.json")
PARK_AFTER = 2

# A leftover in the stage dir older than this was left by a run that died (pause, reboot, the stall
# watchdog, a crash): reclaim it. Measured 2026-10-12: 6 x 291 MB SSIM windows + 123 gate logs had
# piled up, and the work drive got full enough that the guards refused every new item.
STAGE_MAX_AGE_H = float(os.environ.get("RT_STAGE_MAX_AGE_H", "6"))


def purge_item_artifacts(tag, workdir=None):
    """Delete THIS item's gate artefacts (window raws, per-offset pairs, VMAF pairs, stats logs).

    Names carry the item tag (the stage hash) or this process's pid, so a lane running at the same
    time - it shares the stage dir - can never match. Called from process()'s finally, so a clean
    item leaves nothing behind even before the supervisor's janitor looks.
    """
    workdir = workdir or STAGE
    keys = (tag, str(os.getpid()))
    removed = 0
    try:
        names = os.listdir(workdir)
    except OSError:
        return 0
    for name in names:
        if not name.startswith(("ssim_", "pair_", "vmaf_")):
            continue
        if not any(k and k in name for k in keys):
            continue
        try:
            os.remove(os.path.join(workdir, name))
            removed += 1
        except OSError:
            pass
    return removed


def sweep_stage(workdir=None, max_age_h=None):
    """Reclaim stage files left by runs that died. Never touches a tag that is encoding right now.

    A live item is recognised by ITS OWN progress file (`<tag>_out.mp4.err`, rewritten every 0.5 s by
    ffmpeg and removed when the encode ends), so an in-flight tag is skipped wholesale.
    """
    workdir = workdir or STAGE
    max_age_h = STAGE_MAX_AGE_H if max_age_h is None else max_age_h
    if not os.path.isdir(workdir):
        return {"files": 0, "bytes": 0}
    now = time.time()
    cutoff = now - max_age_h * 3600
    try:
        entries = os.listdir(workdir)
    except OSError:
        return {"files": 0, "bytes": 0}
    live_tags = set()
    for name in entries:
        if name.endswith(".err"):
            try:
                if now - os.path.getmtime(os.path.join(workdir, name)) < max_age_h * 3600:
                    live_tags.add(name.split("_")[0])
            except OSError:
                pass
    files = size = 0
    for name in entries:
        p = os.path.join(workdir, name)
        try:
            st = os.stat(p)
        except OSError:
            continue
        if not os.path.isfile(p):
            continue
        if not (name.startswith(("ssim_", "pair_", "vmaf_")) or "_src." in name or "_out." in name):
            continue
        if st.st_mtime >= cutoff or any(t and t in name for t in live_tags):
            continue
        try:
            os.remove(p)
            files += 1
            size += st.st_size
        except OSError:
            pass
    return {"files": files, "bytes": size}


def load_policy():
    """{"accept": set(disp keys), "park": {disp key: failed rounds}} - missing file means neither."""
    try:
        with open(POLICY, encoding="utf-8") as fh:
            d = json.load(fh)
        return {"accept": set(d.get("accept") or []), "park": dict(d.get("park") or {})}
    except (OSError, ValueError):
        return {"accept": set(), "park": {}}


def save_policy(p):
    """Persist ONLY the counters this process bumped, merged into the file as it is on disk now.

    Measured 2026-10-11: save_policy used to write its whole in-memory snapshot, so an edit made while
    an engine was running - a `park` entry deleted to release an item for a lower-crf retry, or an
    `accept` entry added - was silently reverted by the next failure of any OTHER item. The released
    item was then SKIPped as parked although the owner had just released it. Read-modify-write: the
    on-disk file keeps winning for every key we are not deliberately updating.
    """
    try:
        disk = load_policy()
        park = disk["park"]
        for k, v in POLICY_DIRTY.items():
            park[k] = v
        POLICY_CACHE["accept"], POLICY_CACHE["park"] = disk["accept"], park
        with open(POLICY, "w", encoding="utf-8") as fh:
            json.dump({"accept": sorted(disk["accept"]), "park": park}, fh,
                      ensure_ascii=False, indent=1)
    except OSError as e:
        log("   ! could not save %s: %s" % (POLICY, e))


POLICY_CACHE = load_policy()
POLICY_DIRTY = {}      # disp key -> rounds, ONLY for counters this process incremented


def probe(p, tries=3):
    """T.probe with retries: this share times a probe out (measured: 120 s for a 30 MB read), and
    one hiccup must not fail an item that is otherwise fine. The per-item try/except in the main
    loop would have turned a hiccup into a FAIL, leaving the file unconverted."""
    last = None
    for a in range(1, tries + 1):
        try:
            v = T.probe(p)
            if v:
                return v
            last = "no streams"
        except Exception as e:
            last = e
        log("   ! probe attempt %d/%d failed (%s) - retrying" % (a, tries, last))
        time.sleep(5 * a)
    raise IOError("could not probe %s after %d attempts: %s" % (p, tries, last))


def run(cmd, timeout=86400, **kw):
    kw.setdefault("creationflags", NOWIN)      # never a visible console per call
    return run_pinned(cmd, timeout=timeout, capture_output=True, text=True,
                      encoding="utf-8", errors="replace", **kw)


STALL_S = 900   # an encode with no output growth for this long is wedged, not slow
# ... and the SSIM window decodes get a longer one: the trim filter writes nothing until the window
# starts, so decoding the file's first half is legitimate silence (see ssim_vs_source).
GATE_STALL_S = 3600


def run_watched(cmd, watch, stall_s=STALL_S, timeout=86400):
    """run() with a STALL WATCHDOG on the file the command writes.

    Measured: a hevc_nvenc encode sat FROZEN for 1.5 hours with its output unchanged - the user had
    updated the NVIDIA driver while it was running, which wedges in-flight GPU work without any
    error. A multi-day unattended run must recover from that by itself: no output growth for
    `stall_s` -> kill the command and report a failure the normal retry path can pick up.

    NB the child's stderr goes to a FILE, never a pipe. ffmpeg with `-stats` writes a line every
    0.5 s, which fills a 64 KB pipe within minutes; a blocked ffmpeg stops writing its output, so
    the watchdog then kills a perfectly healthy encode (measured: ~270 kills in one night, almost no
    work done, while the encoder sat idle in write() on stderr).
    """
    errf = watch + ".err"
    err = ""
    with open(errf, "wb") as ferr:
        p = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=ferr, creationflags=NOWIN)
        pin_child(p.pid)          # the encoder itself: Windows children do not inherit the mask
        last, last_t, t0 = -1, time.time(), time.time()
        while p.poll() is None:
            time.sleep(30)
            if time.time() - t0 > timeout:
                p.kill()
                p.wait()
                err = "timeout after %d s" % timeout
                break
            try:
                sz = os.path.getsize(watch) if os.path.exists(watch) else 0
            except OSError:
                sz = last
            if sz != last:
                last, last_t = sz, time.time()
            elif time.time() - last_t > stall_s:
                p.kill()
                p.wait()
                log("   !! STALL: no output growth for %d s - killed the wedged encode" % stall_s)
                err = "killed: wedged (no growth for %ds)" % stall_s
                break
    try:
        with open(errf, "rb") as f:
            data = f.read()
        tail = data[-4000:].decode("utf-8", "replace")
        err = (tail + "\n" + err).strip()
        os.remove(errf)
    except OSError:
        pass
    rc = p.returncode if p.returncode is not None else -9
    return subprocess.CompletedProcess(cmd, rc, "", err)


# ---------------------------------------------------------------- integrity

def _sha_local(path, label="local"):
    h = hashlib.sha256()
    n = 0
    with open(path, "rb") as f:
        while True:
            b = f.read(8 << 20)
            if not b:
                break
            h.update(b)
            n += len(b)
    return h.hexdigest(), n


def _sha_remote(path, label="remote", tries=3):
    """Hash a file over the network. getsize() lies on RaiDrive/Dokan, so the byte
    count here is what was actually read, never a metadata figure."""
    last = None
    for attempt in range(1, tries + 1):
        try:
            h = hashlib.sha256()
            n = 0
            with open(path, "rb") as f:
                while True:
                    b = f.read(8 << 20)
                    if not b:
                        break
                    h.update(b)
                    n += len(b)
            return h.hexdigest(), n
        except (OSError, MemoryError) as e:
            last = e
            log("   ! %s read attempt %d failed: %s" % (label, attempt, e))
            time.sleep(5 * attempt)
    raise last


SAMPLE_CHUNK = 8 << 20      # 24 MB of evidence per file, instead of every byte twice


def _sha_sample(path, size, label="sampled"):
    """SHA-256 over the FIRST / MIDDLE / LAST 8 MB of a file of `size` bytes.

    Why not the whole file: the share is a RaiDrive/Dokan mount, so every byte read comes over SMB
    and every full re-read is another chance to meet a zombie handle that never returns (that is
    exactly how lane cpu2 died for 8 hours on 2026-10-29). Why not "size only": size says nothing
    about the four corruptions actually observed here - truncation, an unflushed `moov`/`cues` tail,
    zero-fill, and a cached OLD file served under the right name. All four change one of the three
    sampled windows, and the structural read-back (`probe` + `verify`) covers the rest.
    """
    h = hashlib.sha256()
    size = int(size)
    if size <= 3 * SAMPLE_CHUNK:
        spans = [(0, size)]
    else:
        mid = ((size - SAMPLE_CHUNK) // 2) & ~0xFFFFF      # 1 MB 对齐，读起来更快
        spans = [(0, SAMPLE_CHUNK), (mid, SAMPLE_CHUNK), (size - SAMPLE_CHUNK, SAMPLE_CHUNK)]
    got = 0
    with open(path, "rb") as f:
        for off, ln in spans:
            f.seek(off)
            b = f.read(ln)
            if len(b) != ln:
                raise IOError("%s: short sampled read at %d+%d (got %d)" % (label, off, ln, len(b)))
            h.update(b)
            got += len(b)
    return h.hexdigest(), size, got


def _sha_remote_sample(path, size, label="remote", tries=3):
    """`_sha_sample` over the share, with the size ASSERTED first.

    The size check is the one part that must never be relaxed: a truncated upload is exactly what
    RaiDrive does while reporting success (`copy_local_to_remote` returned with 12.5 MB of 403 MB
    once). A stale `getsize` only costs a retry, never a false pass, because the sampled reads are
    the second opinion.
    """
    last = None
    for attempt in range(1, tries + 1):
        try:
            n = os.path.getsize(path)
            if n != int(size):
                raise IOError("%s size %d != expected %d" % (label, n, int(size)))
            d, _, got = _sha_sample(path, size, label)
            return d, got
        except (OSError, MemoryError) as e:
            last = e
            log("   ! %s sampled read attempt %d failed: %s" % (label, attempt, e))
            time.sleep(5 * attempt)
    raise last


def copy_remote_to_local(remote, local, expect_size=None, tries=5):
    """Network -> local. Retried; a short read is a failure, never a silent pass.

    Measured on this host: RaiDrive/Dokan throws `[Errno 9] Bad file descriptor` on a 1 GB read
    when three jobs hammer the share at once (the user sees RaiDrive's own upload-failure toasts at
    the same time). Smaller chunks, more attempts and a longer backoff ride those hiccups out
    instead of losing the file - and each failed attempt costs minutes on a 1 GB source, so the
    point is to stop retrying as fast as we can.

    2026-10-30: the verification pass is now FREE of extra network reads. It used to re-open the
    share copy and hash it a second time (`_sha_remote(remote)`), i.e. a whole second full read of
    the same file seconds after the first one - and that read has no timeout, so a zombie SMB handle
    blocked it forever (measured 2026-10-29: lane cpu2 sat 8 h on item 3116 with the staged copy
    already complete at 842,854,400 bytes and 2.5 s of CPU time). The hash is now computed FROM THE
    BYTES AS THEY ARE READ, so it still proves "the local copy is exactly what the share served",
    without a second pass that can hang.
    """
    for attempt in range(1, tries + 1):
        try:
            n = 0
            h = hashlib.sha256()
            with open(remote, "rb") as fi, open(local, "wb") as fo:
                while True:
                    b = fi.read(4 << 20)
                    if not b:
                        break
                    fo.write(b)
                    h.update(b)
                    n += len(b)
                fo.flush()
                os.fsync(fo.fileno())
            if expect_size and n != expect_size:
                raise IOError("short read: got %d, container says %d" % (n, expect_size))
            # A read of the RIGHT LENGTH can still be wrong on this share: RaiDrive reports stale
            # sizes, and a listing read here stopped halfway with no error at all (it looked like a
            # truncated file and was not). A corrupt staged source would be encoded into a corrupt
            # output, so compare what the share SERVED against what actually landed on local disk.
            if n > (64 << 20):
                a, n_loc = _sha_local(local, "staged source")
                if (a, n_loc) != (h.hexdigest(), n):
                    raise IOError("staged source hash mismatch (share stream %s/%d != local %s/%d)"
                                  % (h.hexdigest()[:12], n, a[:12], n_loc))
            return n
        except (OSError, MemoryError) as e:
            log("   ! source copy attempt %d/%d failed: %s" % (attempt, tries, e))
            time.sleep(15 * attempt)
    raise IOError("could not copy source off the share after %d attempts" % tries)


def copy_local_to_remote(local, remote_tmp, tries=4):
    """Local -> network temp name. Chunked; never writes the final name.

    Measured failure mode on this host: RaiDrive/Dokan aborts a ~500 MB write with
    "the operation didn't complete within specific time limit" (and leaves a partial `.new.mp4`),
    which the user sees as an upload-failed toast. Three jobs reading/writing the share at once is
    what provokes it. So: smaller chunks, a periodic flush so nothing huge sits in a buffer, more
    attempts, and a longer backoff. A partial file is always deleted before retrying (never resumed
    from `os.path.getsize()` on the share - RaiDrive reports stale sizes, so an offset taken from it
    would silently corrupt the upload).
    """
    for attempt in range(1, tries + 1):
        try:
            written = 0
            with open(local, "rb") as fi, open(remote_tmp, "wb") as fo:
                while True:
                    b = fi.read(4 << 20)
                    if not b:
                        break
                    fo.write(b)
                    written += len(b)
                    if written % (32 << 20) < (4 << 20):
                        fo.flush()
                        os.fsync(fo.fileno())
                fo.flush()
                os.fsync(fo.fileno())
            return True
        except (OSError, MemoryError) as e:
            log("   ! upload attempt %d/%d failed after %.0f MB: %s" % (
                attempt, tries, written / 1e6, e))
            try:
                os.remove(remote_tmp)
            except (OSError, MemoryError):
                pass
            time.sleep(20 * attempt)
    return False


# ---------------------------------------------------------------- install safety gates
# 2026-11-01（§10.161 事故复盘）：安装段过去是「上传 → 改个名 → 删源档」，三步全在相信
# RaiDrive/Dokan 的回报。抽检 1,340 件成品发现 6 起截断上传、5 起原件未替换 —— 都是这么来的。
# 三道门禁各堵一类，缺一不可：
#   ① 尾部实包解码：`moov` 在文件头（+faststart），所以 ffprobe 对截断文件照样报全长；
#      只有真去解**文件末尾**的帧，才逼 ffmpeg 落到物理尾部。
#   ② 同卷隔离区两阶段提交：原片不再 `os.remove`，改成同卷 rename 进 `.transcode_trash/<date>/`，
#      发布失败就地回滚；原件 72 h 后由 GC 真正回收（且「正式文件已消失」的条目不删）。
#   ③ 无缓冲回读（FILE_FLAG_NO_BUFFERING）：抽样指纹不再可能命中 Windows 缓存里的旧内容。
TRASH_DIRNAME = ".transcode_trash"
TRASH_TTL_HOURS = 72.0          # 隔离区里原件留多久；只有「正式文件还在」的条目才会被回收
TRASH_PURGE_EVERY = 3600.0      # 同一个目录最多一小时扫一次，别让 GC 本身成为网络负担
TAIL_GATE_SECONDS = 5.0         # 尾部解码窗口（秒）


class _ShortRead(IOError):
    """A read that came back shorter than asked: on this share that is truncation, never EOF."""


def trash_dir_for(path):
    """`<dir>/.transcode_trash` —— 必须与被替换的文件同一个卷，rename 才是零拷贝零网络 IO。"""
    return os.path.join(os.path.dirname(os.path.abspath(path)), TRASH_DIRNAME)


def _trash_dest(path, when=None):
    stem, ext = os.path.splitext(os.path.basename(path))
    key = hashlib.sha1(os.path.abspath(path).encode("utf-8")).hexdigest()[:8]
    day = time.strftime("%Y-%m-%d", time.localtime(when if when else time.time()))
    return os.path.join(trash_dir_for(path), day, "%s__%s%s" % (stem, key, ext))


def move_to_trash(path, live, note="", tries=5):
    """把 `path` 移进隔离区（同卷 rename），并写一份旁注。返回隔离区路径。

    共享盘会短暂占着句柄（WinError 32，2026-10-28 实测），所以重试；**重试全败就抛**，
    由调用方判成「无法安全安装」—— 绝不能退化成「那就算了，直接覆盖/删除」。
    """
    dest = _trash_dest(path)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        stem, ext = os.path.splitext(dest)
        dest = "%s.%d%s" % (stem, int(time.time()), ext)
    last = None
    for attempt in range(1, tries + 1):
        try:
            os.replace(path, dest)
            last = None
            break
        except OSError as e:
            last = e
            log("   ! quarantine move %s held (%s) - retry %d/%d"
                % (os.path.basename(path), str(e)[:70], attempt, tries))
            time.sleep(0.5 * attempt)
    if last is not None:
        raise last
    rec = {"src": os.path.abspath(path), "live": os.path.abspath(live), "note": note,
           "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "pid": os.getpid()}
    try:
        rec["bytes"] = os.path.getsize(dest)
        with open(dest + ".json", "w", encoding="utf-8") as fh:
            json.dump(rec, fh, ensure_ascii=False)
    except OSError as e:
        # 文件已经在安全处了；旁注只是给 GC 与人工恢复用的线索，写不上不该毁掉一次安装。
        log("   ! quarantine record for %s not written: %s" % (os.path.basename(dest), e))
    return dest


def restore_from_trash(trash_path, original):
    """回滚：把隔离区里的原件放回原位（若半成品占着名字，先删掉它）。"""
    try:
        if os.path.exists(original):
            os.remove(original)
        os.replace(trash_path, original)
    except OSError as e:
        log("   !! ROLLBACK FAILED: the original is still in quarantine at %s (%s) - "
            "restore it by hand" % (trash_path, e))
        return False
    try:
        os.remove(trash_path + ".json")
    except OSError:
        pass
    log("   rollback: the original is back at %s" % disp(original))
    return True


def trash_entry_ts(path, st=None):
    """这份原件**什么时候进的隔离区** —— 72 h 保留期必须从这里算，不是从文件的 mtime。

    为什么（2026-11-10 实测）：退场用的是 `os.replace`，它保留源文件自己的 mtime。于是
    「2014 年的老片今天被替换」在隔离区里带着 2014 年的时间戳，`st_mtime > cutoff` 一测
    就判成「早就过期」—— 实测 118 份里 86 份是**一进隔离区就已经过期**，承诺的 72 小时
    回滚窗对老片实际是 0 小时。反过来，刚下载几小时的新片才是真有 72 小时的那种。

    取值的顺序（越靠前越权威）：
      ① 旁注 `.json` 的 `ts`（`move_to_trash` 写下的，精确到秒）；
      ② 目录名 `<trash>/<YYYY-MM-DD>/` —— 只到天，故取**当天结束**（宁可晚一天也不早一秒）；
      ③ 都没有（手工丢进去的）才退回 mtime。
    """
    try:
        with open(path + ".json", encoding="utf-8") as fh:
            ts = (json.load(fh) or {}).get("ts")
        if ts:
            return time.mktime(time.strptime(str(ts)[:19], "%Y-%m-%dT%H:%M:%S"))
    except (OSError, ValueError, TypeError):
        pass
    day = os.path.basename(os.path.dirname(path))
    try:
        return time.mktime(time.strptime(day, "%Y-%m-%d")) + 86400.0
    except ValueError:
        pass
    return (st.st_mtime if st is not None else os.path.getmtime(path))


def purge_trash(dirs, ttl_hours=TRASH_TTL_HOURS, dry=False):
    """回收隔离区里过期的原件 —— 但**绝不删最后一份**。

    旁注里记着当初的 `live`；如果那个正式文件已经不见了，说明这正是「原件未替换」的形态
    （新文件没落成，原件是唯一的副本），删掉就把可恢复的事故变成数据丢失。留着，并说清楚。

    过期判据走 `trash_entry_ts()`（入区时间），不走 mtime —— 见那个函数的注释。
    """
    stats = {"removed": 0, "bytes": 0, "kept": 0, "errors": 0, "dirs": 0}
    cutoff = time.time() - float(ttl_hours) * 3600.0
    for d in sorted({os.path.abspath(x) for x in dirs if x}):
        td = os.path.join(d, TRASH_DIRNAME)
        if not os.path.isdir(td):
            continue
        stamp = os.path.join(td, ".purge")
        try:
            if not dry and os.path.exists(stamp) \
                    and os.path.getmtime(stamp) > time.time() - TRASH_PURGE_EVERY:
                continue
        except OSError:
            pass
        stats["dirs"] += 1
        for dp, _dn, fn in os.walk(td):
            for name in fn:
                if name == ".purge" or name.endswith(".json"):
                    continue
                p = os.path.join(dp, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                if trash_entry_ts(p, st) > cutoff:
                    continue
                live = ""
                try:
                    with open(p + ".json", encoding="utf-8") as fh:
                        live = (json.load(fh) or {}).get("live") or ""
                except (OSError, ValueError):
                    live = ""
                if live and not os.path.exists(live):
                    stats["kept"] += 1
                    log("   trash: KEEPING %s - %s is gone, this is the last copy"
                        % (os.path.basename(p), live))
                    continue
                if dry:
                    stats["removed"] += 1
                    stats["bytes"] += st.st_size
                    continue
                try:
                    os.remove(p)
                    try:
                        os.remove(p + ".json")
                    except OSError:
                        pass
                    stats["removed"] += 1
                    stats["bytes"] += st.st_size
                except OSError as e:
                    stats["errors"] += 1
                    log("   ! trash: cannot remove %s (%s)" % (p, e))
        if not dry:
            try:
                with open(stamp, "w", encoding="utf-8") as fh:
                    fh.write(time.strftime("%Y-%m-%dT%H:%M:%S"))
            except OSError:
                pass
    return stats


def tail_decode_gate(path, dur=0.0, seconds=TAIL_GATE_SECONDS, timeout=900):
    """真解码 `path` 的最后几秒 —— 唯一能抓住截断上传/尾部空洞的检查。

    为什么是尾部：`-movflags +faststart` 把索引 `moov` 放在文件头，于是常规 ffprobe 对
    「`mdat` 只写了一半」的文件照样报出完整时长（6 起截断上传就是这么通过所有既有门禁的）。
    只有去解物理末尾的帧，ffmpeg 才会 seek 到那里并读真包：短文件报
    `partial file` / `Invalid NAL unit size`，不是沉默。
    """
    win = float(seconds)
    if dur:
        win = min(win, max(0.5, float(dur) * 0.5))
    cmd = [FFMPEG, "-nostdin", "-v", "error", "-xerror", "-sseof", "-%.3f" % win,
           "-i", path, "-map", "0:v:0?", "-f", "null", "-"]
    try:
        r = run(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        return False, "tail decode timed out after %ds" % timeout
    if r.returncode != 0:
        return False, "tail decode rc=%s %s" % (r.returncode, (r.stderr or "").strip()[-300:])
    return True, "tail %.1fs decoded" % win


_NO_BUFFERING = 0x20000000
_SEQUENTIAL_SCAN = 0x08000000
_SECTOR = 4096                  # NO_BUFFERING 要求 offset / 长度 / 缓冲区都按扇区对齐


def _plain_read(path, offset, length):
    """A few bytes, buffered. Only ever used for the file's final PARTIAL sector, which
    FILE_FLAG_NO_BUFFERING refuses to read (an unbuffered read may not cross EOF)."""
    with open(path, "rb") as f:
        f.seek(offset)
        return f.read(length)


def _win_unbuffered_read(path, offset, length):
    """用 FILE_FLAG_NO_BUFFERING 读 `length` 字节：绕开 Windows 缓存管理器。

    为什么需要它：`_sha_remote_sample` 走普通 open()，Dokan/RaiDrive 会从本地缓存池直接回答，
    于是抽样窗口全对、而服务器上只有前几十兆。扇区对齐是这条 flag 的硬要求（offset、长度、
    缓冲区三者都要），而且无缓冲读**不许跨过 EOF**，所以：读窗放大到扇区边界、按文件大小裁到
    最后一个整扇区；文件末尾那个不满一扇区的零头（< 4 KB）单独用普通读补上。
    """
    if os.name != "nt":
        raise OSError("FILE_FLAG_NO_BUFFERING is Windows-only")
    from ctypes import wintypes
    offset, length = int(offset), int(length)
    start = offset - (offset % _SECTOR)
    end = offset + length
    span = ((end - start) + _SECTOR - 1) // _SECTOR * _SECTOR
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    h = k32.CreateFileW(str(path), 0x80000000, 0x7, None, 3,
                        _NO_BUFFERING | _SEQUENTIAL_SCAN, None)
    if not h or h == ctypes.c_void_p(-1).value:
        raise OSError(ctypes.get_last_error() or 1, "CreateFileW(NO_BUFFERING) refused")
    try:
        fsize = ctypes.c_longlong(0)
        k32.GetFileSizeEx(ctypes.c_void_p(h), ctypes.byref(fsize))
        room = int(fsize.value) - start
        if room <= 0:
            raise _ShortRead("%s: unbuffered read at %d+%d is past EOF (file is %d byte(s)) - "
                             "truncated" % (os.path.basename(str(path)), offset, length,
                                            int(fsize.value)))
        span = min(span, (room // _SECTOR) * _SECTOR)      # 不许跨 EOF，且必须整扇区
        if not k32.SetFilePointerEx(ctypes.c_void_p(h), ctypes.c_longlong(start), None, 0):
            raise OSError(ctypes.get_last_error() or 1, "SetFilePointerEx failed")
        buf = ctypes.create_string_buffer(span + _SECTOR)
        addr = (ctypes.addressof(buf) + _SECTOR - 1) & ~(_SECTOR - 1)
        got = wintypes.DWORD(0)
        total = 0
        while total < span:
            if not k32.ReadFile(ctypes.c_void_p(h), ctypes.c_void_p(addr + total),
                                span - total, ctypes.byref(got), None):
                err = ctypes.get_last_error()
                if err in (38, 87):             # EOF / the server says the file ends here
                    break
                raise OSError(err, "ReadFile(NO_BUFFERING) failed")
            if not got.value:
                break
            total += got.value
        data = ctypes.string_at(addr, total)
    finally:
        k32.CloseHandle(ctypes.c_void_p(h))
    # 末尾不满一扇区的零头：无缓冲读拿不到，用普通读补（< 4 KB；物理尾部另有尾部解码门禁）。
    # 只补一个扇区的量：补多了就等于把「绕开缓存」这件事取消了。
    tail_start = start + len(data)
    if end > tail_start:
        data += _plain_read(path, tail_start, min(end - tail_start, _SECTOR))
    out = data[offset - start: offset - start + length]
    if len(out) != length:
        raise _ShortRead("%s: unbuffered read at %d+%d returned %d byte(s) - truncated"
                         % (os.path.basename(str(path)), offset, length, len(out)))
    return out


def _sha_sample_nocache(path, size, label="sampled-nocache"):
    """`_sha_sample` 的三个窗口，但每次读都绕开缓存。窗口相同 -> 指纹可比。"""
    h = hashlib.sha256()
    size = int(size)
    if size <= 3 * SAMPLE_CHUNK:
        spans = [(0, size)]
    else:
        mid = ((size - SAMPLE_CHUNK) // 2) & ~0xFFFFF
        spans = [(0, SAMPLE_CHUNK), (mid, SAMPLE_CHUNK), (size - SAMPLE_CHUNK, SAMPLE_CHUNK)]
    got = 0
    for off, ln in spans:
        b = _win_unbuffered_read(path, off, ln)
        h.update(b)
        got += len(b)
    return h.hexdigest(), size, got


def _sha_remote_sample_nocache(path, size, label="remote", tries=3):
    """`_sha_remote_sample` 的无缓冲版。返回 (指纹, 实读字节, 是否真的绕过了缓存)。

    `bypassed` 为 False 表示这台机器/这个文件系统拒绝了 NO_BUFFERING，退回普通读 —— 这件事
    必须写进回执，不能让「验过了」悄悄等于「问过缓存了」。
    """
    last = None
    for attempt in range(1, tries + 1):
        try:
            n = os.path.getsize(path)
            if n != int(size):
                raise IOError("%s size %d != expected %d" % (label, n, int(size)))
            try:
                d, _, got = _sha_sample_nocache(path, size, label)
                return d, got, True
            except _ShortRead:
                raise                            # 截断就是截断，不许退回缓存去问第二遍
            except OSError as e:
                log("   NOTE: cache bypass unavailable for %s (%s) - buffered read instead"
                    % (label, e))
                d, _, got = _sha_sample(path, size, label)
                return d, got, False
        except (OSError, MemoryError) as e:
            last = e
            log("   ! %s unbuffered read attempt %d failed: %s" % (label, attempt, e))
            time.sleep(5 * attempt)
    raise last


def publish_staged(remote_tmp, live, loc_out=None, tries=5):
    """把校验过的临时件改名到正式名。返回 (ok, how, why)，how = "rename" / "direct-write"。

    共享盘偶尔占着句柄（WinError 32），所以重试；彻底改不动名说明那是**幽灵暂存名**
    （2026-10-28 实测：`exists()` 说有、`ls` 没有、任何 rename 都失败），此时用手上已验过的
    本地成品直接写到正式名，而不是让一件已经做完的活失败。
    """
    last = None
    for attempt in range(1, tries + 1):
        try:
            os.replace(remote_tmp, live)
            return True, "rename", ""
        except OSError as e:
            last = e
            if attempt < tries:
                log("   ! rename held by the share (%s) - retry %d/%d"
                    % (str(e)[:70], attempt, tries))
                time.sleep(0.5 * attempt)
    if not loc_out:
        return False, "", str(last)[:200]
    log("   ! rename is impossible on this share (%s) - installing %s directly"
        % (str(last)[:70], os.path.basename(live)))
    if not copy_local_to_remote(loc_out, live):
        return False, "", ("the share refused both the rename (%s) and a direct write"
                           % str(last)[:70])
    return True, "direct-write", ""


def probe_ok(path, info, vcodec="hevc"):
    """Structural gate on any path (local or share)."""
    return T.verify(info, path, vcodec, "copy" if info["acodec"] in ("aac", "mp4a", "") else "aac",
                    check_decode=False)


# ---------------------------------------------------------------- encode

def src_bitrate(info):
    if info["dur"] > 0 and info["size"] > 0:
        return info["size"] * 8 / info["dur"]
    return 0


def match_audio_kbps(path, floor=96, ceil=256, fallback=192):
    """AAC at the SOURCE's own bitrate, not a fixed 256k.

    Measured on this library: the weekly series ships mp3 at 128 kbps, so a fixed
    -b:a 256k added ~128 kbps for no audible gain - about +10% file size on a
    1.3 Mbps file, which by itself cancels the video savings. AAC is more efficient
    than mp3, so matching the bitrate is already a quality upgrade, never a loss.
    """
    r = run([FFPROBE, "-v", "error", "-select_streams", "a:0",
             "-show_entries", "stream=bit_rate", "-of", "csv=p=0", path], timeout=120)
    try:
        b = int((r.stdout or "").strip().splitlines()[0].split(",")[0])
    except Exception:
        return fallback
    return max(floor, min(ceil, round(b / 1000)))


def src_video_bps(path, info):
    """The SOURCE's video-stream bitrate. Never the file's total: mixing them turned a 109%
    (grow) into a false 86% (shrink) in one analysis, because the total carries the audio."""
    r = run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=bit_rate",
             "-of", "csv=p=0", path], timeout=180)
    try:
        v = int((r.stdout or "").strip().splitlines()[0].split(",")[0])
        if v > 0:
            return v
    except Exception:
        pass
    tot = info["size"] * 8 / info["dur"] if info.get("dur") else 0
    return max(0, int(tot - (info.get("abps") or 0)))


def src_fps(info):
    """transcode.probe() exposes rfps/afps, not `fps`."""
    return info.get("rfps") or info.get("afps") or 0


def bpp_of(info, vbps):
    """bits per pixel per frame: how much fat the source still carries."""
    d = (info.get("w") or 0) * (info.get("h") or 0) * src_fps(info)
    return (vbps / d) if d else 0.0


def tier_for_bpp(b):
    if b < 0.025:
        return "copy"
    return "nvenc" if b <= 0.040 else "x265"


def saving_pct(info, out_path):
    """(saved_pct, out_bytes, src_bytes) measured on CONTAINER bytes - or None if a size is unknown.

    Container bytes and not `growth` (video bitrate) is deliberate: the dashboard, the printed
    certificate and Windows Explorer all show container size, so a floor measured on the video
    stream alone can refuse nothing while the user sees a 3% saving - or accept a file whose audio
    carry-over left the container bigger. The two numbers are printed side by side in every verdict
    line, so neither is hidden.
    """
    try:
        src_bytes = int(info.get("size") or 0)
        out_bytes = os.path.getsize(out_path) if out_path and os.path.exists(out_path) else 0
    except (OSError, TypeError, ValueError):
        return None
    if src_bytes <= 0 or out_bytes <= 0:
        return None
    return 100.0 * (src_bytes - out_bytes) / float(src_bytes), out_bytes, src_bytes


def floor_refusal(info, loc_out, growth=None, ssim_note=""):
    """The publish-worthiness floor: None to publish, or the (status, meta) of a SKIP.

    NOT a `FAIL`: nothing about this attempt was wrong, so the control plane must not count a retry,
    park the item or charge the trial quota - see `rt/attempts.py` (`BELOW_FLOOR`) and the `SKIP gain`
    branch in the supervisor. `kept_source` is in the meta so the caller cannot mistake it for a
    publish, and the staging file is swept like any other attempt's.
    """
    got = saving_pct(info, loc_out)
    if got is None:
        return None
    saved, out_bytes, src_bytes = got
    if saved >= MIN_SAVING_PCT:
        return None
    log("   %s  saved %.1f%% on disk < %.1f%% floor - keeping the original"
        % (ssim_note, saved, MIN_SAVING_PCT))
    meta = {"ratio": round(100.0 * out_bytes / src_bytes, 1),
            "saved_pct": round(saved, 1),
            "kept_source": True}
    if growth is not None:
        meta["video_pct"] = round(growth, 1)
    return ("SKIP gain: saved %.1f%% < %.1f%% floor (%.1f%% of source)"
            % (saved, MIN_SAVING_PCT, 100.0 * out_bytes / src_bytes)), meta


def out_video_bps(path, dur):
    r = run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=bit_rate",
             "-of", "csv=p=0", path], timeout=180)
    try:
        v = int((r.stdout or "").strip().splitlines()[0].split(",")[0])
        if v > 0:
            return v
    except Exception:
        pass
    return int(os.path.getsize(path) * 8 / dur) if dur else 0


def ssim_vs_source(src_local, out_local, info, workdir, tag, dur=SSIM_WINDOW):
    """Per-frame SSIM of a sampled window: the OUTPUT against the SOURCE.

    The comparison is done at 480x270 (a wrong/scaled picture is obvious at that size and the
    decode stays cheap). NB the stats file must be a BARE name inside workdir - a Windows path
    inside `-lavfi` has its backslashes eaten by the filter parser, which silently yields zero
    frames and 0.0000 SSIM.

    Both sides are decoded with `-fps_mode passthrough` so the frame counts are the REAL ones. If
    they differ by more than 1% the source's timeline is irregular (measured on this library: a
    source with a 1.7 s hole - 1459 frames where 1500 belong - while the CFR encode fills it with
    duplicated frames), and a frame-by-frame comparison is *meaningless*: after the hole every
    frame pairs with the wrong one and SSIM collapses to 0.25 while the encode is perfectly good.
    In that case the picture gate is skipped (reported, not silently) and the caller's other
    assertions - structure, full decode, frame count not lower than the source, size ceiling -
    carry the verdict.
    """
    start = max(0.0, (info["dur"] / 2) - dur / 2)
    cmp_scale = "480:270"
    # The raw frame files MUST be per-run: the tiers run side by side (by design - copy is I/O,
    # x265 is CPU, nvenc is the GPU ASIC) and they share this stage directory, so fixed names let
    # two concurrent gates overwrite each other's decodes. Measured: a comparison came out with
    # 100% of frames below 0.85 (a convincing-looking 'systematic defect') that was nothing but two
    # runs writing ssim_ref.yuv at the same time.
    ref = os.path.join(workdir, "ssim_%d_%s_ref.yuv" % (os.getpid(), tag))
    out = os.path.join(workdir, "ssim_%d_%s_out.yuv" % (os.getpid(), tag))
    counts = []
    # Decode WITHOUT an input seek, and cut the window with the trim filter on absolute PTS.
    #
    # Two traps live here, both measured on real files in this library:
    #   1. An input seek snaps to a keyframe, and it snaps to a DIFFERENT keyframe for the source
    #      and for the encode (two 1500-frame decodes whose start times differed by ~10 s), so the
    #      frames met the wrong partners and a good encode scored mean 0.45.
    #   2. Worse, on an H.264 source with open GOPs an input seek decodes the frames after the
    #      landing point differently from a sequential decode: the SAME file compared with itself,
    #      once seeked and once decoded in order, scored min 0.25 / mean 0.82. A seek-based
    #      reference therefore condemns perfectly good encodes.
    # Sequential decoding costs a pass over the file up to the window at 480x270 - small next to the
    # encode it is judging, and it is the only decode that is guaranteed to match what the encoder
    # itself saw.
    vf = ("trim=start=%.3f:end=%.3f,setpts=PTS-STARTPTS,scale=%s:flags=bilinear,format=yuv420p"
          % (start, start + dur, cmp_scale))
    decode_err = None
    for path, dstp in ((src_local, ref), (out_local, out)):
        # Retry once, and KEEP the reason. Measured 2026-10-11: a window decode failed outright on a
        # 53-minute source (the run died 16.7 min in with "FAIL ssim: no frames compared" and the
        # next attempt of the same file passed at 0.9960) - and because this path discarded the
        # ffmpeg stderr, there was nothing to diagnose it with. The retry costs a 480x270 decode;
        # discarding a finished encode over a transient decode does not.
        # NB the stall window is deliberately much longer than an encode's: the trim filter writes
        # NOTHING until the window starts, so a sequential decode of the file's first half is
        # legitimate silence and must not be read as a wedge.
        for attempt in (1, 2):
            r = run_watched([FFMPEG, "-y", "-v", "error", "-i", path,
                             "-map", "0:v:0", "-an", "-vf", vf,
                             "-fps_mode", "passthrough", "-f", "rawvideo", dstp], dstp,
                            stall_s=GATE_STALL_S, timeout=7200)
            if r.returncode == 0 and os.path.exists(dstp) and os.path.getsize(dstp):
                decode_err = None
                break
            decode_err = ("window decode of %s failed (rc=%s, %s): %s"
                          % (os.path.basename(path), r.returncode,
                             "empty output" if not (os.path.exists(dstp) and os.path.getsize(dstp))
                             else "nonzero rc", (r.stderr or "").strip()[-500:]))
            if attempt == 1:
                log("   ! %s - retrying the decode once" % decode_err[:200])
                time.sleep(5)
        if decode_err:
            for f in (ref, out):
                try:
                    os.remove(f)
                except OSError:
                    pass
            return None, None, 0, None, {"decode_error": decode_err}
        counts.append(os.path.getsize(dstp) // (480 * 270 * 3 // 2))
    n_src, n_out = counts
    if n_src and abs(n_out - n_src) / float(n_src) > 0.01:
        for f in (ref, out):
            try:
                os.remove(f)
            except OSError:
                pass
        return None, None, 0, ("source timeline irregular: %d frames vs %d in the sampled window "
                               "(%.1f%% difference) - the CFR encode fills the source's holes, so a "
                               "frame-by-frame comparison is not applicable" % (n_src, n_out,
                                                                               100.0 * (n_out - n_src) / n_src)), {}
    try:
        run_pinned([FFMPEG, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", cmp_scale,
                        "-i", ref, "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", cmp_scale, "-i", out,
                        "-lavfi", "ssim=stats_file=ssim_%s.log" % tag, "-f", "null", "-"],
                       capture_output=True, cwd=workdir, timeout=900,
                       creationflags=NOWIN)
    except subprocess.TimeoutExpired:
        # A wedged ffmpeg must not hang the item forever: without this the lane would sit on a dead
        # filtergraph until a human noticed (measured outside the engine 2026-10-11: a stalled
        # helper burned 4500 s of CPU over an hour and nobody was watching).
        log("   ! ssim filter timed out after 900 s - no picture verdict from this attempt")
        decode_err = "ssim filter timed out after 900 s"
    vals = []
    p = os.path.join(workdir, "ssim_%s.log" % tag)
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.search(r"All:([0-9.]+)", line)
                if m:
                    vals.append(float(m.group(1)))
    n = len(vals)
    # SSIM is meaningless on a nearly flat frame: two almost-black frames of a fade scored 0.25
    # while their neighbours scored 0.998, so a MINIMUM over every frame condemns good encodes.
    # Measure the source frames' flatness and drop them from the verdict (reported, not hidden).
    flat = set()
    try:
        flat = _flat_frames(ref, n)
    except Exception as e:  # numpy missing / unreadable raw: fall back to using every frame
        # This used to be one quiet line, and it silently changed what the verdict MEANS (measured
        # 2026-10-25: 305 of 418 production runs were measured without the exclusion). numpy is a
        # declared dependency now, so a failure here is a broken install and says so.
        log("   ! INSTALL PROBLEM: flat-frame scan skipped (%s) - numpy is missing from this install, "
            "so the picture verdict is measured WITHOUT excluding near-flat frames." % e)
    if flat and len(flat) < n * 0.5:
        vals = [v for i, v in enumerate(vals) if i not in flat]
        log("   %d near-flat source frame(s) excluded from the picture verdict (SSIM is "
            "meaningless on them)" % len(flat))
    n = len(vals)
    lo = min(vals) if vals else None
    mean = (sum(vals) / len(vals)) if vals else None
    bad = sum(1 for v in vals if v < BAD_FRAME_SSIM)
    stats = {"below": bad, "flat": len(flat), "total": n}
    if decode_err:
        # carry the reason out: `process()` puts it in the FAIL message so a gate that could not run
        # is diagnosable instead of a bare "no frames compared"
        stats["decode_error"] = decode_err
    note = None
    # If the direct pairing looks bad, try to EXPLAIN the mismatch as a timeline offset before
    # condemning the file: a source whose timeline drifts (or had a hole earlier) makes the encode
    # lag it by a fixed number of frames, and a wrong-picture defect can NOT be fixed by any single
    # shift. Requiring a good score at some offset is therefore a sound discriminator.
    #
    # Three stages, cheapest first, and the note says which one carried the verdict:
    #   1. fine, STEP 1 over +-ALIGN_FINE - the measured failure mode (a cfr duplicate displaces the
    #      whole window by exactly one frame; a step-10 sweep cannot see it);
    #   2. coarse, STEP 10 over +-100 - unchanged, for a file that has drifted by tens of frames;
    #   3. per-frame best match over +-ALIGN_PERFRAME, for a window whose displacement varies.
    used_off = 0            # the alignment the VMAF observation below is measured at
    # Trigger on the FRAME-SHARE as well, not just min/mean: a window can pair wrongly for a stretch
    # of frames while its min stays above SSIM_TARGET, and then the share is the only symptom. That
    # was 0912 洞见 (20 of 1199 frames below 0.85 - refused on the share, never searched).
    direct_below = bad
    if n and (lo is None or lo < SSIM_TARGET or mean is None or mean < SSIM_MEAN_MIN
              or bad > MAX_BAD_SHARE * n):
        best = None
        nf = min(n, 1200)
        pid = os.getpid()          # two lanes share the stage dir: a fixed tag let them overwrite
        for stage, offs in (("fine", range(-ALIGN_FINE, ALIGN_FINE + 1)),
                            ("coarse", range(-100, 101, 10))):
            for off in offs:
                if off == 0:
                    continue
                mn, mm, k, bl = _paired_ssim(ref, out, off, nf, workdir,
                                             "%d%s%d" % (pid, stage, abs(off)), flat)
                if mn is not None and (best is None or mn > best[0]):
                    best = (mn, mm, k, off, stage, bl)
            if best and best[0] >= 0.90 and best[1] >= 0.98:
                break              # the fine stage already explains it; don't pay for the rest
        if best and best[0] >= 0.90 and best[1] >= 0.98:
            # NB this is INFORMATION, not a reason to skip the verdict: it goes into stats (the
            # caller logs it and still applies the mean / frame-share bars at these aligned
            # numbers). The 4th return value stays reserved for the one case where a frame-by-frame
            # comparison genuinely cannot be made (an irregular source timeline), because that is
            # the only case where the caller must fall back to structure/decode/size alone.
            stats["align_note"] = ("timeline offset of %+d frames between source and encode "
                                   "(%s search) - pictures verified at that alignment"
                                   % (best[3], best[4]))
            lo, mean, n = best[0], best[1], best[2]
            used_off = best[3]
            # The share MUST come from the same pairing as the min/mean that were just adopted.
            # Leaving the direct count in place refused an encode whose pictures had already been
            # verified at the aligned offset (0912 洞见: min 0.9936 mean 0.9974 after realignment,
            # refused by "20 of 1199 frames below 0.85" from the WRONG pairing).
            if best[5] is not None:
                stats["below"] = best[5]
            log("   alignment repaired the pairing: %d frame(s) below %.2f before, %s after"
                % (direct_below, BAD_FRAME_SSIM, stats.get("below")))
        else:
            per = _perframe_best(ref, out, nf, workdir, "%d" % pid, flat)
            if per and per[1] >= 0.90 and per[2] >= 0.98:
                stats["align_note"] = ("per-frame best match (+-%d frames) - displacement varies "
                                       "inside the window" % ALIGN_PERFRAME)
                lo, mean, n = per[1], per[2], per[0]
                if per[3] is not None:
                    stats["below"] = per[3]
                log("   per-frame realignment: %d frame(s) below %.2f before, %s after"
                    % (direct_below, BAD_FRAME_SSIM, stats.get("below")))
            else:
                log("   no alignment explains the mismatch (best constant offset %s,"
                    " per-frame best-match %s) - keeping the direct-pairing verdict"
                    % (("min %.4f" % best[0]) if best else "none",
                       ("min %.4f mean %.4f" % (per[1], per[2])) if per else "none"))
    if VMAF_OBSERVE and n:
        # An observation, never a verdict - if it cannot be computed the item is judged without it.
        stats["vmaf"] = vmaf_of_pair(ref, out, used_off, min(n, 1200), workdir, "%d" % os.getpid())
    for f in (ref, out):
        try:
            os.remove(f)
        except OSError:
            pass
    return lo, mean, n, note, stats


def _copy_frames(src, dst, start_frame, nframes, fs=480 * 270 * 3 // 2, chunk=48):
    """Copy `nframes` frames from `start_frame` of a raw 480x270 yuv420p file into `dst`.

    Chunked on purpose: a 1200-frame slice is ~233 MB, and this host has thrown MemoryError on a
    single read that size while the lanes were running.
    """
    left = nframes * fs
    with open(src, "rb") as f, open(dst, "wb") as g:
        f.seek(start_frame * fs)
        while left > 0:
            b = f.read(min(left, chunk * fs))
            if not b:
                break
            g.write(b)
            left -= len(b)
    return nframes * fs - left


def _ssim_series(ref_raw, out_raw, off, nf, workdir, tag):
    """Per-frame SSIM of `out_raw` against `ref_raw` displaced by `off` frames.

    BOTH directions are real. The previous version only ever advanced the *reference*
    (`f.seek(max(0, off) * fs)`) and read the output from frame 0, so every negative offset scored
    exactly the same as 0: the negative half of the search was a no-op, and a "verified at -100
    frames" note in the log was really the unshifted pairing again (measured 2026-10-11).
    A positive `off` = the reference is ahead (the output lags it); negative = the output is ahead.
    """
    fs = 480 * 270 * 3 // 2
    k = nf - abs(off)
    if k < 1:
        return []
    pa = os.path.join(workdir, "pair_a_%s.yuv" % tag)
    pb = os.path.join(workdir, "pair_b_%s.yuv" % tag)
    _copy_frames(ref_raw, pa, max(0, off), k, fs)
    _copy_frames(out_raw, pb, max(0, -off), k, fs)
    log = os.path.join(workdir, "pair_%s.log" % tag)
    try:
        run_pinned([FFMPEG, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "480:270",
                        "-i", pa, "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "480:270", "-i", pb,
                        "-lavfi", "ssim=stats_file=%s" % os.path.basename(log), "-f", "null", "-"],
                       capture_output=True, cwd=workdir, timeout=900,
                       creationflags=NOWIN)
    except subprocess.TimeoutExpired:
        # one offset that cannot be scored is data we do not have - never a hang and never a verdict
        log("   ! pair ssim at off %+d timed out after 900 s - skipping this offset" % off)
        for f in (pa, pb):
            try:
                os.remove(f)
            except OSError:
                pass
        return []
    vals = []
    if os.path.exists(log):
        with open(log, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.search(r"All:([0-9.]+)", line)
                if m:
                    vals.append(float(m.group(1)))
    for f in (pa, pb, log):
        # the stats log goes too: the alignment search writes one per offset (13 for the fine stage
        # alone) and nothing prunes them, so a full pass over the library would leave tens of
        # thousands of 80 KB files behind. The verdict is already in the run log.
        try:
            os.remove(f)
        except OSError:
            pass
    return vals


def vmaf_of_pair(ref_raw, out_raw, off, nf, workdir, tag):
    """VMAF of the output window against the source window at the alignment the SSIM search found.

    Observe-only (see VMAF_OBSERVE). libvmaf takes the DISTORTED stream first and the reference
    second; both sides are sliced out of the window's raw frames so the number is measured at exactly
    the alignment the SSIM verdict used - VMAF on misaligned frames reads 75-87 for a healthy encode
    (measured), so measuring at offset 0 unconditionally would produce noise, not evidence.
    Never raises into the gate: a VMAF that cannot be computed is an absent observation.
    """
    fs = 480 * 270 * 3 // 2
    k = nf - abs(off)
    if k < 1:
        return None
    pa = os.path.join(workdir, "vmaf_a_%s.yuv" % tag)      # reference (source)
    pb = os.path.join(workdir, "vmaf_b_%s.yuv" % tag)      # distorted (the encode)
    log = os.path.join(workdir, "vmaf_%s.json" % tag)
    raw = ["-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", "480:270", "-framerate", "25"]
    try:
        _copy_frames(ref_raw, pa, max(0, off), k, fs)
        _copy_frames(out_raw, pb, max(0, -off), k, fs)
        run_pinned([FFMPEG, "-y", "-v", "error"] + raw + ["-i", pb] + raw + ["-i", pa,
                        "-lavfi", "libvmaf=log_path=%s:log_fmt=json" % os.path.basename(log),
                        "-f", "null", "-"], capture_output=True, cwd=workdir, timeout=900,
                       creationflags=NOWIN)
        with open(log, encoding="utf-8", errors="replace") as fh:
            m = json.load(fh)["pooled_metrics"]["vmaf"]
        return {"mean": float(m["mean"]), "min": float(m["min"]), "frames": k}
        # SCALE MATTERS: this is a 480x270 comparison because that is the window the SSIM gate
        # already decoded. Measured on one item (危机领导力, aligned): 480p reads mean 98.27 /
        # min 96.97 where the SAME window at native resolution reads 95.85 / 93.76 - i.e. +2.4 /
        # +3.2 points. So the number is reported as `vmaf480`, and a bar picked from it is a 480p
        # bar. Native-scale calibration is the separate one-off run (plan 2.4, item 2).
    except Exception as e:                                  # noqa: BLE001
        log("   vmaf observation unavailable: %s" % str(e)[:160])
        return None
    finally:
        for f in (pa, pb, log):
            try:
                os.remove(f)
            except OSError:
                pass


def _paired_ssim(ref_raw, out_raw, off, nf, workdir, tag, flat=()):
    """(min, mean, frames, below) for one constant offset - see `_ssim_series` for the sign.

    `flat` holds the indices of near-flat source frames; they are dropped here exactly as the direct
    pairing drops them, so the alignment is judged on the same frame set as the verdict that follows
    (without this a black fade dragged the aligned mean below the direct one and the search looked
    useless on files that were merely dark).
    `below` is what the frame-share test actually consumes - returning only min/mean meant a repaired
    alignment still got refused by the share count taken from the WRONG pairing.
    """
    vals = _ssim_series(ref_raw, out_raw, off, nf, workdir, tag)
    base = max(0, off)
    keep = [v for i, v in enumerate(vals) if (base + i) not in flat]
    if not keep:
        return (None, None, 0, 0)
    return (min(keep), sum(keep) / len(keep), len(keep),
            sum(1 for v in keep if v < BAD_FRAME_SSIM))


def _perframe_best(ref_raw, out_raw, nf, workdir, tag, flat=()):
    """(frames, min, mean, below) where each frame scores against the best of its +-ALIGN_PERFRAME
    neighbours, over the non-flat frames only.

    For a window whose displacement is not one constant shift. A wrong-picture defect cannot be
    rescued by this - such frames have no good neighbour - while a duplicate-frame stretch can, and
    that is precisely the shape a false frame-share refusal has (measured 2026-10-12: 0912 洞见
    scored 20 of 1199 frames below 0.85 with a 0.9974 mean by direct pairing; shifting the encode by
    ONE frame produced 22 such frames on the same content and a correct pairing produced none).
    """
    per = {}
    for off in range(-ALIGN_PERFRAME, ALIGN_PERFRAME + 1):
        vals = _ssim_series(ref_raw, out_raw, off, nf, workdir, "%sp%+d" % (tag, off))
        base = max(0, off)
        for i, v in enumerate(vals):
            j = base + i
            if j in flat:
                continue
            if v > per.get(j, -1.0):
                per[j] = v
    if not per:
        return None
    s = [per[k] for k in sorted(per)]
    return len(s), min(s), sum(s) / len(s), sum(1 for v in s if v < BAD_FRAME_SSIM)


def pin_to_e_cores(mask=None):
    """x265 tiers: restrict this process - and every child it spawns, because a process affinity
    mask is inherited - to the cores the control plane picked. Default = the E-core mask of the
    physical host (measured there: 3.51x vs 4.37x realtime when the desktop keeps the P-cores).

    The mask is a parameter, not a constant, because the control plane runs on hosts whose core
    layout differs from the one this constant was measured on (2026-10-12: the Windows VM has 26
    logical CPUs and 0x3FF0000 = CPUs 16-25 is 10 of them, i.e. 16 vCPUs were idle), and because
    the dashboard's per-core checkboxes have to reach the encoder. `--pools` must be kept in step
    with the mask by the caller: x265 will not use more threads than it is given.
    """
    m = E_CORE_MASK if mask in (None, "") else int(mask)
    try:
        k32 = ctypes.windll.kernel32
        # GetCurrentProcess() returns the PSEUDO-handle -1 (0xFFFFFFFFFFFFFFFF). With no declared
        # restype ctypes truncates it to a 32-bit int, SetProcessAffinityMask fails with
        # ERROR_INVALID_HANDLE (6), and because the old code never inspected the return value it
        # logged "E-core pinning: on" while applying NOTHING. Verified 2026-10-12 by reading the
        # mask back: the process stayed at 0x3FFFFFF (all 26 CPUs). Declare the prototype.
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        k32.SetProcessAffinityMask.restype = ctypes.c_int
        return bool(k32.SetProcessAffinityMask(k32.GetCurrentProcess(), ctypes.c_size_t(m)))
    except Exception:                                                   # noqa: BLE001
        return False


def affinity_mask() -> int:
    """The mask this process is actually restricted to (0 when it cannot be read)."""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = ctypes.c_void_p
        k32.GetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                               ctypes.POINTER(ctypes.c_size_t)]
        p, s = ctypes.c_size_t(0), ctypes.c_size_t(0)
        k32.GetProcessAffinityMask(k32.GetCurrentProcess(), ctypes.byref(p), ctypes.byref(s))
        return int(p.value)
    except Exception:                                                   # noqa: BLE001
        return 0


# ---- backend-init failures: a REFUSAL to start, not a quality verdict ----------------------------
# Measured on this machine (2026-10-14): no Intel iGPU -> `Error creating a MFX session: -9`; no AMD
# runtime -> `DLL amfrt64.dll failed to open`. Both reach the engine as a plain non-zero ffmpeg exit,
# and `FAIL ffmpeg rc=1 ...` reads like a QUALITY problem to everything downstream (the queue's panel
# offers gear remedies for those, and each attempt burns an attempt count). Recognising the SHAPE lets
# the status say what it is: the backend never started. Only messages seen in the field are listed -
# a guess would mislabel a genuine encode failure.
BACKEND_INIT_PATTERNS = {
    "qsv": ("error creating a mfx session", "cannot load libmfx", "mfx session", "mfx plugin"),
    "nvenc": ("cannot load nvcuda", "no capable devices found", "openencodesessionex failed",
              "initializeencoder failed"),
    "amf": ("amfrt64.dll", "amf failed", "cannot load amf"),
}


def backend_failure(tier, stderr):
    """(backend, line) when ffmpeg's failure is an INIT failure of `tier`'s own encoder.

    ("qsv", "Error creating a MFX session: -9") on a machine with no Intel iGPU; (None, "") for
    anything else - a genuine encode failure must keep its own, honest diagnosis.
    """
    low = (stderr or "").lower()
    if not low:
        return None, ""
    for pat in BACKEND_INIT_PATTERNS.get(tier or "", ()):
        if pat in low:
            line = next((l.strip() for l in (stderr or "").splitlines() if pat in l.lower()), "")
            return tier, (line or stderr.strip().splitlines()[0])[:200]
    return None, ""


def qsv_preset_value(name):
    """The QSV `-preset` INTEGER for a preset NAME (`veryfast`..`veryslow` -> 7..1, this build).

    All three tiers take the SAME word in `jobs.yaml` and the ENGINE translates, so a gear is portable
    across backends instead of depending on which vendor's numbering the file was written against. A
    digit is accepted as-is (0-7) for a hand-run engine.
    """
    if isinstance(name, int) and not isinstance(name, bool):
        v = name
    else:
        key = str(name if name is not None else "").strip().lower()
        if key.isdigit():
            v = int(key)
        elif key in QSV_PRESET_ENUM:
            v = QSV_PRESET_ENUM[key]
        else:
            raise ValueError("unknown qsv preset %r - use one of %s"
                             % (name, ", ".join(sorted(QSV_PRESET_ENUM,
                                                       key=lambda k: QSV_PRESET_ENUM[k]))))
    if not 0 <= v <= 7:
        raise ValueError("qsv preset must be within this build's -preset range 0-7, got %r" % (name,))
    return v


# ---- colour tags: ffprobe spells them, this build has to *parse* them ---------
# ffprobe PRINTS the alias table of the build (`bt470bg`, `bt470m`, `bt2020_10bit`…)
# while `-color_trc` & co. only PARSE the canonical spellings. Handing the printed
# string straight to the encoder kills the whole option dict before the first frame:
#     [libx265] Error setting option color_trc to value bt470bg.
#     Error applying encoder options: Invalid argument      (rc=-22, ~30 s per item)
# Measured 2026-11-29: 22 items inside one hour, every one of them a PAL-era SD source
# tagged transfer=5. `gamma28` IS H.273 value 5 (BT.470-6 System B/G) - the round trip
# reads back as `bt470bg` in the output, so this is a rename, not a quality decision.
# The sets are `ffmpeg -h full` on this build (2026-11-29, 7.x); the unit test
# re-derives them from the binary, so an ffmpeg upgrade that renames a value fails the
# test instead of 22 production items.
COLOR_ALIASES = {
    "trc": {"bt470m": "gamma22", "bt470bg": "gamma28", "bt1361": "bt1361e",
            "log": "log100", "log_sqrt": "log316",
            "iec61966_2_4": "iec61966-2-4", "iec61966_2_1": "iec61966-2-1",
            "bt2020_10bit": "bt2020-10", "bt2020_12bit": "bt2020-12"},
    "prim": {"smpte428_1": "smpte428"},
    "matrix": {},
}
COLOR_VALID = {
    "trc": frozenset((
        "bt709", "gamma22", "gamma28", "smpte170m", "smpte240m", "linear", "log100",
        "log316", "iec61966-2-4", "bt1361e", "iec61966-2-1", "bt2020-10", "bt2020-12",
        "smpte2084", "smpte428", "smpte428_1", "arib-std-b67")),
    "prim": frozenset((
        "bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "film", "bt2020",
        "smpte428", "smpte428_1", "smpte431", "smpte432", "jedec-p22", "ebu3213")),
    "matrix": frozenset((
        "rgb", "bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "ycgco", "bt2020nc",
        "bt2020_ncl", "bt2020c", "bt2020_cl", "smpte2085", "chroma-derived-nc",
        "chroma-derived-c", "ictcp", "ipt-c2")),
}
COLOR_EMPTY = frozenset(("", "unknown", "unspecified", "reserved", "n/a", "none"))


SDR_ERA_PRIMARIES = ("bt470m", "bt470bg", "smpte170m", "smpte240m", "film")
HDR_TRC = ("smpte2084", "arib-std-b67")


def contradictory_color_tags(info) -> str:
    """A one-line reason when the source's OWN tags fight each other, else "".

    Not a naming problem like `bt470bg`, and not a mixed SDR tuple (bt709 primaries + a BT.470-BG
    transfer is legal H.273 and common on PAL rips - those are copied verbatim). This is HDR/SDR
    cross-contamination: PQ/HLG on PAL-era primaries, or an RGB matrix on YUV pixels. No player can
    do anything sane with such a tuple, and copying it forward publishes a wrong master - the same
    class of irreversible mistake as the Dolby Vision profile 5 refusal, so it is SKIP'd the same way
    and handed back to the owner (external review 2 Q1).

    `bt709` primaries with PQ is deliberately NOT refused: it is rampant lazy tagging, the picture is
    still decodable, and refusing would throw away real HDR sources. HLG gets the same tolerance.

    Read off the SOURCE probe, before the filtergraph: a contradiction this engine CREATES itself
    must never be able to hide behind a SKIP, so any later stage that rewrites colour has to check
    its own output separately (external review 3 Q4).
    """
    trc = str((info or {}).get("color_trc") or "").lower()
    prim = str((info or {}).get("color_primaries") or "").lower()
    space = str((info or {}).get("color_space") or "").lower()
    if trc not in HDR_TRC:
        return ""
    # The whole tuple goes into the reason: a human has to be able to tell a genuinely broken master
    # from an edge case worth supporting later (external review 3 Q4).
    tuple_txt = "primaries=%r transfer=%r matrix=%r pix=%r" % (
        prim, trc, space, str((info or {}).get("pix") or ""))
    if prim in SDR_ERA_PRIMARIES:
        return "HDR transfer on SDR-era primaries（源标签自相矛盾）: " + tuple_txt
    if space == "gbr":
        return "HDR transfer with an RGB matrix on YUV pixels: " + tuple_txt
    return ""


def color_tag(kind, value, hdr=False):
    """One ffprobe colour field -> the spelling `-color_*` accepts, or "".

    Raises for an HDR signal whose transfer cannot be normalised: an HDR master written
    without `-color_trc` plays washed out and NO gate downstream can see it (the SSIM
    window compares decoded pictures, which are unaffected). Fail closed there, fail
    open on SDR - a dropped SDR tag costs a player guess, a dropped HDR one costs the
    picture (external review 2026-11-29 Q2).
    """
    v = (value or "").strip().lower()
    if v in COLOR_EMPTY:
        return ""
    v = COLOR_ALIASES[kind].get(v, v)
    if v in COLOR_VALID[kind]:
        return v
    if kind == "trc" and hdr:
        raise ValueError("unsupported HDR transfer characteristics %r on this ffmpeg build - "
                         "refusing to write an untagged HDR master (source needs a re-tag)"
                         % (value,))
    log("   ! colour tag %s=%r is not an encoder option on this build - dropped" % (kind, value))
    return ""


def color_metadata_args(info, tier, container="mp4"):
    """Detect 10-bit and build accurate color space / VUI parameters for photography / master preservation."""
    pix = (info.get("pix") or "").lower()
    bits = info.get("bits") or 0
    is_10bit = "10" in pix or bits == 10

    if is_10bit:
        profile = "main10"
        target_pix = "p010le" if tier in ("qsv", "nvenc") else "yuv420p10le"
    else:
        profile = "main"
        target_pix = QSV_PIX_FMT if tier == "qsv" else "yuv420p"

    c_prim = (info.get("color_primaries") or "").lower()
    c_trc = (info.get("color_trc") or "").lower()
    c_space = (info.get("color_space") or "").lower()
    c_range = (info.get("color_range") or "").lower()

    w = int(info.get("w") or 0)
    h = int(info.get("h") or 0)

    # Standard Rec.709 fallback for HD/FHD/4K if unspecified
    if not c_prim or c_prim in ("unknown", "reserved", "unspecified"):
        if w >= 1280 or h >= 720:
            c_prim = "bt709"
    if not c_trc or c_trc in ("unknown", "reserved", "unspecified"):
        if w >= 1280 or h >= 720:
            c_trc = "bt709"
    if not c_space or c_space in ("unknown", "reserved", "unspecified"):
        if w >= 1280 or h >= 720:
            c_space = "bt709"
    if not c_range or c_range in ("unknown", "unspecified"):
        if w >= 1280 or h >= 720:
            c_range = "tv"

    # ...then translate the SPELLING. ffprobe's names and this build's option names are
    # two different tables (see COLOR_VALID above); the fallback runs first so an HD file
    # still gets its Rec.709 tags instead of nothing.
    hdr = bool(info.get("mdm") or info.get("cll") or info.get("dv")
               or c_trc in ("smpte2084", "arib-std-b67"))
    c_prim = color_tag("prim", c_prim, hdr)
    c_trc = color_tag("trc", c_trc, hdr)
    c_space = color_tag("matrix", c_space, hdr)
    if c_range not in ("tv", "pc", "limited", "full"):
        c_range = ""

    args = [
        "-profile:v", profile,
        "-pix_fmt", target_pix,
        "-fps_mode", "cfr"
    ]
    # `-tag:v hvc1` is an Apple/MP4 requirement (hev1 is refused by iOS). Matroska has no use
    # for a codec tag and a hand-written one only makes the file look odd to other muxers.
    if container == "mp4":
        args[4:4] = ["-tag:v", "hvc1"]

    vui_items = []
    # The four colour tags go through `-color_*` ONLY, never repeated inside `-x265-params`:
    # x265's table spells them differently from ffmpeg's CLI table (`transfer=bt470bg` vs
    # `-color_trc gamma28`), and a value x265 does not know is dropped with
    #     [libx265] Invalid value for transfer: gamma28.
    # while the encode still returns 0 - a silently untagged master. Measured 2026-11-29:
    # `-x265-params ...transfer=gamma28` -> output `color_transfer=unknown`; the same file with
    # only `-color_trc gamma28` -> output `bt470bg`. libx265 maps `avctx->color_*` into
    # `x265_param->vui.*` itself, so there is nothing left to add here (external review 2 Q5).
    if c_prim:
        args.extend(["-color_primaries", c_prim])
    if c_trc:
        args.extend(["-color_trc", c_trc])
    if c_space:
        args.extend(["-colorspace", c_space])
    if c_range:
        args.extend(["-color_range", c_range])
    # HDR10 static metadata (2026-10-30): the probe's master luminance/gamut go to x265 verbatim.
    # 10-bit + PQ only makes it PLAYABLE; these two decide how the TV tone-maps - without them the
    # picture looks dark or the highlights clip. Only appended when actually read (an SDR source
    # gets not one meaningless default).
    if info.get("mdm"):
        vui_items.append("master-display=%s" % info["mdm"])
    if info.get("cll"):
        vui_items.append("max-cll=%s" % info["cll"])

    return args, ":".join(vui_items), is_10bit


def encode(src_local, dst_local, info, args, tier, vbps, q_off=0, plan=None):
    container = (plan or {}).get("container") or "mp4"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "warning", "-stats",
           "-i", src_local] + (TR.ffmpeg_args(plan) if plan else
                               ["-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "0"])
    color_args, x265_vui, is_10bit = color_metadata_args(info, tier, container)
    if tier == "copy":
        # Nothing to win: the video is copied bit-for-bit, which is the strongest possible
        # answer to "same picture quality" and the smallest file that still plays everywhere.
        cmd += ["-c:v", "copy"]
    elif tier == "nvenc":
        cmd += ["-c:v", "hevc_nvenc", "-preset", args.nvenc_preset, "-tune", "hq", "-rc", "vbr",
                "-cq", str(max(1, args.cq - q_off)), "-b:v", "0",
                # efficiency knobs verified accepted by this build (multipass 2pass-full and
                # weighted_pred are REJECTED here)
                "-spatial-aq", "1", "-temporal-aq", "1", "-rc-lookahead", "32",
                "-b_ref_mode", "middle", "-bf", "4", "-g", "240"]
    elif tier == "qsv":
        # Intel Quick Sync (Batch 4b-1). Two things are deliberately NOT copied from the x265 line:
        # there is no `-crf` (quality is `-global_quality`, a different scale - see QSV_PRESET_ENUM's
        # note), and `-pix_fmt` has to be nv12 further down. `-preset` is an INTEGER here, translated
        # from the same words the other tiers accept.
        cmd += ["-c:v", "hevc_qsv", "-preset", str(qsv_preset_value(args.qsv_preset)),
                "-global_quality", str(max(1, int(args.qsv_quality) - q_off))]
    else:
        x265_params = "pools=%d" % args.pools
        if x265_vui:
            x265_params += ":" + x265_vui
        cmd += ["-c:v", "libx265", "-preset", args.x265_preset, "-crf", str(max(1, args.crf - q_off)),
                "-x265-params", x265_params]
    if tier not in ("copy", "qsv") and vbps > 0:
        # Hard ceiling at the source's own video bitrate: the output physically cannot grow.
        # QSV is excluded because whether MaxKbps binds in its ICQ mode (`-global_quality`) depends on
        # the driver's MFX version - a hardware question this machine cannot answer (Batch 4b-2
        # measures it). The POST-ENCODE assertion below still refuses any output that grew, so
        # "never bigger" keeps its gate on every tier; QSV just gets refused after the encode instead
        # of being capped during it.
        cmd += ["-maxrate", str(int(vbps * SIZE_CEIL)), "-bufsize", str(int(vbps * SIZE_CEIL * 2.5))]
    if tier != "copy":
        cmd += color_args
    else:
        # 2026-10-30（顾问轮次 2：格式审查发现的实现脱节）：`-tag:v hvc1` 挂在 color_args 里，
        # 而 color_args 在 copy 档被整段跳过 —— 于是「只换封装 / 只转音频」的 HEVC 源被 MP4 muxer
        # 默认写成 `hev1`：iPad 拒播，而且下次扫描因 codec_tag != hvc1 永远命不中「已达标跳过」判据。
        # video_tag_args 对 H.264 源安全返回 []（hvc1 标签套在 avc1 轨上会被 muxer 直接拒绝）。
        cmd += TR.video_tag_args(plan or {"container": container},
                                 expect_vcodec=info.get("vcodec") or "")
    if plan is not None:
        pass        # per-track audio args already came from TR.ffmpeg_args(plan)
    elif info["acodec"] in ("aac", "mp4a", ""):
        cmd += ["-c:a", "copy"]
    else:
        # AAC at the SOURCE's own bitrate: a fixed 256k added ~128 kbps for no audible gain on
        # this library's 128k mp3 sources, which by itself cancelled the video saving.
        abr = args.audio or ("%dk" % match_audio_kbps(src_local))
        cmd += ["-c:a", "aac", "-b:a", abr, "-ac", "2"]
    cmd += TR.ffmpeg_mux_args(plan) if plan else ["-movflags", "+faststart"]
    cmd += [dst_local]
    t0 = time.time()
    r = run_watched(cmd, dst_local)
    return r, time.time() - t0



def decode_check(path):
    """Full decode pass. The only check that proves the payload is not truncated/corrupt."""
    r = run([FFMPEG, "-v", "error", "-i", path, "-f", "null", "-"], timeout=14400)
    return r.returncode == 0, (r.stderr or "").strip()[:300]


# ---------------------------------------------------------------- per file

def dst_path_for(src, container="mp4"):
    """In-place: the SAME name when the extension already matches the target container
    (the share is case-sensitive), else `<stem><container ext>`.

    `container` arrived with the carry-over work (2026-10-24): the fidelity policy writes
    Matroska, and a `.mp4` source therefore becomes `<stem>.mkv` instead of being replaced
    by a same-named MP4 that would have dropped its subtitles and fonts.
    """
    return TR.out_path_for(src, container)


def space_reclaim_source(info, src):
    """The conversion's ONLY remaining job is reclaiming disk: the PICTURES already play everywhere.

    H.264 in an mp4-family container is the combination an iPad and an Android phone decode natively.
    AUDIO deliberately does not enter into this: `encode()` re-encodes any non-AAC track to AAC in the
    same pass (`-c:a aac -b:a <source kbps>`, the branch just below), so an mp3/mp2 track is fixed no
    matter which picture bar applies - it must not be a reason to hold the PICTURE to 0.995, which is
    the bar the size ceiling makes unreachable (owner 2026-10-25: 「把音轨转 AAC 后也按二档跑」).
    A source that needs the picture re-decoded (VP9/AV1) or the container rebuilt (mkv) is NOT this
    class: there the conversion is a playability fix and keeps the strict bar.
    """
    if info["vcodec"] not in ("h264", "avc1"):
        return False
    return os.path.splitext(src)[1].lower() in (".mp4", ".m4v", ".mov")


def already_hevc(src, info, container="mp4"):
    """Self-describing resume test.

    MP4 is self-describing through `hvc1` (the Apple gate). Matroska is not: a Matroska
    HEVC track reports an empty codec tag, so the container itself is the evidence - a
    `.mkv` holding HEVC has already been through this engine (it is the only thing that
    writes `.mkv` here).
    """
    if info["vcodec"] != "hevc":
        return False
    if container == "mp4":
        return info["tag"] == "hvc1"
    return os.path.splitext(src)[1].lower() == TR.suffix_for(container)


def process(src, args, dest=None, origin=None):
    container = (getattr(args, "container", None) or "mp4").lower()
    # `--dest` takes a FILE path. Refuse a directory HERE, before the encode: the install stage
    # notices on its own, but only after a full encode has been paid for (measured 2026-11-01: one
    # wasted 90 s on a clip, an hour on a real episode).
    if dest and os.path.isdir(dest):
        return ("FAIL install target is a directory: %s (`--dest` wants a file path)" % dest), None
    info = probe(src)
    if not info:
        return "FAIL unreadable", None
    if info["dur"] < 1.0:
        return "FAIL stub (%.1fs) - needs a re-download, not a transcode" % info["dur"], None
    live = dest or dst_path_for(src, container)
    redo_playable = False    # True once we know this run is re-doing a file that ALREADY plays

    # A row the control plane queued as `kind="audio"`: the VIDEO is already what we ship, only the
    # audio track is not AAC. The product promise is HEVC(hvc1) + AAC, so that row has real work to
    # do - and the copy tier's answer ("SKIP already HEVC hvc1") is exactly wrong for it. `--overwrite`
    # is how the control plane says "the video is fine but this file still needs the run"; without it
    # 3 rows were filed as `done` with their AC3/MP3/PCM tracks untouched (measured 2026-10-28 on
    # Z:\Temporary\短视频\_io-test, docs of hevc-transcode §10.149).
    audio_only_remux = bool(getattr(args, "overwrite", False)) \
        and (info.get("acodec") or "") not in ("aac", "mp4a", "")
    if audio_only_remux:
        log("   audio-only run: video is %s %s, audio is %s -> re-muxing the audio to AAC"
            % (info["vcodec"], info["tag"], info["acodec"]))
    if already_hevc(src, info, container) and info["pix"] in ("yuv420p",) \
            and not T.unusable_timeline(info, src)[0] and not audio_only_remux:
        # Already converted. Only worth touching if the ORIGINAL is available and the current
        # file is BIGGER than it: that is precisely the old settings' damage (a fixed cq27 above
        # the source's own quality plus a fixed 256k audio). A file that is already smaller than
        # its original is left alone, which makes the whole run naturally idempotent.
        if not (origin and os.path.exists(origin)):
            return "SKIP already HEVC hvc1", None
        o_size = os.path.getsize(origin)
        if info["size"] <= o_size * 0.99:
            return "SKIP already HEVC hvc1 (%.0f MB <= original %.0f MB)" % (
                info["size"] / 1e6, o_size / 1e6), None
        log("   re-doing from the original: live %.0f MB > original %.0f MB" % (
            info["size"] / 1e6, o_size / 1e6))
        # A re-do replaces a file that already plays on iPad + Android; its only purpose is to
        # reclaim the old settings' bloat, so it earns the relaxed mean bar (owner decision,
        # SSIM_MEAN_MIN_REDO) - but only when the live file really is playable end to end
        # (HEVC hvc1 video, which the branch above guarantees, plus AAC audio).
        redo_playable = info["acodec"] in ("aac", "mp4a")
        if not redo_playable:
            log("   re-do of a file whose audio is %s (not playable) - the normal bar applies"
                % (info["acodec"] or "none"))
        src, info = origin, probe(origin)
        if not info:
            return "FAIL original unreadable", None

    # ---- policy: classify the source, then work only on the requested tier (if any) ----------
    vbps = src_video_bps(src, info)
    bpp = bpp_of(info, vbps)
    tier = tier_for_bpp(bpp)
    forced = getattr(args, "force_tier", None)
    if forced:
        # An explicit override, but never a silent one, and never one that breaks playability:
        #   * copy on a VP9/AV1 source would ship an MP4 whose video iOS cannot decode;
        #   * a re-encode of a file that already plays (HEVC hvc1) is the `--overwrite` decision.
        if forced == "copy" and info["vcodec"] not in ("h264", "avc1", "hevc"):
            return "SKIP force-tier copy refused: %s source cannot play on iOS" % info["vcodec"], None
        if forced != "copy" and info["vcodec"] == "hevc" and info["tag"] == "hvc1"                 and not T.unusable_timeline(info, src)[0]:
            return "SKIP force-tier re-encode refused: already HEVC hvc1 (use --overwrite)", None
        log("   force-tier %s (bpp rule said %s)" % (forced, tier))
        tier = forced
    elif (container == "mp4" and (info.get("vcodec") or "") == "hevc"
          and (info.get("tag") or "") != "hvc1" and info.get("pix") in ("yuv420p",)
          and not T.unusable_timeline(info, src)[0]):
        # 顾问 Q-17（2026-10-30）：这一项唯一不达标的地方就是 codec_tag 是 `hev1` ——
        # 那是旧版 copy 档漏写 `-tag:v hvc1` 留下的产物（实测量级：io 车道历史只跑过 3 个文件，
        # 不值得为它在队列层新增一动作类型）。为改一个标签重编整片是拿几十分钟换五秒钟的活：
        # 降到 copy 档就走 `-c:v copy -tag:v hvc1`，无损重封装后原子替换，SSIM 门禁也不需要
        # （画面位等同），结构回读 + 全景解码仍然照跑。
        log("   codec_tag is %r, everything else is fine -> in-place remux to hvc1 (no re-encode)"
            % (info.get("tag") or ""))
        tier = "copy"
    elif args.tier and args.tier != tier:
        return "SKIP classified %s (run wants %s)" % (tier, args.tier), None
    expect_vc = "hevc" if tier != "copy" else (info["vcodec"] or "h264")
    log("   tier=%s bpp=%.4f src_video=%.0f kbps %sx%s@%.0f %s" % (
        tier, bpp, vbps / 1000, info["w"], info["h"], src_fps(info), os.path.basename(src)[:46]))

    # ---- carry-over plan: every audio track, every subtitle, every font attachment ---------
    # Read from the source, not from the filename: how many tracks a file has is a property of
    # the file. MP4 = AAC + mov_text (lossy but plays everywhere); MKV = bit-exact copy of every
    # audio/subtitle/attachment (owner decision 2026-10-24: MP4 stays the default, Matroska is
    # the explicit fidelity mode).
    tjs = TR.probe(src)
    if not tjs:
        return "FAIL unreadable (track probe)", None
    # 2026-10-30（顾问 Q-06 Option A）：Dolby Vision 源一律不裸编。
    # Profile 5 用专有 IPT-PQ-C2 色彩空间，libx265 完全不看 RPU → 画面严重偏绿/偏紫，
    # 而安装成功后会删掉源档 —— 这是不可逆的内容损坏，不是画质取舍。交回业主决定
    # （保真 MKV / 放弃转换），并把 profile 写进理由里，别让人再去翻日志。
    if info.get("dv"):
        return ("SKIP unsupported: dolby vision (profile %s) - 需人工决定（建议保真 MKV 或保留原档）"
                % info["dv"]), None
    # 源标签自相矛盾（PQ/HLG + PAL 时代 primaries，或 RGB 矩阵）不是命名问题，是两套世界塞进一个元组：
    # 照样编出去只会发布一个错的母版，且装好后源档即被删除 —— 与 DV profile 5 同类，交回业主。
    bad_tags = contradictory_color_tags(info)
    if bad_tags:
        return ("SKIP unsupported: %s - 需人工决定（建议先重打标签再转）" % bad_tags), None
    plan = TR.plan(tjs, container=container, policy={
        "audio": "copy" if container == "mkv" else "aac",
        "downmix_51": bool(getattr(args, "audio_downmix", False)),
        "subs": getattr(args, "subs", None) or "carry",
    })
    log("   carry: %d audio (%s), %d subtitle (%s), %d attachment(s), %d chapter(s)" % (
        len(plan["audio"]), "copy" if container == "mkv" else "aac",
        len(plan["subtitles"]), "copy" if container == "mkv" else "mov_text",
        len(plan["attachments"]), plan["chapters"]))
    for w in plan["warnings"]:
        log("   NOTE: %s" % w)
    for s in plan["subs_skipped"]:
        log("   NOTE: subtitle %s (%s) skipped: %s" % (
            s["src_index"], s["src_codec"], s["reason"]))
    # 2026-10-30（顾问 Q-07 Option B）：图形字幕进不了 MP4 时**拦下整项**，不静默丢弃。
    # 装好之后源档会被删除，丢字幕是不可逆的内容损失 —— 必须让人选择"改走 MKV 保真模式"或"明确放弃"。
    if plan.get("subs_needs_decision"):
        return ("SKIP needs decision: %d bitmap subtitle track(s) (%s) cannot be carried into %s "
                "- 改用保真 MKV，或明确同意丢弃图形字幕"
                % (len(plan["subs_needs_decision"]),
                   ",".join(sorted({s["src_codec"] for s in plan["subs_needs_decision"]})),
                   container.upper())), None

    os.makedirs(STAGE, exist_ok=True)
    tag = hashlib.sha1(src.encode("utf-8")).hexdigest()[:12]
    loc_src = os.path.join(STAGE, tag + "_src" + os.path.splitext(src)[1].lower())
    loc_out = os.path.join(STAGE, tag + "_out" + plan["ext"])
    remote_tmp = live + ".new" + plan["ext"]
    for p in (loc_src, loc_out):
        if os.path.exists(p):
            os.remove(p)
    origin_used = bool(origin and os.path.abspath(src) == os.path.abspath(origin))
    try:
        if os.path.exists(remote_tmp):
            os.remove(remote_tmp)

        # 1. fetch the source to local disk
        n_in = copy_remote_to_local(src, loc_src, expect_size=info["size"] or None)
        # 2. encode (with a bounded quality ladder: if the sampled window cannot clear the SSIM
        #    bar at the tier's default setting, raise the quality and try once more)
        attempt, q_off, el = 0, 0, 0.0
        while True:
            attempt += 1
            r, el = encode(loc_src, loc_out, info, args, tier, vbps, q_off, plan)
            if r.returncode != 0 or not os.path.exists(loc_out):
                # A backend that never STARTED is not a bad encode (Batch 4b-1): say so, so the queue
                # records "backend unavailable" instead of offering quality remedies for an item whose
                # pictures were never the problem.
                which, line = backend_failure(tier, r.stderr)
                if which:
                    return "FAIL backend %s unavailable: %s" % (which, line), None
                return "FAIL ffmpeg rc=%s %s" % (r.returncode, (r.stderr or "").strip()[-300:]), None
            # 3. verify the LOCAL output (structural + full decode)
            ok, msg = TR.verify(plan, tjs, TR.probe(loc_out), expect_vc)
            if ok and plan["container"] == "mp4" and T.flat_timing(T.probe(loc_out) or {}, loc_out):
                ok, msg = False, "flat composition offsets survived (ctts<=1 on a B-frame stream)"
            if ok:
                # The carry-over promise is only real if the copied payloads are the SAME bytes.
                same, smsg = TR.copy_streams_intact(plan, loc_src, loc_out)
                if not same:
                    ok, msg = False, "carry-over: " + "; ".join(smsg[:3])
            if not ok:
                return "FAIL verify: %s" % msg, None
            if DECODE_CHECK and not args.no_decode_check:
                ok, msg = decode_check(loc_out)
                if not ok:
                    return "FAIL decode pass: %s" % msg, None
            # 3b. the two policy gates that make "same look, never bigger" a fact and not a hope:
            #     a per-frame SSIM of a sampled window against the source, and a hard assertion
            #     that the output video bitrate did not exceed the source's.
            ssim_note, growth = "copy (video bit-identical)", 100.0
            if tier != "copy":
                lo, mean, nfr, irreg, sstat = ssim_vs_source(loc_src, loc_out, info, STAGE, tag)
                obps = out_video_bps(loc_out, info["dur"])
                growth = 100.0 * obps / vbps if vbps else 0.0
                if irreg:
                    # The source's timeline is irregular: frame pairing is meaningless, so there is
                    # no picture verdict to apply. Reported, not swallowed, and the other gates
                    # (structure, full decode, frame count, size ceiling) still carry the item.
                    ssim_note = irreg
                    log("   NOTE: %s" % ssim_note)
                    if vbps and obps > vbps * SIZE_CEIL:
                        return "FAIL size: output %.0f kbps > source %.0f kbps (%.1f%%)" % (
                            obps / 1000, vbps / 1000, growth), None
                    # No picture verdict here, but the floor still applies: a source with a hole in
                    # its timeline can be perfectly good to convert and still not worth converting.
                    fr = floor_refusal(info, loc_out, growth, ssim_note)
                    if fr:
                        return fr
                    break
                if not nfr:
                    derr = (sstat or {}).get("decode_error")
                    return "FAIL ssim: no frames compared%s" % (
                        " - " + derr[:300] if derr else ""), None
                ssim_note = "ssim min %.4f mean %.4f (%d frames)%s" % (
                    lo, mean, nfr, "" if not q_off else " at quality+%d" % q_off)
                if (sstat or {}).get("align_note"):
                    # Information only - the bars below are applied AT THESE ALIGNED NUMBERS. This
                    # used to arrive in the `irreg` slot and therefore skip the whole picture verdict
                    # (measured 2026-10-11: the canary and two x265 items were accepted that way
                    # with the mean bar never enforced at all).
                    log("   NOTE: %s" % sstat["align_note"])
                    ssim_note += " ; " + sstat["align_note"]
                if (sstat or {}).get("vmaf"):
                    v = sstat["vmaf"]
                    log("   vmaf480 (observe-only, no verdict): mean %.2f min %.2f (%d frames)"
                        % (v["mean"], v["min"], v["frames"]))
                    ssim_note += " ; vmaf480 mean %.2f min %.2f (observe-only)" % (v["mean"], v["min"])
                # The verdict is a DEFECT SHAPE, not a single frame. A systematic mismatch drops the
                # mean and puts a real share of frames below the floor; a handful of scattered low
                # frames at a healthy mean is what fades, black frames and hard cuts do to SSIM.
                # Measured on this library: good encodes 0 of 1500 frames below 0.95; the file that
                # triggered this rule 5 of 1500 below 0.85 (0.33%) at 0.98 mean; the genuine
                # decoder-defect files 44 of 1499 (2.9%) with the mean falling too.
                # The MEAN bar is 0.975 instead of 0.98 when this is a re-do of a file that already
                # plays (SSIM_MEAN_MIN_REDO) - the frame-share test below is unchanged and is what
                # actually catches a defect.
                bad_share = (sstat.get("below", 0) / float(nfr)) if nfr else 0.0
                mean_min = SSIM_MEAN_MIN_REDO if redo_playable else SSIM_MEAN_MIN
                # Owner decision 2026-10-11: the accept list releases an item from the FIRST tier to
                # the SECOND (a mean bar of 0.990) - it used to switch the mean test off entirely, so
                # an approved file could be filed at any mean whatsoever. The frame-share test is
                # still the verdict that actually catches a defect, and it applies to every item.
                approved = disp(src) in POLICY_CACHE["accept"]
                if approved and mean_min > SSIM_MEAN_MIN_FALLBACK:
                    log("   owner-released item: mean bar is the second tier %.3f (normal bar %.3f)"
                        % (SSIM_MEAN_MIN_FALLBACK, mean_min))
                    mean_min = SSIM_MEAN_MIN_FALLBACK
                systematic = bad_share > MAX_BAD_SHARE or (
                    mean is not None and mean < mean_min)
                # Owner decision 2026-10-25 - the SECOND TIER for a source that already plays
                # everywhere. Basis, measured on 用超富集植物种植金属 (1280x720@30, 1832 kbps source,
                # 96 s): crf 19 under the "never bigger" ceiling = SSIM 0.99192 at 87% of the source,
                # crf 14 under the SAME ceiling = 0.99195 (five quality steps moved the mean by
                # 0.00003, because `-maxrate` throws away every extra bit the lower CRF asks for),
                # while 0.995 needed 125% of the source's OWN bitrate - which this queue's promise
                # forbids. So for an H.264+AAC mp4 the conversion's only job is reclaiming disk, which
                # is the same situation `SSIM_MEAN_MIN_REDO` already rules on; the strict bar stays for
                # sources whose playability is the thing being fixed. The frame-share test above is
                # unchanged: a real defect is still refused at any tier.
                capped = bool(vbps) and obps >= vbps * SIZE_CEIL * CAP_BOUND_SHARE
                # ...and the same "no ladder left" logic for the FLOOR: an attempt that already
                # landed above (100 - MIN_SAVING_PCT)% of the source cannot be rescued by a higher
                # quality gear, which only spends more bits. Without this, a doomed clip burns a
                # second full pass (measured: 203 s for a 23 s 4K clip) to be floor-refused twice.
                _sv = saving_pct(info, loc_out)
                floor_capped = bool(_sv and _sv[0] < MIN_SAVING_PCT)
                second_tier = False
                if (systematic and mean is not None and bad_share <= MAX_BAD_SHARE
                        and mean >= SSIM_MEAN_MIN_FALLBACK and space_reclaim_source(info, src)):
                    second_tier, systematic = True, False
                    note = ("second tier %.3f: the source already plays everywhere, so this is a "
                            "space-reclaim job (mean %.4f, %s%.0f%% of the source video)"
                            % (SSIM_MEAN_MIN_FALLBACK, mean,
                               "capped " if capped else "", growth))
                    log("   " + note)
                    ssim_note += " ; " + note
                # Name the criterion that ACTUALLY failed, at the bar that applied to this item.
                # Both tests used to print the same "mean X < bar Y" template, so a frame-share
                # refusal was reported as a mean one - and "mean 0.9972 < bar 0.995" was written into
                # the ledgers and then read as fact (measured 2026-10-12 on 0912 洞见: 20 of 1199
                # frames below 0.85 at a healthy mean, refused by the SHARE test). The distinction
                # decides the fix: a mean shortfall answers to a higher CRF, a frame-share defect
                # does not, so a wrong label sends the owner to the wrong knob.
                why = ""
                if mean is not None and mean < mean_min:
                    why = "mean %.4f < bar %.3f" % (mean, mean_min)
                if bad_share > MAX_BAD_SHARE:
                    why += "%s%.2f%% of frames below %.2f (%d of %d)" % (
                        ", " if why else "", 100.0 * bad_share, BAD_FRAME_SSIM,
                        sstat.get("below", 0), nfr)
                if systematic:
                    if q_off < QUALITY_STEPS and (attempt == 1) and not capped and not floor_capped:
                        q_off = QUALITY_STEPS
                        log("   quality gate: %s - retrying at quality+%d" % (why, q_off))
                        continue
                    # Name the wall. For an already-playable source the second tier has ALREADY been
                    # offered (the branch above), so a refusal here means even 0.990 was missed - and
                    # the production record says the gear ladder cannot fix it: 194 of 202 files with
                    # two measured rounds moved by < 0.0015, i.e. the ceiling ate the extra bits.
                    tail = ""
                    if space_reclaim_source(info, src) and bad_share <= MAX_BAD_SHARE:
                        tail = (" ; the second tier %.3f was not met either%s - no gear change can "
                                "move this class (owner 2026-10-25)"
                                % (SSIM_MEAN_MIN_FALLBACK,
                                   " (output already at the ceiling: %s%.0f%% of the source video)"
                                   % ("capped " if capped else "", growth)))
                    return ("FAIL quality: %s - systematic: %s%s%s"
                            % (ssim_note, why, tail,
                               " (re-do of an already playable file)" if redo_playable else "")), None
                if lo is not None and lo < SSIM_TARGET:
                    log("   %d scattered frame(s) below %.2f (%.2f%% of the window) with a healthy "
                        "mean - treated as fades/black, not a defect"
                        % (sstat.get("below", 0), BAD_FRAME_SSIM, 100.0 * bad_share))
                if vbps and obps > vbps * SIZE_CEIL:
                    return "FAIL size: output %.0f kbps > source %.0f kbps (%.1f%%)" % (
                        obps / 1000, vbps / 1000, growth), None
                # 3c. The publish-worthiness floor. Deliberately AFTER the quality gates: an item is
                # refused for being pointless only once it is known to be GOOD (a bad encode is a
                # FAIL and answers to retry/park; a pointless one is a SKIP and answers to nobody).
                # `tier != "copy"` is the enclosing branch - a remux is never floor-refused.
                fr = floor_refusal(info, loc_out, growth, ssim_note)
                if fr:
                    return fr
                log("   %s  %.1f%% of source video" % (ssim_note, growth))
            break
        # 4. upload under a temp name
        if args.keep_local:
            return "ok", {"sha256": "", "bytes": os.path.getsize(loc_out), "src_bytes": n_in,
                          "src_mb": round(info["size"] / 1e6, 1),
                          "out_mb": round(os.path.getsize(loc_out) / 1e6, 1),
                          "ratio": round(100.0 * os.path.getsize(loc_out) / max(info["size"], 1), 1),
                          "tier": tier, "bpp": round(bpp, 4), "video_pct": round(growth, 1),
                          "ssim": ssim_note + " [LOCAL ONLY - not uploaded]", "encode_s": round(el, 1)}
        # 4-5. upload under a temp name, then read the share copy back and compare.
        # The read-back is not ceremony: RaiDrive can return from a write with NO error while the
        # remote file is a fraction of the local one (measured: 12.5 MB of 403 MB), and its own
        # "operation didn't complete within specific time limit" toast arrives afterwards. So a
        # mismatch is retried rather than reported straight away.
        h_loc, n_loc = _sha_local(loc_out)
        # 抽样指纹（首/中/尾各 8 MB）—— 与共享盘上的副本比对，不再整文件回读。
        # `_sha_sample` 返回 (指纹, size, 实读字节)；这里只留指纹与实读字节，size 用 n_loc 自己那份。
        smp_loc, _smp_size, smp_n = _sha_sample(loc_out, n_loc, "encoded output")
        last = ""
        bypassed = False
        for up in range(1, 3):
            if not copy_local_to_remote(loc_out, remote_tmp):
                last = "FAIL upload"
                time.sleep(10 * up)
                continue
            # ③ 无缓冲回读：窗口读绕开 Windows 缓存，问的是服务器上真有的字节。
            try:
                h_rem, n_rem, bypassed = _sha_remote_sample_nocache(remote_tmp, n_loc,
                                                                   "uploaded temp")
            except OSError as e:
                last = "FAIL read-back: %s" % e
                log("   ! %s (upload %d) - retrying" % (last, up))
                try:
                    os.remove(remote_tmp)
                except (OSError, MemoryError):
                    pass
                time.sleep(10 * up)
                continue
            if (h_rem, n_rem) == (smp_loc, smp_n):
                break
            last = "FAIL read-back mismatch local=%s/%d remote=%s/%d" % (
                smp_loc[:12], smp_n, h_rem[:12], n_rem)
            log("   ! %s (upload %d) - retrying" % (last, up))
            try:
                os.remove(remote_tmp)
            except (OSError, MemoryError):
                pass
            time.sleep(10 * up)
        else:
            return last, None
        # ① 尾部实包解码：在共享盘上那份「即将被装成正式文件」的副本上真解末尾几秒。
        #    抽样指纹证明的是「这几个窗口的字节对」，尾部解码证明的是「物理末尾真的能解」——
        #    §10.161 那 6 起截断上传正是前者过了、后者没查。
        tail_msg = "tail gate skipped (--no-tail-gate)"
        if TAIL_GATE:
            tail_ok, tail_msg = tail_decode_gate(remote_tmp, info.get("dur") or 0.0)
            if not tail_ok:
                try:
                    os.remove(remote_tmp)
                except OSError:
                    pass
                return "FAIL install gate: %s" % tail_msg, None
            log("   gate: %s%s" % (tail_msg,
                                   "" if bypassed else " (cache bypass refused - buffered read)"))

        # 6. TWO-PHASE COMMIT: quarantine -> publish -> verify, and the original is NEVER deleted.
        #
        #    (a) whatever occupies the target name is moved into `.transcode_trash/<date>/` on the
        #        SAME volume (an inode rename: 0 bytes copied, 0 network IO, reversible);
        #    (b) the verified staging file takes its place;
        #    (c) if (b) or any post-install gate fails, (a) is rolled back.
        #    Nothing here calls os.remove() on an original any more: the ONLY thing that deletes one
        #    is purge_trash(), TRASH_TTL_HOURS later, and never when it is the last copy (§10.161).
        quarantined = []                     # [(trash path, original path)]
        targets = [live] if os.path.abspath(live) == os.path.abspath(src) else []
        if not targets and os.path.exists(live):
            # A DIRECTORY on the target name is not something to move aside: `--dest` takes a file
            # path, so this is a mis-called run, and quietly renaming the owner's directory into the
            # quarantine (measured 2026-11-01 14:18, an empty `out/`) hides the mistake instead of
            # reporting it.
            if os.path.isdir(live):
                return ("FAIL install refused: %s exists and is a directory - `--dest` wants a file "
                        "path, nothing was replaced" % live), None
            targets = [live]                 # an older output already sitting on the target name
        for t in targets:
            if origin_used and os.path.abspath(t) == os.path.abspath(src):
                continue                     # the snapshot origin is the archive: never move it
            try:
                quarantined.append((move_to_trash(t, live, note="pre-publish"), t))
            except OSError as e:
                return ("FAIL install refused: %s could not be moved into %s (%s) - nothing was "
                        "replaced" % (os.path.basename(t), TRASH_DIRNAME, str(e)[:120])), None

        def _rollback(why):
            """Put every quarantined original back (removing the half-published file first)."""
            for trash_path, original in reversed(quarantined):
                restore_from_trash(trash_path, original)
            return why

        ok, how, why = publish_staged(remote_tmp, live, loc_out)
        if not ok:
            return _rollback("FAIL install: %s" % why), None
        if how == "direct-write":
            try:
                os.remove(remote_tmp)        # the phantom staging name, if the share still lists it
            except OSError:
                pass
        back = probe(live)
        # copy 档也要查 hvc1：HEVC 源走 copy 时标签同样必须落成 hvc1（否则 iOS 拒播 + 幂等判据失效）
        tag_needed = (plan["container"] == "mp4"
                      and (tier != "copy" or (info.get("vcodec") or "").lower() == "hevc"))
        if not back or back["vcodec"] != expect_vc \
                or (tag_needed and back["tag"] != "hvc1") \
                or abs(back["dur"] - info["dur"]) > max(1.0, info["dur"] * 0.01):
            return _rollback("FAIL read-back probe: %s"
                             % (back and (back["vcodec"], back["tag"], back["dur"]),)), None
        ok, msg = TR.verify(plan, tjs, TR.probe(live), expect_vc)
        if not ok:
            return _rollback("FAIL post-replace gate on share: %s" % msg), None
        # Metadata can lie on this share. RaiDrive/Dokan serves CACHED attributes, and a rename did
        # not actually land for one file while every metadata probe insisted it had: the run
        # reported "ok 1085 MB -> 478 MB" and the live file was still the H.264 original afterwards,
        # with nothing anywhere reporting an error. So read the installed file back and compare its
        # hash with what we encoded - the only check that cannot be served from a cache.
        try:
            h_back, n_back, back_bypass = _sha_remote_sample_nocache(live, n_loc, "installed file")
        except OSError as e:
            return _rollback("FAIL install verify: cannot read the installed file back: %s" % e), None
        if (h_back, n_back) != (smp_loc, smp_n):
            return _rollback("FAIL install verify: the live file is NOT the encode we made "
                             "(live %s/%d bytes vs ours %s/%d) - the replace did not land"
                             % (h_back[:12], n_back, smp_loc[:12], smp_n)), None
        # The source leaves the library the same way: into the quarantine, not into nothing. A move
        # that fails here is NOT a failure of the item - the new file is verified and the original is
        # still intact, which is an extra copy, never a loss.
        retired = []
        if not origin_used and not getattr(args, "keep_source", False) \
                and os.path.abspath(live) != os.path.abspath(src) and os.path.exists(src):
            try:
                retired.append(move_to_trash(src, live, note="post-install"))
            except OSError as e:
                log("   ! NOTE: the source is still at %s (quarantine move failed: %s) - the "
                    "installed file is verified, so this is an extra copy, not a loss"
                    % (disp(src), str(e)[:80]))
        return "ok", {"sha256": h_loc, "bytes": n_loc, "src_bytes": n_in,
                      "src_mb": round(info["size"] / 1e6, 1),
                      "out_mb": round(n_loc / 1e6, 1),
                      "ratio": round(100.0 * n_loc / max(info["size"], 1), 1),
                      "tier": tier, "bpp": round(bpp, 4), "video_pct": round(growth, 1),
                      "ssim": ssim_note, "encode_s": round(el, 1),
                      # 安装段回执：怎么装的、原件在哪、缓存绕过是否真的生效、尾部解码窗口。
                      "install": {"how": how, "tail": tail_msg,
                                  "cache_bypass": bool(bypassed and back_bypass),
                                  "quarantine": [os.path.basename(p)
                                                 for p, _ in quarantined]
                                                + [os.path.basename(p) for p in retired]}}

    finally:
        for p in (loc_src, loc_out):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        # ... and the gate's own artefacts (window raws, pairs, VMAF, stats logs): they are named
        # with this item's tag or this pid, and leaving them behind is what filled the stage dir.
        purge_item_artifacts(tag)


def collect(root):
    out = []
    for dp, dns, fn in os.walk(root):
        # The quarantine is full of VIDEO_EXT files with their original names: walking into it
        # would re-enqueue every original this engine just retired (and, on a hand-run, encode it
        # back into the library it came from).
        dns[:] = [d for d in dns if d != TRASH_DIRNAME]
        for f in fn:
            if os.path.splitext(f)[1].lower() in VIDEO_EXT and ".part." not in f \
                    and "_src" not in f and ".new." not in f:
                out.append(os.path.join(dp, f))
    return sorted(out)


def build_parser():
    """The engine's command line, in ONE place.

    Split out of `main()` in Batch 5a so `capabilities()` can read the REAL parser back instead of
    keeping a second, hand-written list of the flags this build supports. That duplicate is exactly
    how a cross-repository contract rots: drop `--work-dir` and the copy still says it is there.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--cq", type=int, default=CQ_NVENC, help="nvenc tier quality (measured default 30)")
    ap.add_argument("--crf", type=int, default=CRF_X265, help="x265 tier quality (measured default 24)")
    ap.add_argument("--x265-preset", default=X265_PRESET)
    ap.add_argument("--pools", type=int, default=X265_POOLS, help="x265 threads (match the affinity mask)")
    ap.add_argument("--lock-tag", default="",
                    help="lock name suffix (run-<tag>.lock) so a second worker of the SAME tier can "
                         "encode concurrently on its own core set; empty = use the tier name")
    ap.add_argument("--affinity-mask", default="0x%X" % E_CORE_MASK,
                    help="hex CPU mask for the x265 tier (default = the E-core mask); the mask is "
                         "inherited by the ffmpeg children and must agree with --pools")
    ap.add_argument("--stage-dir", default=None,
                    help="scratch directory for this run (default <work-dir>/stage). The ledger, the "
                         "locks and the policy file stay in --work-dir - only the disposable "
                         "per-item scratch moves, so the dashboard can point it at a roomier drive.")
    ap.add_argument("--work-dir", default=None,
                    help="work root for this run: ledger.jsonl, gate_policy.json and run-*.lock "
                         "(default %s, this file's compiled-in constant, so a hand-run engine is "
                         "unchanged). An explicit value moves ALL of them." % WORK)
    ap.add_argument("--tier", choices=["copy", "nvenc", "x265", "qsv"],
                    help="only touch files classified into this tier (run tiers separately). `qsv` is "
                         "never chosen by the bpp rule - it is a BACKEND the control plane selects, "
                         "and it needs --qsv-quality/--qsv-preset (no measured default yet)")
    ap.add_argument("--force-tier", choices=["copy", "nvenc", "x265", "qsv"], default=None,
                    help="override the bpp classification for this run instead of skipping the "
                         "file (the control plane needs it: an owner decision can say a LEAN "
                         "source is still worth re-encoding, and `--tier x265` would otherwise "
                         "refuse every lean file it disagrees about). Two guards stay in place: "
                         "copy is refused for a source iOS cannot play (VP9/AV1), and a re-encode "
                         "is refused for a file that is already HEVC hvc1.")
    ap.add_argument("--origin-root", default=None,
                    help="tree holding the PRE-CONVERSION originals (e.g. a snapshot); a file that "
                         "is already HEVC and BIGGER than its original is re-done from that "
                         "original, and the original is never modified or deleted")
    ap.add_argument("--audio", default=None,
                    help="audio bitrate; default = the SOURCE's own bitrate (never a fixed 256k)")
    # --- carry-over (2026-10-24): every audio track, every subtitle, every font attachment ---
    # MP4 stays the default (owner decision: "opens anywhere" beats "keeps the styling");
    # Matroska is the explicit fidelity mode, where audio/subtitles/attachments are COPIED.
    ap.add_argument("--container", choices=["mp4", "mkv"], default="mp4",
                    help="mp4 = plays everywhere (AAC audio + mov_text subtitles); mkv = fidelity "
                         "mode (all audio/subtitle/attachment streams copied bit-exactly, but iOS' "
                         "native player cannot open Matroska)")
    ap.add_argument("--audio-downmix", action="store_true",
                    help="downmix multichannel audio to stereo AAC (the 'compatible stereo' opt-out; "
                         "the default keeps the source's channel layout - 5.1 stays 5.1)")
    ap.add_argument("--subs", choices=["carry", "text_only", "drop"], default="carry",
                    help="subtitle policy: carry (default), text_only (skip bitmap subtitles even in "
                         "matroska), drop (no subtitles at all)")
    ap.add_argument("--nvenc-preset", default=NVENC_PRESET)
    ap.add_argument("--qsv-quality", type=int, default=None,
                    help="Intel QSV quality (`-global_quality`). NO DEFAULT ON PURPOSE: the scale is "
                         "neither x265's crf nor nvenc's cq, and it has not been measured on real "
                         "Intel hardware yet (Batch 4b-2) - a run without it REFUSES instead of "
                         "inventing a number")
    ap.add_argument("--qsv-preset", default=None,
                    help="Intel QSV speed dial, one of %s (this build maps them to -preset 7..1). No "
                         "default for the same reason as --qsv-quality"
                         % "/".join(sorted(QSV_PRESET_ENUM, key=lambda k: QSV_PRESET_ENUM[k])))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default=None, help="substring filter")
    ap.add_argument("--path", default=None,
                    help="convert this ONE file instead of the library tree (its tier is still "
                         "chosen by the same bpp rule); pair with --dest to install it elsewhere")
    ap.add_argument("--dest", default=None,
                    help="install the result at this exact path (default: next to the source)")
    ap.add_argument("--keep-source", action="store_true",
                    help="never delete the source file after a verified install")
    ap.add_argument("--reverse", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-decode-check", action="store_true")
    ap.add_argument("--no-tail-gate", action="store_true",
                    help="EMERGENCY ONLY: skip the tail-seek decode of the uploaded copy. That gate "
                         "is the only check that catches a truncated upload (the moov index sits at "
                         "the head, so a probe reports the full duration for half a file)")
    ap.add_argument("--trash-ttl-hours", type=float, default=TRASH_TTL_HOURS,
                    help="how long a quarantined original is kept in %s before GC (default %g h); "
                         "an entry whose installed file is gone is NEVER collected"
                         % (TRASH_DIRNAME, TRASH_TTL_HOURS))
    ap.add_argument("--overwrite", action="store_true", help="re-do files already HEVC")
    ap.add_argument("--keep-local", action="store_true",
                    help="pilot mode: encode + verify + gate locally and report the numbers, then "
                         "THROW THE OUTPUT AWAY - nothing is uploaded and nothing is replaced")
    ap.add_argument("--capabilities", action="store_true",
                    help="print what THIS BUILD supports (tiers, flags, quality knobs, defaults, "
                         "locks) and exit - it is the machine-readable contract the control plane "
                         "asks for BEFORE it runs anything (Batch 5a)")
    ap.add_argument("--json", action="store_true",
                    help="with --capabilities: emit one line of machine-readable JSON instead of "
                         "the human-readable listing")
    return ap


# ---- capability self-report (Batch 5a) -----------------------------------------------------------
# The control plane drives this engine but cannot import it (it needs ffmpeg, its own policy files and
# a whole library tree), so it used to GUESS what this build supports: a regex over this file for the
# `ROOT`/`WORK` constants and `"--work-dir" in src`. Every guess fails SILENTLY - rename a constant,
# move a path, drop a flag, and the other repository keeps running on a stale answer. `--capabilities
# --json` replaces the guess with a self-report. The two rules that keep it honest:
#   * every field is DERIVED from the real parser and the real constants below - never a hand-written
#     copy that can disagree with the code it describes;
#   * it prints one line and exits BEFORE any run setup (no stage sweep, no mkdir, no lock), so asking
#     costs nothing and changes nothing.
CAPABILITIES_VERSION = 3     # bump when the SHAPE or the MEANING of the report changes
                             # 3 (2026-10-24): + flags container/audio_downmix/subs, + `containers`
                             # (1 = Batch 5a introduced it; 2 = 4b-1 added the `qsv` tier and its two
                             #  knobs, so `tiers`/`quality_knobs`/`defaults` all gained entries)
__version__ = "1.3.0"        # human/ledger build id; the control plane only prints it
                             # 1.2.0 (2026-10-24): multi-track audio / subtitles / attachments
                             # 1.3.0 (2026-11-01): install gates - tail-seek decode, same-volume
                             # quarantine (no more `os.remove(src)`), cache-bypassed read-back

# Which options are quality dials, and their names in the report. The NAME->option mapping has to be
# written down (only a human knows which flags are quality knobs), but every VALUE is read back out of
# the real parser, so a renamed or deleted option shows up as `null` instead of a stale string. Adding a
# backend's knobs means adding a line HERE - that is the one place to look.
QUALITY_KNOB_OPTIONS = {"crf": "--crf", "cq": "--cq", "qsv_quality": "--qsv-quality",
                        "qsv_preset": "--qsv-preset", "x265_preset": "--x265-preset",
                        "nvenc_preset": "--nvenc-preset"}


def capabilities(ap=None):
    """What THIS build supports, read back out of the parser and the constants it really uses."""
    ap = build_parser() if ap is None else ap
    acts = list(getattr(ap, "_actions", []) or [])

    def act(opt):
        return next((a for a in acts if opt in (getattr(a, "option_strings", []) or [])), None)

    opts = set(o for a in acts for o in (getattr(a, "option_strings", []) or []))
    knob = lambda opt: opt if opt in opts else None            # noqa: E731
    tier = act("--tier")
    return {
        "entry": os.path.basename(__file__),
        "version": __version__,
        "contract": CAPABILITIES_VERSION,
        "tiers": list(getattr(tier, "choices", None) or []),
        "flags": {k: (v in opts) for k, v in (("work_dir", "--work-dir"),
                                              ("stage_dir", "--stage-dir"),
                                              ("dest", "--dest"),
                                              ("keep_source", "--keep-source"),
                                              ("lock_tag", "--lock-tag"),
                                              # carry-over (2026-10-24): a control plane that asks
                                              # for `--container mkv` must know this build accepts it
                                              ("container", "--container"),
                                              ("audio_downmix", "--audio-downmix"),
                                              ("subs", "--subs"))},
        "containers": list(getattr(act("--container"), "choices", None) or []),

        "quality_knobs": {k: knob(v) for k, v in sorted(QUALITY_KNOB_OPTIONS.items())},
        "defaults": {"work": WORK, "root": ROOT,
                     "crf": getattr(act("--crf"), "default", None),
                     "cq": getattr(act("--cq"), "default", None),
                     "x265_preset": getattr(act("--x265-preset"), "default", None),
                     "nvenc_preset": getattr(act("--nvenc-preset"), "default", None),
                     # None here is INFORMATION, not an omission: it says "this build has no measured
                     # number for this backend, the caller must supply one" (Batch 4b-1/4b-2).
                     "qsv_quality": getattr(act("--qsv-quality"), "default", None),
                     "qsv_preset": getattr(act("--qsv-preset"), "default", None)},
        "locks": {"template": LOCK_TEMPLATE, "tags": "--lock-tag" in opts},
    }


def print_capabilities(cap):
    """The same report for a human at a terminal (`--capabilities` without `--json`)."""
    print("%s version %s  (capability contract %d)" % (cap["entry"], cap["version"], cap["contract"]))
    print("  tiers    : %s" % ", ".join(cap["tiers"]))
    print("  flags    : %s" % ", ".join(sorted(k for k, v in cap["flags"].items() if v)))
    print("  knobs    : %s" % ", ".join("%s=%s" % (k, v) for k, v in sorted(
        cap["quality_knobs"].items()) if v))
    print("  defaults : work=%s  root=%s  crf=%s  cq=%s  x265_preset=%s  nvenc_preset=%s" % (
        cap["defaults"]["work"], cap["defaults"]["root"], cap["defaults"]["crf"],
        cap["defaults"]["cq"], cap["defaults"]["x265_preset"], cap["defaults"]["nvenc_preset"]))
    d = cap["defaults"]
    if "qsv_quality" in d or "qsv_preset" in d:
        print("  qsv      : quality=%s  preset=%s%s" % (
            d.get("qsv_quality"), d.get("qsv_preset"),
            "   (no measured default - the caller must supply both)" if not d.get("qsv_quality")
            else ""))
    print("  locks    : %s%s" % (cap["locks"]["template"],
                                 " (own lock per --lock-tag)" if cap["locks"]["tags"] else ""))


def main():
    global DECODE_CHECK, STAGE, TAIL_GATE   # WORK/STAGE/LEDGER/LOCKF/POLICY move via _apply_work_dir
    ap = build_parser()
    args = ap.parse_args()
    if args.capabilities:
        # BEFORE any run setup: no stage sweep, no makedirs, no lock, no ledger. Asking what this
        # build can do must never change anything on disk (and `sweep_stage()` below DELETES files).
        cap = capabilities(ap)
        if args.json:
            # ensure_ascii: the payload has to survive a console whose codepage is not UTF-8 (the
            # ROOT default is a Chinese path); the reader parses it as plain ASCII.
            print(json.dumps(cap, ensure_ascii=True, sort_keys=True))
        else:
            print_capabilities(cap)
        return
    DECODE_CHECK = not args.no_decode_check
    TAIL_GATE = not args.no_tail_gate
    if args.work_dir:
        _apply_work_dir(args.work_dir)
        log("=== work dir: %s (ledger, locks, gate_policy.json)" % WORK)
    if args.stage_dir:
        STAGE = os.path.abspath(args.stage_dir)
        log("=== stage dir: %s (ledger + locks stay in %s)" % (STAGE, WORK))
    if "qsv" in (args.tier, args.force_tier):
        # The QSV PATH exists since Batch 4b-1, but its QUALITY has not been measured on real Intel
        # hardware, and this repo does not encode at an invented number. Refuse HERE - before the stage
        # sweep, before any mkdir, before a byte of the source is touched - with something actionable.
        if not args.qsv_quality or not args.qsv_preset:
            log("FAIL backend qsv unmeasured: pass both --qsv-quality and --qsv-preset (no default "
                "exists: neither has been measured on Intel hardware - Batch 4b-2)")
            sys.exit(1)
        try:
            qsv_preset_value(args.qsv_preset)
        except ValueError as e:
            log("FAIL backend qsv: %s" % e)
            sys.exit(1)

    os.makedirs(STAGE, exist_ok=True)
    swept = sweep_stage()
    if swept["files"]:
        log("   stage sweep: reclaimed %d dead file(s), %.0f MB" % (swept["files"], swept["bytes"] / 1e6))
    if args.path:
        files = [args.path]
        if not os.path.exists(args.path):
            log("!!! no such file: %s" % args.path)
            return
    else:
        files = collect(ROOT)
    if args.only:
        files = [f for f in files if args.only in f]
    if args.reverse:
        files = list(reversed(files))
    if args.limit:
        files = files[:args.limit]
    # 隔离区 GC：把过了 TTL 的原件真正回收掉。每个目录最多一小时扫一次（purge_trash 自己看
    # `.purge` 时间戳），所以逐项调用也不会变成网络负担；GC 失败只记一笔，绝不影响本轮的活。
    try:
        gdirs = {os.path.dirname(f) for f in files}
        gdirs.add(ROOT)
        g = purge_trash(gdirs, args.trash_ttl_hours)
        if g["removed"] or g["kept"]:
            log("   trash GC: reclaimed %d file(s) / %.1f GB, kept %d as last copy"
                % (g["removed"], g["bytes"] / 1e9, g["kept"]))
    except OSError as e:
        log("   ! trash GC skipped: %s" % e)
    if args.tier == "x265":
        # x265 is CPU: pin it to the cores the control plane chose so the desktop keeps the rest.
        # NB pin_to_e_cores only covers THIS process - Windows does not inherit an affinity mask, so
        # every heavy child is pinned separately (detached=False, pin_child right after spawn).
        global CHILD_MASK
        mask = int(str(args.affinity_mask), 0)
        pinned = pin_to_e_cores(mask)
        CHILD_MASK = mask if pinned else 0
        # The child pin is best effort and rarely lands: ffmpeg/x265 refuse SetProcessAffinityMask
        # from outside (ERROR_ACCESS_DENIED - x265 pins its own threads for NUMA), which is why the
        # control plane also puts the engine in a Job Object WITH an affinity limit: children inherit
        # job membership, and the scheduler enforces the limit on all of them.
        log("=== affinity pinning: mask=0x%X pools=%d -> %s (read back 0x%X; children inherit the "
            "control plane's job affinity, per-child pin is best effort)" % (
                mask, args.pools, "on" if pinned else "FAILED (running unpinned)", affinity_mask()))
    # One lock PER TIER, not one global lock: the copy tier uses no encoder, the x265 tier is CPU
    # and the nvenc tier is the GPU ASIC, so they are safe to run side by side whereas two runs of
    # the same tier would race on dst and starve a shared unit.
    # `--lock-tag` lets a SECOND worker of the same tier take its own lock: the lock exists to stop two
    # encoders racing on the same unit/output, and the control plane splits the cores explicitly
    # (measured 2026-10-12: two 720p x265 processes with 10 threads on disjoint core sets = +48%
    # aggregate throughput over one process with 22 threads, because x265 caps at wpp(12 rows)).
    lockf = os.path.join(WORK, LOCK_TEMPLATE % (args.lock_tag or args.tier
                                                or ("single" if args.path else "all")))
    log("=== %d file(s)  tier=%s cq=%d crf=%d audio=%s decode_check=%s lock=%s" %
        (len(files), args.tier or "auto", args.cq, args.crf, args.audio or "source-matched",
         DECODE_CHECK, os.path.basename(lockf)))

    if args.dry_run:
        plan = {}
        for f in files:
            info = probe(f)
            if not info:
                log("PLAN %s -> UNREADABLE" % disp(f))
                continue
            vbps = src_video_bps(f, info)
            b = bpp_of(info, vbps)
            t = tier_for_bpp(b)
            plan[t] = plan.get(t, 0) + 1
            log("PLAN %-5s bpp=%.4f %sx%s@%.0f %6.0f kbps %7.1f MB %s" % (
                t, b, info["w"], info["h"], src_fps(info), vbps / 1000, info["size"] / 1e6,
                disp(f)[:60]))
        log("=== plan: %s" % plan)
        return

    POLICY_CACHE.update(load_policy())      # pick up an edited gate_policy.json between runs
    with T.Lock(lockf):
        stats = {"ok": 0, "skip": 0, "fail": 0}
        ledger = open(LEDGER, "a", encoding="utf-8")
        for i, f in enumerate(files, 1):
            free = shutil.disk_usage(STAGE).free / 2 ** 30
            if free < 8:
                log("!!! ABORT: only %.1f GB free on C: - stopping" % free)
                break
            log("--- %d/%d %s" % (i, len(files), disp(f)))
            t0 = time.time()
            origin = None
            parked = POLICY_CACHE["park"].get(disp(f), 0)
            if parked >= PARK_AFTER:
                # Parked: it has failed this many quality rounds already and every further attempt
                # costs an encode (plus its quality+2 retry) without ever converting. Recorded as a
                # SKIP so it is visible, not silent; clear its entry in gate_policy.json to retry.
                status = ("SKIP parked: %d quality round(s) already failed - not re-encoding "
                          "(clear the entry in %s to retry)" % (parked, os.path.basename(POLICY)))
                extra = None
            else:
                if args.origin_root:
                    try:
                        cand = os.path.join(args.origin_root, os.path.relpath(f, ROOT))
                    except ValueError:
                        cand = None
                    origin = cand if cand and os.path.exists(cand) else None
                try:
                    status, extra = process(f, args, dest=args.dest or dst_path_for(f, args.container), origin=origin)
                except Exception as e:
                    status, extra = "FAIL %s: %s" % (type(e).__name__, e), None
                    # Any failure raised out of process() may leave the staged upload target on the
                    # share. Measured 2026-10-09: the host ran out of memory/commit while installing
                    # the largest output of the batch, `MemoryError` came out of a Dokan write, and
                    # the complete 493 MB `.new.mp4` stayed next to the live file (8 such orphans had
                    # piled up). Delete it unconditionally - a metadata check on this share can serve
                    # a stale answer, so "not found" is the only outcome that is ignored.
                    try:
                        staged = (args.dest or dst_path_for(f, args.container)) + ".new" + TR.suffix_for(args.container)
                        os.remove(staged)
                        log("   ! removed the orphaned staging file %s" % staged)
                    except FileNotFoundError:
                        pass
                    except (OSError, MemoryError) as ex:
                        log("   ! could not remove the staging file: %s" % ex)
            el = time.time() - t0
            if status == "ok":
                stats["ok"] += 1
                log("   ok %.0f MB -> %.0f MB (%.0f%%) video %.1f%% enc %.0fs tot %.0fs | %s | %s" % (
                    extra["src_mb"], extra["out_mb"], extra["ratio"], extra["video_pct"],
                    extra["encode_s"], el, extra["tier"], extra["ssim"]))
            elif status.startswith("SKIP"):
                stats["skip"] += 1
                log("   %s" % status)
            else:
                stats["fail"] += 1
                log("   !! %s" % status)
                if status.startswith("FAIL quality"):
                    # Count the round so a repeat offender stops consuming the encoder. The counter
                    # is persisted: without it every pass re-encoded the same eight items forever.
                    k = disp(f)
                    POLICY_CACHE["park"][k] = POLICY_CACHE["park"].get(k, 0) + 1
                    POLICY_DIRTY[k] = POLICY_CACHE["park"][k]
                    save_policy(POLICY_CACHE)
                    log("   -> quality round %d/%d failed for this item%s"
                        % (POLICY_CACHE["park"][k], PARK_AFTER,
                           (" - PARKED, skipped from now on (clear its entry in %s)"
                            % os.path.basename(POLICY))
                           if POLICY_CACHE["park"][k] >= PARK_AFTER else ""))
            ledger.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"),
                                     "path": disp(f), "status": status,
                                     "secs": round(el, 1), "extra": extra},
                                    ensure_ascii=False) + "\n")
            ledger.flush()
            if i % 10 == 0:
                log("   [progress] ok=%d skip=%d fail=%d" % (stats["ok"], stats["skip"], stats["fail"]))
        ledger.close()
        log("=== done: ok=%d skipped=%d failed=%d" % (stats["ok"], stats["skip"], stats["fail"]))
        if stats["fail"]:
            sys.exit(1)


if __name__ == "__main__":
    main()
