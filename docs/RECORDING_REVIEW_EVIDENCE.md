# Extract recording evidence without changing a Studio run

For a completed or stopped imported recording, wait for Studio to finish saving and open its report preview. Studio must have reconciled the full trajectory and the worker log. Find the run UUID in the exported workbook's Provenance sheet or in the recording package manifest.

Run this command from the checkout root in PowerShell. Replace the example UUID and frame numbers with values from your recording. The `frame_before` and `frame_after` columns in `measurement_events.csv` identify frames around a configured crossing.

```powershell
$run = 'c51c179b-81d0-4e96-96db-f40229992ead'
& '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/export-recording-evidence.py --run-id $run --frame-id 1 60
```

Select up to 100 distinct accepted frame IDs. The command copies the exact JPEG bytes emitted by the worker. These are preview frames, which may have different dimensions or compression from the source video. No detector, camera or database is started. Each invocation creates a new directory under `output/vision/review-evidence`. The manifest preserves the session, camera, source timestamps, tracker objects and checksums. Treat the output as local traffic footage.

Add `--archive` for a gzip copy of the complete worker log, or use it without `--frame-id` for the archive alone. The utility verifies the original video, compact trajectory, receipts and full worker log against Studio's saved projection. It decompresses the archive and checks SHA-256 again before publishing. Missing, ambiguous or changed evidence blocks publication. A match establishes consistency with the saved projection. It cannot authenticate the initial capture or validate the classifications.

**Keep the original run intact.** The resulting package is an additional copy. It cannot replace `worker.ndjson`, the retained MP4, the database or the playback cache. Budget time for a full scan of the recording and free space for the selected output. A temporary check on the existing recordings produced these results.

| Recording | Frames | Worker log bytes | Gzip bytes | SHA-256 after decompression |
|---|---:|---:|---:|---|
| 90 seconds | 2,251 | 116,550,492 | 83,801,582 | Matched |
| 180 seconds | 4,501 | 239,270,039 | 171,991,974 | Matched |

## Reading the recording and study reports

The Studio measurement report includes `minute_coverage.csv` in addition to the quarter-hour coverage table. It counts observed microseconds in each elapsed minute. A gap affects only the minutes it overlaps. Incomplete spans keep observed event counts as lower bounds and suppress overall class totals. Turning summaries and diagrams in study packages separate camera and configuration identities. Prototype class tables identify operator entries, automated walkthroughs, synthetic fixtures and unreviewed records separately. The selected review revision remains frozen.
