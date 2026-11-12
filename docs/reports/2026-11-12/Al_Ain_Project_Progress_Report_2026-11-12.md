# Al Ain Traffic Data Collection Project Progress Report

Prepared for Dare | 12 November 2026 | Technical progress and remaining delivery work

## Executive assessment

We have built a local CPU-based traffic monitoring application with camera controls, live detection and tracking, durable PostgreSQL storage, provisional passage and turning counts, study preparation tools, and draft PDF and Excel/CSV packages. The latest addition calculates experimental vehicle section speeds and shows per-track readings, sample count, mean speed and P85 in the dashboard. This is a substantial working software foundation. It is not yet an accepted Al Ain traffic study.

Six draft deliverable categories have supporting software evidence. Zero accepted completed field studies are evidenced. The largest remaining dependencies are approved representative footage and field permissions, an accepted LV/MV/HV/MC classifier, independently measured speed geometry and reference speeds, complete 72-hour observation per location, and independent survey acceptance. One software integration gap also remains: new live PostgreSQL speed records are not automatically the speed population used by the existing study-package generator. [S01, S03, S04, S10]

The November 9 estimate of approximately 20% is historical and superseded by later implementation. We do not replace it with an unsupported overall percentage. The project has no agreed weighted work breakdown or accepted field evidence from which a defensible contractual completion percentage could be calculated. Capability, test results and acceptance are reported separately below.

| Progress measure | Current evidence |
|---|---|
| Draft output categories with software support | 6 of 6, with different maturity and integration limits |
| Accepted completed traffic studies | 0 evidenced |
| Approved production Al Ain classifier | None evidenced; study classification remains disabled |
| Completed accepted 72-hour field survey | None evidenced |
| Latest experimental speed demonstration | 285 frames, 19 observed track records, 3 completed test traversals |
| Latest speed implementation checks | 168 backend, 64 vision, 29 engine and 48 frontend tests passed; 44 scoped QA checks passed |
| Report-time service health | Local API did not respond; no services were started to prepare this report |

This is a dated progress assessment, not a commissioning certificate. Existing test evidence is attributed to its original run and scope. New work for this report consists of source inspection, requirement verification, document preparation and review. Application tests and field measurements were not rerun merely to produce the report.

## Project identity and governing scope

The project is the AI-Based Traffic Data Collection and Traffic Study Scope of Work for Al Ain, presented under Electra Surveying Engineering Services. Its stated purpose is to support Traffic Impact Studies with engineering-ready traffic data and authority-facing deliverables. The source is the original 13-slide Traffic_data_collection_study_al_ain.pptx. Its SHA-256 is b854e9cb4f607f9ebb076ad94d73f6783bd61daf0a25f7eb07a43f35bb511c2e. A fresh check matched the source file and all extracted slide paragraphs. [S01]

The presentation is the scope baseline. Its statements about authority expectations are project statements, not an independent verification of current local regulations. Where the deck leaves a method or acceptance rule undefined, that decision remains open rather than being invented by the software.

### Exact survey and analysis requirements

| Requirement from the presentation | Slide references | Required outcome or boundary |
|---|---|---|
| Continuous survey | 2, 4, 5, 13 | Minimum 72 hours of continuous video recording per location |
| Representative days | 2, 4, 11 | Weekday and weekend coverage; Thursday to Saturday is recommended, not an absolute rule |
| Normal traffic conditions | 4 | Avoid public holidays and abnormal conditions that would distort a representative survey |
| Approved collection setup | 5, 13 | Approved vantage points, adequate lane and movement visibility, camera calibration and time synchronization |
| Traffic volumes | 3, 6, 12 | 15-minute, hourly and daily vehicle counts for all survey periods |
| Vehicle study classes | 3, 7, 12 | Light Vehicles, Medium Vehicles, Heavy Vehicles and Motorcycles |
| Turning movements | 3, 8, 12 | Left Turn, Through and Right Turn by approach; peak-hour turning movement diagrams |
| Peak identification | 3, 6, 9, 12 | AM, PM and site peak analysis using observed demand |
| Speed analysis | 3, 10, 12 | Mean and 85th percentile speed statistics for all monitoring locations |
| Day-type comparison | 4, 11 | Compare weekday and weekend patterns using the applicable local day definitions |
| Quality and completeness | 5, 13 | Quality checks and validation of extracted data before reporting |
| Final submission | 2, 5, 12, 13 | Engineering-ready datasets, diagrams, a final traffic study PDF and editable Excel/CSV data |

