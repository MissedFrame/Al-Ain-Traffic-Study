# Export a provisional live classification review

For imported Studio recordings, use the [recording evidence utility](RECORDING_REVIEW_EVIDENCE.md) to extract saved frame JPEGs or produce a verified archive.

Use this command for a **stopped host camera session** with live estimates enabled. This is a separate review package. It cannot certify field accuracy, recover skipped frames or publish automatic decisions into approved study reports. A standalone paced replay has no host database session and cannot feed this export.

1. In Live operations, stop the camera and wait for pending writes to finish. Check for dropped or conflicting updates. Preserve those warnings with the review. The exporter can only include what reached storage.
2. Before starting another session or restarting the server, run the following in PowerShell from the checkout root. It reads the most recent stopped session IDs from the local host dashboard and writes to a new directory under `output`.

```powershell
$last = (Invoke-RestMethod 'http://127.0.0.1:8000/api/analysis/live-classes').last_run
if (-not $last.session_id -or -not $last.camera_id) { throw 'Select a closed host session with live estimates.' }
if ($last.storage.pending -or $last.storage.error) { throw 'Wait for storage to settle and check the dashboard.' }
$output = Join-Path 'output/live-uvh' $last.session_id
& '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/export-live-uvh.py --camera-id $last.camera_id --session-id $last.session_id --output $output
```

For an earlier session, pass the complete saved camera and session UUIDs directly. The dashboard keeps the last run in memory. Restarting the server clears that shortcut. A new export requires a new output directory. The command reads the configured host PostgreSQL database in a repeatable, read-only transaction and the local `data/live-uvh.sqlite3` journal in a separate read-only snapshot. Use `--journal` only to select a matching saved journal.

In Live operations use **Download provisional report (ZIP)** for the last closed session. The default export requires a closed PostgreSQL session and a completed journal for the same camera and session. If the recorder or classifier was interrupted, check the terminal error and storage counters. To inspect a partial or legacy journal, append `--allow-incomplete`. The package is marked **INCOMPLETE** in the PDF, workbook, CSV files and manifest. A missing journal or open PostgreSQL session still blocks export.

Each newly closed journal records a SHA-256 checksum of the session and camera IDs, model and policy, tracking settings, every saved revision in order and the final receipt. The dashboard checks this session before enabling download. The exporter repeats the check in the same SQLite snapshot it uses to select labels. It blocks a checksum mismatch even with `--allow-incomplete`. Earlier journals without a checksum remain available only for incomplete review. A checksum can expose lost or changed records, but someone with write access could replace both the records and the checksum.

## Reading the files

- `snapshot.json` freezes event IDs, timestamps, geometry hashes, frame coverage and the latest eligible revision for each event track. It includes the policy and model hashes. The source records remain unchanged.
- `events.csv`, `events.xlsx` and `events.pdf` share the same table and snapshot hash. Session rows count all saved events of each type. Interval rows subdivide them by 15-minute UTC start, line or turning configuration and direction. A passage uses crossing time. A turn uses entry time. Never add session totals to interval rows or combine passage and turn volumes.
- Coverage rows report analyzed frames per geometry and quarter, including quarters with no events. Multiple geometries can see the same frame. Missing coverage is not evidence of zero traffic. A stop or disconnect can leave a partial interval.
- The three columns after the original count fields are `picture_issues`, `impaired_ms` and `max_gap_ms`. Session rows show the overall values. Affected interval rows show local warnings and the longest gap over 500 ms. Camera-wide values repeat across geometries and directions, so do not sum those rows. A `quality` row flags an interval with no count or coverage row. It leaves counts blank.
- The PDF gives the longest source gap and estimated picture loss on each page, with an additional table when flagged intervals are available. A verified class history establishes that the stored updates matched their receipt. A frozen or obscured camera still needs review.
- `event_details.csv` contains one row per passage or turn with its event ID, original UTC instant, camera, site, geometry, direction, track ID, stable observed label, selected revision, reason and evidence timing. Replays retain the raw label from the confirmation frame separately in `detector_label_at_confirmation`. The same track can appear more than once. Replay traces may provide `class_at_confirmation`, the estimate available when the tracker confirmed the crossing. Live sessions leave that column blank. The `study_class` column uses the latest eligible saved estimate.
- `review_queue.csv` contains UNKNOWN, PENDING and UNAVAILABLE estimates. Simulated runs also flag opposite-direction IDs and distinct IDs within 200 ms and 3% of image width in the same direction. The flags apply to the track, so inspect each crossing before adjusting a count. No flag deletes a crossing. A header-only file means there were no flagged saved events. A reviewer can use the session, event and track IDs to locate evidence.
- `manifest.json` lists SHA-256 hashes for all six other files, event and review-queue counts, measurement availability and journal completeness. Keep the manifest alongside the package. File hashes can detect changes but cannot verify camera clock accuracy or human labels.

