param([string]$Distribution = 'Ubuntu-24.04', [switch]$PreferNative)
$ErrorActionPreference = 'Stop'
if ($PreferNative) {
    $nativeDir = Join-Path (Split-Path $PSScriptRoot -Parent) '.toolchain\mediamtx'
    $nativeExe = Join-Path $nativeDir 'mediamtx.exe'
    $nativeConfig = Join-Path $nativeDir 'local.yml'
    if ((Test-Path -LiteralPath $nativeExe -PathType Leaf) -and
        (Test-Path -LiteralPath $nativeConfig -PathType Leaf)) {
        & $nativeExe $nativeConfig
        exit $LASTEXITCODE
    }
}
& (Join-Path $PSScriptRoot 'media-relay.ps1') -Action Start -Distribution $Distribution
