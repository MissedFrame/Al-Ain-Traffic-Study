param([switch]$Reload)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
Push-Location (Join-Path $root 'backend')
try {
    $apiArguments = @('traffic_api.main:app', '--app-dir', 'src', '--host', '127.0.0.1', '--port', '8000', '--no-access-log')
    if ($Reload) { $apiArguments += @('--reload', '--reload-dir', 'src') }
    $config = Get-Content (Join-Path $root 'backend\.venv\pyvenv.cfg')
    $pythonHome = (($config | Where-Object { $_ -match '^home\s*=' }) -split '=', 2)[1].Trim()
    & (Join-Path $pythonHome 'python.exe') -I -S (Join-Path $root 'scripts\run-python.py') --venv (Join-Path $root 'backend\.venv') -- -m uvicorn @apiArguments
    if ($LASTEXITCODE -ne 0) { throw "API exited with code $LASTEXITCODE" }
} finally { Pop-Location }

