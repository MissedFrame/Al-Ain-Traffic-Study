# Windows workstation backup and recovery

Use this procedure before updating an installation, after completing a field campaign and before changing storage. The command writes a private, local snapshot and restores only to a new directory. It sends nothing off the computer.

## Scope

- The snapshot contains the workstation user and audit registry, managed projects, imported recordings, the selected field campaign, HSR plans and tube databases, counting settings, review decisions, analysis results and every sealed video in the field archive indexes. It retains the original uploaded MP4 when the import made a separate video-only copy.
- A project can be backed up before recorder startup. A verified MP4 can be backed up before analysis. Published imports and project IDs survive a restore. Unpublished staging directories, transient previews, logs, generated exports and unrelated files are excluded.
- The browser dashboard's PostgreSQL databases, executable code, models and the Windows service registry are outside this snapshot. Keep the workstation installation package and use the separate study backup procedure for PostgreSQL.
- Source camera credentials, identities, recordings and reviewer information are sensitive. On Windows the command sets a private access control list for the current Windows user. The snapshot is **unencrypted**. Keep it on trusted, access-controlled local storage, preferably an encrypted second physical drive. Do not upload, sync or distribute this directory. A SHA-256 receipt detects changes relative to a known good receipt. It does not authenticate whoever created a snapshot.

## Prepare

1. Finish recordings, disarm schedules and let analysis finish. Stop the idle recorder in each workspace. Stop registered recorder services by their normal Windows procedure. Close all workstation windows. Do not import, edit or run another backup during the copy.
2. Sign in as an assigned workstation administrator. Preserve that Windows account and its security identifier. Windows account passwords are managed outside this application.
3. Choose an existing private parent directory on a local fixed or removable drive. Leave room for the complete data plus at least 2 GiB of reserve. Both the snapshot and recovery destination must be new absolute paths with existing parents. Network drives, symbolic links, redirected folders and hard-linked evidence are unsuitable.
4. The default data root is `data` under the checkout or under the installation root beside `versions`. If the project uses `ALAIN_FIELD_HOME`, check its value. You can select the exact campaign with `--home`. An explicit `--data-dir` defaults to its own `field` subfolder.

## Create and verify

In PowerShell, open the project root or the installed version directory containing `scripts`. The following example assumes that the local folder `D:\TrafficBackups` already exists. Replace that path with the location selected for this workstation.

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$tool = @('-I', '-S', 'scripts/run-python.py', '--venv', 'backend/.venv', '--', 'scripts/desktop-recovery.py')
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$snapshot = Join-Path 'D:\TrafficBackups' "workstation-$stamp"
$result = & $python @tool create --destination $snapshot
if ($LASTEXITCODE) { throw 'Backup failed. Keep the original files in place.' }
$receipt = ($result | ConvertFrom-Json).manifest_sha256
$result
& $python @tool verify --snapshot $snapshot --expected-sha256 $receipt
if ($LASTEXITCODE) { throw 'Snapshot verification failed.' }
```

Save the printed receipt separately in an approved local maintenance record. Before a later restore, set `$snapshot` and `$receipt` to their previously recorded values. A known receipt is useful if a snapshot has been moved. Preserve file modification times when moving a snapshot because field archive verification checks them.

## Restore and inspect

```powershell
$restored = Join-Path 'D:\TrafficBackups' ("restored-" + (Get-Date -Format 'yyyyMMdd-HHmmss'))
& $python @tool restore --snapshot $snapshot --expected-sha256 $receipt --destination $restored
if ($LASTEXITCODE) { throw 'Restore failed. Keep the original installation intact.' }
```

The command reads back and checks the staged files before publishing the recovered tree. It restores catalogs against the final local `recordings` paths, clears recorder and scheduler commands, and leaves cameras and analysis disarmed. Previously external archives become local to the restored campaign. The snapshot and original installation remain separate.

Verify counts and media before resuming field work. To inspect the recovered installation in isolation, deploy a separate workstation release with an unused data path, then restore directly into that release's still absent `data` directory. Open it using the intended administrator's Windows account. Inspect account membership, audit entries, project dates, sample clips, prior review decisions and HSR totals. Ensure the intended Windows user or service identity has appropriate filesystem access. Do not enable recording until checking camera assignments, clock health, storage and the relay port.

Do not move a restored tree to another path. The catalog references the resolved final directory. Restore again to the desired fresh path instead. Keep earlier verified snapshots until the recovery has been accepted.

## Failure handling

A refusal can indicate a running recorder, an open epoch, unrecognized account data, missing media, insufficient space, an invalid project, or files changed during the backup. Preserve the original, reconcile the affected campaign under its existing owner and retry with another new destination. If a known receipt fails, retain the suspect copy for investigation and use a different verified local snapshot. Do not create a replacement administrator by deleting the user registry.
