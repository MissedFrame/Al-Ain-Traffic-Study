# System optimization audit — 2026-11-10

**Retain FastAPI, React, PostgreSQL and the selected OpenVINO CPU pipeline. Improve lifecycle reliability, source-time correctness and operator state recovery before adding model/runtime complexity.** This was an analysis-only audit: no fixes, setting changes, schema changes or new test history were implemented.

The highest-priority finding is a reproduced lost-session-close path under full ingress. The strongest performance result validates an output publisher that is already selected. Further throughput claims require a complete application measurement. Daily counts and TMD software work locally; representative field accuracy and the original complete traffic-study deliverables remain unaccepted.

## Current system and the important boundaries

```mermaid
flowchart LR
    S[Capture or recorded file] --> R[Frame reader]
    R --> C[OpenVINO CPU detector and tracker]
    C --> O[JPEG and metadata\nselected output publisher]
    O --> A[stdout / AnalysisSupervisor]
    A --> V[Latest preview and live status]
    V --> UI[React]
    A --> Q[Volatile RAM ingress]
    E[Stop or worker failure\nsession-close callback] -->|False can be ignored when full| Q
    Q --> J[SQLite DELETE / FULL journal]
    J --> P[PostgreSQL transaction\ntracks, states, events, coverage, watermark]
    P --> API[Scoped reports API]
    API --> UI
    C -. Optional classification handoff\ncurrently disabled .-> CL[Study classification and assessment tools]
    CL -.-> Q
    classDef risk fill:#fff0d8,stroke:#b86e00
    class Q,E risk
```

Queue acceptance, SQLite durability and PostgreSQL application are separate acknowledgements. Journaled frame state/events/watermark commit before SQLite deletion; preserve this guarantee. Preview, transport and persistence add work beyond detector timing. The isolated CPU experiment excludes actual stdout blocking, supervisor, database, reports and browser.

Current retained baseline: **167 tracks, 12 sessions, seven models, six passage events and six turning events**. USB capture and analysis are stopped. The active selection is YOLOv8n, input 640, FP32, OpenVINO CPU, six performance-core threads, one inference request, with the existing publisher enabled. PostgreSQL 18.6 runs natively on Windows; installed React is 19.3.1. There is no resolvable Git HEAD; evidence identifies inspected files by hashes.

## Prioritized proposals

These are proposals for a later authorized implementation. Effort is a qualitative scope assessment, not a delivery estimate.

|Priority / evidence|Recommended work and project need|Benefit and risk|Next acceptance gate|
|---|---|---|---|
|**1 — Reproduced correctness failure**|Preserve ordered session-close ownership when ingress is full. `end_session()` returns False; supervisor ignores it, clears its session and does not retry.|Avoid orphaned session/track/counting state under pressure. No measured FPS benefit. Small–medium change; admission/order/retry semantics can introduce regressions.|Keep the failing invariant. Choose same-FIFO control reserve plus explicit pending-close ownership; decide startup gating versus a bounded pending-session ledger. Prove eventual one-time ordered close, visible bounded failure, no accepted-frame displacement, and real-PG rollback/replay integrity.|
|**2 — Source-established time contract gap**|Use original file PTS and an explicit declared origin for offline event time; separate it from receipt/progress/UI freshness.|Reproducible gap rules, crossings and report dates across processing speeds. Actual normal-reader count divergence remains unmeasured. Medium semantic risk.|VFR/missing/repeated/backward PTS tests, historical recording/testclock origins, and full stdout→API/browser replay: correct historical event buckets alongside fresh preview and healthy receipt/progress.|
|**3 — Two independently challenged passage defects**|Repair PassagePanel draft recovery and uncertain **create** outcomes. Keep registry generation guards conditional on future supported multi-source transitions.|Prevent lost operator work and duplicate immutable revisions after an unknown create outcome. No current wrong-camera defect is established. Runtime impact unmeasured; medium async-state risk.|Controlled mounted scenarios: interrupted catalog read preserves draft; committed create with lost response requires reconciliation; future registry transitions need their own scope/generation tests before exposure. Reject assumptions about duplicate events or idempotent enable writes.|
|**4 — Requirements/quality gate**|Agree study acceptance and collect independent evidence before changing models or counting policies.|Direct effort toward valid survey outputs and known clipping/identity uncertainty. Accuracy gain unknown; collecting/reviewing representative permitted footage is substantial work.|Approved taxonomy/ambiguity policy, grouped source/session/vehicle splits, frozen held-out physical references and owner-approved thresholds. Account for certain matches, misses, wrong routes, extras and unresolved cases separately.|
|**5 — Recovery and provenance gate**|Refresh recovery proof for retained data and bind a reproducible release snapshot.|Latest verified restore predates 19 tracks/one session/one model/six turning events. Current RPO/RTO and independent storage remain unknown; restore operations carry target/disk risks.|Owner agrees loss/time/retention targets; separately authorize fresh backup and isolated timed restore, content/schema reconciliation and application readback. Bind hashes, locks, model/config, migration and test identities.|
|**6 — Measurement-gated resource work**|Measure recovery fairness and idle bookkeeping before tuning; keep portrait-preview resizing low priority.|A bounded replay quantum could reduce volatile ingress age; benefit unmeasured. Exact idle-writer SQL rate is unknown. Portrait resizing saves about 1 ms / 39% JPEG bytes with detail loss; current landscape USB is unchanged.|Backlog/slow-consumer ordering+shutdown tests; latency/freshness targets for bookkeeping; readability check before optional portrait sizing. Preserve SQLite FULL and PostgreSQL atomicity.|

