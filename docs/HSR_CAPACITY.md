# HSR production settings and capacity trials

New field and HSR deployments use three OpenVINO CPU detector requests, two image preparation threads and one UVH-26 image per GPU inference. Workload-based placement, worker warm-up and checkpoint recovery are enabled. This is delayed analysis of closed recordings. Use the [field prerequisites](FIELD_CAMERAS.md) and the [HSR camera plan](HSR_SURVEY.md). The CUDA detector also needs the project's `vision-gpu` environment and a compatible NVIDIA device.

The three-request field detector requests eight CPU threads in two OpenVINO streams on hosts reporting at least 16 logical CPUs. Other hosts and the one- and two-request options retain six threads and automatic stream selection. The worker reuses a Full HD input only after its detector request and postprocessing finish. Groups of eight or more tracks can share NumPy calls for independent motion calculations. These changes preserve the input resolution, FP32 inference, frame order, tracker gates and UVH sampling policy.

### Estimating a processing deadline

For 144 hours at 25 fps, processing a complete archive in under 24 hours requires **more than 150 fps** across all workers. With the standard margins (146.4 hours) the threshold is **more than 152.5 fps**. Measure the total frames divided by total elapsed seconds on representative sealed clips. Include time for transfer, retries, database writes, export and review separately. For a pool, measure simultaneous throughput and check the slowest camera's completion time.

When recordings are available during the survey, the scheduler can start with the first closed segments. For each window, add its camera-hours divided by the measured video-hours processed per wall hour to the later of the window start and previous completion. Completion also has to wait for the last segment to close. This estimates the backlog after collection, which is separate from the time to process a complete archive.

## Test with isolated media

Use **Tasks → Run Task** in VS Code and run one GPU test at a time. The tasks use the local road demos, disposable field homes and loopback publishing. They never open the installed camera configuration.

| VS Code task | Purpose |
|---|---|
| Compare HSR Capacity Profiles (90s and 180s, GPU) | Compare detector and UVH settings on both originals with the example gates. Review fingerprints for tracking, votes, crossings, sampled frames and movements in `output/field-comparisons`. This is an engine comparison. |
| Test HSR Capacity (8 simulated Full HD feeds, GPU) | Run eight cameras with production defaults, five-second segments and tracking checkpoints. |
| Test HSR Capacity (9 simulated Full HD feeds, GPU) | Repeat with nine simulated cameras. |
| Test HSR Capacity (10 simulated Full HD feeds, GPU) | Repeat with ten simulated cameras. |
| Test HSR Capacity (22 simulated Full HD feeds, GPU) | Exercise all 22 slots, continuing capture for 24 seconds after all cameras seal their first segment. |

Each camera pilot uses the owner API and generates one new folder in `output/field-pilots` with original MP4s, a catalog, event files, survey package and timeline. The pilot takes a short sample after all cameras close a segment. It then stops recording and waits for the queue. These are brief trials. The 640×360 demos overlap in time and are enlarged to 1920×1080 for simulation. They cannot establish accuracy on real Full HD traffic or continuous service capacity.

