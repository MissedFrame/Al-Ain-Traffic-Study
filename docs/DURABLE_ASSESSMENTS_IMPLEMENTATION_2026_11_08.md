# Durable study assessments — 2026-11-08

Implemented and applied locally. The applicable independent regression evidence is **267 passing tests, zero remaining failures and zero skips**: 95 backend tests on actual PostgreSQL, 102 classification tests, and 70 unchanged vision regressions. The final one-line health correction was followed by full backend/classification retests; vision evidence comes from the preceding snapshot. Root owns implementation and local migration; Project Manager owns this report and `output/vision/durable-assessments-2026-11-08/team-status.json`.

The existing local PostgreSQL 18.6 database is now at `b5c9d021a630`. All 12 original-table full-row fingerprints were preserved, including 126 tracks, nine sessions and nine legacy vehicle classes. Classification remains disabled, with zero real study events; camera and API services were not started. Human-review writes, assessment UI, traffic counts, real accuracy and live throughput remain outside this task.

## Delivered behavior and acceptance

| Criterion | Supported evidence |
| --- | --- |
| Separate LV/MV/HV/MC taxonomy, immutable model history and provenance | Additive Alembic migration, PostgreSQL constraints/triggers, populated legacy upgrade/re-upgrade tests; original class codes and FK values preserved |
| Exact camera/session/source-track/bundle identity | Trusted prepared-camera and worker-ready context; pinned provenance/detector; real PostgreSQL rejection and cross-camera/session/revision checks |
| Idempotent and out-of-order delivery | Canonical-payload duplicate comparison; changed-payload conflicts quarantined; lower revisions retained; highest producer revision remains current |
| Before-track and closed-track results | PostgreSQL pending inbox receives before attachment; later real track creation permits attachment; closed track lifecycle remains unchanged |
| Replay, outage and restart | Existing bounded SQLite journal extended; actual post-PostgreSQL-commit SQLite deletion failure plus reopened writer; injected unavailable adapter followed by actual PostgreSQL recovery |
| Bounded, visible failure behavior | Pending inbox 10,000 rows/64 MiB; connected-attempt/active-age expiry; queue, journal, PostgreSQL receipt, attachment, drop and quarantine stages distinct |
| Compatible read APIs | Existing `GET /api/tracks` fields/cursor preserved plus nullable `study_assessment`; bounded per-track immutable-history endpoint; real PostgreSQL through in-process HTTP tests |
| Independent review and all-role participation | Fresh bounded contributions from all 18 canonical roles; final source review and independent QA; two supported regressions corrected and rechecked |
| Local backup, restore and application migration | Fresh private backup restored into a disposable database, clone upgrade/re-upgrade, all original fingerprints matched, then local additive migration and post-migration read smoke |

Metadata contains no crops, JPEGs, video or media blobs. Generic observations remain separate from study predictions. The P4 source revision counter is global to a worker session and can have gaps per track; arrival order does not define current state. A bundle change requires a new worker session.

Ingress acknowledgement is volatile. Only SQLite commit establishes local replayable receipt; SQLite removal follows PostgreSQL commit. PostgreSQL receipt can precede attachment. These boundaries do not establish lossless enqueue or exactly-once delivery. The installed SQLite 3.50.4 uses rollback `DELETE` journaling with `synchronous=FULL` because it predates the documented WAL concurrency fix; fixed runtimes can use WAL. Serialized payload limits do not cap physical journal/database disk allocation.

## Actual independent verification

| Suite | Applicable final result | Runner duration | Evidence |
| --- | --- | ---: | --- |
| Backend, including real PostgreSQL | 95 passed, zero skips/errors/failures | 9.477 s | `qa-backend-retest.log`, `qa-backend-retest-result.json` |
| Classification | 102 passed, zero skips/errors/failures | 2.584 s | `qa-classification-retest.log`, `qa-classification-retest-result.json` |
| Vision | 70 passed, zero skips/errors/failures | 17.445 s | `qa-vision.log`, `qa-vision-result.json`; preceding snapshot, unaffected by the final gauge expression |

