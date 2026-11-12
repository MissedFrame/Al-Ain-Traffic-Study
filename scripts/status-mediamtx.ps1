param([string]$Distribution = 'Ubuntu-24.04')
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'media-relay.ps1') -Action Status -Distribution $Distribution
