# RTX 4060 Ti acceleration — 2026-11-04

**Historical experiment, currently disabled:** the user subsequently chose CPU-only inference. The active runtime is [OpenVINO CPU](CPU_OPTIMIZATION.md); `vision-gpu` remains installed but unused. The results and setup below describe the earlier GPU test.

## Earlier implementation

The local application is configured to use **ONNX Runtime CUDA on GPU 0**, the installed RTX 4060 Ti 8 GB. The same YOLOv8n ONNX weights, 640 input size, FP32 precision, detector thresholds and OpenTrafficCam IoU tracker remain in use. TensorFloat-32 math is explicitly disabled for this initial comparison. Preprocessing, postprocessing, tracking and annotation remain on CPU; the model's GPU kernels are accelerated through ONNX Runtime. CUDA-enabled PyTorch and TensorRT were not required.

The GPU environment is isolated in `vision-gpu/.venv` with its own `pyproject.toml` and hash-pinned `uv.lock`. The prior CPU environment remains in `vision/.venv`. The application source defaults still select CPU; this PC's ignored `.env` selects the GPU environment and CUDA explicitly. Camera startup remains opt-in after an API restart.

## Live USB acceptance result

| Measurement | Result |
| --- | --- |
| USB capture profile | 1280×720, requested 30 fps |
| Estimated decoded source rate | 29.77 fps |
| Analysis throughput, 29.5-second API window | 21.12 fps |
| Analysis throughput, 40-second browser window | 21.11 fps |
| Loaded annotated JPEG updates, browser mean | 21.53/sec |
| Raw browser playback, mean | 29.83 fps |
| Analysis latency, API sample median / p95 | 41.23 / 46.47 ms |
| Effective provider / device | CUDAExecutionProvider / cuda:0 in all 60 API samples |
| Unexpected analysis restarts / CPU fallback | 0 / none |

The earlier CPU USB follow-up averaged approximately 6.8 fps, with other windows averaging 7.3 and 12.9 fps. These runs show a substantial practical improvement, but they were taken at different times and are not a controlled identical-workload speedup ratio. GPU analysis remains below the 30-fps ceiling on this pipeline. The visible dashboard reports achieved rates rather than substituting the configured cap.

No camera video or still frames were saved during this acceptance run. Only health, timing and object metadata are in ignored `output/vision/gpu/live-health.json` and `live-browser.json`. The camera session was briefly stopped for the API/runtime cutover, then resumed because capture was already requested on. It remains running after acceptance unless the operator stops it.

## Proof and numerical check

The independent offline profile recorded **531 CUDA kernel events** over three model executions. This verifies real kernel execution in addition to the session reporting CUDA as its primary provider. ONNX Runtime can generally partition unsupported nodes to CPU, so the provider label alone is not a claim that every stage uses the GPU.

Thirty matched fixture frames used identical input and model hashes. Labels and detection counts matched; maximum confidence-score difference was 0.00001 and maximum normalized box-coordinate difference was 0.000001. This is a numerical regression check, not an Al Ain accuracy study. The offline full detector/tracker/JPEG path measured about 22 fps on CUDA while the older CPU live process was also running; the live acceptance results above are the relevant on-screen evidence.

Proof artifacts: `output/vision/gpu/provider-proof.json`, `cuda-profile_*.json`, `comparison.json`, `benchmark-cpu.json`, and `benchmark-cuda.json`. The offline smoke artifact contains only the already bundled traffic fixture, not USB imagery.

## Runtime and failure handling

`vision/onnx_runtime.py` configures the actual ORT session, restores CUDA visibility after the upstream CPU tensor setup hides GPUs, and exposes NVIDIA DLL directories only inside the worker process. The latter is needed for cuDNN's late-loaded sublibraries. No system PATH, driver installation or system DLL copy was required. A generated zero tensor exercises real GPU kernels before the worker reports readiness.

The API reports `requested_device`, `runtime_backend`, `execution_provider`, `device`, and `fallback_reason` from validated active-session worker readiness. Device/provider values are unknown before readiness and are cleared on Stop/recovery. A CUDA request cannot be represented as active GPU merely because the card or package exists.

CPU fallback is disabled in the active configuration. Missing CUDA, failed initialization or failed warm-up produces a worker error and the existing bounded retry behavior. Optional `ANALYSIS_ALLOW_CPU_FALLBACK=true` permits CPU fallback during initialization/warm-up; it reports CPU plus the reason, not GPU. A later execution failure is handled by worker recovery rather than an invisible in-process provider switch. The configured 2-GiB ORT GPU arena limit is not a limit on total process/driver/cuDNN VRAM.

The local guarded `POST /api/analysis/restart` endpoint restarts inference without restarting capture, and returns 409 while the camera is stopped. It follows the same loopback/origin/JSON requirements as camera controls. Start/Stop/Restart pipeline controls retain their combined behavior.

## Reproduce and switch devices

Prepare the isolated environment without opening the camera:

```powershell
.\scripts\setup-vision-gpu.ps1
```

Keep database credentials in `.env`; edit only these runtime entries to select GPU:

```dotenv
ANALYSIS_PYTHON=C:/Al Ain Traffic Data Collection/vision-gpu/.venv/Scripts/python.exe
ANALYSIS_DEVICE=cuda
ANALYSIS_ALLOW_CPU_FALLBACK=false
```

For CPU rollback, set `ANALYSIS_PYTHON` to the interpreter under `vision/.venv` and `ANALYSIS_DEVICE=cpu`. Restart the API after changing settings; it returns to stopped, then use explicit Start. The previous three runtime setting values are also recorded without credentials in ignored `data/runtime/analysis-config-before-cuda.json`.

Offline benchmark, which never opens the USB camera or RTSP:

```powershell
.\vision-gpu\.venv\Scripts\python.exe vision/benchmark.py --device cuda --cpu-threads 4 --warmup 6 --samples 60 --output output/vision/gpu/repeat.json
```

Verification passed: 41 backend tests, 16 worker/provider tests (in both CPU and GPU environments), and the frontend production build. Existing Vite bundle-size and Starlette TestClient deprecation advisories remain.

## License distinction

The user explicitly approved NVIDIA's free proprietary CUDA/cuDNN runtimes as an exception to the earlier entirely-open-source constraint. The application and ONNX Runtime remain open source. NVIDIA runtime libraries remain under NVIDIA's terms; no subscription or purchase was added. Exact versions, hashes and redistribution references are in [GPU_RUNTIME_LICENSES.md](GPU_RUNTIME_LICENSES.md).

Technical references: [ORT CUDA provider and DLL loading](https://onnxruntime.ai/docs/execution-providers/CUDA-ExecutionProvider.html), [NVIDIA Windows cuDNN library setup](https://docs.nvidia.com/deeplearning/cudnn/installation/latest/windows.html).
