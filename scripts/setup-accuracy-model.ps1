param([ValidateSet('yolov8s','yolov8m','yolov8m-1280')][string]$Model = 'yolov8m')
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$manifestPath = Join-Path $root "models\model-manifest-$Model.json"
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$target = Join-Path $root $manifest.weights.file
$expectedSha = $manifest.weights.sha256
$source = [uri]$manifest.weights.source_url
$checkpointName = [IO.Path]::GetFileName($manifest.weights.file)
if ($checkpointName -notin @('yolov8s.pt','yolov8m.pt') -or $source.Scheme -ne 'https' -or $source.Host -ne 'github.com' -or $source.AbsolutePath -ne "/ultralytics/assets/releases/download/v8.3.0/$checkpointName") {
    throw 'Unexpected checkpoint source in model manifest'
}
New-Item -ItemType Directory -Force -Path (Split-Path $target -Parent) | Out-Null
if (-not (Test-Path -LiteralPath $target) -or (Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedSha) {
    $download = "$target.download"
    Invoke-WebRequest -Uri $source.AbsoluteUri -OutFile $download
    if ((Get-FileHash -LiteralPath $download -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expectedSha) {
        throw 'Downloaded checkpoint does not match the pinned hash'
    }
    Move-Item -LiteralPath $download -Destination $target -Force
}
$python = Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& $python -I -S (Join-Path $root 'scripts\run-python.py') --venv (Join-Path $root 'vision-openvino\.venv') -- (Join-Path $root 'vision\export_accuracy_model.py') --model $Model
if ($LASTEXITCODE -ne 0) { throw 'Accuracy model preparation failed' }
Write-Host 'CPU accuracy model prepared. Runtime selection and camera intent were not changed.'
