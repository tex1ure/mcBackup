"""Core backup engine: zip world, upload via rclone, prune retention, retry queue."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable

from config import (
    BackupConfig,
    LOGS_DIR,
    find_rclone,
    load_config,
    load_state,
    save_state,
    validate_gdrive_folder,
    validate_rclone_remote,
    validate_single_path_segment,
)
from lock_detect import compute_world_fingerprint, is_world_locked

CREATE_NO_WINDOW = 0x08000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
MAX_LOG_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 3
MAX_RESTORE_FILES = 100_000
MAX_RESTORE_BYTES = 20 * 1024 * 1024 * 1024  # 20 GiB
DISK_SPACE_BUFFER_BYTES = 50 * 1024 * 1024  # 50 MiB


def _popen_kwargs() -> dict:
    return {"creationflags": CREATE_NO_WINDOW} if sys.platform == "win32" else {}


def get_logger(name: str = "mc_backup") -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    fh = RotatingFileHandler(
        LOGS_DIR / "backup.log",
        maxBytes=MAX_LOG_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


def safe_world_slug(world_path: str | Path) -> str:
    name = Path(world_path).name
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", name).strip(" .")
    if not cleaned or cleaned in (".", ".."):
        return "MinecraftWorld"
    return cleaned


def _build_notification_command(
    title: str,
    message: str,
    platform: str | None = None,
) -> tuple[list[str] | None, dict[str, str] | None]:
    """Build a parameterized desktop notification command with zero string interpolation."""
    plat = platform or sys.platform
    clean_title = (title or "").replace("\x00", "")
    clean_msg = (message or "").replace("\x00", "")

    if plat == "darwin":
        script = (
            "on run argv\n"
            "  display notification (item 2 of argv) with title (item 1 of argv)\n"
            "end run"
        )
        return ["osascript", "-e", script, "--", clean_title, clean_msg], None

    if plat != "win32":
        return ["notify-send", "--", clean_title, clean_msg], None

    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null;"
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null;"
        "$title = [System.Security.SecurityElement]::Escape($env:MCBACKUP_TOAST_TITLE);"
        "$msg = [System.Security.SecurityElement]::Escape($env:MCBACKUP_TOAST_MSG);"
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
        "$xml.LoadXml('<toast><visual><binding template=\"ToastText02\"><text id=\"1\">' + $title + '</text><text id=\"2\">' + $msg + '</text></binding></visual></toast>');"
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml);"
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe');"
        "$notifier.Show($toast);"
    )
    env = {
        **os.environ,
        "MCBACKUP_TOAST_TITLE": clean_title,
        "MCBACKUP_TOAST_MSG": clean_msg,
    }
    return ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script], env


def send_windows_notification(title: str, message: str) -> None:
    """Best-effort desktop notification on Windows, macOS, or Linux."""
    cmd, env = _build_notification_command(title, message)
    if not cmd:
        return
    if sys.platform not in ("win32", "darwin") and not shutil.which("notify-send"):
        return
    try:
        kwargs: dict = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            **_popen_kwargs(),
        }
        if env is not None:
            kwargs["env"] = env
        subprocess.Popen(cmd, **kwargs)
    except OSError:
        pass


def check_rclone_status(cfg: BackupConfig | None = None) -> tuple[bool, str]:
    """Return (ready, status_message) for rclone and the configured Google Drive remote."""
    cfg = cfg or load_config()
    try:
        remote_name = validate_rclone_remote(cfg.rclone_remote)
    except ValueError as exc:
        return False, str(exc)

    rclone = find_rclone(cfg.rclone_path)
    if not rclone:
        return False, "rclone not installed"

    try:
        res = subprocess.run(
            [rclone, "listremotes"],
            capture_output=True,
            text=True,
            timeout=10,
            **_popen_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"rclone error: {exc}"

    if res.returncode != 0:
        return False, (res.stderr or res.stdout).strip() or "rclone failed"

    remotes = [line.strip().rstrip(":") for line in res.stdout.splitlines() if line.strip()]
    if remote_name not in remotes:
        return False, f"Remote '{remote_name}' not configured yet"

    try:
        probe = subprocess.run(
            [rclone, "about", f"{remote_name}:", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            **_popen_kwargs(),
        )
        if probe.returncode == 0:
            return True, f"Connected ({remote_name}:)"
        err = (probe.stderr or probe.stdout).strip()
        return False, f"Auth check failed: {err[:140]}"
    except subprocess.TimeoutExpired:
        return False, "Timed out checking Google Drive (offline?)"
    except OSError as exc:
        return False, f"rclone error: {exc}"


@dataclass
class BackupResult:
    world_path: str
    zip_path: str
    uploaded: bool
    message: str


def _is_reparse_or_symlink(path: Path) -> bool:
    """Return True if path is a symlink or Windows reparse point/junction."""
    try:
        if path.is_symlink():
            return True
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            return True
        attrs = getattr(st, "st_file_attributes", 0)
        if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return False
    return False


def _ensure_disk_space(target_dir: Path, required_bytes: int, action: str) -> None:
    """Verify sufficient free disk space before writing or extracting archives."""
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
    except OSError:
        return
    needed = max(0, required_bytes) + DISK_SPACE_BUFFER_BYTES
    if usage.free < needed:
        free_mb = usage.free / (1024 * 1024)
        need_mb = needed / (1024 * 1024)
        raise OSError(
            f"Insufficient free disk space while {action}: {free_mb:.1f} MB available, {need_mb:.1f} MB required."
        )


def _create_world_zip(world_dir: Path, dest_zip: Path, logger: logging.Logger) -> None:
    world_root = world_dir.resolve()
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".zip.tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()

    files_to_pack: list[tuple[Path, Path]] = []
    total_bytes = 0
    for dirpath, dirnames, filenames in os.walk(world_root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames if not _is_reparse_or_symlink(Path(dirpath) / d)
        ]
        for fname in filenames:
            if fname.endswith(".tmp"):
                continue
            full = Path(dirpath) / fname
            if _is_reparse_or_symlink(full):
                logger.warning("Skipped symlink/reparse point while zipping %s: %s", world_root.name, full)
                continue
            try:
                resolved = full.resolve()
                if not resolved.is_relative_to(world_root):
                    logger.warning("Skipped out-of-tree file while zipping %s: %s", world_root.name, full)
                    continue
                total_bytes += os.lstat(full).st_size
            except OSError:
                continue
            rel = full.relative_to(world_root)
            files_to_pack.append((full, rel))

    _ensure_disk_space(dest_zip.parent, total_bytes, "creating backup archive")

    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for full, rel in files_to_pack:
                try:
                    zf.write(full, arcname=rel.as_posix())
                except PermissionError:
                    if full.name == "session.lock":
                        logger.debug("Skipped locked session.lock while zipping %s", world_root)
                        continue
                    raise

        with zipfile.ZipFile(tmp_zip, "r") as verify_zf:
            bad_member = verify_zf.testzip()
            if bad_member is not None:
                raise zipfile.BadZipFile(f"Corrupted member detected in newly created archive: {bad_member}")

        os.replace(tmp_zip, dest_zip)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise


def _upload_zip_to_drive(
    rclone: str,
    local_zip: Path,
    remote_name: str,
    remote_dir: str,
    logger: logging.Logger,
) -> tuple[bool, str]:
    try:
        safe_remote = validate_rclone_remote(remote_name)
        safe_folder = validate_gdrive_folder(remote_dir)
        safe_slug = validate_single_path_segment(local_zip.parent.name, "world_slug")
        safe_zip = validate_single_path_segment(local_zip.name, "zip_name")
    except ValueError as exc:
        logger.error("Invalid upload path parameters: %s", exc)
        return False, str(exc)

    remote_target = f"{safe_remote}:{safe_folder}/{safe_slug}/{safe_zip}"
    try:
        res = subprocess.run(
            [
                rclone,
                "copyto",
                str(local_zip),
                remote_target,
                "--retries",
                "3",
                "--low-level-retries",
                "10",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            **_popen_kwargs(),
        )
        if res.returncode == 0:
            logger.info("Uploaded to Google Drive: %s", remote_target)
            return True, remote_target
        err = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
        logger.warning("Upload failed for %s: %s", local_zip.name, err)
        return False, err
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Upload error for %s: %s", local_zip.name, exc)
        return False, str(exc)


def _prune_local_backups(
    world_backup_dir: Path,
    max_keep: int,
    pending_paths: set[str],
    logger: logging.Logger,
) -> None:
    if max_keep <= 0 or not world_backup_dir.is_dir():
        return
    zips = sorted(world_backup_dir.glob("*.zip"), key=lambda p: p.name)
    excess = len(zips) - max_keep
    if excess <= 0:
        return
    for old_zip in zips[:excess]:
        if str(old_zip.resolve()) in pending_paths:
            continue
        try:
            old_zip.unlink()
            logger.info("Pruned old local backup: %s", old_zip.name)
        except OSError as exc:
            logger.warning("Failed pruning local %s: %s", old_zip.name, exc)


def _prune_remote_backups(
    rclone: str,
    remote_name: str,
    remote_folder: str,
    world_slug: str,
    max_keep: int,
    logger: logging.Logger,
) -> None:
    if max_keep <= 0:
        return
    try:
        safe_remote = validate_rclone_remote(remote_name)
        safe_folder = validate_gdrive_folder(remote_folder)
        safe_slug = validate_single_path_segment(world_slug, "world_slug")
    except ValueError as exc:
        logger.warning("Skipped remote prune due to invalid config/slug: %s", exc)
        return
    remote_dir = f"{safe_remote}:{safe_folder}/{safe_slug}"
    try:
        res = subprocess.run(
            [rclone, "lsf", "--files-only", remote_dir],
            capture_output=True,
            text=True,
            timeout=60,
            **_popen_kwargs(),
        )
        if res.returncode != 0:
            return
        files = sorted(
            line.strip()
            for line in res.stdout.splitlines()
            if line.strip().lower().endswith(".zip")
        )
        excess = len(files) - max_keep
        if excess <= 0:
            return
        for old_name in files[:excess]:
            try:
                safe_old = validate_single_path_segment(old_name, "zip_name")
            except ValueError:
                logger.warning("Skipped unsafe remote filename during prune: %r", old_name)
                continue
            del_res = subprocess.run(
                [rclone, "deletefile", f"{remote_dir}/{safe_old}"],
                capture_output=True,
                text=True,
                timeout=60,
                **_popen_kwargs(),
            )
            if del_res.returncode == 0:
                logger.info("Pruned old Drive backup: %s/%s", safe_slug, safe_old)
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Remote prune failed for %s: %s", world_slug, exc)


def flush_pending_uploads(cfg: BackupConfig | None = None, logger: logging.Logger | None = None) -> int:
    """Retry any local zip backups that haven't been uploaded to Google Drive yet."""
    cfg = cfg or load_config()
    logger = logger or get_logger()
    rclone = find_rclone(cfg.rclone_path)
    if not rclone:
        return 0

    state = load_state()
    pending: list[dict] = state.get("pending_uploads", [])
    if not pending:
        return 0

    remaining: list[dict] = []
    uploaded_count = 0
    for item in pending:
        local_zip = Path(item.get("zip_path", ""))
        if not local_zip.is_file():
            continue
        ok, _ = _upload_zip_to_drive(
            rclone,
            local_zip,
            cfg.rclone_remote,
            cfg.gdrive_folder,
            logger,
        )
        if ok:
            uploaded_count += 1
            slug = item.get("world_slug") or local_zip.parent.name
            _prune_remote_backups(
                rclone,
                cfg.rclone_remote,
                cfg.gdrive_folder,
                slug,
                cfg.max_remote_backups,
                logger,
            )
        else:
            remaining.append(item)

    state["pending_uploads"] = remaining
    save_state(state)
    return uploaded_count


