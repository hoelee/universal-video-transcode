Q1 — -color_* alone vs. transfer=5 belt-and-braces

-color_* alone is the whole story. Do not add transfer=5 back into -x265-params.

In FFmpeg's libavcodec/libx265.c, libx265_encode_init copies avctx->color_primaries, avctx->color_trc, and avctx->colorspace directly as H.273 integer enums into ctx->params->vui and enables bEnableColorDescriptionPresentFlag (and even sets preferredTransferCharacteristics for HLG on X265_BUILD 159 and newer). You are not giving up bitstream VUI tagging—you are letting FFmpeg's single enum bridge populate both the muxer and the x265 VUI from one source of truth.   
Chromium

Adding transfer=5 in -x265-params works against you: -x265-params is parsed after avctx->color_* is copied into vui, so duplicating tags creates a second write path that can silently override the VUI while leaving container headers intact.

One verification worth adding to your PAL regression test: confirm the readback proves the tags landed in the HEVC SPS VUI, not only in the container's colr / Colour box. Because ffprobe on a muxed file can report container metadata even if an encoder dropped the VUI (a common reason -color_trc surprises people when building lavfi/x264 fixtures), verify the demuxed raw bitstream once (e.g., piping -c:v copy -f hevc - into ffprobe, or checking -bsf:v trace_headers for colour_primaries=5, transfer_characteristics=5, matrix_coeffs=5). Also ensure -color_range flows through -color_* exclusively. Once bitstream VUI reads back 5/5/5, this issue is closed.

Q2 — Grey band vs. ladder-only

Drop the grey band. Fix B ("ladder picks the CRF") is the whole answer.

A grey band below 0.991 is only justified if the preflight estimator is systematically pessimistic or noisy enough to trigger false CRF drops. Your residuals (n=68, median +0.0000, mean +0.0000, p10 = +0.0000, p90 = +0.0001) show the opposite: at fixed CRF, the sample is unbiased and remarkably tight. Keeping a forgiving band on an unbiased estimator just silently lowers your quality floor.

Two things to keep watching passively in preflight_bias.py as sample counts grow:

Track the left tail (p05 and p01) alongside p90: For a quality floor, negative residuals (actual below predicted) are the failure mode. p10 = +0.0000 is strong right now, meaning at least 90% of real encodes meet or beat the sample.

Watch strict separately once it gets past n=1: Your current confidence is on reclaim (n=67), not strict or high-variance outliers (heavy film grain, HDR, extreme motion). If a negative left tail ever emerges on strict, the right response is a small conservative margin aiming above the wall—still never a forgiving band below it.

Q3 — Reporting duplicated

Keep duplicated off the loss/integrity alert surface, and report it in a separate hygiene/storage footer.

The whole win of splitting duplicated out of conflict is keeping the integrity view strictly about data at risk (missing, corrupt, conflict). Giving duplicated equal visual weight reintroduces alert fatigue and trains the owner to skim past real loss warnings.

At the same time, hiding it completely throws away useful operational signal—duplicate copies waste space in a pipeline built for space reclaim, and they often flag half-finished moves or sync quirks. The clean split:

Integrity section (action required): missing, corrupt, conflict. Zero here means nothing is at risk.

Hygiene summary (collapsed or footer-only): Duplicated: N files (X.X GB reclaimable) with an opt-in drill-down or CLI flag to list paths.

Q4 — Chesterton check on planner SKIP

Planner SKIP unsupported: ... is the right call for source-side contradictions. Putting it in the planner prevents wasting three retry cycles on a permanent master defect and aligns cleanly with Dolby Vision Profile 5.

Two cases where a contradictory tuple should FAIL loudly (non-retryable) instead of skipping:

Pipeline-induced contradictions: If the source probe had a valid tuple and the contradiction only appears after your own filtergraph, color-space normalization, or planner transform, that is a bug in the engine, not a bad master. Assert and fail fatally so the planner can never silently hide a regression under SKIP.

Explicit single-file / operator-targeted runs: In an automated library sweep, SKIP is ideal. If an operator explicitly targets one file by path, a quiet skip is easy to miss—surface a prominent notice or distinct non-zero exit code (still non-retryable).

Two quick sanity checks on the rule itself: log the exact offending (primaries, transfer, matrix, pix_fmt) tuple in the SKIP string so a human can tell a genuinely broken master from an edge case worth supporting later, and verify whether bt709 primaries + HLG gets the same pragmatic tolerance as bt709 + PQ (lazy HLG tagging shows up in broadcast and phone remuxes too).

Q5 — Sign-off on A and B (plus §5 operator note)

B (Fix B / shared effective_wall): Signed off. Static res.reclaim verified at the source probe, non-positive need clamped with an explicit park and early "share" return, single effective_wall contract across preflight_accepts and choose_gear, 1644/1644 green, and the empirical bias check backs dropping the grey band.

A (colour metadata + planner gate): Signed off pending the one bitstream-VUI check in the PAL regression test (confirming the raw HEVC SPS VUI—not just the container header—carries 5/5/5). Once that assertion passes, A is done.

§5 (Z:/Class and daily schedule): Do not fold Z:/Class blindly into the 100-second daily heartbeat. Run one timed scan against Z:/Class first; if it stretches the daily run from ~100 seconds into many minutes, put the fast roots on the daily schedule and keep Z:/Class on a separate weekly or off-hours cadence so ledger_runs stays a crisp daily heartbeat.