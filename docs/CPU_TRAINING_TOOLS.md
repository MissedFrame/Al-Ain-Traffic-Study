# CPU-only study classifier training tools

P3 prepares offline LV/MV/HV/MC classifier experiments independently of the
traffic application's live detector and database. The project has no approved
traffic training corpus yet. Generated synthetic fixtures exercise software
mechanics only; their labels and permission records are not real traffic
annotations, data grants or quality evidence.

## Environment and model decisions

The new `vision-training/.venv` is separate from the API, live vision and
annotation services. Its checked-in `vision-training/uv.lock` pins CPU
PyTorch 2.7.1+cpu, TorchVision 0.22.1+cpu, Ultralytics 8.3.159, NumPy 1.26.4,
OpenCV 4.10.0.84, ONNX 1.17.0, ONNX Runtime 1.22.0 and OpenVINO 2026.4.1,
including resolved package artifacts and hashes. This environment is currently
scoped to Windows AMD64 and the project's CPython 3.12 interpreter.

PyTorch supplies autograd and an explicit FP32 CPU training loop. TorchVision's
MobileNetV3-Small offers a compact scratch architecture. The second scratch
candidate is the local YOLOv8n-cls YAML in the already selected Ultralytics
version. A common training/preprocessing path avoids the high-level YOLO
trainer's automatic datasets, weight acquisition and center-crop transforms.
ONNX Runtime and OpenVINO provide independent CPU export checks.

The [candidate provenance manifest](../config/training/candidate-provenance.json)
allows architecture code with `weights=none` only. MobileNet uses
`weights=None`; YOLO uses its installed local YAML with scale `n` and four
classes. No pretrained file is downloaded or implicitly loaded. A future
pretrained artifact requires its own exact file hash, provenance and usage
decision; its architecture's software license is not that decision.

The installed architecture notices are BSD-3-Clause for TorchVision and AGPL
for Ultralytics. These are open-source software choices and do not require a
paid subscription or one-time license. Training image rights remain the P1
source ledger's responsibility.

## Setup and environment verification

From `C:\Al Ain Traffic Data Collection`:

```powershell
.\scripts\setup-training.ps1
```

Setup uses the existing pinned CPython, synchronizes only the new environment
from the frozen lock, and checks package versions and the CPU-only Torch build.
It never starts training, opens a camera, changes the live environment, fetches
model weights or acquires footage. Package installation can access the pinned
package indexes; actual training and export use local inputs.