def backup_world(
    world_path: str | Path,
    cfg: BackupConfig | None = None,
    *,
    reason: str = "manual",
    force: bool = False,
    skip_upload: bool = False,
    local_only: bool = False,
    progress_cb: Callable[[str], None] | None = None,
) -> BackupResult:
    """Create a timestamped zip backup of a world, upload to Drive, and prune old copies."""
    cfg = cfg or load_config()
    logger = get_logger()
    wpath = Path(world_path).resolve()

    if not wpath.is_dir() or not (wpath / "level.dat").is_file():
        msg = f"Invalid Minecraft world folder: {wpath}"
        logger.error(msg)
        return BackupResult(str(wpath), "", False, msg)

    if is_world_locked(wpath):
        msg = f"World is currently open/locked by Minecraft: {wpath.name}"
        logger.warning(msg)
        return BackupResult(str(wpath), "", False, msg)

    slug = safe_world_slug(wpath)
    fingerprint = compute_world_fingerprint(wpath)
    state = load_state()
    world_key = str(wpath).lower()
    prev_fp = state.get("worlds", {}).get(world_key, {}).get("last_fingerprint", "")

    if not force and prev_fp and fingerprint == prev_fp:
        msg = f"No changes since last backup ({wpath.name})"
        logger.info(msg)
        return BackupResult(str(wpath), "", True, msg)

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    dest_dir = cfg.resolved_backups_dir() / slug
    zip_path = dest_dir / f"{slug}_{stamp}.zip"

    if progress_cb:
        progress_cb(f"Zipping {wpath.name}...")
    logger.info("Starting backup (%s) for %s -> %s", reason, wpath, zip_path.name)

    try:
        _create_world_zip(wpath, zip_path, logger)
    except Exception as exc:
        msg = f"Failed to create zip for {wpath.name}: {exc}"
        logger.exception(msg)
        return BackupResult(str(wpath), "", False, msg)

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    state.setdefault("worlds", {})[world_key] = {
        "last_fingerprint": fingerprint,
        "last_backup_at": datetime.now().isoformat(timespec="seconds"),
        "last_zip": str(zip_path),
        "last_reason": reason,
    }

    uploaded = False
    upload_msg = "saved locally (local-only)" if local_only else "saved locally (upload deferred)"
    rclone = find_rclone(cfg.rclone_path)

    if not skip_upload and not local_only:
        if rclone:
            if progress_cb:
                progress_cb(f"Uploading {zip_path.name} ({size_mb:.1f} MB) to Google Drive...")
            uploaded, detail = _upload_zip_to_drive(
                rclone,
                zip_path,
                cfg.rclone_remote,
                cfg.gdrive_folder,
                logger,
            )
            if uploaded:
                upload_msg = f"uploaded to {detail}"
                _prune_remote_backups(
                    rclone,
                    cfg.rclone_remote,
                    cfg.gdrive_folder,
                    slug,
                    cfg.max_remote_backups,
                    logger,
                )
            else:
                upload_msg = f"saved locally; Drive upload queued ({detail})"
                state.setdefault("pending_uploads", []).append(
                    {"zip_path": str(zip_path), "world_slug": slug, "created_at": stamp}
                )
        else:
            upload_msg = "saved locally; rclone not found"
            state.setdefault("pending_uploads", []).append(
                {"zip_path": str(zip_path), "world_slug": slug, "created_at": stamp}
            )
    elif skip_upload and not local_only:
        state.setdefault("pending_uploads", []).append(
            {"zip_path": str(zip_path), "world_slug": slug, "created_at": stamp}
        )

    save_state(state)

    pending_set = {
        str(Path(item["zip_path"]).resolve())
        for item in state.get("pending_uploads", [])
        if item.get("zip_path")
    }
    _prune_local_backups(dest_dir, cfg.max_local_backups, pending_set, logger)

    if not skip_upload and not local_only and uploaded:
        flush_pending_uploads(cfg, logger)

    summary = f"Backed up {wpath.name} ({size_mb:.1f} MB) — {upload_msg}"
    logger.info(summary)
    if cfg.notify_on_backup:
        title = "Minecraft Backup Complete" if uploaded else "Minecraft Backup Saved Locally"
        send_windows_notification(title, f"{wpath.name} ({size_mb:.1f} MB) — {upload_msg}")

    return BackupResult(str(wpath), str(zip_path), uploaded, summary)


