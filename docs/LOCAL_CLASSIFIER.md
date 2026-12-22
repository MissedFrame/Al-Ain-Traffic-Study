# Local vehicle review and calibration

This workflow runs offline in the isolated CPU training environment. It keeps
the live UVH decision, the human worksheet and the experimental classifier
opinion separate. A replay can supply crop locations. Only a frozen, reviewed
training dataset can supply the human training labels.

## Use a profile comparison for human review

Each complete candidate replay can supply a `blind_review.csv` worksheet
for the owner. It contains frame numbers and crop coordinates for up to
three confirmed views per crossing track. It includes resolved and unresolved
tracks and leaves the human label fields empty. Multiple crossings of the same
track share one set of views. Keep the worksheet with the original video and
the matching replay. No labels are inferred from existing model predictions.

A comparison with no configured local model reports `blocked` with reason
`calibrated_run_required` when unresolved tracks have eligible views. The
worksheet remains usable. If there are no eligible unresolved views,
`no_unresolved_views` means no scoring was needed or possible. An incomplete
replay or changed source may prevent worksheet generation altogether.

Do not use the 90-second and 180-second demos as independent samples.
Their timelines overlap. Keep overlapping footage together during human
review, training, calibration and testing. The comparison cannot establish
the independence of trimmed copies based on file hashes alone.

## Select original views

Run from the repository root. Use paths for a completed replay, its exact
source file, and a fresh output directory. The queue is optional for blind
review. If supplied, it must contain the same session's `session_id` and
`source_track_id` columns.

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$session = 'e00388f9-8307-4a0c-866f-5f40519bb23e'
$replay = "output/vision/live-replays/$session"
$clip = 'output/vision/road-traffic-demo/road-traffic-demo-first-180-seconds.mp4'
$envArgs = @('-I', '-S', 'scripts/run-python.py', '--venv', 'vision-training/.venv', '--')
& $python @envArgs scripts/review-local-classifier.py --replay $replay --clip $clip --output "output/vision/blind-$session" --verify-crops
```

The selector verifies the video, trace and events against the replay hashes.
It favors larger boxes away from frame borders and keeps up to three confirmed
observations at least 200 ms apart per track. Repeated crossings of one track
share its review rows. The frame index is zero-based and coordinates are
source pixels. The optional `--verify-crops` decodes the source and exercises
the CPU letterbox transform. No images or detector labels are written into
the worksheet. `local_review.json` reports any tracks without an eligible view.

## Review and select training examples

Follow the [dataset rights and split process](DATASET_TAXONOMY_TOOLS.md) and
[annotation and independent review process](ANNOTATION_QA_TOOLS.md). Keep
overlapping clips in the same capture session and split, and group fragmented
tracks belonging to one physical vehicle. Reserve separate sessions for
checkpoint selection, calibration and final testing. A crop shortlist is
biased toward difficult cases. Include representative accepted predictions
and independently annotate missed vehicles as well.

In a copy of `blind_review.csv`, enter the frozen annotation's
`physical_vehicle_group_id`, `review_class` (LV, MV, HV, MC) and
`human_label_status` (reviewed or adjudicated) for independently confirmed
training examples. Leave unresolved views blank or mark them UNKNOWN.
The optional `--reviewed-crops` allowlist checks each resolved selection
against a human-reviewed training annotation with the same source SHA-256,
frame, physical group and class, and at least 0.5 intersection over union.
Clear the three review fields in the training copy for frames without
a matching annotation, even when another view of that vehicle was verified.
The allowlist selects eligible native views for those groups using the original P2 boxes
and labels. It cannot add permission, introduce a new label, change splits or
train on a sealed test asset. Repeat the flag for multiple files. Omit the
flag to retain all eligible training groups.

## Train and calibrate

Use the [CPU setup and dataset checks](CPU_TRAINING_TOOLS.md) first. The
following example expects paths, a fresh run ID, a validation capture ID
and an exploratory error budget supplied for the particular study.

```powershell
& $python @envArgs scripts/check_cpu_training.py --root $datasetRoot --candidate mobilenet_v3_small --json
if ($LASTEXITCODE) { throw 'Resolve dataset and annotation checks before training.' }
& $python @envArgs scripts/train_cpu_classifier.py --root $datasetRoot --candidate mobilenet_v3_small --run-id $runId --reviewed-crops $worksheet --calibration-session $calibrationSession --max-accepted-error $maxAcceptedError --json
if ($LASTEXITCODE) { throw 'Training did not complete. Do not configure this run.' }
```

Repeat `--calibration-session` to reserve additional entire validation
sessions. Training, remaining validation and calibration each require all
four classes. The best epoch is chosen before the reserved sessions are
evaluated. A single temperature is fitted by minimizing negative log
likelihood on the logarithm of mean view probabilities per physical vehicle.
An empirical confidence threshold maximizes accepted coverage within the
specified error budget on those groups. Exact class ties abstain. If no
threshold meets the budget, every opinion abstains. The fit metrics are
in-sample calibration diagnostics. They confer no guarantee on new footage.

## Enable optional scoring of a comparison

Only the local operator should configure a trusted, completed run trained
on independent, reviewed footage. In the environment that launches the
dashboard, set `ALAIN_COMPARISON_TRAINING_RUN` to the absolute run directory.
For example, in PowerShell before starting the dashboard process, use

```powershell
$env:ALAIN_COMPARISON_TRAINING_RUN = (Resolve-Path -LiteralPath "$datasetRoot/runs/$runId").Path
```

An already running VS Code instance or dashboard does not inherit a later
shell change. For a VS Code task, set the variable in the task's local
environment and restart the dashboard task. Keep private paths out of Git.
To disable scoring, remove the setting and restart the dashboard task.

The comparison invokes the existing isolated CPU scorer only for crossing
tracks whose final estimate is UNKNOWN or UNSAMPLED and that have selected
views. It verifies the training run, the current dataset lock, permission
checks, model hashes, held-out calibration and exact source exclusion.
If available, `local_opinions.csv` holds separate suggestions. The
`accepted_opinions` count indicates how often the local model passed its
own exploratory threshold. It does not measure correct classifications,
human approvals or changes to crossing totals. The comparison never starts
training, changes production estimates or imports reviewer edits.

If the status is `training_environment_unavailable`, follow the CPU setup
instructions. For `local_review_unavailable`, verify the dataset and run
locally with the commands below. These failures preserve a successfully
created worksheet and leave the opinion file unavailable.

## Request secondary opinions

Use a fresh replay from an independent source outside the frozen dataset,
a queue from that session and an unused output directory.

```powershell
& $python @envArgs scripts/review-local-classifier.py --replay $newReplay --clip $newClip --queue $queue --run "$datasetRoot/runs/$runId" --output $newOutput
& $python @envArgs -m unittest training_tools.tests.test_local_review
```

The review command verifies the completed run and current dataset lock,
checks checkpoint and preprocessing hashes, then writes `local_opinions.csv`
for selected tracks only. Confidence is the top calibrated score across
the four classes. An abstention emits UNKNOWN. No score is a validated
probability of vehicle identity, and no prediction changes a production
crossing or exports. Do not estimate generalization on recolored, trimmed or
overlapping copies of training footage. Exact file hashes catch only identical
files. The regression tests use generated clips with synthetic annotations
and establish software behavior only.
