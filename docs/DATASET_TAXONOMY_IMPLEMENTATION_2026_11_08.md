# Dataset and taxonomy implementation and review

Date: 2026-11-08. P1 tooling is implemented; the real dataset remains an empty
draft because no authorized training footage has been supplied. No recording,
camera activation, training, package installation or database migration occurred.

## Implemented components

- `config/taxonomies/alain-lvmvhv-mc-v1-draft.json`: slide-7 draft LV/MV/HV/MC
  definitions, six separate generic labels, human label states and ambiguity
  reasons. No physical weight/axle/length/seat thresholds or automatic generic
  label mapping are invented.
- `docs/taxonomy/AL_AIN_DRAFT_GUIDE.md`: clear and unresolved examples, an open
  decision list and empty slots for later authorized reference photographs.
- `config/dataset_templates/`: deliberately invalid placeholder manifests,
  split assignments and a pending rights ledger. They cannot serve as approval.
- `config/dataset_schemas/`: five local shape schemas; the Python tools enforce
  the additional cross-file and filesystem semantics.
- `dataset_tools/`: standalone Python-standard-library validation and lifecycle
  code, without API/model/database imports or runtime package dependencies.
- Four scripts: empty-draft initialization, manifest validation, split auditing
  and an exclusive immutable freeze command.
- `data/training/` is ignored by Git. The real scaffold at
  `data/training/alain-study-v1-pilot/` has zero media assets, permission grants,
  reviewed labels and frozen snapshots. `ready_for_training` is false.

See the [operator guide](DATASET_TAXONOMY_TOOLS.md) for exact commands. The tools
use the existing pinned Python interpreter; services need not be running.

## Validation and lifecycle behavior

The validator rejects malformed JSON, duplicate keys, non-finite numbers,
incorrect scalar types, unknown fields, invalid IDs, unsafe paths, missing or
changed sources and mismatched evidence hashes. It checks declared purpose,
intended-use, expiry and retention scope against approved permission records.
Pending/rejected records grant nothing; stale approval metadata is flagged.
Evidence hashes validate local integrity, not legal sufficiency or authenticity.

Split audits enforce physical-group, track-fragment, clip and capture-session
separation. Optional whole-site auditing is stricter. Exact duplicate content
across splits fails; same-split duplicates are reported. Perceptual near-duplicate
detection and physical identity inference are not implemented.

Reviewed-mode checks validate the crop/adjudication handoff, human states and
cross-references. A human-reviewed MC label can coexist with a detector's
`bicycle` observation. Unresolved/not-applicable states remain distinct and
cannot carry a forced study class.

Freeze additionally requires the P2 hash-bound handoff and nonzero reviewed
group coverage for all four classes in all three splits. That minimum is a
structural gate, not representative-data sufficiency. The P2 review flags and
reviewer name are steward assertions, not authenticated review or proof that
annotation quality checks occurred.

`dataset_lock.json` is the authoritative frozen marker. It binds metadata,
source/evidence files and reviewed artifacts. Original metadata stays unchanged,
including its creation-state `draft`. Publication uses a same-volume exclusive
hard link and never overwrites an existing lock. Unsupported filesystems fail
closed. Partial initialization or failed post-publication validation is preserved
for inspection; corrected inputs belong in a new dataset version. No automatic
resume, force overwrite, lock repair or raw-data deletion exists.

## Test evidence

The final unit/CLI suite runs under pinned CPython 3.12.13: **37 tests passed,
zero failures, zero errors and zero skips**. It includes actual Windows file
symlink and directory-junction escape tests with unchanged outside sentinels.
All media and permission records used in tests are synthetic bytes in temporary
directories and explicitly identified as non-authorizations.

The independent field-mutation probe exercises **410 cases** across dataset,
taxonomy, permission, source, split, crop and adjudication metadata. Malformed
types return structured errors rather than uncaught exceptions. Final logs and
JSON reports are under `output/vision/dataset-tools/`.

The real empty scaffold passes only explicit draft validation with
`--allow-empty`. Normal validation and freeze reject it, leave readiness false
and create no lock. Repeated initialization and repeated freeze cannot overwrite
prior input. Frozen-file changes invalidate later checks.

## Optimization decisions

Keep a single offline process, bounded JSON/JSONL/record/error handling, 1 MiB
streaming SHA-256, descriptor/mutation checks and a cache limited to one
validation operation. Freeze performs independent fresh reads. No persisted
mtime-only cache, parallel hashing pool, media decoder or signing service is
added without a measured need.

The resource probe exposed an O(N²) duplicate-content count. It is now a
single-pass index. On the same 1,100 in-memory synthetic metadata rows, the
isolated duplicate-index median changed from **32.07 ms to 0.37 ms**, with
identical counts and split sets. This is a component microbenchmark, not an
overall validator, live-video or model-FPS speedup.

JSON reads allocate from the capped actual input size instead of reserving
the maximum size for every tiny file. A separate current-validator probe over
1,000 synthetic approximately 4 KiB assets took **1.48 seconds** without tracing;
its warm second pass with allocation tracing took **4.35 seconds** and peaked
at **6.47 MiB of traced Python heap**. Filesystem/cache variation and tracing
affect these measurements; OS cache and video decoding are excluded. The earlier
whole-validator samples overlapped testing and are not a controlled before/after
speed comparison.

## Peer decision record

The scoped decision concerns the tested P1 design and optimization choices,
not universal optimality, data rights, model accuracy or full study acceptance.

| Reviewer | Decision | Basis |
| --- | --- | --- |
| Root implementation reviewer | YES | Scope boundaries, test evidence, artifact integrity and conservative lifecycle |
| Data/backend reviewer | YES | Strict schema/group audits, bounded processing, linear indexing and fail-closed freeze |
| Vision/test reviewer | YES | Adversarial tests, Windows path escapes and no justified need for extra hashing/signing infrastructure |
| Taxonomy/licensing reviewer | YES | Verified the scoped design and reviewed test evidence; readiness remains separate from authenticated review, rights and statistical qualification |

All four reviewers reached YES after exchanging findings and resolving the
type-validation, review-linkage, lifecycle and optimization tradeoffs. No
unresolved dissent remains for the adopted P1 scope.

## Work still requiring real inputs

P1-04 remains waiting for authorized representative road footage. P1-05's
freeze tool exists, but no real reviewed dataset can be frozen until P2
annotations, adjudication and the export-validation handoff exist. Approved
reference photographs, source permissions, representative class coverage and
real model training are not supplied by this implementation.

The existing live application, selected model, six generic labels, CPU settings
and historical database are outside this change. Live-camera testing is not
necessary for these offline tools, and no attempt was made to restart the
currently stopped services or change Windows application-control policy.
