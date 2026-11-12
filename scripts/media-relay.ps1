param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Start', 'Stop', 'Status')]
    [string]$Action,
    [ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._-]*$')]
    [string]$Distribution = 'Ubuntu-24.04'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$profileHash = (Get-FileHash -LiteralPath (Join-Path $root 'config\mediamtx.container.yml') -Algorithm SHA256).Hash.ToLowerInvariant()
if ($profileHash -notmatch '^[a-f0-9]{64}$') { throw 'Cannot verify the relay profile contents.' }

# Select the existing Linux Engine explicitly, independent of Docker Desktop
# and inherited Docker CLI environment/context settings. No shell evaluates args.
function Invoke-RelayDocker {
    param([string[]]$CommandArgs)
    $prefix = @('--distribution', $Distribution, '--exec', '/usr/bin/env',
        '-u', 'DOCKER_HOST', '-u', 'DOCKER_CONTEXT', '-u', 'DOCKER_TLS_VERIFY',
        '-u', 'DOCKER_CERT_PATH', "MEDIAMTX_PROFILE_SHA256=$profileHash",
        'docker', '--host', 'unix:///var/run/docker.sock')
    $result = & wsl.exe @prefix @CommandArgs
    if ($LASTEXITCODE -ne 0) {
        if ($LASTEXITCODE -eq 130 -and $CommandArgs.Count -eq 2 -and $CommandArgs[0] -eq 'wait') {
            throw [System.OperationCanceledException]::new('Relay stop requested with Ctrl+C.')
        }
        throw "Linux Docker command failed (exit $LASTEXITCODE). Check WSL distribution '$Distribution' and its existing Docker Engine; Windows security settings must stay enabled."
    }
    return $result
}

Get-Command wsl.exe -ErrorAction Stop | Out-Null
$engine = (Invoke-RelayDocker -CommandArgs @('version', '--format', '{{json .Server}}')) | ConvertFrom-Json
if ($engine.Os -ne 'linux' -or $engine.Arch -ne 'amd64' -or [version]$engine.Version -lt [version]'28.0.0') {
    throw 'The relay requires the existing Linux/amd64 Docker Engine version 28 or later for localhost-only publishing.'
}
$linuxRoot = & wsl.exe --distribution $Distribution --exec wslpath -a -u $root
if ($LASTEXITCODE -ne 0 -or -not $linuxRoot.StartsWith('/')) { throw 'Cannot resolve the project path inside WSL.' }
$compose = @('compose', '--project-name', 'alain-media', '--project-directory', $linuxRoot,
    '--env-file', "$linuxRoot/config/mediamtx.container.env", '--file', "$linuxRoot/compose.media.yaml")
$expectedImage = 'bluenviron/mediamtx:1.21.3@sha256:a620222875948ed1a9c7706d8089a82a09bb33726e3b2cfbfddbc8959aee95dd'
$rendered = (Invoke-RelayDocker -CommandArgs ($compose + @('config', '--format', 'json'))) | ConvertFrom-Json
if (@($rendered.services.PSObject.Properties.Name).Count -ne 1 -or $rendered.services.relay.image -ne $expectedImage) {
    throw 'Unexpected relay deployment: exactly one relay service with the pinned vendor image is required.'
}
$hashLine = Invoke-RelayDocker -CommandArgs ($compose + @('config', '--hash', 'relay'))
$expectedHash = (($hashLine -join "`n") -split '\s+')[-1]
if ($expectedHash -notmatch '^[a-f0-9]{64}$') { throw 'Cannot verify the rendered relay configuration hash.' }

