"""Automated tests for lock detection, world discovery, backup engine, watcher transitions, and security hardening."""

from __future__ import annotations

import gzip
import logging
from logging.handlers import RotatingFileHandler
import os
import plistlib
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config as cfg_mod  # noqa: E402
import installer as installer_mod  # noqa: E402
import startup as startup_mod  # noqa: E402
from backup_engine import (  # noqa: E402
    _build_notification_command,
    _safe_extract_zip,
    backup_world,
    get_logger,
    list_remote_backups,
    restore_world_from_drive,
)
from config import (  # noqa: E402
    BackupConfig,
    find_rclone,
    load_state,
    validate_gdrive_folder,
    validate_rclone_remote,
    validate_single_path_segment,
)
from lock_detect import compute_world_fingerprint, is_world_locked  # noqa: E402
from watcher import WorldWatcher  # noqa: E402
from worlds import _read_nbt_level_name, inspect_world  # noqa: E402


def _make_nbt_level_dat(path: Path, level_name: str) -> None:
    """Write a minimal valid gzipped NBT level.dat with Data.LevelName."""
    name_bytes = level_name.encode("utf-8")
    payload = bytearray()
    payload.append(10)  # root Compound
    payload += struct.pack(">H", 0)  # empty root name
    payload.append(10)  # Data Compound
    payload += struct.pack(">H", 4) + b"Data"
    payload.append(8)  # String tag
    payload += struct.pack(">H", 9) + b"LevelName"
    payload += struct.pack(">H", len(name_bytes)) + name_bytes
    payload.append(0)  # End Data
    payload.append(0)  # End Root
    with gzip.open(path, "wb") as fh:
        fh.write(bytes(payload))


def _spawn_lock_holder(lock_file: Path, hold_seconds: float) -> subprocess.Popen[str]:
    """Spawn a cross-platform child process holding an exclusive lock on session.lock."""
    if sys.platform == "win32":
        holder_code = (
            "import msvcrt, sys, time; "
            "f = open(sys.argv[1], 'r+b'); "
            "msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1); "
            "print('LOCKED', flush=True); "
            f"time.sleep({hold_seconds})"
        )
    else:
        holder_code = (
            "import fcntl, sys, time; "
            "f = open(sys.argv[1], 'r+b'); "
            "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
            "print('LOCKED', flush=True); "
            f"time.sleep({hold_seconds})"
        )
    return subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _close_proc(proc: subprocess.Popen[str], terminate: bool = True) -> None:
    if terminate and proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    if proc.stdout:
        proc.stdout.close()
    if proc.stderr:
        proc.stderr.close()