Commands, environment, coverage and limitations are in `qa-report.md` and `qa-report.json`. Suites ran sequentially in existing CPU environments. PostgreSQL tests used disposable schemas with the loopback connection resolved in-process; credentials were not printed. The vertical test uses a synthetic worker, actual `TrackPersistence`/`TrackWriter`, actual PostgreSQL and FastAPI TestClient. It proves storage/read integration, not a live classifier or external API listener.

Project Manager independently reconciled all 17 QA artifact hashes in `qa-evidence-hashes.json`, including original failure logs, retest logs/results and reports.

The initial frozen run had 267 tests: 266 passed and one failed. QA established a deterministic legacy health regression: `snapshot.pending` counted queued plus in-flight work, while the legacy contract counts queued work. Root restored queued-only reporting in legacy mode and kept outstanding reporting in persistence mode. The original assertion was retained. Full classification and backend retests passed; the original failure log remains preserved. Counts above do not double-count retests.

Reviewer also found classification-enabled running restart routes bound the new camera before stopping the current analysis, causing HTTP 500. Root corrected ordering and added restart regressions. Reviewer independently exercised actual supervisor stop/bind/restart methods with a fake process and stubbed start; both endpoints returned 200. Its 26 focused checks are separate evidence, not added to the 267 suite total.

Final Reviewer reports no unresolved actionable finding. All 18 source hashes match the final manifest; its SHA-256 is `6914e504622a4e0bfb760f42d7f5c8feb8d4418dd789e8e65be2a6c936fa4df9`. Reviewer verified the final gauge delta changes one expression only, preserving capacity/drain/retry behavior. Six actual before-images match initial baseline hashes. Before-images for `models.py` and `persistence.py` were unavailable, so those received full current-source review; no exact historical diff or complete before-image rollback claim is made.

## Local migration and backup evidence

`migration-applied.json` records a fresh backup at `data/backups/pre-assessments-5428287673d94f3e84f8e143a8153925.dump`, 43,831 bytes, SHA-256 `ca46a74e79c17f192f72a2ec817e1c01741080ad9fbe5478f358a67d6d1a328a`. Root restored this backup into its own disposable database, verified original rows, upgraded/re-upgraded the clone, and applied the reviewed additive migration locally. No application reset, existing-track deletion, role change or new service was performed.

Project Manager independently verified the backup exists and matches its size/hash, all 12 table fingerprints match both restored and post-migration data, and the report records `applied_to_local_project=true`/`local_revision=b5c9d021a630`. It also reconciled the 18 final source hashes and all 92 initial baseline files: exactly eight intentional existing runtime/migration files changed; the other 84, including `.env`, frontend, detector/tracker, contracts and locked environments, retain their baseline hashes.

`post-migration-verification.json` records actual PostgreSQL 18.6, 126 tracks, nine sessions, zero study events, separate `HV/LV/MC/MV` study classes and no leftover restore databases. Read-only in-process HTTP smoke returned 200 for a 50-track page with all legacy assessments null and 200/empty for the first track's history. This used real `SessionLocal` and router without starting API/camera lifespan. The root-executed operation and observation are distinct from PM artifact/hash reconciliation.

Root's `acceptance.json` additionally records the API port not listening, zero USB capture processes, unchanged application configuration/OpenVINO lock and the final 18 source hashes matching. P5's storage/read subset is complete; the [P5 plan](training-plans/05_DATABASE_API_AND_DASHBOARD.md) and [operator guide](DURABLE_ASSESSMENT_STORAGE.md) identify the separate future work.

Earlier backup verification, initial fingerprint-comparison attempts and original test failures remain retained. Fingerprints use UTC/ISO canonical timestamp serialization; an initial formatting mismatch was corrected in the verifier, rather than changing existing data.

## Fresh full-team contributions

