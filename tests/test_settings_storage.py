"""Exercise configuration I/O against a disposable profile."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from nf import config as config_module
from nf.config import Config, DEFAULTS, STYLE_SIZE_REV


@contextmanager
def exclusive_read(path):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    open_file = kernel.CreateFileW
    open_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                          ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    open_file.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = open_file(str(path), 0x80000000, 0, None, 3, 0, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        kernel.CloseHandle(handle)


class SettingsStorageTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "config.json"
        env = patch.dict(os.environ, NETEASEFLIGHT_HOME=temp.name)
        env.start()
        self.addCleanup(env.stop)

    @unittest.skipUnless(os.name == "nt", "uses Windows file sharing")
    def test_initial_lock_recovers_on_edit_and_preserves_unseen_settings(self):
        settings = Config()
        settings.set("window.font_family", "Fixture Font", save=False)
        settings.set("future.extra", {"palette": ["night"]})
        original = self.path.read_bytes()
        with exclusive_read(self.path):
            settings = Config()
            settings.set("window.width", 399, save=False)
            self.assertFalse(settings.save())
        self.assertEqual(self.path.read_bytes(), original)
        self.assertTrue(settings.save())
        loaded = Config()
        self.assertEqual(loaded.get("window.width"), 399)
        self.assertEqual(loaded.get("window.font_family"), "Fixture Font")
        self.assertEqual(settings.get("future.extra"), {"palette": ["night"]})

    def test_legacy_migrations_commit_once_and_current_start_does_not_write(self):
        self.path.write_text(json.dumps({"window": {"pause_fade_ms": 500,
                                                     "blank_clock_fade_ms": 420,
                                                     "font_family": "Fixture"},
                                          "behavior": {"pause_confirm_ms": 1200}}), "utf8")
        with patch("os.replace", wraps=os.replace) as replace:
            config = Config()
            self.assertEqual(replace.call_count, 1)
            self.assertEqual(config.get("style_size_rev"), STYLE_SIZE_REV)
            self.assertEqual(config.get("window.font_family"), "Fixture")
            self.assertEqual(config.get("window.pause_fade_ms"), DEFAULTS["window"]["pause_fade_ms"])
            self.assertNotIn("pause_confirm_ms", config.get("behavior"))
            Config()
            self.assertEqual(replace.call_count, 1)

    def test_one_invalid_scalar_cannot_prevent_starting(self):
        for key, value in [("width", []), ("height", "broken"), ("scale", "x"),
                           ("scale", float("inf"))]:
            with self.subTest(key=key, value=value):
                self.path.write_text(json.dumps({"window": {key: value, "font_family": "Fixture"},
                                                 "text_merge_rev": "broken"}), "utf8")
                config = Config()
                self.assertEqual(config.get("window.font_family"), "Fixture")
                self.assertGreater(config.get("window." + key), 0)
                self.assertEqual(Config().as_dict(), config.as_dict())

    def test_another_writer_keeps_unrelated_changes_and_unknown_fields(self):
        config = Config()
        editor = Config()
        editor.set("window.font_family", "New face", save=False)
        editor.set("future.setting", ["keep"])
        config.set("window.width", 391)
        loaded = Config()
        self.assertEqual(loaded.get("window.width"), 391)
        self.assertEqual(loaded.get("window.font_family"), "New face")
        self.assertEqual(loaded.get("future.setting"), ["keep"])
        self.assertEqual(loaded.as_dict(), config.as_dict())

    def test_external_corruption_during_session_is_preserved_before_save(self):
        config = Config()
        broken = b'{"window":'
        self.path.write_bytes(broken)
        config.set("window.width", 333)
        self.assertEqual(next(self.path.parent.glob("config.invalid-*.json")).read_bytes(), broken)
        self.assertEqual(Config().get("window.width"), 333)

    def test_same_key_changed_in_another_process_then_edited_here(self):
        config = Config()
        config.set("window.width", 394, save=False)
        subprocess.run([sys.executable, "-B", "-c",
                        "from nf.config import CONFIG; CONFIG.set('window.width', 393, save=False); "
                        "CONFIG.set('window.font_family', 'External')"],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=10)
        self.assertTrue(config.save())
        self.assertEqual(Config().get("window.width"), 394)
        self.assertEqual(config.get("window.font_family"), "External")

    def test_overlapping_saves_to_distinct_keys_survive(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            for index in range(10):
                first, second = Config(), Config()
                first.set("future.left", index, save=False)
                second.set("future.right", index, save=False)
                start = threading.Barrier(2)

                def write(config):
                    start.wait(timeout=3)
                    return config.save()

                self.assertTrue(all(pool.map(write, [first, second])))
                self.assertEqual(Config().get("future"), {"left": index, "right": index})

    def test_replace_failure_is_atomic_and_can_be_retried(self):
        config = Config()
        original = self.path.read_bytes()
        config.set("window.width", 371, save=False)
        with patch("os.replace", side_effect=PermissionError("busy")):
            self.assertFalse(config.save())
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.path.parent.glob(".cfg*.tmp")), [])
        self.assertTrue(config.save())
        self.assertEqual(Config().get("window.width"), 371)

    def test_current_profile_reads_once_and_repeated_saves_do_not_replace_or_serialize(self):
        Config()
        with patch.object(config_module, "_read_profile", wraps=config_module._read_profile) as read:
            config = Config()
            self.assertEqual(read.call_count, 1)
        with patch("os.replace", wraps=os.replace) as replace, patch("json.dumps", wraps=json.dumps) as dumps:
            for _ in range(10):
                self.assertTrue(config.save())
            self.assertEqual(replace.call_count, 0)
            self.assertEqual(dumps.call_count, 0)

    def test_tray_startup_failure_preserves_config_and_menu(self):
        from nf import app
        instance = SimpleNamespace(act_boot=Mock())
        config = Config()
        original = self.path.read_bytes()
        with (patch.object(app, "CONFIG", config),
              patch.object(app.win32_api, "autostart_enabled", return_value=False),
              patch.object(app.win32_api, "set_autostart", return_value=False),
              patch.object(app.QMessageBox, "warning") as warn):
            app.Application._toggle_autostart(instance, True)
            warn.assert_called_once()
        instance.act_boot.setChecked.assert_called_with(False)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(config.get("behavior.autostart"))

    def test_tray_startup_rolls_back_if_config_cannot_be_saved(self):
        from nf import app
        instance = SimpleNamespace(act_boot=Mock())
        config = Config()
        simulated_registry = {"enabled": False}

        def change(enabled):
            simulated_registry["enabled"] = enabled
            return True

        with (patch.object(app, "CONFIG", config),
              patch.object(app.win32_api, "autostart_enabled", lambda: simulated_registry["enabled"]),
              patch.object(app.win32_api, "set_autostart", change),
              patch.object(app.QMessageBox, "warning") as warn,
              patch("os.replace", side_effect=PermissionError("busy"))):
            app.Application._toggle_autostart(instance, True)
            warn.assert_called_once()
        instance.act_boot.setChecked.assert_called_with(False)
        self.assertFalse(simulated_registry["enabled"])
        self.assertFalse(config.get("behavior.autostart"))
        self.assertFalse(Config().get("behavior.autostart"))

    def test_tray_startup_sets_both_states_and_reports_failed_rollback(self):
        from nf import app
        config = Config()
        instance = SimpleNamespace(act_boot=Mock())
        simulated_registry = {"enabled": False}

        def change(enabled):
            simulated_registry["enabled"] = enabled
            return True

        with (patch.object(app, "CONFIG", config),
              patch.object(app.win32_api, "autostart_enabled", lambda: simulated_registry["enabled"]),
              patch.object(app.win32_api, "set_autostart", side_effect=change) as setter,
              patch.object(app.QMessageBox, "warning") as warn):
            for enabled in (True, False):
                app.Application._toggle_autostart(instance, enabled)
                self.assertEqual(Config().get("behavior.autostart"), enabled)
                self.assertEqual(simulated_registry["enabled"], enabled)
                instance.act_boot.setChecked.assert_called_with(enabled)
            warn.assert_not_called()
            setter.side_effect = lambda want: change(True) if want else False
            with patch("os.replace", side_effect=PermissionError("busy")):
                app.Application._toggle_autostart(instance, True)
            warn.assert_called_once()
            instance.act_boot.setChecked.assert_called_with(True)
            self.assertTrue(config.get("behavior.autostart"))
            self.assertTrue(simulated_registry["enabled"])
            self.assertFalse(Config().get("behavior.autostart"))