Slide 6 defines an hourly total as the sum of four 15-minute intervals and a daily total over 24 hours. It notes support for peak-hour factor calculations; it does not supply a complete acceptance specification for that metric. Slide 9 gives typical AM 07:00 to 09:00 and PM 16:00 to 19:00 windows, plus a site-specific busiest hour. These typical windows require confirmation for the actual study. Slide 11 expressly describes weekday and weekend definitions as locale-dependent.

The deck's numerical examples are illustrations, not observations from this system or delivery targets. This includes the 655-vehicle example hour on slide 6, 1,530 classified vehicles on slide 7, the movement table on slide 8, 1,850/2,100 veh/hr peaks on slide 9, the 70 km/h mean example on slide 10, and the weekday/weekend comparison on slide 11.

### Required vehicle taxonomy

| Study code | Exact examples given on slide 7 | Current implementation boundary |
|---|---|---|
| LV | Passenger cars, sedans, SUVs, small pickups | Draft taxonomy and annotation tools exist; accepted model not available |
| MV | Vans, minibuses, small delivery vehicles | Ambiguous delivery vehicles and bus sizes require review |
| HV | Trucks, trailers, tankers, large buses | A generic truck detection does not by itself establish HV |
| MC | Motorbikes, scooters | Generic bicycle predictions must not be automatically converted to MC |

Slide 7 gives no numerical axle, weight, length or seating thresholds for class boundaries. We use its examples as a draft guide and flag unresolved cases, following the earlier project decision. Generic detector labels are stored independently from study classes. A missing or unvalidated study class stays unknown; the system must not manufacture classification certainty. [S05]

### The six required deliverables

1. Traffic volume tables covering 15-minute, hourly and daily counts throughout the survey.
2. Peak-hour turning movement diagrams for AM, PM and site peaks, showing left, through and right movements.
3. LV/MV/HV/MC vehicle classification summaries.
4. Average and 85th percentile speed results for every monitoring location.
5. A professional final PDF report with methodology, findings, analysis and engineering recommendations.
6. Editable raw and processed Excel/CSV datasets. [S01 slide 12]

### Explicit exclusions

Slide 12 excludes traffic design and engineering works; capacity and Level of Service analysis; microsimulation modelling; traffic growth and forecasting; pedestrian and cyclist analysis; parking studies; public transport analysis; and licence plate or personal-data analysis. The detector's ability to track people and bicycles does not add those analyses to the contracted study. Engineering recommendations in the final report do not silently authorize these excluded work packages.

### Presentation schedule per location

| Phase | Presentation timing | Work described |
|---|---|---|
| Mobilization and installation | Days 1 to 2 | Site coordination, approved camera installation, calibration and time synchronization |
| Continuous recording | Days 3 to 5 | 72 uninterrupted hours covering weekday/weekend patterns with real-time monitoring |
| Processing and reporting | Days 6 to 7 | Extraction, quality assurance, validation and engineering-ready final deliverables |

The seven-calendar-day schedule is conditional on site access, weather and unforeseen collection issues. It is a per-location survey schedule, not an estimate that unfinished software, model training and approvals will all be completed in one week. [S01 slide 13]

## Additional decisions made during software development

The presentation does not prescribe a programming language, database, CPU model, numerical FPS target or software licensing model. The following are project decisions from our development work, kept separate from the original scope.

- Use free and open-source application components and avoid paid subscriptions or one-time software licences. Existing Windows and hardware remain the host environment; an inactive historical GPU environment exists but is not required by the CPU path.
- Use CPU-only live analysis. CUDA and GPU acceleration are not active in the selected configuration.
- Support a live USB camera feed and controlled offline replay for reproducible testing. Camera capture and analysis require explicit Start and have a common Stop control.
- Count every stable crossing, including genuine repeat passages. Do not treat track rows or passage occurrences as globally unique physical vehicles.
- Use rolling 60-minute peak windows stepped every 15 minutes as the selected project default; this is a user-selected method, not a specific numerical rule supplied by the deck.
- Prioritize trustworthy measurement and retain uncertainty. The later faster-model decision selects YOLOv8n for CPU throughput; it does not prove unchanged recall or classification accuracy.
- Use slide 7 as a draft taxonomy, keep unclear cases unresolved, and prepare tools while approved training/field footage remains unavailable.

The capture rate and the rate of newly detected and tracked frames are different. A 30 FPS source or a 30 FPS processing ceiling does not prove 30 fully analysed frames per second. The earlier 20/30 FPS objectives are software performance goals, not presentation requirements. [S02, S06, S07]

## Architecture currently implemented

The application is a local modular system: one web dashboard, one API process, separate media and inference processes, PostgreSQL for authoritative structured history, and local files for recording segments, model artifacts and draft study packages. It is not a deployed cloud service or a fleet of independently operated microservices.