| Role | Actual bounded contribution |
| --- | --- |
| Project Manager | Ownership, acceptance/evidence records, roster, source/artifact reconciliation and closeout |
| Architect | Exact trusted identity, separate revision domains, immutable history and receipt/attachment boundaries |
| Backend Engineer | Premature handoff deduplication/acknowledgement and FIFO dependency hazards; persistence owner implemented schema/journal/inbox/tests |
| Database Administrator | Alembic URL-override isolation hazard, actual populated migration proof and preservation requirements |
| Researcher | Three official pages actually retrieved through connected Firecrawl; engine/transaction/durability implications |
| Business Analyst | Model-only scope and observable acceptance; no business-policy ambiguity blocking this slice |
| Data Engineer | Volatile context-cache retry and event-loss accounting gaps; inbox capacity and acknowledgement boundaries |
| Data Analyst | Delivery/event/attachment/projection grains, cohort reconciliation and no volume/accuracy inference |
| DevOps Engineer | Best-effort stop, pending versus cumulative gauges, physical disk limits and replay-preserving rollback |
| Frontend Engineer | Additive response compatibility; current panel ignores assessment and still hardcodes “Not classified” |
| Full-Stack Developer | Prepared-context fencing, late drain, migration-before-code and API/storage boundaries |
| Tech Lead | Pinned bundle/session contract and isolated migration → actual PostgreSQL → recovery proof sequence |
| Security Engineer | Bounded source-only privacy/identity/bounds assessment; no supported finding within its three-file scope |
| UI Designer | UI work N/A for backend slice; separate observed/study presentation verified in source |
| UX Designer | Disabled classifier differs from actual assessment status; recovery/durability claim limits; UI research N/A |
| Unit Tester | Concrete source coverage gaps led to actual acknowledgement-boundary/recovery/identity tests |
| Reviewer | Independent final source review, two supported findings, correction checks and stable final hashes |
| QA Engineer | Actual PostgreSQL/backend/classification/vision execution, original failure, final retests and coverage report |

Canonical definitions were discovered under `C:/Users/divan/.codex/agents`; no project agent directory was present. Full-team, Project Manager and alignment skills were applied alongside the relevant role skills, code review and official-document research. Existing authorization covered this local implementation, additive local migration and disposable PostgreSQL tests. No recursive worker delegation occurred.

Firecrawl actually returned HTTP 200/`isError=false` for the [PostgreSQL 18 INSERT reference](https://www.postgresql.org/docs/18/sql-insert.html), [SQLAlchemy Session basics](https://docs.sqlalchemy.org/en/20/orm/session_basics.html) and [SQLite WAL documentation](https://sqlite.org/wal.html). Scrape IDs are `01a1bca4-9032-704f-aa7c-0097a97b5c21`, `01a1bca4-905e-774c-b3b5-73330aeea4f3` and `01a1bca4-906a-745e-95b8-425ad9a31b4f`. Initial parameter-validation errors were corrected. No private source/payload was uploaded; unrelated connected database, design, CRM, career and deployment tools were not needed. These sources establish primitive behavior, not the tested application's correctness.

## Remaining boundaries

The current frontend still displays “Not classified”; assessment presentation, review writes and human adjudication remain separate P5 work. No approved real classifier or reviewed representative traffic data was supplied. No accuracy, exhaustive coverage denominator, traffic-volume, live FPS, representative capacity, external deployment or production recovery claim is made.

Outage testing injected connection-adapter failure and recovered to real PostgreSQL; it did not stop the server. Crash tests faulted the actual local acknowledgement boundary and restarted the writer; they did not cut power or kill a real inference process. Stop remains bounded best effort. Native jobs that never emitted metadata and events lost before journal commit cannot be recovered by this layer. No physical power-loss durability or throughput benchmark was performed.

Operational rollback disables classifier compute/new submissions while preserving the journal, inbox, history and replay. Data deletion/schema downgrade is not rollback for this feature. No camera/API service was started, no model was trained/promoted/activated, and no installation, external message or deployment occurred. No background supervision continues after closeout.

