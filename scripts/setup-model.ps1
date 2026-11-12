$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$weightDir = Join-Path $root 'models\weights'
$target = Join-Path $weightDir 'yolov8n.pt'
$expectedSha = 'f59b3d833e2ff32e194b5bb8e08d211dc7c5bdf144b90d2c8412c47ccfc83b36'
$source = 'https://github.com/ultralytics/assets/releases/download/v8.3.0/yolov8n.pt'
New-Item -ItemType Directory -Force -Path $weightDir | Out-Null
if ((Test-Path -LiteralPath $target) -and (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -eq $expectedSha) {
    Write-Host 'YOLOv8n baseline is present and matches the recorded hash.'
    exit 0
}
$download = Join-Path $weightDir 'yolov8n.pt.download'
Invoke-WebRequest -Uri $source -OutFile $download
if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedSha) {
    throw 'Downloaded model differs from the recorded baseline; inspect the official release before accepting an update.'
}
Move-Item -LiteralPath $download -Destination $target -Force
Write-Host 'YOLOv8n baseline downloaded and verified against the recorded hash. Camera remains stopped.'
