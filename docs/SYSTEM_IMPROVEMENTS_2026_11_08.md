# CPU system improvements before P5

Date: 2026-11-08. Outcome: verified local component improvements and correctness safeguards, with fresh bounded participation from all 18 personal roles. Independent QA supports **228 passed, eight PostgreSQL tests skipped, zero failures/errors**. Code ownership stayed with the root implementation owners; Project Manager owns this document and the accompanying `output/vision/system-audit-2026-11-08/team-status.json` record.

The selected detector remains YOLOv8m at 640 pixels on OpenVINO CPU, FP32 and six threads. Classification remains disabled. No camera, API service, model training/promotion, database migration or deployment is part of this audit. Approved representative labelled footage and an accepted real classifier are absent, so ground-truth accuracy gains and full live FPS cannot be established by these checks.

## Acceptance and evidence

| Criterion | Current state | Evidence or owner |
| --- | --- | --- |
| Remove measured redundant work with exact output preservation | Supported locally | Four paired synthetic serializer workloads, matching before/after wire hashes; independent review and tests |
| Correct reachable classification coverage/admission defects | Supported locally | Eight audit regressions, including saturation/deadline/completed-evidence zero-crop assertions and observation-only Stop |
| Fresh contribution from all 18 personal roles | Complete for assigned scope | Actual role contributions and limits in team status; no manufactured design/operations work |
| Independent final artifact review | Complete for bounded delta | `reviewer-final.json`; test-contention finding resolved, no remaining supported actionable finding |
| Independent isolated regression QA | Passed within scope | Final classification 97, unchanged vision 70 and backend 61 passed; eight PostgreSQL skips |
| Real traffic accuracy, full live throughput, P5 durable delivery | Outstanding | Approved data/labels, real classifier, live authorization and P5 implementation prerequisites |

Historical P4 evidence was 209 passed and eight PostgreSQL skips. The fresh evidence below supersedes that count for this audit's exercised scope. The historical 126-track count is not a new database observation.

## Decisions and boundaries

- Preserve frame pixels, generic class order, track IDs, numerical precision and default-off classification behavior.
- Keep protocol framing/validation and bounded queue ownership intact when removing serialization overhead.
- Separate component latency/capacity from full pipeline FPS; compare paired inputs and exact serialized outputs where applicable.
- Do not substitute an unvalidated quality threshold or invented accuracy percentage for accepted calibration policy.
- P4 source plumbing does not complete P5 durable assessment handoff, idempotent replay/order, closed-track attachment or registry-camera identity.

## Measured component result

The protocol owner removed duplicate JSON serialization using an optional already-serialized line sink. Dictionary callbacks remain supported. The retained reference and current path produce identical SHA-256 values for every paired synthetic workload below. Each workload has 300 objects and seven samples; timing covers serialization, size checking and a discard text sink.

| JSONL wire bytes, including newline | Before CPU median | After CPU median | CPU reduction |
| ---: | ---: | ---: | ---: |
| 33,948 | 0.672 ms | 0.344 ms | 48.84% |
| 378,012 | 1.836 ms | 0.898 ms | 51.06% |
| 1,426,588 | 6.500 ms | 2.750 ms | 57.69% |
| 2,097,152 | 8.594 ms | 3.906 ms | 54.55% |

Evidence: `output/vision/system-audit-2026-11-08/protocol-paired.json`, `protocol-benchmark.py`, `protocol-before.py` and `protocol-worker-before.py`. Project Manager inspected the report; Reviewer reconciled its source hashes and exact reference paths. These are component measurements, not pipe throughput, detector inference, live FPS, lower full-process memory or model accuracy measurements. QA independently exercised the output contract; it did not rerun the benchmark.

## Correctness and admission safeguards

Source checks identified two related issues. Job-count saturation was checked after crop allocation/quality work despite available byte budget. Also, confirmed eligible tracks rejected for crop quality or capacity were never observed by aggregation, so they could disappear from assessment reporting. The implementation adds token-aware pre-copy checks and bounded metadata observation before crop decisions. Rejected views remain zero accepted evidence and can reach the existing pending-to-unknown deadline. Stop now finalizes observation-only pending states. Authoritative submission repeats deadline/evidence checks because the worker can change state after the advisory pre-copy check. No numerical quality thresholds, model, image preprocessing, precision or tracker rules changed.

Reporting must reconcile unique eligible generic-track identities by camera/session/window. Jobs, accepted samples, revisions and occurrence counters are different units. Bounded state/result/lock loss still prevents assessment rows alone from proving exhaustive coverage. This is a coverage-accounting correction, not a demonstrated improvement in classifier accuracy.

The Backend pass identified an existing source-level reset/consumer callback gap in `study_classification/handoff.py`; no runtime reproduction was performed. An already-leased consumer callback can continue after reset. The Full-Stack pass also confirms that supervisor Stop invalidates the session before worker-finalized assessment delivery. The production study consumer is currently unwired and activation remains blocked. Root and Reviewer retain exact consumer identity checks, valid late closed-track attachment and durable drain/replay as explicit P5 acceptance dependencies. This patch does not guarantee cancellation of an executing callback or persisted delivery of local terminal results.

## Specialist and capability evidence

The 18 canonical definitions were discovered under `C:/Users/divan/.codex/agents`; no project `.codex/agents` or `.agents` directory was present. Project Manager coordinates directly. A single advisory slot is used while the dedicated implementation worker is active. Specialists have no recursive delegation or product-edit ownership during their advisory passes.

