# Backup & Restore Toolkit

[![Checks](https://github.com/cuzzaintit321/backup-restore-toolkit/actions/workflows/checks.yml/badge.svg)](https://github.com/cuzzaintit321/backup-restore-toolkit/actions/workflows/checks.yml)

![backup-restore-toolkit project banner](docs/project-banner.webp)

A small Linux file-backup CLI with SHA-256 manifests, verified archives, isolated restores, structured logging, and optional hardened systemd scheduling.

## Contents

- [Requirements and installation](#requirements-and-installation)
- [Try a complete recovery](#try-a-complete-recovery)
- [Workflow](#workflow)
- [Inspect an archive safely](#inspect-an-archive-safely)
- [CLI options, logs, and limits](#cli-options-logs-and-limits)
- [Optional daily user timer](#optional-daily-user-timer)
- [Architecture](#architecture)
- [Validation and backup verification](#validation-and-backup-verification)
- [What this demonstrates](#what-this-demonstrates)
- [Commercial Licensing](#commercial-licensing)

## Requirements and installation

Requires Linux and Python 3.11 or newer. Only the Python standard library is required at runtime — no third-party Python packages are needed.

```bash
git clone https://github.com/cuzzaintit321/backup-restore-toolkit.git
cd backup-restore-toolkit
python3 backup.py --version
```

## Try a complete recovery

```bash
mkdir -p demo/source
printf 'A file worth keeping\n' > demo/source/notes.txt
python3 backup.py create demo/source demo/archives
```

Copy the archive path printed by the command, then use it below:

```bash
python3 backup.py verify demo/archives/BACKUP_FILENAME.tar.gz
python3 backup.py list demo/archives/BACKUP_FILENAME.tar.gz
python3 backup.py restore demo/archives/BACKUP_FILENAME.tar.gz demo/restored
diff -r demo/source demo/restored
```

The restore target must not exist (including as a dangling symlink). The original directory is never overwritten. `diff` should produce no output and exit successfully for this example.

## Workflow

1. Traverse regular files and directories without following symlinks (`os.fwalk` + `O_NOFOLLOW` where supported); skip symlinks with a warning and reject non-regular files (such as FIFOs or sockets).
2. Write a gzip-compressed tar archive and a JSON manifest (`version: 1`) recording file sizes and SHA-256 checksums, rejecting files modified while being read.
3. Verify the completed temporary archive before durably publishing it with `fsync`, `os.link`, and directory `fsync`.
4. During `verify`, `list`, and `restore`, reject unsafe paths (including traversal, backslashes, and null bytes), duplicate members, unsupported entry types, invalid sizes, conflicting file/directory hierarchies, checksum mismatches, and unlisted entries.
5. Restore into a private `0o700` staging directory while re-hashing extracted payloads, then atomically rename into the new target directory only after full verification and copy completion.

Backups use a UTC timestamp plus random suffix (`backup-YYYYMMDDTHHMMSSZ-<hex>.tar.gz`). A failed or interrupted (`SIGINT`/`SIGTERM`) backup removes its temporary archive; a failed or interrupted restore removes its staging directory. SHA-256 detects accidental corruption; it does **not** authenticate an archive against a malicious author who can also rewrite the manifest.

## Inspect an archive safely

Use `python3 backup.py list ARCHIVE.tar.gz` to print verified file paths, sizes, and directory names as JSON without extracting anything. The command verifies the SHA-256 manifest and configured size limit before printing contents and refuses corrupted or malformed archives.

## CLI options, logs, and limits

```bash
python3 backup.py --log-file backup.log create ~/Documents ~/Backups
python3 backup.py create ~/Documents ~/Backups --max-gib 20
python3 backup.py verify ARCHIVE.tar.gz --max-gib 20
python3 backup.py list ARCHIVE.tar.gz --max-gib 20
python3 backup.py restore ARCHIVE.tar.gz ~/RecoveredDocuments --max-gib 20
```

- **Default limits:** `10` GiB uncompressed payload across archive entries (including `manifest.json`), `100,000` entries, and `16` MiB manifest size. `create`, `verify`, `list`, and `restore` all accept a positive finite `--max-gib` override. These are resource guardrails, not a sandbox against arbitrary hostile archives.
- **Permissions and metadata:** The CLI sets `umask 0o077`. Restored files always use mode `0o600` and directories use `0o700`; `--log-file` rejects symlink targets and creates new log files with `0o600`. Ownership, executable bits, original permissions, timestamps, extended attributes, ACLs, device nodes, and symlinks are not preserved.
- **Exit codes:** `0` on success, `1` on operational or verification failure, `2` on invalid CLI arguments, `130` on `SIGINT`, and `143` on `SIGTERM`.
- **Operational scope:** Back up ordinary static document trees rather than a whole operating system. No encryption, automatic deletion, retention, upload, or offsite replication is implemented. Keep archives on a trusted filesystem and use a separate device for disaster recovery.
- **Consistency scope:** This is not a filesystem snapshot. Concurrent edits cause backup failure, and different files are not transactionally consistent with each other. Stop writers before backing up critical data and use database-native dump/snapshot tools for databases.

## Optional daily user timer

Review `systemd/portfolio-backup.service` and adjust paths if needed. The example expects the repository at `~/backup-restore-toolkit`, `~/Documents` as source, and `~/Backups` as destination. Ensure the destination directory exists beforehand because `ProtectSystem=strict` pairs with `ReadWritePaths=%h/Backups`:

```bash
mkdir -p ~/.config/systemd/user ~/Backups
cp systemd/portfolio-backup.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now portfolio-backup.timer
systemctl --user list-timers portfolio-backup.timer
journalctl --user -u portfolio-backup.service
```

The timer runs around `19:00` in the host's local timezone with up to 10 minutes of randomized jitter and `Persistent=true`. Disable it with `systemctl --user disable --now portfolio-backup.timer`.

Note: `systemd/portfolio-backup.service` applies `NoNewPrivileges=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectSystem=strict`, `ReadWritePaths=%h/Backups`, kernel/cgroup/clock/hostname protections, `RestrictNamespaces=yes`, `RestrictAddressFamilies=AF_UNIX`, `LockPersonality=yes`, `MemoryDenyWriteExecute=yes`, `SystemCallArchitectures=native`, and an empty `CapabilityBoundingSet=`. In per-user `systemd --user` managers, `ProtectSystem=strict` and `PrivateTmp=yes` implicitly enable `PrivateUsers=yes` and require kernel/AppArmor support for unprivileged user namespaces. User timers also require an active user service manager (or lingering enabled if running while logged out).

## Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the archive format, manifest v1 schema, atomic create/restore lifecycles, and threat model, and [CHANGELOG.md](CHANGELOG.md) for release history.

## Validation and backup verification

Run the local verification suite:

```bash
ruff check .
bandit -r backup.py tests
python3 -m compileall -q backup.py tests
python3 -W error::ResourceWarning -m unittest discover -s tests -v
systemd-analyze verify systemd/portfolio-backup.service systemd/portfolio-backup.timer
```

Sixteen unit tests in `tests/test_backup.py` verify round-trip recovery (including empty files/dirs and Unicode paths), `0o600`/`0o700` permission enforcement under permissive umasks, overwrite/recursion/broken-symlink refusal, file/directory/broken symlink skipping, non-regular file rejection, checksum corruption and mid-restore tampering rejection, truncated gzip handling, tar-slip/path-traversal and special-entry rejection, malformed manifest and hierarchy-conflict checks, size/entry bounds, mid-backup mutation detection, CLI end-to-end exit codes and `--log-file` safety, and `SIGINT`/`SIGTERM` cleanup.

To verify real backup recoverability periodically on a host:

1. Run `python3 backup.py list <archive>` and `python3 backup.py verify <archive>`.
2. Periodically restore into a scratch directory and compare critical files (`diff -r` or checksum spot-check), then remove the scratch directory.

Live systemd timer execution remains untested on a real systemd user manager in CI.

## What this demonstrates

Recovery-oriented engineering, structured SHA-256 archive verification, TOCTOU-resistant file traversal, atomic filesystem writes, signal-safe cleanup, clean CLI exit codes/logging, and systemd service sandboxing. It is a portfolio tool, not a replacement for mature enterprise backup software.

## Commercial Licensing

Original proprietary material is reserved to Jason Paul Edwards. Commercial use, redistribution, resale and white-label licensing require prior written authorization and agreed licensing fees, except where existing licenses, applicable law or GitHub terms permit otherwise. Third-party materials retain their respective licenses.

For pricing and licensing inquiries, visit [jasonpauledwards.com](https://jasonpauledwards.com/). See [LICENSE](LICENSE) for applicable terms.
