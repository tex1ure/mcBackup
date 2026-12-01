# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability in **mcBackup**, please report it responsibly:

- Open a private security advisory on GitHub at [tex1ure/mcBackup/security/advisories](https://github.com/tex1ure/mcBackup/security/advisories), or
- Open an issue with minimal public details and request a private follow-up.

## Security Practices

- **OAuth & Credentials:** mcBackup never stores or handles your Google password or OAuth tokens directly. Authentication is delegated to `rclone`, which stores your OAuth token locally in your OS user config (`rclone.conf`). Note that `rclone.conf` is stored in plaintext by default unless you enable `rclone` configuration encryption (`rclone config` -> `s` -> set configuration password).
- **Local-Only Execution:** The background watcher (`watcher.py`) and GUI (`app.py`) run strictly locally on your machine with no external telemetry servers.
- **Archive & Path Protections:** Backups skip symlinks/reparse points, verify ZIP integrity after creation and before extraction, enforce extraction size and file-count budgets, validate remote/folder/backup names against path traversal and flag injection, and honor `--local-only` without queueing cloud uploads.