### Why the first three are credible

**Closure:** actual writer→adapter→supervisor probes independently ran twice. Each run produced **three tests: two characterizations pass, one closure contract fails, zero errors**. With queue size 1 and a valid queued frame, closure returns False, writer retains its old session, supervisor returns stopped with `last_error=None`, and a second Stop after capacity is freed makes no closure attempt. The missing marker occurs before SQLite; this does not prove loss of already journaled records. Sources: `persistence.py:324–338`, `tracking.py:131–136`, `analysis.py:246–247,957–961`. [Unit evidence](../output/audits/system-2026-11-10/unit/report.md), [independent QA](../output/audits/system-2026-11-10/qa/report.md).

**Offline time:** `vision/worker.py:152–163` assigns decode wall time. The successful actual-video diagnostic instead mapped original PTS to declared TESTCLOCK. Identical synthetic anchors emitted 1/0/0 turns under regular, delayed and clamped timelines; this proves engine clock sensitivity, not actual normal-reader event-count divergence. The future contract must preserve the supervisor's existing independent receipt/monotonic progress clocks (`analysis.py:932–933,329–352`). React preview freshness currently uses frame event timestamp (`AnalysisPanel.tsx:16–18,207–211`); a one-line historic-time substitution would make newly delivered frames appear stale. [Counting audit](../output/audits/system-2026-11-10/counting-data/report.md), [architecture decisions](../output/audits/system-2026-11-10/architecture/report.md).

**Frontend recovery:** a passage catalog failure clears camera scope and resets the unsaved form. A lost response after same-name passage creation permits retry, while backend creation commits `max(version)+1` and disables the old revision. Repeating an absolute `enabled` payload is idempotent for that row and does not create a version. Independent cross-layer review rejected the initially suspected current registry A→B wrong-camera defect: globally unique media paths plus a single configured eligible stream permit only one activatable identity, and ordinary current APIs provide no path-update/delete/disable transition to another. The generic late-response ordering remains a conditional future multi-source hardening case. Both current passage paths were independently source-checked; mounted failure injection was not performed. [Frontend evidence and line references](../output/audits/system-2026-11-10/frontend/report.md).

## What was actually measured

|Experiment|Result|Interpretation limit|
|---|---|---|
|Three fresh-process CPU pairs, 285 original frames each,AB/BA/AB|Compatibility 17.77/18.61/18.94FPS; already-active publisher 31.33/31.48/31.49FPS. All six object/tracking traces have identical SHA256.|Existing scheduling parity/throughput on one clip; no new optimization, physical accuracy, live 30 FPS or integrated-capacity claim. Overlapping stages cannot be summed.|
|Six portrait frames × 15 paired codec repetitions|Width960 policy 10.69 ms versus max-edge960 prototype 9.65 ms; mean JPEG 183240→111335bytes. Preview 720×1280→540×960.|Approximately 1 ms and 39% bytes saved, with detail loss. Landscape 1280×720 control had exact same bytes; no current USB FPS improvement.|
|Read-only PostgreSQL audit|Tiny healthy tables (~1.99 MB), 64 valid indexes, 319 constraints, 19 triggers; no tested integrity violations. Eight-second interval recorded assessment-table scan activity while capture/classifier stopped.|Existing statistics cannot attribute exact statements/rates to normal writer. Twelve own health SELECTs median 0.531 ms are audit-client measurements, not normal idle load or overload.|
|Controlled 5 s actual idle writer with READONLY PostgreSQL|SELECT FOR UPDATE was rejected 25006: four failed attempts, no successful writer SQL/health queries. Thread stopped and owned SQLite retained.|Failure/error-backoff evidence only. Guard was not weakened; no normal idle-rate extrapolation.|

