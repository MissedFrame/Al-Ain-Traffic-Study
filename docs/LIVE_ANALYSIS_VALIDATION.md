# Live analysis validation — 2026-11-04

This records the initial integration checks. The subsequent framerate work and current 36-backend/11-worker-test results are documented in [PERFORMANCE.md](PERFORMANCE.md).

## Scope and camera state

The physical USB camera was not opened during this implementation or verification. The final running API reports camera and analysis `desired_running=false`, state `stopped`, and no child PID. Latest analysis returns `frame=null`. Process inspection finds no DirectShow publisher and no live inference worker. Database, relay, API, and dashboard are available locally.

## Checks completed

- Backend: 34 unittest checks passed, including idle startup, explicit combined actions, origin restrictions, model readiness, missing assets, source loss, frame validation, stale output, crash recovery, Stop/retry behavior, and owned-process cleanup.
- Worker: 9 unittest checks passed using synthetic detections and generated video. Checks cover box conversion, actual OTC IoU ID continuity, class-isolated IDs, bounded track history, explicit local input, JPEG metadata, high-entropy image size limits, resizing fallback, and file-reader continuity.
- Dashboard: TypeScript compilation and Vite production build passed. Vite reports the existing HLS bundle size advisory. Backend TestClient reports an installed dependency deprecation; it does not prevent the checks from passing.
- Real model: the pinned OpenTrafficCam car/truck fixture was processed by the real detector and tracker. JSON results validated against the API contract, and repeated track IDs appeared over successive file frames.
- Real RTSP transport: FFmpeg published that bundled file to the local MediaMTX path. An independent analysis supervisor processed four distinct results using the installed ONNX model, then stopped and cleared its result. The application camera supervisor remained stopped throughout. The final rerun after the JPEG-bound fix measured approximately 382 ms per analyzed result and 2.0 results/sec, with no worker recovery. This is a short sample, not a sustained-load benchmark.
- Browser: isolated requests were intercepted so all UI Start/Stop actions affected only mocks. The panel decoded an actual inference JPEG and displayed seven fixture detections. Stale frames and mismatched sessions cleared, fresh frames restored, and Stop cleared the image within 50 ms while the mocked API response was delayed 600 ms. API loss removed images and disabled controls. Mocks were removed and the real stopped dashboard was checked again.

## Evidence and reproduction

Ignored local evidence is under `output/vision` and `output/playwright`, including `live-summary.json`, `live-annotated.jpg`, `analysis-running-fixture.png`, and `analysis-stopped.png`. The running screenshot uses a real inference result through intercepted browser responses; it is not a USB camera capture.

Re-run the unit and build checks with the commands in README.md. The diagnostic `output/vision/check_rtsp.py` requires an idle application and publishes only the bundled fixture; do not run it over an operator-started live session. Recreate the model/runtime using `scripts/setup-vision.ps1`, which never opens capture.

## Remaining validation

The user must explicitly start the camera to verify USB inference, device disconnect/reconnect, and the actual camera view. The available COCO labels and IoU tracker have not been validated for Al Ain categories, traffic volumes, occlusion-heavy movement tracking, or study acceptance criteria. CPU throughput on the 1280×720 USB feed may differ from the 800×600 fixture. No recording, persisted tracks, directional counts, speed calibration, or reports are implemented in this batch.
