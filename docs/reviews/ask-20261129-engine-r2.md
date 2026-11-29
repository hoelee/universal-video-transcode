MARKER-HEVC-ENGINE-R2

Round-1 review: MARKER-HEVC-ENGINE-R1 (7 Qs). Below is what shipped, what I refused to ship, and two places where your premise did not match this build. All numbers are measured on the machine, not estimated.

§0 I checked your answer before implementing
Q1 confirmed by A/B on the real failing source (2 s clip, libx265): `-color_trc bt470bg` -> "[libx265] Error setting option color_trc to value bt470bg", rc=-22, as production. `-color_trc gamma28` -> rc=0, and the OUTPUT re-probes as `bt470bg`: the value round-trips.
One correction: the file is not mislabeled. transfer=5 IS H.273 "BT.470-6 System B/G" and ffprobe is right to print `bt470bg`; ffmpeg's option-NAME table has no such spelling. So this is a rename - and your option (c), deriving it from the matrix, would have written a false tag (gamma 2.8 != bt709) instead of none.

§1 Fix A - colour tags (engine scripts/library_run.py)
COLOR_ALIASES = {trc: bt470m->gamma22, bt470bg->gamma28, bt1361->bt1361e, log->log100, log_sqrt->log316, bt2020_10bit->bt2020-10, bt2020_12bit->bt2020-12; prim: smpte428_1->smpte428}
COLOR_VALID = the three enums read out of `ffmpeg -h full` here.
color_tag(kind, value, hdr): normalise -> if the result is in the enum, pass it; if not, DROP and log for SDR, raise for HDR. Order is fallback(Rec.709 for HD) -> normalise -> validate, so an HD file still gets tags instead of nothing.
x265 vui_items now uses the normalised spelling too, so VUI and bitstream cannot disagree.
Verified: scripts/test_color_and_10bit.py 35/35. New cases: PAL file tagged bt470bg/bt470bg/bt470bg -> gamma28 + primaries/matrix untouched (nvenc path too); unknown SDR transfer dropped, unknown HDR transfer raises; and a test that re-derives all three enums from `ffmpeg -h full` so an ffmpeg upgrade fails the TEST, not 22 production rows.
I normalised primaries and matrix too. On this build they need nothing (the test proves it) - the guard exists because the two tables CAN drift apart, as trc just did.

§2 Fix B - the ladder aimed at the wrong wall (control plane supervisor.py choose_gear)
Your Q4 arithmetic check: correct, and it was a contract bug, not a tuning choice.
    need = (bar + margin) - mean        # 0.996 - 0.9898 = 0.0062 -> 9 steps
    nxt  = 24 - 9 = 15 < FLOOR 16       # -> "even at the floor it cannot pass"
...60 lines after `preflight_accepts` had already accepted that SAME sample at the second tier for a reclaim source. Now:
    wall = second if (res.reclaim or is_accept_listed) else bar
    need = (wall + margin) - mean       # 0.991 - 0.9898 = 0.0012 -> 2 steps -> crf 22 -> sampled -> accepted
Neither published bar moved (0.995/0.990, rtattempts ledger untouched). Tests: tests/test_preflight_ladder_wall.py 5 cases, including "a source held to the primary bar still parks after ONE sample" so the change cannot loosen anything by accident. Full suite: 1629 tests OK, 16 skipped.

§3 Fix C - append-only location ledger (control plane rt/locations.py + table file_locations)
files rows are frozen; every run APPENDS what it saw, never updates: status in {origin, relocated, remuxed, trash, missing, conflict} + observed_path/size/sha256/match_method/note/actor.
Identity order: (1) exact byte size -> SHA-256 equal to the install read-back hash in files.trace -> relocated; (2) one same-code sibling in another container -> probe says HEVC + duration within 1 % -> remuxed; (3) >1 candidate -> conflict, never a coin flip; else missing. A name alone never matches.
Read budget: --hash-budget-gb (default 40, 0 = unlimited). Hashes are cached on disk so each run continues where the last stopped; a candidate that could not be read is recorded as "size+name (hash budget spent)" and upgraded later - a weaker verdict says so.
Real dry run on the production queue (2,182 done rows, 12,503 media files, 2 roots, 100 s, 3 GB read):
    origin 787 | relocated 457 | remuxed 51 | conflict 115 | missing 772
Of the 883 rows whose W:/JP path is gone: 508 accounted by hash/probe, 115 ambiguous, ~260 unexplained; the rest of "missing" is 454 rows under Z:/Class + 58 under temp - outside the roots this run scanned.
A test asserts the files row is byte-identical before and after a ledger run.

§4 Where I did not follow you
(a) You proposed re-pointing done rows to the new path. I froze them and added the ledger instead: rewriting abspath destroys the record of what was published, and then "the transcoder lost it" and "the organiser moved it" are indistinguishable - the exact question the owner asked. If the UI should show the live path, join the ledger at read time.
(b) The grey band + real-encode复核 is NOT implemented: 2,191 parked items x 30-60 min = 500-2,000 CPU-hours to find maybe a few hundred accepts. Measure the bias first.

Q1 Is the gamma28 rename enough, or should the engine also refuse a file whose primaries/matrix contradict the transfer (I have bt709 primaries + bt470bg transfer on 576p sources)?
Q2 Bias: is 40 predicted-vs-actual pairs enough to decide, and would you gate on the median bias or the 90th percentile of |predicted-actual|? The engine already logs both at done time.
Q3 Ledger: should `conflict` count as "not yet audited" (blocking) or is the count itself a sufficient answer to "did anything get deleted"?
Q4 Daily scheduled ledger (40 GB budget) or on demand only?  Q5 Anything in A or B you would refuse as-is?
