# P2 — Annotation workflow and quality assurance

Status updated 2026-11-08: annotation/review metadata tooling is implemented;
the operational workflow is in [Annotation and quality review tools](../ANNOTATION_QA_TOOLS.md).
CVAT Community deployment assets use the separate Ubuntu WSL Docker Engine.
Real pilot annotations and independent review still await approved footage.
No camera capture, live analysis or model training is enabled by these tools.
All source media must first pass P1 rights and retention checks.

P2 converts P1-cleared traffic clips into reviewed, versioned track annotations
and a metadata-only crop index for P3. It does not replace live detections,
change tracking, or create traffic counts.

## Tool choice and limits

Use **CVAT Community, self-hosted**, as the default annotation UI. The official
docs describe the Community edition as a free on-premises/self-cloud option;
video track annotation links shapes over frames, native CVAT video XML preserves
tracks and attributes, and the UI includes manual annotation and review modes.
Community code is listed as MIT. CVAT also lists FFmpeg LGPL components, so
container/runtime dependencies still need their own license and notice audit.
Do not depend on CVAT Online, paid annotation services, paid cloud storage,
paid smart annotation, or edition-specific analytics for this plan.

CVAT documents Docker Compose deployment. Before setup, choose and test a
no-subscription local container runtime: Docker Engine on Linux/WSL2 or Podman
are candidates, but compatibility with the pinned CVAT Community Compose stack
must be verified. Do not make Docker Desktop a required dependency for a
commercial deployment; its license has paid-use thresholds. Keep CVAT's database
and media store separate from the traffic application's PostgreSQL/SQLite data.
Do not place training video or crops in the application database.

Label Studio Community is a viable secondary tool, with Apache-2.0 project code
and video rectangle tracking, but this plan prefers CVAT's native video-track
attributes/export and QA workflow. No feature that is cloud- or edition-gated
is assumed. If CVAT deployment is blocked, compare only self-hosted community
features and export fidelity before changing tools.

