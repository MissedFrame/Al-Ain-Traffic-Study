# CPU detector upgrade and measured limits — 2026-11-06

The active local configuration now selects **YOLOv8m FP32 ONNX, 640 input, OpenVINO CPU, single full-frame pass**. It replaces YOLOv8n for the next explicitly started camera session. The camera was already stopped when this work began and remains stopped. No custom model training was performed; this is a tested pretrained-checkpoint upgrade.

The user explicitly prioritized detection accuracy over CPU FPS. Model candidates were compared on identical saved images before selecting the default. More detections alone were not treated as improved accuracy.

## Changes

- Official YOLOv8 small and medium checkpoints were downloaded/exported separately. YOLOv8m at 1280 input and YOLO11x at 640 were also evaluated. Original nano weights and runtime locks were retained.
- The active `.env` points to `models/weights/candidates/yolov8m.onnx`, with OpenVINO, CPU, 640 input and `standard` single-pass detection. No CUDA/GPU or paid service was added.
- The old 100-object worker/API ceiling is now 300 real observations per analyzed frame, consistent with the bounded downstream pipeline. This removes one artificial truncation point; it does not guarantee complete detection in arbitrarily dense scenes.
- API/dashboard model names now follow the actual checkpoint, and the dashboard reports model input size and detection mode. Displayed model confidence is explicitly distinguished from measured classification accuracy.
- PostgreSQL model provenance includes the actual model hash/name, input size, detection profile, object cap and motion-tracker configuration. New sessions do not relabel existing rows.
- A full-frame-plus-four-crops prototype was implemented and tested, but is restricted to explicit offline input. Its duplicate partial-truck detections and lack of measured target recall gain made it unsuitable for the live default.
- Static 1280 input is supported by the CPU adapter with explicit model-shape/metadata checks. This tested variant is not the selected default because it performed worse on this regression set.

## Comparison method

The evaluation used 15 identical saved JPEG keyframes: seven from the supplied intersection Short and eight from the first minute of the supplied Dhaka video. Every model used the same confidence 0.25, NMS IoU 0.45, FP32 precision and OpenVINO CPU runtime with four inference threads. The 1280 experiment changed the model input size explicitly; the tiled experiment added image passes.

Manual annotations cover 15 fully visible passenger-car appearances across the seven Short frames, plus separate targeted Dhaka bus/car/pedestrian examples. These repeat physical subjects between frames. Edge-clipped vehicles and an ambiguous pickup are separate diagnostics. Labels were checked against source-image pixel grids; approximate box coordinates and target selection limit the results. Candidate matching uses class-agnostic maximum-cardinality IoU assignment at IoU >= 0.50, then checks class agreement. These are small, selected regression tests with no held-out validation split, not a study-wide accuracy estimate or a full-frame precision benchmark.

| Candidate | Short targets localized / 15 | Correct labels among localized targets | Median detector latency |
| --- | ---: | ---: | ---: |
| YOLOv8n, 640 (previous) | 14 | 13 / 14 | 35 ms |
| YOLOv8s, 640 | 14 | 14 / 14 | 80 ms |
| **YOLOv8m, 640 (selected)** | **15** | **15 / 15** | **211 ms** |
| YOLOv8m, 640 + four crops | 15 | 15 / 15 | 1,003 ms |
| YOLOv8m, 1280 | 14 | 14 / 14 | 805 ms |
| YOLO11x, 640 | 14 | 14 / 14 | 491 ms |

Latency excludes the stated warm-up samples and is detector-only. About 211 ms corresponds to roughly 4.7 detector calls/second, before capture, tracking, encoding, browser display and persistence. A new live USB FPS measurement was not performed because the camera remains stopped. The processing ceiling of 30 fps is not an achieved rate for this model.

## Examples and unresolved errors

