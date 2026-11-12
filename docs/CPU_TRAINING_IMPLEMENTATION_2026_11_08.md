# CPU model training implementation

Date: 2026-11-08. Scope: offline P3 tooling for a separate four-class
LV/MV/HV/MC study classifier. The working generic detector, tracker,
PostgreSQL data and application configuration are preserved. No approved
project footage exists yet; all training exercises use generated test fixtures.

## Implemented software

- A new `vision-training` environment with a frozen package lock, CPU-only
  Torch/TorchVision wheels and matching ONNX/OpenVINO export packages.
- Scratch MobileNetV3-Small and YOLOv8n-cls constructors with installed
  architecture code/YAML hashes and package provenance. No pretrained
  classifier weights are supplied, acquired or assumed to be cleared.
- Preflight gates require the P1 reviewed frozen snapshot and current P2
  export/review/source references. Train and validation pixels are exposed;
  final-test pixels remain sealed. A missing acceptance protocol explicitly
  means exploratory work, not release approval.
- Original BGR video frames are checked for source hashes, dimensions,
  nominal FPS, frame range and seek indexing. Whole-vehicle crops retain a
  clipped margin, convert explicitly to RGB and use aspect-preserving
  letterbox padding in FP32. No center crop, overlay JPEG or OCR is used.
- Each training epoch samples one view per physical vehicle group; fixed
  separated validation views aggregate back to one group. Repeated frames
  and track fragments do not become additional independent vehicles.
- Bounded CPU FP32 optimizer runs record settings, seeds, group class counts,
  history, validation metrics, baseline, timing, memory scope and checkpoint
  provenance. Model selection uses validation group macro F1, then lower group
  negative log likelihood. No final-test tuning is exposed.
- Checkpoints are tensor state dictionaries loaded with an authorized hash,
  `weights_only=True`, bounded archive payload, exact tensor shapes and finite
  values. Arbitrary pretrained/model-pickle inputs are not an operator option.
- Static batch-one FP32 ONNX probability export records exact class order and
  requires parity against CPU PyTorch, ONNX Runtime CPU and OpenVINO CPU.
  Runtime providers and precision are explicit. Export never activates a live
  model or approves a classifier.
- Private, exclusive run directories retain provenance, preprocessing,
  metrics/history, checkpoint, model card and completion report. A changed
  source, protocol, settings or code/environment hash prevents completion.
  Failed runs are retained as quarantined artifacts; no overwrite or automatic
  resume is provided.

See [operator commands](CPU_TRAINING_TOOLS.md),
[default exploratory settings](../config/training/default-training.json),
[scratch candidate provenance](../config/training/candidate-provenance.json)
and [future release artifact contract](../models/classifiers/README.md).

## CPU and offline boundary

The verified environment uses Python 3.12.13, Torch 2.7.1+cpu,
TorchVision 0.22.1+cpu, Ultralytics 8.3.159, NumPy 1.26.4,
OpenCV 4.10.0.84, ONNX 1.17.0, ONNX Runtime 1.22.0 and OpenVINO 2026.4.1.
The guard confirms no CUDA Torch build, CUDA unavailable and no NVIDIA,
TensorRT or CUDA package distributions. No existing application environment
was synchronized or modified.

Training is one process with bounded threads, batches, steps and groups.
Data-loader workers remain zero, and OpenCV decoding is limited to one thread.
The frame cache is bounded RAM, not a persisted crop cache: the 64 MiB default
is per dataset, so train and validation can retain 128 MiB combined plus
decoder/tensor/model memory. FP32, image size 224 and whole-vehicle extent stay
the defaults; channels-last remains opt-in rather than an unmeasured accuracy
or speed claim.

Ultralytics offline/autoinstall controls and a private settings directory are
set before imports. Pinned OpenVINO imports conversion-tool telemetry by
default; the training process uses its supported `disable_in_ci` opt-out by
setting `CI=true` before import. This avoids sender attempts without changing
the user's global consent. Fresh-process connection tests distinguish a true
zero-attempt result from a swallowed blocked network exception.

## Verification evidence

Evidence is retained privately under `output/vision/cpu-training/`.
`environment-check.json` records actual installed versions and CPU guards;
`acceptance.json` records application preservation. Generated clip labels and review/permission
fixtures are explicitly fabricated test metadata, never actual source grants.

Final results:

- **130 P1/P2/P3 tests passed**, with zero failures, errors or skips
  (`test-summary.json`, `tests-final.log`). The tested eight training module
  hashes still matched the final source snapshot after verification.
