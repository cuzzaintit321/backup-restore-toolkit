# Architecture

## Overview

`backup-restore-toolkit` is a zero-dependency Python (>= 3.11) CLI and library for creating, verifying, inspecting, and restoring directory backups on Linux using compressed tar archives (`.tar.gz`) paired with an embedded SHA-256 JSON manifest.

The repository is intentionally compact and self-contained:

| Component | Purpose |
| --- | --- |
| [`backup.py`](../backup.py) | Core archive/manifest engine, path and limit validation, signal cleanup, and CLI entrypoint |
| [`systemd/portfolio-backup.service`](../systemd/portfolio-backup.service) | Hardened user `oneshot` service unit for scheduled backup creation |
| [`systemd/portfolio-backup.timer`](../systemd/portfolio-backup.timer) | Daily persistent user timer with randomized jitter |
| [`tests/test_backup.py`](../tests/test_backup.py) | Unit and security regression suite (`unittest`) |
| [`.github/workflows/checks.yml`](../.github/workflows/checks.yml) | CI validation (`ruff`, `bandit`, `compileall`, `unittest`, CLI smoke tests) |

## Archive Format and Manifest Schema (v1)

Each backup is a gzip-compressed tar archive containing:

- `manifest.json` (`0o600`): UTF-8 JSON document with:
  - `version`: integer `1`
  - `created_at`: UTC ISO-8601 timestamp
  - `directories`: list of normalized relative POSIX directory paths (empty and nested directories)
  - `files`: mapping of normalized relative POSIX file paths to `{"sha256": "<64 lowercase hex>", "size": <non-negative int>}`
- `data/<relative-path>`: regular files (`REGTYPE`, mode `0o600`) and directories (`DIRTYPE`, mode `0o700`)

Ownership metadata (`uid`/`gid`/`uname`/`gname`) and file modification times are not serialized from source files.

## Data Flows and Atomicity

### 1. Backup Creation (`create`)

1. Validates `max_bytes` (positive finite float/int) and checks that `destination` is not inside `source`, equal to `source`, or a broken symlink.
2. Creates `destination` with `0o700` if newly created and creates a private `0o600` temporary file (`.backup-*`) via `tempfile.mkstemp`.
3. Traverses `source` using `os.fwalk(..., follow_symlinks=False)` when available (falling back to `os.walk`), skipping file, directory, and broken symlinks with warnings.
4. Opens regular files relative to `dirfd` with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, rejects non-regular files (FIFOs, sockets, device nodes), checks size and entry budgets early, hashes content with SHA-256, streams into the archive, and re-checks `os.fstat` (`st_size`, `st_mtime_ns`, `st_ctime_ns`) to reject files modified mid-read.
5. Writes `manifest.json`, runs full post-write `verify()` on the temporary file, `fsync()`s the archive file, atomically links it into `backup-<UTC>-<rand>.tar.gz` via `os.link()` (preventing accidental overwrite), and `fsync()`s `destination`.
6. Unlinks `.backup-*` in `finally:` on any error, `SIGINT`, or `SIGTERM`.

### 2. Verification and Listing (`verify`, `list_contents`, `inspect_archive`)

1. Confirms the archive path refers to a regular file (`stat.S_ISREG`) before opening.
2. Streams through every tar entry:
   - Enforces `safe_name()` (rejects empty paths, `.`, `..`, absolute paths, backslashes `\`, null bytes `\x00`, and unnormalized paths).
   - Rejects duplicate paths, negative sizes, non-zero directory sizes, and any non-regular/non-directory types (symlinks, hardlinks, FIFOs, devices).
   - Enforces uncompressed payload limit (`max_bytes`, default `10 GiB`) and member count limit (`100,000`).
3. Loads and validates `manifest.json` (`<= 16 MiB`, exact byte read length, strict type checks avoiding Python `bool == int` pitfalls, 64-char lowercase SHA-256 hex format).
4. Re-hashes every `data/<file>` entry, confirms exact byte count and SHA-256 match, rejects file/directory hierarchy conflicts (a file path acting as an ancestor of another entry), and verifies `set(members) == expected`.

### 3. Atomic Restore (`restore`)

1. Rejects existing targets and dangling symlinks (`os.path.abspath`, without resolving the final component).
2. Runs `inspect_archive()` **before** creating `target.parent` or staging directories so invalid or missing archives leave zero filesystem artifacts.
3. Creates a `0o700` `.restore-*` staging directory in `target.parent`.
4. Extracts directories (`0o700`) and files (`0o600`, opened with `'xb'`) while re-computing SHA-256 and byte counts during copy (`_copy_and_digest`) to detect archive tampering during extraction.
5. Re-checks target absence, atomically renames `stage` to `target`, and `fsync()`s `target.parent`. Removes `stage` in `finally:` on failure or interruption.

## Threat Model and Boundaries

- **Defended against:** accidental storage corruption, truncated archives, tar-slip/path traversal, symlink/hardlink/special-file archive injection, symlink traversal out of source trees, decompression bombs exceeding limits, mid-backup source mutation, and partial temporary/staging files left by crashes or `SIGINT`/`SIGTERM`.
- **Out of scope:** archive encryption, cryptographic signatures against an attacker who can rewrite both payload and `manifest.json`, filesystem snapshots across multiple files, and defense against another privileged or same-UID user racing parent directories.

## Systemd Sandboxing Model

[`systemd/portfolio-backup.service`](../systemd/portfolio-backup.service) runs as a `Type=oneshot` user service with `UMask=0077`, `NoNewPrivileges=yes`, `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectSystem=strict`, `ReadWritePaths=%h/Backups`, kernel/cgroup/clock/hostname protections, `RestrictNamespaces=yes`, `RestrictRealtime=yes`, `RestrictSUIDSGID=yes`, `RestrictAddressFamilies=AF_UNIX`, `LockPersonality=yes`, `MemoryDenyWriteExecute=yes`, `SystemCallArchitectures=native`, and an empty `CapabilityBoundingSet=`. Under `systemd --user`, `ProtectSystem=strict` and `PrivateTmp=yes` implicitly require unprivileged user-namespace support (`PrivateUsers=yes`), and `%h/Backups` must exist prior to activation.