Sources: [CVAT Community, feature and license overview](https://docs.cvat.ai/docs/getting_started/overview/),
[CVAT video format](https://docs.cvat.ai/docs/dataset_management/formats/format-cvat/),
[CVAT manual QA](https://docs.cvat.ai/docs/qa-analytics/manual-qa/),
[Label Studio editions](https://labelstud.io/guide/label_studio_compare),
[Label Studio video tracking](https://labelstud.io/templates/video_object_detector.html),
[Docker Desktop terms](https://docs.docker.com/subscription-billing/desktop-license/),
[Docker Engine license](https://docs.docker.com/engine/),
[Podman license](https://podman.io/).

The CVAT overview says consensus features exist but does not establish that
every advanced QA/consensus feature is available in the free Community edition.
The required QA process below is manual and does not depend on consensus
automation. Verify exact release features before use.

## Work packages

| ID | Task | Depends on | Owner | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P2-01 | Preflight and run a local CVAT Community pilot | P1-01, P1-02 | CVAT admin | Pinned local setup record, version, dependency/license inventory, test export | A small authorized sample can be loaded, annotated, exported and restored locally with no paid/cloud feature; runtime/license compatibility is documented. |
| P2-02 | Configure the draft taxonomy template and annotator guide | P1-01, P2-01 | Annotation lead | CVAT project labels/attributes + illustrated guide | Clear draft classes and unresolved cases are distinguishable; generic labels, study labels, human label status and people/bikes are separate and survive export. |
| P2-03 | Annotate full-scene pilot clips | P1-04, P2-02 | Trained annotators | CVAT video track annotations and annotation log | Label clear examples without waiting for every taxonomy boundary; target 100–200 distinct clear vehicle groups per class where available; inspect all visible vehicles, not only detector proposals. |
| P2-04 | Independently review, resolve and freeze annotations | P2-03 | Independent reviewer + traffic/domain adjudicator | `annotations/adjudication.jsonl`, disagreement report, reviewed CVAT export | All pilot tracks have human review provenance; disagreements/boundary cases have reasons and are adjudicated or retained with null class and `human_label_status=unresolved`; QA results are recorded. |
| P2-05 | Export and validate track crop metadata | P1-03, P2-04 | Dataset engineer | Native `cvat_video.xml`, `exports/track_crops.jsonl`, export validation report | Track IDs, frame/time, boxes, taxonomy attributes, group and split references round-trip; crop index contains no image blobs or paths outside the private dataset root. |

Indicative code/config effort: P2-01 through P2-02 about 1–3 engineer-days;
P2-05 converter/validator about 1–3 engineer-days, depending on export quirks.
Human annotation and review effort is unmeasured. Label 10 vehicle passages
first and time that pilot; estimate the rest from actual annotator minutes per
distinct vehicle group, plus reviewer/adjudication time. Class diversity and
boundary cases make frame count an unreliable effort estimator.

## Annotation unit and label contract

Annotate in complete, rights-cleared scene clips so false negatives can be
found. Use CVAT video tracks (not disconnected boxes) for each visible road
user. Detector prelabels may accelerate work but are suggestions only; annotators
must inspect the whole scene for missed vehicles and wrong generic labels.
Maintain stable IDs only within the supplied clip/task. Use P1's
`physical_vehicle_group_id` for reviewed track fragments that depict the same
vehicle; do not infer cross-camera identity from model IDs.

For each track, record or preserve:

| Field | Contract |
| --- | --- |
| `observed_label` | Generic detector/annotation label kept separate: person, bicycle, car, motorcycle, bus, or truck. Correct generic labels during annotation where they can be reliably seen. |
| `study_class` | LV, MV, HV, MC, or null; apply the P1 draft taxonomy and update its version when a rule changes. |
| `human_label_status` | draft, annotated, reviewed, adjudicated, unresolved, or not_applicable. This is separate from model assessment status. |
| `visual_subtype` | Optional subtype only when confidently visible; do not make it a required study category. |
| `ambiguity_reason` | Null or a controlled reason: `taxonomy_boundary` (candidate for review_required), `insufficient_visual_evidence` (unknown), unfamiliar body type, occlusion, truncation, blur, conflicting views, or identity/track issue. Keep this reason human-authored and distinct from model assessment status. |
| `visibility` / `truncation` | Clear, partial, occluded, truncated, or unknown values sufficient to filter poor training crops. Keep these as annotation QA metadata, not new study classes. |
| Geometry and source reference | CVAT track ID, keyframe frame index/time, full vehicle bounding box, media asset/clip ID, and P1 source hash reference. |

Label all person/bicycle instances only as necessary to preserve generic
tracking context and assess false positives; mark `not_applicable` for the
study class and exclude them from LV/MV/HV/MC totals. Do not map a `bicycle`
detector result to MC. If a visible scooter is mislabeled as bicycle by the
generic model, record it as a generic-label error and MC-classification coverage
case for the whole pipeline.

For vehicles, cover the complete body including trailer when attached; do not
cut off vehicle edges to fit a classifier crop. Use multiple separated useful
views where possible, but annotate boxes/keyframes for the full passage so
tracking and class consistency can be reviewed. CVAT interpolation may reduce
box clicks; inspect interpolated boxes at turns, occlusion, partial entry/exit,
and abrupt scale changes. Never let interpolation silently assign the study
class to unclear frames.

## Manual QA protocol

1. **Guide calibration:** before the pilot, two annotators independently label
   the same 20 diverse passages. Discuss disagreements and update the P1 guide
   before continuing. Keep the originals and adjudication as a calibration
   record, not training data until resolved.
2. **Track identity and boxes:** reviewer checks all pilot tracks for identity
   continuity and checks at least 10% of keyframes per study class plus every
   visibly difficult transition. Boxes should include the full vehicle. Expand
   the review to the clip if the sample reveals systematic omission or drift.
3. **Class agreement:** independently re-label 20% of distinct vehicle groups
   in each class, with a minimum of 20 groups per class when the pilot contains
   that many. Independently review 100% of boundary, unfamiliar, unknown and
   review-required tracks. The second reviewer must not see the initial study
   class before recording their judgment.
4. **Adjudication:** resolve each disagreement with the P1 rules. If visual
   evidence cannot settle it, keep `study_class=null` and
   `human_label_status=unresolved`. Preserve both raw annotations, final
   decision, reason,
   reviewers, time, taxonomy version and source references in
   `adjudication.jsonl`.
5. **Pilot stop signal:** report per-class and boundary-pair disagreement. If
   more than 10% of independently reviewed tracks disagree in a class or
   boundary pair, pause labeling that case, revise examples/rules, recalibrate,
   and re-review the affected batch. This 10% is a proposed workflow trigger,
   not a model-accuracy target or PowerPoint requirement.
6. **Final test protection:** annotate/review locked test clips without model
   predictions or training feedback. Preserve a hash and reviewer sign-off
   before P3 uses the split. If test labels/rules are changed after seeing model
   results, version the dataset and disclose that the test was no longer blind.

The pilot gate is sufficient human consistency to form training labels, not
evidence of system accuracy. If a boundary remains inconsistent after guide
revision, retain an unresolved human annotation for that case. Do not prevent
clear cases in other categories from proceeding to the pilot. Request a
clarified study rule before using unresolved examples as hard training labels.

## Export, conversion and QA contracts

The canonical annotation is the native CVAT video export because it preserves
track IDs, keyframes and attributes. A training crop builder may derive private
frames/crops from reviewed source videos, but it must not replace the canonical
export. Ultralytics YOLO detection export does not carry the complete human
attribute/adjudication record; when a detector experiment needs YOLO labels,
emit a separate format and preserve the same human metadata in the sidecar.

`exports/track_crops.jsonl` is an index/recipe, not a copy of pixels. Each row
must include:

```json
{
  "dataset_version": "alain-study-v1-pilot",
  "taxonomy_version": "alain-lvmvhv-mc-v1-draft",
  "media_asset_id": "opaque-uuid",
  "media_sha256": "hex-digest",
  "source_permission_id": "opaque-ledger-id",
  "site_id": "opaque-site-id",
  "capture_session_id": "opaque-session-id",
  "clip_id": "opaque-clip-id",
  "physical_vehicle_group_id": "opaque-group-id",
  "cvat_task_id": "opaque-task-id",
  "cvat_track_id": "track-12",
  "frame_id": 140,
  "timestamp_ms": 5600,
  "bbox_xyxy_pixels": [120, 85, 360, 240],
  "observed_label": "truck",
  "study_class": "HV",
  "human_label_status": "adjudicated",
  "visual_subtype": "tanker",
  "visibility": "clear",
  "truncation": "none",
  "ambiguity_reason": null,
  "split": "train",
  "review_record_id": "opaque-review-id"
}
```

The real input media remains under the authorized private dataset root; derived
crops are not checked into Git and their paths must be root-relative. The
converter must preserve unknown/review records for QA while excluding them
from hard-class training. Do not silently drop them or replace null with LV/MV/HV/MC.
Never include annotated JPEGs/overlays; the P3 cropper must read original frames.

Required export checks: every crop row points to an existing hashed source;
coordinates are finite, ordered, within image bounds and large enough for the
annotated vehicle; track/frame/timestamp links resolve; group/split and
taxonomy-version fields match P1; all human labels have valid states; duplicate
frame/group leakage is absent; unknown/review examples are retained only as
review records; people/bikes are not given a study class; all attributes survive
native CVAT XML export and conversion sidecar.

Implemented local command interfaces (use the isolated pinned Python documented
in the operator guide):

```powershell
python scripts/check_cvat_export.py --root data/training/<dataset_version> --require-reviewed --json
python scripts/build_track_crop_index.py --root data/training/<dataset_version> --reviewed-only --write-index
python scripts/validate_track_crop_index.py --root data/training/<dataset_version> --verify-bounds --verify-attributes --verify-splits
```

P2-05 is complete only if the report records counts for source clips, vehicle
groups, tracks, keyframes/crop candidates, each reviewed class, unknown/review,
not-applicable, per-class review sample, disagreement and adjudication. It must
show that no media content was stored in the app database or public repository.
P1-05 then freezes these exact output hashes as the first training dataset.
