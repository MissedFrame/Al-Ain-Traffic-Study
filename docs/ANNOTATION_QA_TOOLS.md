# Annotation and quality review tools

This is the local P2 workflow for the slide-7 draft LV/MV/HV/MC taxonomy.
It prepares CVAT label configuration, checks native annotations, joins human
review metadata and produces a metadata-only crop recipe for later training.
It does not train a model or change the live camera, detector, tracker or
application database. Source footage and human approvals are still required.

## Annotation configuration

Use the self-hosted **CVAT Community** UI and the project's pinned deployment
assets. The label template is
[`config/annotation/cvat_project_labels.json`](../config/annotation/cvat_project_labels.json).
It is the `labels` array for a project-create REST request, not an entire API
request. A UI raw-label editor may also accept the array; verify this in the
pinned release during the first local pilot. No paid service, hosted labeling,
GPU inference, or automatic labeling function is required.

The local CVAT 2.82.0 pilot is installed at http://localhost:8080 using the
existing Ubuntu WSL distribution and open-source Docker Engine. A real API
smoke test on a generated synthetic clip preserved all eight attributes in a
native project export, and stop/start retained its annotation data. See the
[deployment record](../config/cvat/README.md) for start/stop, private local login
location, image digests, licenses and the precise limits of this synthetic test.
The engine-generated blind XML was also imported into a separate CVAT task;
geometry survived and previous study judgments were reset, while the original
synthetic annotation remained unchanged.

The six labels remain `person`, `bicycle`, `car`, `motorcycle`, `bus`, and
`truck`. Each box track carries eight attributes: `study_class`,
`human_label_status`, `taxonomy_version`, `physical_vehicle_group_id`,
`visual_subtype`, `ambiguity_reason`, `visibility`, and `truncation`.
CVAT text/select values use the literal string `none` for absent study class,
subtype and ambiguity reason; conversion emits JSON null for these fields.
`truncation=none` means no truncation and remains a string.

The template starts at `study_class=none` and `human_label_status=draft`.
Neither field is filled from detector output. Replace the physical-group
placeholder with a real P1 group, and preserve the taxonomy version. The generic
label is the CVAT track label; the independent human study class stays separate.
Use the [draft taxonomy guide](taxonomy/AL_AIN_DRAFT_GUIDE.md) for clear examples.
The PowerPoint gives no numeric mass, axle, seating or length boundaries.

The converter deliberately supports one final study decision per track. If
one part of a passage is clear and another remains unresolved, create separate
track fragments, put them in the **same P1 physical group and split**, and
review the unclear fragment with null class. Do not extend a hard class through
an unclear view. Visibility and truncation may vary between frames. The converter
does not invent intermediate boxes or expand interpolation into all video frames;
only explicit visible keyframes become crop candidates, after all supplied
geometry and attributes have been checked.

## Human review procedure

1. Run P1 source-rights, integrity and split validation before loading source
   clips into CVAT. Use original private source frames, without detection
   overlays. Work in full scenes so missed vehicles can be found.
2. Calibrate the guide with two independent annotators on 20 diverse passages.
   Keep original decisions, disagreements and subsequent rule revisions.
3. Annotate complete vehicle bodies and track identity through each passage.
   Inspect interpolation around entry/exit, turns, occlusion and scale changes.
   Include the attached trailer in the vehicle box under the current draft
   passage convention; unusual or detached combinations remain review cases.
4. Have an independent reviewer inspect identity and the full scene. Inspect
   at least 10% of keyframes per study class and all difficult transitions.
   The P2 plan requires independent blind class relabeling of 20% of distinct
   groups per class, minimum 20 when available, plus all difficult/unclear
   cases. The initial metadata gate uses a stronger uniform rule: every track
   needs an independent review record before publishing a reviewed crop index.
5. Record the independent judgment before revealing the original class.
   A `blind_review=true` checkbox is an assertion by the human operator; the
   CLI cannot prove that the reviewer was blind or that two names are two people.
   Keep raw independent judgments in the project's private review record.
6. Resolve disagreements through a domain adjudicator and a written reason.
   If evidence is insufficient, retain `final_study_class=null` and
   `final_status=unresolved`. Keep people and actual bicycles at null with
   `not_applicable`. A clearly identified scooter that the generic label calls
   `bicycle` can be human-classified MC only with a documented
   `generic_label_mismatch`; no automatic mapping is used.
7. Update native XML attributes to the final reviewed decision, preserve both
   initial and independent classes in `annotations/adjudication.jsonl`, then
   rebuild and validate the crop index. A disagreement resolved to a hard class
   requires adjudicator identity and time; distinct reviewer/annotator labels,
   timestamps and cross-file matches are checked structurally.
8. Read the QA report before approving export. A disagreement rate above 10%
   in a class or boundary pair is the draft workflow's stop-and-recalibrate
   trigger. It is a human annotation consistency signal, not a model accuracy
   target from the presentation. A clean metadata report cannot establish that
   every visible road user was annotated or the full vehicle is inside each box.

For each track, the adjudication ledger records dataset/taxonomy/task/track IDs,
review ID, original and independent study classes, final class/status,
annotator/reviewer labels, review timestamp, decision reason and explicit
blind/box/full-scene/identity checks. Optional adjudication provenance is
required when resolving disagreements. See the
[row schema](../config/annotation_schemas/adjudication.schema.json) and
[deliberately unfinished example](../config/annotation/adjudication.example.jsonl).
Do not copy example records as approvals.

## Local command sequence

