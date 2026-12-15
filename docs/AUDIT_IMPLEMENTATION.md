# Al Ain traffic study audit follow-up

15 December 2026 · Version-1.0.2 · local implementation and simulated-camera validation

## What operators can use

Open **Start Al Ain Dashboard** in VS Code. In **Live operations**, stop capture, select a registered camera and open **Experimental tracking options**. Draw a divider only on visible median segments, and enable bus/truck continuity and the 10 FPS preview cap as appropriate. Enable **Live class estimates (UVH-26)** for provisional GPU classes. After a clean stop use **Download provisional report (ZIP)**. Settings are optional and reset with the server. A saved divider cannot run on a different registered camera.

The VS Code **Test Live Analysis (90s + 180s simulated camera)** task applies the demo-specific profile to both clips. It never opens a physical camera. Do not copy the median coordinates to unrelated sites.

## Results on the supplied clips

Both final runs used the same tracking configuration, CUDA UVH-26 RT-DETRv2-S at 10 Hz with query-aware live policy v2, serial OpenVINO CPU YOLOv8n at 640, six CPU threads, bus/truck continuity v2 and reduced JPEG previews. The 25 FPS, 640 × 360 local files were paced through the latest-frame queue. A normalized vertical median from (0.5, 0.38) to (0.5, 1.0) applied only over the selected segment. A horizontal diagnostic line spanned 3% to 97% of frame width at 66% height. The 90-second clip is a prefix of the longer clip. The two results must not be added.

| Measure | 90 seconds | 180 seconds |
| --- | ---: | ---: |
| Analysis throughput | 23.51 FPS | 23.96 FPS |
| Frames processed / decoded | 2,114 / 2,251 | 4,314 / 4,501 |
| Frames replaced by newer images | 137 | 187 |
| JPEG previews emitted | 740 | 1,500 |
| Maximum gap between processed frames | 160 ms | 80 ms |
| Decode to host p95 | 83.50 ms | 77.99 ms |
| GPU samples scored / selected | 899 / 899 | 1,801 / 1,801 |
| Class decision p95 | 53 ms | 55 ms |
| Confirmed motor track IDs | 319 | 553 |
| Unknown IDs / unsampled IDs | 70 / 12 | 124 / 18 |
| Approaching / receding crossings | 132 / 107 | 248 / 176 |
| Total crossings | 239 | 424 |
| Class known at confirmation | 205 (85.8%) | 350 (82.5%) |
| Class known at close | 225 (94.1%) | 396 (93.4%) |
| Light / medium / heavy / motorcycle | 212 / 5 / 8 / 0 | 369 / 7 / 20 / 0 |
| Unknown crossings | 14 (5.9%) | 28 (6.6%) |
| Class revisions committed | 978 | 1,767 |
| IDs crossing in both directions | 0 | 0 |
| Nearby pairs to review | 1 | 2 |

The profile emitted about 65% fewer JPEGs than one per processed frame. The tracker and passage writer still see every processed observation. Decode-to-host timing excludes camera transport, browser rendering and any physical relay. The class decision metric measures the inference request. The 95th percentile from track confirmation until a first known label was 2.69 s and 3.23 s among IDs that obtained a label.

**Performance varies with load.** The fresh unmodified tracking controls ran at 23.40 and 21.42 FPS. Earlier GPU trials with the first continuity rule and full-rate JPEGs ran at 20.82 and 16.55 FPS with 236 and 422 crossings, including 13 and 30 unknown. The slower trial dropped 43 of 1,707 selected classifier samples during concurrent work. With preview sampling, the CPU controls measured 22.93 and 21.89 FPS. The first reduced-preview 90 s GPU trial gave 23.52 FPS and the same 239 crossings and 14 unknown. Different load and tracker revisions prevent isolating the FPS effect of a single change. No CPU or GPU speedup is established.

## Tracking and classification checks

Replaying the **same final saved detections** through both tracker configurations gave 240 → 239 crossings and 323 → 319 confirmed motor IDs on the short clip. The long clip gave 431 → 424 crossings and 575 → 553 IDs. The final configurations exactly matched the paced directional counts. Direction and frame pairs disappeared at frame 659 on both clips and at 2611, 2763, 2789, 3331, 3932 and 4396 on the long clip, with no added pairs. These are candidates for manual adjudication. The absence of opposite-direction IDs on this road cannot establish general tracking accuracy.

The divider constrains matches across the selected physical barrier. The optional heavy-vehicle rule requires a confirmed track, high overlap, a unique counterpart and no ambiguous competitor. Three consecutive observations of the alternate label can extend the gap limit from 120 to 200 ms. This retained a crossing lost near frame 2840 on an earlier trace. The raw detector output stays in the simulation trace. The stable tracker label drives counting.

