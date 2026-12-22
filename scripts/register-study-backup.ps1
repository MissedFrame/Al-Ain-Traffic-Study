# Optional installer. Runs under the current non-elevated interactive account.
[CmdletBinding(SupportsShouldProcess=$true, DefaultParameterSetName='Local')]
param(
    [Parameter(Mandatory=$true)] [string] $Destination,
    [Parameter(Mandatory=$true, ParameterSetName='Local')] [switch] $LocalOnly,
    [Parameter(Mandatory=$true, ParameterSetName='Encrypted')] [string] $KeyFile,
    [ValidatePattern('^([01][0-9]|2[0-3]):[0-5][0-9]$')] [string] $At='02:00'
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$script = Join-Path $PSScriptRoot 'study_backup.py'
$executable = $python
$destinationDirectory = Get-Item -LiteralPath $Destination -Force
if (-not $destinationDirectory.PSIsContainer -or $destinationDirectory.PSProvider.Name -ne 'FileSystem' -or
        -not $destinationDirectory.Parent) {
    throw 'Select an existing private directory below the volume root.'
}
$path = $destinationDirectory.FullName
if ($LocalOnly) {
    $output = Join-Path $root 'output'
    if (-not ($path + '\').StartsWith(($output + '\'), [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Local snapshots must stay in the output directory of this checkout.'
    }
    $arguments = '-I -S "{0}" create --local-only --destination "{1}"' -f $script, $path
} else {
    $key = Get-Item -LiteralPath $KeyFile -Force
    if ($key.PSIsContainer -or $key.PSProvider.Name -ne 'FileSystem' -or $key.Length -ne 32 -or
            $key.FullName.StartsWith(($root + '\'), [StringComparison]::OrdinalIgnoreCase) -or
            $key.FullName.StartsWith(($path + '\'), [StringComparison]::OrdinalIgnoreCase)) {
        throw 'Keep the 32-byte backup key outside both checkout and destination.'
    }
    $executable = Join-Path $root '.toolchain\uv\uv.exe'
    $arguments = 'run --offline --locked --python "{0}" --script "{1}" create --key-file "{2}" --destination "{3}"' -f $python, $script, $key.FullName, $path
}
foreach ($file in @($python, $executable, $script)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw 'The backup runtime is missing.' }
}
$time = [datetime]::ParseExact($At, 'HH:mm', [Globalization.CultureInfo]::InvariantCulture)
$account = [Security.Principal.WindowsIdentity]::GetCurrent()
$name = 'Al Ain Traffic Study - Backup - ' + $account.User.Value
if ($PSCmdlet.ShouldProcess('Al Ain Traffic Study', "Register daily cold backup at $At")) {
    $action = New-ScheduledTaskAction -Execute $executable -Argument $arguments -WorkingDirectory $root
    $trigger = New-ScheduledTaskTrigger -Daily -At $time
    $principal = New-ScheduledTaskPrincipal -UserId $account.Name -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 12)
    # Register without -Force so existing tasks can never be replaced silently.
    if (Get-ScheduledTask -TaskName $name -TaskPath '\' -ErrorAction SilentlyContinue) {
        throw 'This account already has a study backup task. Inspect it before making changes.'
    }
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Verified cold backup. Requires both study databases and capture to be stopped.'
}
