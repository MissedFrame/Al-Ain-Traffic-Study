# Windows field workstation

The Windows application has one main window. Use the toolbar to switch pages within the current project. Check the project name in the title before issuing a command.

| Page | What you can do |
| --- | --- |
| Camera wall | Monitor up to 22 RTSP sources and check fleet health. |
| Field controls | Manage recording, analysis, HSR schedules, tube data and exports. |
| Review Studio | Inspect completed shifts and open [standalone recordings](DESKTOP_IMPORT.md). |
| Projects | Create or select an HSR survey and check its progress. |
| Access & audit | Check Windows accounts, permissions and recent desktop actions. |

Use **Back** and **Forward** in the toolbar to revisit pages in the active workspace. Page changes keep you in the same window and do not start or stop a recorder. Opening a different project or standalone video changes the active data in that window and starts a new page history. Save your work first. If the app warns about a draft, choose **Cancel** to keep editing it. If you opened another workspace from the library, use **Return to workspace** to go back to the original one. The original browser dashboard remains available for standalone imports and saved runs.

**First launch matters.** Use the Windows account intended to administer this installation for the first ordinary launch or recorder task. It becomes the first administrator. The simulation and acceptance tests use separate account stores.

## Install on a Windows field PC

Use an x64 Windows PC with the WebView2 Evergreen Runtime, a supported NVIDIA GPU and the driver required by the packaged CUDA runtime. The offline build includes Python, OpenVINO, CUDA libraries for UVH-26, FFmpeg, MediaMTX and the two Windows executables. The standard profile runs three CPU requests and batch-one classification. The optional CUDA detector and experimental models from the development environment are outside this package.

For either overhead trial, install the pinned VisDrone model separately on each analysis worker. From the installed version folder, run `& .\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe -I scripts/setup-field-overhead.py --source PATH_TO_ONNX` with the approved local file. See the [camera setup guide](FIELD_CAMERAS.md). A missing or invalid model at local recorder startup keeps overhead clips queued. Other local cameras continue processing. Restart the recorder between shifts after installing the weights. Check each remote computer separately before assigning work.

1. Transfer the entire `output/Windows-Setup` directory from a trusted build. Keep **AlAin.Setup.exe**, **Workstation.zip** and **Runtime.zip** together. Use NTFS and allow about 11 GiB of available disk space per installed version in addition to the installer, recordings, backups and exports.
2. Check the publisher and release receipt before running the installer. Local test builds are unsigned. The installer checks both ZIPs against the SHA-256 digests embedded in that specific executable. A checksum alone cannot authenticate the publisher.
3. Run **AlAin.Setup.exe** under the intended Windows user. Select **Install, update or repair**. Setup stages and tests a new build under `%LOCALAPPDATA%\AlAinStudy\versions`. It creates Start menu entries for that user. The installation's data root is `%LOCALAPPDATA%\AlAinStudy\data`. The source checkout continues to use its own data folder.
4. Open **Accounts and audit** under the intended administrator account, then **Projects** or **Review Studio**. Standalone MP4 imports use the video library described in the [import guide](DESKTOP_IMPORT.md). An installer-created workstation starts with its own library. Existing VS Code recordings are never automatically moved into it.
5. Before updating, stop recording and drain the queue. Stop the independent recorder for each project, close the operator application and create a verified local backup. Run the newer installer. A successful check switches the active version. **Maintenance → Roll back** switches to the previous installed build, keeping the same data. A rollback cannot reverse a data migration or recover deleted evidence. Old version folders remain on disk.

### Maintenance and commissioning

