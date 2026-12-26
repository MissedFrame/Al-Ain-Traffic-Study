<#
.SYNOPSIS
Prepare a local vehicle classification review from a short MP4.
.EXAMPLE
& .\scripts\itc-recognize.ps1 -Video .\approach.mp4 -Output .\output\approach-check -Line 0.03,0.5,0.97,0.5
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$Video,
    [Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$Output,
    [double[]]$Line = @(0.03, 0.5, 0.97, 0.5),
    [switch]$PreferSide
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$runner = Join-Path $PSScriptRoot 'run-python.py'
$source = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Video)
$target = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
if ($source.StartsWith('\\') -or $target.StartsWith('\\')) {
    throw 'Use a local MP4 and local output folder.'
}
if ([IO.Path]::GetExtension($source) -ne '.mp4' -or -not (Test-Path -LiteralPath $source -PathType Leaf)) {
    throw 'Select a local MP4 of up to 180 seconds.'
}
if (Test-Path -LiteralPath $target) {
    throw "Choose a new output folder. The path already exists at $target"
}
if ($Line.Count -ne 4) {
    throw 'Use four normalized coordinates for -Line.'
}
$coordinates = foreach ($point in $Line) {
    if ([double]::IsNaN($point) -or $point -lt 0 -or $point -gt 1) {
        throw 'Line coordinates must be finite values between 0 and 1.'
    }
    $point.ToString('R', [Globalization.CultureInfo]::InvariantCulture)
}
if ([Math]::Pow($Line[2] - $Line[0], 2) + [Math]::Pow($Line[3] - $Line[1], 2) -lt 0.0001) {
    throw 'The counting line must span at least 1% of the normalized image.'
}
foreach ($model in @('qwen\model.safetensors', 'siglip2\model.safetensors', 'axle.pt')) {
    if (-not (Test-Path -LiteralPath (Join-Path $root ".toolchain\itc-vision\$model") -PathType Leaf)) {
        throw "Missing $model. From the checkout root, run & '$python' -B -I -S scripts/setup-itc-vision.py before recognition."
    }
}
foreach ($item in @($python, $runner, "$PSScriptRoot\itc-video-tracks.py", "$PSScriptRoot\itc-predict.py",
        "$PSScriptRoot\itc-commercial.py", "$PSScriptRoot\itc-chassis.py", "$PSScriptRoot\itc-report.py",
        "$root\vision-openvino\.venv\pyvenv.cfg", "$root\.toolchain\uvh26\.venv\pyvenv.cfg",
        "$root\backend\.venv\pyvenv.cfg")) {
    if (-not (Test-Path -LiteralPath $item -PathType Leaf)) {
        throw "The local checkout is incomplete. Missing $item"
    }
}

function Invoke-ItcRecognitionStage {
    param([string]$Environment, [string]$Script, [string[]]$StageArguments)
    $venv = Join-Path $root $Environment
    $program = Join-Path $PSScriptRoot $Script
    Write-Host "Running $Script"
    & $python -B -I -S $runner --venv $venv -- $program @StageArguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Script stopped with exit code $LASTEXITCODE. Retained any partial results in $target"
    }
}

$extract = @('--video', $source, '--output', $target, '--line') + $coordinates
if ($PreferSide) { $extract += '--prefer-side' }
$folderArgs = @('--input', $target)
$offline = $env:HF_HUB_OFFLINE
$install = $env:YOLO_AUTOINSTALL
try {
    $env:HF_HUB_OFFLINE = '1'
    $env:YOLO_AUTOINSTALL = 'False'
    Invoke-ItcRecognitionStage 'vision-openvino\.venv' 'itc-video-tracks.py' $extract
    Invoke-ItcRecognitionStage '.toolchain\uvh26\.venv' 'itc-predict.py' $folderArgs
    Invoke-ItcRecognitionStage '.toolchain\uvh26\.venv' 'itc-commercial.py' $folderArgs
    Invoke-ItcRecognitionStage '.toolchain\uvh26\.venv' 'itc-chassis.py' $folderArgs
    Invoke-ItcRecognitionStage 'backend\.venv' 'itc-report.py' $folderArgs
} finally {
    $env:HF_HUB_OFFLINE = $offline
    $env:YOLO_AUTOINSTALL = $install
}
$report = Join-Path $target 'review.html'
if (-not (Test-Path -LiteralPath $report -PathType Leaf)) {
    throw "The workflow ended without a review page at $report"
}
Write-Host "Open the local review page at $report"
