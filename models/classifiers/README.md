# Study classifier artifacts

This folder describes future LV/MV/HV/MC release candidates. The live detector
is still the existing YOLOv8m FP32 model; the P3 tools do not activate a study
classifier or alter generic detection/tracking labels.

The four-way class order is exactly **LV, MV, HV, MC**. Model inputs retain the
complete reviewed vehicle box using the shared RGB/letterbox preprocessing
contract. A classifier cannot recover a vehicle missed by the detector.

The CPU pilot supports scratch **MobileNetV3-Small** and **YOLOv8n-cls**
architecture code. No pretrained classifier checkpoint is supplied or approved.
See [candidate provenance](../../config/training/candidate-provenance.json):
it identifies package versions, architecture code/YAML hashes and source
notices. The environment lock binds package wheel artifacts. These records do
not provide source-image rights or clear a future pretrained checkpoint.

MobileNetV3's TorchVision code uses BSD-3-Clause terms; the local Ultralytics
YOLO architecture uses the project's AGPL open-source route. No commercial
enterprise license, paid training service, cloud dataset or GPU runtime is
required. Preserve the actual component notices when redistributing code or
artifacts; top-level architecture notices do not describe every dependency.

Private pilot checkpoints, cropped-frame recipes and experimental reports
belong in the ignored training-output location documented in
[CPU training operations](../../docs/CPU_TRAINING_TOOLS.md). Do not place
training video, image crops, source permissions or experimental weights in
public Git. The tools do not publish or copy an experimental model here
automatically.

A future accepted model version requires `model.onnx`, model card,
preprocessing/calibration/metric records, dataset/split/environment/code hashes,
exact candidate/weight provenance and independently approved acceptance
evidence. Passing synthetic export parity only proves software interoperability;
it does not validate a vehicle classifier or authorize live promotion.

Final-test pixels remain sealed during candidate training and tuning. Later
release evaluation must freeze candidate selection and thresholds first. A
test inspected for tuning cannot continue to serve as an untouched holdout.
