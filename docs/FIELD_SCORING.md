# Score an independently labeled field shift

Use [field closeout](FIELD_CAMERAS.md) to download a single camera's shift ZIP. This offline scorer needs a **complete independent human passage list** and a separate event-linking file. Model output, review queue labels and corrections made in the dashboard cannot serve as independent ground truth.

1. Read the camera, shift ID, line and UTC bounds from `manifest.json`. Use the full interval from `start_utc` inclusive to `end_utc` exclusive. A legacy export without a distinct shift or counting line is ineligible.
2. Have an observer label every physical crossing before viewing predictions. Include repeated real crossings as separate passages with unique IDs. Keep these data apart from training and threshold selection. If gaps prevent complete observation, obtain independent coverage before scoring.
3. Freeze the human list. Have an adjudicator compare the footage to the event keys in `events.csv`. Assign one disposition to **every** predicted event. The script never infers a link from the closest timestamp. Select the primary event independently of the predicted class.

### Prepare an independent count

Use **Prepare Independent Passage Count (closed field shift)** in VS Code. Supply the field project folder, camera, named shift and a new folder outside the project and its recording archive. The command copies all of that shift's original video and checks each file against the archive. Keep the folder private and allow enough disk space for the media and the recording reserve. You can also run this example from the repository root with your own project and shift identifiers.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $py -I -S scripts/run-python.py --venv backend/.venv -- scripts/field-reference.py --home .\data\field --camera cam05 --shift trial-7 --destination .\output\observer-trial-7
```

The preparation tool checks for gaps and overlaps at every clip boundary. It allows up to one microsecond of clock rounding. Investigate a rejected interval, unreadable recording or failed media verification before accepting a count. Reserve unseen shifts for a final accuracy evaluation.

Give the observer only the resulting folder. Keep all MP4 files next to `index.html`.

1. Open `index.html` locally. Check the camera, time and yellow counting line. Choose **ITC detail · draft** (default) for a detailed count or **Legacy field groups** for a historical comparison. Use one scheme for the entire shift. Play the clips in order and inspect both sides of each boundary.
2. Pause when the bottom center of a vehicle crosses the yellow segment. The plus and minus signs indicate the two sides. Choose the direction and click the vehicle class. Use **UNKNOWN** for an unclear class. Count genuine return trips separately. **Undo last** removes the latest entry.
3. Select **I reviewed this entire clip** after checking each clip, including clips with zero crossings. The clip selector marks reviewed clips with a check. Adding or undoing a passage reopens its clip for review.
4. Use **Save draft CSV** during a long review. The draft includes an extra `draft_status` column so the scorer rejects a partial list. It is a backup for manual reference only. The offline page keeps its working state in memory and cannot reload a draft.
5. After reviewing every clip, select **I independently counted all crossings in this shift** and choose **Save final CSV**. The final filename ends in `-reference.csv`. Use this file for scoring.
6. After each download, open the file and verify the camera, shift, entries and row count. If the file is missing, retry the download. Select **I checked the downloaded file** only when verified. The page requests a browser warning on exit until you confirm. Freeze the verified final list before adjudication.

### Input CSVs

Use UTF-8, the exact headers below and the same camera and shift for every row. The following examples are synthetic.

`reference.csv` contains one row per true crossing. Use ISO UTC timestamps and the line's `negative_to_positive` or `positive_to_negative` direction. A human may identify a passage without knowing its class.

- Detailed references use `MC`, `CAR`, `VAN`, `BUS`, `RIGID2`, `RIGID3`, `ARTIC3PLUS`, `OTHER` or `UNKNOWN`. See [review guidance](WINDOWS_WORKSTATION.md#review-decisions). Use `UNKNOWN` when the required evidence is missing.
- Broad field references use `LV`, `MV`, `HV`, `MC`, `3W` or `UNKNOWN`. The three-wheeler review group stays unresolved in detailed ITC scoring. The example below uses this scheme.

```csv
camera_id,shift_id,reference_id,crossed_utc,direction,human_class
cam01,trial-7,pass-101,2026-01-04T07:00:01Z,negative_to_positive,HV
cam01,trial-7,pass-102,2026-01-04T07:00:05Z,positive_to_negative,UNKNOWN
```

`links.csv` contains each exact `session_id,track_id,crossing_index` once. Use `primary` for the sole credited event on a passage. Use `duplicate` for additional detections of the same passage and `spurious` with an empty reference ID for false detections. A reference without a primary event counts as missed. Every duplicate must share a reference with a primary event.

```csv
camera_id,shift_id,session_id,track_id,crossing_index,reference_id,relation
cam01,trial-7,session-a,15,1,pass-101,primary
cam01,trial-7,session-a,20,1,pass-101,duplicate
cam01,trial-7,session-a,21,1,,spurious
```

### Run from the project root

Use the declaration flag only after confirming completeness and independence. The script can check consistency, but it cannot verify an observer's independence or detect omitted human passages.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
& $py -I -S scripts/field-score.py --package .\shift.zip --camera cam01 --shift trial-7 --reference .\reference.csv --links .\links.csv --complete-independent-reference
```

For detailed scoring append `--taxonomy itc` to the command and supply the matching detailed reference file. This reads `itc_events.csv` from a new shift ZIP and rejects broad labels. Both event files describe the same crossings and use the same linking keys. Score them separately.

The command prints JSON to standard output. It verifies the event SHA-256, row count, scope and directional totals against the ZIP manifest and records input hashes. A matching digest alone does not authenticate who created the ZIP.

- Passage precision divides primary matches by all predictions. Duplicates and spurious predictions reduce precision. Recall divides primary matches by all references. Human `UNKNOWN` passages still count for detection and direction.
- Read `automatic` for unassisted results. Each class's recall includes missed and unresolved known references in its denominator. Precision counts spurious and duplicate predictions of that class against it. Primary links to human `UNKNOWN` are excluded from class precision and recall. Direction errors are scored separately.
- `class_accuracy_on_known_matched` is conditional on a primary match and a known human class. An unresolved prediction on that population counts as incorrect. The confusion matrix also shows missed, duplicate and spurious events. Undefined ratios are `null`.
- `classification_coverage_on_known_references` gives the share of known reference passages with a resolved primary prediction. `correct_fraction_on_known_references` gives the share with a correct primary prediction. Both denominators include missed passages with known classes.
- `assisted_including_human_reviews` measures effective labels after operator revisions. Do not attribute those results to the model. The output remains provisional. Synthetic tests establish scoring behavior only.
