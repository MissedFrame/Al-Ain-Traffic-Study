# P5 — Database, API, and dashboard implementation plan

Implementation update, 2026-11-08: the model-storage portion is now implemented
and tested: separate taxonomy/history, durable journal/replay, bounded attachment
inbox, current-model projection, read API and the additive local migration.
See [storage operations](../DURABLE_ASSESSMENT_STORAGE.md) and
[actual implementation evidence](../DURABLE_ASSESSMENTS_IMPLEMENTATION_2026_11_08.md).
Human review writes, review UI and representative live acceptance remain future
work. The task table below remains the wider P5 acceptance plan; completion of
model storage does not establish every criterion in that table.

## Contract and non-negotiable invariants

- Preserve `VehicleTrack.observed_label` and its allowed values: `person`,
  `bicycle`, `car`, `motorcycle`, `bus`, and `truck`.
- Preserve the non-null `VehicleTrack.vehicle_class_code` foreign key and all
  existing `vehicle_classes` codes. The existing table has legacy `LV`, `MV`,
  `HV`, and `MOTORCYCLE` codes, plus generic `PERSON`, `BICYCLE`, `CAR`, `BUS`,
  and `TRUCK`; it has no `MC` code. Define `MC` in the new study taxonomy.
  Never change generic observations into study classes.
- Study assessment is separate and versioned: class is nullable and limited to
  `LV`, `MV`, `HV`, `MC`; status is `pending`, `classified`, `unknown`,
  `review_required`, `not_applicable`, or `error`. Person/bicycle are
  `not_applicable`, not `unknown`. Do not treat status values as class codes.
- Human labels/reviews are separate from model predictions and append-only by
  revision. A reviewer correction never erases the original model result.
- Training annotation status is a separate contract from runtime assessment
  status: P1/P2 use `human_label_status` values `draft`, `annotated`,
  `reviewed`, `adjudicated`, `unresolved`, and `not_applicable`. A human
  `unresolved` label is not the same event as a model assessment `unknown` or
  `review_required`.
- No crops, JPEGs, video, or base64 payloads in PostgreSQL or SQLite outbox.
  Assessment evidence may retain bounded metadata and authorized private-file
  references only. Media remains in the separately governed opt-in dataset.
- Assessments may arrive after a track or session has closed. They can attach to
  the same track but never reopen it. A restart creates a new worker session;
  stale events must not bind to a reused numeric source track ID.
- Track records are not volume counts. Count events require separately
  validated movement/counting-line logic and a passage occurrence timestamp.

## Existing application touchpoints

The current track API is cursor-paginated `GET /api/tracks` and returns track
identity, generic `observed_label`, times, confidence, observation count, frame
IDs, last box, and end reason. The React registry panel already presents
generic label separately from an explicitly unassigned study class. The
PostgreSQL writer receives validated frame metadata through a bounded ingress
queue, journals it in a local SQLite WAL outbox, and replays idempotently. P5
adds study-assessment events to that established path; do not put SQL, file
work, or network calls on the frame callback.

## Task backlog

| ID | Task | Depends on | Owner role | Deliverable | Done when |
| --- | --- | --- | --- | --- | --- |
| P5-01 | Define study taxonomy and assessment schema | P1-01, P4-01, P6-01 | Data/backend owner with taxonomy owner | Reviewed schema note and additive Alembic migration for taxonomy version, classifier provenance, current assessment and immutable revisions | Upgrade preserves all existing track/class rows and FK values (verify a pre-migration full-row fingerprint in an isolated populated schema); legacy assessment is null/unclassified; `MC` exists only in the study taxonomy; constraints reject impossible class/status combinations; isolated-schema upgrade/re-upgrade and migration tests pass; no public migration is run as part of this plan |
| P5-02 | Add durable, idempotent assessment events to persistence | P5-01, P4-01 | Persistence/backend owner | Versioned SQLite-outbox event schema plus PostgreSQL application logic | Duplicate event/job delivery produces one revision; event IDs include camera, worker session, track, source frame, taxonomy/model versions and idempotency key; invalid/stale session identity is rejected; do not assume stdout/event arrival order—if track creation is not committed, hold/retry the assessment with bounded age/attempts and surface expiry; end-session does not block a late valid assessment; replay/outage/restart/closed-track tests pass; bounded byte/row health and dropped-event accounting remain visible |
| P5-03 | Define read/write API contracts and safety | P5-01, P5-02, P4-01 | API owner with security reviewer | OpenAPI changes and request/response examples | Existing track response remains backward-compatible and exposes latest assessment separately; list/filter endpoint supports site/camera/session/class/status and bounded cursor pagination; local review write uses existing loopback/origin/JSON guard; optimistic revision/ETag conflict returns 409; validation rejects invalid class, probabilities, version, track/session identity, and stale jobs; logs/responses expose no secrets or image data |
| P5-04 | Build assessment and review UI | P5-03 | Frontend owner | Registry table, uncertainty/review queue and review detail panel | UI distinguishes generic observed label, study class, status, model confidence, evidence count, and human review; shows pending/unknown/review/error counts and persistence backlog; review correction records actor/reason and expected revision; conflict is visible and reloadable; no class counts are labelled as traffic volume; review UI never displays stored crop blobs because none are stored |
| P5-05 | Add effective query and audit behavior | P5-01, P5-03 | Database/API owner | Measured indexes and audit/report query implementation note | List endpoints remain bounded and keyset/cursor paginated; aggregate queries use grouped SQL, not per-track queries; add indexes only after query plans/load measurement; test with legacy rows, null identities and representative synthetic scale; audit can reconstruct model prediction, human correction, taxonomy and model versions |
| P5-06 | Integrate health, shutdown and operational controls | P5-02, P5-03, P4-04, P4-05 | Backend/runtime owner | Health fields and operator procedure | API reports queue/outbox pending rows/bytes/oldest age, drops/errors and classifier backlog separately; shutdown follows bounded cancel/drain contract; classifier failure does not stop detection/tracking; P4 uses one serialized stdout protocol writer/multiplexer for frame/assessment/status envelopes—classifier code never writes JSON directly to the frame stream; bounded nonblocking assessment enqueue and interleaving/Stop tests pass; feature flag defaults off until acceptance; rollback disables classifier writes/compute while leaving generic capture and persistence usable |
| P5-07 | Validate migration, API and UI compatibility | P5-01, P5-02, P5-03, P5-04, P5-05, P5-06, P4-05 | QA/release owner | Automated backend/UI validation report and migration backup/restore evidence | Isolated PostgreSQL tests cover old schema/data, ordering, replay, outage, close, stale job, correction conflict and duplicates; API tests verify guardrails and response compatibility; UI checks cover states and pagination; integrated P4 event handoff is exercised; restore check is performed before any separately authorized production migration; existing six-label contract has no regression |

