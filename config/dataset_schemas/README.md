# Dataset metadata schemas

These local JSON Schema 2020-12 documents describe the public metadata shape.
They contain no media, permission grants or source evidence. They can assist
editors and later P2 export tools; they are not sufficient to approve a dataset.

Use the dataset CLI for required semantic checks: duplicate JSON keys, strict
types, dates, safe local paths, actual evidence/media hashes, permission scope,
expiry/retention, source/group references and split leakage. Optional JSON Schema
format checking does not replace those checks. The tools need only Python's
standard library; installing a schema engine is not required.

`export_validation.schema.json` defines the implemented P2 reviewer handoff at
`validation/export_validation.json`. Its reviewer label and passed flags are
operator assertions bound to artifact hashes. They are not authenticated
identity, legal verification or independent proof the review occurred. Freeze
also checks the referenced artifacts and reviewed-label metadata.

The P2 approval tool also creates `validation/annotation_qa.json`, binding the
source, task mapping and review inputs to fresh hashes. When this companion is
present, P1 verifies its inputs and includes it and the task bindings in the
frozen file map. Existing manually supplied P1 handoffs remain operator
assertions. See [P2 operations](../../docs/ANNOTATION_QA_TOOLS.md).

`ready_for_training` means the frozen input passes the tool's structural,
integrity and declared-review checks. It does not establish representative
coverage, annotation truth or model quality. The small nonzero class/split gate
is deliberately distinct from the pilot's planned sample sizes and later P6
accuracy/coverage acceptance.
