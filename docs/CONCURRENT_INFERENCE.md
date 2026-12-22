# Concurrent field inference

The optional field profiles overlap detector work with tracking and vehicle classification. Production keeps the existing three CPU requests, OpenVINO FP32 detector and batch-one UVH-26 processing. Each worker still handles one sealed segment at a time and keeps separate tracker state per camera. Recording can continue on all cameras while analysis catches up.

## What the ten-camera rehearsal showed

The archived pilot `6cf63244-44f3-4692-9bc2-7f10d4b15084` used the previous `hsr_precision` comparison on ten Full HD sources. Its `verified.json` reports 7,445 frames across 60 segments, 2,815 UVH samples, 22.77 aggregate FPS over 326.92 seconds and 292.32 seconds to drain. The p95 delay after a segment's estimated end was 286.64 seconds. These are historical observations for that pilot. A production comparison needs its own run.

Summing the completed segment telemetry in that pilot's local catalog gives the following times.

| Measure | Seconds | Interpretation |
| --- | ---: | --- |
| Segment wall time | 279.92 | Time inside the field engine, excluding work outside segment calls |
| Detector preprocessing | 74.92 | Image transformation and input preparation |
| Detector forward | 372.76 | Summed OpenVINO request latencies, including concurrent requests |
| Detector postprocessing | 30.98 | Conversion of raw outputs to detections |
| Tracking | 52.29 | Per-frame tracking work |
| UVH preparation and inference | 269.70 | Work across the ordered inference and preparation queues |
| UVH wait | 55.33 | Time the consumer waited to collect UVH jobs |
| Decode wait | 6.84 | Time blocked on source frames |

Several measurements overlap. Adding the rows would overstate elapsed time. The opportunity is to keep the detector supplied while tracking or waiting for UVH, without relaxing the sampling or tracking policy. Ten 25 FPS feeds require at least 250 aggregate FPS for continuous real-time processing. A short recording with a draining queue cannot demonstrate that capacity.

## Select a trial

For an isolated comparison, configure a camera's `scene_profile` in the private `cameras.json` or repeat the corresponding option on the [field pilot](FIELD_CAMERAS.md) command for each camera. Select one profile per camera. Use the OpenVINO backend, three requests, compact preparation, batch one and no crossing review. Confirm the effective profile in the completed segment results.

| Camera setting | Pilot option | What it tests |
| --- | --- | --- |
| Omit `scene_profile` | Omit the trial options | Production reference |
| `parallel_precision` | `--parallel-precision cam01` | Scheduling only. Uses the ordinary detector, tracker and UVH policy without additional samples. |
| `dense_precision` | `--dense-precision cam05` | Detector overlap with the optional dense-traffic classification policy. Class evidence and sample counts may change. |
| `overhead_precision` | `--overhead-precision cam08` | Detector overlap with the optional overhead detector and its higher-resolution views. Detections and tracks may change. |

Switching camera profiles starts a new tracker session at the boundary. Compare entire recordings under one profile at a time. To return to production, remove the trial selection between runs and restore the original field configuration.

## Execution and safeguards

1. The worker verifies the sealed segment before processing. The first frame initializes the ordinary predictor synchronously.
2. A single producer drives the existing ordered OpenVINO requests and can prepare two more results ahead of the consumer. The CPU request limit remains unchanged. At 1920 × 1080, two additional BGR8 frames represent about 11.9 MiB of image data, plus any detection objects and inference buffers.
3. The main thread consumes detections in frame order. Tracking, gate events, classification votes, track endings and checkpoints keep their existing order. The shared UVH child still receives batch-one jobs. A full lookahead queue stops admission of further work. There is no frame eviction or sample decimation.
4. The worker drains the end of each segment, including short tails. On failure it stops admission, joins the producer and closes the request pipeline before changing cameras. The normal worker restart rules still apply. Production and the existing comparison scenes keep their original execution path. A one-request ordinary detector remains synchronous.

## Interpret a paired run

The new per-segment telemetry records the following values for overlap-enabled execution.

| Key | Meaning |
| --- | --- |
| `detector_prefetch_depth` | Maximum queued detector results, including work in progress |
| `detector_prefetch_frames` | Results consumed through the background path after the first synchronous frame. Expect `frames - 1` per successful, nonempty segment. |
| `detector_ready_frames` | Results already available when the consumer asked for them |
| `detector_wait_ms` | Consumer time waiting on detector results after the first frame |

A high ready fraction means the detector often finished while tracking or classification was busy. A low fraction can mean detection still limits throughput. Compare aggregate FPS, queue drain, p95 camera delay and gaps under the same inputs, segment lengths, hardware load and warm-up conditions. Use all delivered frames divided by elapsed wall time. Summing the per-camera processing FPS would double-count shared resources.

For `parallel_precision`, compare source frames, track identities, trajectory evidence, class votes, crossings, movement counts and unknowns against production after excluding run-specific IDs and timings. Investigate any difference before adoption. For the two accuracy trials, verify each changed result against footage and independent labels. A reduction in unknowns does not establish higher accuracy.

## Reproduce the ten-camera comparison

Use the VS Code comparison tasks in the [development workspace](../README.md#compare-camera-profiles-on-windows). These tasks require the original fixtures and the Windows desktop build. The offline workstation package excludes development fixtures. The archive comparison verifies every camera was recorded at Full HD and checks exact picture counts, segment identities, source times and hashes. It then runs both profiles with capture stopped and checks the production replay against the original live decisions. A change to the worker build can invalidate an older pilot for comparison.

For an existing pair of completed replays, run the following from the repository root with the recorded project IDs. This command does no inference. It writes a new report beside the trial evidence. Include the live trial ID only for a separate end-to-end capacity observation.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $py -I -S scripts/run-python.py --venv backend/.venv -- scripts/field-precision-check.py $productionLiveId --baseline $productionReplayId --recheck $trialReplayId --live $trialLiveId
```

Use the `groups` section for changes in frame-weighted processing speed and the individual camera sections for unknown crossing reasons. A missing detector wait measurement appears as `null`. The first overhead segment includes model initialization. Verify any changed counts against a [blind observer list](FIELD_SCORING.md).

## CPU regression checks

Run from the project root after [installation](../README.md).

```powershell
$python = '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
& $python -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p 'test_field_parallel.py'
& $python -I -S scripts/run-python.py --venv vision-openvino/.venv -- -m unittest discover -s vision -p 'test_field_inference.py'
```

The mock tests exercise ten alternating camera sessions, short segments, bounded lookahead, producer failures, early cancellation and ordered classification jobs. An additional CPU-only spot check compared the first 32 decoded frames of the archived pilot's `source-05-main.mp4` with the pinned three-request OpenVINO detector. The two paths matched on all frame IDs, 569 object records and tracking metadata. This short check covered the detector and tracker only. It cannot establish UVH parity, sustained speed or vehicle classification accuracy.
