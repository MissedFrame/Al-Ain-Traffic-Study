# Local backup, isolated recovery and retention

These tools cover the bundled Windows live and Review Studio installation. They run entirely on this computer by default. No upload, Windows task registration, file removal or database migration happens when you install the scripts. Local protection ends if the drive fails or the host is lost.

## Create a verified recovery point

1. Finish recording, drain analysis and reporting, and stop the dashboard, Studio and any independent PostgreSQL tasks. Leave both databases shut down until verification completes. Never remove a PostgreSQL PID marker to bypass this check.
2. In VS Code, use the local backup task, or run the following from the repository root in PowerShell.
3. Save the resulting snapshot path, creation time and digest in your recovery log. Preserve the matching source checkout and locked toolchain separately. Restrict access to the machine and its backups.

```powershell
$python = '.\.toolchain\python\cpython-3.12-windows-x86_64-none\python.exe'
$backup = '.\scripts\study_backup.py'
$receipt = & $python -I -S $backup create --local-only --destination .\output\local-backups
if ($LASTEXITCODE -ne 0) { throw 'Backup failed' }
$point = $receipt | ConvertFrom-Json
$point
& $python -I -S $backup verify --snapshot $point.snapshot
if ($LASTEXITCODE -ne 0) { throw 'Verification failed' }
```

Only the default `output/local-backups` path is created automatically. Each run creates a unique generation with a private Windows ACL. The tool refuses reparse points, a running or unclean cluster and insufficient free space. It checks both PostgreSQL 18 system identities with `pg_controldata` before and after the copy. It rereads the snapshot and original file contents, checks digests and compares a second inventory before publishing `snapshot.backup`. A failed operation can leave a protected partial file or directory. Treat it as incomplete.

**Local-only backups contain private data in cleartext**, including database credentials and footage. File digests detect accidental damage. They cannot prove authenticity against a party able to rewrite a whole unencrypted archive. Only restore trusted snapshots. The tool also supports a separate authenticated encryption option below.

### Scope and limits

The snapshot includes `data/` with both PostgreSQL clusters, WAL directories, SQLite databases and sidecars, saved runs, studies, reports, retained media and manifests. It also captures `.env`, `config/`, `models/` and top-level JSON receipts from `.toolchain/`. Recognized shared Studio MP4 hard links are stored once and recreated on a filesystem that supports hard links. The backup checks the content-addressed master name against its SHA-256 digest. Empty directories and file modification times are preserved. Source ACLs and original filesystem file IDs are not portable.

