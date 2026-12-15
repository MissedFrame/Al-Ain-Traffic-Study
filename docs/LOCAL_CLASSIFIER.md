# Local vehicle review and calibration

This workflow runs offline in the isolated CPU training environment. It keeps
the live UVH decision, the human worksheet and the experimental classifier
opinion separate. A replay can supply crop locations. Only a frozen, reviewed
training dataset can supply the human training labels.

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
& $python @envArgs scripts/train_cpu_classifier.py --root $datasetRoot --candidate mobilenet_v3_small --run-id $runId --reviewed-crops $worksheet --calibration-session $calibrationSession --max-accepted-error $maxAcceptedError --json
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
