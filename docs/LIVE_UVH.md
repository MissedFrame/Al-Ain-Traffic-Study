# Live vehicle classes on the host camera

See [live profile comparison and vehicle review](LIVE_PROFILES.md) for the opt-in rectangular detector, CPU scheduling, provisional second opinions and offline labeling workflow.

The optional UVH-26 preview adds provisional vehicle classes to **Live operations**. It works with one registered host camera in the combined dashboard. Browser cameras, visitor uploads, recorded-video runs and approved assessments keep their existing workflows.

## Use the dashboard

1. Use the serial OpenVINO CPU profile with the motion tracker and 640 input. The separate 1280 profile requires matching weights and has no real-time performance guarantee. This checkout already has the separate CUDA classifier runtime. For a fresh installation, follow [source checkout setup](SOURCE_CHECKOUT.md) and use **Set Up Local Review Studio** with the CUDA classifier.
2. Run **Start Al Ain Dashboard** once in VS Code. If the old API is already running, stop its task through **Tasks → Terminate Task** before relaunching. Open [Live operations on the local dashboard](http://127.0.0.1:8000/). Select the registered viewpoint and configure counting lines or turning gates while stopped.
3. Enable **Live class estimates (UVH-26)** and choose **Start capture + analysis**. Only this second action starts capture. The option starts off after an API restart. Recording is a separate choice.
4. Check **Tracked output**, image age, skipped frames and GPU samples per second. During GPU warm-up, CPU detection, tracking and configured counts continue. The live track list pairs the detector label with a provisional estimate and evidence count. Only confirmed motor vehicles on the current analyzed image appear. The relay video can have a different delay.
5. Select **Stop all**. Check for unfinished work, rejected updates, storage errors and pending writes. Select **Download provisional report (ZIP)** after both stores finish. The [review export instructions](LIVE_UVH_EXPORT.md) cover earlier sessions and watermarked diagnostic exports. To return to CPU-only capture, clear the checkbox while stopped.

### Experimental tracking options

Change these settings while stopped. They reset with the API. Keep them off for a calibrated speed or approved classifier workflow.

- Draw a finite divider only along a visible physical barrier for the registered camera. Match the exact viewpoint, leave openings free and clear the line after a camera move. Starting a different camera with a saved divider is blocked. The demo coordinates apply only to the bundled videos.
- Vehicle continuity checks predicted overlap and competitors. A sustained bus/truck label change can bridge up to 200 ms. A switch between car and bus or truck requires at least six prior observations, a unique predicted overlap of at least 70% and a gap no longer than 120 ms. The original detector label remains available on the worker observation.
- Limit annotated previews to 10 Hz to reduce JPEG traffic. Tracking and the passage writer receive every processed observation. The dashboard pairs each preview with the observations from that image. Decoder replacements can still cause gaps.
- Before a long capture, run the recorder preflight described in [Plan recorder storage](LIVE_UVH_EXPORT.md#plan-recorder-storage). For retained Studio runs, see [verified evidence extraction](RECORDING_REVIEW_EVIDENCE.md).

### Picture checks and timing

The worker samples the original image before annotations, including when the dashboard skips a JPEG. The host warns after 400 ms of near-black or near-white frames, one second of a solid interior band across the image, or two seconds of repeated grayscale thumbnails. The probe retains a single 96 by 54 thumbnail in memory. These are camera-wide warnings. A still scene can trigger a freeze alert and a partial obstruction can escape detection.

Look at the flagged 15-minute UTC intervals before accepting a low count. A return to normal clears the current warning and keeps the earlier affected time. The history shows up to 96 affected intervals per session. Reported picture loss excludes gaps over 500 ms and resets its duration threshold across a gap or timestamp epoch change. The rules do not impute vehicle classes, fill in missing crossings or certify that other intervals were fully observed.

Live observation time is anchored to UTC on the first decoded frame of each connection and advances with a monotonic performance counter. This preserves elapsed time across host clock adjustments and real pauses. A correction to the host's wall clock during capture can leave absolute event time offset until reconnect. Camera presentation timestamps remain independent. The local replay harness uses the same performance counter in both processes to measure decode-to-host delay.

With live continuity enabled, the tracker suppresses exactly coincident motor detections when starting tracks and guards against a returning heavy vehicle taking a strong match from another trajectory. Existing tracks and merely adjacent boxes remain separate. The counting line still requires observations within its configured time limit.

### How to interpret the numbers

| Reading | Meaning |
| --- | --- |
| LV, MV, HV, MC | Light, medium, heavy vehicle or motorcycle. An estimate may change as more views arrive. |
| Pending | The current track has insufficient evidence for a decision. New tracks can appear before their first GPU sample. |
| Unknown | Evidence was weak, ambiguous or conflicted with the detector. Leave these for review. |
| Unavailable | The saved event has no eligible journaled estimate, including an ambiguous source timeline. A busy or unavailable GPU can leave gaps. |
| Skipped frames | A newer source frame replaced one waiting for CPU processing. These gaps can affect tracking and counts. |
| Dropped samples | A selected image was skipped by the classifier. CPU tracking and the crossing engine still process their own frames. |

Track IDs are local to one session. A single vehicle can receive more than one ID. A crossing is a separate event and a turning movement is a separate measure again. A late class update can change the class column of a saved event while its time, direction, 15-minute interval and total stay fixed.

## Run a simulated camera

Run **Test Live Analysis (90s + 180s simulated camera)** in VS Code. The task plays each local demo once with CPU tracking and once with tracking plus CUDA. This task applies the demo-only divider, bus/truck continuity and 10 Hz preview cap to both modes. Allow about ten minutes. No dashboard, physical camera, relay, recording import or survey database is needed. Close competing GPU analyses first. The task prints the run folders and throughput comparison in the terminal.

Files must be present under `output/vision/road-traffic-demo/` as `road-traffic-demo-first-90-seconds.mp4` and `road-traffic-demo-first-180-seconds.mp4`. The simulator verifies the expected last frame and pace. It uses native presentation timestamps, the live one-frame queue and the selected frame's original pixels. It warms the models before timing. It never invents a recording date or sends these inputs into host capture.

From PowerShell at the repository root, these commands exercise the full repeated comparison, a short slow-classifier test and a real API restart test respectively.

```powershell
$python = '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
$backend = @('-I','-S','scripts/run-python.py','--venv','backend/.venv','--')
& $python @backend scripts/replay-live-analysis.py --mode paired --seconds 90 180 --repeat 3
& $python @backend scripts/replay-live-analysis.py --mode overload --seconds 90 --limit 180
$env:ALAIN_TEST_LIVE_GPU = '1'
try {
    & $python @backend -m unittest discover -s backend/tests -p test_live_uvh_integration.py -v
} finally {
    Remove-Item Env:ALAIN_TEST_LIVE_GPU
}
```

Each simulation creates an isolated `output/vision/live-replays/<session>/` directory. It contains a summary, a metadata trace without JPEGs, crossing records and a worker log. CUDA runs also journal revisions locally. Use `--mode gpu --hz 5` for a lower sample rate comparison. The mock overload detector deliberately has no class predictions. The [review checker](LIVE_UVH_EXPORT.md) can pass a completed trace through the real persistence and export code in a disposable database.

## Implementation and boundaries

- The host process reads the relay once. After tracking, a separate process scores selected original images with UVH-26 RT-DETRv2-S. It uses one CUDA request in flight and one replaceable pending frame. Admission is limited to one candidate per 100 ms of source time. A queued image expires after 300 ms. A busy GPU, missing runtime or failed inference leaves CPU tracking active. Stop and restart after the GPU becomes available. The GPU reservation coordinates participating processes in this checkout only.
- The worker matches detections against competing confirmed boxes, retains up to 128 views per track and requires at least three supporting views, separated by 200 ms, spanning 500 ms, with at least two-thirds agreement and the existing conflict checks. It uses evidence seen so far. Saved recordings can revisit earlier frames. Exact class agreement between these paths is not expected.
- The local API accepts a strict boolean `enabled` at `PUT /api/analysis/live-classes` while stopped. `GET` returns a bounded snapshot independent of the image cursor. The host checks the model, policy, session, epoch, frame, source time, confirmed observation and revision. It clears stale display state on restart and source loss. The UI requests changed tracks with `after_session` and `after_revision` and requests `totals_only=true` on Counts. A session change, stale response or expired cursor triggers a full refresh. Optional PUT fields include `camera_id`, `divider`, `continuity` and `preview_hz`.
- The separate `data/live-uvh.sqlite3` journal stores class revisions. Host PostgreSQL remains authoritative for events. Interactive summaries accumulate event counts per track, then move only affected counts after a revision. A late insert rebuilds the affected event kind. Frozen reports read events in batches under a consistent database snapshot. Large packages still require memory proportional to event count. Export checks the closed session, accepted frame watermark and final journal receipt. Provisional classes never overwrite operator reviews or become approved survey data.
- The [simulated validation report](LIVE_UVH_VALIDATION.md) covers the two local clips. Physical camera timing, browser presentation latency, longer recording rollover, field accuracy and independent manual counts still require site testing. The [implementation plan](LIVE_VIDEO_ANALYSIS_PLAN.md) describes later phases.
