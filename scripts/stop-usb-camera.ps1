$ErrorActionPreference = 'Stop'
$result = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/camera/stop' -Method Post -ContentType 'application/json' -Body '{}' -TimeoutSec 10
Write-Host "Camera: $($result.state)"
