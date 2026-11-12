# Further CPU live-feed optimization — 2026-11-04

The active USB pipeline now averages **about 27 analyzed frames/sec on CPU**, versus about 20 before this batch. The same YOLOv8n ONNX weights, 640 input, FP32 model/f32 hint, confidence 0.25, NMS IoU 0.45, OTVision conversion/tracking and JPEG settings remain in use. CUDA/GPU inference is disabled. No new dependencies or paid services were added.

## What changed

**High-resolution pacing.** On this installed Python 3.12 runtime, `time.get_clock_info('monotonic')` reports Windows `GetTickCount64()` with a 0.015625-second resolution. The old 30-fps limiter needed 33.333 ms, but two clock ticks reported only 31.25 ms, so it kept waiting until the third tick at 46.875 ms. That creates a ceiling near 21.333 fps even when processing can finish sooner. `time.perf_counter()` uses `QueryPerformanceCounter()` with a reported 0.0000001-second resolution here. Pacing and completion-rate measurements now use that monotonic high-resolution clock. UTC frame timestamps remain unchanged. Tests simulate the coarse clock and verify both 30-fps pacing and output-rate calculation.

**Ordered encoding overlap.** `vision/worker.py` splits sequential detection/tracking/annotation from JPEG/base64 output. `vision/frame_publisher.py` owns one output thread and a one-item FIFO queue. A full queue blocks the producer; it never replaces an analyzed result during normal operation. At most one result is encoding, one is queued, and one is being analyzed. Every item owns its matching annotated image and metadata. Inference and tracking still have exactly one owner and run in source order. `process_frame()` remains the synchronous compatibility path using the same functions.

Clean EOF and max-frame completion drain all outputs in order. Encoder/stdout failures propagate to the producer, and shutdown waits are bounded. Explicit Stop or a failed worker can discard pending work; the existing supervisor and Windows Job Object release the process tree and clear stale images. The existing newest-frame reader may replace unprocessed source frames when analysis falls behind. This update does not add intentional detection skipping or batch inference.

**Thread selection.** A fresh-process sweep found six inference threads faster offline, but four performed better with live capture/decode/browser load. The final setting is four OpenVINO threads and one OpenCV thread. Four OpenCV threads produced identical JPEG bytes in the resize-only test, but offered less benefit in the overlapped full pipeline, so that change was not adopted. OpenVINO remains in LATENCY mode with one synchronous inference request; no affinity, priority, Windows power-plan, quantization, precision or model changes were retained.

Diagnostic-only tests of worker-local Windows QoS and Python thread-switch interval did not establish a clear additional throughput benefit. They ended with the diagnostic worker. The active configuration uses the standard worker and interpreter scheduling defaults.

**Clearer metrics.** The dashboard labels now say **Frame processing latency** and **Encoded output rate**. Latency includes detection, tracking, annotation, queue wait and JPEG encoding; it excludes subsequent stdout/API delivery. The output rate is sampled at encoding completion, before stdout emission. API-received results and browser-loaded image rates are independently measured below. Higher pipelined throughput does not imply lower per-frame latency.

## Results and accuracy-regression evidence

All live measurements use the same USB camera at 1280×720 MJPEG, requested 30 fps, through the existing local FFmpeg/MediaMTX path. These are sequential windows, so scene content, OS scheduling and other CPU activity can differ.

| Live configuration | Window | API-received analyzed FPS |
| --- | ---: | ---: |
| Before this batch: four threads, sequential output, coarse pacing clock | 24.48 sec | 20.22 |
| Six threads, overlap, old pacing clock | 39.47 sec | 21.26 |
| Six threads, overlap, high-resolution pacing | 39.47 sec | 25.87 |
| Four threads, overlap, high-resolution pacing | 24.50 sec | 27.27 |
| Final four-thread configuration, longer follow-up | 54.47 sec | **26.90** |

The final longer window had zero worker restarts, one session, CPU/OpenVINO in every sample, and sampled processing latency median/p95 of **46.23 / 53.41 ms**. Sampled API result age median/p95 was 16 / 31 ms; this measures freshness at the API, not camera-to-screen latency.

A separate 20.14-second real dashboard window measured **27.36 API-received results/sec**, **26.4 loaded annotated images/sec**, and **29.55 raw browser-presented frames/sec**. Every sample had a loaded annotated image and OpenVINO CPU status. No page errors occurred during that window. Raw playback rate and image loads are distinct from detector throughput.

The controlled predecoded-file comparison used the same 1280×720 local traffic fixture, 10 warmup frames and 60 fixed measured frames, fresh subprocesses, and a repeated baseline at the end:

