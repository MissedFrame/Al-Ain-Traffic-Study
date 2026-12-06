# Al Ain traffic study system overview

Updated 18 November 2026. This is the current guide to the Review Studio prototype, its data flow, operator workflow and verification limits. The November 12 progress report remains a historical snapshot.

The prototype turns recorded traffic video or explicitly started browser-camera frames into tracked objects, configured passage and turning events, operator-reviewed classes and reproducible reports. It runs CPU inference locally. Vehicle speed and standalone travel direction are excluded from the current prototype workflow; earlier experimental speed modules remain in the source tree.

## What the operator can do

Review Studio groups the work into Review, Recordings, Results and Reports. Review is the main task: select a saved source, inspect a vehicle and its evidence, assign LV, MV, HV or MC, and save the assignment. An unresolved vehicle remains UNKNOWN. Generic detector labels and operator assignments are separate records; this is review-assisted classification, not an accepted automatic four-class classifier.

Recorded playback shows tracking boxes only when the browser's presented video timestamp matches an admitted native frame timestamp. Seeking clears the boxes until a matching frame is presented. Tentative tracks remain labelled as tentative. Unsupported callbacks, ambiguous matches or missing history leave the overlay unavailable rather than substituting another frame's boxes.

In the VS Code dashboard task, the full owner dashboard opens at `http://127.0.0.1:8000/`. **Recordings** includes [visitor camera invitations](REMOTE_CAMERA.md), and **Live operations** provides host camera controls, site and camera registration, passage and turning results, and the capture study workbench. The private Studio service on port `18086` serves the saved sources used by Review, Results, and Reports. Capture reports use the original capture database. Forward only port `5180` for invited visitors.

## How information moves through the system

```mermaid
flowchart TD
    Recording[Retained recording and native timestamps] --> FileWorker[CPU file decoder and tracking worker]
    Camera[Explicit browser camera Start] --> Owner[Persistent browser capture owner]
    Owner --> LiveAPI[Bounded live frame API]
    LiveAPI --> LiveWorker[CPU browser frame worker]
    FileWorker --> Controllers[Run controllers and immutable source identities]
    LiveWorker --> Controllers
    Controllers --> Journal[Local durable journal]
    Journal --> Database[PostgreSQL tracks passages and turns]
    Controllers --> Studio[Review Studio and verified processed frames]
    Database --> Reviews[Immutable operator review history]
    Reviews --> Snapshot[Frozen study and review selection]
    Snapshot --> Reports[PDF Excel and CSV package]
```

The browser handles interaction and presentation. FastAPI validates requests and scopes them to the selected run. A separate worker performs CPU detection and tracking. The controllers associate results with their source and configuration, manage the analysis slot and durable delivery, and expose bounded evidence. PostgreSQL retains study records and operator history. Report generation reads a frozen selection rather than whatever happens to be visible in the dashboard later.

## Recorded video processing

The file controller accepts a configured input and creates a new run and analysis session. The native decoder supplies frame presentation timestamps and their rational time base. CPU inference produces generic detections; tracking associates observations across frames. Passage and turning logic use the run's declared geometry.

The worker output is retained with its run manifest. Eligible completed or stopped, drained runs expose an automatically derived tracking-history index. Each index binds the recording hash, manifest, camera, session, native timestamps, object boxes and track identifiers. Repeated reads must return the same index. Playback does not estimate frame identity from an assumed frame rate.

Key modules are `vision/native_file_decoder.py`, `vision/worker.py`, `backend/src/traffic_api/prototype_run_controller.py`, `prototype_run_api.py` and the recorded-player code in `frontend/src/PrototypeApp.tsx`.

## Live camera processing and geometry

In Recordings, open Live analysis setup and select Start live tracking to start detection and tracking after the browser grants access. `liveCaptureOwner.ts` owns the source video and frame requests above the individual Studio views. Switching views does not restart capture. The operator's Stop action ends it; page closure, camera loss and the server lease provide additional cleanup paths.

The raw camera preview is unannotated. The processed picture is a separate accepted JPEG containing detector annotations for that exact frame. Its receipt identifies the owner, source epoch, segment, camera, session, geometry revision, image dimensions and image hash. Acceptance and database durability are reported separately.

Before live passage or turning totals are available, draw a counting line and entry and exit gates in the preview, assign the explicit left, through and right mappings, and save the layout. Until then, the interface reports setup required and unavailable totals, not zero traffic. A geometry change creates a new configuration, camera/session and segment boundary, drains the previous segment and resets traversal state. It applies prospectively; previous frames are not recounted under the new layout.

`live_run_api.py` validates ingress, `live_run_controller.py` manages ownership and segments, `live_frame_protocol.py` and `live_frame_kernel.py` define processing boundaries, and `vision/browser_frame_worker.py` performs the CPU work. `LiveGeometryEditor.tsx` handles drawing in the actual source image plane, excluding letterboxed margins.

## Stable image presentation

