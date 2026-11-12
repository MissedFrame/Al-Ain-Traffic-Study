# Physical USB live test — 2026-11-04

The operator explicitly requested Start. The application opened `USB Video Device` at 1280×720 using the existing capture profile, and ran the installed OpenTrafficCam detector/tracker against the real RTSP stream. The real dashboard was opened in a visible browser; no file publisher, mocked API, model benchmark, or second stream reader was used for the measurement. Camera and inference remain enabled after the test; **Stop all** releases both.

## Actual rates

| Stage / measurement | Observed result |
| --- | --- |
| Raw browser video, 40-second sample | Mean 29.85 fps; 29–31 fps sampled |
| Source decode estimate from frame IDs and decode timestamps | Approximately 29.8 fps |
| Early analysis window, 39.3 seconds | 288 processed frames; 7.33 fps |
| Later analysis window, 45 seconds | 579 processed frames; approximately 12.9 fps |
| Latest 15-second follow-up | Approximately 6.8 fps |
| Rolling inference throughput in the 45-second window | 5.1–19.0 fps |
| Analysis latency in the latest follow-up | Median 142 ms; p95 178 ms |

These are separate windows, not simultaneous averages. Live AI throughput is variable and below the earlier approximately 20-fps file-based result for much of the test. Capture/decode and browser playback continue near 30 fps, while CPU analysis is slower. The exact cause of the live/file variance has not been isolated; background scheduling, workload, preprocessing and contention require a controlled follow-up before attributing it to one cause.

Source decode FPS is an estimate from changes in the worker's decoded frame IDs and local timestamps, not camera sensor telemetry. Raw browser FPS is a presentation estimate and may briefly exceed 30 while HLS catches up. Annotated preview FPS counts loaded JPEG updates; it is distinct from inference throughput. Frame age measures freshness after decoding/processing, not camera-to-display latency.

## Detection, tracking and stability

Person-class detections appeared when the operator moved into view. The separate 20.8-second browser observation included detections in 49 of 100 sampled states. Track 10 appeared in 12 distinct sampled frame IDs over 2.8 seconds, track 12 in 17 over 5.2 seconds, and track 15 in 12 over 2.3 seconds. Multiple IDs appeared across the sequence as the subject moved and the view changed. These observations confirm that live detection, annotation and frame association run; they do not establish reliable identity through occlusion or re-entry, or roadway accuracy.

API polling reported no errors. The camera/analysis processes stayed running, the analysis session remained unchanged, and restart counts remained zero. The late follow-up contained no detections. Fresh frames continued throughout; a frame without detections does not prove objects were absent or that the model stopped.

Only timing, health and object metadata were saved under ignored `output/vision/performance`: `usb-live-browser.json`, `usb-live-tracking-browser.json`, `usb-live-health.json` and `usb-live-summary.json`. No camera video or still image was written to disk for this test. One annotated frame was inspected in memory.