The class columns distinguish light vehicles (LV), medium vehicles (MV), heavy vehicles (HV) and motorcycles (MC). Pending means a decision was still open at the snapshot. Unknown indicates insufficient or conflicting evidence. Unavailable means no saved vote matched, or evidence crossed a media-clock reset. Each event belongs to one class bucket only. An event can receive a later class without changing its original timestamp.

The summary identifies a missing line or turning setup as `unconfigured`. It displays blank totals when a configured geometry has no recorded frames (`no_coverage`) or only some configured geometries have frames (`partial`). A recorded zero requires observed frames. Even `observed` cannot establish uninterrupted coverage. Completeness refers to recorded classification revisions and the available final frame watermark. PostgreSQL closure time is the server's session-close time, which can differ from the last video frame.

The exporter reads all session events, checks their exact quarter, geometry, direction and class against the totals, and writes the event files separately from the summary workbook. Export memory and local disk use grow with event count. The separate SQLite journal never writes to operator or approved study classification tables.

## Plan recorder storage

Run the following check before a long capture. It reads the free space on the project drive and checks the recorder's minimum reserve, total byte limit and segment byte limit. This command creates no recording and opens no camera.

```powershell
$env:Path = "$(Join-Path (Get-Location) '.toolchain/ffmpeg/bin');$env:Path"
& '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/study-record.py preflight --bitrate-mbps 4 --max-seconds 259200 --segment-seconds 300 --min-free-bytes 10737418240
```

Replace `--bitrate-mbps 4` with `--sample output/vision/road-traffic-demo/road-traffic-demo-first-90-seconds.mp4` to estimate the rate from a local file. Samples include all container bytes. Use a representative recording or the expected camera bitrate for planning. The example reserves 10 GiB and includes a configurable 20% estimate margin (`--margin-percent`). At 4 Mbps, 72 hours needs an estimated 155.52 GB including that margin. This exceeds the recorder's default 64 GiB media guard. Set the same intended `--max-bytes` and `--max-segment-bytes` on the preflight and recording commands. The check never changes those limits. Exit code 0 means estimated fit, 2 indicates a blocker or argument error, and 1 indicates failed inspection. Keyframe delays, variable bitrate and concurrent writes can change the actual result.

## Check saved simulation traces separately

On Windows with the bundled PostgreSQL tools, use full GPU replay UUIDs from `scripts/replay-live-analysis.py`. Run the following in the checkout root, substituting the two IDs printed by the replay task.

```powershell
& '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/check-live-review.py <90-second-session-uuid> <180-second-session-uuid>
```

This check starts and verifies a temporary loopback-only PostgreSQL instance. It uses synthetic camera identities, the replay counting line, the production track writer and the saved frame and class messages. It requires matching timestamps, directions, IDs and final class assignments for every saved crossing. It also checks the number of journaled revisions and analyzed frames. The command shuts down its temporary database and writes **TEST ONLY** review files to `output/vision/live-replays/<session>/review-export`. Repeated tests use a new suffix. The check verifies storage and export consistency, independently of replay timing. It cannot measure live write throughput or validate classes against ground truth.
