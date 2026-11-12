# CPU optimization — 2026-11-04

**Earlier CPU engine comparison:** the subsequent [pipeline and timer update](CPU_LIVE_OPTIMIZATION.md) is the current configuration and reached 26.9 live analyzed fps. The results below document adoption of OpenVINO before that update.

The active application now uses **OpenVINO on CPU only**. The user's later CPU-only decision supersedes the earlier NVIDIA runtime experiment. The GPU environment remains installed, but the API launches the CPU-only interpreter. No CUDA/GPU inference was used for the measurements in this document.

## Changes and rationale

Profiling found detector execution to be the main bottleneck. A separate 720p profile measured approximately 79 ms for detection/conversion, 93 ms for the complete frame-processing function, and 13 ms for JPEG resize/encoding. Base64 and JSON were below 1 ms combined. Increasing ONNX Runtime threads from four to six/eight produced a modest improvement in a short sweep; changing the CPU inference engine produced a much larger measured gain.

`vision/openvino_runtime.py` attaches a CPU predictor to the existing OTVision detector. It compiles the same local ONNX file with OpenVINO 2026.4.1, explicitly selects `CPU`, requests LATENCY mode, four inference threads, and the `f32` precision hint. It checks the compiled execution device and precision property, rejects incompatible input tensors, and copies output tensors so later inference cannot overwrite earlier results. The adapter expects the pinned static 1×3×640×640 model and pinned Ultralytics predictor API. No quantization, retraining, resolution reduction, model download or vendor-source modification occurs in the live path. The f32 hint was accepted; numerical equivalence is measured below rather than assumed to be bitwise identical.

OTVision's detector/converter and IoU tracker, confidence 0.25, NMS IoU 0.45, baseline classes, session-qualified IDs, latest-frame queue and freshness limits remain in place. OpenCV/PyTorch postprocessing uses one thread. OTVision currently initializes its original CPU ONNX backend during setup before the adapter replaces it; this adds startup cost, not per-frame inference work.

The dashboard also avoids an extra React state update on every image load. Image-load timestamps are stored in refs; a stable 500 ms sampler computes the last-second update rate and handles expiry. Conditional fetching remains serial at up to 30 Hz. Hidden-tab, Stop and session-change cleanup remain in place.

The API accepts `--engine openvino` only with CPU and validates the worker's effective `OpenVINOCPU` / `cpu` report before marking that runtime active. Initialization failure is surfaced through the existing bounded retry/error lifecycle; it does not select a GPU or silently change inference engines.

## Measured results

Same-model offline comparison, using the bundled 800×600 traffic fixture, fresh subprocesses, 10 warmup frames and 30 identical measured frames per profile:

| Engine | Threads | Median processing | Throughput |
| --- | ---: | ---: | ---: |
| ONNX Runtime CPU | 4 | 132.89 ms | 7.70 fps |
| OpenVINO CPU | 4 | 42.58 ms | 23.73 fps |
| OpenVINO CPU | 6 | 46.53 ms | 22.96 fps |

Four OpenVINO threads were selected: six offered no benefit in this comparison. Throughput includes detection, tracking, annotation and JPEG encoding; it excludes live transport/browser overhead. Across all 30 measured frames, detection counts and label ordering matched. Maximum confidence difference was 0.00001; maximum normalized box-coordinate difference was 0.000001. This fixture check is not a road-scene accuracy study or a guarantee of identical track associations in every scene.

Actual Razer Kiyo X USB feed, 1280×720 MJPEG, requested 30 fps, local FFmpeg/MediaMTX, same PC:

| Measurement | ONNX Runtime CPU baseline | OpenVINO CPU |
| --- | ---: | ---: |
| API measurement window | 19.47 sec | 29.50 sec |
| Analyzed throughput | 6.01 fps | 21.08 fps |
| Median processing time | 160.90 ms | 44.44 ms |
| Sampled p95 processing time | 255.75 ms | 54.54 ms |
| Worker restarts during window | 0 | 0 |

These are sequential live windows; view content, background load and scheduling can vary. The paired offline comparison above provides the more controlled engine comparison. Do not interpret this as a sustained 21-fps promise for every road view.

A separate 20.14-second real dashboard window measured 20.85 analyzed fps, mean loaded annotated image updates of 20.85/sec, and mean raw browser playback of 29.65 fps. Every sample had a decoded annotated image and the OpenVINO CPU label. No page errors occurred during that window. Displayed result age was about 0.1 sec in the first and last samples; this is not an end-to-end latency measurement. Raw playback FPS and image-update rates are distinct from model throughput.

