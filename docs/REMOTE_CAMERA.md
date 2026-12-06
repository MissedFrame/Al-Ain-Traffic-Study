# Record from a visitor’s camera

Use **Recordings → Browser camera invitations** in the full dashboard to invite someone to record from their own camera. The visitor chooses the device in their browser. The Al Ain host retains the video and runs live CPU analysis.

## Start and share from VS Code

1. Open this folder in VS Code and run **Tasks: Run Task → Start Al Ain Dashboard**. It rebuilds the dashboard, starts the API and local PostgreSQL, and runs the WSL MediaMTX relay in its own terminal. If a previous dashboard task owns port 8000 or 5180, finish any active recording, stop that task, and run the updated task. Camera capture starts only after an explicit Start.
2. In VS Code’s **Ports** panel, forward only **5180**. Keep **8000** and **18086** local. For visitors using the application invitation without your VS Code account, set **5180** to **Public** and copy its HTTPS forwarded address. [VS Code port forwarding](https://code.visualstudio.com/docs/debugtest/port-forwarding)
3. On the [full dashboard](http://127.0.0.1:8000/), open **Recordings → Browser camera invitations**. Enter the forwarded address the first time you use this browser. The dashboard remembers it after a successful invitation. Use **Visitor link setup** when VS Code changes the address.
4. Click **Create invitation**, then copy the link and send it to the visitor. The link can be opened once. Create a fresh invitation when the visitor needs a new browser session.
5. The visitor clicks **Enable camera**, grants access in their browser, and checks the preview. They can switch devices from the **Camera** list. They click **Start recording** when ready and **Stop recording** when finished. Find the downloadable file under **Recent recordings**.

For a survey capture that needs saved tracks and study counts, open the optional viewpoint setup, select an enabled registered viewpoint, and confirm that its camera position and framing match the visitor’s setup. These runs can feed **Live operations → Capture reports**. Ordinary invitations save video and display live detections in the guest browser.

The local Review Studio service provides the existing review and reporting data on port 18086. If those sections become unavailable, use `lifecycle/StartLivePrototype.cmd` in the configured private `compact-live-runtime-2026-11-17` assembly. You can open Live operations while Studio reconciles a pending action. [Review Studio setup](SYSTEM_OVERVIEW.md#running-and-publishing-the-source)

## Capture and recovery

- Use a desktop browser with MediaRecorder WebM support, such as Chrome or Edge. The visitor page needs a secure context. A test on `127.0.0.1` on the host can run without a tunnel.
- Visitor recording and the server USB workflow share one live CPU slot. It stays occupied until the worker exits and the video is finalized. Runs assigned to a registered viewpoint also wait for their session close to be journaled. Review Studio reserves its analysis separately.
- The server USB workflow uses MediaMTX. A visitor browser sends media directly to the visitor port. The **Start Al Ain Media Relay** task can be run separately to retry the relay.
- A local preview begins after an explicit permission and device action. Analysis and recording begin after the server admits the run. Browser permission revocation, camera removal, tab closure and connection loss can produce a partial recording. A partial file is distinct from a completed recording and may be unplayable.
- This release caps a session at 30 minutes or 512 MiB and the archive at 4 GiB. The owner’s recent-recording list covers the current server process. Saved files remain under `data/remote-recordings` after restart. A hard interruption can leave an unfinished staging file in that folder.
- Recorded media and analysed frames use separate uploads. Analysis may sample fewer frames than the recording. Browser capture uses server-receive time for study event provenance. A browser-camera run has no calibrated speed result.
- The invitation panel shows visitor run status and downloads. Only captures assigned to a registered viewpoint save tracks to the capture database. Review Studio’s Review, Results and Reports use the private Studio study store.
- The visitor port serves the guest page and its capture API. Owner controls, study data, and downloads use the local owner port.
