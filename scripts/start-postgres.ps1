$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$pgBin = Join-Path $root '.toolchain\postgresql\pgsql\bin'
$dataDir = Join-Path $root 'data\postgres'
$logDir = Join-Path $root 'data\logs'
# Recovery traverses PGDATA. Keep the server's open log outside that tree so
# Windows sharing locks cannot prevent recovery after an interrupted stop.
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir 'postgres.log'
$ctl = Join-Path $pgBin 'pg_ctl.exe'
& $ctl -D $dataDir status *> $null
if ($LASTEXITCODE -eq 0) { Write-Host 'PostgreSQL is already running.'; exit 0 }
& $ctl -D $dataDir -l $logFile -o '-h 127.0.0.1 -p 5432' start
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL failed to start. See data\logs\postgres.log.' }