Only metadata was retained for live measurements; camera frames/video were not saved. Local ignored evidence is in `output/vision/cpu-opt/`: `baseline-live.json`, `openvino-live.json`, `live-browser.json`, `openvino_cpu_fp32_benchmark.json`, and stage/thread profiles. The full paired comparison harness is `benchmark_openvino.py` in that folder. Model SHA-256: `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`.

## Setup, selection and rollback

Prepare both CPU environments and the local model without opening the camera:

```powershell
.\scripts\setup-vision.ps1 -Engine openvino
```

The OpenVINO environment is locked in `vision-openvino/uv.lock` and uses CPU PyTorch and CPU ONNX Runtime. Its dependencies do not include NVIDIA CUDA/cuDNN packages. Update only these selection keys in the ignored root `.env`, preserving database credentials:

```dotenv
ANALYSIS_PYTHON=C:/Al Ain Traffic Data Collection/vision-openvino/.venv/Scripts/python.exe
ANALYSIS_ENGINE=openvino
ANALYSIS_DEVICE=cpu
ANALYSIS_CPU_THREADS=4
ANALYSIS_ALLOW_CPU_FALLBACK=false
```

Stop capture, restart the API, then explicitly start capture/analysis. API startup always leaves the camera stopped. The dashboard should report `OpenVINO CPU active`, runtime `openvino`, device `CPU`. Source defaults remain ONNX Runtime CPU for compatibility; this PC's `.env` selects OpenVINO.

For the independent ONNX Runtime CPU rollback, change `ANALYSIS_PYTHON` to `C:/Al Ain Traffic Data Collection/vision/.venv/Scripts/python.exe` and `ANALYSIS_ENGINE=onnxruntime`. Keep `ANALYSIS_DEVICE=cpu`, then restart the API and explicitly Start. No GPU environment or NVIDIA runtime is needed for either CPU path.

For a file-only repeat benchmark with the current engine:

```powershell
.\vision-openvino\.venv\Scripts\python.exe vision/benchmark.py --engine openvino --device cpu --cpu-threads 4 --warmup 10 --samples 30 --output output/vision/cpu-opt/repeat.json
```

Stop the live pipeline first to avoid CPU contention. This benchmark opens only a local file; it does not use the USB camera. Timings from a different fixture/window or while other workloads run may differ from the controlled comparison.

## Verification and remaining work

43 backend tests and 17 vision tests passed in the active CPU environment; frontend TypeScript/Vite production build passed. The rollback environment also passed its 16 applicable tests, skipping the optional OpenVINO test. The new generated-ONNX test executes real OpenVINO CPU inference, checks CPU/f32 properties, verifies changing outputs, and verifies earlier result buffers remain unchanged. Existing NVIDIA-provider tests use fake sessions; they do not execute GPU inference. The existing HLS bundle-size and Starlette TestClient dependency advisories remain.

The real browser lifecycle check verified that Stop clears the annotated image and releases both owned process IDs, then Start returns to CPU inference. The final worker command explicitly included `--engine openvino --device cpu`; a process-module inspection found zero loaded NVIDIA compute DLLs. API, database and relay health were all OK. The camera was resumed after the profiling pause and remains running; Stop all releases it. Lifecycle metadata is in `output/vision/cpu-opt/lifecycle.json`.

Representative Al Ain road views still need sustained-load testing and labeled accuracy validation, especially small/distant vehicles, occlusion, night conditions, and the project's LV/MV/HV categories. Faster inference does not add movement counting, camera calibration, study-specific classification, or reporting.

OpenVINO is Apache-2.0; the existing OTVision/Ultralytics/model GPL/AGPL obligations remain. The wheel includes the consent-controlled `openvino-telemetry` package. The worker uses direct `Core` inference on an existing model, rather than conversion/download tools; no user-global telemetry consent setting was changed. Review the exact transitive license notices before distribution.

Official references: [CPU device configuration](https://docs.openvino.ai/2025/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device.html), [precision hints](https://docs.openvino.ai/2025/openvino-workflow/running-inference/optimize-inference/precision-control.html), [OpenVINO 2026.4.1 package/license](https://pypi.org/project/openvino/2026.4.1/), and [telemetry scope and consent](https://docs.openvino.ai/2026/about-openvino/additional-resources/telemetry.html).