To rerun the guard without installation:

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/run-python.py --venv vision-training/.venv -- vision-training/check_environment.py
```

The guard verifies `torch.version.cuda is None`, CUDA unavailable, no NVIDIA,
TensorRT or CUDA distributions, and exact package versions. Training explicitly
targets CPU; ONNX Runtime selects CPUExecutionProvider and OpenVINO compilation
selects CPU. Hardware being physically available is not an execution target.
Training uses FP32 without CUDA, mixed precision or quantization.

## Data and evaluation boundary

Production training requires a valid P1 frozen dataset and current P2 native
annotations, review records, crop metadata and rights/hash checks. The loader
uses original private frames, never annotated preview JPEGs. Unresolved and
not-applicable rows remain review records rather than hard training labels.
The first exploratory pilot filters to clear, untruncated reviewed/adjudicated
examples; data coverage after that filter is reported rather than assumed.

Sampling and reported metrics use physical vehicle groups. Repeated frames or
track fragments do not multiply a vehicle's training weight. A group has one
hard study class and stays in its original split. The training interface exposes
train and validation pixels; final-test pixels are not decoded for model
selection, early stopping or threshold fitting. Integrity checks may hash test
files without interpreting their pixels.

An omitted acceptance protocol means an explicitly exploratory run with no
release approval. The presentation does not specify numeric class-accuracy
targets. A model card or successful export is not a substitute for approved
P6 acceptance criteria and final independent evaluation.

## Resource and operational policy

The initial [pilot configuration](../config/training/default-training.json)
uses five maximum epochs, batch size eight, four Torch intra-op threads, one
interop thread, seed 42, input size 224, zero data-loader subprocesses and
early-stopping patience three. These are bounded exploratory defaults, not
accuracy or completion-time promises. Both candidate architectures use the
same class order, preprocessing and explicit optimizer budget.

The explicit total step cap is 1,000 and eligible group cap is 20,000.
Channels-last memory format is opt-in and defaults to false; no lower precision,
smaller real-training image size or automatic parallel worker pool is selected.

## Explicit training commands

Use the isolated interpreter established above and an actually reviewed,
rights-checked, frozen private dataset root. The existing empty pilot scaffold
will be rejected by these commands; a successful software test does not make
that draft a training corpus.

```powershell
$datasetRoot = 'data/training/replace-with-an-actual-frozen-version'
& $python -I -S scripts/check_cpu_training.py --root $datasetRoot --candidate mobilenet_v3_small --json
& $python -I -S scripts/run-python.py --venv vision-training/.venv -- scripts/train_cpu_classifier.py --root $datasetRoot --run-id 'replace-with-a-new-run-slug' --candidate mobilenet_v3_small --settings config/training/default-training.json --export --json
```

The first command performs metadata preflight without importing Torch. The
second explicitly trains one candidate on CPU and optionally exports the
selected validation checkpoint. Replace the candidate with `yolov8n_cls` for
a separately versioned comparison using the same settings and frozen data.
No CLI flag accepts an arbitrary pretrained checkpoint or unlocks test pixels.

Optional `--protocol PATH` records a matching evaluation protocol. A draft or
missing protocol keeps the run exploratory, and even an approved protocol does
not automatically approve a model for release. The initial closed-set
threshold is reported as exploratory; validation-only rejection fitting cannot
establish unknown-class recognition or held-out quality.

The [local review workflow](LOCAL_CLASSIFIER.md) adds optional replay crop
selection, temperature scaling on reserved validation sessions and selective
second opinions. By default the CLI leaves calibration disabled and reports
`none_exploratory_closed_set`. The opt-in workflow needs an explicit
empirical error budget. Calibration timing does not measure live FPS.

The [protocol example](../config/training/evaluation-protocol.example.json) is
deliberately a draft with null targets and no approval. Replace its dataset ID
with the actual version; only the study owner can supply and approve acceptance
criteria. It contains no source-rights grant and creates no release permission.
Per-group Wilson intervals in exploratory metrics are diagnostic binomial
intervals, not the site/session clustered uncertainty analysis required for
later P6 release validation. Site/session/quality strata are reported separately.

Outputs are exclusive under `ROOT/runs/RUN-SLUG`: checkpoint, metrics/history,
calibration metadata, preprocessing, model card, provenance, and run report.
With `--export`, the same private bundle receives ONNX and CPU parity evidence.
Successful completion is marked only after fresh frozen-input hashes pass.
Failed runs retain `failed.json` for audit. Existing runs are not overwritten
or resumed automatically; use a new run slug after correcting inputs.

The output status stays `selected_for_release=false`. Nothing is copied into
the active model folder, loaded by the camera worker or registered in the
production database. Retain successful and failed reports under the dataset's
private retention policy.

Whole-vehicle preprocessing clips a small context margin to source bounds,
converts BGR to RGB and uses aspect-preserving letterbox padding. It does not
use a center crop that can remove the ends of a long truck or bus. The default
frame cache is private and bounded in memory: 64 MiB per dataset, so separate
training and validation caches can hold up to 128 MiB combined, excluding
decoder buffers, tensors and model memory. No persistent crop cache is
created. Cache behavior and any changed memory layout must pass pixel/parity
checks before becoming a performance default.

Only one training process may own the project training marker at a time. The
CLI checks the local camera/analysis state and refuses a run while live work
is active. It does not stop services or change a camera setting to make room.
Avoid simultaneous CVAT imports/exports and training or live CPU measurements;
their resource caps are ceilings rather than reserved capacity.

Runtime weight and dataset downloads are disabled. Ultralytics offline mode,
disabled autoinstall and a private project settings directory avoid external
weight acquisition and user-global setting changes. No camera, recording,
database migration, detector replacement or live promotion is part of P3.

The pinned OpenVINO package initializes conversion-tool telemetry during its
first Python import. The training process sets `CI=true` before that import,
using the upstream `disable_in_ci` opt-out path. This prevents sender attempts;
it does not edit the user's global telemetry consent or Windows preferences.
The tests exercise this in a fresh process with outbound connections rejected,
rather than accepting a silently swallowed connection failure as offline proof.

## Verification and limits

The final P1/P2/P3 suite passed **130 tests**, with zero failures, errors or
skips. Both scratch candidates completed a generated-fixture CPU training
step at 224 input and passed checkpoint/export checks with ONNX Runtime CPU
and OpenVINO CPU. All 177 invalid configuration probes were rejected without
unexpected exceptions, and fresh-process import/export checks made zero
outbound socket attempts. Activity, changed settings and date-based retention
expiry regressions verify that affected runs are aborted or quarantined.

The final implementation report records the actual unit, synthetic training,
checkpoint and export checks, plus measured CPU performance. Synthetic learning
does not establish LV/MV/HV/MC traffic accuracy or live framerate. Real data,
independent human label review, representative coverage, an approved evaluation
protocol and later release testing remain necessary.

Primary references checked for this version:

- [TorchVision 0.22 MobileNetV3-Small](https://docs.pytorch.org/vision/0.22/models/generated/torchvision.models.mobilenet_v3_small.html)
  documents `weights=None`. Its pretrained transform uses center cropping;
  this project supplies its own shared whole-vehicle preprocessing instead.
- [TorchVision 0.22.1 architecture source and notice](https://github.com/pytorch/vision/blob/v0.22.1/torchvision/models/mobilenetv3.py).
- [Ultralytics 8.3.159 classification architecture](https://github.com/ultralytics/ultralytics/blob/v8.3.159/ultralytics/cfg/models/v8/yolov8-cls.yaml)
  and [model implementation](https://github.com/ultralytics/ultralytics/blob/v8.3.159/ultralytics/nn/tasks.py)
  were checked against the installed package. Its classification head returns
  logits in training and probabilities/logits in evaluation; the shared adapter
  retains logits for loss and applies one explicit softmax for export.
- [PyTorch 2.7 ONNX documentation](https://docs.pytorch.org/docs/2.7/onnx.html)
  documents both exporter modes. The tested static FP32 path uses explicit
  `dynamo=False`; no exporter mode or graph simplifier changes implicitly.
