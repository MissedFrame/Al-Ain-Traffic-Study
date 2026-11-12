# Offline event time and evidence diagnostics

File analysis uses the original presentation timestamps (PTS × time base), measured relative to the first decoded frame. Supply an explicit timezone-aware `--offline-origin` when using `vision/worker.py --input-file`. Use `--offline-origin-kind test` when the original recording date is unknown. A `recorded` declaration is provenance, not permission or study approval. Missing, repeated, backward or unrepresentable presentation timestamps fail the run instead of silently inventing time. Variable frame-rate gaps remain intact.

`--realtime` paces file delivery by those source offsets. Every file frame is retained. A slow pipeline can fall behind; its processing lag and achieved rate must be reported rather than called real-time success. The ordinary live RTSP reader retains its existing ingest-clock semantics and newest-frame policy. Neither a file flag nor importing the worker opens a USB camera.

Frame `timestamp` is event time used by the tracker and database. The API adds `received_at` from its own receipt clock. The dashboard uses receipt time for preview freshness, falling back to event time only for legacy messages without that field. Existing server monotonic progress/expiry clocks remain separate. A historical file can therefore display a fresh preview while its events retain their historical or explicitly simulated calendar assignment.

The standard isolated integration check remains available through the existing managed Python bootstrap:

```powershell
& '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/validate-offline-pipeline.py
```

It uses an explicitly declared test origin and a disposable PostgreSQL schema. It does not open the USB camera. Historical executed harnesses retain their original source and semantics; a current file-worker invocation needs the new explicit origin argument.

## Bounded quality sidecar

`scripts/analyze-track-quality.py` reads retained JSONL observations without images. It does not run a detector, change an ID, gate, threshold or authoritative event, or write PostgreSQL. Example using the retained short-clip packet:

```powershell
& '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe' -I -S scripts/run-python.py --venv backend/.venv -- scripts/analyze-track-quality.py --observations output/vision/traffic-video-turning-2026-11-10/observations.jsonl --configuration output/vision/traffic-video-turning-2026-11-10/test-manifest.json --output output/quality-review.json
```

The output must not already exist. Omit configuration for generic clipping/gap/label-transition diagnostics without turning geometry. With a configuration, a separate replay of the existing public geometry engine explains model-completed and unfinished paths; it does not replace saved counts or physical review.

The default limits are 512 active source tracks, eight sessions and 128 retained samples. Frame lines are bounded to the existing 2 MiB protocol size. Five seconds is only the sidecar's inactive-history retention; it does not alter tracker or counting continuity. Capacity evictions and sample truncation are explicit. Exact frame-number replay is ignored for diagnostic geometry; the tool does not authenticate every old replay payload.

Counter units are explicit: repeated edge-touch observations can belong to one vehicle, and source-track records can be tentative or fragmented. Endpoint/edge flags are proxies. An unfinished model path is not a missed physical vehicle. Four certain reference matches and two unscored events do not establish overall accuracy, nor do they establish two false positives. Dataset permission, taxonomy acceptance and independent field evaluation remain separate prerequisites.