class TestMinecraftBackup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="mc_backup_test_"))
        self.world_dir = self.tmp / "saves" / "MyTestWorld"
        self.world_dir.mkdir(parents=True)
        _make_nbt_level_dat(self.world_dir / "level.dat", "Survival Base")
        (self.world_dir / "region").mkdir()
        (self.world_dir / "region" / "r.0.0.mca").write_bytes(b"chunkdata" * 100)
        (self.world_dir / "session.lock").write_bytes("☃".encode("utf-8"))

        self._orig_data = cfg_mod.DATA_DIR
        self._orig_cfg = cfg_mod.CONFIG_PATH
        self._orig_state = cfg_mod.STATE_PATH
        self._orig_logs = cfg_mod.LOGS_DIR

        cfg_mod.DATA_DIR = self.tmp / "data"
        cfg_mod.CONFIG_PATH = cfg_mod.DATA_DIR / "config.json"
        cfg_mod.STATE_PATH = cfg_mod.DATA_DIR / "state.json"
        cfg_mod.LOGS_DIR = cfg_mod.DATA_DIR / "logs"

        # Redirect backup_engine module references and disable real rclone in unit tests
        import backup_engine

        backup_engine.LOGS_DIR = cfg_mod.LOGS_DIR
        self._orig_find_rclone = backup_engine.find_rclone
        backup_engine.find_rclone = lambda _p="": None
        self._reset_loggers()

    def _reset_loggers(self) -> None:
        for name in ("mc_backup", "mc_watcher"):
            logger = logging.getLogger(name)
            for handler in list(logger.handlers):
                handler.close()
                logger.removeHandler(handler)

    def tearDown(self) -> None:
        import backup_engine

        self._reset_loggers()
        backup_engine.find_rclone = self._orig_find_rclone
        cfg_mod.DATA_DIR = self._orig_data
        cfg_mod.CONFIG_PATH = self._orig_cfg
        cfg_mod.STATE_PATH = self._orig_state
        cfg_mod.LOGS_DIR = self._orig_logs
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_inspect_world_reads_nbt_level_name(self) -> None:
        info = inspect_world(self.world_dir, source_label="Test")
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.level_name, "Survival Base")
        self.assertEqual(info.folder_name, "MyTestWorld")
        self.assertFalse(info.is_locked)

    def test_lock_detection_across_processes(self) -> None:
        self.assertFalse(is_world_locked(self.world_dir))
        lock_file = self.world_dir / "session.lock"

        proc = _spawn_lock_holder(lock_file, hold_seconds=10.0)
        try:
            line = proc.stdout.readline().strip() if proc.stdout else ""
            self.assertEqual(line, "LOCKED")
            self.assertTrue(is_world_locked(self.world_dir))
        finally:
            _close_proc(proc, terminate=True)

        self.assertFalse(is_world_locked(self.world_dir))

    def test_backup_world_and_retention(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            max_local_backups=2,
            max_remote_backups=2,
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        res1 = backup_world(self.world_dir, cfg, reason="test1", skip_upload=True)
        self.assertTrue(Path(res1.zip_path).is_file())

        # Unchanged world should skip when force=False
        res2 = backup_world(self.world_dir, cfg, reason="test2", force=False, skip_upload=True)
        self.assertEqual(res2.zip_path, "")

        # Modify region data -> fingerprint changes -> new backup created
        time.sleep(1.1)
        (self.world_dir / "region" / "r.0.0.mca").write_bytes(b"updatedchunkdata" * 100)
        fp1 = compute_world_fingerprint(self.world_dir)
        res3 = backup_world(self.world_dir, cfg, reason="test3", skip_upload=True)
        self.assertTrue(Path(res3.zip_path).is_file())
        self.assertEqual(
            load_state()["worlds"][str(self.world_dir.resolve()).lower()]["last_fingerprint"],
            fp1,
        )

    def test_local_only_does_not_queue_pending_upload(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        res = backup_world(self.world_dir, cfg, reason="cli_manual", force=True, local_only=True)
        self.assertTrue(Path(res.zip_path).is_file())
        self.assertFalse(res.uploaded)
        self.assertEqual(load_state().get("pending_uploads"), [])

        # Deferred skip_upload (e.g. OS shutdown) still queues for next startup upload
        res_deferred = backup_world(self.world_dir, cfg, reason="os_shutdown", force=True, skip_upload=True)
        self.assertTrue(Path(res_deferred.zip_path).is_file())
        self.assertEqual(len(load_state().get("pending_uploads", [])), 1)

    def test_watcher_triggers_backup_on_unlock(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            poll_interval_sec=0.3,
            settle_delay_sec=0.5,
            backup_on_startup_if_changed=False,
            notify_on_backup=False,
            rclone_path="__nonexistent__",
        )
        cfg_mod.save_config(cfg)

        lock_file = self.world_dir / "session.lock"
        proc = _spawn_lock_holder(lock_file, hold_seconds=2.0)
        try:
            self.assertEqual(proc.stdout.readline().strip() if proc.stdout else "", "LOCKED")

            watcher = WorldWatcher()
            t = threading.Thread(target=watcher.run, daemon=True)
            t.start()

            # Wait until holder releases lock on exit
            _close_proc(proc, terminate=False)

            # Wait for watcher to detect unlock + settle + create zip
            dest_dir = Path(cfg.backups_dir) / "MyTestWorld"
            deadline = time.monotonic() + 8.0
            zips: list[Path] = []
            while time.monotonic() < deadline:
                zips = list(dest_dir.glob("*.zip")) if dest_dir.is_dir() else []
                if zips:
                    break
                time.sleep(0.2)

            watcher.stop_event.set()
            t.join(timeout=3)
            self.assertGreaterEqual(len(zips), 1)
        finally:
            _close_proc(proc, terminate=True)

    def test_restore_world_creates_safety_snapshot_and_restores(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        orig_bytes = b"originalchunkdata" * 50
        (self.world_dir / "region" / "r.0.0.mca").write_bytes(orig_bytes)
        backup_res = backup_world(self.world_dir, cfg, reason="pre_modify", local_only=True)
        zip_name = Path(backup_res.zip_path).name

        # Corrupt / modify world after backup
        (self.world_dir / "region" / "r.0.0.mca").write_bytes(b"modifiedafterbackup")

        restore_res = restore_world_from_drive("MyTestWorld", zip_name, self.world_dir, cfg)
        self.assertTrue(restore_res.success, restore_res.message)
        self.assertEqual((self.world_dir / "region" / "r.0.0.mca").read_bytes(), orig_bytes)
        self.assertTrue(Path(restore_res.safety_zip_path).is_file())

    def test_restore_refuses_when_world_locked(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)
        backup_res = backup_world(self.world_dir, cfg, reason="seed", local_only=True)
        zip_name = Path(backup_res.zip_path).name

        lock_file = self.world_dir / "session.lock"
        proc = _spawn_lock_holder(lock_file, hold_seconds=10.0)
        try:
            self.assertEqual(proc.stdout.readline().strip() if proc.stdout else "", "LOCKED")
            res = restore_world_from_drive("MyTestWorld", zip_name, self.world_dir, cfg)
            self.assertFalse(res.success)
            self.assertIn("open in Minecraft", res.message)
        finally:
            _close_proc(proc, terminate=True)

    def test_restore_rejects_invalid_archive_and_preserves_world(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        bad_zip_dir = Path(cfg.backups_dir) / "MyTestWorld"
        bad_zip_dir.mkdir(parents=True, exist_ok=True)
        bad_zip = bad_zip_dir / "MyTestWorld_bad.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "bad")

        res = restore_world_from_drive("MyTestWorld", bad_zip.name, self.world_dir, cfg)
        self.assertFalse(res.success)
        self.assertTrue((self.world_dir / "level.dat").is_file())

    def test_validate_rclone_remote_and_gdrive_folder(self) -> None:
        self.assertEqual(validate_rclone_remote("gdrive"), "gdrive")
        self.assertEqual(validate_rclone_remote("my_drive-01"), "my_drive-01")
        for bad_remote in ("", "--config", "-v", "gdrive:extra", "bad/name", "has space"):
            with self.assertRaises(ValueError):
                validate_rclone_remote(bad_remote)

        self.assertEqual(validate_gdrive_folder("MinecraftBackups"), "MinecraftBackups")
        self.assertEqual(validate_gdrive_folder("/Games/Minecraft/"), "Games/Minecraft")
        for bad_folder in ("", "/", "///", "..", "a/../b", "-flag", "a\\b", "gdrive:folder"):
            with self.assertRaises(ValueError):
                validate_gdrive_folder(bad_folder)

        for bad_seg in ("", ".", "..", "a/b", "a\\b", "C:evil", "bad\x00name"):
            with self.assertRaises(ValueError):
                validate_single_path_segment(bad_seg)

    def test_find_rclone_rejects_non_rclone_binary(self) -> None:
        fake_evil = self.tmp / "evil.exe"
        fake_evil.write_bytes(b"not rclone")
        # Pass fake_evil as configured_path; it must never be returned
        found = find_rclone(str(fake_evil))
        self.assertNotEqual(found, str(fake_evil))

        fake_rclone = self.tmp / ("rclone.exe" if sys.platform == "win32" else "rclone")
        fake_rclone.write_bytes(b"placeholder")
        self.assertEqual(find_rclone(str(fake_rclone)), str(fake_rclone))

    def test_restore_blocks_slug_and_zip_path_traversal(self) -> None:
        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        outside_zip = self.tmp / "outside.zip"
        with zipfile.ZipFile(outside_zip, "w") as zf:
            zf.writestr("level.dat", b"fake")

        for slug, zname in (
            ("..", "outside.zip"),
            ("../saves", "outside.zip"),
            ("MyTestWorld", "../../outside.zip"),
            ("MyTestWorld", "sub/backup.zip"),
            ("MyTestWorld", "not_a_zip.txt"),
        ):
            res = restore_world_from_drive(slug, zname, self.world_dir, cfg)
            self.assertFalse(res.success, f"Expected failure for {slug}/{zname}")
            self.assertIn("Invalid restore parameters", res.message)

        ok, zips, err = list_remote_backups("../other", cfg)
        self.assertFalse(ok)
        self.assertEqual(zips, [])
        self.assertTrue(err)

    def test_backup_skips_symlinks_inside_world(self) -> None:
        secret = self.tmp / "secret_key.txt"
        secret.write_text("TOP_SECRET_DATA", encoding="utf-8")
        link_path = self.world_dir / "stolen_link.txt"
        try:
            os.symlink(secret, link_path)
        except OSError:
            self.skipTest("Symlinks are not permitted in this test environment")

        cfg = BackupConfig(
            selected_worlds=[str(self.world_dir)],
            backups_dir=str(self.tmp / "backups"),
            notify_on_backup=False,
        )
        cfg_mod.save_config(cfg)

        res = backup_world(self.world_dir, cfg, reason="symlink_test", force=True, local_only=True)
        self.assertTrue(Path(res.zip_path).is_file())
        with zipfile.ZipFile(res.zip_path, "r") as zf:
            names = set(zf.namelist())
        self.assertIn("level.dat", names)
        self.assertNotIn("stolen_link.txt", names)

    def test_safe_extract_enforces_size_file_and_symlink_limits(self) -> None:
        staging = self.tmp / "staging"
        staging.mkdir()

        # 1. Size budget exceeded
        big_zip = self.tmp / "big.zip"
        with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("level.dat", b"A" * 2048)
        with self.assertRaises(ValueError):
            _safe_extract_zip(big_zip, staging, max_bytes=1024)

        # 2. File count budget exceeded
        many_zip = self.tmp / "many.zip"
        with zipfile.ZipFile(many_zip, "w") as zf:
            for i in range(5):
                zf.writestr(f"f{i}.txt", b"x")
        with self.assertRaises(ValueError):
            _safe_extract_zip(many_zip, staging, max_files=3)

        # 3. Symlink entry inside zip rejected
        sym_zip = self.tmp / "sym.zip"
        with zipfile.ZipFile(sym_zip, "w") as zf:
            zi = zipfile.ZipInfo("evil_link")
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(ValueError):
            _safe_extract_zip(sym_zip, staging)

        # 4. Windows backslash traversal rejected
        bs_zip = self.tmp / "backslash.zip"
        with zipfile.ZipFile(bs_zip, "w") as zf:
            zf.writestr("..\\escape.txt", "bad")
        with self.assertRaises(ValueError):
            _safe_extract_zip(bs_zip, staging)

    def test_safe_extract_rejects_corrupted_zip(self) -> None:
        corrupt_zip = self.tmp / "corrupt.zip"
        with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("level.dat", b"hello world" * 100)
        raw = bytearray(corrupt_zip.read_bytes())
        # Flip bytes inside compressed stream to break CRC
        mid = len(raw) // 3
        raw[mid] ^= 0xFF
        corrupt_zip.write_bytes(bytes(raw))

        staging = self.tmp / "staging_corrupt"
        staging.mkdir()
        with self.assertRaises((ValueError, zipfile.BadZipFile)):
            _safe_extract_zip(corrupt_zip, staging)

    def test_nbt_parser_handles_malicious_payloads(self) -> None:
        # 1. Negative Byte Array length (previously caused infinite loop)
        neg_arr = self.tmp / "neg_array.dat"
        payload = bytearray()
        payload.append(10)
        payload += struct.pack(">H", 0)
        payload.append(7)  # TAG_Byte_Array
        payload += struct.pack(">H", 1) + b"x"
        payload += struct.pack(">i", -5)
        payload.append(0)
        with gzip.open(neg_arr, "wb") as fh:
            fh.write(bytes(payload))
        self.assertEqual(_read_nbt_level_name(neg_arr), "")

        # 2. Huge TAG_List count (2^31 - 1 fixed bytes; must exit immediately)
        huge_list = self.tmp / "huge_list.dat"
        payload2 = bytearray()
        payload2.append(10)
        payload2 += struct.pack(">H", 0)
        payload2.append(9)  # TAG_List
        payload2 += struct.pack(">H", 1) + b"L"
        payload2.append(1)  # TAG_Byte elements
        payload2 += struct.pack(">i", 2_147_483_647)
        with gzip.open(huge_list, "wb") as fh:
            fh.write(bytes(payload2))
        t0 = time.monotonic()
        self.assertEqual(_read_nbt_level_name(huge_list), "")
        self.assertLess(time.monotonic() - t0, 1.0)

        # 3. Deeply nested TAG_Compound (> MAX_NBT_DEPTH; must not raise RecursionError)
        deep_nbt = self.tmp / "deep_nbt.dat"
        payload3 = bytearray()
        for _ in range(200):
            payload3.append(10)
            payload3 += struct.pack(">H", 1) + b"a"
        payload3.extend(b"\x00" * 200)
        with gzip.open(deep_nbt, "wb") as fh:
            fh.write(bytes(payload3))
        self.assertEqual(_read_nbt_level_name(deep_nbt), "")

    def test_notification_and_startup_builders_are_injection_safe(self) -> None:
        evil_title = 'World ’; calc.exe # <tag>&"'
        evil_msg = 'Line1\\"; $(whoami)'

        win_cmd, win_env = _build_notification_command(evil_title, evil_msg, platform="win32")
        assert win_cmd is not None and win_env is not None
        self.assertNotIn("calc.exe", win_cmd[-1])
        self.assertNotIn("whoami", win_cmd[-1])
        self.assertEqual(win_env["MCBACKUP_TOAST_TITLE"], evil_title)
        self.assertEqual(win_env["MCBACKUP_TOAST_MSG"], evil_msg)

        mac_cmd, mac_env = _build_notification_command(evil_title, evil_msg, platform="darwin")
        assert mac_cmd is not None
        self.assertIsNone(mac_env)
        self.assertEqual(mac_cmd[-3:], ["--", evil_title, evil_msg])
        self.assertNotIn("calc.exe", mac_cmd[2])

        lin_cmd, _ = _build_notification_command("-u", evil_msg, platform="linux")
        assert lin_cmd is not None
        self.assertEqual(lin_cmd, ["notify-send", "--", "-u", evil_msg])

        # Installer shortcut uses env vars and does not hardcode A:/
        sc_cmd, sc_env = installer_mod._build_shortcut_command(Path('/tmp/weird$dir"name'))
        self.assertNotIn("weird$dir", sc_cmd[-1])
        self.assertIn("weird$dir", sc_env["MCBACKUP_SHORTCUT_DIR"])
        self.assertFalse(str(installer_mod._default_install_dir()).startswith("A:"))

        # Startup builders safely serialize XML/VBS/systemd
        plist_bytes = startup_mod._build_macos_plist("/usr/bin/py&<3>", '/app/w"atcher.py')
        parsed = plistlib.loads(plist_bytes)
        self.assertEqual(parsed["ProgramArguments"], ["/usr/bin/py&<3>", '/app/w"atcher.py'])

        vbs = startup_mod._build_vbs_launcher('C:\\Python\\pythonw.exe', 'C:\\My "Dir"\\watcher.py')
        self.assertIn('""C:\\My ""Dir""\\watcher.py""', vbs)

        unit = startup_mod._build_systemd_unit("/usr/bin/python3", "/opt/100%/watcher.py", "/opt/100%")
        self.assertIn("100%%", unit)

        with self.assertRaises(ValueError):
            startup_mod._build_systemd_unit("/usr/bin/python3", "/tmp/bad\nExecStart=evil", "/tmp")

    def test_logger_uses_rotating_file_handler(self) -> None:
        logger = get_logger("mc_backup")
        self.assertTrue(any(isinstance(h, RotatingFileHandler) for h in logger.handlers))


if __name__ == "__main__":
    unittest.main()
