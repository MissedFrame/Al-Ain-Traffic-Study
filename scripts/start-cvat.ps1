param([string]$Distribution = 'Ubuntu-24.04', [switch]$Pull)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$composePath = Join-Path $projectRoot 'config/cvat/compose.local.json'
$privateRoot = Join-Path $projectRoot '.toolchain/cvat'
$envPath = Join-Path $privateRoot 'local.env'
New-Item -ItemType Directory -Path $privateRoot -Force | Out-Null
# WSL systemd services alone do not keep a distribution alive. A foreground
# task-owned sleep process prevents idle teardown while CVAT is being reviewed.
$anchorPath = Join-Path $privateRoot 'wsl-anchor.json'
$anchorRunning = $false
if (Test-Path -LiteralPath $anchorPath) {
    try {
        $record = Get-Content -LiteralPath $anchorPath -Raw | ConvertFrom-Json
        $existing = Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$record.process_id)" -ErrorAction SilentlyContinue
        $anchorRunning = $null -ne $existing -and $existing.Name -eq 'wsl.exe' -and $existing.CommandLine -like "*$Distribution*" -and $existing.CommandLine -like '*/bin/sleep infinity*' -and $existing.CreationDate.ToUniversalTime().ToString('o') -eq $record.created_at
    } catch { $anchorRunning = $false }
}
if (-not $anchorRunning) {
    $anchor = Start-Process -FilePath wsl.exe -ArgumentList @('-d', $Distribution, '--', '/bin/sleep', 'infinity') -WindowStyle Hidden -PassThru
    $processInfo = Get-CimInstance Win32_Process -Filter "ProcessId=$($anchor.Id)"
    @{ process_id = $anchor.Id; created_at = $processInfo.CreationDate.ToUniversalTime().ToString('o'); distribution = $Distribution } | ConvertTo-Json | Set-Content -LiteralPath $anchorPath -Encoding utf8
}
if (-not (Test-Path -LiteralPath $envPath)) {
    $bytes = New-Object byte[] 32
    $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $random.GetBytes($bytes) } finally { $random.Dispose() }
    $password = [Convert]::ToBase64String($bytes).Replace('+','A').Replace('/','B').TrimEnd('=')
    [System.IO.File]::WriteAllText($envPath, "CVAT_DB_PASSWORD=$password`n", (New-Object System.Text.UTF8Encoding($false)))
    $password = $null
}
$linuxCompose = (& wsl.exe -d $Distribution -- wslpath -u $composePath).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the Compose path in the selected WSL distribution.' }
$linuxEnv = (& wsl.exe -d $Distribution -- wslpath -u $envPath).Trim()
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the private environment path in WSL.' }
& wsl.exe -d $Distribution -u root -- systemctl start docker
if ($LASTEXITCODE -ne 0) { throw 'The selected WSL Docker Engine did not start.' }
$dockerArguments = @('-d', $Distribution, '--', '/usr/bin/docker', 'compose', '--env-file', $linuxEnv, '-p', 'alain-cvat', '-f', $linuxCompose)
& wsl.exe @dockerArguments config --quiet
if ($LASTEXITCODE -ne 0) { throw 'CVAT Compose configuration did not validate.' }
if ($Pull) {
    & wsl.exe @dockerArguments pull --quiet
    if ($LASTEXITCODE -ne 0) { throw 'CVAT image pull failed; no alternative runtime or unpinned image was selected.' }
}
& wsl.exe @dockerArguments up -d
if ($LASTEXITCODE -ne 0) { throw 'CVAT startup failed. Inspect only the alain-cvat project logs.' }
Write-Host 'CVAT Community startup requested at http://localhost:8080; readiness is checked separately.'
Write-Host 'Camera capture, live analysis and model training were not started.'