![Current application architecture](architecture.png)

### The live information flow

1. The operator selects a registered camera in the React dashboard and explicitly starts capture and analysis.
2. FastAPI coordinates a supervised FFmpeg camera publisher and a separate supervised Python inference worker. Recovery is bounded, and Stop cancels requested operation and clears current previews.
3. FFmpeg reads the USB device and publishes H.264 over loopback RTSP to MediaMTX. MediaMTX provides the local RTSP input for analysis and optional HLS for browser raw preview.
4. PyAV decodes frames and preserves source timing. OpenVINO runs the selected ONNX detector on CPU; the motion tracker associates currently observed detections with session-qualified track IDs.
5. The worker emits metadata and an annotated JPEG for the exact analysed frame. Conditional API polling gives React the newest valid analysis frame. The raw HLS preview is a separate optional view.
6. The backend validates metadata and submits track, passage, turning and optional speed evidence to a bounded queue. A local SQLite outbox journals it before PostgreSQL commits the structured history.
7. Configuration revisions and source/event time determine counts and measurement populations. PostgreSQL-backed APIs serve provisional totals and saved statistics. Recording and study-package work are explicit operator workflows, not automatic consequences of previewing a camera.

Think of the system as a survey team. The camera is the observer, the detector and tracker are the clerk identifying what is visible, SQLite is the clerk's durable notebook during a database outage, and PostgreSQL is the final register. This is only an illustration: software identities and detections still need independent validation against real vehicles.

### Frameworks and why we use them

Versions below are checked dependency pins, not a claim that each service was running during report preparation. Selection rationale explains the present design's fit; it does not assert that every historical decision was formally documented as an architecture decision record.

| Component | Current technology | Why it fits this project |
|---|---|---|
| Dashboard | React 19.3.1, TypeScript 5.8.3, Vite 7.3.7 | Stateful controls, health and evidence panels; typed API contracts; a straightforward local development/build workflow |
| Browser media | hls.js 1.7.4 and conditional annotated-frame polling | HLS supports raw browser preview; polling keeps boxes tied to the exact analysed JPEG and avoids confusing preview smoothness with inference throughput |
| API | Python 3.12, FastAPI 0.162.0, Uvicorn 0.54.0, Pydantic 2.14.2 | Python integrates with the vision/data stack; typed request validation and explicit control endpoints support reliable local operation |
| Database access | SQLAlchemy 2.1.8, psycopg 3.3.8, Alembic 1.20.1 | Transaction boundaries, parameterized PostgreSQL access, explicit schema changes and reproducible upgrade checks |
| Structured history | Native PostgreSQL 18.6 | Relational identities, constraints, durable transactions, indexes and consistent study snapshots; suitable for events, revisions and auditable aggregates |
| Local retry journal | SQLite from the Python runtime | A small local durable outbox survives PostgreSQL interruptions without operating a separate queue service |
| Camera and transport | FFmpeg and MediaMTX 1.21.3 | Established video capture, publishing and relay tools keep media transport out of application request handlers |
| Relay host | Existing Docker Engine in WSL Ubuntu 24.04 | Uses the official pinned Linux relay while preserving Windows security; no Docker Desktop subscription is required |
| CPU inference | OpenVINO 2026.4.1 and ONNX 1.17.0 | Explicit CPU targeting and thread/core controls support the user's CPU-only requirement while keeping model execution separate from API/UI work |
| Vision utilities | PyAV 13.0.0, OpenCV 4.10.0.84, SciPy 1.17.1 | Native frame timing/decoding, image processing and global assignment for tracking |
| Detector and upstream | YOLOv8n via pinned OTVision v0.7.2; Ultralytics 8.3.159 | Reuses an established detector workflow and a small available CPU model, with known generic-class and recall limitations |
| Draft annotation | Self-hosted CVAT Community tooling | Existing video annotation conventions, review/adjudication validation and versioned dataset handoff without paid annotation services |
| CPU training | Separate PyTorch 2.7.1+cpu and torchvision 0.22.1+cpu environment | Isolates exploratory study-classifier training from the live runtime and supports reproducible export/evaluation tooling |
| Study outputs | pandas 2.3.3, openpyxl 3.1.5, ReportLab 4.5.1, CSV/JSONL | Produces editable datasets, readable draft PDFs and streamed/sharded packages from explicit snapshots |

