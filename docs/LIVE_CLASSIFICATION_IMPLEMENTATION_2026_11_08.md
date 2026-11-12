# P4 live classification implementation

Date: 2026-11-08. Outcome: local CPU-only classification plumbing is implemented and verified offline. Classification remains disabled; no accepted real classifier or active bundle was created.

The existing YOLOv8m detector, motion tracker and six generic labels remain the primary path. The camera and application services were not started. The initial API connection was refused; the historical 126-track PostgreSQL count was not freshly verified. No database migration, dependency installation, deployment, model promotion or real-data training occurred.

## Delivered behavior

- `study_classification/` supplies strict metadata contracts, composite local bundle validation, original-frame owned crops, RGB FP32 preprocessing, an explicitly pinned OpenVINO CPU adapter, bounded scheduling/evidence aggregation, serialized JSONL and a bounded non-durable backend handoff.
- Queue ownership covers pending and in-flight crops plus reserved preprocessing workspace: at most 16 jobs and 32 MiB. One worker, bounded track/evidence/result state, deadline accounting and Stop/session fences isolate classification from generic observations.
- Source-side and writer retries retain/coalesce assessments during queue saturation or lock contention until bounded expiry. Assessment revisions remain monotonic after evidence-state expiry. Reset rejects stale-generation events.
- Sampling occurs before crop allocation: a 500-ms pilot interval, at most five accepted submissions per track and 512 bounded sampling identities. These defaults are operational policy, not validated vehicle-quality or speed claims.
- `config/classification/` contains versioned result/bundle JSON Schemas, fabricated example metadata and contract guidance. `scripts/check_classification_bundle.py` provides read-only preflight. Settings default to disabled; application launch additionally requires P5 durable handoff and registry-camera integration.

## Verification

Final independent QA used existing environments with CPU/offline controls. All tracked production and new-test hashes matched before and after execution.

| Suite | Actual final result | Environment |
| --- | --- | --- |
| Classification | 78 passed, 0 failed, 2.760 s | `vision-training/.venv` |
| Vision | 70 passed, 0 failed, 11.941 s | `vision-openvino/.venv` |
| Backend | 61 passed, 8 PostgreSQL tests skipped, 3.786 s | `backend/.venv` |
| Total | **209 passed, 8 skipped, 0 failed** | Isolated local tests |

The final commands, from the project root, were:

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'
$env:CI='true'
$env:YOLO_AUTOINSTALL='false'
$env:CUDA_VISIBLE_DEVICES=''
& './vision-training/.venv/Scripts/python.exe' -m unittest discover -s study_classification/tests -p 'test_*.py'

$env:PYTHONPATH='C:/Al Ain Traffic Data Collection'
& './vision-openvino/.venv/Scripts/python.exe' -m unittest discover -s vision -p 'test_*.py'

