# USB detection and PostgreSQL acceptance — 2026-11-06

The actual Razer Kiyo X USB camera was explicitly started and tested with CPU-only OpenVINO detection/tracking and PostgreSQL persistence. This test used the real source and real public study database, not a fixture or intercepted browser API. Images/video were not saved; evidence files contain metadata only.

## Measured CPU pipeline

| Measurement | Result |
| --- | ---: |
| Main API measurement window | 59.48 sec |
| Actual API-received analyzed output | **27.67 fps** |
| Decoded source frame rate | 29.76 fps |
| Processing latency median / p95 | 44.36 / 51.13 ms |
| Camera / analysis restarts during window | 0 / 0 |
| Largest sampled persistence backlog | 1 event |
| Rejected events / saving errors | 0 / none |
| Separate shorter API window | 25.66 fps over 14.50 sec |
| Browser acceptance | Annotated image loaded; raw playback reported 30.0 fps |

Actual analyzed throughput uses `frames_processed` delta divided by high-resolution elapsed time. Worker/source frame IDs may skip unprocessed frames, so their rate measures decoded-source progression, not detector throughput. The 59.5-second measurement is stronger than the browser's additional short 4.11-second sample (26.53 API-received fps). The longer timed window did not overlap visible objects; person detections occurred before/between timed windows. No throughput measurement specifically restricted to continuously visible persons is claimed.

The active worker used four inference threads, one OpenCV thread, a 30-fps ceiling, pipelined JPEG output, the unchanged FP32 ONNX model at 640 input, and the explicit OpenVINO CPU backend. A separate process inspection found no NVIDIA/CUDA compute libraries loaded. The CPU environment contains no NVIDIA runtime packages. Device/provider remained `cpu` / `OpenVINOCPU` in the main sampled window.

## Direct live-to-database checks

The tested registered source was **Local USB test site / Razer Kiyo X - USB test**, media path `alain-camera-01`.

First live session: `2ed430a8-efb0-4493-9585-a1208f3bc5a5`.

- The user's actual movement produced **47 person track records and 1,032 observations**. These are tracker segments, not 47 distinct people. IDs fragmented during movement; road-scene tracking accuracy is not established by storage success.
- A currently visible person ID ending in **`:29`** at source frame **6626** was matched directly to PostgreSQL: same session/camera, generic label `person`, source ID 29, first frame 6624, last committed frame 6626 and three observations at that moment.
- A later track, **47**, retained one ID for **625 observations across 24.26 seconds** of sightings. This shows sustained identity in that interval without implying all movement retained one ID.
- The final SELECT-only audit found zero duplicate camera/session/source-ID keys. All row identities linked to the correct camera/model/session; timestamps were ordered, observation counts were valid for their frame ranges, classes matched observed labels and boxes were normalized.
- Tracks disappeared and closed with their end timestamps equal to their actual last sightings. Explicit Stop then closed the analysis-session record with reason `stopped`; its last committed source frame was 11193.
- The model SHA-256 matched the pinned ONNX artifact: `2978db707f219624d58e58e72d9819d6fd205da7807d9959a852beaedbe95009`. The model record explicitly retained CPU, FP32 and the generic-label configuration; no LV/MV/HV inference was introduced.

## Restart and final state

Capture was restarted after the closure audit. The new session was `68b73682-3ba0-4c57-a2fc-9afaef8fe0e3`, with the same registered camera and model version. The 47 old track rows remained intact and the old session stayed closed. New session IDs prevent source track numbers from overwriting earlier session records.

At the final check, camera and analysis were running on OpenVINO CPU; persistence was healthy with zero pending/rejected events. The camera was deliberately left running per the user's request. Later live data may naturally add more records than the frozen test-session totals above.

The dashboard also displayed healthy persistence, saved person records, session-qualified recent track IDs and decoded annotated imagery. No application code/settings were changed in this acceptance test. Only diagnostic scripts, metadata evidence and these notes were added.

Evidence under ignored `output/vision/usb-postgres/`: `live.json`, `person-window.json`, `matched-live-track.json`, `database-audit.json`, `restart-check.json`, `browser.json`, and `browser.log`. This verifies the live save path for `person`; the other five labels were covered by prior PostgreSQL integration tests, not this USB scene.
