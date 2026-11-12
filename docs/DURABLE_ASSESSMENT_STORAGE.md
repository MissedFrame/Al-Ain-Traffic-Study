# Durable model assessment storage

The CPU classifier can now send bounded model-assessment metadata through the
existing track persistence writer into PostgreSQL. Generic labels and saved
track lifecycle fields remain separate. This implements model storage and read
access; human review writes, review UI and validated traffic counts remain
future work. Classification stays disabled until an approved real bundle exists.

## How the parts connect

Think of SQLite as a dispatch ledger and PostgreSQL as the permanent archive.
The illustration explains responsibilities; the actual acknowledgement boundaries
below determine what has survived a process failure.

```mermaid
flowchart LR
  A[CPU classifier assessment] --> B[Supervisor: verify session and bundle]
  B --> C[Bounded volatile handoff]
  C --> D[TrackWriter ingress]
  D --> E[SQLite journal commit]
  E --> F[PostgreSQL immutable history]
  F --> G[Exact track attachment]
  G --> H[Latest model result and read API]
```

For example, a car in camera A/session S has source track 7:

1. Explicit Start pins a registered camera and detector. A verified worker-ready
   message registers the approved bundle's classifier, taxonomy and provenance
   for that camera/session. No metadata registration starts capture.
2. Assessment revision 10 arrives for that exact context. The supervisor checks
   the originating process and session, then hands it to a bounded retry queue.
3. `TrackWriter` validates the unchanged P4 assessment contract and puts it in
   memory. This receipt is **volatile**. Only a successful SQLite transaction
   makes the journaled event recoverable on process restart.
4. The writer replays journaled events into PostgreSQL. It removes the SQLite
   row only after the PostgreSQL transaction commits. If it crashes between
   those two operations, replay compares the event ID and canonical payload;
   the identical event does not create another history revision.
5. If track 7 has not been saved yet, PostgreSQL retains the event in a bounded
   attachment inbox. Generic frames can continue, create the real track and
   allow the event to attach. No placeholder track is fabricated.
6. Revision 1 arriving later remains in immutable history. Revision 10 remains
   current. The producer counter is session-wide, so revisions for one track
   need not be consecutive. Closed tracks can receive valid assessments without
   reopening. Session S+1/source track 7 is a different identity.

Different content for an existing event ID is a conflict, not a duplicate.
Invalid/conflicting events are quarantined with a hash and reason rather than
silently blocking generic frame replay. Raw crops, JPEGs, video and private file
paths are rejected by the exact assessment contract.

## PostgreSQL responsibilities

- `study_classes` and `study_taxonomies`: separate LV/MV/HV/MC taxonomy metadata;
  generic `vehicle_classes` and `VehicleTrack.observed_label` are unchanged.
- `assessment_contexts`: immutable camera/session/detector/bundle/version and
  provenance binding. Switching the bundle requires a new worker session.
- `study_assessments`: immutable event payload, source revision and content hash.
- `assessment_deliveries`: pending, attached or expired linkage state. Attachment
  must match camera/session/source track and detector identity exactly.
- `current_study_assessments`: the highest received producer revision for a track.
- `assessment_quarantine`: hash/reason records for conflicts and invalid events;
  original valid prediction history is retained.

PostgreSQL constraints and triggers enforce immutable history, class/status
coherence, exact attachment and increasing current revision. A human review is
not implemented as an overwrite of these predictions.

## Read API and health

`GET /api/tracks` retains its existing fields and cursor behavior and adds a
nullable `study_assessment`. One additional bulk query fetches the page's current
model results. `GET /api/tracks/{track_id}/assessments?limit=25` returns attached
immutable model history, newest producer revision first. Use the returned
`next_before_revision` as `before_revision` for the next page. Limits are 1–100.
These endpoints do not activate the camera or classifier.

System persistence health distinguishes `queue_accepted_volatile`,
`sqlite_journaled`, `postgres_persisted`, deferred/attached/expired/quarantined
events, bytes and drop counts. Queue/journal fields are **current pending counts**,
not cumulative acknowledgements. Database statistics are refreshed after
successful connected replay; unavailable initial statistics are not a verified
zero. The handoff's `durable=false` correctly describes its own in-memory queue.

The attachment inbox admits at most 10,000 pending rows/64 MiB. Pending events
have a 3,600 connected-attempt/active-second budget; database outage time does
not consume the whole wall-clock gap. Capacity/expiry is explicit and does not
erase immutable history. The existing SQLite payload-byte/row bounds still
apply; they are not a cap on physical database/journal disk allocation.

The bundled SQLite is 3.50.4. The writer selects rollback journaling (`DELETE`)
with `synchronous=FULL` on this version, avoiding the documented affected WAL
range; fixed runtimes can use WAL. See [SQLite's official WAL documentation](https://sqlite.org/wal.html).
Throughput impact and physical power-loss behavior have not been measured.

## Verification and local migration

Run from `C:\Al Ain Traffic Data Collection` using the existing environment:

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S scripts/run-python.py --venv backend/.venv -- scripts/test_postgres.py
```

The runner injects the configured loopback URL in-process without displaying
credentials. PostgreSQL tests use disposable schemas. The migration test runs
the actual old Alembic revision, seeds legacy rows, upgrades, re-upgrades and
compares full-row fingerprints; `Base.metadata.create_all()` alone is not
migration evidence.

With the API stopped, `scripts/prepare_assessment_storage.py --verify-only`
creates a private backup, restores it into a unique disposable database,
upgrades that copy twice and compares all original table fingerprints. Its
`--apply` action performs the same checks before applying the reviewed additive
revision to this project's loopback database. It never resets the application
database. Credentials stay out of command arguments and evidence. The script
requires the existing project-local PostgreSQL administrator credential only
to create and remove its own disposable restore database; it changes no roles.
Application migration is explicit, never an API-startup side effect.

Operational rollback disables classification/new submissions while retaining
the journal, history and replay. Do not delete the SQLite outbox or downgrade
away assessment tables to disable classification. Stop drains already emitted
metadata for a bounded interval. Forced native worker termination cannot promise
results for image jobs that never emitted an assessment. Memory-only events
can still be lost on a crash; journaled events are the durable replay boundary.

The [implementation and verification report](DURABLE_ASSESSMENTS_IMPLEMENTATION_2026_11_08.md)
records actual test counts, final hashes, local migration status and remaining
limits. Synthetic assessments exercise storage, not real LV/MV/HV accuracy.
