# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Security & Hardening
- Use `os.fwalk(..., follow_symlinks=False)` with `dir_fd`-relative `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` opens (with `os.walk` fallback) to eliminate directory-swap TOCTOU races during backups.
- Validate `safe_name()` on directories during `create()`, reject null bytes (`\x00`), reject negative/invalid tar member sizes and non-zero directory sizes, and reject conflicting file/directory path hierarchies in manifests.
- Harden manifest schema validation (`dict` root, non-bool integer `version == 1` and `size >= 0`, 64-char lowercase hex SHA-256 format, exact manifest byte-count check).
- Enforce `0o700` directory and `0o600` file modes even under permissive caller umasks (`_ensure_private_dir` and private destination/parent creation).
- Re-hash file streams during `restore()` (`_copy_and_digest`) to detect archive modification between verification and extraction, and run `inspect_archive()` before creating `target.parent` or `.restore-*` staging directories.
- Reject non-regular archive paths (such as FIFOs) before `tarfile.open()`, reject broken symlink destinations, and reject symlink `--log-file` targets.
- Harden `systemd/portfolio-backup.service` with `PrivateTmp=yes`, `PrivateDevices=yes`, `ProtectSystem=strict`, `ReadWritePaths=%h/Backups`, kernel/cgroup/namespace/realtime/SUID/address-family restrictions, `LockPersonality=yes`, `MemoryDenyWriteExecute=yes`, `SystemCallArchitectures=native`, and empty `CapabilityBoundingSet=`.

### Reliability & CLI
- Handle `SIGINT` (`130`) and `SIGTERM` (`143`) gracefully in `main()`, cleaning up `.backup-*` temporary files and `.restore-*` staging directories without raw tracebacks.
- Close and detach logging handlers in `main()` `finally:` to eliminate `ResourceWarning` file descriptor leaks and support repeated in-process calls.
- Catch `EOFError` and `zlib.error` in `main()` so truncated or corrupt `.tar.gz` archives fail cleanly with exit code `1`.
- Enforce finite positive `--max-gib` validation (preventing `NaN`/negative/infinite bypasses), add `--max-gib` to `create`, add `--version`, and enforce size/entry budgets early during `create()`.
- Sync `target.parent` directory metadata after atomic restore rename.

### Tooling & Documentation
- Add `pyproject.toml` with `ruff` lint/security configuration (`E`, `F`, `W`, `I`, `UP`, `B`, `SIM`, `S`).
- Expand `tests/test_backup.py` to 16 tests covering permissions, traversal, malformed manifests, non-regular files, limits, TOCTOU tampering, CLI exit codes, and signal cleanup.
- Upgrade `.github/workflows/checks.yml` to run `ruff`, `bandit`, `compileall`, `unittest -W error::ResourceWarning`, and CLI help/version smoke checks across Python 3.11 and 3.12.
- Add `docs/ARCHITECTURE.md` and `CHANGELOG.md`; update `README.md`, `SECURITY.md`, and `CONTRIBUTING.md`.

## [History]

- **2026-12-14**: Reject incomplete directory scans (`os.walk` `onerror`), durably publish verified backups via `fsync` + `os.link` + directory `fsync` (`ef81121`).
- **2026-12-14**: Add verified `list` subcommand (`list_contents`) with regression tests (`95b87d6`, PR #1).
- **2026-12-10 – 2026-12-11**: Add `LICENSE`, `SECURITY.md`, `CONTRIBUTING.md`, and documentation updates.
- **2026-10-19 – 2026-10-22**: Initial CLI (`backup.py`), unit tests (`tests/test_backup.py`), systemd units (`systemd/portfolio-backup.*`), CI workflow, and banner (`cb49db6`, `9020cab`).