OpenTrafficCam is an upstream foundation, not the entire finished application. The source of OTVision is pinned at commit 2602db6a9bcdb496119aacbc5beb9259a6501fac. OTAnalytics v0.7.5 is retained as an upstream tool/reference; the live API implements its own passage and turning engines rather than running the full batch analytics stack for each frame. The application motion tracker adds Kalman prediction and global assignment. [S02, S08, S09]

### Selected live CPU configuration

The active model manifest selects YOLOv8n FP32 ONNX, 640 by 640 input, confidence 0.25, NMS IoU 0.45 and up to 300 objects. Local settings select OpenVINO CPU, six performance-core inference threads, one OpenCV thread, one inference request, a separate pipelined output path and a 30 FPS ceiling. Three-request ordered CPU inference exists as an experimental opt-in and is not the local default. Stronger comparison models and an inactive GPU environment are retained; they are not the selected pipeline. [S06, S07]

This configuration trades model size for throughput. It does not guarantee every vehicle/person is detected, preserve identity through every occlusion, or meet the study classification requirements. A sustained representative-road benchmark remains necessary before choosing camera count, resolution and operating load for a field commitment.

### Processes and local boundaries

| Service or path | Local endpoint or responsibility | Important boundary |
|---|---|---|
| React development dashboard | 127.0.0.1:5173 | Local operator interface; not a production deployment |
| FastAPI | 127.0.0.1:8000 | Controls, validation, registry, health and reporting APIs |
| PostgreSQL | 127.0.0.1:5432 | Native local database; credentials remain outside this report |
| MediaMTX RTSP | 127.0.0.1:8554 | Camera publishing and inference source |
| MediaMTX HLS | 127.0.0.1:8888 | Optional browser raw preview |
| MediaMTX control API | 127.0.0.1:9997 | Relay health/control under local restrictions |
| Drafts and artifacts | Local revisioned JSON, JSONL, recordings and package files | Files complement the database; they are not all PostgreSQL records |

The current normal setup supports one active configured USB stream. Multiple registered cameras do not establish simultaneous multi-camera processing. The deck gives no numerical camera-count target; deployment scale must follow the approved site plan and capacity testing.

## Database and storage responsibilities

The ORM currently defines 30 application tables; Alembic's version table is additional database metadata. Not every original scaffold table is the active producer of a completed study output. [S09]

| Data family | Main tables or files | What they represent |
|---|---|---|
| Registry and provenance | sites, cameras, vehicle_classes, model_versions, analysis_sessions | Site timezone, selected camera, detector/model identity and session boundaries |
| Observed tracks | vehicle_tracks | Per-session observed track summaries and generic labels; not a globally unique vehicle census or a full trajectory archive |
| Passage counting | counting_lines, passage_sessions, passage_track_states, passage_events, passage_coverage_buckets | Revisioned line context, stable crossing occurrences, recovery state and observation coverage |
| Turning movements | turning_configurations, turning_sessions, turning_track_states, turning_events, turning_coverage_buckets | Pinned junction geometry, ordered entry/exit traversals and associated coverage |
| Study assessments | study_classes, study_taxonomies, assessment_contexts, study_assessments, assessment_deliveries, current_study_assessments, assessment_quarantine | Separate LV/MV/HV/MC assessment provenance, delivery, attachment and invalid-data handling |
| Experimental live speed | speed_measurements | Immutable completed traversal evidence, source epoch, calibration snapshot, timing brackets and experimental speed values |
| Original study scaffolds | camera_calibrations, movement_definitions, movement_events, interval_aggregates, recording_segments, camera_health_events | Schema foundations; presence alone is not evidence of active, accepted workflows |
| Durable handoff | Local SQLite outbox | Bounded journal of metadata waiting for transactional PostgreSQL delivery |
| Study workbench and exports | Revisioned study JSON, immutable snapshots/JSONL, file manifests and package-job records | Pilot definitions, reference inventories, retained files, evaluation, export identity and explicit job recovery |

Images and video do not enter the track metadata outbox or PostgreSQL speed table. Latest live JPEGs are kept in memory for preview. Recording is a separate explicit workflow storing local media and manifests. Retained testing footage is not approved training footage.

Ingress first enters a memory queue. Acceptance into that queue is not yet a durable acknowledgement: an abrupt process or host failure before SQLite journals it can lose that metadata. Durability begins at the journal boundary, with PostgreSQL delivery tracked separately. The current system must not be described as a lossless capture/archive service.

Track updates, counting/turning state, events and frame watermarks are transactionally coordinated. Speed evidence travels in the same frame journal event as the tracks. Stable identities and database constraints prevent duplicate replay samples; they do not prove that two different detector IDs are different physical vehicles. Missing speed/classification or unobserved intervals must not silently become zero or a confident class.

## Current capability and acceptance matrix

