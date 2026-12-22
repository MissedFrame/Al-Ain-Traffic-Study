# Windows camera deployment and endurance checks

The Windows monitor reads the recorder's local snapshots and sealed archive. It never starts or extends a recording, arms a schedule, opens RTSP streams, changes a vehicle label or starts an inference worker. Its two decisions answer different questions.

- **Capture** checks whether every configured camera kept recording, maintained its stream identity and continued sealing media.
- **Live analysis** checks whether enabled analysis kept up with the 25 FPS target per camera within a delay budget. A fully drained queue can still follow a substantial delay.

A short trial can qualify its own interval. Only a completed watch of at least 86,400 seconds with operator-confirmed physical sources can set the physical 24-hour flags. A simulator cannot set them. The checks provide operational evidence for the configured cameras. They do not certify the installation, prove every picture's integrity or establish classification accuracy.

## Before going on site

1. Review the [camera setup](FIELD_CAMERAS.md#configure-field-equipment) and [Windows workflow](WINDOWS_WORKSTATION.md). Give each site a stable camera ID and a private main and secondary RTSP address. Confirm the main stream is H.264 at 1920 × 1080 and 25 FPS. Enter each camera's actual peak bitrate. Use separate credentials for the recorder and keep private files restricted.
2. Verify mounting, safe site access, power budget and continuity, switch capacity and wired network isolation with the field team. Keep the camera clock and workstation clock aligned. Record the camera IDs and inspect framing in daylight and after dark. Confirm near and far lanes, line placement, direction and gate assignments with observed vehicle passes. Check every secondary preview and the corresponding main recording.
3. Reserve enough local storage for the planned duration. The monitor uses the recorder's admission estimate of 120% of the combined main stream peak bitrate multiplied by duration, plus the configured free-space reserve. For ten cameras at 8 Mbps each, one day requires 1,036,800,000,000 bytes before the reserve, plus room for the catalog, exports, backups and other files. No files are deleted to make room.
4. Plan a continuous authorization window a little longer than the observation. Allow startup, the first sealed clip and a final review before stopping. For example, a 24.25-hour authorized window allows 15 minutes around a 24-hour watch. Ensure the project's schedule, storage and authorization actually cover it. Commission changes offline in a separate approved campaign.

## Run a preflight

From the project root in PowerShell, select the actual campaign directory, which contains cameras.json. Use a dedicated output directory outside the campaign. If the report path is omitted, the script creates a uniquely named JSON report under output/desktop-endurance.

```powershell
$python = ".\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe"
$monitor = @("-I","-S","scripts/run-python.py","--venv","backend/.venv","--","scripts/desktop-endurance.py")
$campaign = (Resolve-Path -LiteralPath "data/field").Path
& $python @monitor preflight --home $campaign --seconds 86400
```

The preflight checks the local configuration, archive budget, shift ceiling and media tools. Check each camera's preview, line, clock observation and calibration indicators. The indicators describe what is configured. They cannot confirm site details, credentials, clock accuracy, camera availability or sustainable disk throughput. The report excludes camera addresses, operator names, raw errors and passwords.

## Monitor a physical day

An authorized operator starts the intended recording and analysis in **Field controls**. Wait until every camera is recording and has a closed clip. Confirm all feeds are from physical cameras on site before using the confirmation switch. A private IP by itself cannot prove camera origin. The switch is refused if any main or secondary feed points to loopback.

```powershell
& $python @monitor watch --home $campaign --seconds 86400 --interval 5 --max-delay 60 --physical-confirmed --require-live
```

The monitor runs in the foreground. Keep this computer awake and its monitoring session active. Protect its output. Once per minute, a companion progress file records the current summary. An interrupted observation has no qualifying result. Ctrl+C stops monitoring only. Use **Field controls** for recorder actions. A new attempt starts a separate uninterrupted interval.

To practice, use a short duration such as 120 seconds and omit the physical confirmation switch. A monitored camera that stops, changes epoch or shift, reports new gaps, restarts, drops below the disk reserve or stops producing segments fails the capture check. The monitor also detects missing cameras, offline service, stale frame timestamps, counter resets, excessive polling gaps and wall-clock jumps. Baseline gaps from earlier activity are excluded. Secondary preview misses are reported separately.

The final archive check inspects the indexed sequence range for continuity and sufficient media duration. It verifies the hashes of the first and last boundary clips and decodes them with FFprobe to check resolution, frame timing and damage. Both endpoints must match the expected Full HD profile. The middle clips rely on recorder admission and index checks. Retain the original recordings and independently verify evidence before delivery.

The standard analysis budget is 60 seconds. Inspect the worst per-camera queue age, backlog, observed result delay, failures, frame progress and remaining queue. The delay test uses the configured limit and requires each camera to analyze at least 25 frames per second over the monitored duration after subtracting the allowed delay. A late backlog drain cannot erase an observed delay. Omitting the live requirement allows a capture-only check to succeed while the live flag remains false.

## Evaluate a completed desktop simulation

Run **Test Windows Workstation (10 Full HD feeds, GPU)** using the [Windows guide](WINDOWS_WORKSTATION.md#repeatable-validation). Supply the UUID printed at completion.

```powershell
$pilot = Read-Host "Completed Windows pilot UUID"
& $python @monitor pilot --home "output/field-pilots/$pilot"
```

The replay reads the timestamped observations, completed field verifier report and picture-parity counts. It checks the reported camera IDs, dimensions, recorded packet counts, analyzed frame counts, reported gaps and drained queues. It does not repeat GPU inference or replace the raw media verifier. The duration in this report spans the first and last active snapshots. Wall time includes recorder startup as measured by the pilot and the final analysis drain. The live flag additionally requires at least 25 FPS times the number of cameras. Keep source fixtures distinct from commissioned recordings.

Exit code 0 indicates success for the requested check. A simulation requires capture and analysis completion, regardless of whether it kept up live. Code 1 indicates failed checks or an insufficient budget. Code 2 indicates invalid configuration, missing evidence, an unavailable recorder or an unusable report destination. Code 130 indicates an interrupted watch. Use a fresh name for each explicit report. Existing reports are never replaced.
