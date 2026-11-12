# P1 — Dataset rights, taxonomy, and split plan

Status: executable plan only. No footage is being recorded or copied; no camera,
training job, environment, database, or application was changed for this document.

Implementation update, 2026-11-08: the [P1 tooling and tests](../DATASET_TAXONOMY_IMPLEMENTATION_2026_11_08.md)
are available. Source collection and a reviewed real dataset remain pending;
the current private corpus is empty and is not ready for training.

This plan supplies the draft taxonomy and a rights-audited, split-safe input
dataset for P2 annotation and P3/P4 model work. It does not turn presentation
examples or detector predictions into ground truth.

## Slide 7 taxonomy contract

The agreed slide 7 draft lists:

| Code | Slide examples | Operational interpretation |
| --- | --- | --- |
| LV | Passenger cars, sedans, SUVs, small pickups | Assign only when the visible body type fits the approved examples. |
| MV | Vans, minibuses, small delivery vehicles | Boundary between passenger/cargo vans, minibuses, delivery vehicles and trucks needs illustrated decisions. |
| HV | Trucks, trailers, tankers, large buses | Boundary between small delivery/box trucks and heavy trucks, and between minibuses and large buses, needs illustrated decisions. |
| MC | Motorbikes, scooters | Separate study class. Resolve an ambiguous small motorized two-wheeler through review. |

The presentation provides no GVW, axle, length, seating, or numerical size
threshold. Do not invent one, infer class from pixel size or location in the
image, or map a generic model label directly to a study class. Record a genuine
taxonomy boundary separately from insufficient visual evidence; the later model
integration plan owns the exact inference-status field contract. People and
bicycles remain in the existing generic detection/tracking records, are
`not_applicable` to this study taxonomy, and are excluded from LV/MV/HV/MC
totals.

Before full labeling, the traffic/domain owner and annotation lead should record
clear initial examples and an open-decision list for large pickups, vans, small
delivery trucks, minibuses/large buses, trailers and unfamiliar vehicles. This
does not block labeling clear examples from any class. A tractor and attached
trailer count as one passage in the draft study policy; detached trailers and
unusual combinations need a recorded adjudication. If an example cannot be
consistently assigned from the camera view, preserve it as unknown/review rather
than force a class.

`study_class` and `observed_label` are independent. Keep the current generic
observed label (`person`, `bicycle`, `car`, `motorcycle`, `bus`, `truck`) intact.
For annotation/model artifacts use:

| Field | Allowed values / meaning |
| --- | --- |
| `taxonomy_version` | Immutable ID, initially `alain-lvmvhv-mc-v1-draft`; changing a rule creates a new version. The pilot may use this draft version while open cases remain flagged. |
| `observed_label` | Generic detector label, retained separately. |
| `study_class` | `LV`, `MV`, `HV`, `MC`, or null. Null for non-applicable, unknown, or not yet adjudicated. |
| `human_label_status` | `draft`, `annotated`, `reviewed`, `adjudicated`, `unresolved`, or `not_applicable`; this records human annotation state. |
| `visual_subtype` | Optional, when visible and agreed: sedan, SUV, pickup, van, minibus, delivery vehicle, truck, trailer, tanker, bus, motorbike, scooter, other vehicle. Not a required study output. |
| `ambiguity_reason` | Null or a documented reason such as unclear size/type boundary, unfamiliar body type, occlusion, truncation, blur, insufficient view, or identity conflict. |

`unknown`, `review_required`, `pending` and `not_applicable` are workflow values,
not fifth/sixth/seventh study classes; use them only in their respective fields.
For human data, an unresolved example has null `study_class`,
`human_label_status=unresolved`, and an ambiguity reason. An unreviewed record
is not an unknown label. Inference status uses its separate model-output field;
it must never overwrite human annotation provenance. P1/P2 do not prescribe the
model-status enum.

## Work packages

