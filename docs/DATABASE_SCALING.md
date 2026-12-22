# Database scaling and recording storage

## Upgrade an existing site

1. Finish recording and reporting and stop dashboard tasks. Check the durable queue and any unresolved sessions. Keep the original checkout and matching toolchain.
2. Run **Back Up Local Study (dashboard stopped)** in VS Code. Verify the backup and rehearse an isolated restore using the [recovery guide](recovery/database-backups.md). The local snapshot contains credentials and footage. Keep it private.
3. Follow the existing [installation and upgrade instructions](../README.md) for the live database and run **Set Up Local Review Studio** for its separate database. Keep application writers stopped until both show schema revision `2c1e94f06d83`. Each database has its own transaction. If one fails, investigate and complete that upgrade before resuming writes.
4. Verify the two valid indexes and a known saved study on each applicable database. Start a short test session, check the journal drains and compare review counts with its export. Verify an older recording still opens.
5. If an index rollback is needed, stop writers, take a new verified backup and use Alembic with the previously verified database connection to downgrade just that revision to `1b0d83ef5c72`. The migration recreates the previous session and last-seen index. Keep a reader capable of opening compressed worker logs. An older application cannot read the new format.

The following read-only query should return both indexes as valid after migration.

```sql
SELECT c.relname, i.indisvalid
FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relname IN ('ix_track_session', 'ix_track_open_session_source');
```

## What changes for operators

- The registry shares observed-label totals across viewers for up to five seconds per API process. Camera readiness and queue warnings are read on every poll. Deep pages compare the timestamp and track UUID as one ordered pair.
- The queue warns at 80% of usable bytes or rows, or at 15 minutes of projected capacity remaining. A separate warning appears below 2 GiB of free disk. The estimate uses up to 61 seconds of recent net backlog growth, with at least five seconds of samples. A draining queue has no finite saturation estimate. Disk failures and the volatile ingress queue can interrupt work earlier.
- If an alert appears, check the database, stop starting new recordings and confirm that the backlog is draining. Never remove an outbox, WAL file or incomplete session to clear a warning. A missing classifier close receipt still blocks a verified export.
- Run **Review Study Storage and Retention (read only)** in VS Code. Default thresholds flag items for review, with protections for holds, references and recent backups. No item is deleted automatically. To configure scheduling or off-site credentials, see the [backup options](recovery/database-backups.md).
- Backups require a stopped, clean installation. Continuous point-in-time recovery, a second site and an approved loss or recovery objective require separate operational setup.

## Changes for maintainers

The writer keeps frame order and stores all genuine crossings. Passage state and time-bucket totals are accumulated only within the current PostgreSQL transaction. A rollback discards the batch. A close discards active state after preserving coverage. PostgreSQL commit precedes local acknowledgment. Telemetry reads are paced and use a separate transaction after acknowledgment. A failed health sample is recorded in the assessment status. It cannot roll back accepted work. Reopening an outbox scans pending payloads incrementally.

The open-track index excludes closed history. A narrow index supports historical session queries. The registry still reads all labels on cache refresh. Long-term deployments should track refresh latency, query plans, dead tuples, WAL bytes per thousand frames, free disk, archive success and oldest queue age.

Run and import catalogs are rebuildable process-local indexes with expiry and invalidation. Authoritative admission and evidence checks still read published state. Closed live review gets a scoped page, review heads, passage counts and turn counts with four grouped reads before evidence enrichment.

### Recording compatibility

- New imported Studio runs write `worker.ndjson.gz` at gzip level 1. SHA-256 covers the original decoded bytes, including line endings. The writer closes the gzip trailer and synchronizes the file before sealing the run. Readers also support existing `worker.ndjson`. A run with both names fails closed.
- Windows Studio retains one separate, checksum-verified master per video under `data/studio/media/sha256`. Each run keeps the original `retained-input.mp4` path as a read-only hard link when supported. The source import remains independent. A filesystem without hard-link support uses a verified copy. Avoid editing shared files. A changed master can affect every reference.
- Existing runs are never rewritten by this upgrade. A restored file receives a new operating system identity. Rebuild verified derived indexes through Studio when needed. Do not hand-edit evidence receipts.
- Playback validates the complete compact trajectory once, retains sparse chunk offsets, hashes and representative track positions, then validates each requested chunk. Windows remain four seconds, limited to 512 frames and 4 MiB. Dense windows and excessively large records still fail explicitly. Per-track metadata and the chunk directory consume memory.
- Live exports use private on-disk staging with a single active download slot. Recording reports iterate formatted rows while writing CSV and Excel, and hash canonical facts incrementally. Keep disk space available for staging. Recording facts, summary bins and parts of workbook and PDF rendering still consume memory.

## Validation

Run **Test Backend (isolated PostgreSQL)** from VS Code. Set `ALAIN_TEST_LONG_REVIEW=1` in the test process for the optional 250,001-frame fixture. Run the frontend build and Node tests from `frontend`. Recovery tests use disposable directories and scratch databases. Use the locked backup script environment for encrypted tests. No acceptance test should point to an installed database or write into existing run directories.

The current model still has one active camera. Before extending it, validate independently scheduled traffic at multiple densities with cold starts, a full queue, retries, parallel viewers, exports, database outages and a multi-day soak. A metadata replay measures storage behavior independently from decoding and inference.
