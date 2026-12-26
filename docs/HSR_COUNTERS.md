# Classified automatic traffic counter imports

A profile tells the HSR importer how to interpret **one link's classified CSV**. The device software must produce one row per direction and interval, with one column per source class and a separate measured total. The importer can archive a paired original counter file as opaque evidence. It has no proprietary decoder or device control. Confirm a real export against the manufacturer's settings, installation sheets and independent counts before field acceptance.

If the CSV already uses one row per class, follow the [standard tube import](HSR_SURVEY.md#tube-counts-and-class-mapping). That format remains available without a profile.

## Before importing

1. Confirm the project, seven-day survey week, link, direction labels and class codes in the private `hsr.json`. Check the tube layout and direction signs on site. Retain the calibration sheet, clock check, outage log and device settings under the references entered in the profile.
2. Save the exact CSV and native files from the counter software. Keep the originals on local storage. Select the CLI route below on the **first import** when there is an original device file to attach.
3. Compare the CSV with a separate device summary. Confirm that a row contains vehicles for one interval, that counts are per direction, and whether timestamps mark the beginning or end. Cumulative totals, lane duplicates and per-axle event logs require conversion by the equipment software.
4. Save a UTF-8 JSON profile of up to 64 KiB. Treat operator and equipment identifiers as handover data. Use references suitable for sharing and keep credentials out of every source file.

## Legacy import example

This two-code rehearsal only demonstrates the file format. A field survey needs the [full agreed mapping](ITC_1_0_4.md), including every required counter column and explicit zeros.

These example values describe a rehearsal on Monday 11 January 2027. The project link is `F02-ATC-1` with `forward` and `reverse` directions. Its `mapping.tube_classes` is `{"car":"LV","truck":"HV"}`. Replace the example codes, references and planned date with the approved campaign details.

```csv
Site,At,Dir,Total,Cars,Trucks
F02-ATC-1,2027-01-11T00:00,1,5,5,0
F02-ATC-1,2027-01-11T00:00,2,5,1,4
```

Save the matching profile as `counter.json`.

```json
{
  "schema_version": 1,
  "link_id": "F02-ATC-1",
  "counter_model": "Demo",
  "serial": "T1",
  "operator": "Reviewer",
  "calibration_reference": "CAL-1",
  "clock_reference": "CLK-1",
  "interval_minutes": 15,
  "time_basis": "Dubai",
  "timestamp": "start",
  "columns": {"link":"Site","timestamp":"At","direction":"Dir","total":"Total"},
  "directions": {"1":"forward","2":"reverse"},
  "classes": {"Cars":"car","Trucks":"truck"},
  "expected_total": 10
}
```

The importer records four observations for this quarter, including the measured zero. Both directions total five vehicles each. Car and truck totals are six and four, respectively. The remaining 671 quarters still require evidence.

### Adapting the profile

| Setting | Meaning |
| --- | --- |
| `source_link` | Optional equipment code in the link column when it differs from `link_id`. Both the selected project link and CSV value must match their respective settings. |
| `columns.serial` | Optional header containing the counter serial number. Every row must match `serial` when configured. |
| `directions` | Map each equipment code to one configured direction. Include all planned directions. An absent direction stays missing in coverage. |
| `classes` | Map each class header to one raw tube code. Include explicit zeros. With project codes configured, all must appear exactly once. The separate project mapping controls the reporting categories. Preserve `UNKNOWN`. |
| `ignored_columns` | Optional list of extra header names, such as `["Comment"]`. All headers must be distinct and accounted for. Names and codes are case-sensitive. |
| `delimiter` | Defaults to comma. Also accepts semicolon or JSON `"\t"` for a tab. CSV must use UTF-8, with an optional byte order mark. |
| `date_format` | `iso` uses `YYYY-MM-DD`. Use `day_first` for `DD/MM/YYYY` or `month_first` for `MM/DD/YYYY`. A space or `T` separates date and time. |
| `time_basis` | `Dubai` means UTC+04:00. `UTC` converts to Dubai before scheduling. A supplied `+04:00`, `+00:00` or `Z` suffix must agree. Clocks must show whole minutes, optionally followed by `:00` seconds. |
| `timestamp` | `start` denotes interval start. For `end` the importer subtracts the interval before assigning the quarter. Midnight at the end of day seven can therefore represent the last interval. |
| `interval_minutes` | Allowed values are 1, 3, 5 and 15. Every included quarter must contain exactly one sample at each expected time per reported direction. The importer accepts out-of-order rows. It rejects partial quarters, duplicates and out-of-week data. |
| `expected_total` | Optional independent whole-file count. Set this from the equipment summary for the selected period. Every row must also reconcile to its own total. |
| `native_sha256` | Optional lowercase 64-character SHA-256 digest of the original device file. Requires the matching file on the CLI. |

Each count must contain one to nine digits. Negative numbers, blanks, decimal counts and subtotals fail validation. A profile can describe up to 128 source classes. Each file can contain up to 500,000 normalized observations. Split a large export only at complete quarter boundaries and keep separate native evidence for each CSV.

## Dashboard or CLI

For CSV-only imports, open **Live operations → Field cameras → HSR traffic survey → Import tube counts**. Select the link, the UTF-8 CSV and **Counter profile (optional JSON)**. Choose **Import counts** and inspect the interval count, vehicle total and updated coverage. The dashboard accepts up to 16 MiB of CSV.

For the CLI, run PowerShell in the project root. Replace `$homeHSR` with the existing private survey folder. The CLI accepts up to 32 MiB per CSV and 32 MiB per native file.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
$homeHSR = Join-Path (Get-Location) "data\hsr-rehearsal-01"
& $py @backend -c "import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest())" ".\counter.raw"
```

For paired evidence, enter that digest as `native_sha256` in the JSON and run the following command. For CSV alone, omit the digest field and the `--native` argument.

```powershell
& $py @backend scripts/hsr-survey.py import --home $homeHSR --link F02-ATC-1 --csv ".\counts.csv" --profile ".\counter.json" --native ".\counter.raw"
& $py @backend scripts/hsr-survey.py check --home $homeHSR
```

An exact replay with the same interpretation is safe. A changed profile, duplicate cell, reused native file on a second CSV or failed reconciliation rejects the whole upload. Original bytes, metadata and normalized observations commit together. Keep the original project intact and use a new project ID to correct an already imported interpretation. Fill a gap using complete missing direction quarters.

## Verify the handover

Use the [HSR export and verification commands](HSR_SURVEY.md#review-and-handover). The local survey database preserves the CSV, normalized rows, profile, audit and any paired binary. The ZIP includes the following evidence.

- `raw/tubes.json` records filenames, import time, digests and normalized row counts. Each profiled upload includes `counter.profile`, `counter.audit` and a metadata checksum. The audit records source row count, totals by class and direction, observed quarters per direction and the checksum of the normalized cells.
- `raw/tubes/<sha256>.csv` preserves the exact uploaded CSV bytes. `raw/tubes/<sha256>.bin` preserves any paired native bytes. The JSON includes the original device filename. Check both hashes against the offline originals.
- `raw/atc.csv` contains the normalized observations. Review `ATC.csv` and the workbook for missing and partial intervals. Each of the 22 planned links needs 672 complete quarters. With two directions that gives 29,568 direction intervals.

The checks detect inconsistent files, edits to the stored interpretation and damaged observations. The counters' clock and calibration references remain operator declarations. Review the underlying records and independently validate any correspondence between proprietary bytes and exported counts before signing off. A checksum alone cannot establish measurement accuracy or authenticity.

## Repeat the synthetic scale check

From the project root with the PowerShell variables above, run the isolated rehearsal.

```powershell
& $py @backend scripts/hsr-counter-check.py
```

The script creates a new `output/hsr-counter-checks/<uuid>` folder with a synthetic January 2027 plan, original fixtures, survey database, draft ZIP and `summary.json`. It checks 147,840 class observations, both directions on all 22 links, unique peak hours, hourly and daily totals, weekday and weekend averages, original file identity and package checksums. The draft retains approval and field evidence warnings. The rehearsal uses no active campaign, camera, physical counter or system clock adjustment.
