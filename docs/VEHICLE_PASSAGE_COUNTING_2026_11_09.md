# Vehicle passage counting — 2026-11-09

Delivered and verified in the bounded offline environment, including revision history and safe demo cleanup. Camera remained stopped throughout.

The feature counts every stable crossing, including genuine returns, for generic car, motorcycle, bus and truck observations. Person/bicycle tracking stays intact but contributes no passage events. These are observed passages, not globally unique vehicles, turning movements or validated LV/MV/HV categories. Generated metadata demonstrated the software; road accuracy and camera operation were not tested.

## Implemented behavior

Operators configure normalized finite lines while capture/analysis is stopped. Each save creates an immutable named revision, with site timezone and full configuration pinned to subsequent sessions and SQLite frame payloads. Existing frames without context produce no counts. No arbitrary line was created for the real camera, and no historical last-box backcount occurs.

The engine uses actual bottom-centre observations, a 0.01 default deadband, two stable observations and a 0.5-second maximum gap. It checks finite-segment intersection and temporal direction; crossing time is interpolated between observed anchors without synthesizing frames. Every crossing gets a per-session/line/source-track ordinal. Tentative evidence may be staged, but passage events require a confirmed track row.

Track updates, counting state, immutable events, analysed-frame coverage and frame watermark commit together. Retry/restart behavior is idempotent; line changes cannot reinterpret queued data. Independent review’s duplicate-ID observation was corrected by canonical last-wins handling before class filtering, with a real PostgreSQL regression.

The API calculates 15-minute/hour/local-day totals from committed events and coverage in one repeatable-read snapshot. UTC bounds and offset-bearing local labels preserve timezone/fold identity; late commits update their original event-time buckets. Every result stays provisional. Coverage is none or partial; two analysed frames do not establish complete 15-minute observation or verified zero traffic.

## Working offline demonstration

The isolated fixture used the real writer, PostgreSQL, production query API and current passage panel. Site timezone Asia/Dubai selected 2026-11-10 while the browser’s local date was 2026-11-09. Independent QA read the actual fixture schema in a read-only transaction; Data Analyst reconstructed expected events from generated geometry/timestamps.

Five events came from four eligible generated track IDs: **Forward 3, Return 2; car 2, motorcycle 1, bus 1, truck 1**. The car’s genuine return was counted again. Twelve person/bicycle observations produced no passage events.

Four crossings between frames 2–3 interpolate to 00:14:59.925+04:00; the car’s return between 4–5 interpolates to 00:15:00.025+04:00. Later stability confirmation did not move events into the wrong bucket.

| Site-local 15-minute bucket | Recorded events | Analysed frames | Coverage/display |
|---|---:|---:|---|
| 00:00 | 4 | 3 | Partial |
| 00:15 | 1 | 3 | Partial |
| 00:30 | 0 | 0 | None; UI — |
| 00:45 | 0 | 2 | Partial; observed 0 events in two frames |

Hourly and daily results reconcile to 5 events and 8 frames. QA verified source-track ordinals 1/2, event/track/context joins, closed session/watermark 8 and zero remaining runtime states. Actual daily/hourly and quarter-hour screenshots match PostgreSQL/API results. Root’s browser-proof.json records the interaction; QA independently checked its IDs/config hashes and images. The operator saved a new v2 line at y=.6 through the UI, saw no observations and an explicit camera-not-started notice, then selected disabled historical v1 at y=.5 and saw its unchanged five events. This demonstrates prospective revisions without retrocounting under new geometry.

## Tests, migration and review

| Check | Actual result |
|---|---|
| Canonical full backend suite | 159 passed, 19.703 seconds, zero skips |
| Targeted API label-limit recheck after minor alignment | 1 affected test passed; overlaps suite |
| Final frontend helper checks and TypeScript/Vite build | 8 passed; build passed |
| Independent actual Alembic-chain verification | 1 passed; isolated upgrade/downgrade/re-upgrade |
| Independent scoped PG/API fixture checks | Passed; read-only |
| Independent source review | Counting product path has no supported actionable defect |

The full suite includes 12 engine, 8 real PostgreSQL store and 14 independent boundary methods; these are subsets, not extra totals. Frontend helper tests are distinct from the actual browser demonstration. Existing vision tests were not rerun for unchanged vision code.

The additive local migration advanced b5c9d021a630 → c6d8e012b741. A generated backup was actually restored/upgraded and idempotence checked before apply. All 19 legacy data-table fingerprints and 129 tracks/10 sessions/five models were preserved; Alembic’s revision changed intentionally. The disposable restore database was removed. Final root runtime verification confirms normal API/database/relay healthy; camera/analysis stopped with no worker PID, stream false and pending/ingress/journal zero. Real-camera counting lines remain empty and configurable.

Reviewer found unsafe failure cleanup in the demo harness. The corrected conditional guard retains and reports the owned schema if the writer stays alive or close raises, before pool disposal or DROP. Three mocked cleanup regressions and a separate real one-frame TrackWriter/SQL smoke passed. Reviewer and QA inspected the correction and closed P2. The byte-exact server source used for the earlier successful UI run was preserved; current helper smoke/guard checks are separate evidence, with no amended UI rerun claimed.

## Evidence and scope

Evidence root: output/vision/passage-counting-2026-11-09. Key artifacts: backend-tests.log; frontend/{focused-tests.log,build.log}; unit/independent-boundaries-initial-result.json; dba/{migration-report.md,migration-evidence.json}; migration/migration-applied.json; data-analysis/reconciliation.json; qa/{fixture-readback.json,report.md}; offline-daily-hourly.jpg; offline-quarter-hour.jpg; browser-proof.json; demo-cleanup-tests.log; demo-cleanup-smoke-result.json; final-runtime-verification.json. Frozen interfaces and exact parameter limits are in contract.md; all 18 bounded role contributions are tracked in team-status.json.

Root owns engine/store/hooks, migration application and demo lifecycle; Backend Engineer owns ORM/migration/API/intervals; Frontend Engineer owns panel/client wiring/helpers. PM edits only this report/status/contract. No capture, recording, GPU, installations, paid calls, external messages, deployment, commits, historical backfill or unique-physical-identity guarantee. Final road acceptance remains unperformed.

Final lifecycle evidence: final-runtime-verification.json records all 19 legacy data fingerprints still exact, all five new public passage tables empty, no test schemas or temporary restore databases, unchanged .env/active-model hashes, and real camera still unconfigured. Normal web ports 8000/5173 remain available; demo ports 18081/15173 and the demo server process are absent. Normal API OpenAPI exposes the final 80-character direction-label limit. This is root-executed final verification, following independent QA’s earlier API/PG/browser checks; no extra agent runtime rerun is implied.

All 18 bounded role contributions and final independent QA/Reviewer closure are complete. QA’s verdict is PASS for the exercised generated-metadata PG → API → browser/history flow. Road accuracy, physical unique identity, live capture/inference capacity and comprehensive accessibility remain unverified; this feature is not acceptance of the complete traffic study.
