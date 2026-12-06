# Live classification integration tools

## Local recording pilot

An enabled local Studio profile runs the exploratory TinyCLIP pilot as part of
**Process recording**. After the detector finishes and the track journal drains,
Studio prepares Review playback from the saved trajectory. It then applies the
pilot to the same verified whole-recording track cohort and retained video.
Studio can open Review while the pilot is still scoring. Results and their
exports use the finished classification receipt.

The pilot supports recordings up to 30 minutes and 2,000 observed motor-vehicle
tracks, with evidence limits of 5 GB of retained video and 250,000 observed
frames. The adaptive crop policy allows up to 48,000 eligible crops and one
billion native crop pixels. The legacy subtype policy allows up to 400 million
crop pixels. Ineligible recordings retain Review and detector results and show
classification as unavailable.

Provision the adaptive profile with `--adaptive-recording --recording-pilot <directory>`
in [the Studio assembler](../scripts/assemble-studio-imports.py). Add
`--cuda-recording` to select the pinned NVIDIA detection environment. The pilot
scorer uses TinyCLIP on CPU in either recording profile. See the
[release notes](releases/Version-1.0.1.md) for the verified end-to-end workflow.

Each motor-vehicle track receives a pilot outcome of LV, MV, HV, MC or UNKNOWN.
A missing, incomplete or invalid receipt leaves the pilot unavailable. The
dashboard checks the full recording range, track identities and snapshot hash
before showing a result. **Export these results** in Results carries that
selection into Reports. The PDF, Excel workbook and summary CSV include the
same Results hash and exploratory pilot totals. Operator decisions remain
separate. If the saved selection changes, review the refreshed preview before
generating another export.

The pilot uses uncalibrated scores from vehicle crops. Enabling an operational
classifier requires its own compatible bundle and representative validation.

For local crop comparisons, `study_classification.visual_pilot --policy`
supports additional exploratory policies. `tinyclip_study_class_consensus_v2`
accepts three distinct views that agree on the study class, even if their
winning subtypes differ. `tinyclip_study_class_margin_v3` also measures each
view's margin against its highest-scoring competing study class or
out-of-scope prompt. Both keep the same three-view requirement, maximum-prompt
score floor and out-of-scope winner veto. `tinyclip_balanced_study_scores_v4`
keeps any existing subtype-policy assignment. For other tracks it averages
the prompt scores within each study class and the out-of-scope group. It then
normalizes those group means and requires agreement across three valid views,
with the score and margin guard applied to the grouped scores. An out-of-scope
prompt winner still vetoes a view. Use a separate output file for each
comparison. Older Studio profiles use `tinyclip_visual_subtype_v1`. The adaptive
profile saves `quality_and_temporal_vehicle_crops_v1` with its own evidence receipt.

## Classifier foundation

This guide preserves the phase-4 foundation and its original in-memory seam
details. Phase-5 durable assessment storage has since been implemented; use
[DURABLE_ASSESSMENT_STORAGE.md](DURABLE_ASSESSMENT_STORAGE.md) for that current
handoff. An accepted representative classifier remains unavailable and study
classification remains disabled. Historical phase-4 limitations below do not
mean the later durable storage implementation is absent.

Phase 4 adds a separate study classifier beside the working detector and
tracker. Asynchronous means the classifier works in its own thread while the
main video path continues. Its answer never renames a generic class or track.

```text
Original video -> generic detector -> tracker -> existing preview/track storage
                                      |
                              confirmed vehicle
                                      |
                         owned original-pixel crop
                                      |
                      bounded CPU classifier worker
                                      |
                      versioned assessment metadata
                                      |
                       phase-5 durable storage (implemented)
```

The current application keeps `study_classification_enabled=false`. There is
no approved traffic classifier bundle, and the backend also requires an
explicit durable consumer and a trusted registry camera identity. Setting a
flag alone cannot bypass those prerequisites. Camera capture is not started by
these tools. No study labels are being saved to PostgreSQL by phase 4.

## What is implemented

- A composite bundle binds detector, tracker, classifier, taxonomy,
  preprocessing, calibration, model card and validation records by hash.
  Approval records must refer to the exact classifier/preprocessing context.
  These are local assertions and integrity checks, not authenticated approval.
