param()
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$python = Join-Path $projectRoot '.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe'
$trainingRoot = Join-Path $projectRoot 'vision-training'
if (-not (Test-Path -LiteralPath $python)) { throw 'The project-pinned CPython 3.12 interpreter is missing.' }
if (-not (Test-Path -LiteralPath (Join-Path $trainingRoot 'uv.lock'))) { throw 'The reviewed CPU training lock is missing; setup never resolves new versions implicitly.' }
& uv sync --project $trainingRoot --frozen --python $python --no-dev
if ($LASTEXITCODE -ne 0) { throw 'Isolated CPU training environment installation failed.' }
& $python -I -S (Join-Path $projectRoot 'scripts/run-python.py') --venv (Join-Path $trainingRoot '.venv') -- (Join-Path $trainingRoot 'check_environment.py')
if ($LASTEXITCODE -ne 0) { throw 'CPU-only training environment verification failed.' }
Write-Host 'Verified separate CPU training environment. No model weights, media, training job or camera were started.'
