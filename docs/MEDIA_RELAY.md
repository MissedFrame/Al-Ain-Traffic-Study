# Local MediaMTX relay

The relay runs the official MediaMTX 1.21.3 Linux/amd64 container on the already
installed Docker Engine inside WSL `Ubuntu-24.04`. This is a separate Linux
deployment; the denied Windows `mediamtx.exe` remains unchanged. No Smart App
Control, Defender, Windows firewall, certificate, execution-policy or exclusion
setting is changed. Docker creates its normal Linux bridge/NAT rules for the
new isolated network. No Docker Desktop subscription or new daemon installation
is needed.

## Operation

From PowerShell in `C:\Al Ain Traffic Data Collection`:

```powershell
.\scripts\start-mediamtx.ps1
.\scripts\status-mediamtx.ps1
.\scripts\stop-mediamtx.ps1
```

Start manages only the `relay` service in the separate `alain-media` Compose
project, then verifies the control API from Windows. Keep its terminal open:
the foreground `docker wait` connection keeps WSL alive. Ctrl+C or the stop
helper stops the verified container ID. Background systemd services alone do
not keep WSL alive. Restart policy is `no`: the relay does not automatically
start after host or Docker restarts. Use the start command again. Container
logs are bounded:

```powershell
wsl -d Ubuntu-24.04 --exec docker logs --tail 50 alain-traffic-mediamtx
```

Camera and inference remain controlled by the dashboard/API. A healthy relay
with no publisher has no ready video stream; that is normal when capture is
stopped. Relay operations never request camera start or inference.

## Boundaries and identity

- Exact Linux/amd64 image manifest:
  `bluenviron/mediamtx:1.21.3@sha256:a620222875948ed1a9c7706d8089a82a09bb33726e3b2cfbfddbc8959aee95dd`.
  The digest was resolved from the vendor's published version tag; digest pinning
  establishes content identity, not a Windows signature or a vulnerability audit.
- Existing Linux Docker Engine 29.1.3 and Compose 2.40.3; the script explicitly
  selects its local Unix socket rather than the Windows Docker Desktop context.
- Container UID/GID `65532:65532`, read-only root/config, all Linux capabilities
  dropped, no-new-privileges, default seccomp, one CPU quota, 256 MiB memory limit,
  128 PID limit, no GPU/device/socket mounts and only one read-only config bind.
- Host listeners are only `127.0.0.1:8554` (RTSP/TCP), `:8888` (HLS) and `:9997`
  (control API). Container listeners must use container interfaces for NAT.
- A dedicated bridge uses `172.31.240.0/28`, gateway `172.31.240.1`. Authentication
  grants the host gateway and container loopback access; it does not grant the
  whole bridge subnet. Publish/read are restricted to `alain-camera-01`.
- WebRTC and unused protocols are disabled in this container profile. The current
  dashboard uses HLS; WebRTC is not an accepted/tested path. The historical native
  configuration is retained separately.
- The application's `.env`, PostgreSQL, CVAT, datasets and model files are not
  passed to the container. This deployment has its own empty Compose env file.

Windows localhost access uses WSL's existing forwarding. This is a local-PC
trust model: other trusted local processes can use the relay. Windows Smart App
Control does not inspect Linux executables as Windows PE images; preserving
Windows protections is not a claim of equivalent Linux antimalware coverage.

## Failure handling and rollback

If WSL, the existing daemon or Compose is unavailable, commands fail visibly;
they do not install tools, start Docker Desktop, select another engine or modify
security policy. Engine versions below 28 are refused because older localhost
publishing had an exposure issue. Subnet/port conflicts must be investigated,
not resolved by widening host bindings or authentication ranges.

If the container starts but Windows cannot reach its API, inspect bounded logs,
WSL forwarding and the dedicated bridge source address. A 401 means the observed
NAT source did not match the narrow allowlist; do not replace it with `ips: []`.
Readiness failure stops the verified container ID and does not start capture.
Helpers verify Compose ownership, workspace, rendered configuration hash, image
identity and config mount before operating on an existing object. They also hash
the profile file's actual bytes and compare them with its immutable container
label. The helper passes only that hexadecimal hash into Compose; no application
environment values are passed. A name collision or
configuration drift fails closed; review it before any explicit recreation.
Stop the relay with the explicit stop helper before changing configuration. Stopping retains the
container/logs/image for diagnosis and does not remove database/media data.

## Verification

Current incident evidence and executed results are recorded under
`output/diagnostics/relay-resolution-2026-11-11/`. The acceptance checks distinguish
idle relay health, actual RTSP publish/read, actual HLS decode, restart recovery,
security state and camera state. Synthetic video tests do not validate USB
capture, detection accuracy, long-duration operation or WebRTC.

## Primary references

- [MediaMTX installation](https://mediamtx.org/docs/kickoff/install)
- [Pinned release](https://github.com/bluenviron/mediamtx/releases/tag/v1.21.3)
- [Pinned authentication/configuration reference](https://github.com/bluenviron/mediamtx/blob/v1.21.3/mediamtx.yml)
- [WSL localhost networking](https://learn.microsoft.com/en-us/windows/wsl/networking)
- [WSL systemd lifecycle](https://learn.microsoft.com/en-us/windows/wsl/systemd)
- [Docker port publishing](https://docs.docker.com/engine/network/port-publishing/)
- [Docker runtime controls](https://docs.docker.com/engine/containers/run/)
