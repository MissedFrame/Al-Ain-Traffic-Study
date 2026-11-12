$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$pgBin = Join-Path $root '.toolchain\postgresql\pgsql\bin'
$dataDir = Join-Path $root 'data\postgres'
& (Join-Path $pgBin 'pg_ctl.exe') -D $dataDir stop -m fast
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL did not stop cleanly.' }
