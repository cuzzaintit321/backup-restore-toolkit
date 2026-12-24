# Security Policy

## Reporting a vulnerability

For backup-restore-toolkit, report suspected vulnerabilities privately via [jasonpauledwards.com](https://jasonpauledwards.com/) or GitHub private vulnerability reporting if enabled. Include affected versions, reproduction steps, impact and suggested mitigation. Do not post secrets, personal data or exploit details publicly. Test only systems you are authorized to access. Allow reasonable time for investigation before disclosure.

## Supported versions

Security fixes are evaluated case by case; no support timeframe is guaranteed.

## Security Design and Scope

- **Archive path and entry validation:** Rejects absolute paths, `..` traversal, backslashes, null bytes, symlinks, hardlinks, device nodes, FIFOs, duplicate entries, unlisted entries, negative/mismatched sizes, and file/directory hierarchy conflicts.
- **Filesystem safety:** Skips symlinks (`os.fwalk` + `O_NOFOLLOW`), rejects non-regular files during backup creation, enforces private permissions (`0o700` directories, `0o600` files/archives/logs), verifies sources did not mutate mid-read, and re-hashes payloads while restoring into an isolated staging directory.
- **Integrity vs. authenticity:** SHA-256 checksums detect accidental corruption and truncated archives, but do not authenticate an archive against an adversary who can alter both archived files and `manifest.json`. Archives are not encrypted.
- **Trusted parent directories:** Parent directories for source, backup destination, and restore target are assumed to be controlled by the invoking user.
