# Live feed performance — 2026-11-04

**Current CPU result:** the latest [CPU pipeline and high-resolution pacing update](CPU_LIVE_OPTIMIZATION.md) reached 26.9 analyzed fps over a 54.5-second USB window, versus a 20.2 fps baseline before that batch. CUDA/GPU inference remains disabled. The measurements below document earlier tuning.

**Physical-camera follow-up:** the [USB live test](USB_LIVE_TEST.md) measured raw playback near 30 fps, but variable CPU analysis: approximately 7.3 fps in an early window, 12.9 fps in a later 45-second window, and 6.8 fps in the latest follow-up. The approximately 20-fps result below is the earlier file-based test and should not be used as the USB performance claim.

## Measured result

The final file-based test delivered 397 new annotated image responses in 20.099 seconds: **19.75 images/sec**. After startup, the panel showed 19–21 loaded JPEGs/sec and inference throughput of approximately 18.4–20.6 fps. Raw HLS playback showed approximately 29–30 browser-presented frames/sec, and displayed result age was approximately 0.1 seconds. Sampled analysis latency had a median of 49.4 ms, with a 45.9–53.8 ms range.

This used the existing i5-13400F CPU, the same YOLOv8n ONNX artifact, 640 input size, FP32 precision, and the real OpenTrafficCam detector/tracker. The source was a 60-second 1280×720/30-fps video derived from the bundled traffic fixture, published through local MediaMTX and consumed by an isolated test API and browser. The real USB camera stayed stopped. The earlier approximately 2-fps smoke result used an 800×600 source and a shorter window, so it is historical context rather than an identical controlled benchmark.

The physical USB follow-up is documented above; representative road-view throughput, sustained load, and accuracy still require validation. A 30-fps ceiling does not promise 30-fps analysis. HLS can show buffered video smoothly while a source pauses; browser-displayed FPS does not establish end-to-end latency.

## Changes

- **CPU session tuning:** `vision/cpu_runtime.py` configures four ONNX intra-op threads, one inter-op thread, sequential graph execution, and disabled idle spinning. OpenCV and PyTorch postprocessing use one thread. This leaves CPU resources available for capture, decoding and playback. The upstream session lacks an options hook, so the application predictor replaces it once during setup and rebinds the existing output tensors. No vendor source or global session factory is patched. This intentionally depends on the pinned static FP32 ONNX export and pinned Ultralytics backend.
- **Buffered IPC:** worker stdout/stderr use 64 KiB read buffers. The old raw `FileIO.readline` path performed excessive small reads for large JPEG JSON messages. A synthetic 2-MiB subprocess stream took 0.968 s unbuffered versus 0.041 s buffered; this is a pipe benchmark, not a claim of 23× model throughput. The original 2-MiB message and 1-MiB JPEG limits remain enforced.
- **Timing and ceilings:** inference and browser fetching are now capped at 30 fps instead of 5-fps processing and 4-Hz fetching. The worker waits for its next slot before taking the newest queued frame. A deterministic 30.1-fps source test catches the previous premature-drop behavior at a 15-fps cap.
- **Conditional delivery:** the browser sends the last session/frame cursor. The API returns only small current status when that exact image is still valid. In the final 20-second test, 202 repeated-image responses averaged 407 bytes, versus roughly 61 KiB for new-image responses. Stop, session mismatch, source loss, or expiry clear the image. Reads never start capture or inference.
- **Measured UI rates:** inference throughput, unique loaded annotated JPEGs/sec, and browser-presented raw video frames/sec are separate. The raw measurement uses video frame callbacks, falling back to playback-quality counters with dropped frames excluded and elapsed time measured. Analysis preview and polling clear/pause while a tab is hidden; capture intent is unchanged.

No model resizing, quantization, checkpoint replacement, new package installation, paid service, or license change was used for these gains.

## Verification and evidence

- 36 backend tests and 11 worker tests passed; frontend TypeScript/Vite production build passed.
- A generated ONNX graph verifies real execution writes changing values into the rebound output buffers and keeps the runtime factory unchanged.
- Twenty matched file frames produced identical labels, confidence values, and normalized boxes under untuned and four-thread CPU sessions. This checks numerical regression on that fixture; it is not an accuracy study.
- The continuous 720p source avoided periodic stalls introduced by repeatedly decoding/looping the short original MP4 during early diagnostic runs.
- Browser checks exercised the real transport, model, tracking, conditional API and image decoding through a file-only test server. Isolated mocks additionally check retained unchanged images, expiry despite unchanged responses, and hidden-tab polling.
- Known advisories remain: the existing HLS bundle exceeds Vite's size threshold; Starlette TestClient reports an installed dependency deprecation.

Ignored local artifacts are under `output/vision/performance`: `summary.json`, `ui-production-720p30.json`, `onnx_default_fresh.json`, `onnx_4threads_fresh.json`, and `benchmark_smoke.json`. The running browser screenshot is `output/playwright/fps-final-running.png`. Early same-process thread sweeps were superseded because retained ONNX sessions can contaminate later profiles.

## Settings and reproducible offline benchmark

Defaults in `backend/src/traffic_api/settings.py` are `analysis_cpu_threads=4` and `analysis_max_fps=30`. Local environment overrides are `ANALYSIS_CPU_THREADS` (1–16) and `ANALYSIS_MAX_FPS` (>0, <=30). Restart the API after changing these; it returns to stopped. Lowering the cap can reduce CPU usage. The dashboard always displays achieved rates.

From the project root:

```powershell
.\vision\.venv\Scripts\python.exe vision/benchmark.py --cpu-threads 0 4 --warmup 6 --samples 60 --output output/vision/performance/repeat.json
```

This opens only existing local files, runs each profile in a fresh subprocess, records input/model hashes and per-frame timings, and compares detection signatures. `0` selects upstream defaults for diagnostics. It never starts the application camera or uses RTSP. The offline benchmark includes detection, tracking and JPEG encoding; it excludes live transport/browser/capture contention and must not be treated as an on-screen FPS measurement. Other CPU activity and power/scheduling conditions can affect results.

## Primary references

- [ONNX Runtime thread management](https://onnxruntime.ai/docs/performance/tune-performance/threading.html): explicit thread counts, default affinity, spinning and sequential execution.
- [Pinned MediaMTX configuration](https://github.com/bluenviron/mediamtx/blob/v1.21.3/mediamtx.yml): existing LL-HLS defaults. Raw HLS was already capable of about 30 displayed fps; the inference/delivery path was the measured bottleneck.
- [MediaMTX browser protocols](https://mediamtx.org/docs/read/web-browsers): WebRTC versus HLS latency considerations. HLS remains the current preview transport.
