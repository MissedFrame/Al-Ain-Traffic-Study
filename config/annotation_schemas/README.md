# Annotation metadata schemas

Each schema describes one JSONL row, using JSON Schema draft 2020-12. Schemas
are reference contracts; the stdlib Python tools are authoritative and do not
download schemas or introduce a runtime dependency.

- `task_binding.schema.json` binds a local CVAT task ID, native numeric XML task
  ID and P1 media asset. IDs alone do not authorize source use.
- `adjudication.schema.json` records the original and independent human labels,
  final decision and review assertions. Distinct names are checked, but identity,
  independence, visual truth and source permission are human responsibilities.

The intended review record is one final decision per source track. A final
hard class must agree with the native XML; null unresolved and non-applicable
records stay in the review index. They are excluded from hard-label training.
The schema permits optional adjudication fields, while runtime validation
requires appropriate adjudication provenance when decisions disagree.

The sample ledgers in `../annotation/` intentionally fail validation until
replaced with actual records. No permission or reviewed dataset is supplied.
