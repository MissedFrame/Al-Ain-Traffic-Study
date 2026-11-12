param([string]$Distribution = 'Ubuntu-24.04')
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$composePath = Join-Path $projectRoot 'config/cvat/compose.local.json'
$envPath = Join-Path $projectRoot '.toolchain/cvat/local.env'
if (-not (Test-Path -LiteralPath $envPath)) { throw 'CVAT local environment is absent; no project was stopped.' }
$linuxCompose = (& wsl.exe -d $Distribution -- wslpath -u $composePath).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve Compose configuration in WSL.' }
$linuxEnv = (& wsl.exe -d $Distribution -- wslpath -u $envPath).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve private CVAT environment in WSL.' }
& wsl.exe -d $Distribution -- /usr/bin/docker compose --env-file $linuxEnv -p alain-cvat -f $linuxCompose stop
if ($LASTEXITCODE -ne 0) { throw 'CVAT stop failed.' }
$anchorPath = Join-Path $projectRoot '.toolchain/cvat/wsl-anchor.json'
if (Test-Path -LiteralPath $anchorPath) {
    $record = Get-Content -LiteralPath $anchorPath -Raw | ConvertFrom-Json
    $existing = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$record.process_id)" -ErrorAction SilentlyContinue
    if ($null -ne $existing -and $existing.Name -eq 'wsl.exe' -and $existing.CommandLine -like "*$Distribution*" -and $existing.CommandLine -like '*/bin/sleep infinity*' -and $existing.CreationDate.ToUniversalTime().ToString('o') -eq $record.created_at) {
        Stop-Process -Id ([int]$record.process_id)
    }
}
Write-Host 'Stopped only alain-cvat containers; annotation volumes were retained.'