- **177 invalid configuration mutations were rejected**, with zero unexpected
  exceptions (`negative-probe.json`).
- Both scratch candidates completed the actual CLI at **224 input**, one
  bounded CPU FP32 optimizer step each, checkpoint reload, and ONNX Runtime /
  OpenVINO CPU export parity (`cli-model-smokes.json`). Both outputs remained
  exploratory and unselected. Toy labels do not measure vehicle accuracy.
- A fresh-process first OpenVINO import under the training guard made **zero
  outbound socket connection attempts**. The separate environment checker also
  independently passed a fresh socket-patched process with zero calls
  (`environment-network-check.log`).
- Gates rejected unfrozen/changed/uncleared inputs, prevented final-test pixel
  loading, preserved one-sample-per-group behavior, and tested source mutation,
  protocol/settings hash binding, concurrent training, exclusive output and
  failure quarantine. Synthetic whole-vehicle tests cover RGB order, geometry,
  letterbox padding and source bounds.
- The final three regressions verify that a live-activity guard aborts before
  another frame decode, changed settings quarantine an actual training run,
  and a retention expiry between training and completion also quarantines the
  run. Production source hashes and paired benchmark inputs remained unchanged.

The acceptance check found all 39 recorded application/configuration hashes
unchanged, API/database/relay healthy, capture and analysis stopped, CPU
selected, and the saved traffic-track count unchanged at 126. The real pilot
manifest and permission ledger remained empty with no dataset lock. No real
training corpus, classifier release or database migration was created.

## Performance decision and project limits

The agents' review focuses on correctness-preserving CPU changes: indexed
group metadata, one sample per physical group, bounded frame reuse and a
single cumulative confidence sweep instead of recomputing all metrics at
every threshold. Fresh rights/input hashes, deterministic sampling and sealed
test pixels remain required. Parallel decode, reduced precision, smaller real
training crops and extra worker pools are not assumed improvements.

The final isolated paired measurements preserved complete output identity:

| Measured component | Reference | Selected implementation | Correctness evidence |
| --- | --- | --- | --- |
| Optional threshold search, 1,000 physical groups | 4.692 s median | 4.586 ms median | Identical complete returned metadata; same fixture, three measurements after heavy jobs finished. |
| Validation data path, 160 repeated tiny MJPG views | 295.9 ms median, 160 frame decodes | 206.8 ms median, 8 frame decodes | Identical tensor/label/group SHA; 147,456 bytes peak cache, fresh source hash checks retained. |

The second measurement is about 30% lower elapsed time for that generated data
path, not 30% faster model training. These small clips and repeated frames do
not establish speed on a representative traffic corpus. The cache stays below
its explicit 64 MiB per-dataset cap. The optional threshold search replaces a
quadratic reaggregation with one aggregate and a sorted cumulative sweep,
including exact confidence ties and the original threshold-zero tie-break.
Evidence is in `threshold-benchmark-final.json` and `cache-benchmark.json`;
the earlier benchmark is retained but its competing-work timings are not the
final measurement used here.

Threshold-fitting benchmarks concern the optional exploratory calibration
helper only. The default CLI writes `none_exploratory_closed_set` calibration
metadata and does not invoke that helper. Its benchmark does not measure or
accelerate the default training loop, inference FPS or vehicle accuracy. Group-level
Wilson intervals are exploratory IID-binomial diagnostics, not the later
site/session clustered uncertainty analysis. Closed-set softmax confidence
and an exploratory rejection threshold do not establish unknown recognition.

Approved footage, real human annotations, representative group coverage,
authority/taxonomy decisions, an approved P6 evaluation protocol, real
candidate learning curves, meaningful rejection calibration and final
independent release evaluation remain outstanding. Tools are ready to run an
authorized pilot; no model is accepted or activated by this implementation.

## Agent debate and final decision

The training-engine, independent testing and environment/workflow agents each
voted **YES**, and the root integrator voted **YES**, after the final tests and
paired measurements. Unanimity applies to the tested CPU-only tools and this
performance policy, not to a vehicle model's acceptance or all future datasets.

The debate produced concrete fixes: config fields now match the actual engine;
settings/protocol hashes bind parsed inputs; complete group priors remain
correct under truncated step budgets; source rights are rechecked at completion;
Ultralytics settings remain local; and OpenVINO's process-local telemetry opt-out
prevents external attempts before import. Independent objections kept
channels-last opt-in, prevented optional calibration timings from being called
training speedups, and required an idle benchmark rerun instead of quoting
timings taken alongside training/export work. No unresolved blocker remains
within the tested software scope.