| Deliverable | What is implemented and demonstrated | What is still required for project acceptance |
|---|---|---|
| D1 Traffic volume tables | Stable passage counting; 15-minute/hour/day APIs; source/timezone-aware coverage; raw IDs and reconciled draft exports | Approved counting geometry/rules; representative validation; complete survey-period coverage and independently checked counts |
| D2 Turning diagrams and peaks | Configured entry/exit movement counting; LT/through/RT diagrams; rolling peak logic and explicit no-candidate results | Approved field geometry; representative route validation; complete AM/PM/site observation; acceptance of movement and peak populations |
| D3 Classification summaries | Draft slide-7 taxonomy; dataset, annotation/review, CPU training/export and release tools; separate durable assessments; UNKNOWN-aware summaries | Rights-cleared reviewed data; resolved taxonomy boundaries; accepted model compatible with current tracker; representative per-class and full-pipeline evaluation |
| D4 Speed results | Offline trajectory/gate workflow; new live CPU section-speed producer; immutable PostgreSQL measurements; dashboard N/mean/P85 | Measured road-path distances and source time; independent speed ground truth; approved spot/section method and error/coverage rules; live-speed population integration into study exports |
| D5 Final PDF report | Reconciled draft PDF generator using frozen study evidence and readable methodology/results sections | Accepted complete study, agreed final template/methodology, appropriate engineering interpretation and authorized sign-off |
| D6 Editable datasets | Raw/processed CSV and sharded XLSX; complete occurrence IDs; manifests, source maps, snapshot consistency and download/hash checks | Agreed submission schema, retention/access rules and accepted underlying study populations |

All six categories have draft software support. They are not six accepted final submissions. In particular, UNKNOWN-aware classification exports prove honest reporting mechanics, not a working approved classifier. The speed package path currently evaluates the study document's speed_samples through study_speed.compute_speed; it does not automatically consume the new live speed_measurements population. That bridge, population/version policy and reconciliation need a specific integration/acceptance task. [S03, S04, S10]

### Supporting work completed so far

- Camera lifecycle and health: explicit Start/Stop/restart, actual status, recovery/watchdogs, stale-frame clearing and owned-process cleanup.
- Live inference and tracking: real USB and file demonstrations, exact analysed-frame overlays, generic labels, confirmation and improved ID continuity; unresolved physical-identity errors remain possible.
- CPU optimisation: OpenVINO, performance-core/thread controls, bounded frame/output handling, conditional polling and an experimental ordered multi-request mode.
- Registry and durable data: sites, cameras, model/session provenance, PostgreSQL tracks, SQLite retry/restart handling and transaction/replay tests.
- Study classifier tooling: draft taxonomy, source-rights/split checks, CVAT export/review validation, dataset freeze, CPU training/evaluation/export, live integration foundation, durable assessments and release validators.
- Traffic analytics: passage counting, timezone-correct interval totals, movement counting, turning diagrams and provisional peak selection.
- Study workbench: pilot protocol and reference inventories, explicit recording/retention, coverage/preflight, immutable snapshots, asynchronous package jobs and bounded recovery rehearsals.
- Speed: source-time gate engine, experimental current-frame readings, immutable records, scoped summary APIs and dashboard statistics.
- Relay: replacement Linux container path avoids the denied Windows executable while preserving Windows security settings. Its successful transport tests are retained evidence, not a fresh health claim. [S02-S10]

### Development milestones

| Period | Main progress | Meaning of the evidence |
|---|---|---|
| Early local build and CPU work | Camera, dashboard, detector/tracker, health, registry and durable tracks | Working prototype and bounded USB demonstrations; not validated survey accuracy |
| 8 to 9 November | Taxonomy, annotation, CPU classifier training tools, assessments and release gates | Tooling verified largely with generated/controlled data; no accepted trained study classifier |
| 9 to 10 November | Passage counting, interval totals, turning movements, peak diagrams and quality diagnostics | Controlled and supplied-video demonstrations; study counts remain provisional |
| 11 November | Five study workflows, retained-source parity, streamed/sharded exports, package jobs and recovery rehearsal | Draft end-to-end software outputs demonstrated on both supplied videos |
| 12 November | Secure relay resolution and experimental live speed production/storage/dashboard | Relay transport and speed software mechanics demonstrated; physical speed and complete field acceptance remain open |

## Testing and performance evidence

Two user-supplied videos were retained as diagnostic input: the intersection Short goeU8KsBkcE and the longer traffic video 7LrWGGJFEJo. Authorization to test them does not establish permission to train on or redistribute them. Recorded examples and generated data exercise software behaviour; they are not representative Al Ain ground truth.

