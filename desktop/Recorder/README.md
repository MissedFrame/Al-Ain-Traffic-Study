# Independent Windows field recorder

`AlAin.Recorder.exe` starts the existing Python field manager with an explicit campaign directory. Closing the camera wall has no effect on this process. The manager opens its own MediaMTX relay, waits for the operator to authorize recording and owns its FFmpeg processes and analysis queue. On restart it reconciles the archive, resets analysis controls and disarms the HSR schedule. Review outstanding work and re-arm explicitly.

## Run without installation

After building the desktop components, open PowerShell in the project root. Set `$field` to your existing commissioned local field folder. Keep the desktop and recorder on that same folder.

```powershell
$root = (Get-Location).Path
$field = (Resolve-Path -LiteralPath 'data\field').Path
$recorder = Join-Path $root 'output\desktop\Recorder\AlAin.Recorder.exe'
& $recorder check --root $root --home $field
if ($LASTEXITCODE -ne 0) { throw 'Review configuration, tools and available space.' }
$arguments = 'run --root "{0}" --home "{1}"' -f $root, $field
Start-Process -FilePath $recorder -ArgumentList $arguments -WorkingDirectory $root -WindowStyle Hidden
```

Check readiness after startup. A zero exit code from `status` means the manager initialized. Check relay, disk space, worker and per-camera states in the workspace before arming. The `check` command inspects files and capacity offline. It cannot confirm camera reachability or GPU inference.

```powershell
& $recorder status --root $root --home $field
```

To finish a shift, stop or disarm in Field cameras, wait for recordings to close and let the analysis queue drain. Then stop the manager from the same Windows login session.

```powershell
& $recorder stop --root $root --home $field
```

The user-session process is independent of the operator window. Windows sign-out, terminal hosts with process-tree cleanup and power loss can end a user-session process. For operation across Windows sign-out, use the optional service mode below. One owner is allowed per campaign. Leave any existing VS Code field owner in place until the shift ends.

## Optional Windows service deployment

This is an administrator deployment procedure for a separately provisioned Windows x64 machine. Building or opening the workstation does not register a service. The example uses PowerShell 7.3 or newer, a manual startup policy and the Windows LocalService account. The Service Control Manager path has to refer to a trusted deployment with administrator-controlled permissions. Never point it at an ordinary user-writable development checkout.

1. Provision the application and its locked Python environments at their final paths. Keep the executable, source tree, DLLs, models, Python environment files and parent directories writable only by trusted administrators. Verify releases and dependency integrity before registration. Ensure the selected local volume has adequate space. Store private camera credentials only in the protected field configuration.
2. Register the service on an approved deployment host in an elevated PowerShell window. The block refuses to replace an existing service and leaves the new service stopped. The service-specific SID lets administrators grant the recorder access to its data directories separately from other LocalService processes.

```powershell
$root = 'C:\Program Files\Al Ain Traffic Study'
$homeDir = 'C:\ProgramData\Al Ain Traffic Study\Field'
$binary = Join-Path $root 'output\desktop\Recorder\AlAin.Recorder.exe'
$line = '"{0}" service --root "{1}" --home "{2}"' -f $binary, $root, $homeDir
$name = 'AlAinTrafficRecorder'
$sc = Join-Path $env:SystemRoot 'System32\sc.exe'
if ($PSVersionTable.PSVersion -lt [version]'7.3') { throw 'Use PowerShell 7.3 or newer.' }
if (Get-Service -Name $name -ErrorAction SilentlyContinue) { throw 'Service already exists.' }
foreach ($path in @($binary, "$homeDir\cameras.json", "$root\scripts\field-cameras.py")) {
    if (!(Test-Path -LiteralPath $path -PathType Leaf)) { throw "Missing $path" }
}
& {
    $PSNativeCommandArgumentPassing = 'Standard'
    & $sc create $name binPath= $line start= demand obj= 'NT AUTHORITY\LocalService' DisplayName= 'Al Ain Traffic Recorder'
    if ($LASTEXITCODE -ne 0) { throw 'Registration failed.' }
    & $sc sidtype $name unrestricted
    if ($LASTEXITCODE -ne 0) { throw 'Check service SID before starting.' }
    & $sc qc $name
}
```

3. Inspect the service configuration and confirm that the binary and both directory arguments retain their quotes. Give `NT SERVICE\AlAinTrafficRecorder` read and execute access to the runtime and modify access to the field catalogue, preview, log and recording destinations. Keep sensitive configuration writable only by approved administrators. The dashboard uses this same local field home. Authorize trusted operators for the catalogue and media access they require. The current local file bridge assumes that these users are trusted with the campaign. Pre-create the GPU lock file at `.toolchain\.traffic-gpu.lock` on first deployment and grant the account read/write access to that file only within the toolchain. Never replace a live lock. Test GPU driver availability, private camera network access and any worker SSH configuration under the service identity.
4. Start the service in a maintenance window. Use an isolated rehearsal before real recording. Confirm that the service stays healthy when the operator signs out and back in, verify the recording timeline and check that restarting the service leaves schedules disarmed. Inspect any gaps after a hard shutdown.

```powershell
Start-Service -Name AlAinTrafficRecorder
Get-Service -Name AlAinTrafficRecorder
& $binary status --root $root --home $homeDir
```

After the shift is closed and the queue drained, use `Stop-Service -Name AlAinTrafficRecorder`. To remove an intentionally retired and stopped registration, run `sc.exe delete AlAinTrafficRecorder` and review access grants separately. Preserve all field files.

Microsoft documents [service registration](https://learn.microsoft.com/en-us/windows-server/administration/windows-commands/sc-create), [LocalService](https://learn.microsoft.com/en-us/windows/win32/services/localservice-account) and [service-specific SIDs](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_sid_info).

## Reproducible checks

Run from the repository root after installing project prerequisites. These tests use temporary field directories and a loopback-only synthetic video source. They do not register a service, open production cameras or load GPU models.

```powershell
.toolchain/dotnet/dotnet.exe restore desktop/Recorder/Recorder.csproj --locked-mode -r win-x64
.toolchain/dotnet/dotnet.exe publish desktop/Recorder/Recorder.csproj -c Release -r win-x64 --self-contained true --no-restore -o output/desktop/Recorder
.toolchain/python/cpython-3.12-windows-x86_64-none/python.exe -I desktop/Recorder/test_recorder.py
```

The checks cover bad configurations, stale ready markers, duplicate managers, legacy VS Code ownership, targeted shutdown, restart, unexpected supervisor exit during recording, archive hash continuity and a cleared heartbeat. The elevated Service Control Manager registration and Windows sign-out checks require a separate site rehearsal.
