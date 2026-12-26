# HSR traffic survey field guide

Start with the [1.0.4 classification and field evidence guide](ITC_1_0_4.md). All reports require project-specific review.

Use the [HSR precision and repeat-crossing guide](HSR_ACCURACY.md), [weaving and independent counts](HSR_OD.md), [counter import guide](HSR_COUNTERS.md) and [draft submission checks](HSR_SUBMISSION.md) for the four HSR workflows. VS Code includes **Compare HSR Precision (90s and 180s, Windows GPU)**, **Rehearse HSR Counter Imports (22 synthetic links)** and **Assess HSR Delivery Package (draft)**. Run the GPU comparison by itself. Its source archive and original MP4 fixtures must be present locally.

Use **Live operations → Field cameras → HSR traffic survey** on the local owner dashboard. The normal field recorder still works without an HSR plan. A new plan starts disarmed. All exports are provisional until an authorized reviewer validates the equipment, class mapping, survey dates, evidence and deliverable format.

See [HSR capacity trials](HSR_CAPACITY.md) for parallel preparation, alternate detectors, worker recovery and Full HD simulation tasks for 8, 9, 10 and 22 cameras. The standard HSR register still assigns eight video sites and 22 tube links.

The production profile runs **three OpenVINO CPU detector requests, parallel preparation and batch-one UVH-26 inference**. It keeps tracking in frame order. The [field profile guide](FIELD_CAMERAS.md#choose-a-profile) covers upgrades, the previous two-request profile, comparison commands and optional batch-four trials.

## Start with an isolated rehearsal

Install the [field camera prerequisites](FIELD_CAMERAS.md). The CPU-only week simulation uses the backend environment. The clip and camera tasks also need the local OpenVINO and UVH-26 GPU environments, media tools and both road traffic demos. In VS Code select **Tasks → Run Task**.

| Task | Purpose |
| --- | --- |
| Rehearse HSR Week (accelerated, synthetic counts) | Creates a new folder under `output/hsr-weeks`. Checks 22 links, scheduled controls, restart, gap repair, duplicate uploads and ZIP integrity on a simulated clock. |
| Test HSR Clips (90s turning and 180s weaving, GPU) | Processes both full MP4s through the field engine with the production profile and example gates. Writes a fresh JSON result in `output/field-comparisons`. |
| Test HSR Cameras (2 simulated HD feeds, GPU) | Starts loopback publishers and a private field service, arms the pilot, interrupts one stream, holds the control database writer for ten seconds and verifies export. |
| Create HSR Survey Plan | Prompts for the survey Monday and creates a disarmed template in a new `data/field` folder. Existing folders are preserved. |
| Check HSR Survey Plan | Reads the selected field home and reports schedule, mapping, clock, site and coverage issues. |
| Monitor HSR Field Health (7 days, read only) | Records a minute-by-minute health log in `output/hsr-watch` for 604,800 real seconds. Run during the actual pilot. This task never starts a camera. |

Run GPU tests separately. The two demos show the same road and overlap in time. Their totals must stay separate. For eight short loopback feeds, use these commands in the project root.

```powershell
$py = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$backend = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
& $py @backend scripts/field-pilot.py --hsr --analysis --levels 8 --width 640 --seconds 4
& $py @backend scripts/field-verify.py "<pilot UUID>"
```

The pilot checks the dashboard profile and every processed segment against the requested settings. Use `--requests 2` to rehearse the previous production profile or `--requests 1` for serial detection. Measure queue drain and lag separately from recording FPS. These short runs cannot establish sustained fleet capacity.

## Prepare a private campaign

For a first installation, run **Create HSR Survey Plan** in VS Code. Enter the confirmed Monday in `YYYY-MM-DD` format. This task always targets `data/field` and refuses an existing folder. It creates `hsr.json`, `cameras.json` and `tube-header.csv`, with recording disabled and placeholder camera sources and gates.

If you already have a field directory, preserve it and create a new campaign folder. Use the PowerShell definitions above for these commands. The 2027 Monday below is a test date.

```powershell
$homeHSR = Join-Path (Get-Location) "data\hsr-rehearsal-01"
& $py @backend scripts/hsr-survey.py init --home $homeHSR --monday 2027-01-11
& $py @backend scripts/hsr-survey.py check --home $homeHSR
```

Use a dedicated field home for each campaign or changed geometry. Keep credentials, videos and exports on trusted local storage. The API and field service must use the **same** `ALAIN_FIELD_HOME` environment variable. Without it they use `data/field`. An environment variable set in one PowerShell terminal only reaches child processes of that terminal. For example, after stopping an existing dashboard and field service, start both tasks from a VS Code process with that environment, or set `$env:ALAIN_FIELD_HOME = $homeHSR` in each of two terminals and run `& $py @backend scripts/field-cameras.py` in one and `& $py @backend scripts/start-remote-dashboard.py` in the other. Define `$py`, `$backend` and `$homeHSR` in each terminal. Leave your established installation and its archive in place.

1. Edit `hsr.json`. Keep the figure-prefixed site IDs to disambiguate repeated labels. The template includes 22 ATC links, six TMC sites and two E311/E75 weaving sites. Configure the actual tube directions. Confirm `atc_start`, `tmc_tuesday`, `holidays` and school-term representativeness. Set `calendar_confirmed` only after review. Weekend dates require `adr_weekend` and `weekend_reference` and apply only to the two Figure 01 sites. Leave `pilot_start` null outside simulations.
2. In `cameras.json`, replace every sample RTSP address and gate. Set the archive drive, peak bitrates, capacity reserve and shift limit. Allow at least **three hours and three minutes** per normal window at the default traversal limit. For eight cameras at 8 Mbit/s each, the 48 base windows total 146.4 camera-hours including margins. That requires approximately 527.04 GB of video and 632.45 GB with the 20% allowance, plus the configured reserve. Allow separate space for the catalog, backups, temporary ZIP and downloaded copy. Arming checks the recording volume for the remaining schedule. The recorder checks each window again before starting.
3. Assign each junction one view that covers both ends of every counted route. Match `camera_id` and `site` exactly. Use `turning` with explicit routes or `weaving` with explicit pairs or all distinct admissible pairs. A gate uses a normalized `[x1,y1,x2,y2]` line, a unique name, a signed entry direction and an optional `entry`, `exit` or `both` role. Reversing endpoints changes signs. With a left-to-right horizontal gate, increasing image y crosses from negative to positive. Check each direction with visible test vehicles. Include slip roads and explicitly mapped U-turns where required.
4. Use synchronized markers and a reference clock. Supply at least three common events per camera to `& $py @backend scripts/hsr-calibrate.py markers.csv`. The CSV header is `camera_id,marker_id,recorder_at,reference_at,uncertainty_ms`. Times need explicit UTC offsets. Review the median correction and residuals, then copy the reported camera settings and specify a `calibration_id` tied to the signed gate plan. An offset is **added** to recorder time. The default internal screening limits are 100 ms uncertainty and 72 hours validity, subject to field confirmation. Every planned window must be covered. Recheck drift after any restart. Fixed corrections cannot repair a clock jump. Preserve the marker CSV and report with field records.
5. Run both configuration checks, start Field Cameras and open the HSR section. Select **Enable schedule** and confirm. The operator must explicitly authorize recording. Tuesday and Wednesday counting windows run from 06–09, 12–15 and 17–20 Dubai time. Recording starts `max_travel_seconds` plus 30 seconds early and stops 30 seconds after the window. With the default 120-second traversal, a 06–09 count records from 05:57:30 to 09:00:30 before correcting the recorder clock. Set the traversal limit to cover observed queues. Missing or interrupted entry footage can make the first quarter partial. A manual shift retains ownership. A manual stop prevents the same armed window from restarting. Disarming stops schedule-owned recording while the analysis queue drains. Restarting or restoring the service requires re-arming. Review coverage after an outage.

## Extend clock coverage for later dates

A single measured correction must cover an entire recording window including both margins. A Tuesday check can cover Wednesday and expire before the optional ADR weekend. The scheduler arms only through consecutive windows with valid measurements for every due camera. It disarms before the first uncovered window. Weekend dates currently use the same three windows as weekdays. Confirm those hours before enabling weekend work.

1. Keep the original camera settings in `cameras.json` unchanged once recording has begun. Retain the marker CSV, calibration output and field log for each later check. Recheck both Figure 01 cameras for weekend work.
2. Disarm the schedule and stop all cameras. In **HSR traffic survey**, open **Add a clock check for future windows**. Enter the camera, measured time in Dubai, correction and uncertainty in milliseconds, and a reference to the retained log. Review and confirm the entry. Each check must be later than the preceding measurement for that camera and may only affect future recordings.
3. Refresh the survey and inspect the checks for each window. Explicitly re-arm before the next recording opens. If the clock jumped during capture, preserve the footage, flag the affected interval and arrange a repeat under the agreed rules. A later measurement cannot repair that interval.

The project stores the checks under `clock_checks` in `hsr.json`. The latest applicable measurement governs the complete window. The same correction applies to segment times, gate events, movement entries and exits. The project export preserves the original camera settings in `handover/calibration.json`, the updates in `handover/plan.json` and the selected checks in the segment and event records. The marker files remain separate. Earlier pilot fixtures may use a baseline measured at the nominal start and remain simulations.

## Tube counts and class mapping

Install classified pneumatic counters and preserve their original files, calibration sheets, directions, time base and outage logs. Export UTF-8 CSV using the vendor software. This importer accepts quarter-hour counts. It does not read proprietary binaries or control the physical counters.

```csv
link_id,start_local,direction,vehicle_class,count
F02-ATC-1,2027-01-11T00:00:00+04:00,forward,CAR,12
F02-ATC-1,2027-01-11T00:00:00+04:00,forward,RIGID2,0
```

Under `mapping` in `hsr.json`, specify `tube_classes` from raw counter codes to the approved reporting codes, and `video_classes` for each retained video class. The CSV snippet shows two of the required rows. The following unapproved fragment uses the new draft defaults.

```json
{
  "mapping": {
    "video_classes": {"MC":"MC","CAR":"CAR","VAN":"VAN","BUS":"BUS","RIGID2":"RIGID2","RIGID3":"RIGID3","ARTIC3PLUS":"ARTIC3PLUS","OTHER":"OTHER","UNKNOWN":"UNKNOWN"},
    "tube_classes": {"MC":"MC","CAR":"CAR","VAN":"VAN","BUS":"BUS","RIGID2":"RIGID2","RIGID3":"RIGID3","ARTIC3PLUS":"ARTIC3PLUS"},
    "approval_reference": null
  },
  "tube_columns": {"vehicle_class":"vehicle_class","count":"count"}
}
```

Use `tube_columns` to map canonical keys to actual vendor headers. Enter a reference only after receiving an approved schedule of classes. Additional output categories require evidence that distinguishes them. A four-class detector cannot infer a finer class by renaming it. UNKNOWN remains unresolved. With no tube mapping the tool infers required labels from uploads, so a class missing everywhere cannot be detected. Check the vendor specification.

Select the exact link and upload one CSV per link through the dashboard, up to 16 MiB. The CLI accepts up to 32 MiB per file and 500,000 rows. Retain all zero cells explicitly, by direction and source class. A file replay is idempotent. A conflicting cell rejects the entire upload. Fill gaps with only the absent cells. If a source was wrong, preserve the original project and reimport corrected approved sources under a new project ID. Raw CSV and normalized cells stay in `surveys/<project_id>/tubes/hsr-atc.sqlite3` under the field home.

## Review and handover

- Each link has 672 scheduled quarters. Both directions and every expected class are required for complete coverage. Each video site has 72 base quarters. The site dashboard shows 14,784 link quarters and 576 video quarters across the full plan before movement expansion. A blank indicates unavailable measurement. A zero requires an observed zero or complete video coverage.
- Vehicle paths use ordered, direction-aware crossings from one uninterrupted camera track. Ambiguous gates, unmatched ends, invalid routes and expired journeys stay in quality records. The default maximum traversal time is 120 seconds. Tune it against observed queues. Gate observations and movement totals are different quantities. Separate cameras are not automatically linked. Use an independently checked manual OD survey where a complete trajectory is invisible.
- The final closed-track class supersedes earlier segment votes. After a shift closes and the queue clears, review participants, unknowns and conflicting evidence in Field cameras. Human labels are scoped to camera, shift, session and track, with source checksums and revision history. Mark unclear vehicles UNKNOWN. Before submission, have a second reviewer independently count a representative sample across sites, periods and classes. Reconcile differences against video, including missed or duplicated paths. Model accuracy requires labeled examples.
- The exit-gate instant determines the Dubai quarter. The end of each 15-minute interval belongs to the next one. The handover flags assignments whose measured timing uncertainty spans a boundary. Check these manually. Gaps, overlapping timestamps and missing calibration prevent a complete video interval. OD shares are withheld for incomplete origin groups. Inspect unmatched paths separately even when timing coverage is complete.
- Stop recording, drain the queue and refresh. Download the project ZIP, optionally including raw video. The ZIP contains `survey.xlsx`, CSV returns, `class-map.json`, `quality.json`, `manifest.json`, raw uploaded counts, video events, gate observations, calibration settings, segment inventory, reviews and coverage. MP4s include whole segments and may contain lead-in or trailing frames. Confirm permission before distributing any footage. The exporter excludes private RTSP configuration. Independently check the client template before submission.

```powershell
& $py @backend scripts/hsr-survey.py import --home $homeHSR --link F02-ATC-1 --csv ".\counts.csv"
& $py @backend scripts/hsr-survey.py export --home $homeHSR --destination ".\hsr-draft.zip"
& $py @backend scripts/hsr-survey.py verify --zip ".\hsr-draft.zip"
```

Use `--media` for raw recordings. Keep backups local. Use the offline [backup and restore instructions](FIELD_CAMERAS.md) and a new restore destination. Backups include private camera credentials, the plan, count imports, reviews and sealed recordings. Compare checksums and re-export before accepting recovery.

## Acceptance over seven real days

Start the read-only watch task before field operations and keep the machine awake. It samples recording state, backlog, failures, disk headroom, heartbeat and missing scheduled cameras. A nonzero exit means alerts or incomplete coverage. Compare daily physical counter logs, clock checks and independent counters with the final imported cells. A host heartbeat alone cannot validate a tube installation. Repeat missing periods as agreed. Record actual restart, disconnect and restore results. The accelerated exercise validates software logic only.

## Keep originals on one drive

For a working draft, select **Reports and verified video index**, then **Verify and download index**. The exporter reads each sealed MP4 and checks its SHA-256 against the catalog. The ZIP contains reports and a relative file index. Keep the original recordings and catalog intact. Moving the ZIP alone does not deliver the video or provide a backup.

To verify again, run `scripts/hsr-survey.py verify --zip <draft.zip> --recordings <absolute-recordings-folder>` in the workstation backend environment. A missing or changed original fails verification. Use the full video option for a self-contained delivery and check its separate space estimate. A verified video index cannot satisfy a requirement to submit the original footage.
