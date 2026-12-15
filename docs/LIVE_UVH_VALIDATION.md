# Simulated live camera results

15 December 2026 · Local Windows workstation · RTX 4060 Ti · Single host stream · Test only

The live worker tracked both clips at their native playback speed. This test measures throughput, class availability and consistency. The clips share the same first 90 seconds and have no independent reference labels. Repeated detections are not additional traffic volume.

## Median performance over three paired runs per clip

| Input | CPU tracking FPS | With UVH-26 | FPS retained | CPU crossings | UVH crossings | Labeled at crossing | Labeled by stop |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 90 s | 24.12 | 23.08 | 95.7% | 238–240 | 238–240 | 85.2% | 94.3% |
| 180 s | 24.44 | 24.63 | 100.8% | 431–432 | 430–431 | 81.3% | 92.6% |

Crossing columns show the range across repeats. Percentages pool that clip’s three GPU runs. Each event counts once in each run. The pilot target is at least 95% of median baseline tracking FPS. Other development and regression tests ran on the same PC during parts of the comparison. Treat differences of a few percent as indicative.

## Tracking and frame loss

| Clip | Pair | Mode | Processed | Replaced | FPS | Host p95 ms | Confirmed motor tracks | Crossings |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 90 s | 1 | CPU | 2086 | 165 | 23.39 | 83.9 | 322 | 238 |
| 90 s | 1 | CPU + UVH | 2057 | 194 | 22.98 | 84.6 | 323 | 238 |
| 90 s | 2 | CPU | 2215 | 36 | 24.65 | 69.7 | 329 | 240 |
| 90 s | 2 | CPU + UVH | 2079 | 172 | 23.08 | 85.8 | 325 | 239 |
| 90 s | 3 | CPU | 2173 | 78 | 24.12 | 76.9 | 326 | 240 |
| 90 s | 3 | CPU + UVH | 2168 | 83 | 24.07 | 77.3 | 326 | 240 |
| 180 s | 1 | CPU | 3866 | 635 | 21.47 | 94.0 | 558 | 432 |
| 180 s | 1 | CPU + UVH | 4440 | 61 | 24.66 | 68.7 | 576 | 431 |
| 180 s | 2 | CPU | 4400 | 101 | 24.44 | 73.4 | 576 | 431 |
| 180 s | 2 | CPU + UVH | 4378 | 123 | 24.32 | 74.0 | 568 | 431 |
| 180 s | 3 | CPU | 4435 | 66 | 24.63 | 69.2 | 577 | 431 |
| 180 s | 3 | CPU + UVH | 4434 | 67 | 24.63 | 69.0 | 574 | 430 |

Replaced frames were decoded but superseded in the live queue. Processed plus replaced equals 2,251 or 4,501 frames in every run. FPS uses the first and last received frames. Host timing runs from the worker’s simulated frame release to receipt and validation by the replay host. It excludes camera transport and browser rendering. The pilot target is below 500 ms at the 95th percentile.

## Provisional classes at the test line

| Clip | Pair | Crossings | Labeled when reported | Final LV | MV | HV | MC | Unknown | No vote |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 90 s | 1 | 238 | 203 | 211 | 5 | 8 | 0 | 14 | 0 |
| 90 s | 2 | 239 | 203 | 212 | 4 | 8 | 0 | 15 | 0 |
| 90 s | 3 | 240 | 205 | 214 | 6 | 8 | 0 | 12 | 0 |
| 180 s | 1 | 431 | 350 | 370 | 8 | 21 | 0 | 32 | 0 |
| 180 s | 2 | 431 | 350 | 370 | 8 | 22 | 0 | 31 | 0 |
| 180 s | 3 | 430 | 350 | 370 | 8 | 20 | 0 | 32 | 0 |

LV means light vehicle, MV medium vehicle, HV heavy vehicle and MC motorcycle. Unknown means the evidence does not support a class. No vote means the classifier never sampled this confirmed identity. An estimate can change as new images arrive. Zero motorcycle estimates cannot establish that there were no motorcycles.

### Why crossings remained unknown

| Final reason across repeated crossings | 90 s | 180 s |
| --- | ---: | ---: |
| Insufficient independent views | 15 | 35 |
| No matched views | 9 | 18 |
| Unmapped vehicle type | 6 | 18 |
| Insufficient agreeing views | 6 | 15 |
| Conflicting study classes | 5 | 6 |
| Insufficient support span | 0 | 3 |

## All confirmed motor tracks

| Clip | Pair | IDs | LV | MV | HV | MC | Unknown | Unsampled | GPU frames | Class p95 ms | First label p95 s |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 90 s | 1 | 323 | 214 | 9 | 12 | 0 | 74 | 14 | 895 | 45 | 2.50 |
| 90 s | 2 | 325 | 218 | 8 | 11 | 0 | 78 | 10 | 901 | 48 | 2.80 |
| 90 s | 3 | 326 | 219 | 10 | 12 | 0 | 73 | 12 | 901 | 45 | 2.59 |
| 180 s | 1 | 576 | 376 | 12 | 28 | 0 | 141 | 19 | 1801 | 46 | 3.34 |
| 180 s | 2 | 568 | 375 | 12 | 28 | 0 | 134 | 19 | 1801 | 62 | 3.42 |
| 180 s | 3 | 574 | 376 | 11 | 28 | 0 | 139 | 20 | 1801 | 63 | 3.34 |