function Get-OwnedRelay {
    $ids = @(Invoke-RelayDocker -CommandArgs @('container', 'ls', '--all', '--filter', 'name=^/alain-traffic-mediamtx$', '--format', '{{.ID}}', '--no-trunc'))
    if ($ids.Count -eq 0) { return $null }
    if ($ids.Count -ne 1 -or $ids[0] -notmatch '^[a-f0-9]{64}$') { throw 'Ambiguous relay container identity; no mutation was performed.' }
    $item = (Invoke-RelayDocker -CommandArgs @('inspect', $ids[0], '--format', '{{json .}}')) | ConvertFrom-Json
    $labels = $item.Config.Labels
    $mounts = @($item.HostConfig.Mounts)
    if ($item.Id -ne $ids[0] -or $item.Name -ne '/alain-traffic-mediamtx' -or
        $labels.'com.docker.compose.project' -ne 'alain-media' -or
        $labels.'com.docker.compose.service' -ne 'relay' -or
        $labels.'com.docker.compose.project.working_dir' -ne $linuxRoot -or
        $labels.'com.docker.compose.project.config_files' -ne "$linuxRoot/compose.media.yaml" -or
        $labels.'com.docker.compose.config-hash' -ne $expectedHash -or
        $labels.'org.alain.media.profile-sha256' -ne $profileHash -or
        $item.Config.Image -ne $expectedImage -or $mounts.Count -ne 1 -or
        $mounts[0].Source -ne "$linuxRoot/config/mediamtx.container.yml" -or
        $mounts[0].Target -ne '/mediamtx.yml' -or $mounts[0].ReadOnly -ne $true) {
        throw 'Relay name collision or deployment drift detected. Review the existing object before recreating it; no mutation was performed.'
    }
    return $item
}

$existing = Get-OwnedRelay

if ($Action -eq 'Start') {
    $ownedId = $null
    $waitCompleted = $false
    try {
        # Existing objects are started by verified ID; up never recreates them.
        if ($null -ne $existing) {
            $ownedId = $existing.Id
            Invoke-RelayDocker -CommandArgs @('start', $ownedId)
        } else {
            Invoke-RelayDocker -CommandArgs ($compose + @('up', '--detach', '--no-recreate', 'relay'))
            $created = Get-OwnedRelay
            if ($null -eq $created) { throw 'Relay container identity is missing after startup.' }
            $ownedId = $created.Id
        }
        $ready = $false
        for ($attempt = 0; $attempt -lt 20; $attempt++) {
            try {
                $paths = Invoke-RestMethod -Uri 'http://127.0.0.1:9997/v3/paths/list' -TimeoutSec 2
                if ($null -ne $paths.items -and $paths.items -is [System.Array]) { $ready = $true; break }
            } catch { }
            Start-Sleep -Milliseconds 500
        }
        if (-not $ready) {
            Invoke-RelayDocker -CommandArgs @('logs', '--tail', '30', $ownedId)
            throw 'Relay API is not reachable from Windows localhost. Inspect WSL forwarding and the dedicated bridge allowlist; do not widen listeners or disable security.'
        }
        Write-Output 'MediaMTX relay is available on localhost. Camera and analysis were not started.'
        Write-Output 'Keep this terminal open. Ctrl+C or stop-mediamtx.ps1 stops the relay.'
        # A foreground WSL command is necessary: systemd/Docker background
        # services alone do not keep the WSL instance alive.
        $containerExit = Invoke-RelayDocker -CommandArgs @('wait', $ownedId)
        $waitCompleted = $true
        if (($containerExit -join '').Trim() -ne '0') { throw "Relay exited with status $containerExit." }
    } catch [System.OperationCanceledException] {
        Write-Output 'Stopping MediaMTX relay after Ctrl+C.'
    } finally {
        # Never stop by a reusable name or stop other Compose services.
        # A completed wait means that run already ended. A second stop could
        # otherwise race with another explicit Start of the same container ID.
        if ($null -ne $ownedId -and -not $waitCompleted) { Invoke-RelayDocker -CommandArgs @('stop', '--timeout', '10', $ownedId) }
    }
} elseif ($Action -eq 'Stop') {
    if ($null -ne $existing) { Invoke-RelayDocker -CommandArgs @('stop', '--timeout', '10', $existing.Id) }
    Write-Output 'MediaMTX relay stopped. Camera and analysis controls were not changed.'
} else {
    if ($null -eq $existing -or -not $existing.State.Running) { throw 'The owned MediaMTX relay is stopped.' }
    Invoke-RelayDocker -CommandArgs ($compose + @('ps', '--all', 'relay'))
    try {
        $paths = Invoke-RestMethod -Uri 'http://127.0.0.1:9997/v3/paths/list' -TimeoutSec 2
        if ($null -eq $paths.items -or $paths.items -isnot [System.Array]) {
            throw 'Unexpected relay paths response.'
        }
        $paths | ConvertTo-Json -Depth 5
    } catch {
        throw 'MediaMTX control API is unavailable on Windows localhost.'
    }
}