| Predecoded worker configuration | Throughput |
| --- | ---: |
| Four threads, OpenCV one, sequential output | 23.95 fps; repeated baseline 23.34 fps |
| Six threads, OpenCV four, sequential output | 26.33 fps |
| Six threads, OpenCV one, overlapped output | 33.39 fps |
| Four threads, OpenCV one, overlapped output | 31.16 fps |

This offline test is uncapped and excludes RTSP decoding, JSONL/pipe, API and browser work. It includes result-signature/JPEG-hash diagnostic overhead. It therefore shows pipeline capacity, not live camera performance. The production cap remains 30 fps.

For **every one of the 60 measured frames**, all tested pipeline/thread variants matched the baseline's objects, labels, confidence values, normalized boxes, track IDs and annotated JPEG hashes exactly. This checks output preservation on fixed inputs. Actual live track histories naturally differ when more source frames are analyzed. This is not an independent road-scene accuracy study, and no claim is made that arbitrary future detections are ground-truth correct.

The unchanged ONNX model SHA-256 is `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`. Ignored local evidence is under `output/vision/cpu-next/`: `clocks.json`, `stages.json`, `opencv-jpeg-threads.json`, `openvino_thread_sweep.json`, `pipeline_benchmark.json`, `baseline-live.json`, `highres-live.json`, `highres-four-live.json`, `final-live.json`, `final-browser.json`, and lifecycle/test logs. Live artifacts retain timing/status/object metadata only; camera images/video were not saved.

## Active settings, rollback and checks

The current ignored root `.env` selects:

```dotenv
ANALYSIS_PYTHON=C:/Al Ain Traffic Data Collection/vision-openvino/.venv/Scripts/python.exe
ANALYSIS_ENGINE=openvino
ANALYSIS_DEVICE=cpu
ANALYSIS_CPU_THREADS=4
ANALYSIS_OPENCV_THREADS=1
ANALYSIS_PIPELINED_OUTPUT=true
ANALYSIS_ALLOW_CPU_FALLBACK=false
```

The standard `vision/worker.py` is used; no diagnostic worker override remains. Preserve database credentials when editing `.env`. Stop capture, restart the API after changing settings, then explicitly Start. API startup stays stopped. To disable overlap, set `ANALYSIS_PIPELINED_OUTPUT=false`; high-resolution pacing remains beneficial in either mode. The separate ONNX Runtime CPU rollback remains available as documented in [the earlier CPU setup](CPU_OPTIMIZATION.md). Source defaults retain pipeline-off/OpenCV-one compatibility.

To repeat a file-only pipelined worker benchmark while the camera is stopped:

```powershell
.\vision-openvino\.venv\Scripts\python.exe vision/benchmark.py --engine openvino --device cpu --cpu-threads 4 --opencv-threads 1 --pipelined-output --warmup 10 --samples 60 --output output/vision/cpu-next/repeat.json
```

Omit `--pipelined-output` for the synchronous comparison. Both commands use a local fixture, never open the camera, and do not download a model. The generic benchmark reports completed output count divided by measured wall time, including final drain; it does not sum overlapping frame latencies to infer throughput. Its thread-profile comparison includes track IDs and JPEG hashes, but comparing separate sync/pipeline reports still requires pairing their frame outputs. OpenVINO rejects a zero thread count to avoid reporting an effective four-thread fallback as zero.

Validation: **45 backend tests and 25 vision tests passed**; the frontend TypeScript/Vite production build passed. Tests cover coarse-clock pacing/rates, exact sync/pipelined image/object equivalence, FIFO backpressure, EOF/max-frame drain, encoder/stdout failure propagation, reader cleanup, bounded shutdown and settings/argument handoff. The new benchmark CLI passed a real CPU-model smoke run. The real dashboard Stop/Start check cleared images, stopped both processes and resumed CPU inference. Existing HLS bundle-size and TestClient dependency advisories remain.

Representative Al Ain road views, night/occlusion cases and longer sustained-load testing remain necessary. The current generic model still does not implement locally validated LV/MV/HV categories, calibrated speeds or movement counts. This batch gets closer to 30 fps without accuracy-reducing shortcuts; sustained live 30 fps is not yet demonstrated.

Official references: [Python 3.12 clocks and sleep](https://docs.python.org/3.12/library/time.html), [Python 3.13 Windows monotonic-clock change](https://docs.python.org/3.13/whatsnew/3.13.html), [OpenVINO latency/thread scheduling](https://docs.openvino.ai/2026/openvino-workflow/running-inference/inference-devices-and-modes/cpu-device/performance-hint-and-thread-scheduling.html), and [OpenCV thread configuration](https://docs.opencv.org/4.10.0/db/de0/group__core__utils.html). OpenCV's thread count is set once before worker threads start, respecting its documented thread-safety restriction.
