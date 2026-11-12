# Dataset and taxonomy tooling

This page documents the intended local workflow for an empty training-dataset
scaffold and the P1 metadata tools. It does not authorize recording, media
ingestion, model training, or use of the current camera feed. No approved
footage or permission evidence is supplied with the draft templates.

## What is ready and what is not

- The slide-7 draft taxonomy is in
  [`config/taxonomies/alain-lvmvhv-mc-v1-draft.json`](../config/taxonomies/alain-lvmvhv-mc-v1-draft.json).
- The JSONL examples under `config/dataset_templates/` are intentionally
  invalid placeholders. Their sentinel IDs, zero hash, empty purpose lists,
  null metadata, and unresolved permission state must be replaced with verified
  records; they are not proof of permission and must not be used as dataset
  rows.
- No real media, approved permission ledger, reviewed annotations, or frozen
  dataset currently exists. Tooling readiness is not dataset readiness.
- The implementation remains CPU-only and local. This workflow introduces no
  paid annotation, cloud storage, or training service.

## Before adding any media

1. Confirm the project source and applicable collection, retention, privacy,
   and source-permission conditions for that footage. A URL, public availability,
   or software license is not proof of training rights.
2. `data/training/` is currently listed in `.gitignore`. Before placing source
   media or derived crops there, verify the active ignore rule with
   `git check-ignore -v data/training/<dataset-version>/media` and check
   `git status --short --ignored data/training`. Keep media outside the public
   source repository even when the directory is ignored.
3. Create a permissions ledger row only from actual evidence. For each source,
   state which purposes are granted (`annotation`, `training`, `validation`,
   `evaluation`) and which intended uses are allowed (`research`, `commercial`).
   A pending permission record grants no use.
4. Keep source video and crops in the private dataset root. Store only metadata
   and hashes in manifests; do not store source imagery or permission documents
   in PostgreSQL or Git.

## CLI sequence

The P1 command scripts are present in the current checkout. Run them through
the repository's pinned CPython with isolated mode; no third-party package is
needed for these metadata commands. The commands below are examples only. Set a
new, unused slug before initialization: `data/training/alain-study-v1-pilot`
already exists as an empty draft scaffold, and `init` intentionally refuses to
overwrite any existing path. None of these commands should be pointed at camera
output or unapproved media.

```powershell
$python = '.\\.toolchain\\python\\cpython-3.12-windows-x86_64-none\\python.exe'
$datasetVersion = 'replace-with-a-new-unique-slug'
$datasetRoot = "data/training/$datasetVersion"
& $python -I -S scripts/init_training_dataset.py --dataset-version $datasetVersion --root $datasetRoot
& $python -I -S scripts/validate_training_manifest.py --root $datasetRoot --allow-empty --json
& $python -I -S scripts/audit_training_splits.py --root $datasetRoot --group-by session --json
```

The initializer creates directories and empty canonical ledgers; it does not
copy or acquire footage. The initial manifest sets `intended_use` to
`commercial` to require future sources to permit that intended scope; this is
a conservative project-scope default, not permission or approval. For
validation and audit, rights and hash checks are
always enabled in the current CLI; `--check-rights` and `--check-hashes` are
accepted but cannot disable or bypass those checks. `--allow-empty` accepts an
empty draft as a valid scaffold but never marks it training-ready; it does not
let a nonempty source manifest bypass required rights or hash checks.
An empty draft's successful validation is not training readiness. More
generally, a valid CLI result means the selected structural, rights-metadata,
and file-integrity checks passed; it does not establish representativeness,
classifier quality, or the truth of a human attestation. Treat
`ready_for_training` as a structural and integrity gate on submitted artifacts
and declared rights metadata only; it is not evidence that the dataset is
statistically representative or that a model will meet project performance
targets.

Initialization refuses to overwrite an existing directory. If the process is
interrupted and leaves a partial empty scaffold, do not add media to it or
attempt an in-place resume; inspect it, then initialize a new unused dataset
version. The current `alain-study-v1-pilot` scaffold was created successfully
and remains empty.

Only after rights review, authorized annotation, independent review, and split
validation should the dataset be frozen:

```powershell
& $python -I -S scripts/validate_training_manifest.py --root $datasetRoot --require-reviewed --json
& $python -I -S scripts/audit_training_splits.py --root $datasetRoot --group-by session --json
& $python -I -S scripts/freeze_training_dataset.py --root $datasetRoot --json
```

Freeze must fail while permissions are pending, records are placeholders,
labels are not reviewed/adjudicated, the P2 hash-bound handoff is missing, or
group/split checks fail. The current freeze gate requires at least one reviewed
vehicle group for each class in each split. That is a structural floor, not a
statistical sufficiency or study-accuracy target; use the larger pilot and
evaluation requirements in the execution plans. Do not mark P1-04 or P1-05
complete until real authorized footage and P2's reviewed export exist.

The P2 `validation/export_validation.json` record binds its declared review
checks to hashes of the native export, adjudication JSONL, and crop-index JSONL.
This protects against unnoticed artifact changes after that record is written;
the `reviewed_by` string and boolean attestations are not cryptographic identity
or proof that a reviewer actually performed the checks. Verify reviewer and
source-evidence authenticity through the project's separate human process. A
dataset lock is a local hash manifest published exclusively, not an
OS-enforced immutable or signed record. It records exactly the files and rights
evidence that were checked; it does not authenticate those claims or expand
the underlying rights. If freeze reports an invalid post-publication lock,
retain it for audit, investigate the validation failure, and use a new dataset
version for corrected inputs. The CLI intentionally has no delete, repair, or
overwrite mode for a lock.

The initializer's `dataset_manifest.json` retains `state: "draft"` as its
creation metadata after freeze; freezing does not rewrite a file already being
bound by hashes. The validated `dataset_lock.json` and validator's derived
`dataset_state` are authoritative for whether the dataset is frozen. Do not
edit the manifest to change its state after freezing, because that changes a
hash-bound input.

Freeze writes a temporary lock beside the final lock and publishes it with an
exclusive same-volume hard link so an existing lock cannot be overwritten. If
the filesystem or Windows policy blocks hard links, the operation should fail
closed; do not add an overwrite fallback. A failure after lock publication
requires inspection of the reported lock state; retain it for audit and do not
manually remove or edit it as a recovery shortcut.

## What the checks can and cannot establish

- A permission ledger links metadata to evidence; it does not decide whether
  that evidence is legally sufficient. The project owner must verify the
  applicable terms for the specific source and intended use.
- A file hash detects exact byte-for-byte duplicates. It does not detect
  re-encoded or near-duplicate footage; group and session review remains
  necessary.
- A split audit can check recorded group/clip assignments. It cannot prove
  that two separately named groups are not the same physical vehicle without
  reviewed identity evidence.
- Dataset counts are counts of annotated groups and clips, not validated
  traffic volumes or classifier accuracy.
- No tool in this workflow automatically starts a camera, downloads public
  video, records streams, or turns a generic detector label into a study class.

See the [draft annotation guide](taxonomy/AL_AIN_DRAFT_GUIDE.md) for class
examples, null/unresolved handling, and the open taxonomy decisions.