| ID | Task | Depends on | Owner | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P1-01 | Write draft taxonomy guide and open-decision list | none | Traffic/domain owner + dataset steward | Versioned draft taxonomy YAML and decision log | Clear examples for all four classes can be labeled; unclear examples and missing boundaries are explicitly listed and get no invented numerical threshold. |
| P1-02 | Clear source rights and collection scope | none | Data steward + project owner | Private source-rights ledger referenced by stable IDs | Every candidate source has written evidence of permitted training, validation/evaluation use, retention, and any redistribution limits; unresolved sources are excluded. |
| P1-03 | Define dataset manifest, grouping and split contract | P1-01, P1-02 | Dataset engineer + steward | Manifest/split schema and validator specification | Media hashes, permission IDs, site/session/clip, vehicle-group and split are complete; no known group/fragment crosses splits. |
| P1-04 | Build authorized pilot inventory and collect the pilot set | P1-01, P1-02, P1-03 | Data steward + collection owner | Private 100–200 distinct clear passage examples per class where available, plus unresolved-case and gap report | Clear examples are labeled without waiting for every boundary question; coverage is counted by distinct vehicle group, not frames; source scope/retention is recorded; collection is separately authorized and not silently enabled by this task. |
| P1-05 | Lock one reviewed dataset version for training | P1-02, P1-03, P1-04, P2-05 | Dataset steward + QA lead | `dataset_version`, manifests, split hash, export hashes and release note | Rights, taxonomy, annotation-review state and split checks pass; test split is frozen before model selection. |

Effort estimates: documentation/schema/validator work is roughly 2–4 engineer
days for P1-01 through P1-03 and P1-05, assuming no application integration.
P1-04 capture and labeling effort is intentionally unestimated until P2-03
times a 10-vehicle pilot; vehicle diversity, visibility, and rights clearance
dominate. These are planning ranges, not commitments.

## Dataset and manifest contract

The future private dataset root is `data/training/<dataset_version>/`. It must
be explicitly ignored by Git before any media is placed there; the current
`.gitignore` does not yet ignore this path. This plan does not modify that file.
No source video, crop, frame, plate, face, or permission document belongs in
PostgreSQL or the public source repository. The app's existing no-recording
behavior remains unchanged. Collected research media requires a separate
opt-in collection/retention decision and private storage.

Required artifacts:

```text
data/training/<dataset_version>/
  manifest.jsonl                  # one record per authorized source asset
  split_manifest.jsonl            # one immutable assignment per vehicle group
  annotations/cvat_video.xml      # full-fidelity CVAT native export
  annotations/adjudication.jsonl # review/corrections and reasons
  exports/track_crops.jsonl       # metadata index only; crops remain private files
  dataset_manifest.json           # aggregate hashes, counts, versions, provenance IDs
```

Minimum `manifest.jsonl` fields:

```json
{
  "schema_version": 1,
  "dataset_version": "alain-study-v1-pilot",
  "media_asset_id": "opaque-uuid",
  "relative_path": "media/<opaque-id>.mp4",
  "sha256": "hex-digest",
  "source_kind": "project_recorded|licensed_file|other_cleared_source",
  "source_permission_id": "opaque-ledger-id",
  "permitted_purposes": ["annotation", "training", "validation", "evaluation"],
  "site_id": "opaque-site-id",
  "camera_id": "opaque-camera-id",
  "capture_session_id": "opaque-session-id",
  "clip_id": "opaque-clip-id",
  "captured_at_utc": "ISO-8601-or-null",
  "width": 1280,
  "height": 720,
  "fps": 30.0,
  "retention_review_at": "ISO-date-or-null"
}
```

`source_permission_id` points to a private rights ledger; it is not itself proof
of permission. Record owner/source, the exact terms or signed authorization,
who approved use, permitted activities, retention deadline, and whether public
redistribution is allowed. Never infer training permission from a public URL,
presentation, YouTube video, or a software license.

Minimum `split_manifest.jsonl` fields:

```json
{
  "dataset_version": "alain-study-v1-pilot",
  "physical_vehicle_group_id": "opaque-group-id",
  "site_id": "opaque-site-id",
  "capture_session_id": "opaque-session-id",
  "clip_id": "opaque-clip-id",
  "cvat_task_id": "opaque-task-id",
  "cvat_track_ids": ["track-12", "track-34"],
  "split": "train|validation|test",
  "grouping_basis": "same_vehicle_reviewed|same_clip_conservative",
  "taxonomy_version": "alain-lvmvhv-mc-v1-draft"
}
```

