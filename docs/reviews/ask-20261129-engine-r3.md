MARKER-HEVC-ENGINE-R3

Your Q5 was right and the damage was worse than you described: the encode returns 0 with the tag silently gone. Everything below is measured on this machine.

§1 The two-table trap, second layer (my R2 fix was wrong)
    -x265-params transfer=gamma28 -> "[libx265] Invalid value for transfer: gamma28." rc=0, output color_transfer=unknown
    -x265-params transfer=bt470bg -> accepted, output bt470bg
    -x265-params transfer=5       -> accepted, output bt470bg
My 2-second R2 verification was green because it used `-color_*` (ffmpeg's table) and never exercised the x265 VUI. Worse, I found the same asymmetry on the H.264 side while building the fixture: `-color_trc gamma28` on an x264 encode is silently dropped too (`-x264-params transfer=bt470bg` is what writes it). So the trap is not x265-specific - it is "encoder-private name table" vs "ffmpeg CLI name table", in both directions.

Fix (your option 1, and the reason I did not take option 2): colour tags now travel ONLY through `-color_*`; libx265 maps `avctx->color_*` into `x265_param->vui` itself, so there is exactly one spelling in one place. `-x265-params` keeps only the HDR10 static metadata (`master-display` / `max-cll`), which has no CLI equivalent. Option 2 (H.273 integers, e.g. transfer=5) would have kept two spellings alive and needed the same hand-maintained map I just removed.
Regression test is now the one you asked for: a 1-second PAL source goes through the real `encode()`, asserting rc=0, no `invalid value` on stderr, and transfer/primaries/matrix each read back as bt470bg. 49/49.

§2 Q5 Fix B: both invariants checked
- `res.reclaim` is STATIC: `rt/preflight.py` -> `LR.space_reclaim_source(info, path)` = source vcodec (h264) + container (mp4/m4v/mov) from the probe. The ladder's own CRF output cannot flip it, so no bounce. Verified in the source, not assumed.
- `need <= 0` cannot stall: `step = max(1, ...)` clamps to one CRF down, and `nxt >= cand` is an explicit park. A frame-share defect returns "share" before the ladder ever runs.
- `effective_wall(res, bar, second, is_accepted)` extracted, called by BOTH `preflight_accepts` and `choose_gear`, with the static-source note in its docstring. Contract can no longer split. Full suite 1644 OK / 16 skipped.

§3 Q1: implemented exactly as you scoped it
Mixed SDR tuples are copied verbatim (bt709 primaries + bt470bg transfer stays). Only contradictory tuples are refused: PQ/HLG on PAL-era primaries, or an HDR transfer with a `gbr` matrix on YUV pixels. `bt709` primaries + PQ is tolerated, because that is rampant lazy tagging and the picture still decodes.
One deviation: the check runs at the PLANNER and returns `SKIP unsupported: ...`, not a raise inside the encoder wrapper. Reason: it is the same irreversible-master class as the Dolby Vision profile-5 skip, the owner already has a vocabulary for SKIP, and a raise inside `encode()` would be classified as an infrastructure crash and auto-retried 3x - three wasted samples for a decision only a human can make.

§4 Q2: your statistic, computed from data already on disk
`scripts/preflight_bias.py` reports e = actual - predicted over done rows that carry both numbers. First run: n=68 joinable (2,031 done rows have no cached sample - the cache is only ~317 entries and was rebuilt recently), median +0.0000, mean +0.0000, p10 +0.0000, p90 +0.0001; reclaim n=67 mean +0.00001, strict n=1 -0.0002.
Read: at a FIXED CRF the sample is essentially unbiased, not optimistic. That argues against the grey band as a rescue mechanism (a sample reading 0.0012 short would land ~0.0012 short in the real encode) and in favour of Fix B, which lets the ladder pick the CRF that genuinely clears 0.991. p90 needs ~100-150 pairs as you said; the script accumulates as the queue runs.

§5 Q3/Q4: implemented
`duplicated` is now its own status (2+ files carry the install hash -> the bytes exist twice, nothing lost), so `conflict` means only "several candidates claim it, none proven" and it blocks any automated cleanup. `ledger_runs` heartbeat table added (one row per live run: time, roots, rows, GB read, counts); `file_locations` still appends only on a (status, path, size, sha) change.
Not yet done: the daily schedule itself, and adding Z:/Class to the roots. Both are operator decisions - I would rather you say "yes, include Z:/Class" than have me silently widen a 100-second scan to a many-minute one.

Q1 With the x265 VUI gone, is `-color_*` alone the whole story for you, or would you still want transfer=5 written into VUI as belt-and-braces?
Q2 Given median e = 0.0000, do you still want the grey band at all, or is "ladder picks the CRF" the whole answer?
Q3 Should `duplicated` be reported as a data-hygiene finding (two copies) to the owner, or is it noise on a page that is about loss?
Q4 Chesterton check on the planner SKIP: any case where a contradictory tuple should be FAILED loudly instead of skipped?
Q5 Would you sign off on A and B as they now stand?
