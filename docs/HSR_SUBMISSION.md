# Check an HSR draft before handover

The Windows project and owner dashboard produce a provisional survey package. The package can be downloaded for review with gaps. The submission checklist, workbook and assessment report always identify the result as a draft. None of these steps submits files to an authority.

The [1.0.4 operator guide](ITC_1_0_4.md) covers the detailed codes, notice, field logs, acceptance criteria and optional speed return. The current handover format is version 2. Re-export earlier projects after reviewing the source evidence.

## During survey setup

1. Start with **Create HSR Survey Plan** for a new survey. Keep the full 22-link and eight-video-site register. Survey days and times are Dubai local time. Confirm school term, holidays and any conditional ADR weekend in the plan.
2. Enter the measured decimal-degree `latitude` and `longitude` on each site. Set `field_notes` to a short description or an evidence reference for weather, incidents and roadworks. Keep the original logs. Use **Classification and field evidence** to enter coordinates and the daily log for each site.
3. Set the approved `mapping.video_classes`, `mapping.tube_classes` and `mapping.approval_reference` only when supplied. Preserve UNKNOWN. A four-class video output cannot recover distinctions between additional authority categories. Do not split counts by an assumed percentage. Obtain independent observations or a suitable validated classifier if required.
4. Check camera calibration, gate direction, all possible routes and clock uncertainty. Record any [independent weaving counts](HSR_OD.md) in `od_review`. Add review data after closing shifts and disarming the schedule. Changing the plan invalidates a running schedule. Keep plan JSON under 8 MiB.
5. Import [counter evidence](HSR_COUNTERS.md). The dashboard accepts an optional UTF-8 JSON profile up to 64 KiB with a UTF-8 CSV up to 16 MiB. For native evidence or larger CSVs up to 32 MiB use the CLI. Keep a field log of equipment and clock checks even for standard CSVs.
6. Review [unknown classes and repeat crossings](HSR_ACCURACY.md). The optional HSR precision trial does not replace a reference count.

## Protect the recordings

Finish recording across all local projects and disarm the selected project's schedule before starting an HSR or shift ZIP. Keep recording stopped until the transfer finishes. The recorder checks for active exports and backups before accepting new starts. Automatic starts retry while the window remains open. A delayed start can leave a gap, so finish transfers before the next scheduled opening.

All projects using the same Windows local application profile share this check. Multiple cameras can record together. The check cannot see another Windows profile, a different machine, older software or unrelated file copies. The operating system releases the lock if the owning process exits. Recheck evidence and incomplete copies after any interruption.

Storage checks list a separate estimate for backing up video. Allow extra space for catalogs, logs and any recordings outside the survey. An export is a delivery copy, so create a separate verified backup and rehearse restoration to a new directory. Keep the original recordings until an approved retention decision. The storage check never deletes recordings.

## Review and verify

Expand **Draft delivery** under the HSR survey to check current warnings. Close camera shifts, allow analysis to finish, include raw video and download the package. Review the Submission, Site register, Coverage, Class map, ATC, TMC, OD and applicable diagnostic sheets. Each tab has a matching CSV. The raw inputs, event history and review provenance remain in the ZIP.

A complete week has 14,784 ATC link quarters. With two directions that becomes 29,568 rows. The scheduled Tuesday and Wednesday video periods account for 576 site quarters before expanding movements. Missing counts stay blank. A partially covered row may retain observed volumes and must be reconciled. One missing source class suppresses any affected aggregate.

The assessor reconstructs ATC coverage from `raw/atc.csv` before grouping source codes. Every scheduled link, quarter and direction needs one observation per required source code for complete coverage, including explicit zeros. A duplicate observation or a schedule flag that conflicts with the plan fails assessment. If cars and vans both map to LV and only cars were supplied, the row is partial and LV stays blank. The observed total still includes the cars. A missing row has no observations and its total stays blank. The assessor also replays original CSV imports and checks the source rows, clock coverage, review history and derived tables. Compare the equipment software settings and native files manually.

In OD comparison, a supplied reference produces an Excel Boolean and a CSV value of `True` or `False` in the blind column. An unreviewed cell leaves that field blank. The assessor checks the exact spelling and value. Check the OD diagnostics and [weaving review guide](HSR_OD.md) before interpreting a split.

The additional ATC sheets provide hourly class totals per direction, rolling peak hours and daily and average volumes. The draft uses 06–09, 12–15 and 17–20 for peak searches, with the earliest tied maximum. It uses 06–18, 06–22 and midnight to midnight for 12-, 16- and 24-hour totals. Check those assumptions with the reviewer. An incomplete period has a blank total or peak. An average needs all five weekdays, both weekend days or the whole seven days, as applicable.

Run **Assess HSR Delivery Package (draft)** from VS Code or use PowerShell from the application root.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I","-S","scripts/run-python.py","--venv","backend/.venv","--")
& $py @backend scripts/hsr-survey.py verify --zip .\handover.zip
& $py @backend scripts/hsr-survey.py assess --zip .\handover.zip --report .\review.json
& $py @backend scripts/hsr-survey.py assess --zip .\handover.zip --reference .\reviewer.json --report .\compared.json
```

Add `--require-ready` to the last command for a failing exit code if internal checks remain open. Without it, provisional packages can pass the consistency test. Use a new report filename for each assessment. The verifier streams each member against its inventory. The assessor also compares the Excel tabs to their CSVs, rejects formulas and mismatches, reconstructs scheduled routes, checks reported totals against normalized counter observations and audited movement events, and checks recording and attachment hashes. This is an internal consistency check. It cannot authenticate the observer or a modified archive that has been rebuilt consistently. Retain original media and a separately trusted digest. Earlier packages without submission metadata can still use `verify`. Re-export from the stopped project for `assess`.

## Reviewer reference

If a reviewer supplies a schema, transcribe it into an independent UTF-8 JSON document with these five fields. Never use the generated draft itself as proof of approval.

| Key | Value |
|---|---|
| project_id | Exact approved project identifier |
| approval_reference | Reference agreed for this project and class mapping |
| video_classes | Object mapping source video codes to approved codes |
| tube_classes | Object mapping counter source codes to approved codes |
| sheets | Object keyed by sheet name with arrays of ordered column names. ATC, TMC and OD are mandatory. Full internal readiness requires every tab, including numbered raw sheets. |

A mismatched supplied reference produces a comparison report and a failing exit code. Missing references remain visible blockers. A match covers the supplied headers and mappings only. Logos, forms, layout, equipment calibration, field supervision and final authority acceptance require external review. No project-specific workbook or approved code list was available for this version.

The [Abu Dhabi guideline, section 9.9](https://jawdah.qcc.abudhabi.ae/en/Registration/QCCServices/Services/STD/ADG/ADG-039-2024-En.pdf#page=122) informed the supporting ATC summaries. Confirm the edition and applicable requirements with the project reviewer.
