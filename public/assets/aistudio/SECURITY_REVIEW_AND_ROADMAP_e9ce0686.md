# mcBackup — Security Audit, World Safety Review & Feature Roadmap

**Reviewed on:** December 1, 2026  
**Repository:** [tex1ure/mcBackup](https://github.com/tex1ure/mcBackup)  
**Reviewed commit:** `5d01b228fb6a1bfcde958d3e3381322fdc184470`

---

## Executive Summary & Validation Scope

- **Overall assessment:** Useful core workflow (`session.lock` transition detection, zip-slip checks, and pre-restore safety snapshots), but there are **High-severity** gaps around multi-world identity collisions, lock/state concurrency, cross-platform locking semantics, and restore safety, alongside **High/Medium** client-side security hardening items.
- **Test baseline:** All **7** existing tests in `tests/test_backup.py` pass on Windows (`python -m unittest discover -s tests -v`), though 3 lock/watcher tests rely on Windows-only `msvcrt` and emit `ResourceWarning` for unclosed subprocess pipes.
- **Evidence boundaries:**
  - Findings below distinguish **observed in source**, **locally reproduced** (test run / isolated checks), and **environment-inferred** (e.g., Linux `flock` vs. OpenJDK `fcntl`).
  - Live Google Drive OAuth, live `rclone` transfers, and distributed installer binaries (`mcBackup-Setup.exe`) were outside runtime execution scope.

### Existing Safeguards Worth Keeping

- Zip-slip path traversal validation in `_safe_extract_zip()` (`backup_engine.py:555-562`).
- Atomic staging and pre-restore safety snapshots in `restore_world_from_drive()` (`backup_engine.py:607-656`).
- Atomic `.tmp` + `os.replace()` writes in `save_config()` and `save_state()` (`config.py:99-125`).
- 256 KB read cap on gzipped `level.dat` decompression (`worlds.py:52`).

---

## 1. Security Weaknesses & Vulnerabilities

### High Severity

#### 1.1 World-Name Collisions Overwrite Backups & Mis-Target Restores
- **Location:** `backup_engine.py:53-56` (`safe_world_slug`), `backup_engine.py:355-357`, `app.py:506-515` (`_guess_target_for_slug`)
- **Issue:** Backup identity uses only `Path(world_path).name`, and archive timestamps have 1-second resolution (`%Y-%m-%d_%H-%M-%S`).
- **Risk:** Two launcher instances that both contain a folder named `World` (e.g., Vanilla `.minecraft/saves/World` and PolyMC `.../saves/World`) share the same local folder, Google Drive folder, and retention pruning—causing one world's backups to overwrite or prune the other's, and causing restore target guessing to pick the wrong folder. (Reproduced with colliding timestamps.)
- **Remediation:**
  - Assign each world a persistent UUID or canonical-path short hash (`<slug>--<id8>`) stored in state/manifest metadata, and namespace backups by device/launcher + world ID.
  - Include milliseconds or a unique snapshot ID in archive names.

#### 1.2 TOCTOU Lock Race During Backup and Restore
- **Location:** `backup_engine.py:339`, `backup_engine.py:578-656`
- **Issue:** `is_world_locked()` acquires and immediately closes the `session.lock` handle. In `restore_world_from_drive()`, the lock check runs *before* downloading the `.zip` from Google Drive (potentially minutes before swapping directories).
- **Risk:** Minecraft can reopen the world after the initial probe and before zipping finishes or before `os.replace(staging_dir, target)` executes, producing corrupted backups or replacing an active world mid-play. (Simulated timing check confirmed no second lock check occurs during restore.)
- **Remediation:**
  - Introduce an inter-process backup/restore lock per world, re-verify `is_world_locked()` immediately before the directory swap, and hold a compatible lock on `session.lock` across the critical zip/swap window where supported.

#### 1.3 Unsynchronized Cross-Process Access to `state.json` and World Backups
- **Location:** `config.py:106-125` (`load_state` / `save_state`), `backup_engine.py:283-316`, `backup_engine.py:346-418`
- **Issue:** The GUI/CLI (`app.py`) and daemon (`watcher.py`) independently read, mutate, and overwrite `data/state.json` (both using the same `state.tmp` path) and invoke `backup_world()` without a shared lock.
- **Risk:** Concurrent manual backups, restores, and watcher `flush_pending_uploads()` calls can overwrite each other's `pending_uploads` or `last_fingerprint` entries, silently losing queued uploads or colliding on `.zip.tmp`. (Reproduced via interleaved flush/queue writes.)
- **Remediation:**
  - Move state and queue persistence to SQLite (with transactions/`BEGIN IMMEDIATE`), or guard all state read-modify-write cycles and per-world backups with an OS file lock (`msvcrt.locking` / `fcntl.fcntl`) plus unique temp filenames (`tempfile.NamedTemporaryFile`).

#### 1.4 Linux Lock Mechanism Incompatible with Standard Java (`fcntl`) Locks
- **Location:** `lock_detect.py:81`
- **Issue:** On non-Windows platforms, `is_world_locked()` probes `session.lock` using `fcntl.flock()`, whereas OpenJDK `FileChannel.tryLock()` on Linux uses POSIX `fcntl(F_SETLK)` record locks. On local Linux filesystems, `flock` and `fcntl` locks do not interact. *(Source-based finding; not runtime-tested on Linux.)*
- **Risk:** On Linux, `mcBackup` can fail to detect that Java Edition has a world open, triggering premature backups or allowing restores onto an active world.
- **Remediation:**
  - Use `fcntl.fcntl(fd, fcntl.F_SETLK, ...)` / `fcntl.lockf()` on Linux (and check `/proc/locks` or `lslocks` only as a secondary diagnostic), and add a Linux CI test using an actual Java or `fcntl`-based lock holder.

#### 1.5 Path Traversal in Restore (`world_slug` & `zip_name`)
- **Location:** `backup_engine.py:476-520`, `backup_engine.py:565-584`, `app.py:739-752`
- **Issue:** `world_slug` and `zip_name` are joined directly into `cfg.resolved_backups_dir() / world_slug / zip_name` and `f"{remote_name}:{remote_folder}/{world_slug}/{zip_name}"` without checking for path separators or `..`.
- **Risk:** Crafted `--restore` / `--zip` CLI flags or tampered remote `rclone lsf` output can read or write `.zip` files outside `backups_dir` before archive validation occurs. (Reproduced using `..` in `zip_name`.)
- **Remediation:**
  - Enforce strict single-segment validation (reject empty strings, `.`, `..`, `/`, `\`, `:`, and `\x00`) and verify `local_zip.resolve().is_relative_to(cfg.resolved_backups_dir())`.

#### 1.6 Command, Script, and XML Injection in Notifications, Startup Files & Shortcuts
- **Location:** `backup_engine.py:59-96` (`send_windows_notification`), `startup.py:179-221` (`install_startup`), `installer.py:100-118` (`_create_desktop_shortcut`)
- **Issue:**
  - **macOS (`osascript`):** Strips `"` but leaves `\` and newlines/control characters unescaped while interpolating `title` and `message` (which includes raw `rclone` output and world names) into `osascript -e`.
  - **Windows Toast (`powershell`):** Escapes `'` → `''` but does not XML-escape `<`, `>`, `&` inside `XmlDocument.LoadXml(...)`.
  - **Startup & shortcut generators:** `py_exe`, `watcher_script`, and `install_dir` are interpolated raw into `.vbs`, XML `.plist`, systemd `.service`, and double-quoted PowerShell strings (`$`, `` ` ``).
- **Risk:** Special characters in world names, `rclone` error messages, or installation paths can break XML/scripts or execute unintended PowerShell/AppleScript expressions.
- **Remediation:**
  - Pass notification/shortcut strings to PowerShell via environment variables (and `[System.Security.SecurityElement]::Escape(...)` for Toast XML) and to `osascript` via `on run argv` positional arguments.
  - Escape XML with `xml.sax.saxutils.escape()` for `.plist` files and quote/escape paths safely for `.vbs` and systemd units.

---

### Medium Severity

#### 1.7 Missing Bedrock Edition Lock Protection
- **Location:** `worlds.py:242-252`, `lock_detect.py:73-75`
- **Issue:** `worlds.py` discovers Minecraft Bedrock (`Microsoft.MinecraftUWP_...`) worlds, but `is_world_locked()` returns `False` whenever `session.lock` does not exist.
- **Risk:** Bedrock does not use `session.lock` in the same way Java Edition does, so active Bedrock worlds appear unlocked and can be zipped mid-write or replaced while running.
- **Remediation:**
  - Tag worlds with an explicit edition (`java` vs. `bedrock`) during discovery. For Bedrock, block automatic backup/restore while the Bedrock process is running (or require manual confirmation / dedicated-server snapshot coordination) until safe lock/snapshot handling is implemented.

#### 1.8 Symlink Following During ZIP Creation
- **Location:** `backup_engine.py:156-169` (`_create_world_zip`)
- **Issue:** `os.walk()` skips directory symlinks by default, but `zf.write(full, ...)` follows file symlinks inside a world folder.
- **Risk:** A symlink or reparse point inside a world directory pointing to a sensitive file (e.g., SSH keys, `rclone.conf`, browser profiles) would be packed into the backup and uploaded to Google Drive. *(Identified by code inspection.)*
- **Remediation:**
  - Check `full.is_symlink()` (and Windows reparse points via `os.lstat(full).st_file_attributes`) before archiving, skip/reject links, and verify `full.resolve().is_relative_to(world_dir.resolve())`.

#### 1.9 Unbounded NBT Parser Recursion/Loops & ZIP Extraction Budgets
- **Location:** `worlds.py:102-127` (`_read_nbt_level_name`), `backup_engine.py:555-562` (`_safe_extract_zip`)
- **Issue:**
  - `skip_payload()` recurses without a depth limit and increments `idx` for fixed-size tags without bounds-checking `idx <= length`. A deeply nested `level.dat` triggers an uncaught `RecursionError` (reproduced), and a huge `List` count can spin the loop unnecessarily.
  - `_safe_extract_zip()` validates member paths against traversal, but imposes no cap on total uncompressed size, file count, or available disk space.
- **Risk:** Malformed worlds crash discovery/UI; malicious or corrupted ZIPs can cause disk exhaustion during restore.
- **Remediation:**
  - Cap NBT recursion depth (e.g., `max_depth=64`), check `if idx > length: raise EOFError` in `skip_payload()`, and catch `RecursionError` cleanly.
  - Enforce max file count, max uncompressed size (e.g., 10 GB configurable), and pre-check `shutil.disk_usage()` before extraction.

#### 1.10 Unvalidated `rclone` Configuration Values
- **Location:** `config.py:45-48`, `backup_engine.py:107-139`, `backup_engine.py:181-272`, `app.py:54-68`
- **Issue:**
  - `rclone_path` from `data/config.json` is executed as long as `Path(cfg.rclone_path).is_file()`.
  - `rclone_remote` and `gdrive_folder` are passed directly into `rclone` CLI invocations without validation.
- **Risk:** A `rclone_remote` starting with `-` can be parsed as an `rclone` option flag (argument injection); an empty or `/` `gdrive_folder` targets the root of Google Drive during `_prune_remote_backups()`; a tampered `config.json` can point `rclone_path` at an arbitrary binary.
- **Remediation:**
  - Validate `rclone_remote` against `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` and reject empty/dot/absolute `gdrive_folder` values.
  - Restrict `rclone_path` validation (or verify `rclone version` output / warn when overriding standard install paths).

#### 1.11 Overly Broad OAuth Scope (`scope=drive`) & Unencrypted `rclone.conf`
- **Location:** `app.py:61`, `SECURITY.md:12`
- **Issue:** `rclone config create ... scope=drive` requests full read/write/delete access to the user's entire Google Drive. Additionally, `SECURITY.md` implies `rclone.conf` may be encrypted, whereas `rclone` stores OAuth tokens in plaintext unless the user explicitly configures a config password.
- **Risk:** Compromise of `rclone.conf` (or a remote-path bug) exposes all files in the user's Google Drive, not only `mcBackup` archives.
- **Remediation:**
  - Evaluate switching default OAuth setup to `scope=drive.file` (with a documented migration path for users restoring pre-existing backups created under `drive`).
  - Update `SECURITY.md` to state accurately that `rclone` configuration encryption is optional and off by default, and document how users can enable it.

#### 1.12 Broad Process Termination & PID Reuse Risk
- **Location:** `startup.py:78-109` (`stop_watcher_processes`)
- **Issue:** On Windows, `Stop-Process -Force` kills any process matching `*mc-gdrive-backup*watcher.py*` or `*mcBackup*watcher.py*`. On POSIX, `os.kill(pid, SIGTERM)` trusts `data/watcher.pid` without verifying the target process command line.
- **Risk:** Can kill unrelated processes (or fail to stop a watcher installed in a differently named directory on Windows); on POSIX, stale PID files can signal an unrelated process after PID reuse.
- **Remediation:**
  - Write `watcher.pid` on all platforms, verify the PID's command line references `APP_DIR / "watcher.py"` before signaling, and attempt graceful shutdown before forced termination.

#### 1.13 Restore Overwrites Arbitrary Non-Empty Folders with Minimal Validation
- **Location:** `backup_engine.py:617-646`
- **Issue:** Restore accepts any destination directory (overwriting its contents after making a safety zip) and considers an archive valid if `level.dat` or `levelname.txt` exists at the root.
- **Risk:** Selecting the wrong destination folder can wipe unrelated user data (only recoverable via the safety zip), and corrupted/truncated archives with an empty `level.dat` pass validation.
- **Remediation:**
  - Default GUI/CLI restores to a **new non-destructive folder** (e.g., `<World>_restored_<timestamp>`), warn/block overwriting non-Minecraft directories, and parse `level.dat` (and check region/db structure) before swapping.

#### 1.14 Unverified Installer Scripts & Committed `.exe` Binary
- **Location:** `mcBackup-Linux.sh:42`, `mcBackup-macOS.command:14`, `installer.py:35-39`, `mcBackup-Setup.exe`
- **Issue:** Shell installers pipe remote scripts (`rclone.org/install.sh`, Homebrew `install.sh`) directly into `bash` and clone/pull `main` without tag pinning or checksums. `installer.py` hardcodes `A:/minecraft/mc-gdrive-backup` if an `A:/` drive exists, and a 14.6 MB `mcBackup-Setup.exe` is committed in git despite `*.exe` in `.gitignore`.
- **Risk:** Supply-chain exposure and developer-environment leakage into production installs.
- **Remediation:**
  - Remove `mcBackup-Setup.exe` from git tracking and distribute release binaries exclusively via GitHub Releases with SHA-256 checksums.
  - Prefer OS package managers (`apt`/`dnf`/`pacman`/`brew`) over `curl | bash`, pin tagged releases in installers, and remove the hardcoded `A:/` path from `installer.py`.

---

### Low Severity

#### 1.15 `--local-only` Still Queues Future Cloud Uploads
- **Location:** `backup_engine.py:413-416`, `app.py:701`
- **Issue:** Passing `--local-only` sets `skip_upload=True`, which hits the `else:` branch and still appends the backup to `pending_uploads`. The background watcher then uploads it on the next flush.
- **Risk:** Violates user privacy/control expectations when they explicitly ask for a local-only backup.
- **Remediation:** Separate `local_only=True` (never enqueue) from `defer_upload=True` / `os_shutdown` (enqueue for next startup).

#### 1.16 64-bit Windows `ctypes` Handle Truncation
- **Location:** `startup.py:37-42`, `watcher.py:168-213`
- **Issue:** `OpenMutexW`, `CreateMutexW`, `CloseHandle`, `GetModuleHandleW`, and `CreateWindowExW` do not set `.argtypes` and `.restype = wintypes.HANDLE`. On 64-bit Python, `ctypes` defaults `restype` to 32-bit `c_int`, truncating 64-bit handles.
- **Remediation:** Explicitly declare `.argtypes` and `.restype` (or share a common `win32_utils.py` helper modeled after `lock_detect.py`).

#### 1.17 Unbounded Log Growth & Silent Shutdown Listener Failures
- **Location:** `backup_engine.py:43`, `watcher.py:202-203`
- **Issue:** `logging.FileHandler` grows `backup.log` indefinitely, and `_run_win32_shutdown_listener()` silently ignores all exceptions (`except Exception: pass`).
- **Remediation:** Switch to `RotatingFileHandler` (e.g., 2 MB × 3 files) and log Win32 listener initialization/loop errors.

---

## 2. Feature Additions (Prioritized by Value & Effort)

| Priority | Feature | Effort | Value | Summary |
| :--- | :--- | :--- | :--- | :--- |
| **Now** | **Verified Snapshots & Disk-Space Pre-Check** | Low | High | Run `zf.testzip()` after creation, store SHA-256 manifests in state/Drive, and verify `shutil.disk_usage()` before zipping or extracting. |
| **Now** | **Offline Local Restore Browser (Safe Default)** | Medium | High | Browse and restore cached local backups without Drive connectivity, defaulting destination to a new world folder instead of overwriting in-place. |
| **Now** | **Backup Health Dashboard** | Medium | High | Per-world status showing last local snapshot, last verified Drive upload, pending queue age, failures, and local/remote disk footprint. |
| **Next** | **System Tray Icon + Minimize-to-Tray** | Medium | High | Persistent tray icon showing watcher state, quick "Backup Now", and "Open Manager" so users know background protection is active. |
| **Next** | **Decoupled Upload Worker + Retry Backoff** | Medium | High | Separate upload queue worker from lock polling with exponential backoff, cancellation, and `--bwlimit` bandwidth throttling. |
| **Next** | **Named/Pinned Snapshots & Folder Exclusions** | Low | Medium | Pin milestone backups ("Before Nether / Mod Update") so retention pruning skips them; allow excluding heavy/regenerable directories. |
| **Next** | **Client-Side Encryption (`rclone crypt`)** | Medium | Medium | Guided wizard to wrap the Drive remote with `rclone crypt`, including key/salt backup and recovery instructions. |
| **Later** | **Version-Aware Restore & Multi-Destination** | High | Medium | Parse MC version, edition, dimensions, and datapacks; warn on downgrade/modpack mismatches; support secondary local/NAS/S3 targets. |

---

## 3. General Engineering Improvements

### Architecture & Code Quality
- **Deduplicate Win32 helpers:** Consolidate `CREATE_NO_WINDOW`, `ctypes` definitions, and mutex/lock wrappers currently scattered across `lock_detect.py`, `startup.py`, `watcher.py`, `backup_engine.py`, and `installer.py` into a dedicated `platform_utils.py`.
- **Move blocking I/O off the Tkinter main thread:** `refresh_worlds()` (`app.py:225`) runs `discover_worlds()` synchronously, which walks multi-GB `.mca` directories and freezes the UI. Run discovery in a background thread.
- **Use `os.scandir()` for discovery & fingerprinting:** Replace `os.walk()` + `Path.stat()` in `worlds.py:164` and `lock_detect.py:134` with recursive `os.scandir()` to reuse OS-cached `DirEntry.stat()` metadata.
- **Incremental log tailing:** Update `_schedule_log_poll()` (`app.py:421`) to `seek()` near the end of `backup.log` instead of reading the entire file every 2 seconds.

### Testing & CI
- **Cross-platform test portability:** Abstract the `msvcrt.locking` helper in `tests/test_backup.py` to support POSIX `fcntl` locking on macOS/Linux, close subprocess pipes cleanly to eliminate `ResourceWarning`, and run tests in GitHub Actions across Windows, macOS, and Linux.
- **Expand test coverage for high-risk paths:**
  - World-name collision isolation (`World` across two launchers).
  - Concurrent `state.json` / `pending_uploads` updates and `--local-only` non-queuing.
  - Path traversal (`world_slug` / `zip_name`), symlink rejection, ZIP size caps, and malformed/deeply nested NBT `level.dat`.
  - Mocked `rclone` integration tests (`upload`, `flush_pending_uploads`, `_prune_remote_backups`, `list_remote_*`).

---

## 4. Recommended Implementation Order

### Phase 1 — Quick Security & Correctness Wins
1. Validate `world_slug`, `zip_name`, `rclone_remote`, and `gdrive_folder`; enforce path containment in `restore_world_from_drive()`.
2. Fix `--local-only` so `local_only=True` never queues to `pending_uploads`.
3. Reject symlinks/reparse points in `_create_world_zip()`, cap ZIP extraction size + disk space, and bound NBT recursion/loop bounds in `worlds.py`.
4. Parameterize PowerShell/AppleScript notifications and escape `.plist`/`.vbs`/shortcut templates; fix 64-bit `ctypes` `.argtypes`/`.restype`.
5. Switch `backup.log` to `RotatingFileHandler`, remove hardcoded `A:/` in `installer.py`, and move `mcBackup-Setup.exe` out of git onto GitHub Releases.

### Phase 2 — World Safety & State Integrity
1. **Persistent World Identity:** Namespace backups by unique world ID (`<slug>--<id8>`) + unique snapshot IDs so multi-launcher worlds never collide.
2. **Transactional State & Locking:** Migrate `state.json` to SQLite (or OS-locked state transactions) and add per-world backup/restore locks.
3. **Cross-Platform Locking & Edition Safety:** Switch Linux lock checks from `flock` to Java-compatible POSIX `fcntl` record locks, re-verify locks before restore swap, and gate Bedrock worlds safely.
4. **Safer Restore Flow:** Default restores to a new copy, reject unrelated non-empty targets, and validate archive contents (`zf.testzip()` + NBT integrity) before swapping.

### Phase 3 — High-Value Features & UX
1. Add Backup Health Dashboard, Offline Restore Browser, and Verified Snapshots (SHA-256 manifests).
2. Add System Tray integration, non-blocking UI world discovery, and an independent upload worker with backoff/throttling.
3. Add pinned snapshots, folder exclusions, guided `rclone crypt` encryption, and cross-platform CI.