- At Short 8 seconds, nano missed the large box truck and called the nearby white passenger car a truck. Medium localizes the large truck as truck (confidence about 0.94) and the white car as car (about 0.86).
- At Dhaka 10 seconds, nano labels the reviewed foreground bus as car; small labels it truck; medium labels it bus (about 0.94).
- At Short 11.5 seconds, medium produces one broad box around the reviewed pickup where nano produced separate boxes. This is a single-frame improvement, not a claim of globally unique physical identities.
- The tiled prototype retains an additional partial-truck box and a false car box on a truck part. Those extra predictions are why the prototype was not enabled for live use.
- **Three selected smaller Dhaka pedestrians remain unmatched at IoU >= 0.50 with every tested model/mode.** Higher resolution and the larger alternative did not solve this test. More person predictions elsewhere do not establish recovery of those people.
- Auto-rickshaws remain outside the six supported generic labels and can be labeled car. They were excluded from classification scoring; no LV/MV/HV mapping was invented.

![Before and after, Short 8 seconds](</C:/Al Ain Traffic Data Collection/output/vision/detection-improvement/comparison-short-8s.jpg>)

![Before and after, Dhaka bus](</C:/Al Ain Traffic Data Collection/output/vision/detection-improvement/comparison-dhaka-10s.jpg>)

No tested configuration captures every visible road user reliably. Confidence filtering, partial visibility, small objects, model taxonomy and the interval between analyzed live frames remain practical limits. Lower FPS can miss a subject that enters and exits between analyzed frames. There is no appearance-recognition or permanent physical-identity guarantee.

## Validation and data protection

- **61 vision tests and 59 backend tests passed**, with real PostgreSQL integration tests enabled in isolated temporary schemas. These cover CPU tensor/input shape handling, explicit 1280 input, experimental-mode live rejection, crop remapping/dedup controls, the 300-object boundary, lifecycle validation and storage/replay.
- Frontend TypeScript/Vite production build passed. The existing large-bundle advisory remains.
- The complete selected-medium CPU worker -> validation -> SQLite outbox -> isolated PostgreSQL test processed 40 fixture frames, with 13 track segments and 262 real observations, correct source identities, counts and closure, and zero pending/rejected writes. This is a persistence test, not ground-truth identity scoring. Its test schema was removed.
- All **102 pre-existing public track rows** matched their before/after full-row SHA-256 digest. No public migration, deletion, relabeling or test traffic insertion occurred.
- API restart loaded the selected configuration while leaving camera and analysis stopped. Startup and health polling still do not open the USB camera.

## Restore and roll back

After restoring the existing locked CPU runtime, verify/restore the selected model without opening a camera:

```powershell
.\scripts\setup-accuracy-model.ps1 -Model yolov8m
```

The setup reads `models/model-manifest-yolov8m.json`, verifies the official checkpoint hash, and either verifies the ONNX artifact or exports it locally on CPU. A fresh export may carry different timestamp metadata; its new derivative hash is recorded explicitly. Runtime does not download weights.

The active selection is recorded in `models/active-model.json`. To roll back inference, set `ANALYSIS_WEIGHTS` in the existing local `.env` to the original `models/weights/yolov8n.onnx`, keep `ANALYSIS_INPUT_SIZE=640`, `ANALYSIS_DETECTION_PROFILE=standard`, `ANALYSIS_ENGINE=openvino` and `ANALYSIS_DEVICE=cpu`, then restart the API. Preserve database credentials. API restart returns capture to stopped; Start is explicit.

## Next accuracy work

Use representative Al Ain footage to build a labeled training/validation/test split, including small pedestrians, buses, vans, trucks, glare, night scenes and occlusions. Review taxonomy for unsupported vehicle types before training. Keep these two public test clips as regression examples rather than training on them and claiming independent validation. Measure per-class recall/precision, duplicate detections, classification confusion and sustained live CPU FPS on held-out camera views. This upgrade does not substitute for that validation.

Local evidence is retained under ignored `output/vision/detection-improvement/`: source/model hashes, raw candidate predictions, reviewed annotations, per-frame matches, comparison images, test logs and the isolated integration report. Model provenance is in the separate files under `models/`. Official references: [YOLOv8 models](https://docs.ultralytics.com/models/yolov8/), [YOLO11 models](https://docs.ultralytics.com/models/yolo11/), and [sliced inference](https://docs.ultralytics.com/guides/sahi-tiled-inference/).