The review queue flags nearby crossings within 200 ms and 3% of image width without removing them. Inspect **20.85 s** on both clips and **134.61 s** in the longer clip. The car/bus changes remain ambiguous. At 180 s, 9 unknown events lacked independent views, 5 lacked a matched view, 5 lacked agreeing views, 5 were unmapped types, 3 had conflicting classes and 1 lacked time span. The live voting policy now tests the widest feasible time span among independent views when the initial evidence falls short. It does not lower the support or agreement thresholds.

**Motorcycles remain a detection gap.** Neither final run produced a motorcycle box. The earlier recording comparison showed riders around 37.57 s and 163.15 s. A separate targeted CPU crop test yielded three low-confidence overlaps for one rider and none for the other. None reached 0.50. The cost and missed examples argue against deploying the crop experiment. Test higher-resolution source capture and label independent clips with riders, congestion, low light and junctions before adoption.

## Reporting, storage and dashboard

- Studio intersects gaps with each reporting interval and reports missing and partial coverage explicitly. Turning diagrams retain camera and configuration identity. Reports distinguish operator entries, automated walkthroughs, fixtures and unreviewed records.
- Live class changes are journaled separately from approved survey results. Durable start and end records, revision continuity, rejected updates, frame watermark and per-geometry frame counts gate the standard closed-session package. The CLI can mark a diagnostic draft incomplete. Unconfigured turns have blank totals.
- Each ZIP contains PDF, Excel, summary CSV, event CSV, review queue, frozen JSON and a SHA-256 manifest. Replay exports bind source, detections, events, geometry, model and policy. Live host reports leave replay-only confirmation fields blank. UTC times refer to the simulation, with clip-relative times in the event file.
- Incremental projections cache event multiplicities per track, refresh changed labels and rebuild after late inserts or failed reads. The old 25,000-event cap is removed. A separate PostgreSQL fixture exercised 24,999, 25,000, 25,001 and 100,000 mixed events with late updates, restart and the 100,000-event export. The stress case repeated events on one track. It does not model 100,000 distinct vehicles. Frozen exports still use memory proportional to total events.
- The dashboard separates slow reads from navigation, stops hidden playbacks and polling, paginates history, and requests session-bound label changes or totals only. The browser checks used intercepted requests. The real process test exercised GPU contention, restart, classification and a sealed journal on an isolated local feed.
- The recorder preflight estimates disk needs. [Evidence extraction](RECORDING_REVIEW_EVIDENCE.md) verifies retained sources and writes independent stills and optional compressed archive copies. The two compressed copies were about 28% smaller. Keep the original run files for Studio playback.

## Verification record

| Check | Result |
| --- | --- |
| Main backend suite | 608 passed |
| Dedicated migration, workflow and review suites | 8 and 32 passed |
| Real worker API test with simulated input | 1 passed, including GPU contention and stop/restart |
| Frontend | Production build succeeded and 207 tests passed. Vite still warns about chunks over 500 kB |
| Vision | 174 of 175 passed. The historical USB test needs the absent main-continuity-prefix-fixture.json |
| Classification | 190 of 191 passed. Windows error 1314 prevented a test from creating a symlink |

All temporary PostgreSQL clusters used by the final checks were confirmed stopped. The overload probe deliberately slowed the classifier, which skipped 40 of 71 selected samples while the host analyzed 180 requested frames. The standard, scale and replay checks used separate test data.

The final review ZIPs passed CRC and SHA-256 checks. Event IDs, class counts, directions, confirmation counts and coverage reconciled with the saved traces. All summary CSV and workbook cells matched and the rendered PDFs showed unconfigured turn totals as blank. The 90-second queue has 15 flagged rows, the 180-second queue has 29. Each includes one classified event paired with an unknown event. All other flagged rows were unknown. The stable tracker label differed from the raw detector at confirmation for 6 and 12 crossings respectively.

## Reproduce and inspect

See [host setup](LIVE_UVH.md) and [report and storage commands](LIVE_UVH_EXPORT.md). Rebuild the isolated PostgreSQL and SQLite test packages using the backend environment. Use the vision environment for the deterministic tracker comparison.

```powershell
$python = '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
$ids = @('c61b6a1c-f817-4c09-9379-b9b1d5013626', '0d230b70-f5b8-42c7-a656-ad5c20d80352')
& $python -I -S scripts/run-python.py --venv backend/.venv -- scripts/check-live-review.py @ids
$folders = $ids | ForEach-Object { Join-Path 'output/vision/live-replays' $_ }
& $python -I -S scripts/run-python.py --venv vision-openvino/.venv -- vision/compare_live_tracking.py @folders --divider .5 .38 .5 1
```

The local run folders are excluded from Git. Fresh replays allocate new IDs. For the optional 100,000-event check, set `ALAIN_TEST_LIVE_SCALE=1` for `test_live_uvh_store` with an isolated test PostgreSQL database. No physical camera, production database, network relay, 72-hour survey, calibrated speed or independent manual count was used here.
