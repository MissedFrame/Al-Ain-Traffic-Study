param([ValidateSet('onnxruntime', 'openvino')][string]$Engine = 'onnxruntime')
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
& (Join-Path $PSScriptRoot 'setup-model.ps1')
uv sync --project (Join-Path $root 'vision') --frozen --python $python --no-dev
if ($LASTEXITCODE -ne 0) { throw 'Vision runtime installation failed' }
& $python -I -S (Join-Path $root 'scripts\run-python.py') --venv (Join-Path $root 'vision\.venv') -- (Join-Path $root 'vision\export_model.py')
if ($LASTEXITCODE -ne 0) { throw 'ONNX model export failed' }
if ($Engine -eq 'openvino') {
    uv sync --project (Join-Path $root 'vision-openvino') --frozen --python $python --no-dev
    if ($LASTEXITCODE -ne 0) { throw 'OpenVINO CPU runtime installation failed' }
}
Write-Host 'Vision runtime and local ONNX model prepared. Camera capture was not opened.'
