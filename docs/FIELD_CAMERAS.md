# Field cameras in Live operations

The optional Windows pilot records up to 22 wired H.264 RTSP main streams. Each camera can also supply a smaller preview stream. Analysis reads closed clips in order, so results trail the live picture. The dashboard shows the queue even when inference falls behind. Use a separate video volume and validate the actual cameras before scheduling a study.

For an optional classification review after recording, see [Wheel and body review](FIELD_WHEEL_BODY.md).

## Prepare local analysis before recording

In Field controls, open **Analysis options** and choose **Start analysis on all**. With one local worker and an empty queue, this loads the detector and classifier without starting the cameras. When **Analysis ready for recording** appears, start recording within two minutes. If the reservation expires, recording can still start and the worker will reload when needed. Pause analysis to cancel the reservation. Projects that defer analysis until recording ends keep that behavior.

After three successful clips, the queue estimate uses the worker's recent processing time per second of footage. It excludes future clips. A growing queue means the results will fall further behind until recording stops or processing capacity increases. Keep the footage until pending and failed counts have been checked.

In Review Studio, choose **Unknown crossings** to see tracking types for unresolved crossings. They require at least three confirmed frames with an unchanged tracker label. The tracker groups cars and vans. When available, VisDrone observations identify the overhead detector's more specific category. Neither observation assigns a survey class. Review the video before saving any decision.

## Run a test without cameras