$env:TEST_DATABASE_URL=''
$env:PYTHONPATH='C:/Al Ain Traffic Data Collection/backend/src;C:/Al Ain Traffic Data Collection'
& './backend/.venv/Scripts/python.exe' -m unittest discover -s backend/tests -p 'test_*.py'
```

Evidence covers actual CPU inference on a generated static FP32 ONNX graph against NumPy, zero Python `socket.connect` calls in that check, recursive external/non-FP32 tensor rejection, job/byte caps, retained in-flight ownership, evidence correlation/conflict handling, stale identities and generic-output isolation. Six generated frames produced identical generic labels, IDs, boxes and JPEGs under disabled, shadow and malformed-classifier modes. These are synthetic tests, not real vehicle accuracy or representative replay.

Committed framing tests and an independent inline check exercised actual JSONL serialization: a 2,097,152-byte line was accepted with assessment interleaving; one byte over was rejected. The inline frame used synthetic padding and does not establish real maximum-size JPEG decoding. Final pending message count and bytes were zero. The eight PostgreSQL integration tests remained skipped; no database-backed assessment durability was established.

Project Manager independently compared the initial baseline and found six preserved files unchanged: `.env`, `vision-openvino/pyproject.toml`, `vision-openvino/uv.lock`, `vision/openvino_runtime.py`, `vision/motion_tracker.py` and `vision/frame_publisher.py`. Baseline and final source evidence are recorded in `output/vision/live-integration/team-status.json` and `baseline.json`. Git HEAD is unborn, so review assessed actual artifacts and hashes rather than a recoverable committed diff.

The root's inspected `output/vision/live-integration/acceptance.json` records those six preserved files and the four intentional integration changes: worker, analysis supervisor, settings and application wiring. Project Manager reconciled 19 final production/new-test hashes against QA. Root additionally reported no findings from its source secret-pattern scan and 42 unique phase-plan backlog IDs; these bounded checks are not comprehensive security certification.

## Findings resolved

| Finding | Correction and evidence |
| --- | --- |
| ONNX external tensor integrity bypass | Recursive protobuf validation precedes model loading; external tensor metadata and unsupported floating tensor types are rejected. Final Reviewer source checks and benign guard regressions support the fix. |
| Arbitrary protocol status/direct assessment fields | Shared envelope validators now reject malformed or image-bearing metadata. |
| Lost assessments under backpressure | Bounded writer and source retry handle saturation and lock contention; Reviewer reproduced retention followed by delivery. |
| Revision reset after retention | Session-wide revision counter; Reviewer reproduced revision 4 then 5 after expiry. |
| Session-reset validation/enqueue race | Identity/generation snapshot and enqueue fence; Reviewer reproduced rejection with zero delivery and one stale counter. |

The initial QA pass had four stale synthetic-bundle fixture errors after deliberate cross-asset approval hardening. Unit Tester corrected the fixture and added a cross-model mismatch regression; subsequent QA passed. Final Reviewer reported no remaining supported actionable findings, with 16 focused checks in the main pass and 14 checks in the final delta pass. Sampling timing/quota semantics were assessed by source, not a new timing benchmark.

Independent Security completed its initial actual-code review and reproduced the original integrity defect. Two follow-up turns were automatically rejected for possible cybersecurity risk, including a narrowed source-only request. No independent Security fix-retest is claimed; root regressions and final Reviewer checks provide the available local verification. No exposed remote data leak was demonstrated.

## All-role participation

All 18 canonical personal definitions were discovered/read under `C:/Users/divan/.codex/agents`; no project override directory was present. Native roles ran in bounded batches with one writable owner per artifact and no worker fan-out.

| Role | Actual contribution |
| --- | --- |
| Project Manager | Scope, ownership, gates, evidence reconciliation and final handoff |
| Architect | Original-frame ownership, bounded state, native-inference Stop and rollback boundaries |
| Business Analyst | Generic/study separation, acceptance and unvalidated-policy boundaries |
| Tech Lead | Identity conversion, serialization, parser and lifecycle contracts |
| Data Engineer | Owned crops, aggregation, scheduler and their tests |
| Backend Engineer | Bounded protocol/callback and session failure-isolation advisory pass |
| Frontend Engineer | Existing generic client contract and future telemetry integration prerequisites |
| Full-Stack Developer | Diagnostic receipt versus durable browser/API/store feature boundary |
| Database Administrator | File-only P5 identity, revision, replay and closed-track prerequisites |
| Data Analyst | Correct track/group denominators and performance/accuracy claim limits |
| DevOps Engineer | Locked CPU inputs, artifact integrity and synthetic-versus-real rollback distinction |
| Researcher | Official OpenVINO precision and port API evidence through connected Firecrawl |
| UI Designer | No screen edits apply; distinct future study-status presentation prerequisites |
| UX Designer | Disabled health versus unknown/error assessment semantics and future flow prerequisites |
| Unit Tester | 32 focused contract/bundle tests and cross-asset fixture correction |
| QA Engineer | Independent isolated suites, boundary checks, snapshot hashes and skipped-layer accounting |
| Security Engineer | Initial code review and reproduced tensor-integrity/protocol findings; follow-up unavailable |
| Reviewer | Independent artifact review, three reproduced lifecycle defects, scoped fix verification and final delta review |

Relevant skills were full-team coordination, Project Manager, alignment, code review and official-documentation reading. Firecrawl developer search, search and live scrape actually succeeded on official OpenVINO pages; no private code was uploaded. [CPU precision guidance](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device.html#inference-precision-hint) and [port metadata APIs](https://docs.openvino.ai/2026/api/ie_python_api/_autosummary/openvino.ConstOutput.html) are year-versioned references; local tests verify the installed runtime behavior. Other connected design/CRM/job/deployment/database plugins had no required action and were not invoked.

## Operator preflight

See the full [operator guide](LIVE_CLASSIFICATION_TOOLS.md). From the project root, inspect an existing local manifest using the pinned base interpreter without third-party packages, video or model selection:

```powershell
& './.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe' -I -S scripts/check_classification_bundle.py --manifest 'C:/path/to/bundle.json' --offline-shadow
```

`--offline-shadow` permits inspection of unapproved synthetic/exploratory metadata and reports readiness reasons. Omit that flag to require release-readiness bindings. Both modes are read-only and report `activated:false` and `camera_started:false`. A nonexistent-manifest smoke returned exit 1 with `valid:false`; no pointer or camera was created. Do not treat successful preflight as model approval, inference parity or activation authorization.

Project Manager also executed that smoke with the pinned base interpreter and `-I -S`; it returned the expected rejection without importing third-party packages.

Keep `study_classification_enabled` false and leave the bundle pointer unset. A future real bundle must bind detector, tracker, classifier, taxonomy, preprocessing, calibration, model-card and validation assets with matching approval provenance. Unapproved exploratory bundles are rejected. Isolated pointer-mechanics tests use fabricated approval metadata; those records are not real approval, and no real or synthetic model was activated. Local metadata cannot independently authenticate approval. The application currently also requires P5 durable handoff and registry-camera integration before classification can launch.

## Remaining gates

| P4 task | Achieved locally | Outstanding acceptance |
| --- | --- | --- |
| P4-01 | Versioned contracts, schemas, example and hash-bound bundle checks | Real approved artifact tuple |
| P4-02 | Tested owned crop/preprocessing tools | Representative source quality policy |
| P4-03 | Tested CPU FP32/static adapter | Real selected P3 model/export parity and acceptance |
| P4-04 | Tested bounded scheduler/evidence/lifecycle tools | Representative combined pressure, RAM and latency measurements |
| P4-05 | Partial: serialized metadata and bounded non-durable handoff | P5 persisted assessments/outbox, idempotent replay/order and closed-track attachment; registry-camera binding |
| P4-06 | Partial: synthetic offline checks and pointer-selection mechanics | Approved real bundles, representative replay, P5/P6 criteria and real inference rollback |

Approved footage, real annotations, accepted taxonomy/rejection policy and a selected classifier remain absent. Full P4 release acceptance, durable assessment delivery, real model quality, representative throughput, live FPS and camera-on acceptance are not claimed. No background supervision continues after this task.