- The adapter checks the local ONNX graph and every embedded tensor, including
  constants and nested graphs. External tensor files and non-FP32 floating
  tensors are rejected. It compiles explicitly for OpenVINO 2026.4.1 on CPU.
- Only confirmed cars, buses, trucks and motorcycles supply crop jobs. People
  and bicycles receive not-applicable metadata without image inference.
- Crops use original source pixels and the training RGB/letterbox recipe.
  Admission considers the raw copy plus preprocessing workspace before copying.
  Provisional size/blur/border filters are operational guards, not proof of
  vehicle visibility or classification quality.
- One worker admits at most 16 outstanding jobs and 32 MiB of owned input and
  preprocessing buffers. Weights, runtime allocations, existing detector frames
  and separately bounded metadata are outside this input-budget measurement.
  Only one pending crop per track is retained. The frame loop is the sole crop
  producer and uses `available_crop_bytes(token)` immediately before copying.
  Saturated job counts, expired tracks and completed evidence skip pixel work;
  admission checks deadlines and evidence again before retaining a new job.
  Confirmed eligible tracks also create bounded metadata before crop filtering,
  so rejected crops can finish as unknown with zero accepted evidence. Capacity
  and result-queue drops remain possible and visible in health counters; these
  assessment events alone are not a complete traffic-coverage denominator.
- Admission spaces views by at least 500 ms and limits an active track to five
  admitted samples. Three separated views are the initial policy; probabilities
  are averaged, never multiplied as independent evidence. Conflicting answers
  require review. Unapproved shadow models cannot emit a classified study label.
- Metadata uses numeric session-scoped track identity, source frame/time,
  revision, bounded evidence and composite provenance. One serializer preserves
  JSONL boundaries; frame lines include their newline in the 2 MiB limit.
  Assessment/status messages are limited to 32 KiB.
  The stdout path serializes each line once; escaped Unicode and byte caps keep
  the same wire representation. Injected dictionary callbacks remain supported.
- Metadata queues and latest-per-track retries are bounded, with five-second
  retry deadlines and visible capacity/expiry counters. Backend receipt is a
  bounded, deduplicating in-memory seam. It is explicitly not durable storage.
- Stop cancels pending input. A native inference call cannot be forcibly
  cancelled by a Python thread: its real buffer remains accounted for until
  return, and a late result is fenced out. Restart/session changes cannot
  attach an old result to a new tracking session.

The source-input budget, deadlines, sample counts and quality thresholds are
engineering pilot bounds. They are not performance or accuracy requirements
from the PowerPoint, and representative combined CPU throughput remains untested.

## Inspect a future bundle

From `C:\Al Ain Traffic Data Collection`, metadata validation needs no model
execution, camera, database or third-party Python package:

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/check_classification_bundle.py --manifest '<private-bundle>/bundle.json'
```

`--offline-shadow` permits inspection of an exploratory bundle and reports its
readiness reasons. It does not activate it or authorize real classifications.
The existing worker has explicit offline-only shadow flags for controlled
fixture tests; there is no supplied traffic model or active pointer to select.

The versioned schemas and fabricated example are in
[`config/classification`](../config/classification/README.md). Atomic pointer
selection/rollback is tested with synthetic bundles; it cannot silently change
the running detector/tracker, and it does not prove a real release rollback.

## Next prerequisites

Supply an approved, independently reviewed dataset and finish P3 model
validation/calibration. The subsequent [durable model storage implementation](DURABLE_ASSESSMENT_STORAGE.md)
adds assessment persistence, replay, ordering, closed-track attachment and read
access. Human review writes and the study UI remain future work. Phase 6 owns representative CPU, accuracy,
counting and explicitly started camera acceptance. None of those gates is
established by an offline synthetic model or an in-memory callback.

See the [implementation and team evidence](LIVE_CLASSIFICATION_IMPLEMENTATION_2026_11_08.md)
and [phase-4 requirements](training-plans/04_LIVE_CLASSIFICATION_INTEGRATION.md).
The [subsequent performance and accuracy audit](SYSTEM_IMPROVEMENTS_2026_11_08.md)
records component benchmarks, regression checks and remaining acceptance gates.
