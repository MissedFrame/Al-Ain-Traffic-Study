# 0004: Show the client's class lists in the recording report as draft model estimates

Status: accepted, 24 December 2026. It replaces one sentence of record 0001, which said reports in the client's lists stay blocked until the client confirms the definitions. The owner decided that the client's lists are the target of the classification work, so the lists are now shown, marked as drafts, and a submission built on them stays blocked.

## Decision

When a recording was classified by the zero-shot classifier of record 0003, the recording report shows its motor-vehicle tracks regrouped into both of the client's class lists, `itc-7-class-v1-draft` and `itc-6-group-v1-draft`. The tables appear in the PDF, in the workbook, in a new file `automatic_reporting_classes.csv`, in the preview response under `reporting_schemes`, and in the dashboard under the existing model estimate.

The capture class is not stored anywhere new. It stays in the sealed receipt `automatic-classification-v6.json`. `backend/src/traffic_api/recording_classification.py` now keeps the number of tracks per capture class (`capture_counts`) beside the four study-class counts when it verifies that receipt, and `backend/src/traffic_api/reporting_schemes.py` regroups those counts through the mapping in `config/taxonomies/vehicle-capture-classes-v1-draft.json` each time a report or preview is built. `dataset_tools/capture_classes.py` (`scheme_counts`) does the regrouping and refuses a result whose columns do not add up to the tracks counted.

Each list has one row per code of the list, then one row per capture class the client has not defined yet, headed "Awaiting client definition" and naming the open question, then one row for tracks without a capture class. The rows always add up to the motor-vehicle tracks of the recording. The report names the taxonomy version and the SHA-256 of the taxonomy file that produced the tables.

Recordings classified by the default UVH-26 policy, or by the older pilots, are unchanged: their summary, report package, preview and dashboard are identical to before, and they show no client list.

## Why

The fine-grained class was already decided and sealed per track; the backend checked it and discarded it. Reading it at report time needs no database column, no migration and no change to the receipt, so nothing sealed becomes unreadable and the default classifier is untouched.

Both lists are shown because the client has not said which one applies to turning counts (`applicable_scheme` in the taxonomy). Choosing one now would be a guess; dropping one later is a change to the single constant `CLIENT_SCHEMES`.

A class without a code is its own row for the same reason record 0001 gives: a pickup or a truck whose axles cannot be counted must stay visible and uncounted in any client class until the client answers, never be spread over other classes.

The four study classes are never converted into a client class. A recording classified in four classes carries no information about the finer class, and `docs/HSR_SURVEY.md` already forbids inferring one by renaming.

## Trade-offs

The tables count tracks, not crossings or turns, exactly like the existing model estimate, and they are not reviewed by an operator. They carry the same warning never to add them to operator-reviewed counts. They are a view of what the classifier said, not a count that can be submitted.

They are only as good as the capture class. With the second version of the rule in record 0003, the seven-class list is right for 416 of 427 scored tracks on the street clip, 202 of 230 on the highway clip and 384 of 475 on the kerb-height Bangkok clip. Under the first version the highway figure was 156 of 230, because articulated trucks were mostly called rigid; at light, medium and heavy that confusion does not show. Every rigid truck is published as axles not visible, so the two-axle and three-axle rows of the seven-class list stay empty and those trucks appear as awaiting a definition.

The mapping to the client's lists is not part of the sealed receipt, only the four-class map is. Editing a client mapping in the taxonomy therefore changes the tables of recordings already sealed, which is intended while the lists are drafts, and it is why the report names the taxonomy file by SHA-256. Changing the taxonomy's `version`, its four-class mapping or the prompts still makes sealed version 6 receipts unverifiable, as record 0003 says.

A version 6 summary now carries `capture_counts`, which changes its `results_sha256`. No version 6 recording had been published, so nothing pinned is affected. Summaries of versions 1 to 5 are byte-identical to before.

`recording_report.py`, `recording_report_api.py` and `RecordingReportPanel.tsx` are colleagues' recent work. The change only adds to them.

## Alternatives rejected

Storing the capture class in the database, on the track or on the operator review, was rejected for now: the operator review column is two characters wide with a check constraint on the four classes, so it needs a migration on tables other people are working on, and the receipt already holds the value under a hash.

Making the reporting list a setting of each study was rejected because it changes the report request contract to answer a question the client has not answered.

Deriving the client lists from the four study classes was rejected because it invents information.

Showing the lists as one wide table was rejected for layout: up to twelve numeric columns with long headings do not fit a portrait page, so each list is a vertical table.

## Not done here

Counts per crossing and per turn in the client's lists are not built. Today a crossing has a class only after an operator reviewed it, and letting the model's class reach a crossing count without review is the owner's decision.

Operators cannot correct a capture class. That needs the migration described above.

The HSR quarter-hour returns are a separate pipeline (`hsr_reporting.py`, `hsr_survey.py`, `field_export.py`) fed by the field-camera worker and by operator labels, both limited to the four study classes. Reporting client classes there needs the zero-shot classifier in the field worker, a capture class in the field snapshot and a wider label vocabulary, to be agreed with the colleague who owns that code.

The Windows workstation package (`scripts/package-workstation.py`) lists neither `config/taxonomies` and `config/classification` nor the zero-shot runtime, so the zero-shot classifier and these tables are not available on a packaged workstation yet. This was not tested on Windows.

## Open questions

Whether tracks the classifier rejects as not a vehicle should stay in the "No capture class" row or leave the totals is still open, as in record 0003.

Nothing was exercised with a real version 6 receipt through import, preview and export, or in a browser; the tests use receipt fixtures.