The tool excludes source code, virtual environments, installed executables, private datasets outside the listed paths, `output/` and external PostgreSQL services or tablespaces. Keep old backup files outside `data/` to avoid repeatedly backing them up. If using custom media directories or an external server, protect those independently. Use a matching PostgreSQL 18 Windows runtime on recovery. These are **cold snapshots**. The latest successful point determines recoverable data. Continuous recovery to a timestamp requires an independent WAL archive and matching base backup per cluster. See [PostgreSQL filesystem backup requirements](https://www.postgresql.org/docs/18/backup-file.html), [continuous archiving](https://www.postgresql.org/docs/18/continuous-archiving.html) and [SQLite WAL lifecycle](https://sqlite.org/wal.html).

## Rehearse a restore

Choose an absent directory under `output/`. The original installation is never the target. Local mode requires a snapshot under this checkout's output directory. For a recovery on a replacement machine, provision the same application version and toolchain and put the trusted recovery generation in that checkout's output directory first.

```powershell
$target = Join-Path .\output ('recovery-' + [guid]::NewGuid().ToString('N'))
& $python -I -S $backup restore --snapshot $point.snapshot --target $target
if ($LASTEXITCODE -ne 0) { throw 'Restore failed' }
```

The command verifies the full stream before creating staging files and rereads every restored file. It verifies the PostgreSQL control identities and clean shutdown state. It checks each restored `.sqlite` and `.sqlite3` database on a temporary copy with its WAL or rollback journal, preserving the restored files. The returned counts include pending outbox rows and UVH histories without a terminal receipt. Investigate any nonzero count before publishing results. A failed check leaves the requested final target absent.

No server is started. This verifies physical recovery. Complete a service-level drill on an isolated machine or test harness with different ports, no publish or capture access and independent environment settings. Never launch the recovered `.env` against the current installation. Check system identity, actual schema revisions, per-session frame watermarks, reviews, outstanding journal entries, classification history, crossings and export receipts. Exercise replay across the PostgreSQL-commit/SQLite-acknowledgement boundary. Rebuild derived Studio projections through the normal review preparation step after a move, as the original inode and creation time change. Keep existing evidence receipts unchanged. Record actual recovery time and the age of the last verified recovery point.

## Optional daily automation

The installer below previews a Windows Task Scheduler entry. Choose an idle window after the normal clean shutdown. Run it without `-WhatIf` only when the displayed schedule and folder are appropriate. The destination must already exist for the installer. Run the manual backup first.

```powershell
.\scripts\register-study-backup.ps1 -LocalOnly -Destination .\output\local-backups -At '02:00' -WhatIf
```

The task runs under the current signed-in account with limited privileges and skips overlapping starts. It does not start or stop any service. If the machine is asleep, the account is signed out or either cluster is running, a new point may be missed. Check **Last Run Result** in Task Scheduler and the latest verified generation time. A nonzero process exit indicates failure. The installer does not replace existing tasks. Every generation is a full copy. Plan disk capacity for the retained generations, a full recovery target and additional scratch space. The tool reserves 2 GiB on the recording drive during preflight. A concurrent workload can still consume free space.

## Review retention safely

```powershell
& $python -I -S .\scripts\study_retention.py
& $python -I -S .\scripts\study_retention.py --run-days 90 --backup-days 30 --keep-backups 2 --min-free-gib 20
```

The preview is read-only. It reports allocated file lengths counted once per distinct retained media file, logical bytes across all shared paths, local free space, protected counts and candidates for manual **archive review**. These are suggested review ages. The disk warning never grants permission to purge. The command has no delete or apply mode.

- A completed log needs coherent status and manifest receipts, a drained journal, matching counts, a released slot, successful review and classification completion, and no known holds or references. Incomplete, failed, manually stopped, changing or ambiguous runs stay protected. A Studio report folder or matching IDs in study metadata protect the corresponding log. Unreadable or opaque study references block log suggestions.
- All media and evidence files stay in place. Archive review means considering an additional verified copy of a log. The preview cannot check external reports, operator records in PostgreSQL, full evidence hashes or every external dependency. Check those independently.
- The newest two recognizable backup generations are protected by default, along with incomplete generations and explicit holds. A run or media hold protects all generations because they may contain that material. Candidate backup headers have only been inspected. Perform full verification and an isolated restore before considering any change to storage.

Optional holds live in `data/retention-holds.json`. Use `--holds-file` to point to an alternative. An explicitly requested missing or malformed file fails closed. Supply exact canonical run UUIDs, lowercase 64-character media SHA-256 values or generation folder names. Use `--backup-directory` to inspect another existing folder under `output/`.

```json
{
  "version": 1,
  "runs": [],
  "media_sha256": [],
  "backups": []
}
```

## Optional encrypted snapshots

The local-only path requires only the bundled Python. Authenticated encryption uses the locked [PyNaCl](https://pynacl.readthedocs.io/) binding to [libsodium secretstream](https://doc.libsodium.org/secret-key_cryptography/secretstream). The first locked uv run may retrieve dependencies. Backup content stays local. Keep a separate authorized copy of the private key. Losing it makes recovery impossible.

Set `$key` to a fresh file in an existing private folder outside the checkout and backup destination. Generate it once and reuse it for the same backup set. Do not put key contents on a command line.

```powershell
$uv = '.\.toolchain\uv\uv.exe'
$runner = @('run','--locked','--python',$python,'--script',$backup)
$key = Read-Host 'New key file path outside this checkout'
& $uv @runner keygen --key-file $key
if ($LASTEXITCODE -ne 0) { throw 'Key generation failed' }
$receipt = & $uv @runner create --destination .\output\local-backups --key-file $key
if ($LASTEXITCODE -ne 0) { throw 'Encrypted snapshot failed' }
$encrypted = $receipt | ConvertFrom-Json
& $uv @runner verify --snapshot $encrypted.snapshot --key-file $key
if ($LASTEXITCODE -ne 0) { throw 'Encrypted verification failed' }
```

For recovery use the same runner and append `--key-file $key` to the restore command. For an optional encrypted schedule replace `-LocalOnly` with `-KeyFile $key` after a successful manual run. The schedule uses the already cached locked runtime in offline mode.

## Prepare for off-site recovery

Off-site transfer is disabled. The backup tool produces a file and has no cloud credentials or upload client. To rehearse the handoff locally, use the encrypted generation above. Keep it in a private, unsynchronized directory. This check reads only the named generation and prints a receipt for the encrypted file.

```powershell
if (-not $encrypted.encrypted -or -not $encrypted.verified) { throw 'Expected a verified encrypted snapshot' }
$check = & $uv @runner verify --snapshot $encrypted.snapshot --key-file $key
if ($LASTEXITCODE -ne 0) { throw 'Encrypted verification failed' }
$checked = $check | ConvertFrom-Json
if (-not $checked.encrypted -or -not $checked.verified -or $checked.digest -ne $encrypted.digest) {
    throw 'Snapshot does not match the encrypted backup receipt'
}
$file = Get-Item -LiteralPath $encrypted.snapshot
$sha = [System.Security.Cryptography.SHA256]::Create()
$stream = $file.OpenRead()
try {
    $hash = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant()
} finally {
    $stream.Dispose()
    $sha.Dispose()
}
[pscustomobject]@{ Generation = $file.Directory.Name; Bytes = $file.Length; SHA256 = $hash }
```

Before enabling a transfer, record the approved destination, storage region, access owners, key custodian, retention period, backup window and acceptable data loss and recovery time. Prepare an independent copy of the key in approved secure storage. Keep the file receipt separate from the archive.

1. After approval, transfer only the verified encrypted `snapshot.backup` under its unique generation name. Never synchronize the entire backup directory. It can also contain cleartext generations or partial files. Keep the key separate.
2. Retrieve the uploaded generation into a fresh private folder and compare its size and SHA-256 with the local receipt. The file SHA-256 covers ciphertext. The backup tool's digest checks the decoded records.
3. Use the encrypted runner to verify and restore the retrieved file on an isolated host. Check both services and the same saved studies as in the local rehearsal. Record the newest recovered data time and elapsed recovery time. Keep the local recovery point until the off-site drill passes.