### Proposed storage shape (review before implementation)

Use versioned taxonomy metadata plus an assessment history tied by FK to the
existing `vehicle_tracks.id`. A current-assessment view or pointer may simplify
the dashboard, but immutable revisions remain the audit record. A revision
should carry:

- Nullable `study_class` (`LV|MV|HV|MC`) and separate assessment `status`.
- `taxonomy_version_id`, classifier `model_version_id`/weight SHA, runtime and
  preprocessing/calibration version; do not store credentials or absolute
  private paths in API-facing fields.
- Bounded per-class probability map with fixed order `[LV, MV, HV, MC]`,
  evidence count and at most a small reviewed set of source-frame references
  and quality/view metadata.
- Reason, source (`model`, `human_review`, or `adjudication`), event/job
  idempotency key, created/completed time, actor/reviewer where relevant, and
  revision number.

The P3/P4 worker event proposal keys a result by camera, worker session UUID,
numeric source track ID, source frame ID, taxonomy version, classifier model
version and job/idempotency ID. Keep the exact event schema in the P4 contract;
P5 must not invent a second identity scheme. Validate fixed probability keys,
finite values, bounds, and status/class coherence before journaling. Store
source frame IDs and dataset provenance only; do not retain raw crops in the
database or outbox. Any file reference must be relative, permission-scoped,
and resolvable only inside the private dataset root.

### API and reporting semantics

`GET /api/tracks` remains the saved-segment view. Add an optional
`study_assessment` object with class, status, confidence/probabilities,
classifier/taxonomy versions, evidence count, revision and update time. Keep
old fields unchanged, including generic label and nullable legacy source IDs.
Add a bounded cursor-paginated assessment/review list with filters for camera,
session, interval, class, status and review reason. A write request must include
the expected current revision (or equivalent `If-Match` version) and an
idempotency token. Writes must use the existing local-only Origin and
`application/json` safety checks; no new remote authentication assumption is
introduced by this local project.

Human review should append a new assessment revision and an audit event. A
reviewed label is not a new classifier result. API consumers must be able to
see the original model result, later review decision, reason and operator
attribution. The current loopback/Origin/JSON guard is a local-client safety
control, not user authentication; a reviewer/actor field is a local operator
assertion, not a cryptographically verified identity. Do not present it as a
multi-user audit identity. A model retry for the same source event is
idempotent, while a new classifier version creates a separately attributable
revision. If verified multi-user attribution becomes a requirement, design it
as a separate authenticated-user feature.

Do not derive traffic totals from the count of `VehicleTrack` or assessment
rows. For future 15-minute/hour/day summaries, aggregate validated passage
events by their crossing/`occurred_at` time in the camera site's
`Asia/Dubai` timezone (store timestamps in UTC). Late classification should
update or regenerate the original crossing-time bucket through an explicit
revisioned aggregation, never bucket by classifier completion time. The
PowerPoint's movement-line logic and count accuracy remain upstream acceptance
gates; P5 only preserves the fields needed by that future work.

### Execution and rollback

P5-01/02 can be designed in parallel with dataset annotation and classifier
worker work once P1-01 and P4-01 are stable. A mocked schema
and API skeleton do not require a completed annotation export. Do not merge the
final training-data interface until P1-01 taxonomy is frozen and P2-05 export
validation is available. P5-04 can proceed against a mocked API contract, but must not imply
that a production class is validated. Rollback is a feature-flagged disable of
assessment compute/event production; keep additive tables and historical
revisions, and do not delete or rewrite generic tracks. Any migration deployment
or service restart is a separate authorized operation.
