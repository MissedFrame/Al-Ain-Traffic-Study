# Build the field workstation in a separate directory. Never replace the live dashboard dist.
[CmdletBinding()]
param([switch]$UiOnly, [switch]$ShortcutsOnly)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$target = Join-Path $root 'output\desktop'
$dotnet = Join-Path $root '.toolchain\dotnet\dotnet.exe'
$python = Join-Path $root '.toolchain\python\cpython-3.12-windows-x86_64-none\pythonw.exe'
$node = Join-Path $root '.toolchain\node\node.exe'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'
if (!(Test-Path -LiteralPath $python) -or !(Test-Path -LiteralPath $node)) {
    throw 'Complete the Windows project setup first.'
}
if (!$UiOnly -and !$ShortcutsOnly -and !(Test-Path -LiteralPath $dotnet)) {
    $sdk = '10.0.405'
    $expected = '0F6F74B00A3A610520F722AE54EF00FDD5039DF797EAE23F42ED705A0D7D156759CA4AEDBF888F5039D60D75E9A547E330E03E3F73A567A06C519FB09237C282'
    $downloads = New-Item -ItemType Directory -Force -Path (Join-Path $root '.toolchain\downloads')
    $zip = Join-Path $downloads.FullName "dotnet-sdk-$sdk-win-x64.zip"
    if (!(Test-Path -LiteralPath $zip)) {
        & curl.exe --fail --location --retry 2 "https://builds.dotnet.microsoft.com/dotnet/Sdk/$sdk/dotnet-sdk-$sdk-win-x64.zip" -o $zip
        if ($LASTEXITCODE) { throw 'Windows SDK download failed' }
    }
    $stream = [IO.File]::OpenRead($zip)
    $sha = [Security.Cryptography.SHA512]::Create()
    try { $actual = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','') }
    finally { $stream.Dispose(); $sha.Dispose() }
    if ($actual -ne $expected) { throw "Invalid .NET SDK checksum. Check $zip" }
    $folder = New-Item -ItemType Directory -Force -Path (Split-Path $dotnet)
    & tar.exe -xf $zip -C $folder.FullName
    if ($LASTEXITCODE) { throw 'SDK extraction failed' }
}
New-Item -ItemType Directory -Path $target -Force | Out-Null
if (!$UiOnly -and !$ShortcutsOnly) {
    foreach ($name in 'Operator','Recorder') {
        & $dotnet publish (Join-Path $root "desktop\$name") -c Release -p:RestoreLockedMode=true -o (Join-Path $target $name)
        if ($LASTEXITCODE) { throw "Cannot publish $name. Check NuGet and close the corresponding program before rebuilding it." }
    }
}
if (!$ShortcutsOnly) {
    Push-Location (Join-Path $root 'frontend')
    try {
        $env:VITE_API_URL = ''
        & $node node_modules/typescript/bin/tsc -b
        if ($LASTEXITCODE) { throw 'TypeScript check failed' }
        # Only Vite-generated assets belong in this directory. Do not ship retired
        # hashed bundles from earlier builds, or clean a redirected folder.
        $ui = Join-Path $target 'ui'
        foreach ($folder in @((Join-Path $root 'output'), $target, $ui)) {
            if ((Test-Path -LiteralPath $folder) -and
                ((Get-Item -LiteralPath $folder -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Desktop build output cannot be a link.'
            }
        }
        & $node node_modules/vite/bin/vite.js build --outDir $ui --emptyOutDir
        if ($LASTEXITCODE) { throw 'Desktop assets build failed' }
    } finally { Pop-Location }
}

if (!$UiOnly) {
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut((Join-Path $target 'Al Ain Traffic Study.lnk'))
    $shortcut.TargetPath = $python
    $shortcut.Arguments = '-I -S scripts/run-python.py --venv backend/.venv -- scripts/start-desktop.py'
    $shortcut.WorkingDirectory = $root
    $shortcut.IconLocation = (Join-Path $target 'Operator\AlAin.Operator.exe') + ',0'
    $shortcut.Description = 'Al Ain Traffic Study camera wall and field controls'
    $shortcut.Save()
    $panes = @{ 'Projects' = 'projects'; 'Review Studio' = 'review'; 'Accounts and audit' = 'access' }
    foreach ($pane in $panes.GetEnumerator()) {
        $link = $shell.CreateShortcut((Join-Path $target ($pane.Key + '.lnk')))
        $link.TargetPath = $python
        $link.Arguments = $shortcut.Arguments + ' --' + $pane.Value
        $link.WorkingDirectory = $root
        $link.IconLocation = $shortcut.IconLocation
        $link.Description = 'Al Ain Traffic Study - ' + $pane.Key
        $link.Save()
    }
    $managed = $shell.CreateShortcut((Join-Path $target 'Start Field Recorder and Wall.lnk'))
    $managed.TargetPath = $python
    $managed.Arguments = $shortcut.Arguments + ' --with-recorder'
    $managed.WorkingDirectory = $root
    $managed.IconLocation = $shortcut.IconLocation
    $managed.Description = 'Start the independent local field manager and open the wall'
    $managed.Save()
    $demo = $shell.CreateShortcut((Join-Path $target 'Ten Camera Simulation.lnk'))
    $demo.TargetPath = $python
    $demo.Arguments = $shortcut.Arguments + ' --demo'
    $demo.WorkingDirectory = $root
    $demo.IconLocation = $shortcut.IconLocation
    $demo.Description = 'Five-minute recording demo with ten local traffic videos'
    $demo.Save()
    Write-Host "Windows shortcut created in $target"
}