Start with **Camera preflight**. For [dual-stream qualification](CAMERA_QUALIFICATION.md), probe each authorized main and preview stream, start capture separately, run the monitor and assess the two reports together. The camera probe uses [FFmpeg's RTSP TCP transport](https://ffmpeg.org/ffmpeg-protocols.html#rtsp). A successful probe cannot establish full-day reliability.

For [distributed workers](DISTRIBUTED_WORKERS.md), use the field configuration with an administrator-approved SSH alias for each node. Update the controller and nodes together. Worker admission uses [NVIDIA device UUIDs](https://docs.nvidia.com/deploy/nvidia-smi/index.html) to detect two aliases for one GPU. In the camera wall, worker average FPS covers recent jobs across all cameras on the worker. Check result delay and queued clips as well. A fast worker can still be behind on the fleet.

When setting up a new project, leave **Classification** on **Production** for each camera unless you intend to evaluate [Dense recovery](DENSE_RECOVERY.md). The trial adds targeted UVH-26 views and can increase the queue. Review the changes against labeled examples before adopting them for survey counts.

**Maintenance** provides local backup, verification, restoration to a new folder, preflight and 24-hour observation. Backup files include identities, recordings and camera configuration. They are unencrypted. Use a trusted private destination. Keep a separate copy of the verification receipt. Read the [recovery procedure](DESKTOP_RECOVERY.md) before changing any data directory.

Select the project containing `cameras.json` for **Camera preflight** and save the JSON report outside that campaign. Resolve capacity, timing, calibration, retention and shift issues before testing. **24-hour monitor** observes an already running recorder. Leave its window and computer running. The monitor neither starts nor ends capture. A physical qualification requires the explicit confirmation flag and checks in the [endurance guide](DESKTOP_ENDURANCE.md). Simulations never qualify a physical deployment.

### Build a release in VS Code

Run **Build Windows Offline Installer** after preparing the local production environments. It builds the native host and recorder, then packages explicitly selected runtime and source folders. The build excludes live data, environment files, previously imported videos and development databases. Review third-party licensing before distribution. For a signed release, run `scripts/package-workstation.py` through the pinned Python launcher with `--sign <thumbprint> --timestamp-url <approved HTTPS authority>` and an authorized code-signing certificate in the Windows certificate store. The release step uses [Microsoft SignTool](https://learn.microsoft.com/en-us/windows/win32/seccrypto/signtool) to sign and verify the installer. Omit those options for an internal, unsigned test build.

## Run from the source checkout

Use the Windows development installation in [the README](../README.md) with its local Python, backend environment, Node, frontend dependencies and field tools. Keep the repository at its installed location. The desktop uses the installed [Microsoft WebView2 Evergreen Runtime](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/distribution). For an offline field PC, provision Microsoft's standalone runtime installer before deployment.

1. In VS Code run **Build Windows Workstation** once. It verifies a project-local .NET 10.0.405 SDK download when needed, restores locked NuGet packages, publishes both Windows executables with their .NET runtime and builds a dedicated UI under `output/desktop/ui`. The first build needs the SDK archive and NuGet packages or access to their official download hosts. The normal dashboard build remains separate.
2. In File Explorer open `output\desktop`. Double-click the appropriate shortcut from the table below. Shortcuts can be copied to the Windows desktop. Rebuild them after moving the installation. Launching a built workstation does not use npm, the VS Code task runner or a browser tab.
3. For field work, check the selected campaign, capacity, streams and clock before enabling a schedule or starting a recording. Follow the [camera guide](FIELD_CAMERAS.md) and [HSR survey guide](HSR_SURVEY.md).
4. Disarm scheduled work, end recording in **Field controls** and allow the queue to drain. Switch to **Projects**, check the current project, refresh and choose **Stop idle recorder**. The VS Code stop task targets the configured field home. A registered Windows service has its own stop procedure.

| Shortcut | Behavior |
| --- | --- |
| Al Ain Traffic Study | Opens a private wall for the configured campaign. It can connect to an existing field owner. If no configuration exists, the wall displays setup instructions. |
| Projects | Browse the library or create a new HSR campaign. Open a project and use the toolbar to reach its cameras and recordings. |
| Review Studio | Inspect indexed recordings from the configured campaign. For a managed project, open that project first. |
| Accounts and audit | Check your Windows identity, grant or disable permissions and inspect the desktop audit history. |
| Start Field Recorder and Wall | Starts the local independent supervisor if needed and opens the wall. Reuses an active owner. A new recorder starts disarmed. Existing work keeps its state. |
| Ten Camera Simulation | Uses the ten saved main and secondary video pairs under `output/hsr-youtube-ten`. Creates a separate pilot folder, starts recording the loopback feeds for a five-minute window and shows the wall. Analysis starts only on request. Closing the demo window ends this simulation. |

The standard field folder is `data/field`. To use another campaign, set `ALAIN_FIELD_HOME` to its absolute local path in the launching environment. The Start and Open tasks and the recorder must select the same directory. The demo ignores the field home. It requires the original normalized video files and `sources.json`, ports 19555 and 20555 on loopback, and 8 GiB of free space. It never provisions a real camera. Each demo writes a fresh folder under `output/field-pilots`. Allow for accumulating local test recordings.

## Set up a campaign

1. In **Projects**, select **New HSR project**. Choose a unique ID and survey dates and check the Dubai calendar. The full register has 22 tube links, six turning sites and two weaving sites. Review any scope exclusions.
2. Assign cameras, enter the main and optional secondary RTSP addresses, and check the relay port and disk budget. Use a local reference image to draw the counting line and gates. Verify directions, movement routes, clock measurements and mapping against the survey plan. Validation checks the configuration. Check actual visibility and connectivity separately.
3. Review outstanding checks before creating the project. The app writes `hsr.json`, `cameras.json` and `tube-header.csv` under `data/desktop/projects/<ID>`. Camera connection details are stored locally. Restrict access to this directory and backups. Creation never overwrites an existing ID. To change an existing setup, use a new ID or follow the offline commissioning procedure.
4. Open the saved project from the library. Its ID appears in the title of the same window. Independent recorders for other campaigns can keep running. Use a distinct relay port for each simultaneous recorder. **Start field recorder** initializes the supervisor with the schedule disarmed. Starting a recording or enabling the schedule requires an explicit command in **Field controls**.
5. Inspect coverage by site and 15-minute interval. Import tube CSV data and export the HSR package in **Field controls**. A successful export can still be provisional. Check gaps, unknown vehicles, mapping approval and all other delivery conditions in the [HSR guide](HSR_SURVEY.md).

### Check campaign storage before arming

Managed projects keep recordings under the project folder and use a local worker. Their default shift limit is four hours. For an archive on another volume or distributed workers, commission a separate field home using the [field configuration procedure](FIELD_CAMERAS.md). A standard field configuration defaults to 24 hours. Include startup and traversal time in every shift limit. A longer shift alone does not allocate disk space or remove older video.

**Planned video** estimates every scheduled window at each camera's declared peak bitrate. The standard 120-second traversal setting adds a 150-second lead-in and 30-second tail. Eight cameras at 8 Mbit/s across six three-hour windows each therefore require about 527.04 GB for video. **Remaining recording allowance** includes 20% headroom on the windows still ahead, including the unfinished part of an active window. Before the first recording the allowance in this example is 632.448 GB plus the configured reserve. A zero allowance after the last window says nothing about the completeness of the footage. Change the dates to plan a repeat campaign.

**Existing video** counts sealed bytes from the assigned camera indexes. Free space already reflects those files. For a full handover the estimate budgets the larger of planned footage and existing footage plus remaining video, with a 64 MiB allowance per ZIP. The project stages a complete ZIP under its tube storage directory. The final download or file copy needs separate space. The estimate groups these requirements by disk volume, with one reserve per volume. The example uses roughly 1.70 TB on a single disk with a 10 GiB reserve. Budget additional space for database growth, logs, large reports, other campaigns and verified backups.

The workstation assumes the browser saves the second ZIP on the project volume. Check the download location yourself or plan a specific local file with the command below. Use an existing parent directory and an unused filename. The check reads disk space without creating the destination. Replace the example paths with the commissioned locations.

```powershell
$py = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$survey = @('-I','-S','scripts/run-python.py','--venv','backend/.venv','--','scripts/hsr-survey.py')
& $py @survey check --home 'D:\HSR\Field' --destination 'E:\Handover\survey.zip'
```

An unavailable recording volume or a recording shortfall prevents arming. A shortage limited to staging or delivery leaves recording available. Resolve it before exporting. Export checks the space for the requested draft, then rechecks the finished ZIP size before copying. Use the CLI with an explicit destination if another volume must hold the delivery copy. The checks are estimates and other applications can consume storage between checks.

### Renew clock evidence between windows

Before the first window, verify the original clock observation and gate calibration. For a later check, disarm the schedule, stop recording and wait for analysis to drain. A survey lead or administrator can record a dated measurement and field log reference in **Field controls**. Keep the signed source measurements separately. The new observation applies to upcoming windows and preserves the original camera identity. Check validity for the full capture margins and re-arm explicitly. Run an uninterrupted physical-day watch separately from interruption and recovery drills. A restart invalidates the continuity test.

## Review recordings

Open **Review Studio** from the target campaign. Choose an idle camera and a completed, fully processed shift. Use the filters for crossings, unknowns, conflicts, movements and prior reviews. Select a track, jump to crossing times, step frames or enlarge the evidence. The player checks the indexed recording against its digest and supports partial MP4 reads. Active shifts and missing or changed evidence are blocked.

### Vehicle overlays

Playback starts with **Boxes**, **IDs** and **Classes** on. Each can be hidden independently. Labels pair the tracking ID with the vehicle's final automatic study class for that session. IDs can repeat between cameras or after a tracker restart. Select **Reviewed** to apply saved corrections marked `edited`. Unreviewed tracks retain their automatic class.

| Code | Class | Color |
| --- | --- | --- |
| LV | Light vehicle | Teal |
| MV | Medium vehicle | Blue |
| HV | Heavy vehicle | Orange |
| MC | Motorcycle | Purple |
| UNKNOWN or ? in crowded scenes | Unclassified vehicle | Yellow |

Choose **ITC detail · draft** to inspect the effective detailed class for each track. Older recordings may lack the native votes needed for a detailed decision. The overlay shows UNKNOWN in those cases.

Select a track in the list. The selected vehicle has a white outline and a filled label when visible. **Find #** opens a confirmed frame of that vehicle in the current clip. **Selected only** hides other vehicles. Use the frame buttons for exact stills. Play resumes from the chosen time. Fullscreen keeps the video and overlays together.

- **Recorded tracks** uses the confirmed vehicle positions saved by new analyses. The player matches the actual video presentation timestamp or the exact frame index for stills. Gaps, unmatched frames and unconfirmed detections remain unmarked.
- **Full replay** uses reconstructed positions from the same archived media, checked against the original track identities, spans, crossings and available saved boxes. Classification decisions still come from the saved study. The player never reruns a model.
- **Saved frames only** shows individual stored observations on older recordings or segments that exceeded the optional overlay size limit. Use **Saved frame** to inspect a sample. If the video timing cannot be verified, only exact stills are marked. **No saved boxes** means there are no usable observations in that clip.

For existing isolated test runs, use the VS Code task **Rebuild Review Studio overlays for saved test runs (CPU)**. It verifies completed sessions, processes missing ones locally and writes separate files under `data/desktop/test-runs/<run>/overlays`. A mismatch leaves the session without new overlays. The task may take considerable CPU time. Refresh the shift after reconstruction. The task does not edit field campaigns, MP4s, track decisions or review history.

### Review decisions

Every crossing and survey movement is eligible for correction, along with unknown or conflicting tracks. Use **ITC review needed** to find unresolved passages. Check the project mapping before choosing a class. A decision applies to all passages of that track. Track counts include vehicles that never crossed the line.

| Draft code | Evidence to check |
| --- | --- |
| MC, CAR | Motorcycle, or a passenger car including a taxi. |
| VAN | Confirm a box body and maximum gross weight of 3.5 tonnes or less. Enter a supporting record reference. |
| BUS | Confirm a passenger bus. Check minibus service against the project's agreed definition. |
| RIGID2, RIGID3 | Confirm a rigid truck with exactly two or three axles, respectively. |
| ARTIC3PLUS | Confirm an articulated truck with at least three axles. |
| OTHER | Identify an actual vehicle type outside these groups and enter its description or agreed category. |
| UNKNOWN | The evidence is insufficient, conflicting or missing. |

Do not infer axles, weight or service from vehicle size. Enter only short evidence references suitable for the handover. Exclude personal identifiers and credentials. Legacy LV, MV and HV decisions remain unresolved in detailed counts. Detailed codes absent from a legacy plan remain unresolved in that plan.

The server associates each revision with the Windows reviewer. A conflicting save requires a refresh. Original model labels and recordings stay intact. Review history is stored in the campaign's `reviews.sqlite3`. Export the shift ZIP to inspect evidence for one shift, or use the survey package for the whole project.

## Accounts and audit

The launcher reads the [Windows access token](https://learn.microsoft.com/en-us/windows/win32/api/winnt/ns-winnt-token_user) and checks the account's [security identifier (SID)](https://learn.microsoft.com/en-us/windows-server/identity/ad-ds/manage/understand-security-identifiers). In **Access & audit**, the signed-in user can see the SID to give to the workstation administrator. The administrator assigns that SID a role. Display names do not grant access. The server checks each request and the application refreshes permissions about every ten seconds.

| Role | Allowed actions |
| --- | --- |
| Viewer | Monitor, open projects and inspect evidence |
| Field operator | Viewer actions plus recording, analysis, scheduling and recorder controls |
| Reviewer | Viewer actions plus classification decisions |
| Survey lead | Operate, review, set up projects, import tube data, export evidence and inspect audit history |
| Administrator | All lead actions plus account management |
| Unassigned or disabled | Inspect own identity only |

Assign a second administrator before disabling or demoting the last administrator. Back up `data/desktop/access/accounts.sqlite3` with the application closed. Keep it together with protected campaign backups. The database logs session openings, role changes, desktop commands, review decisions, exports and rejected actions. Compare operation IDs to reconcile attempts and outcomes. An interrupted operation can leave a start entry without a completed result.

These permissions apply to the Windows application. Use Windows file permissions for the installation, account registry, recordings, exports and backups. Direct file access, the developer dashboard, scripts and separately administered Windows services have their own access rules. The local audit database can be altered by someone who controls its files.

## Monitor and respond

- Select a tile with a click or use **1–9** and **0** for camera ten. Double-click or press **Enter** to enlarge the selection. **Esc** returns to the grid. The grid also has a compact layout.
- Each tile shows a secondary-stream JPEG. The wall polls about every two seconds. Focus plays a completed main-stream MP4 with its start time, then follows newer completed clips. It can skip ahead to the newest available clip. Use **Preview only** for a current secondary image. Keep the recorded timestamp distinct from the current camera time. Browser codec support determines playback.
- **Fleet health** separates capture progress, gaps, queued analysis, result delay, worker speed and provisional counts. The capacity estimate reserves the configured disk floor and budgets every camera at its peak rate plus 20%. The remaining time is an estimate.
- **Alerts** distinguishes missing previews, capture failures, stalled progress, low space, worker issues, delayed analysis and lost contact. Acknowledging an incident leaves the fault active. History is limited to the current wall session. Inspect the saved archive and survey coverage before accepting results.
- **Ctrl+Shift+W** switches from the wall to **Field controls**. From any other page it returns to the wall. **F11** toggles full screen. Use **Next display** to move the entire application to another monitor. The installed app saves one window position in `%LOCALAPPDATA%\AlAinTrafficStudy\Operator\Workspace.json`. A portable build with a `.portable` marker beside `AlAin.Operator.exe` uses `UserData\Workspace.json` beside that executable. Reconnect and display changes do not issue recording commands.

## Runtime and recovery

The shortcut starts the local Python launcher. It binds a temporary loopback-only port and passes a random per-session credential to the Windows application via standard input. The host verifies the private API and restricts requests to its origin. It opens no visitor listener and uses neither 8000 nor 5180. The operator executable expects this launcher. Running the executable by itself does not establish a session.

Closing the application ends the private API for that session. The independent field recorder can continue. Losing contact means the last displayed state may be stale. Check the field service and the latest archive entries before retrying any command. Restarting the recorder reconciles the archive and requires explicit re-arming. Use the [recorder deployment and recovery guide](../desktop/Recorder/README.md) for supervision, account permissions, stopping and optional Windows service registration. A user-session recorder can stop at sign-out. Building this project does not install a system service.

## Repeatable validation

Build the workstation first and run one GPU task at a time. These VS Code tasks use fresh folders and the local archived fixtures.

| Task | Result |
| --- | --- |
| Test Worker and Camera Readiness (10 simulated Full HD feeds, GPU) | Uses the local distributed protocol, checks both streams per camera and enables dense recovery on camera 5. The seven-second watch is a short recording check. Reports go under `output/desktop-endurance/<pilot-id>`. |
| Compare Dense Recovery (90s and 180s, GPU) | Replays both fixtures twice with the Windows recorder. Checks media hashes, track geometry, crossing times, movements and known classes. |
| Compare Dense Recovery (camera 5, completed pilot, GPU) | Takes the UUID of a verified ten-camera run and compares the exact camera 5 recording twice. |

For both comparisons, find `classification-comparison.json` in the printed trial directory. Worker FPS divides decoded frames by worker processing time. Full pilot FPS includes recording, transport and the time to finish pending analysis. The two rates measure different parts of the system.

Run the GPU tasks one at a time on an idle machine.

| VS Code task | Scope |
| --- | --- |
| Test Windows Workstation (90s and 180s archived clips, GPU) | Copies the baseline recording indexes from `output/hsr-mixed-upgrade/originals`, verifies both input hashes against the original MP4s, runs fresh analysis in an isolated campaign and compares track details, classes, crossings and movements. |
| Test Windows Workstation (10 Full HD feeds, GPU) | Uses ten distinct normalized H.264 main streams at 1920 × 1080 and 25 FPS plus secondary streams. Runs the real recorder, private owner API and Windows host. Checks preview decoding, range reads, focus, page changes in one window, Back and Forward, continuation after closing the UI, archive integrity and HSR export. |
| Open Ten Camera Simulation (Windows) | Interactive recording practice without an automatic GPU run. |
| Test Windows Review Studio, Projects and Access (completed pilot) | Enter a completed GPU test UUID. Creates a separate copy, opens all camera archives, tests JPEG frame extraction, media integrity, native ZIP download, review conflict, reviewer identity, audit, and a new disarmed project's recorder lifecycle. The test copy contains a synthetic decision. Never use this copy as survey evidence. |

The two acceptance tasks require the saved local pilot media. These videos are excluded from Git. Test outputs and Windows screenshots stay in the printed UUID folders. The short test window cannot establish 24-hour performance, physical camera reliability or field accuracy. The automation uses isolated WebView2 profiles. It exercises the same API used by the UI to issue test commands. Human-labeled footage is required for accuracy estimates.