All 8,100 selected samples finished at the 10 Hz setting. Class latency measures admission to the worker’s completed decision, including queue wait. Host delivery of the class message was not timed separately, so this does not prove the 300 ms end-to-end target. First-label latency measures receipt of the first confirmed observation to the first usable class for tracks that received one. Model startup ranged from 4.5 to 5.4 seconds and was excluded from the paced comparison.

Track counts include vehicles that never reached the line. A track is a local ID, not a verified physical vehicle. The live tracker can assign different IDs when the queue replaces different frames. The comparison cannot identify missed crossings or ID switches without manual reference data.

## Reconciliation and recovery

Replaying each GPU trace through the real host track writer, an isolated PostgreSQL database and the separate SQLite journal reproduced 2,009 crossing records across repeats and 8,769 class revisions. Every saved event matched its original session-qualified track, timestamp, direction and final bucket. All six frozen review packages passed SHA-256 verification. The first pair was journaled after capture. Subsequent GPU runs also journaled while tracking. This exercise checks storage consistency independently from the timed run.

The separate 230 ms overload simulation scored 31 of 73 selected samples and dropped 42. The CPU continued at 24.74 FPS over 180 processed frames. The mock does not predict vehicle classes. Clock resets, unsupported inputs, reordered votes, session changes and stale results have separate automated tests.

A short 5 Hz fallback check processed 125 frames in each mode. Both counted 12 crossings and UVH scored 26 of 26 samples. This smoke test is excluded from the full-length comparisons.

## Other checks

- A FastAPI integration test held the checkout GPU reservation, started a paced local file in place of a registered camera, verified continued CPU tracking, then stopped and restarted with CUDA available. It received new session-qualified estimates, drained the journal and verified successful child exits and release of the GPU reservation. The test used stand-ins for the physical camera and host persistence.
- The frontend production build and 200 frontend tests passed. Desktop and mobile browser checks used simulated API responses. The full-length comparisons used the command-line worker, independent of browser display.
- The broad backend run initially exposed a shared recording validation issue, outdated test assumptions about SQLite and PostgreSQL schema revisions, and suites that require different migrations. After fixes, 92 focused tests and the separate 8- and 32-test migration runs passed against disposable databases. The real-process integration test ran separately.
- The OpenVINO suite passed 164 of 165 tests. A historical USB test needs the absent file `output/vision/tracking-fix-2026-11-09/unit/main-continuity-prefix-fixture.json`. The classification suite passed 190 of 191 tests. Windows denied creation of a test symlink with error 1314. Neither check was disabled.

## Reproduction notes

Use the [host camera and simulation instructions](LIVE_UVH.md). The 640 × 360, 25 FPS demo files were paced from media timestamps through the live one-frame queue. The CPU used YOLOv8n FP32 at 640, six OpenVINO threads and serial motion tracking. UVH-26 RT-DETRv2-S ran on CUDA. The horizontal test line spans 3% to 97% of image width at 66% height. Crossings use the bottom center, a 0.5% deadband, two stable observations and a 0.5-second maximum gap. There was no turning geometry or speed calibration.

Each local run is under `output/vision/live-replays/<session>/`. GPU folders contain a `review-export` directory with a frozen snapshot, PDF, XLSX, CSV and manifest. Media, traces and generated exports stay local.

| Clip | Pair | CPU session | GPU session |
| --- | ---: | --- | --- |
| 90 s | 1 | `af56e6ad-984b-454a-9eef-6160a19843ba` | `477824fa-13c3-4a08-8ae5-e4647c4c872f` |
| 90 s | 2 | `cbf8a75f-6474-4d1d-a7a8-130fcc75ee95` | `ff570f87-d6df-4337-af66-251d1f9a0157` |
| 90 s | 3 | `875d33b5-f4a6-4c14-8e6b-1fc1610abb6a` | `167e8bbd-22c2-4765-a704-043ca982c2fd` |
| 180 s | 1 | `4a01c744-4d49-46f6-bb4f-dec590a575de` | `7655515a-fd63-4750-bfae-b8eb09142448` |
| 180 s | 2 | `cfe2c401-1431-4aca-a54e-269947844b7d` | `7ea7c684-e8b3-4467-82b6-fe320c84d52a` |
| 180 s | 3 | `09c8e1a8-60ae-46c8-bb79-542d2095d753` | `20d08e2b-595f-4eb1-ac80-bd6bd2a09497` |

Next, run a supervised host-camera trial and manually label crossings by class, especially short tracks and difficult views. Check 15-minute errors, ID changes and turning movements on a calibrated site before using the results for a survey.