Run from `C:\Al Ain Traffic Data Collection` using the existing isolated,
pinned CPython. These metadata commands need no third-party Python package.

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$datasetRoot = 'data/training/replace-with-your-dataset-version'
& $python -I -S scripts/validate_training_manifest.py --root $datasetRoot --json
& $python -I -S scripts/check_cvat_export.py --root $datasetRoot --json
& $python -I -S scripts/prepare_annotation_review.py --root $datasetRoot --write-review-pack --json
& $python -I -S scripts/check_cvat_export.py --root $datasetRoot --require-reviewed --json
& $python -I -S scripts/build_track_crop_index.py --root $datasetRoot --reviewed-only --json
& $python -I -S scripts/build_track_crop_index.py --root $datasetRoot --reviewed-only --write-index --json
& $python -I -S scripts/validate_track_crop_index.py --root $datasetRoot --verify-bounds --verify-attributes --verify-splits --json
& $python -I -S scripts/review_annotation_quality.py --root $datasetRoot --json
```

The first crop build is a read-only preview. Explicit `--write-index` publishes
`exports/track_crops.jsonl`; existing artifacts are not silently replaced.
The index retains unresolved/non-applicable review rows with null study class;
“reviewed only” means human review provenance is required, not that null classes
are discarded. It contains source hashes, group/split references, task/track IDs,
frame indices, timestamps, geometry, human label attributes and review IDs.
It contains no image bytes and does not write source video into PostgreSQL.

After actual human review, an operator can create the P1 export handoff:

```powershell
& $python -I -S scripts/approve_annotation_export.py --root $datasetRoot --reviewed-by 'ACTUAL REVIEWER LABEL' --reviewed-at 'ACTUAL ISO-8601 TIMESTAMP WITH TIMEZONE' --confirm-human-review --json
& $python -I -S scripts/validate_training_manifest.py --root $datasetRoot --require-reviewed --json
& $python -I -S scripts/freeze_training_dataset.py --root $datasetRoot --json
```

The approval command is an explicit human attestation after machine checks; it
does not manufacture an independent review or determine legal rights. Use an
actual past/current time and the actual reviewer. Publication is exclusive,
and a frozen dataset must not be edited. P1 still requires reviewed examples
of all four study classes in train, validation and test, source/split integrity,
declared rights and hash-bound artifacts. This nonzero coverage minimum does
not establish representative data or expected model performance.

## Supported native export and limits

Use native CVAT **video** XML 1.1 with axis-aligned box tracks. Image-format
exports, polygons, rotated boxes, sampled frame filters and reindexed partial
tasks are outside the initial conversion contract. Keep full clips starting at
frame zero and frame step one; source dimensions must match the P1 manifest.
Task bindings explicitly map CVAT's numeric export IDs to the P1 task and media
asset. Merely matching a filename never selects a source. See
[`task_binding.schema.json`](../config/annotation_schemas/task_binding.schema.json).
Both a single task export and a native project export with multiple bound tasks
are supported. Use a project export to collect separate clips/sessions across
train, validation and test without putting a single clip in multiple splits.
CVAT's optional subset text is not used to override the P1 split assignment.

The validator checks finite ordered in-bounds coordinates, frame/timestamp
links, known attributes and taxonomy values, review decision consistency,
source hashes and permission metadata, group/split references, duplicate rows
and identity leakage known to the manifest. Unsupported or malformed inputs
fail with a report. No XML external entities, network resolution or image
decoding is needed for metadata checks. Bounds are checked against declared P1
source dimensions; checking that those dimensions and boxes describe the real
video content still belongs to the source inspection and human pilot.

The actual dataset remains empty until approved footage is supplied. Synthetic
unit-test inputs exercise converter and QA mechanics; they provide no source
rights, human annotation evidence, class accuracy or live FPS. Installed CVAT
export fidelity was checked separately using the generated local clip.

Verification on 2026-11-08 passed **85 P1/P2 tests**, including a sanitized
fixture from the real installed CVAT native project export. Separate installed
service tests checked native eight-attribute export fidelity, blind-copy import
with preserved geometry, and stop/start retention. The three specialist agents
and primary agent agreed on bounded sequential CPU validation, indexed joins,
streamed JSONL and reads sized to actual bounded XML inputs. Paired synthetic
benchmarks preserved full report and provenance equality; peak Python allocation
fell about 84% for 100 tracks and 4.3% for 1,000 tracks. Timing gains were small.
These are annotation-tool memory measurements and do not predict live FPS.

## Official format evidence

Checked 2026-11-08 using the read-docs skill and Firecrawl plugin:

- [CVAT native format](https://docs.cvat.ai/docs/dataset_management/formats/format-cvat/)
  documents video track IDs, box keyframes, outside/occluded flags, original frame
  size and attributes. Immutable attributes can be repeated at each location.
- [CVAT Label model](https://docs.cvat.ai/docs/api_sdk/sdk/reference/models/label/)
  documents label names, colors, attributes and REST `rectangle` shape type.
- [CVAT AttributeRequest model](https://docs.cvat.ai/docs/api_sdk/sdk/reference/models/attribute-request/)
  documents mutable flag, input type, possible values and default text value.
- The pinned [native exporter](https://github.com/cvat-ai/cvat/blob/v2.82.0/cvat/apps/dataset_manager/formats/cvat.py)
  and [task/project metadata implementation](https://github.com/cvat-ai/cvat/blob/v2.82.0/cvat/apps/dataset_manager/bindings.py)
  establish project task metadata and each track's `task_id`. The synthetic
  round-trip confirmed those fields in the installed release.

The project template and converter intentionally implement a bounded subset.
Verify real import/export round-trip behavior in the pinned self-hosted pilot
before uploading project footage. Advanced commercial/hosted QA features are
not part of this workflow.
