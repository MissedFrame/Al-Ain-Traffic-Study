# Wheel and body review for field recordings

Use this optional second pass to inspect previously unresolved tracks in a single completed recording. It keeps the detector boxes, track IDs, event times and original labels fixed. It writes a separate review directory. Live analysis and official exports continue to use the original decisions.

## Prepare a separate environment

Use Python 3.12 with the dependencies below in a separate virtual environment. Run the commands from the repository root. Use CUDA builds of Torch and torchvision together for GPU body scoring. The default CPU mode also works without a GPU.

```sh
python -m pip install torch==2.7.1 torchvision==0.22.1 ultralytics==8.3.159 av==13.0.0 numpy==1.26.4 opencv-python==4.10.0.84 Pillow==13.0.0 transformers==4.53.3 safetensors==0.5.3 tokenizers==0.21.4 sentencepiece==0.2.1 protobuf==5.29.5
python scripts/setup-field-wheel-body.py --models output/wheel-models
```

Setup downloads [SigLIP](https://huggingface.co/google/siglip-base-patch16-224) and a [YOLOv8 tire detector](https://huggingface.co/suniltvl/truck-wheel-detector-yolov8-model). Revisions and SHA-256 digests are pinned in `field_body.py` and `field_wheels.py`. Setup checks existing files and refuses mismatches. Check the upstream licenses before deployment. After setup, scoring runs locally.

Overhead recovery also requires OpenVINO and the verified VisDrone weights described in [Field cameras](FIELD_CAMERAS.md). This pass uses the existing local overhead model.

## Run on a recording

```sh
python scripts/field-wheel-body.py --models output/wheel-models --video recording.mp4 --result result.json --output output/wheel-review-01
```

- Use the original video and a field result with its sealed manifest value in `source_info.sha256`, session ID, frame count, profile, track details and embedded `frame_geometry`. Multi-segment sessions are unsupported.
- If using a counter replay, add `--trace frames.gz` for the matching gzip JSON-lines file. Each frame contains `[elapsed_us, [[track_id, confirmed, x1, y1, x2, y2], ...]]` with normalized coordinates. The result must contain the matching `counter_replay.observations_sha256`.
- Add `--body-device cuda` for FP16 body inference. The wheel detector runs on CPU. Scores near a decision boundary may differ from CPU FP32.
- Use `--baseline-only` to run only the fixed-spacing trial. By default the tool also reexamines unresolved IDs, saving the first pass as `previous.json` and additional evidence under `recovery/`.
- Choose a new output directory for each attempt. Keep it private because `views/` contains vehicle crops. A failed run may leave partial files. Only a completed run produces a usable `trial.json`.

## Optional three-wheeler class

Use `--three-wheelers` to check unresolved vehicles after recovery. This requires the local UVH-26 model. From a toolchain-enabled checkout, prepare the assets and add the UVH dependencies to the wheel review environment.

```sh
python scripts/setup-uvh26.py --device cpu
python -m pip install faster-coco-eval==1.7.2 PyYAML==6.0.2 scipy==1.17.1 tensorboard==2.19.0
python scripts/field-wheel-body.py --models output/wheel-models --video recording.mp4 --result result.json --output output/three-wheel-review --three-wheelers
```

For GPU inference select `cuda` in setup and pass `--body-device cuda` in the review command. The review process uses its own Torch installation. The flag is incompatible with `--baseline-only`.

- The additional pass preserves previously assigned classes. It checks the body prediction against UVH-26’s native three-wheeler category in a wider crop with competing vehicles present. A visible tire count alone cannot classify a three-wheeler.
- For suspected three-wheelers at the counting line, it samples additional views within 600 ms of the crossing. It excludes overlapping views and repeated votes from the same frame. A possible identity switch requires stronger time and agreement checks. Conflicting evidence stays unresolved.
- `pre-3w.json` records the recovery result. `three-wheelers.json` lists the local detector matches. `trial.json` records the prior label in `pre_3w`, the decision in `three_wheeler_check` for checked tracks, and separate `3W` totals in `trial_counts` and `trial_crossing_counts`. The optional `line/` directory holds the additional crossing images and scores.
- The desktop field review allows a reviewer to assign `3W` separately from motorcycles. Reviewed field exports retain this code. Older project mappings may need a reviewed three-wheeler entry before reporting. The trial never writes to an existing project or changes the live detector.

## Review a proposed change

The first pass selects up to five views per track at least 200 ms apart. It requires at least three clear supporting views spanning half a second, with a minimum side of 32 pixels and no more than 30% overlap from any single other track. Body scores compare the supplied descriptions and are uncalibrated.

The recovery pass selects up to four real observations per unresolved track. The spacing adapts to the visible duration, down to 30 ms. A verified replay may provide the two observations immediately preceding confirmation. Embedded geometry uses only the observations present. Trajectory jumps or long gaps between supporting views and the line crossing can block a candidate. Motion and crop appearance can connect two compatible fragments across a gap of at most 400 ms. Evidence only travels to a direct neighbor. Track IDs and crossing events stay separate.

Small vehicles get additional context and mild sharpening at a minimum native side of 18 pixels. On overhead recordings, the tool compares roof-oriented body scores with a localized VisDrone pass on the original video near the crossing. It rejects competing boxes. For other cameras, the wheel model checks both the full crop and a larger rendering of its lower part. Matching tires in the two renderings count once. An accepted link can support a two-view proposal. Other new assignments require at least three supporting views.

Repeated, similarly spaced tire detections in side views can support a compatible body estimate. Overhead profiles disable this evidence. Visible tires cannot establish the physical axle count. A body estimate can also agree with the tracker or support a motorcycle estimate from the original classifier in a family conflict. The default four-class pass leaves three-wheelers, pickups and other unmapped types unresolved.

Inspect `trial.json` for `before`, `previous` (when recovery runs), `trial`, `reason` and supporting views per track. Each event retains its original fields and a separate trial class. `body.json` and `wheels.json` retain model scores and the view index hash. Compare the same events to independent, human-labeled footage before adopting any changes. Report the unresolved share for tracks and line crossings separately. Neither share measures accuracy.

## Review distant or partially hidden vehicles at the line

After a completed `--three-wheelers` trial, run the optional crossing review. On a Windows workstation, use the existing `scripts/setup-accuracy-model.ps1 -Model yolov8s` if the verified YOLOv8s checkpoint is missing. This prepares a candidate and leaves the live detector selection unchanged. The passage review uses its PyTorch checkpoint. Overhead cameras use the VisDrone model instead.

```sh
python scripts/field-passage-review.py --models output/wheel-models --video recording.mp4 --result result.json --previous output/three-wheel-review/trial.json --output output/crossing-review
```

Pass the same `--trace frames.gz` used in the earlier replay if its geometry is external. Select CPU (default) or `--device cuda`. Ground views default to `models/weights/candidates/yolov8s.pt`. For a smaller checker pass `--checker models/weights/yolov8n.pt`. The code checks the checkpoint digest before loading it. No survey results are overwritten.

The review chooses up to eight observed frames within 1.5 seconds of each unresolved crossing, including a view near the line. It compares local detector boxes with competing track boxes and requires support over time. On an overhead camera it compares the roof shape with VisDrone at two scales. Each frame contributes one observation regardless of scale. On ground cameras it distinguishes passenger cars, heavy vehicles and riders with UVH-26, the local checker and body evidence. Abrupt changes in aspect ratio, competing classes and insufficient support can block a decision. Multiple crossings on the same track must agree.

Inspect `passage_check` for each decision and its cropped evidence, `pre_review` for the previous estimate and `trial` for the proposal. Keep the review directory private. It contains images of neighboring vehicles as well as the target. This stage does not repair missed detections, merge broken tracks or count unique vehicles. A lower unknown share is a coverage result. Use independent human labels to assess accuracy before deployment.

## Offline track continuity and recount

Use a completed passage review, the original video and its matching single-session counter replay. The replay must have the SHA-256 of the gzip trace in `counter_replay.observations_sha256`. Each trace row contains the elapsed microseconds and a list of observations in the form `[id, confirmed, left, top, right, bottom]`. Use the vision Python environment with PyAV, OpenCV, NumPy and timezone data installed.

```sh
python scripts/field-continuity.py --result counter-replay/result.json --previous output/crossing-review/trial.json --trace frames.gz --video recording.mp4 --output output/recount.json
```

The command checks the input identities and reproduces the baseline events before making changes. It decodes the original recording and reuses the saved detections. The live tracker and passage ledger are unchanged. Run it separately on each continuous recording. A line across edited shots cannot measure a single traffic movement.

- A join requires two unambiguous endpoints with compatible motion, box sizes, classes and appearance. Short gaps are limited to 400 ms. The earlier ID becomes the path ID. Original IDs remain in the audit.
- Long gaps on an established track can qualify for a local replay up to one second in overhead and dense profiles. Motion, appearance at five positions, actual detections on both sides and the original finite gate must agree. The counter never receives synthetic boxes.
- An overlapping pair must agree in time, direction and geometry before one crossing can be suppressed. A sharp scale jump across a gap is also flagged. Suppression is local to a crossing, so a later separate passage can survive.
- Inspect `links`, `events` and `rejected`. An event's `trial` is the reviewed class. A `class_source_id` indicates class evidence retained from a simultaneous duplicate. Rejections without a `source_id` are failed recovery candidates and do not reduce the original count.

For validation, keep the same line, direction and interval for both passes. Review missed and extra crossings individually because net totals can conceal offsetting errors. Report the unidentified fraction separately from missed crossings and class accuracy.

## Recover missed riders and obscured vehicles at a horizontal line

Use the offline gate pass on a continuous recording with a horizontal counting line drawn from left to right. Keep the original recording, frame trace, passage review and continuity recount together. The detector stage uses the UVH-26 environment prepared by `scripts/setup-uvh26.py`, plus PyAV, NumPy and Pillow. The review stage uses the vision environment with SciPy. Store the output privately. It contains the source fingerprint, observation times, box coordinates and low-resolution vehicle appearance data.

For a normal-speed 30 fps recording, the following example observes ten frames per second. The detector decodes the full video and verifies its identity.

```sh
python scripts/field-gate-recovery.py detect --result counter-replay/result.json --video recording.mp4 --stride 3 --device cuda --output gate.gz
python scripts/field-gate-recovery.py review --result counter-replay/result.json --previous output/crossing-review/trial.json --control output/recount.json --trace frames.gz --observations gate.gz --output gate-review.json
```

For time-lapse footage use `--stride 1` and add `--time-lapse` to the review. If fast vehicles enter at the crop boundary, run detection a second time with `--wide --stride 1 --output wide.gz`. Include `--wide-observations wide.gz` in the same review. Both scales use the same source clock, a shared box filter and a single set of tracks. CPU inference is available with `--device cpu`.

- The detector searches independently of the primary tracker. Association uses position, velocity, size, family and appearance. A car can hide the lower half of a motorcycle, so the matcher relies less on a screened rider’s color and height.
- Crossings require observations on both sides of the finite segment. Normal-speed tracks can bridge a short gap with measured endpoints up to 450 ms apart. A slow queue must move clear on both sides. Time-lapse crossings require consecutive frames and can qualify with just two strong detections.
- The review pairs candidates with previous events by time, location and overlapping observations. It retains the earlier events, adds unmatched passages and can label an existing unknown only with repeated evidence. Existing identified classes are preserved. Bikes without motors and unmapped detector proposals are excluded. Conflicting vehicle types can leave a counted crossing unidentified.
- Inspect `gate_counts`, `evidence` and `events`. Each proposal includes its direction, gate position, support frames and disposition. The support rows contain frame, detector score, study class and normalized left, top, right and bottom coordinates. The original path totals describe the continuity pass. `gate_paths` counts additional crossings with independent local tracks. These local IDs are for review only.
- Evaluate the same time intervals and directions before and after. Pair individual crossings as well as comparing net counts. Visually review unmatched timestamps and crowded scenes before adopting any changes. The live tracker, accepted classes and passage ledger are unchanged.

## Review crossings that break at the line

Use `scripts/field-line-review.py` for a second offline review of a single continuous recording. Choose the camera geometry first. Keep the finite line fixed. Use separate output names for each recording. The review command runs in the vision environment and never writes to the live ledger.

| Mode | Required control | Evidence |
| --- | --- | --- |
| `riders` | Time-lapse gate review above with both full-rate crops | Reuses the original narrow and wide observations. Checks short downward motorcycle passes with strong observations on both sides. A missing interval also needs a visible blocker. |
| `aerial` | Continuity recount | Runs VisDrone on a horizontal line crop at full frame rate in the OpenVINO environment. Matches by motion, appearance and size. Strong repeated evidence can classify a prior unknown. |
| `side` | Continuity recount | Uses UVH-26 in the detector environment above. Checks left-to-right travel across a top-to-bottom vertical line. Requires a unique pair of moving fragments and at least three intervening frames with a nearer vehicle covering the line. |

```sh
python scripts/field-line-review.py review --mode riders --result counter-replay/result.json --previous output/crossing-review/trial.json --control gate-review.json --trace frames.gz --observations gate.gz --wide-observations wide.gz --output riders-review.json

python scripts/field-line-review.py detect --mode aerial --result counter-replay/result.json --video recording.mp4 --output roofs.gz
python scripts/field-line-review.py review --mode aerial --result counter-replay/result.json --previous output/crossing-review/trial.json --control output/recount.json --trace frames.gz --observations roofs.gz --output aerial-review.json

python scripts/field-line-review.py detect --mode side --device cuda --result counter-replay/result.json --video recording.mp4 --output side.gz
python scripts/field-line-review.py review --mode side --result counter-replay/result.json --previous output/crossing-review/trial.json --control output/recount.json --trace frames.gz --observations side.gz --output side-review.json
```

Inspect `line_counts` and `line_evidence` separately from the prior pass. Only `added` increases the total. The time of a hidden crossing is interpolated between observed positions. Inspect the frames before and after the gap, including the source IDs when available. Compare net count differences and unmatched timestamps independently. Keep the same scope and direction for both counts. The unidentified rate measures label coverage. Assess class accuracy with independent labels.