| Retained demonstration | Observed result | Boundary |
|---|---|---|
| November 11 intersection study workflow | 285 frames, 19 closed track records, 6 passages, turning counts left/through/right 3/2/1; about 21.85 received FPS | Configured test geometry, private database schema, short clip; no certified counts or peaks |
| November 11 longer video workflow | 1,500 frames, 527 track records, 88 diagnostic passages; about 20.24 received FPS | No applicable turning geometry; not a sustained full-source-rate guarantee |
| November 12 final speed replay | 285 of 285 frames accepted; 19 observed track records; 3 completed traversals; exact PostgreSQL evidence match; no additional samples after exact retry; 22.25 received FPS | Invented 10 m distance, source about 23.976 FPS, no physical accuracy claim |
| November 12 intentionally slow UI run | Same three crossing pairs and speed values at about 5 FPS; main React speed and saved N/mean/P85 visibly verified; Stop cleared values | Demonstrates source-time rather than processing-time arithmetic, not road speed accuracy |
| Secure relay test | Real RTSP and HLS transport decoding before/after restart; final bound container decoded 90 frames on each path | Generated source at 30 FPS is a transport test, not 30 FPS AI inference |

The final synthetic speed population has mean 38.88 TEST km/h and P85 41.64 TEST km/h. These numbers are useful only as calculation/reconciliation evidence. The measured engine/adapter speed stage had median 0.3201 ms and P95 0.5284 ms; it excludes gate drawing, API validation and database work. Earlier short runs were faster, but startup and background load differed. No sustained 20 or 30 fully analysed FPS guarantee is established by these clips. [S03, S04, S08]

### Relevant passing software checks

The final speed implementation recorded 168 affected backend tests, 64 vision/worker/timing tests, 29 pure engine tests and 48 frontend tests, all passing with zero failures/skips, plus a successful TypeScript/Vite build. Final independent QA passed 44 artifact/HTTP checks and the reviewer closed the findings in that scoped release. These total 309 test executions across the named suites; they are not 309 independent field scenarios.

Earlier five-step implementation evidence separately records broader 326-test backend, 113-test vision and 38-test pipeline runs, among other focused checks. These overlap with later suites and must not be added into an inflated cumulative total. No fresh full-system test run is claimed for preparation of this report. [S03, S04]

Covered software failure cases include database outage/restart, commit-before-journal-acknowledgement, replay conflicts, malformed metadata, camera identity mismatches, finite-line endpoints/touches, incomplete/return traversals, source-clock resets, missing observations, unknown/empty populations, timezone boundaries, export reconciliation, package interruption, HTTP timeout and cancellation. Coverage of these cases does not establish detection recall, physical identity accuracy, regulatory compliance or 72-hour endurance.

## What remains and the recommended order

The following is a proposed completion sequence within the existing project scope. It is not a new deadline or authorization to collect footage, activate a model or deploy services.

### 1 Confirm the survey and acceptance protocol

The study owner and responsible engineer need to confirm sites and camera views; weekday/weekend definitions and survey dates; AM/PM/site windows; counting and turning rules; taxonomy boundaries; speed population and spot-versus-section method; numerical accuracy/completeness criteria; and final submission/retention rules. The deck does not provide camera count, lens/resolution, detection thresholds, minimum training-set size, allowable speed error or classifier acceptance targets.

Done means a reviewed protocol with named decisions and explicit evidence requirements. Avoid setting arbitrary thresholds merely to make a release validator pass. Existing validators can represent missing criteria; they cannot supply engineering approval.

### 2 Obtain approved representative data and complete the taxonomy

Acquire project-owned or otherwise rights-cleared footage and permission records covering relevant vehicles, viewpoints, lighting, weather, density and occlusion. Resolve the uncertain MV/HV and minibus/large-bus examples. Annotate, independently review/adjudicate and freeze the dataset using group-separated splits that avoid near-duplicate leakage.

Done means a rights-checked, reviewed, versioned dataset and approved class guide. Preparing empty manifests and synthetic tests does not complete this step. Existing YouTube tests are not automatically training data.

### 3 Train and accept a study classifier

Run the existing CPU training workflow on the approved frozen dataset; evaluate per class and on held-out camera/session groups; inspect unresolved/error cases; verify ONNX/OpenVINO parity and current motion-tracker compatibility; then validate full-pipeline passage classification. Keep generic detection labels separate from study assessments. Enable a model only after the required acceptance and rollback evidence exists.

Done means an accepted, hash-bound classifier with representative accuracy/coverage evidence and a tested integration. The current disabled live foundation and durable assessment schema do not establish that outcome.