The dashboard reserves the processed-image footprint even during loading, failure and Stop. It keeps a verified displayed image while checking the next candidate's hash and decoded dimensions, then swaps the presentation. The displayed image owns its caption and geometry proof; a newer incoming receipt does not relabel older visible pixels.

Source, segment, geometry or image-plane changes, Stop and verification failures clear the old proof. Stale asynchronous completions cannot publish an image. Normal healthy frame requests do not insert and remove recovery controls; uncertain requests still expose reconciliation and Stop. Image URLs are bounded to the front and candidate transition per component. Pending cryptographic operations are fenced rather than cancelled; peak browser memory and paint performance have not been benchmarked.

## Counts and review assisted classes

Tracks, passages and turns are different populations. A track is an object's observed history. A passage is a configured counting-line crossing. A turn is a configured entry-to-exit traversal classified by the saved movement map. Their totals should not be treated as interchangeable vehicle counts.

An operator reviews a track's evidence and saves an attributed assignment with a reason and entry origin. `operator_reviews.py` and `operator_review_api.py` retain immutable revisions and validate the target camera/session/track/model identity. Corrections add a new revision. The current review head is used for summaries and can be bound into a frozen report selection. Automated demonstrations are explicitly attributed and do not establish human validation.

## Reports and time interpretation

Choose a completed or stopped, drained recording, or an eligible closed live segment. Review the source and classes, prepare the study selection, inspect its period and comparison settings, and generate the package. Review Studio supports saved summaries and the report pipeline supports time summaries, peaks and weekday/weekend comparisons where the selected evidence supplies the required population and period. A short test clip is not evidence of a complete daily or 72-hour survey.

`study_snapshot.py` freezes the source and review selection. `study_package_jobs.py` manages asynchronous export. `study_tools/prototype_reports.py`, `day_comparison.py` and the reporting modules produce PDF, Excel and CSV outputs with source and selection provenance.

Recorded test runs retain native presentation time and their declared source origin. Browser live sessions use server-receive UTC with browser media time as a diagnostic clock. Neither is authenticated physical camera capture UTC. Closed live reports retain that distinction and their partial, test-only status. Retrying or restarting the application must not silently change a saved review cut or report package.

## Storage and recovery responsibilities

The local journal bridges accepted worker output and PostgreSQL delivery. A received frame does not by itself prove that all derived records are durable. Controllers expose accepted and durable watermarks, journal backlog and drain state. Review and report eligibility require the relevant closed, drained evidence.

The shared analysis slot coordinates file and live processing. Start and recovery operations retain their original identities so an uncertain response is reconciled rather than replaced with another write. Shutdown waits for owned workers and deliveries to drain. Source manifests, image hashes and configuration identities support later readback; they are software integrity evidence, not survey approval.

## Running and publishing the source

Launch the full dashboard with **Start Al Ain Dashboard** in VS Code and use `http://127.0.0.1:8000/`. The owner dashboard reads recording, review and reporting data through the local Studio API, assembled by `create_prototype_app` in `prototype_app.py`. Its lifecycle and guard profiles live outside this repository. A fresh clone requires separate Studio service provisioning. An installed workspace can put the absolute path to its approved `decoder-launch.json` under `profile` and the matching lowercase SHA-256 under `sha256` in the machine-local `data/runtime/studio-dashboard.json`. The VS Code task then waits for that Studio profile before opening the dashboard.

Follow `SOURCE_CHECKOUT.md` for environment and submodule prerequisites. Do not initialize or migrate an existing database merely to view this documentation. Toolchains, dependencies, weights, footage, journals, databases, secrets, generated packages and workstation-specific runtime profiles stay local. Camera activation remains explicit. Publishing the source does not deploy it or change Windows security.

## Verification and remaining limits

The November 17 flicker correction passed 126 frontend tests: 24 compact/live tracking, 14 camera, 26 Studio, 14 recorded processing and 48 existing API/presentation tests. TypeScript and Vite passed. Seventeen guarded test/build processes exited cleanly with no blocked events. Earlier backend and guard results are separate historical runs, not additional tests rerun for this publication.

A fresh CPU-only replay processed and drained all 285 frames of the retained diagnostic clip, with 19 tracks, five passages and six turns under test geometry. Every tracking-history frame matched the actual worker's native timestamp, object box and identifier. Retained recordings and repeated history reads matched their hashes. Cold readback preserved a previous closed live segment, review head, saved study and all 29 report downloads. Existing files and database rows were checked for preservation. These are local software demonstrations; their footage is not redistributed here.

Dare subsequently confirmed that the dashboard stayed steady during the requested manual live-camera check. That confirmation covers the reported flicker; it is not a sustained performance, field-accuracy or road-view acceptance measurement. No accepted automatic LV/MV/HV/MC classifier, measured field speed calibration, complete 72-hour validation or fresh-host prototype installation is claimed. Physical camera counting and turning require an appropriate view and saved geometry.

For historical context, see the preserved report in `reports/2026-11-12/`. For legacy experimental speed behavior, see `LIVE_SPEED.md` and `LIVE_SPEED_REPORTS.md`; those experiments do not expand the current prototype's scope.