Never use license plate, registration, VIN, face, or other direct identity data
to form a group ID. Link fragments/repeated views to one opaque group only when
a human can support the link; where uncertain, conservatively keep the complete
clip/session in one split. The same vehicle group, clip, and all known track
fragments must remain in a single split. With one site, reserve whole capture
sessions/dates for validation and test. Keep a locked test set hidden from model
selection. If there are not enough independent sessions or groups, report that
constraint instead of claiming an independent test.

## Source-rights decisions

Prefer footage collected for this project with explicit permission for
annotation, model training, validation, evaluation, and the intended retention.
If eventual public release or commercial deployment is in scope, obtain rights
that address those purposes before collecting or using data. Dataset software
license, dataset-image license, checkpoint license, and applicable collection,
retention, privacy and source-permission conditions are separate provenance
questions; confirm applicable requirements for the actual collection context.

Known candidates are not default training inputs:

| Candidate | Verified information | Plan decision |
| --- | --- | --- |
| MIO-TCD | Official page describes 786,702 traffic images and lists CC BY-NC-SA 4.0; the categories only partly map to the slide. | Exclude from weights intended for a future commercial product unless separate written permission clears the use. |
| BDD100K | Official project license separates BSD-3-Clause toolkit code from data/labels; the data grant is educational/research/not-for-profit with limited commercial rights to BDD/BAIR members and affiliates. | Do not use BDD100K data for a commercial-product checkpoint without separate rights. |
| UA-DETRAC | Official project page describes traffic video, tracks, and vehicle attributes, but no dataset license/terms were located there. | Rights unresolved; do not classify it as open/permissive or train on it until terms are confirmed. |
| YouTube or other public web videos | A visible/playable URL does not grant model-training, derivative, retention, or redistribution rights. | Exclude unless the rights holder provides applicable permission. |

Sources: [MIO-TCD terms and labels](https://tcd.miovision.com/challenge/dataset.html),
[BDD100K data license](https://github.com/bdd100k/bdd100k/blob/master/doc/source/license.rst),
[UA-DETRAC project page](https://sites.google.com/view/daweidu/projects/ua-detrac).
These are source checks, not a legal opinion.

## Split, coverage and release gates

The pilot target is 100–200 distinct vehicle groups per class (400–800 total),
not frames. Count each vehicle group once, even if multiple track fragments or
many adjacent frames exist. Ensure each group has varied, useful views; report
class/subtype, distance/scale, orientation, lighting, occlusion, truncation,
camera/session, and ambiguity coverage. The pilot tests whether the rules and
workflow are usable; it does not establish deployment accuracy.

Before training:

1. Reject any asset without a source permission ID and approved purpose.
2. Verify every file hash, frame/media reference, taxonomy version and label
   status; no hard-class training label may be `draft`, `unresolved`, or
   `not_applicable`. Preserve unresolved examples in QA and coverage reports.
3. Check duplicate hashes and near-duplicate clips; report all matches and keep
   related groups in the same split.
4. Verify all known fragments/repeat vehicles are grouped and no group/clip
   appears in more than one split.
5. Freeze `split_manifest.jsonl` and its hash before P3 training; changing it
   creates a new dataset version and resets the locked-test status.
6. Report people/bicycle generic records separately; never include them in study
   totals. Full-scene annotation can use them to measure distractors and class
   confusion without turning them into traffic-study categories.

Planned validator interfaces (not implemented or executed by this plan):

```powershell
python scripts/validate_training_manifest.py --root data/training/<dataset_version> --check-rights --check-hashes
python scripts/audit_training_splits.py --root data/training/<dataset_version> --no-cross-group --no-cross-clip
```

P1-05 is the boundary artifact for downstream work: P3-01 must consume its
rights/provenance references; P3-02 and P3-03 must verify its split and manifest
hashes before preparing crops or training. No downstream model may silently
change taxonomy or split membership.
