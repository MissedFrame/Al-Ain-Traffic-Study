$ErrorActionPreference = 'Stop'
$result = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/camera/start' -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 10
Write-Host "Camera requested: $($result.state). Use the dashboard or stop-usb-camera.ps1 to stop capture."
