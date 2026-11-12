# Track ID continuity fix — 2026-11-09

**Outcome: partially satisfied.** The main ID 1 → 6 split is fixed in offline replay. A second confirmed track still represents the user-reported single person, so the full no-duplicate-person/vehicle goal is not passed. The camera remains stopped; live post-fix continuity is unverified.

The replay uses 4,933 ordered frames and 4,160 retained observations from the prior USB experiment. The immutable motion_v1 baseline reproduces all recorded identities, boxes, confidences and ended IDs without mismatches in both tested orders. The faithful transition regression fails against that baseline and passes against motion_v2. All 4,160 boxes/confidences remain unchanged; all 2,264 checked continuation observations retain ID 1. Independent QA also checked all 4,128 main-track observations and found them on ID 1. The original 24 edge observations remain a subset of the other confirmed track’s 25 hits.

These are rounded post-tracker observations, not raw detector output. Rejected detections and pixels were not retained. Geometry alone cannot safely distinguish the known false separate observation from a genuine adjacent entrant. The fix preserves genuine nearby/crossing objects rather than imposing a one-ID quota.

## Implemented behavior

motion_v2 uses global assignment among valid geometry pairs, with a proportional 20% cost discount for confidence ≥ 0.6. Recent tracks can use max(predicted, last-box) IoU ≥ 0.38 within 0.12 seconds to rescue association. Exact same-class/box duplicate births are suppressed; established tracks stay distinct. Existing class, expiry, birth-confidence and confirmation gates remain.

Confidence cascades and an additive bonus were rejected after tests exposed ID hijacking by close entrants. Current regressions cover both detection orders and very small offsets, distinct objects, class/confidence changes, occlusion, entry/exit, resets and time edges. New-capture provenance identifies motion_v2 and its actual settings; historical motion_v1 parsing/outbox interpretation remains supported. No global record merging or historical relabeling was introduced.

Reviewer found that the optional study gate could approve a legacy tracker bundle for v2. The corrected gate compares actual tracker revision, confirmation and retention settings, reports incompatibility for unsupported v2 bundles, and continues generic frames. Existing motion_v1 LV/MV/HV bundles are blocked under v2 until compatibility is updated and revalidated. Classification remains disabled by default.

## Demonstration and checks

The real TrackPersistence → TrackWriter → SQLite → PostgreSQL path processed all 4,933 replay frames in a disposable test schema. It saved two closed rows: source ID 1 with 4,128 hits and ID 6 with 25 hits, total 4,153. Seven other observations belonged to tracks that never confirmed. Watermark 5,867, pending/drops zero, matching CPU/OpenVINO/FP32/input 640 provenance and model hash were verified. Drain took 71.797 seconds for the unpaced burst; this is not sustained live-throughput evidence.

Six named public tables had identical before/after fingerprints: sites, cameras, model_versions, analysis_sessions, vehicle_tracks and vehicle_classes. Historical counts stayed 129 tracks, 10 sessions and five models. The writer stopped before cleanup and the disposable schema was absent afterward. DBA independently checked artifacts/counts/digest; it did not reconnect to inspect already-removed individual rows.

The first storage attempt exceeded an unjustified 60-second burst-drain budget; its failed log/result/outbox remain preserved. A later review exposed unsafe timeout teardown. Current cleanup retains the owned schema if its writer remains alive; three cleanup regressions and a real three-frame PostgreSQL smoke passed. The successful full replay used the earlier healthy cleanup path. It was not rerun under the new conditional helper, and the executed earlier harness hash was not captured. Input and tracker hashes remain recorded.

Current executed application suites:

| Check | Result | Evidence |
|---|---:|---|
| Full vision suite | 103 passed, 22.628 s | vision-tests-final.log |
| Full backend suite with isolated PostgreSQL | 108 passed, 11.731 s | qa/backend-result.json; qa/backend-tests.log |
| Cleanup failure/success guards | 3 passed | storage-cleanup-tests.log |
| Current cleanup real PostgreSQL smoke | Passed | teardown-smoke-result.json |

The 34 focused tracker tests and 22 worker tests overlap the full vision total. Earlier 201 tests and unchanged frontend checks are historical evidence, not new reruns. Reviewer resolved both study-provenance and timeout-teardown findings by inspecting the actual corrections, regressions and saved results. No additional actionable defect was supported in the corrected delta. Independent QA’s final verdict is **PARTIAL**: the demonstrated main split correction, storage correspondence and safety checks pass; the two-confirmed-track result fails the original one-person gate. QA found no additional actionable mismatch.

## Tracking-only CPU cost

Four alternating-order repetitions used BLAS/OMP one-thread limits. Independently recomputed values below are medians of per-repeat means:

| Case | Baseline ms/update | Candidate ms/update |
|---|---:|---:|
| 4,933 retained replay updates | 0.471425 | 0.423713 |
| Synthetic 1 object | 0.478947 | 0.525860 |
| Synthetic 20 objects | 3.894663 | 3.975800 |
| Synthetic 100 objects | 20.473367 | 20.432867 |
| Synthetic 300 objects | 74.293160 | 75.954660 |

Synthetic repetitions contain only 15 updates. Variability and mixed directions do not support a general speedup, end-to-end FPS or reliable tail-latency claim.

All evidence paths above are relative to output/vision/tracking-fix-2026-11-09. Tested tracker SHA-256: b12f1a7db4554bc1bbe7685832ed589f4d7f676e9f06b4a200d773252ae58862. Full roster, ownership, capability limits and acceptance state are in team-status.json. Root owns vision code/services; Backend Engineer owns the scoped backend modules/tests. PM owns only this report/status. No camera capture, GPU, installations, paid calls, external messages, deployment or commits were performed for this fix.

Normal API/dashboard/relay/PostgreSQL are healthy and idle after root’s reload. Camera and analysis are stopped with no capture/worker PID; pending/drops are zero. Root’s actual dashboard inspection showed a cleared preview and 129 historical tracks. Local environment and active-model configuration hashes stayed unchanged. Evidence: status-final.json and config-unchanged.json. No live post-fix test was performed.

QA independently executed the full backend suite using actual isolated PostgreSQL and verified fingerprints of all 20 public tables before/after: unchanged, with 129 tracks, 10 sessions, five models, revision b5c9d021a630 and zero remaining test schemas. Source hashes before/after matched. Evidence: qa/acceptance-evidence.json. The two application suites total **211 passing tests**, with the three cleanup regressions reported separately. All 18 bounded role contributions and final independent reviews are complete; this completes the offline delivery at the stated partial level.