@dataclass
class RestoreResult:
    success: bool
    target_path: str
    safety_zip_path: str
    message: str


def list_remote_worlds(cfg: BackupConfig | None = None) -> tuple[bool, list[str], str]:
    """List world folder slugs present under the configured Google Drive backup folder."""
    cfg = cfg or load_config()
    try:
        safe_remote = validate_rclone_remote(cfg.rclone_remote)
        safe_folder = validate_gdrive_folder(cfg.gdrive_folder)
    except ValueError as exc:
        return False, [], str(exc)

    rclone = find_rclone(cfg.rclone_path)
    if not rclone:
        return False, [], "rclone not found"

    remote_root = f"{safe_remote}:{safe_folder}"
    try:
        res = subprocess.run(
            [rclone, "lsf", "--dirs-only", remote_root],
            capture_output=True,
            text=True,
            timeout=90,
            **_popen_kwargs(),
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
            return False, [], err
        folders = []
        for line in res.stdout.splitlines():
            cand = line.strip().rstrip("/")
            if not cand:
                continue
            try:
                folders.append(validate_single_path_segment(cand, "world_slug"))
            except ValueError:
                continue
        folders.sort()
        return True, folders, ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], str(exc)


def list_remote_backups(
    world_slug: str,
    cfg: BackupConfig | None = None,
) -> tuple[bool, list[str], str]:
    """List backup .zip filenames in Google Drive for a world slug (newest first)."""
    cfg = cfg or load_config()
    try:
        safe_remote = validate_rclone_remote(cfg.rclone_remote)
        safe_folder = validate_gdrive_folder(cfg.gdrive_folder)
        safe_slug = validate_single_path_segment(world_slug, "world_slug")
    except ValueError as exc:
        return False, [], str(exc)

    rclone = find_rclone(cfg.rclone_path)
    if not rclone:
        return False, [], "rclone not found"

    remote_dir = f"{safe_remote}:{safe_folder}/{safe_slug}"
    try:
        res = subprocess.run(
            [rclone, "lsf", "--files-only", remote_dir],
            capture_output=True,
            text=True,
            timeout=90,
            **_popen_kwargs(),
        )
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
            return False, [], err
        zips = []
        for line in res.stdout.splitlines():
            cand = line.strip()
            if not cand or not cand.lower().endswith(".zip"):
                continue
            try:
                zips.append(validate_single_path_segment(cand, "zip_name"))
            except ValueError:
                continue
        zips.sort(reverse=True)
        return True, zips, ""
    except (OSError, subprocess.SubprocessError) as exc:
        return False, [], str(exc)