The 22-camera task uses the same [two local road demos](FIELD_CAMERAS.md#run-a-test-without-cameras) as the smaller trials. It creates 22 main streams and 22 preview streams on loopback. The camera limit is independent of analysis speed. For real-time analysis of 22 feeds at 25 fps, the worker pool needs to sustain 550 fps. Verify the sealed recordings, pending jobs, gaps and final drain time before sizing the installation.

The comparison task saves JSON before reporting a failed parity check. A message saying “Profile drift detected” means at least one experiment changed a checked output. Review each profile's `parity` fields in the saved file. Even very small detector coordinate changes can alter interpolated crossing times. A nonzero exit after this message keeps that result visible in VS Code.

For a longer production test followed by a prior-version comparison, use PowerShell in the project root. Start with a short run and review free disk space before increasing the duration.

```powershell
$python = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I","-S","scripts/run-python.py","--venv","backend/.venv","--")
$pilot = @("scripts/field-pilot.py","--hsr","--analysis","--levels","8","--width","1920","--segment-seconds","5","--seconds","30","--drain","3600")
& $python @backend @pilot
& $python @backend @pilot --requests 2 --no-capacity-profile --no-compact-prepare
& $python @backend scripts/field-verify.py "<pilot UUID>"
& $python @backend scripts/hsr-survey.py verify --zip "output/field-pilots/<pilot UUID>/pilot-hsr.zip"
```

Separate captures do not contain identical frames. For strict comparison, replay the same closed MP4s in a second isolated home with the same camera metadata, boundaries, clock, geometry and settings except the profile under test. Compare SHA-256 and every camera's ordered track revisions. Use the independent verifier to check packet counts, session continuity and vote consistency. Never combine the two overlapping demos into one survey count.

The verifier reports p50, p95, p99 and maximum delays from both the estimated start and end of each segment. The first includes the time spent recording that segment. Both stop when the controller receives the result, before the database commit. On short trials p99 often equals the slowest observation. The aggregate wall rate includes waiting for the first files and clearing the last queue. At steady state, processing eight simultaneous feeds requires at least eight seconds of video per wall second. A short capture followed by a long drain only demonstrates eventual processing.

## Select a profile on an analysis system

Drain the active queue and stop the field service before changing its private configuration. Back up the field home first. Merge the settings into the top level of a separate `cameras.json`. Retain camera definitions, calibration and archive location.

| Profile | capacity_profile | compact_prepare | detector_backend | requests | batch_size |
|---|---|---|---|---:|---:|
| Production | true | true | openvino | 3 | 1 |
| Previous production | false | false | openvino | 2 | 1 |
| Single request | false | false | openvino | 1 | 1 |
| Scheduling and recovery alone | true | false | openvino | 2 | 1 |
| Parallel preparation | true | true | openvino | 2 | 1 |
| CUDA detector in comparison mode | true | true | cuda | 1 | 1 |

Use real JSON booleans and quoted strings. For production, set these six fields alongside the existing cameras. Omitted fields on a new installation resolve to this profile. An existing catalog can retain its prior settings when an exact historical fingerprint matches. Explicit settings always take precedence.

```json
{
  "capacity_profile": true,
  "compact_prepare": true,
  "detector_backend": "openvino",
  "requests": 3,
  "batch_size": 1,
  "crossing_review": false
}
```

Run **Check Field Camera Configuration** and **Check HSR Survey Plan**, restart the field service and owner dashboard, and verify the displayed profile. Confirm the schedule explicitly for a real deployment. To roll back, set both capacity and compact flags to false, select two requests and restart. Keep crossing review off. The pilot CLI also accepts `--requests 2` alone for that configuration. Switch profiles at a new shift boundary to keep evidence and tracking sessions unambiguous.

The controller chooses the matching local environment. A remote node still starts from the administrator's pinned `alain-field-worker` command. Launch that command under `vision-gpu` for CUDA detection and `vision-openvino` for OpenVINO detection. Use matching code and models on both sides. Recheck system availability if startup fails. CUDA mode requires the CUDA execution provider with TF32 disabled for the detector. An initialization failure leaves work queued. UVH continues to use its own CUDA child. This setup does not assign multiple GPUs inside one controller.

## Interpret the owner dashboard

The field camera rows update automatically. The HSR survey panel shows the state from its last request. If another operator or a pilot script changes the schedule, choose **Refresh survey** before deciding whether to arm or disarm it. Check the recording state of each camera as well.

In **Live operations → Field cameras** compare each camera's queued video duration, oldest pending age, result delay, last clip processing FPS, worker and profile. FPS divides completed frames by the last dispatch duration. It includes transfer and worker processing and excludes queue wait. Result delay measures the estimated time from media end to worker result before the catalog commit. A future timestamp or absent measurement is unavailable. A camera can appear idle while its assigned worker is processing another feed. Several rows with the same worker ID share one analysis process. Check the archive if clocks disagree.

The fleet can accumulate backlog even while every camera is recording successfully. Compare the change in pending video seconds over time and the slowest camera. At 25 FPS per feed, eight busy cameras require 200 detector frames/s and up to 80 UVH samples/s. Ten require 250 and up to 100. A proposed 20% spare-capacity criterion would raise those processing targets to 250 and 312.5 detector frames/s. Validate these rates on representative native footage under load before assigning a worker.

## Scheduling and recovery guarantees

- The production scheduler prepares the models for assigned cameras up to 90 seconds before a valid armed window, or when recording with analysis is requested. Warm-up uses disposable state. It does not authorize capture. Warm-up can overlap the first files if analysis starts immediately.
- Recent dispatch time per video second seeds placement. The scheduler updates the cost estimate as jobs finish, assigns heavy streams first, and keeps active cameras on their worker. It rotates ready cameras and reads ahead at most 8 MiB of one pending segment per worker into the local file cache. The owner and worker still verify the media. Remote upload remains per job.
- Two preparation threads can prepare the full-view UVH resize while the previous single-image GPU call runs. The queue is bounded and applies responses in source order. The main-stream frames still drive tracking, the original media stays available for review and the sampling policy remains unchanged.
- The production profile saves one versioned JSON checkpoint per camera together with each successful segment. It retains motion estimates, identities, votes, crossing state, outstanding gate entries and the media cursor. A replacement process restores only a compatible checkpoint for the next contiguous segment. A real gap, epoch, geometry or shift change still creates a boundary. A worker from a different software revision may reject a saved snapshot. A failed restore leaves the job queued. Inspect `analysis.log`, the worker deployment, source media and catalog before retrying. A damaged checkpoint must never be edited to force a match.
- No profile is qualified solely by a reduction in unknowns or a higher average FPS. Require identical frame accounting, tracking and survey outputs against the reference plus independent review of native traffic footage. The CUDA detector, batch four and additional crossing review remain optional.