### 4 Calibrate and validate real vehicle speeds

Survey the actual distance along relevant road paths, configure suitable finite gates for each valid section, verify fixed camera geometry and source timing, and compare matched vehicles against independent reference measurements. Decide which observations qualify, how missing/uncertain cases affect coverage, and how P85 is reported. Current bounding-box contact points and image-linear interpolation are approximations.

Then connect accepted live speed populations to the study workbench/export snapshot with camera/site/calibration/version/period/direction identity and exclusion reconciliation. The new live API's diagnostic limit of 10,000 samples requires a deliberate larger-survey retrieval/aggregation design before high-volume 72-hour reporting; it must not silently truncate accepted statistics.

Done means traceable physical measurements, agreed method/error/coverage criteria, and matching dashboard/API/export populations. Synthetic 10 m readings are not this evidence. [S04, S10]

### 5 Validate live traffic analytics and deployment capacity

Use an approved representative pilot with independent passage and route inventories to measure missed/extra events, ID fragmentation, class errors and turning errors. Separate these outcomes from model confidence and software test pass rates. Benchmark detection/tracking plus persistence, recording, optional preview and reporting under the intended camera load and resolution.

Done means the agreed count/class/movement quality and capacity targets are achieved on representative input, with recovery and operator behaviour demonstrated. The present single-active-USB setup is not evidence of multi-camera capacity, and the current CPU profile does not guarantee every road user or a constant 30 analysed FPS.

### 6 Rehearse recording and operational recovery

Exercise the actual approved live RTSP recording path, source-clock integrity, segment continuity, disk-pressure handling and interruption recovery. Measure storage for the selected number of cameras and bitrates, and test backup/restore of PostgreSQL, media, model/configuration and study packages. Agree recovery objectives and operating procedures.

Done means an observed end-to-end rehearsal and restore evidence at the intended scale. Existing finite file-copy and package-recovery rehearsals are valuable but do not prove full-host/offsite recovery or 72-hour live retention.

### 7 Complete the per-location 72-hour field survey

Install at approved viewpoints, calibrate/synchronize, record at least 72 continuous hours with representative weekday/weekend conditions, inspect coverage and resolve genuine gaps under the agreed protocol. Monitor actual conditions and document exceptions. The current stopped-camera preference is an operational instruction for development, not removal of the future recording obligation.

Done means complete approved retained observation and its time/coverage audit. A few analysed frames or a short test clip cannot certify an empty interval or a completed survey.

### 8 Reconcile and obtain acceptance of the final submission

Generate all six deliverables from frozen accepted populations. Reconcile interval totals, turning events, classification totals, speed populations and raw IDs. Confirm AM/PM/site peaks, local-date comparisons, editorial methodology and the submission format. Preserve unknowns and exclusions, obtain independent QA and engineering sign-off, and provide agreed editable files and retained evidence.

Done means the responsible owner accepts the completed study, not merely that the software generated a PDF. Keep excluded design, capacity/LOS, forecasting and other analyses out unless the scope is separately changed.

## Operational and release limitations

The latest retained November 12 snapshot reports a healthy API/database/relay, CPU configuration, stopped camera/analysis and no pending persistence writes. The fresh report-time HTTP check could not connect to 127.0.0.1:8000. We therefore cannot describe the application as currently running or infer present database/relay health from that snapshot. No service or camera was started for this report. [S04, S11]

The relay resolution uses an official digest-pinned Linux MediaMTX container on the existing WSL Docker Engine. Local listeners, a restricted profile, non-root execution and resource bounds were tested. The denied native Windows executable remains unused. The relay must be explicitly started and its foreground wait kept alive; it is not a proven unattended host-start service. No Windows security disabling is required by that design. [S08]

These controls assume a trusted local PC. Other trusted local processes can reach the loopback services; this is not a reviewed multi-user or Internet-facing deployment. Container isolation and retained transport tests do not constitute a complete vulnerability assessment or blanket security certification.

The project is a local development workspace with many uncommitted/untracked files and no initial Git commit recorded. Frozen hashes and retained artifacts provide scoped test bindings, but they do not replace a maintained release tag, complete deployment package or full backup. Release work still includes dependency/SBOM review, licensing/provenance checks, reproducible setup validation, operating procedures and the chosen deployment/access model.

The project is under AGPL-3.0-only, with GPL/AGPL upstream components including OTVision and Ultralytics/model assets. Free price does not remove copyleft/source/notice obligations. The local inventory is not a complete transitive licence review. An inactive historical NVIDIA environment contains proprietary runtimes and is outside the selected CPU path; an open-source-only release package should explicitly inventory and exclude unneeded proprietary artifacts. Review exact pinned software/data rights before redistribution or selling a version. This report does not establish legal clearance. [S12]