def _download_zip_from_drive(
    rclone: str,
    remote_name: str,
    remote_folder: str,
    world_slug: str,
    zip_name: str,
    dest_zip: Path,
    logger: logging.Logger,
) -> tuple[bool, str]:
    try:
        safe_remote = validate_rclone_remote(remote_name)
        safe_folder = validate_gdrive_folder(remote_folder)
        safe_slug = validate_single_path_segment(world_slug, "world_slug")
        safe_zip = validate_single_path_segment(zip_name, "zip_name")
        if not safe_zip.lower().endswith(".zip"):
            raise ValueError("Invalid zip_name: must end with '.zip'.")
    except ValueError as exc:
        return False, str(exc)

    remote_src = f"{safe_remote}:{safe_folder}/{safe_slug}/{safe_zip}"
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    tmp_zip = dest_zip.with_suffix(".zip.dl_tmp")
    if tmp_zip.exists():
        tmp_zip.unlink()

    try:
        res = subprocess.run(
            [
                rclone,
                "copyto",
                remote_src,
                str(tmp_zip),
                "--retries",
                "3",
                "--low-level-retries",
                "10",
            ],
            capture_output=True,
            text=True,
            timeout=600,
            **_popen_kwargs(),
        )
        if res.returncode == 0 and tmp_zip.is_file():
            os.replace(tmp_zip, dest_zip)
            logger.info("Downloaded from Google Drive: %s", remote_src)
            return True, str(dest_zip)
        tmp_zip.unlink(missing_ok=True)
        err = (res.stderr or res.stdout).strip() or f"exit code {res.returncode}"
        return False, err
    except (OSError, subprocess.SubprocessError) as exc:
        tmp_zip.unlink(missing_ok=True)
        return False, str(exc)