Finish the [Windows installation](../README.md#install-on-windows), including the local media tools, OpenVINO detector and UVH-26 CUDA profile. Leave the GPU free of Studio, comparison jobs and single-camera analysis. The local test uses the two files below, which are excluded from Git.

- `output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4`
- `output/vision/road-traffic-demo/road-traffic-demo-first-180-seconds.mp4`

In VS Code, use **Terminal → Run Task → Test Field Cameras (simulated 2-10, GPU)**. Keep the terminal open until the queue has drained. The task uses a new folder under `output/field-pilots`, ports 19555 and 20555 on loopback and the project's existing models. It drives the field API using a test client. It never needs your camera addresses or the Studio database. The initial fixture encode is separate from capture.

The simulator alternates 90- and 180-second sources, offsets each camera on a keyframe, loops it, publishes at 25 FPS and provides a smaller 5 FPS substream. It exercises 2, 4, 6, 8 and 10 concurrent cameras, interrupts the final main stream for five seconds, checks reconnection and other camera epochs, fetches previews and validates the evidence. These are repeat views of the same road. Adding the tracks across views does not give a traffic count for that road.

For custom tests, run these commands from the project root in PowerShell. Use the UUID from the printed field home to audit the files after the test.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
& $py @backend scripts/field-pilot.py --levels 2 --width 1920 --seconds 12 --analysis --fault
$pilotId = Read-Host "Enter the run folder UUID"
& $py @backend scripts/field-verify.py $pilotId
```

The verifier rehashes each MP4, runs ffprobe, checks media against the queue and compares packets to frames for completed work. It replays per-track class revisions and crossing keys, checks session boundaries and reports aggregate FPS including startup and drain. Review `clock_anomalies`, gaps and pending jobs even if the program exits successfully. A zero process exit does not certify real-time performance. `observations.jsonl` contains snapshots at each stage. The exported evidence is retained beside the simulated recordings.

For interactive practice use `--levels 2 --seconds 900 --sources-only`. Set `ALAIN_FIELD_HOME` to the printed folder for **both** the field service and dashboard processes. Run them from the same configured environment. A variable set only in a terminal does not propagate to unrelated VS Code tasks. Stop simulated publishers with Ctrl+C or create a file named `stop-sources` in the printed folder. Use another field home for physical cameras.

## Configure field equipment

For an HSR campaign, start with the [survey plan and paired gate instructions](HSR_SURVEY.md#prepare-a-private-campaign). The steps below describe the basic field recorder. Both workflows use the same production inference settings and leave recording under operator control.

1. Make a private local directory `data/field` and copy [the example](../config/examples/field-cameras.json) there as `cameras.json` if it does not already exist. The example has placeholder IPs and paths. Replace them with authorized endpoints. Never put real URLs or passwords in the example, source control or support logs. The configuration and generated relay file can contain plaintext credentials. Restrict access to the local operator and the service account.
2. Choose up to 22 stable IDs from `cam01` through `cam22`. Use a private IPv4 literal and distinct RTSP paths. A main stream is required. Supply a substream for preview. For initial trials use H.264 at 1920×1080, 25 FPS, IDR about once per second, and a low-resolution H.264 substream. Confirm the actual bitrate limit with the camera. Verify camera and workstation clocks against the same time source. The service estimates UTC from local capture timing.
3. Set a stable optional `site` identifier for each new deployment. The archive binds to this identifier, camera ID, stream address, path, query and counting line. Rotating username or password in the URL authority preserves that identity. Set `max_mbps` per camera to the expected maximum main-stream bitrate. The example uses 8 Mbps. Set `archive` at the top level to an absolute, dedicated local directory such as `D:/TrafficField/Site01`. The default is `recordings` under the field home. Use a new field home and archive for a changed site, main address or counting line. Keep a camera's original config with its evidence.
4. Optionally set `line` on each camera to four normalized coordinates in start-x, start-y, end-x, end-y order, measured from the top left. Example `[0.1, 0.6, 0.9, 0.6]`. Calibrate on the installed view. Omitting it leaves crossings unavailable. Confirm direction in a controlled pass before using results.
5. Run **Check Field Camera Configuration**. It checks the JSON, media tools and admission budget for the full fleet without contacting cameras. It warns if model files are missing. It does not verify credentials, model inference, the camera clock or disk write speed.

### Repeat crossings

Field lines use `clear_before_return`. For another crossing by the same track, the bottom center of its box must move into the destination side for two observed frames. Clearance is the larger of twice the deadband and 35% of the box size perpendicular to the line. This limits repeats from boxes oscillating across a line. A real reversal close to a line can also be suppressed. Movement gates with an explicit return route to the same gate retain `every_stable_crossing` for short U-turns.

After two or more missed frames, the field counter checks for a possible change of vehicle. If three successive observations moved steadily away from the line and the next box jumps sideways and back across it by more than the clearance in each direction, the counter starts fresh on the new side. This avoids counting a passage across that gap. Review sharp turns and occlusions manually. The filter cannot merge separate IDs for the same vehicle.

### Optional comparisons by camera

Omit `scene_profile` to keep the normal production analysis. For an isolated trial, add one of the following values to individual entries in the private `cameras.json`. Different cameras can use different settings in the same shift. Leave the field detector backend on OpenVINO, UVH-26 batch size at one and crossing review disabled. Use the three-request production setting for the following options.

| Value | What changes | What to check |
| --- | --- | --- |
| `coverage` | Retains the usual UVH-26 sampling and adds up to four sample slots per video second for young confirmed tracks and eligible gate approaches. Recovery requires three separated, consistent views, including both regular and extra samples. | Look for `corroborated_field_views` in exported track evidence. Review any changed classes and measure the extra GPU load. |
| `dense` | Includes coverage and stricter motion checks. A weak detection can continue a recent confirmed track only with clear overlap and an unambiguous match. | Check vehicles travelling side by side, track splits after occlusion, missed crossings and duplicates. |
| [`parallel_precision`](CONCURRENT_INFERENCE.md) | Prepares up to two detector results ahead and keeps the production UVH schedule. | Compare the exported tracks, classes and wall time on the same files. |
| [`dense_precision`](DENSE_PRECISION.md) | Adds closer views around crossing lines and gates for eligible unresolved vehicles. | Review the human evidence for each changed class and the added processing time. |
| [`overhead_precision`](OVERHEAD_PRECISION.md) | Runs VisDrone over the full frame and two overlapping views. | Check duplicate passages and the proportion of unknown classes before using counts. |
| `overhead` | Includes coverage and replaces the general detector on this view with the pinned VisDrone YOLOv8n FP32 model at 640 pixels. UVH-26 still supplies the survey class. | Check a sample of boxes manually. Distant top-down vehicles can produce many tracks that remain unknown. |
| `overhead_consensus` | Uses the single-pass VisDrone detector, normal UVH-26 samples and extra UVH views from native crops. Allows a separate estimate for some cars and motorcycles. | Audit `visdrone_consensus` decisions against labeled footage before using them in a survey. Check `tracks_detail[].class_evidence` for the observations behind each estimate. |

Select overhead profiles only for cameras looking down from above. The consensus trial requires at least three primary UVH samples, no matched UVH views or vetoes, and a consistent tracker label. It accepts only direct VisDrone car (LV) and motorcycle (MC) categories. Five or more unclipped observations must score at least 0.70 each, at least 200 ms apart, spanning at least one second. An incompatible high-confidence category withdraws the estimate and updates earlier crossing totals for the track. Vans, trucks and buses still require UVH classification. Report these estimates separately when validating classes.

Full-frame coverage can request a sample during a track's first 25 observed hits. From hit 26 through 50 an unresolved vehicle can request a slot within 0.10 normalized distance of a finite counting line or movement gate. It must already have a strong primary observation and room for an independent view. All observed confirmed neighbors compete. Recovery requires three strong agreeing observations, separated by at least 200 ms and spanning at least 500 ms. A late primary can replace the last of three supplemental observations. Supplementary observations alone cannot classify a vehicle. A conflicting early supplemental match remains a veto after restart, even when it was too weak to supply a vote.

The `coverage` and `dense` profiles can defer a full-frame sample during the first 100 ms of a 250 ms slot. A vehicle near a gate that already has two strong primary observations may qualify for a third independent view within that time. The worker keeps the slot open for this opportunity unless another vehicle can complete its evidence immediately or a recovered decision needs checking for dissent. Primary samples continue on schedule. A deferred slot can survive a segment boundary. The cap stays at four extra samples per second, and a later qualifying view is never guaranteed.

For coverage and crop trials, read the per-segment telemetry fields beginning with `uvh_primary_` and `uvh_extra_`. Each motor vehicle observation eligible for matching contributes once to `unmatched`, `unmapped`, `weak` or `strong`. Strong means a mapped direct match with confidence of at least 0.60 and intersection over union of at least 0.50. The separate `family_conflict` count overlaps those quality totals and signals incompatible tracker and survey families. These numbers measure observations, so a vehicle visible in ten samples can contribute ten times. Use final track decisions and their reasons to count unresolved vehicles. Compare policy hashes and software hashes before combining runs.

### Understanding unresolved classifications

For an unresolved track that was sampled, inspect `tracks_detail[].uvh_evidence` in the final result for that track. Earlier software, unsampled tracks and resolved rows can omit this object. The counters accumulate across segments and checkpoints for the same session and track. Read the latest row once. Summing rows across segments would count earlier observations repeatedly.

| Field | Interpretation |
| --- | --- |
| `primary`, `extra` | Regular and supplementary sampling opportunities for this track. |
| `unmatched`, `unmapped`, `weak`, `strong` | No decisive association, a matched vehicle type without a study class, a mapped match below the recovery standard, or a match meeting the geometric and confidence requirements. The four counts sum to `primary + extra`. |
| `family_conflicts`, `supplemental_conflicts` | Incompatible vehicle families and conflicts involving supplementary evidence. These counts can overlap the quality totals and each other. |
| `base_reason`, `veto` | The primary result and, where present, the reason supplementary recovery was blocked. A specific veto may appear as the displayed reason even when the primary history is too short to decide. |

A strong match can still conflict with the tracker family. For example, an overhead car associated with a two-wheeler can have high confidence and overlap while the class remains unresolved. Check the original footage, repeated passages and neighboring vehicles before any correction. To estimate accuracy, use a separate [independent passage count and adjudication](FIELD_SCORING.md).

Example camera entry using placeholder addresses

```json
{
  "camera_id": "cam08",
  "name": "Overhead trial",
  "main": "rtsp://192.168.1.8/main",
  "sub": "rtsp://192.168.1.8/sub",
  "scene_profile": "overhead"
}
```

Before using any overhead profile, run the VS Code task **Install Optional Overhead Camera Detector (VisDrone)** on each analysis computer. It checks the pinned file size and SHA-256 before use. For an offline install, run `scripts/setup-field-overhead.py --source PATH_TO_ONNX` with the project's Python interpreter. See [model provenance](../THIRD_PARTY_LICENSES.md). No additional model is needed for `coverage` or `dense`.

Drain the queue before upgrading workers. Use the same software revision on all workers and a new test field home for comparisons. Check the scene label in Live operations and the profile in exported evidence. Preserve the original archive, counting lines and source media for paired comparisons. To return to normal settings, omit the field on the next new run. Test with labeled footage before using an experimental setting for reporting. Track totals alone cannot measure counting accuracy.

### Recording integrity

The relay buffers bursts and the recorder asks for a larger RTSP socket buffer. Newly captured H.264 segments are checked for decoder errors as well as packet timing. If the decoder reports corrupted video, the recorder keeps the partial file for investigation, records a gap and continues with later segments. Review gaps and disk space before closing a shift. This check adds CPU work and cannot restore missing pictures. On isolated simulations, `scripts/field-verify.py` also reports decoder issues and timing anomalies relative to the 25 FPS fixture.

### Storage and shift length

`shift_hours` defaults to 24. Time starts when recording is requested. Repeating an active start does not extend the deadline. At expiry the recorder closes and queued analysis can continue. This is a bounded recording window. The service never deletes older footage or implements a rolling retention policy.

The admission estimate adds 20% to the declared peak video rate and reserves `reserve_gib` separately. At 22 cameras × 8 Mbps × 24 hours, raw video takes 1,900.8 GB. With the 20% margin and a 10 GiB reserve the required free space is 2,291,697,418,240 bytes (about 2.29 TB). Allow additional room for reports, metadata, test files and backups. A free-space check cannot prevent unrelated applications from filling the volume. The per-camera recorder stops at its reserve floor. The queue and configuration remain on the field home volume, which also needs free space.

## Operate the dashboard

1. Run **Start Field Cameras** once, then **Start Al Ain Dashboard** if it is not already running. They use separate relays. Do not launch a second dashboard on port 8000. Recording requires an explicit request.
2. Open [the owner dashboard](http://127.0.0.1:8000/) and choose **Live operations → Field cameras**. The guest port has no field controls, previews or downloads. Start with one camera. Check the preview, last frame, segment count and free space. An absent preview can mean the optional substream is down while the main stream is recording.
3. Use **Record and analyze** for a camera or review and confirm the group action. **Start recording** leaves the existing analysis setting unchanged. **Stop recording** closes capture and keeps enabled analysis draining. **Pause analysis** preserves the queue and allows in-flight work to finish. **Start analysis** also retries failed segments once the underlying issue is repaired.
4. Watch **Queued clips**, **Lag**, **Restarts**, **Capture gaps** and per-camera errors. Lag measures time since the oldest pending clip began. A steadily rising queue means insufficient capacity. Reduce concurrent analysis load or add capacity before a live study. Do not silently skip frames to hide a backlog.
5. Stop recording and wait for zero queued and failed segments. **Evidence · NDJSON** exports the provisional history. Select **Review shifts**, choose a shift and **Load shift summary** to reconcile tracks and crossings. Inspect unknowns and conflicts, then choose **Download shift ZIP**. A missing target box requires visual confirmation in the original recording. Use **Stop Field Cameras** for a graceful shutdown. Stopping the dashboard alone leaves capture running. After a field service restart, the service reconciles the archive, leaves recorders stopped and waits for an explicit resume.

## How it works

| Component | Responsibility |
| --- | --- |
| [Service](../backend/src/traffic_api/field_service.py) and [store](../backend/src/traffic_api/field_store.py) | A separate process supervises an on-demand loopback MediaMTX relay on port 18555. SQLite stores requested state, heartbeat, snapshots, queued jobs and results. An old heartbeat blocks controls. |
| [Recorder](../backend/src/traffic_api/field_recorder.py) and [archive](../backend/src/traffic_api/field_media_archive.py) | Each camera owns its FFmpeg process, reconnect loop, epoch directories and archive catalog. Main video is copied without re-encoding or audio. Keyframes determine actual duration around the five-second target. Closed MP4s are checked, hashed and published. Incomplete files stay out of the analysis queue. |
| [Scheduler](../backend/src/traffic_api/field_scheduler.py) | Each enabled camera has one responsible worker and one job at a time. Ready clips are served in archive order, rotating between cameras. An unavailable inference worker releases its assignments. Pending clips remain queued. A conflicting GPU reservation can delay inference while recording continues. |
| [Worker](../vision/field_worker.py) and [state](../vision/field_state.py) | Verified YOLOv8n ONNX and OpenVINO FP32 CPU detection on every decoded frame. One shared CUDA UVH-26 process takes eligible samples at up to 10 Hz with revised matching. The next CPU frame can overlap the outstanding GPU request. Each camera has separate tracking, votes, timing and crossing state. |
| [Owner API](../backend/src/traffic_api/field_api.py) and [dashboard](../frontend/src/FieldCameras.tsx) | Operator actions, health, JPEG previews, provisional class counts and per-camera evidence. No source URLs are sent to the browser. |

### Interpreting the evidence

Each NDJSON line describes a segment. Use `camera`, `epoch` and `seq` for identity, `sha` to verify media and `origin` to distinguish live and backfilled segments. Results are absent on pending or failed records. Use `session_id` plus `track_id` when applying `tracks_detail` updates. Use the session, track and `crossing_index` for unique events. Later votes can revise earlier classes. Sum per-segment frames and samples only. Use the last cumulative counts per session. A camera reconnect, new epoch, sequence break or worker restart starts a fresh tracker session. The tile displays the latest session. One vehicle may appear in multiple cameras or sessions.

The pilot performs delayed, ordered inference with one model pair per worker. Cross-camera GPU batching, a Windows startup service, camera-card downloads, field-to-Studio import, turn counts and calibrated speed reports remain outside this pilot. Existing Live operations and Studio retain their own pipelines and databases.

### Understand breaks and human decisions

A camera shift is an authorized recording window. Reissuing an active start keeps its original deadline. The recorder also observes a monotonic deadline when the control database is unavailable. Failed acknowledgments, stale commands, low space and control outages are surfaced separately. Each new start following a stop receives a distinct shift. New recording jobs enter the queue in archive order, even after lost notifications. Do not delete, compact or replace a running archive.

A marked break, sequence jump, new shift or incompatible capture clock starts a new session. A replacement worker can resume identities, crossing state and votes from a compatible production checkpoint on contiguous media. Internal presentation-time corruption quarantines that segment. Repairs must preserve its checksum. An uncertain gap can still hide a real crossing. The dashboard separates current live progress from later imports. Older archives without shift IDs appear under **Legacy archive**. Always reconcile that archive with its original field home first.

The ZIP contains the segment inventory and hashes, automatic and effective track classifications, human revision history, review queue, individual crossings, directional 15-minute totals and a manifest. Revisions apply only to one camera, shift, session and track. They leave the automatic evidence and live tile intact. Enter the reviewer name and save only a defensible decision. Keep unresolved cases unknown. A second reviewer must refresh after a conflicting revision. Shift exports check closed epochs, counts, hashes in the catalogs and file metadata. Use the offline verifier or backup to rehash every file. Missing intervals are not zero-flow measurements. Clock estimates and coverage gaps still require review. The ZIP does not certify field accuracy.

For detailed classification use `itc_events.csv` and `itc_directional_15min.csv`. They cover the same passages as `events.csv` and `directional_15min.csv`. Never sum the two sets. The tracks file records the original detector label, vote counts, reason for the detailed estimate and reviewer evidence. The review queue includes single crossings. A broad LV, MV or HV decision alone leaves the detailed class unknown. Check the project's mapping before deciding which classes to enter. See [review decisions](WINDOWS_WORKSTATION.md#review-decisions) and [independent scoring](FIELD_SCORING.md).

## Choose a profile

The [production configuration](../config/examples/field-cameras.json) uses three outstanding OpenVINO CPU detector requests, two preparation threads, one UVH-26 sample per CUDA inference and no additional review frames. The detector can prepare later frames while the tracker commits results in source order. Sampling and classification thresholds stay the same. These settings apply to HSR and other field cameras. Recording schedules and calibrated survey gates remain separate from inference settings.

New field plans use production settings even when profile fields are absent. Explicit settings and matching historical catalog settings are retained. To upgrade an existing deployment, let the queue drain, stop Field Cameras and back up its field home. Apply all six [production settings](HSR_CAPACITY.md#select-a-profile-on-an-analysis-system) in the private `cameras.json` between shifts. Run **Check Field Camera Configuration** and **Check HSR Survey Plan**. Restart the field service and dashboard. Confirm **Production default** in **Live operations → Field cameras**. Verify the schedule before arming it. Past evidence retains its original settings.

| Setting | Allowed | Effect |
| --- | --- | --- |
| `batch_size` | 1 (default) or 4 | Groups ordered UVH samples from one segment. A short final group is drained before another camera starts. Batch four remains experimental. |
| `requests` | 3 (default), 2 or 1 | Bounds outstanding detector work. Tracking commits in frame order. |
| `capacity_profile` | true (default) or false | Enables warm-up, workload-based placement and tracking checkpoints. Required for three requests. |
| `compact_prepare` | true (default) or false | Uses two preparation threads and compact image transfer. Requires batch one and capacity scheduling. |
| `detector_backend` | openvino (default) or cuda | The CUDA trial requires one request, batch one and capacity scheduling. |
| `crossing_review` | false or true | Spends extra inference on up to eight selected frames per segment for unresolved or conflicting crossings. A bounded frame cache can require a second decode of the segment. Suggestions stay separate from official votes. |
| `local_worker` | true or false | Enable local inference. Set false only with at least one configured worker. |
| `workers` | list, empty by default | Optional dedicated analysis hosts. Each needs a unique ID and SSH alias. |

Run **Compare Field Profiles (90s and 180s, GPU)** for three alternating passes of six distinct profiles. The test covers current production (`default`), two requests (`previous`), one request (`single`), two batch-four variants (`four`, `async-four`) and batch four with extra review frames (`async-four-review`). The CLI accepts `compact-three` as an alias for `default` and `async` for `previous`. Check the numeric settings in older reports. Each comparison writes a separate JSON file in `output/field-comparisons`.

The comparison CLI defaults to the two batch-one profiles. Add `--hsr` for the example turning and weaving gates. The dry run inspects inputs and displays the settings without loading models. For timed runs, close other GPU clients and run one benchmark at a time. Use the PowerShell definitions above.

```powershell
$vision = @("-I", "-S", "scripts/run-python.py", "--venv", "vision-openvino/.venv", "--")
& $py @vision scripts/field-compare.py --hsr --profiles default,previous --repeats 1 --dry-run
& $py @vision scripts/field-compare.py --hsr --profiles default,previous --repeats 1
& $py @backend scripts/field-pilot.py --levels 2 --seconds 5 --lock-test --fault --analysis
& $py @backend scripts/field-pilot.py --levels 2,4,6,8,10 --seconds 4 --analysis --batch-size 4 --requests 2 --crossing-review
```

The comparison tests consistency. [Score an independently labeled shift](FIELD_SCORING.md) to compare automatic results and later human corrections with a complete independent reference. To measure accuracy, separately label held-out sites and times under different lighting and occlusion. Include missed vehicles, duplicates and unresolved crossings. Compare heavy vehicles and motorcycles separately. Never train and evaluate on the same vehicles.

See [HSR capacity trials](HSR_CAPACITY.md) for the production workload-based scheduler, worker checkpoints and alternative detector environments.

## Assign analysis hosts

**Test Field Worker Transport (2 simulated HD feeds, GPU)** runs the transfer, checksum, inference and response protocol on this PC. The reserved `loopback` alias starts a local child. It uses no network or remote credentials. A real distributed run transfers sealed footage to the configured equipment. Enable it only for approved, trusted hosts. The default has no remote targets.

1. Install the same project files, locked dependencies, detector and UVH runtime on each analysis machine. Use one worker per independently available GPU. The owner PC retains the catalog, camera URLs, capture and dashboard. Workers need local temporary disk space for the largest segment. Large recovery files may require up to 2 GiB each.
2. Configure SSH outside the dashboard with an existing key, pinned host key and an alias for each worker. Configure the remote account to run only `alain-field-worker` in a noninteractive session. The command must invoke the project launcher in the OpenVINO environment and keep stdout reserved for the protocol. Example Windows wrapper for a build installed at `D:\Traffic` follows.

```bat
@echo off
cd /d D:\Traffic
.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe -I -S scripts\run-python.py --venv vision-openvino\.venv -- scripts\field-node.py
```

3. Set `"local_worker": false` and, for example, `"workers": [{"worker_id": "north", "ssh_alias": "traffic-north"}, {"worker_id": "south", "ssh_alias": "traffic-south"}]`. Keep `local_worker` true to include the dashboard PC. Startup checks the inference code signature and profile before uploading media. Every job has a unique ID and SHA-256. The worker receives the MP4 and analysis metadata over standard input, verifies the digest and removes its temporary copy on normal completion. Check the node's private temporary folder after a hard crash.
4. Production assigns new cameras based on estimated processing time per video second. A camera stays on its worker until failure or restart. Another worker can take the earliest unfinished job using a compatible checkpoint. Without a saved checkpoint, losing a worker starts a fresh session. A temporary catalog write lock delays the commit without repeating inference. Stopping before the commit leaves the segment available for replay. Three consecutive failures suspend that node. Inspect `analysis.log`, correct the cause and issue **Start analysis** to retry. A permanently invalid clip is isolated for inspection.

Validate aggregate FPS, per-camera delay, gaps and queue growth at each load level. A provisional target is p95 completion delay below 15 seconds after each estimated segment end. Ensure queues stay bounded during sustained recording. Timing includes network and model startup. The local protocol test cannot establish remote link performance or full-shift capacity.

## Back up and restore field data

Stop the field service and finish any reviews. Choose private, **new** directories under existing local parents. Snapshots include plaintext camera credentials. Keep them on a restricted local volume. No external upload is configured. The field snapshot is separate from the general study backup. It contains the configuration, control catalog, queued jobs and results, review history when present, archive databases and sealed media including custom archive volumes. It excludes unfinished files and disposable previews.

```powershell
& $py @backend scripts/field-backup.py create --home D:/Field/Home --destination E:/Backups/Shift01
& $py @backend scripts/field-backup.py verify --snapshot E:/Backups/Shift01
& $py @backend scripts/field-backup.py restore --snapshot E:/Backups/Shift01 --destination D:/Recovery/Shift01
```

Verification detects file changes against the manifest. Keep its trusted copy separately. Restore creates a fresh home with a local `recordings` directory and remaps the verified paths. Set `ALAIN_FIELD_HOME` for both the owner dashboard and service when using that home. Check the restored camera identity and sample recordings before enabling capture. Avoid starting a restored configuration against the original cameras during recovery rehearsal.

## Resolve an outage

A failed feed reconnects independently. Check the camera and network first. Start the field service once after a crash to reconcile partial archives, then stop it before offline recovery. Use the PowerShell variables above.

```powershell
& $py @backend scripts/field-recovery.py --gaps cam10
& $py @backend scripts/field-recovery.py --manifest D:/Staging/recovery.json
& $py @backend scripts/field-recovery.py --manifest D:/Staging/recovery.json --apply
```

Manually retrieve the missing recording from a trusted source. Put the clip and manifest in a separate staging directory outside the archive. Supply a verified UTC start and the file's actual SHA-256. Use the preview command first and apply only after confirming the interval and source. A manifest has this shape.

```json
{
  "schema_version": 1,
  "camera_id": "cam10",
  "clips": [{
    "file": "gap-001.mp4",
    "started_at": "2026-12-18T14:25:38Z",
    "sha256": "replace-with-64-lowercase-hex-digits"
  }]
}
```

Clips must be local video-only H.264 MP4s starting at a keyframe, each at most 2 GiB and 60,000 packets, fully inside one bounded outage. Overlaps, changed media and unverified boundaries are rejected. Verify the operator-supplied time independently. Importing the same manifest again is idempotent. The original gap stays visible. Restart the service and enable analysis to process the recovery as a separate session.

## Field acceptance tests still required

On suitable storage, run a full shift and a longer soak separately. The simulator stores files on the project volume, budgets 8 Mbps per stream and adds three minutes to the requested window. Use a host with sufficient capacity before attempting these commands. First qualify recording, then repeat with `--analysis` and an appropriate `--drain` limit only when measured inference capacity supports all feeds.

```powershell
& $py @backend scripts/field-pilot.py --levels 10 --width 1920 --seconds 86400 --fault
& $py @backend scripts/field-pilot.py --levels 10 --width 1920 --seconds 259200 --fault
```

Also test actual roadside cameras in daylight, darkness and glare. Inspect both streams, keyframe intervals, network interruptions, storage pressure, power recovery and clock drift. Compare human-labeled passages and vehicle classes by camera. Require no unaccounted frame loss or session mixing, an agreed maximum analysis delay and a queue that returns to baseline while recording continues. A short simulation cannot establish 24-hour availability or classification accuracy.
