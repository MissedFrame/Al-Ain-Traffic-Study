# Dual-stream camera commissioning

Use this procedure to check the cameras assigned to one Windows workstation campaign before relying on a full-day recording. It produces separate results for **capture** and **live analysis**. For a 22-camera deployment, run all 22 actual cameras together in the same qualifying watch. A successful simulation or short trial remains a rehearsal.

## Prepare the site

1. Choose the correct campaign in [Field Cameras](FIELD_CAMERAS.md). Verify the physical camera, lane coverage, direction and counting geometry for each ID. Check both views in daylight and after dark. Confirm the field power supply and wired camera network with the site team.
2. Configure a unique private RTSP or RTSPS main stream and secondary stream per camera. Use H.264 at 1920 × 1080 and 25 FPS for the main stream. Set each camera's true maximum bitrate. The secondary stream must deliver decodable, timestamped video. A smaller preview such as 320 × 180 at 5 FPS is sufficient for this check.
3. Record a calibration ID, counting line or movement gates, measured clock offset, time-zone-aware observation time and uncertainty. The readiness check uses a 100 ms uncertainty limit and 72 hours of validity through the end of observation. Recheck clocks before the shift. The software reads your measurements and cannot verify clock accuracy, calibration, vehicle labels or physical camera origin by itself. Apply any additional [HSR survey](HSR_SURVEY.md) requirements separately.
4. Plan an authorized recording window longer than the observation. A 24.25-hour shift allows 15 minutes around a 24-hour observation. The physical check requires at least 60 extra seconds or two segment lengths, whichever is longer. Leave enough time to start recording, verify every preview and wait for sealed clips.
5. Check storage for the **entire authorized shift**. The estimate adds 20% to the configured peak main-stream bytes, then adds the free-space reserve. Ten cameras at 8 Mbps each for 24.25 hours need 1,047,600,000,000 bytes before the reserve. Allow separate space for databases, exports and backups. The check reserves no space and deletes no recordings.

## Installed Windows workstation

Open **Maintenance** with an operator, lead or administrator account. Use the same local campaign folder containing `cameras.json` throughout. Save each JSON report in a private local directory outside the campaign and recording archive. Each action is audited.

| Action | What to do |
| --- | --- |
| **Camera preflight** | Review storage, shift limit and media tools. This step opens no camera connections. |
| **Dual-stream check** | Select the campaign and report destination. Choose **Yes** only after verifying every stream belongs to an authorized physical camera. Choose **No** and confirm the simulator prompt for loopback sources. **Cancel** makes no connection. |
| **24-hour monitor** | First start the desired recording and analysis in **Field controls**. Wait for a sealed clip and active preview on every camera. Start the monitor within an hour of the completed check. Confirm physical sources again for a field run. **No** runs an unconfirmed observation. Keep the computer awake and the monitor open. |
| **Assess reports** | Choose the same campaign, the dual-stream check JSON, then the completed watch JSON. Select a fresh destination. This step reads local evidence and never contacts cameras. Use the assessment for the final result. |

The active check reads both streams directly over TCP using the pinned CPU decoder. It samples three seconds of video per stream with up to two camera pairs at a time. Run it before recording to avoid extra camera sessions during capture. It keeps measurements only. The monitor and assessment never start, extend or stop recording. End recording separately through the authorized controls.

## VS Code and PowerShell

From the project root, select the intended campaign and an existing private report directory. Use fresh file names for each attempt. These commands assume the local Python environments, media tools and pinned runtime are installed.

```powershell
$python = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$runner = @("-I", "-S", "scripts/run-python.py", "--venv", "backend/.venv", "--")
$campaign = (Resolve-Path -LiteralPath "data/field").Path
$reports = (Resolve-Path -LiteralPath "D:\CameraChecks").Path
& $python @runner scripts/desktop-endurance.py preflight --home $campaign --report "$reports\plan.json"
```

Only after the field team has confirmed all physical streams, run the active check.

```powershell
& $python @runner scripts/desktop-qualify.py probe --home $campaign --physical-confirmed --report "$reports\probe.json"
```

Review the result. Start the approved recording separately and verify every preview and first sealed clip. Then run the watch and offline assessment.

```powershell
& $python @runner scripts/desktop-endurance.py watch --home $campaign --physical-confirmed --report "$reports\watch.json"
& $python @runner scripts/desktop-qualify.py assess --home $campaign --probe "$reports\probe.json" --watch "$reports\watch.json" --require-live --report "$reports\assessment.json"
```

For a loopback rehearsal, select the isolated simulator campaign, omit both physical confirmation switches and pass the same shorter duration such as `--seconds 60` to both probe and watch. The probe also accepts `--sample 1` through `--sample 30` and `--parallel 1` through `--parallel 10`. Mixed loopback and private deployments are refused. See [endurance monitoring](DESKTOP_ENDURANCE.md) for the watch interval, delay budget and archive checks.

## Read the result

- **Stream checks** report decoded dimensions, frame count, media duration, FPS and largest inter-frame gap. Main video must stay within 0.1 FPS of 25 and have no gap above 60.1 ms. Check the address, credentials, stream settings or connection limit for a timeout or decode failure. URLs, passwords, camera names, raw decoder output and pictures are excluded from reports.
- **Readiness** also requires valid site measurements, storage and shift duration. Correct any reported issue and repeat the probe. A simulated probe can pass its stream test while missing field metadata.
- **Capture** requires both streams, continuous recording, available previews throughout the watch, enough indexed media and verified Full HD boundary clips. **Live analysis** additionally checks frame progress, backlog and delay against the watch budget, normally 60 seconds. A capture pass can coexist with delayed or disabled analysis.
- **Physical 24-hour results** require confirmed private sources at both stages, at least 86,400 requested and observed seconds, complete watch evidence and valid site measurements. Check `camera_count`, `qualified_24h_capture` and `qualified_24h_live` in the final assessment. Short runs and simulations cannot set these flags.
- **Evidence** must match campaign location, camera IDs, both stream identities, effective settings and requested duration. Use the final watch report from this release. Earlier reports without a deployment ID, progress journals, pilot summaries, stale checks and interrupted watches cannot establish a pass. Keep the original files under access control. The deployment ID detects mismatches and does not authenticate edited JSON.
- **CLI exit codes** are 0 for the requested check passing, 1 for a completed check with unmet conditions, 2 for invalid inputs or unavailable evidence, and 130 for interruption. A simulated probe uses stream success for its exit code. A physical probe requires readiness. Assessment uses capture unless `--require-live` is included.