def _safe_extract_zip(
    zip_path: Path,
    staging_dir: Path,
    *,
    max_files: int = MAX_RESTORE_FILES,
    max_bytes: int = MAX_RESTORE_BYTES,
) -> None:
    staging_root = staging_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            raise ValueError(f"Corrupted archive member: {bad_member}")

        members = zf.infolist()
        if len(members) > max_files:
            raise ValueError(f"Archive contains too many entries ({len(members)} > {max_files}).")

        declared_total = 0
        validated: list[tuple[zipfile.ZipInfo, Path]] = []
        for member in members:
            raw_name = member.filename
            if not raw_name or "\x00" in raw_name or "\\" in raw_name:
                raise ValueError(f"Unsafe zip member path: {raw_name}")
            posix_path = PurePosixPath(raw_name)
            if posix_path.is_absolute() or any(part in ("..", "") for part in posix_path.parts):
                raise ValueError(f"Unsafe zip member path: {raw_name}")
            if posix_path.parts and ":" in posix_path.parts[0]:
                raise ValueError(f"Unsafe zip member path: {raw_name}")

            unix_mode = (member.external_attr >> 16) & 0o170000
            if unix_mode == stat.S_IFLNK:
                raise ValueError(f"Symlink entry not permitted in backup archive: {raw_name}")

            dest_path = (staging_root / Path(*posix_path.parts)).resolve()
            if dest_path != staging_root and not dest_path.is_relative_to(staging_root):
                raise ValueError(f"Unsafe zip member path: {raw_name}")

            if member.file_size < 0:
                raise ValueError(f"Invalid member size in archive: {raw_name}")
            declared_total += member.file_size
            if declared_total > max_bytes:
                raise ValueError(
                    f"Archive uncompressed size exceeds limit ({declared_total} > {max_bytes} bytes)."
                )
            validated.append((member, dest_path))

        _ensure_disk_space(staging_root, declared_total, "extracting backup archive")

        written_total = 0
        for member, dest_path in validated:
            if member.is_dir():
                dest_path.mkdir(parents=True, exist_ok=True)
                continue
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(member, "r") as src, open(dest_path, "wb") as dst:
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    written_total += len(chunk)
                    if written_total > max_bytes:
                        raise ValueError(
                            f"Archive actual extracted size exceeds limit ({written_total} > {max_bytes} bytes)."
                        )
                    dst.write(chunk)