| Role | Actual bounded contribution |
| --- | --- |
| Project Manager | Scope, ownership, fresh roster, evidence records and closeout |
| Researcher | Connected Firecrawl official OpenVINO scheduling verification; historical/current model distinction |
| Architect | Job-count saturation before crop-copy gap and ownership acceptance gate |
| Business Analyst | Exact output, evidence/admission and P4/P5 claim boundaries |
| Data Engineer | Protocol/worker serialization change, focused tests and paired benchmark |
| Backend Engineer | JSONL/parser/session compatibility; existing handoff callback timing gap |
| Data Analyst | Unique eligible-track denominators, rejected-track coverage and Stop censoring |
| Database Administrator | No schema operation needed; receipt versus durability and replay invariants |
| DevOps Engineer | Default-off/provenance/single-producer checks; hashes alone are not rollback contents |
| Frontend Engineer | No client change required; preserve cursors, polling and metric meanings |
| Full-Stack Developer | Generic path connected; study path intentionally gated; Stop delivery remains a P5 concern |
| Tech Lead | Admission/output contracts; authoritative submission must recheck evidence/deadline |
| Security Engineer | Fresh source-only privacy/bounds/default-off pass; no supported actionable finding |
| UI Designer | Current UI edits not applicable; future study presentation depends on P5 API |
| UX Designer | Disabled availability versus pending/unknown meaning; track records are not traffic volumes |
| Unit Tester | Independent coverage review; requested pipeline saturation and zero-crop assertions |
| Reviewer | Independent frozen-artifact/hash review; found and verified correction of test-only contention flaw; no remaining supported actionable finding |
| QA Engineer | Independent sequential suites, final classification retest and stable before/after hashes; skipped-layer accounting |

Full canonical instructions were read. Role details, source references and coverage limits are retained in `team-status.json`; an advisory contribution does not establish executed QA. Security completed this fresh source-only pass without the automatic rejection seen in a prior task. No active security testing or runtime certification is claimed.

Relevant skills read: `using-all-agents-skills-plugins`, `project-manager`, `align-before-action`, `code-review`, `code-refactoring` and `read-docs`. Existing authorization settles the local, reversible scope. Firecrawl developer search and a live official-page scrape actually succeeded (HTTP 200, scrape ID `01a1bc8a-657f-711d-aefd-2351f9e64cab`), with no private source uploaded. [OpenVINO scheduling guidance](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device/performance-hint-and-thread-scheduling.html) supports measuring contention and effective runtime settings; it does not establish six threads as universally optimal. The older `CPU_LIVE_OPTIMIZATION.md` describes YOLOv8n/four-thread results, not the current YOLOv8m configuration. Other design, CRM, job, cloud deployment and connected database tools have no necessary action for this local audit.

Rollback evidence includes the captured original protocol reference plus reconstructed pipeline/scheduler before-images. `before-image-verification.json` labels the reconstruction method and matches both before-images to the initial SHA-256 baseline. This establishes recoverable byte content, not a tested service rollback.

## Final verification and remaining gates

| Suite | Final applicable result | Unittest duration | Evidence |
| --- | --- | ---: | --- |
| Classification | 97 passed, zero skips/errors/failures | 2.720 s | `qa-final-delta2-classification.log`, `qa-final-delta2-result.json` |
| Vision | 70 passed, zero skips/errors/failures | 18.448 s | `qa-vision.log`, `qa-vision-result.json` |
| Backend | 61 passed, eight PostgreSQL skips, zero errors/failures | 3.868 s | `qa-backend.log`, `qa-backend-result.json` |

All commands exited zero using the existing environments and offline CPU controls. Commands and detailed coverage are in `qa-final-report.md`; final test-only delta evidence is retained under `qa-final-delta2-*`. Totals do not double-count retests. Generated static CPU graphs, generated video/fake detectors and temporary SQLite fixtures support the exercised contracts; the selected real detector was not profiled. No live API/browser/camera integration, PostgreSQL-backed acceptance or real traffic quality evaluation occurred.

Reviewer found one P2 test-reliability issue: one-shot nonblocking admission calls could legitimately reject under worker-lock contention, making setup or exact policy-counter assertions fail. The test-only correction retries within a bounded interval only when actual busy counters change; semantic rejections remain immediate. Final Reviewer source inspection resolved the finding and final independent classification QA passed. Earlier passing reports and the finding/correction history remain preserved; passing tests alone did not close the source finding.

`final-source-hashes.json` identifies the six final runtime/new-test artifacts. The final audit test hash is `66ff32678ce3645c587cbb6f6d149ccf8a4e3d0c227423136d6e3831637bf31c`. QA observed 145 path entries stable through its final run and all six frozen hashes matched. Reviewer also checked the operator guide hash. Project Manager independently reconciled 64 baseline files: exactly four intentional runtime changes (`protocol.py`, `vision/worker.py`, `scheduler.py`, `pipeline.py`), with the other 60 unchanged, including `.env`, detector/tracker code, backend/frontend/training code and locked environments. Root's `acceptance.json` independently records the same comparison, API port stopped and empty real dataset/permission files. No new historical database count was checked.

P4-02/04 gain tested coverage/admission safeguards; P4-05 gains a tested single-serialization output path while delivery remains non-durable. P4-06 still needs approved real bundles and representative replay. P5-02/06 still own durable idempotent delivery, replay/order, Stop handling and trusted camera/track identity; P5-01/03/04 and database/API/UI acceptance remain future implementation. Approved footage, annotations, taxonomy/rejection calibration and an accepted classifier are absent. No real model accuracy gain, exhaustive traffic denominator, live FPS, representative combined RAM/latency capacity, release or deployment readiness is claimed. No background supervision continues after this task.
