# Annotation and quality review implementation

Date: 2026-11-08. Scope: P2 annotation tooling for the draft slide-7 taxonomy,
with the existing CPU-only live application preserved. No approved project
footage has been supplied. Synthetic checks do not provide real source rights,
human labels, model accuracy or study acceptance.

## Implemented workflow

- Separate self-hosted CVAT Community configuration and six generic labels
  with independent LV/MV/HV/MC, human status, taxonomy, physical group,
  visibility, truncation, subtype and ambiguity attributes.
- Bounded native CVAT video XML 1.1 task/project conversion. Projects can
  contain independently bound clips for train, validation and test. Task and
  track references join the P1 source and split ledgers explicitly.
- Human review/adjudication records retain initial, independent and final
  judgments. All tracks require independent review declarations before a
  reviewed index is published. Unresolved and not-applicable cases retain null
  study class. The uniform 100% review gate is a conservative pilot policy.
- A blind-review copy withholds prior study judgments while keeping generic
  labels, geometry and opaque source/group identifiers. Humans must still
  perform independent full-scene review; no script can prove they did it.
- Deterministic keyframe crop recipes preserve source hashes, geometry,
  attributes, groups, splits and review IDs. These are metadata, not images.
  Outside markers and non-keyframes do not become training crops; all supplied
  geometry is still checked. No interpolation or image decoding is performed.
- Quality reports count distinct physical groups and class disagreements.
  The proposed 10% disagreement trigger blocks the generated approval handoff;
  retain originals, revise the guide and independently review a new version
  after recalibration. This is not a model-accuracy threshold.
- Explicit approval publishes a P1-compatible handoff and a companion QA
  summary bound to fresh source/task/review hashes. Dataset freeze includes
  those inputs and refuses changed artifacts. Existing outputs and frozen
  versions are never overwritten.

The [operator guide](ANNOTATION_QA_TOOLS.md) documents actual commands and the
[P2 plan](training-plans/02_ANNOTATION_AND_QA.md) retains the real human pilot
and source requirements. Prepared tools do not complete P2-03 real annotation
or P2-04 actual independent review.

## Performance choices

The implementation keeps CPU metadata processing separate from detection.
Task/track/group dictionaries avoid repeated joins. JSONL is read in bounded
lines instead of duplicating a complete file and a split-line buffer. XML reads
use the already checked file size plus one growth-detection byte, retaining
the 16 MiB input cap, node/depth limits and descriptor mutation checks.

Fresh rights/source checks, deterministic ordering and exclusive publication
remain mandatory. Persistent hash caches, parallel video decoding and worker
pools were not justified by this workload. Frame timestamps are nominal frame
index divided by declared FPS, not decoded presentation timestamps. Use
constant-rate sources with verified frame indexing; partial/sampled/flipped
tasks fail rather than silently producing wrong crop coordinates or timing.

## Acceptance evidence

Evidence is retained privately under `output/vision/annotation-qa/`:

- The combined P1/P2 suite passed 85 tests with zero failures, errors or skips,
  including a regression fixture from the actual installed CVAT export.
  The final total is recorded in `test-summary.json` and `tests-final.log`.
- All 154 deliberately malformed synthetic cases were rejected with zero
  uncaught exceptions (`negative-probe.json`).
- A synthetic native project with 12 independently bound sources exercised
  all four classes in all three splits through review approval and P1 freeze.
  Altering frozen task bindings invalidated the snapshot. No real dataset was
  frozen by these tests.
- Paired runs changed only the XML read strategy in the same engine and used
  identical fixtures. Complete reports, crop rows and provenance hashes
  remained identical. At 100 tracks/200 crop rows, peak Python allocation fell
  from 16,972,747 to 2,753,760 bytes (about 84%). At 1,000 tracks/2,000 rows it
  fell from 18,341,382 to 17,545,120 bytes (about 4.3%). Three-run median CPU
  timings were 55.0 to 53.1 ms and 160.5 to 159.7 ms respectively. These small
  timing differences are not evidence of a material speedup or live FPS gain.
  Memory used a separate `tracemalloc` run and measures Python allocations,
  not process RSS. The tiny fabricated source excludes real-video hash I/O.
- The installed CVAT Community 2.82.0 accepted the six-label project template,
  a generated one-second 320×240 clip, and a synthetic box track. Authenticated
  API export preserved all eight attributes on all ten native box locations.
  This tests backend format round-trip, not human annotation or visual UI work.
- Our converter accepted that exact, unchanged native project XML: ten boxes
  were checked, eight non-keyframes were retained only in the canonical export,
  and the two keyframes produced crop recipes at frames 0 and 9. The generated
  clip's 10 FPS was independently verified from MP4 timing metadata. Index
  validation and a synthetic handoff passed; freeze correctly refused this
  one-class/one-split fixture. Its grants and review names remain explicitly
  fabricated test evidence.
- Targeted CVAT stop/start retained the synthetic project and track. This is
  retention across restart, not a full backup or export-restore validation.
- CVAT imported the engine's exact blind-review XML into a separate synthetic
  task. Track geometry survived, study judgments were reset to null/draft
  sentinels, and the original task's labels remained unchanged. The result is
  in `cvat-pilot/blind-import-result.json`.
- Existing traffic runtime configuration/source hashes were compared with a
  39-file baseline and were unchanged. API/database/relay health remained OK;
  capture and analysis remained stopped, configured for CPU, and the stored
  traffic track count remained 126. The real draft manifest and permission
  ledger remained empty with no dataset lock.

The actual CVAT export also supplies a sanitized regression fixture in
`dataset_tools/tests/fixtures/`; it contains metadata for generated test pixels,
not project footage or permission evidence.

The [local deployment guide](../config/cvat/README.md) records all seven image
digests, installed component versions, top-level license notices, CPU limits,
account location and restart commands. Startup debugging fixed WSL idle
shutdown with a hidden project-owned anchor and supplied the required
Supervisor environment values. No global Windows/WSL configuration was changed.

## Agent debate and decision

The annotation-engine, independent testing and workflow/deployment agents each
reviewed the approach and voted YES; the root integrator also voted YES. This
unanimous decision applies to the tested CPU-only tooling and resource policy.
It does not certify human review, real data readiness, classifier performance
or the entire container dependency tree.

The review produced concrete changes: project export support removed the
single-clip freeze dead end; source/task mappings and concurrent input changes
became hash-bound; fragment counts were replaced with distinct-group QA
denominators; the full-size XML allocation was removed; and a blind-review copy
was added. Independent objections prevented claims of live FPS improvement or
complete object coverage. Fresh hashes and exclusive publication were retained
despite their I/O cost. Parallel workers and persistent hash caches were rejected
for this workload; streaming larger XML remains a future measured change.

## Remaining project work

Approved footage, verified source dimensions/frame indexing, actual full-scene
annotation, guide calibration, independent review, difficult-case adjudication
and representative coverage remain human/data prerequisites. The pilot's
100–200 distinct clear vehicle passages per class remains a collection goal,
not an achieved corpus size. Classifier training and live LV/MV/HV/MC
integration remain later phases.

CVAT has its own database/media/cache volumes, separate from the traffic
application. The annotation deployment does not activate the camera, recording,
live analysis or training. Runtime dependency licenses and exact image
versions are listed with the deployment assets; Community annotation does not
depend on hosted or paid features.