def restore_world_from_drive(
    world_slug: str,
    zip_name: str,
    target_world_dir: str | Path,
    cfg: BackupConfig | None = None,
    *,
    progress_cb: Callable[[str], None] | None = None,
) -> RestoreResult:
    """Download a backup zip from Google Drive and atomically restore it to target_world_dir."""
    cfg = cfg or load_config()
    logger = get_logger()
    target = Path(target_world_dir).resolve()

    try:
        safe_slug = validate_single_path_segment(world_slug, "world_slug")
        safe_zip = validate_single_path_segment(zip_name, "zip_name")
        if not safe_zip.lower().endswith(".zip"):
            raise ValueError("Invalid zip_name: backup filename must end with '.zip'.")
    except ValueError as exc:
        msg = f"Invalid restore parameters: {exc}"
        logger.error(msg)
        return RestoreResult(False, str(target), "", msg)

    backups_root = cfg.resolved_backups_dir()
    local_zip = (backups_root / safe_slug / safe_zip).resolve()
    if not local_zip.is_relative_to(backups_root):
        msg = f"Unsafe backup path outside backups directory: {safe_slug}/{safe_zip}"
        logger.error(msg)
        return RestoreResult(False, str(target), "", msg)

    if target.exists() and is_world_locked(target):
        msg = f"Cannot restore while '{target.name}' is open in Minecraft. Please Save & Quit first."
        logger.warning(msg)
        return RestoreResult(False, str(target), "", msg)

    if not local_zip.is_file() or local_zip.stat().st_size == 0:
        rclone = find_rclone(cfg.rclone_path)
        if not rclone:
            return RestoreResult(False, str(target), "", "rclone not found; cannot download backup.")
        if progress_cb:
            progress_cb(f"Downloading {safe_zip} from Google Drive...")
        ok, detail = _download_zip_from_drive(
            rclone,
            cfg.rclone_remote,
            cfg.gdrive_folder,
            safe_slug,
            safe_zip,
            local_zip,
            logger,
        )
        if not ok:
            msg = f"Failed to download {safe_zip}: {detail}"
            logger.error(msg)
            return RestoreResult(False, str(target), "", msg)
    else:
        if progress_cb:
            progress_cb(f"Using cached {safe_zip}...")

    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target.parent / f".mcbackup_restore_{stamp}"
    old_backup_dir = target.parent / f".mcbackup_old_{stamp}"

    if progress_cb:
        progress_cb(f"Extracting and verifying {safe_zip}...")
    try:
        staging_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_zip(local_zip, staging_dir)
        if not (staging_dir / "level.dat").is_file() and not (staging_dir / "levelname.txt").is_file():
            raise ValueError("Archive does not contain level.dat or levelname.txt at root.")
    except Exception as exc:
        shutil.rmtree(staging_dir, ignore_errors=True)
        msg = f"Invalid backup archive '{safe_zip}': {exc}"
        logger.error(msg)
        return RestoreResult(False, str(target), "", msg)

    safety_zip_path = ""
    if target.exists():
        if progress_cb:
            progress_cb("Creating safety snapshot of current world...")
        safety_zip = (backups_root / "_pre_restore" / f"{safe_slug}_pre_restore_{stamp}.zip").resolve()
        if not safety_zip.is_relative_to(backups_root):
            shutil.rmtree(staging_dir, ignore_errors=True)
            msg = "Unsafe pre-restore safety snapshot path."
            logger.error(msg)
            return RestoreResult(False, str(target), "", msg)
        try:
            _create_world_zip(target, safety_zip, logger)
            safety_zip_path = str(safety_zip)
        except Exception as exc:
            shutil.rmtree(staging_dir, ignore_errors=True)
            msg = f"Failed to create pre-restore safety snapshot: {exc}"
            logger.error(msg)
            return RestoreResult(False, str(target), "", msg)

    if progress_cb:
        progress_cb(f"Applying restore to {target.name}...")
    try:
        if target.exists():
            os.replace(target, old_backup_dir)
        os.replace(staging_dir, target)
        if old_backup_dir.exists():
            shutil.rmtree(old_backup_dir, ignore_errors=True)
    except Exception as exc:
        if not target.exists() and old_backup_dir.exists():
            try:
                os.replace(old_backup_dir, target)
            except OSError:
                pass
        shutil.rmtree(staging_dir, ignore_errors=True)
        msg = f"Restore swap failed: {exc}"
        logger.exception(msg)
        return RestoreResult(False, str(target), safety_zip_path, msg)

    # Record restored fingerprint so watcher doesn't immediately re-zip identical files
    state = load_state()
    state.setdefault("worlds", {})[str(target).lower()] = {
        "last_fingerprint": compute_world_fingerprint(target),
        "last_backup_at": datetime.now().isoformat(timespec="seconds"),
        "last_zip": str(local_zip),
        "last_reason": "restored_from_drive",
    }
    save_state(state)

    summary = f"Restored '{target.name}' from {zip_name}"
    logger.info("%s (safety snapshot: %s)", summary, safety_zip_path or "none")
    if cfg.notify_on_backup:
        send_windows_notification("Minecraft World Restored", summary)
    return RestoreResult(True, str(target), safety_zip_path, summary)
