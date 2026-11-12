The current application uses the official MediaMTX v1.21.3 Linux container on the existing Docker Engine inside WSL. Its digest and restricted deployment are in `compose.media.yaml` and `docs/MEDIA_RELAY.md`. Run it from the project root with:

```powershell
.\scripts\start-mediamtx.ps1
```

The downloaded Windows executable is excluded from the repository and remains unused on the development PC because Windows Application Control denied it. Do not disable security protections to run it. The current container profile publishes only loopback RTSP/HLS/control ports; WebRTC is disabled. Relay start does not start the USB camera. Keep the relay terminal open as described in the operating guide. Its MIT licence is retained here.