## Decisions and dependencies to track

| Decision or dependency | Responsible party | Effect on completion |
|---|---|---|
| Approved site list, access and viewpoints | Study owner and field coordinator | Determines real coverage, camera count and survey feasibility |
| Taxonomy boundaries and annotation approval | Study owner and traffic/domain reviewer | Unblocks defensible LV/MV/HV/MC labels and model acceptance |
| Footage permissions and reviewed corpus | Data owner and annotation reviewers | Unblocks real training and representative evaluation |
| Numerical acceptance criteria and reference inventory | Responsible engineer and study owner | Unblocks meaningful count/class/turn/speed release decisions |
| Speed method, measured path distances and reference equipment | Responsible engineer and field team | Unblocks physical speed validation and usable survey statistics |
| Live-speed to study-package population bridge | Backend/data/reporting implementation owner | Prevents new live measurements being mistaken for exported accepted results |
| Day definitions, peak periods and counting configuration | Study owner and analyst | Makes comparisons and peak results consistent with the actual study |
| Camera/load/storage/recovery plan | Technical and operations owners | Determines whether the local CPU system can support the intended collection |
| Final submission template, access and retention | Client/study owner and report reviewer | Determines final editable data, report contents and sign-off |

Owners above describe responsibilities to assign, not people who have already approved decisions. No calendar completion promise is given because the external approvals, data volume and required validation criteria remain open.

## Evidence index

Project root for the paths below: C:\Al Ain Traffic Data Collection. Dated reports preserve the scope and failures of their original runs; later evidence supersedes only the claims it actually updates.

| Source ID | Project evidence | Used for |
|---|---|---|
| S01 | output/vision/requirements-assessment-2026-11-09/source-requirements.json; this report's evidence/presentation-audit.json | Original 13-slide requirements, exclusions, taxonomy, examples and source identity |
| S02 | README.md; backend/pyproject.toml; frontend/package-lock.json; vision-openvino/pyproject.toml and uv.lock | Component architecture and checked version pins; stale README status paragraphs are not treated as current |
| S03 | docs/FIVE_STEP_IMPLEMENTATION_2026_11_11.md and output/implementation/five-steps-2026-11-11 | Study workbench, recording, package/export and recovery demonstrations and limits |
| S04 | output/implementation/speed-tracker-2026-11-12/FINAL_REPORT.md, video-release/result.json, source-freeze.json, UI/test/cleanup evidence | Live experimental speed functionality, last retained runtime state, test results and field limits |
| S05 | docs/taxonomy/AL_AIN_DRAFT_GUIDE.md; config/taxonomies/alain-lvmvhv-mc-v1-draft.json; docs/training-plans | Draft taxonomy, ambiguity handling and classifier work remaining |
| S06 | models/active-model.json; backend/src/traffic_api/settings.py; selected non-secret runtime settings in evidence/architecture-inventory.json | Actual selected CPU model/settings versus code defaults and retained alternatives |
| S07 | docs/CPU_30FPS_FOLLOWUP_2026_11_09.md; docs/TRACK_ID_CONTINUITY_FIX_2026_11_09.md | Experimental CPU mode, performance/identity limits and historical context |
| S08 | docs/MEDIA_RELAY.md; output/diagnostics/relay-resolution-2026-11-11/FINAL_REPORT.md | Later relay resolution, deployment boundaries and real transport tests |
| S09 | backend/src/traffic_api/models.py, persistence.py, tracking.py, passage_store.py, turning_store.py; backend/migrations | Data ownership, 30 ORM tables, transactions and immutable history |
| S10 | backend/src/traffic_api/live_speed.py, study_api.py, study_speed.py; study_tools/reporting.py; frontend/src/SpeedSummary.tsx | Live-speed versus study-export population boundary, diagnostic cap and dashboard behaviour |
| S11 | evidence/runtime-check.json; evidence/architecture-inventory.json; evidence/presentation-audit.json | Fresh report-time inspection and current source verification; no service start |
| S12 | LICENSE; NOTICE.md; THIRD_PARTY_LICENSES.md; third_party/versions.json | Engineering licence/provenance inventory and remaining redistribution review |
| S13 | docs/PROJECT_PROGRESS_ASSESSMENT_2026_11_09.md | Historical 20% estimate and why it is no longer a current progress figure |

This report concerns project progress and the architecture supporting the presentation. It is not the final traffic study PDF required by slide 12: that deliverable still needs accepted survey observations and engineering sign-off.