[CPU methods/raw results](../output/audits/system-2026-11-10/cpu-report.md) · [Database methods/results](../output/audits/system-2026-11-10/database/report.md). The production JPEG/base64 stage includes JPEG encoding and base64/string conversion; it is distinct from the codec+resize-only probe and their timings cannot be subtracted. JSON serialization averaged 0.732 ms/message; no actual pipe-blocking measurement supports a binary-protocol rewrite.

## Study readiness and architecture choices

The original deck calls for minimum 72-hour continuous recording, time-synchronised/calibrated measurements, volume/TMD, LV/MV/HV/MC classification and speed summaries and six reconciled deliverables. The deck supplies no numeric FPS threshold. Dare's explicit engineering target is **30 NEW fully analysed frames/second** (an earlier aspiration was at least 20); this target is not demonstrated by the isolated experiment. Field accuracy, coverage-completeness and RPO/RTO acceptance policies still need owner decisions; do not invent their thresholds. Current recording/calibration/assessment evidence does not establish those deliverables. This is an acceptance gap for the intended study, not permission to implement every deck feature now.

Taxonomy, annotation, CPU training, live integration, assessment and release **tools exist**. Inspected classifier/pilot/release registries do not establish an accepted trained project LV/MV/HV/MC model: active YOLOv8n is generic, configured project bundle/evaluation are null, classifier directory has README only and retained readiness is blocked. Synthetic optimizer/export/checkpoint smoke candidates are acknowledged; this does not assert absence of private models/footage elsewhere. [Original slide traceability and six gates](../output/audits/system-2026-11-10/requirements/report.md).

Start quality visibility with bounded offline diagnostics for clipping, endpoint proximity, bracket gaps, ended-ID and incomplete-path reasons. The four certain physical matches and two unscored events do not establish accuracy, precision or two false positives. Tracker identity retention and countable-path continuity are intentionally different. Do not automatically merge IDs, extend gaps or reject endpoints without independent scoring.

Keep the current stack, transaction boundaries, selected CPU path and valid indexes. SQLite 3.50.4 is in the affected WAL range; the current DELETE/FULL safeguard is correct. `traffic_app` lacks superuser/CREATEROLE/CREATEDB flags but owns the public tables and has database/schema CREATE privileges. Ownership is a trust boundary; stronger migration/runtime separation is conditional on future credential sharing or exposure, not a demonstrated current exploit. README/progress statements need a later scoped reconciliation with implemented TMD mechanics; correcting documentation alone does not establish field readiness.

## Evidence and closeout

All 18 canonical roles participated through bounded passes. Fresh official sources support the proposals: [Python 3.12 queue](https://docs.python.org/3.12/library/queue.html), [thread joins](https://docs.python.org/3.12/library/threading.html), [React effect ordering](https://react.dev/reference/react/useEffect), [HTTP non-idempotent retry semantics](https://www.rfc-editor.org/rfc/rfc9110.html#section-9.2.2), [PostgreSQL 18 statistics](https://www.postgresql.org/docs/18/monitoring-stats.html), [PyAV time](https://pyav.org/docs/stable/api/time.html), [SQLite WAL reset bug](https://www.sqlite.org/wal.html#walresetbug). Documentation supports decisions; local probes establish runtime observations. Queue.shutdown is not a Python 3.12 solution.

Root's 13:49:47 UTC preservation guard reports all 10,622 inspected application/runtime/dependency fingerprints unchanged and every public row digest unchanged, with no added test history. Settings/registry remain unchanged; USB/analysis stopped/PIDnull, pending 0 and API/database/relay healthy. [Guard](../output/audits/system-2026-11-10/preservation-final.json). Unit's failing invariant remains unfixed. No installed dependency, model/default change, camera/GPU run, schema/history change, paid connector, private external upload, commit or deployment occurred.

Independent QA reproduced the closure failure and passed 166 artifact hash/arithmetic/shape assertions (not product tests). QA/Reviewer narrowed the current frontend findings to the two passage paths and rejected the registry current-trigger claim. Codec raw per-encode samples were not retained; independent verification covers the retained script and aggregate arithmetic, while landscape byte equality is an owner-executed assertion. Reviewer final deliverable delta check is complete with no further actionable audit defect; no fixes or corrected-build retests occurred. Detailed role/evidence status: `output/audits/system-2026-11-10/team-status.json`. Recommendations remain unimplemented; the next authorized work should select a bounded contract/repair and its acceptance gate, rather than promise FPS or field accuracy.


