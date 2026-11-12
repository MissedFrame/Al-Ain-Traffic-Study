# Camera controls and health

## Intent and process ownership

The backend starts with desired_running=false. Neither status checks nor the player can turn it on. POST Start or an explicit Restart sets the intent to run; Stop clears the intent before terminating the owned process. Start is idempotent. Actions and recovery are serialized so the supervisor cannot create a replacement while an old process is stopping.

Unexpected process exits, capture startup timeout (20 seconds), and missing frame progress (10 seconds) enter recovering. Retry delays grow from 1 to 30 seconds, resetting after sustained healthy operation. A relay outage delays capture rather than opening the camera against a missing relay. An explicit Stop cancels all pending retries. An API restart starts stopped. On Windows, the owned FFmpeg child is attached to a kill-on-close Job Object.

Publisher states: stopped, starting, streaming, recovering. Streaming means positive FFmpeg frame counts are advancing; it is separate from relay availability and decoded frames in a browser. The player exposes waiting, connecting, live, stale, reconnecting, paused, hidden, unknown, unsupported, and error states. A manifest alone never marks playback live.

## API

- GET `/health`: API liveness.
- GET `/health/database`: bounded database connectivity check.
- GET `/api/system/status`: timestamped API/database/relay/publisher state and stream availability, without opening a camera or requesting video.
- GET `/api/analysis/latest`: latest fresh annotated frame and analysis state, without starting inference.
- POST `/api/camera/start`, `/api/camera/stop`, `/api/camera/restart`: JSON request, return a camera snapshot.

These controls now manage capture and OpenTrafficCam inference together. The dashboard labels them **Start capture + analysis**, **Stop all**, and **Restart pipeline**. See [LIVE_ANALYSIS.md](LIVE_ANALYSIS.md) for processing, tracking sessions, and current limitations.

Controls require a loopback client, `Content-Type: application/json`, and an allowed Origin when supplied. The browser calls only the application API, not MediaMTX's administration API. Settings require loopback RTSP/HTTP endpoints with matching stream paths. No command fragments or device arguments are accepted through the control endpoints.

## Recovery and operator messages

The panel polls without overlapping requests and shows the last successful check time. Failed API access marks cached component values stale and clears browser playback until camera state can be confirmed. Browser retry never issues a camera Start. A deliberately paused video stays paused. A hidden tab is labeled separately from a live foreground preview.

The player reconnects with exponential backoff for up to five consecutive failures. Retry preview resets this browser retry budget without changing capture intent. Stop removes the player source and buffered frames; publisher Stop is handled by the API.

## Logs and troubleshooting

`data/logs/api.log`: local API actions and database health failures, 2 MB with 3 backups.
`data/logs/ffmpeg.log`: publisher warnings/errors, 1 MiB with 2 backups.
Logs, local credentials, and runtime data are excluded from Git. If recovery continues, check the connected camera name, supported capture profile, local relay, and publisher log. Stopping capture always cancels further attempts.

Verification deliberately does not open the real camera. Crash, stale-output, Stop/retry, command races, and failed job assignment are exercised with fake processes. The browser uses mocked controls and a generated test pattern for decoding/recovery checks. A real device disconnect/reconnect run can be done after the operator explicitly starts capture.
