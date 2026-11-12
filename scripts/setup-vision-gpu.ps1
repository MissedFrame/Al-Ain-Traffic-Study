$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.toolchain\python\cpython-3.12.13-windows-x86_64-none\python.exe'
& (Join-Path $PSScriptRoot 'setup-model.ps1')
uv sync --project (Join-Path $root 'vision-gpu') --frozen --python $python --no-dev
if ($LASTEXITCODE -ne 0) { throw 'GPU vision environment installation failed' }
if (-not (Test-Path -LiteralPath (Join-Path $root 'models\weights\yolov8n.onnx'))) {
    & (Join-Path $root 'vision-gpu\.venv\Scripts\python.exe') (Join-Path $root 'vision\export_model.py')
    if ($LASTEXITCODE -ne 0) { throw 'ONNX model export failed' }
}
Write-Host 'GPU runtime prepared separately. Camera lifecycle and CPU environment were not changed.'
