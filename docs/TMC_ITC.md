# HSR turning counts and ITC review

Use this guide with [Recount saved tracks](TMC.md), the [HSR field procedure](HSR_SURVEY.md) and the [project assessment](HSR_SUBMISSION.md). A check can establish that evidence is present and internally consistent. Only the reviewer and ITC can confirm survey validity and acceptance.

## Controlling sources

- **Traffic Survey Counts - HSR Scope.docx**. Table 1 sets the number of sites, days and periods. The 1B3 text requires both weaving distributions. Deliverables, TMC Requirements and Standards specify video evidence, classified electronic returns by movement every 15 minutes, all raw data, representative school-term dates and the conditional ADR weekend.
- **Traffic counts for TTM.xlsx**, Sheet1!A3:F10, supplies the eight video references with projected coordinates. Sheet1!H3:M24 is the separate 22-link tube survey. Preserve the full underlying numeric values. The sheet does not identify the coordinate reference system (CRS).
- [Abu Dhabi Transport Impact Study Guidelines, ADG 39/2024, §9.9](https://jawdah.qcc.abudhabi.ae/en/Registration/QCCServices/Services/STD/ADG/ADG-039-2024-En.pdf#page=122) covers approvals, advance notification, supervision and survey conditions. [Section 9.9.1.2](https://jawdah.qcc.abudhabi.ae/en/Registration/QCCServices/Services/STD/ADG/ADG-039-2024-En.pdf#page=123) covers video evidence, movement schematics, classified Excel totals and common peaks. Use the longer HSR windows and confirm them with the reviewer. The files contain no signed class crosswalk, accuracy tolerance or mandatory workbook template. Obtain these separately.

## Link the site before recording

Under **Projects → New HSR project → Survey plan**, select a location. Enter verified decimal latitude and longitude, then select the register reference, confirmed CRS and a reference to the retained surveyor's drawing or field record. The new fields are optional for a general draft. A project review remains open without location evidence. For an existing campaign, stop the cameras and disarm the schedule. In **Field controls**, open **Classification and field evidence** and select **Download evidence form**. Enter the assignment in `locations[site].tmc_point` for each video site. Use **Review update** and **Apply evidence** to save the current revision. Earlier forms that omit the key preserve the existing link. An explicit JSON `null` clears it. The `tmc_point` object uses `reference`, `crs`, `confirmation` and optional `gate_arms`, a dictionary from physical gate names to road arm names. Keep the site's geographic coordinates separate. These are declarations and the application makes no coordinate transformation.

| Register | HSR map | Required verification |
|---|---|---|
| TMC-1, TMC-2 | F01, ADR Reem Island | Check the rotated north arrow. Only these two sites can have agreed extra weekend dates. |
| TMC-3, TMC-4 | F02, Jubail | The rows give the area only. The drawing suggests TMC-3 is local 2 and TMC-4 is local 1. Confirm both before use. |
| TMC-5 | F04 | Check Al Reef Palace against the signal at Sheikh Khalifa Bin Zayed Street and Ash Shahd Street. |
| TMC-6 | F06 | Check the local junction at Al Reef Shooting Club. |
| TMC-7, TMC-8 | F09, E311/E75 | Column F calls these local 1 and local 2 respectively. On the north-up drawing, local 1 is northeast of 2. In the register TMC-8 lies northeast of 7. Obtain written confirmation of both carriageways, entry directions and exits. |

For F02 and F09 the two references must be distinct and the paired locations must share the same declared CRS. The display can show a proposed reference. It cannot clear the location check by itself. The source file fingerprints are recorded in the ledger. Changing a source file requires reviewing and reconciling the register again.

## Prepare and review each shift

1. Configure the six turning sites and two weaving sites with the permitted physical gate pairs. For a weaving plan only, an empty field route list means every distinct pair permitted by the gate roles. The recount expands those pairs in the same order as the field return. List routes explicitly when some movements are prohibited. Keep the field camera calibration, layout, lane directions and travel limit. Different gates, a changed arm grouping, perspective correction without an equivalent signed field plan, example lines and blind movements require separate review. Use a separate exploratory draft to test changes.
2. Set Tuesday and Wednesday during the school term, exclude holidays, and confirm representative conditions. Use Dubai local time, **06:00–09:00, 12:00–15:00 and 17:00–20:00**. Each window has 12 quarters, each site has 72 baseline quarters and the eight sites have 576. The project includes any agreed ADR dates separately. A weekend never substitutes for the weekday baseline.
3. Verify the camera clock against the retained measurement. In **Layout**, enter the measured correction in milliseconds and confirm the date and offset. Include lead-in footage for vehicles that arrive before a period and exit inside it. The exit owns the half-open quarter. An exit exactly at 06:15 belongs to the second quarter. Where uncertainty spans a boundary, check both affected intervals.
4. Open **ITC checks** to inspect location, date, mapping, layout, clock, coverage, decisions and outstanding evidence. Review exceptions, pending journeys and UNKNOWN classes. Enter the agreed video mapping and evidence in the existing HSR plan. Any grouped code list needs the applicable project variation. Keep the detailed decisions available.
5. Record the firm approval, police clearance, notice evidence, dates, method, layout, field logs and independent validation references. Confirm at least 48 hours' notice before the first survey period. Supply weather, incidents, roadworks and supervisor records on each day. Keep the signed originals. The app cannot independently verify their authenticity.
6. Use the independent observer kit to score the full shift, review discrepancies and compare any independent HSR count samples against the project limits. For 1B3, use the [weaving review procedure](HSR_OD.md) for each permitted origin and destination in each quarter. Include observed zeros. Retain counts with zero denominators and leave percentages blank. The software conservatively holds unresolved differences, missing route observations and non-distributable weaving layouts. These are internal release checks, not accuracy thresholds set by the attached files.
7. **Freeze draft** locks a reviewed revision and binds the relevant project records. A frozen draft may still be on hold. A changed location, relevant field record, mapping or clock requires a fresh review. Review and export permissions continue to apply.

## Read the returns

**Reports → Excel workbook** exports the recording diagnostics plus **Scope checks**. For linked campaign dates, use **HSR 15 min**, **HSR hourly** and **HSR peaks**. These tables are scoped to one shift. Missing periods outside that shift remain blank. Check the status column before use. An eligible interval can still contain draft candidates. The full-recording tables include margins and serve as diagnostics. **OD matrix** uses the named origin and exit arms. **OD splits** shows the gate pair, quarter, classes, independent count and difference. Inspect each held discrepancy before using a percentage. The ledger keeps the original candidates, effective decisions and review history.

## Combine the campaign

### Review Studio

1. Open the HSR project as your current workspace. In **Review Studio**, select **TMC campaign**. A standalone recording has no survey schedule. The simulation library stays separate from the current campaign.
2. With nothing selected, **Download gap register ZIP** gives the complete schedule and empty counts. Assignments marked with an asterisk still need attention.
3. Select the frozen revisions to include. **Select unambiguous shifts** selects the only frozen draft for each recording with a single choice. Where several drafts exist, choose the intended revision by site, camera, time and ID. Selecting another revision of that shift replaces the first choice.
4. Use **Check selected** to verify the sources. The table shows each site's first unresolved interval. Expand the issues for the reason. If a source or decision changed, inspect the identified shift and prepare a current draft. Changing a selection invalidates the displayed result. Refresh after any change to the plan or frozen inventory.
5. Check **Include original videos** for a review copy with footage, then **Download campaign ZIP**. Without video, the package stays held even if every count reconciles. Large surveys can use **Stream large ZIP to disk** where the local browser permits file selection. Keep space for a temporary archive and the saved copy. The local command below can write directly on a volume with sufficient space.
6. Open **campaign.xlsx** and the original HSR return together. Review independent field samples and every site assignment. The source field campaign, external documents and final reviewer acceptance remain separate from recount coverage.

| Coverage | How to read the interval |
|---|---|
| Complete | One reconciled return. A measured zero remains a numeric zero. |
| Missing | No eligible return linked to the site and quarter. Check the schedule, site, camera, clock and recordings. |
| Held | A linked interval has an unresolved check, conflicting plan, reused source or inconsistent totals. Counts stay blank. |
| Duplicate | Multiple drafts claim the same interval. Resolve the competing revisions before adding any totals. |

### What to hand over for review

| File in the ZIP | Purpose |
|---|---|
| `campaign.xlsx` | Filterable site totals, location evidence, all scheduled quarters, classified movements, OD shares, clock hours and peak hours. Each movement uses the approved project class labels. |
| `site-register.csv`, `quarter-coverage.csv` | The eight TTM references, original grid values, site assignments, independent sample presence and coverage by quarter. |
| `classified-movements.csv`, `weaving-od.csv` | Counts by physical movement and class with the selected job ID, plus approach distributions and independent volumes for both F09 sites. The OD table contains reconciled rows. Look in the individual workbooks for differences. |
| `site-hours.csv`, `hourly-movements.csv` | Filter to clock hours before summing. Peak rows overlap clock hours. A peak is the busiest four consecutive quarters for the entire site within a fully covered three-hour period. Ties use the earliest start. |
| `recording-index.csv`, `video/` | Clip digests, frame inventory, recording identities and corresponding MP4 files when selected. Check included clips and frames against the source inventory. |
| `recounts/<job>/` | The shift workbook, raw event CSV and JSON ledger preserve tracking, original and reviewed classes, exception reasons, frame references, rejected events and decisions. Counts exclude margins and rejected observations. |
| `assessment.json`, `project.json`, `manifest.json` | Check count status separately from archive status, field sample gaps, declarations and the hash of each payload file. A field sample marked recorded still needs independent review. |

### Local command

Use the local command from the checkout to select one frozen revision per recording. Obtain each full `job_id` from its event ledger. Run the command with a fresh output path on a private volume. Omitting all jobs produces a missing-coverage register. The command never selects a revision implicitly.

~~~powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$backend = @('-B','-I','-S','scripts/run-python.py','--venv','backend/.venv','--')
$selection = @('--job', $firstFrozenId, '--job', $secondFrozenId)
& $py @backend scripts/tmc-campaign.py --home $campaignFolder --output $newZip @selection --include-media
~~~

Repeat `--job` for the remaining shifts. Both interfaces use the same export code. **Review** means eligible for a person to review. **Held** identifies incomplete or conflicting evidence. Neither status is approval.

Keep the HSR submission workflow for the original field return, tube counts and source evidence. Recounts are a separate supplement and never overwrite the recorded counts. Compare any corrections against the original return and agree the final submission with the reviewer. The project assessment also checks unresolved TTM site links. Retain the selected raw video and field documents securely.
