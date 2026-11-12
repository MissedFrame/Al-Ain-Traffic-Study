# Annotation configuration

`cvat_project_labels.json` is a CVAT REST project `labels` array, or a template
for the UI label editor's raw-label JSON where the pinned CVAT release supports
that representation. It is not an entire project-create request. Use the six
generic label names as box-track labels. `study_class` is a separate attribute;
there is no automatic generic-to-study mapping.

The string `none` in CVAT attributes represents JSON null during conversion.
The physical vehicle group must be replaced with the real P1 group ID. The
template's default `draft`/null values do not become reviewed training labels.
Taxonomy and group attributes are immutable; visibility and truncation can vary.
The initial converter requires one final study class and final review state per
track. Split an ambiguous passage fragment into another CVAT track under the
same P1 physical group and split, and review it as unresolved. Do not silently
copy a clear-frame hard label into an unclear fragment.

The `*.example.jsonl` files deliberately contain uncompleted placeholders and
false review checks. They are documentation, not valid human review records or
permission grants. Populate actual records under the private dataset root;
never copy a sample as if it were an approval. JSON schemas are in
[`../annotation_schemas/`](../annotation_schemas/). The Python validators enforce
cross-file, source-integrity, permission, taxonomy and review consistency beyond
what a JSON Schema can express.

Official reference checked 2026-11-08: [CVAT native video XML](https://docs.cvat.ai/docs/dataset_management/formats/format-cvat/),
[Label REST model](https://docs.cvat.ai/docs/api_sdk/sdk/reference/models/label/),
[Attribute request model](https://docs.cvat.ai/docs/api_sdk/sdk/reference/models/attribute-request/).
These establish the format and API properties, not successful deployment or
round-trip fidelity of a particular local server release. A real exported pilot
must verify that fidelity before project annotation begins.
