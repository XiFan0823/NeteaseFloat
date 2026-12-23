"""Windows client discovery, user-session launch and local/online matching."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import winreg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from nf import ncm_boot, ncm_console, shell_launch, win32_api as api


class ClientCompatibility(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "我的 音乐, 工具"
        self.root.mkdir()
        self.enterContext(patch.dict(os.environ, {"LOCALAPPDATA": str(self.root),
            "ProgramFiles": "", "ProgramFiles(x86)": "", "ProgramW6432": ""}))
        self.enterContext(patch.object(os, "listdrives", return_value=[], create=True))
        self.registry = self.enterContext(patch.object(winreg, "OpenKey", side_effect=PermissionError))
        self.processes = self.enterContext(patch.object(api, "find_process_paths", return_value=[]))
        self.enterContext(patch.dict(os.environ, {"NETEASEFLIGHT_HOME": temp.name}))

    def player(self, directory):
        path = self.root / directory / "cloudmusic.exe"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def test_visible_setting_wins_over_a_stale_legacy_preference(self):
        from nf.config import CONFIG
        old = self.player("旧版")
        new = self.player("新版/CloudMusic")
        prefs = {"behavior.ncm_exe": str(old), "source.client_dir": str(new.parent)}
        with patch.object(CONFIG, "get", side_effect=prefs.get):
            self.assertEqual(ncm_boot._find_exe(), str(new))

    def test_quoted_expanded_paths_and_installation_parent(self):
        exe = self.player("客户端 3/CloudMusic")
        for value in (str(exe), str(exe.parent), str(exe.parent.parent),
                      r'"%LOCALAPPDATA%\客户端 3\CloudMusic\cloudmusic.exe"'):
            with self.subTest(hint=value):
                self.assertEqual(api.find_netease_exe("Z:\x00broken", value), str(exe))

    def test_wrong_executable_and_no_install(self):
        wrong = self.root / "other.exe"
        wrong.touch()
        self.assertIsNone(api.find_netease_exe(str(wrong), " ", '"', "not-installed"))
        with patch.object(api, "has_interactive_shell", return_value=True), \
             patch.object(api, "interactive_netease_pids", return_value=set()), \
             patch.object(ncm_boot, "_launch") as launch:
            self.assertEqual(ncm_boot.open_client(timeout=0), ncm_boot.OpenResult.NOT_FOUND)
            launch.assert_not_called()

    def test_rediscover_after_initial_miss_or_move(self):
        self.assertIsNone(api.find_netease_exe())
        for directory in ("旧版", "迁移后"):
            exe = self.player(directory)
            self.processes.return_value = [str(exe)]
            self.assertEqual(api.find_netease_exe(), str(exe))

    def test_per_user_install_without_registry_or_process_access(self):
        self.processes.side_effect = PermissionError
        exe = self.player("Programs/NetEase/CloudMusic")
        self.assertEqual(api.find_netease_exe(), str(exe))

    def test_permission_failure_listing_volumes_is_a_normal_miss(self):
        with patch.object(os, "listdrives", side_effect=PermissionError):
            self.assertIsNone(api.find_netease_exe())

    def test_search_only_known_folders_on_fixed_drives(self):
        self.player("removable/CloudMusic")
        expected = self.player("fixed/Program Files (x86)/NetEase/CloudMusic")
        volumes = [str(self.root / name) for name in ("removable", "fixed")]
        with patch.object(os, "listdrives", return_value=volumes), \
             patch.object(api.kernel32, "GetDriveTypeW", side_effect=[2, 3]):
            self.assertEqual(api.find_netease_exe(), str(expected))

    def test_uninstall_entry_with_english_name_and_icon_index(self):
        exe = self.player("英文客户端")
        self.registry.side_effect = None
        values = {"DisplayName": "NetEase Cloud Music",
                  "DisplayIcon": r'"%LOCALAPPDATA%\英文客户端\cloudmusic.exe", -1'}

        def read_value(key, name):
            if name not in values:
                raise FileNotFoundError
            return values[name], winreg.REG_EXPAND_SZ

        with patch.object(winreg, "QueryInfoKey", return_value=(1, 0, 0)), \
             patch.object(winreg, "EnumKey", return_value="MusicClient"), \
             patch.object(winreg, "QueryValueEx", side_effect=read_value):
            self.assertEqual(api.find_netease_exe(), str(exe))

    def test_user_launch_without_explorer_keeps_path_and_permissions(self):
        exe = self.player("客户端")
        with patch.object(shell_launch, "_launch_from_explorer", side_effect=PermissionError), \
             patch.object(shell_launch, "is_admin", return_value=False), \
             patch.object(shell_launch, "_shell_execute", return_value=33) as launch:
            self.assertTrue(ncm_boot._launch(str(exe), recovery=True))
            launch.assert_called_once_with(None, "open", str(exe), "", str(exe.parent), 1)

    def test_no_administrator_fallback_if_desktop_is_unavailable(self):
        with patch.object(shell_launch, "_launch_from_explorer", return_value=False), \
             patch.object(shell_launch, "is_admin", return_value=True), \
             patch.object(shell_launch, "_shell_execute") as launch:
            self.assertFalse(ncm_boot._launch(str(self.player("客户端")), recovery=True))
            launch.assert_not_called()

    def test_autostart_for_a_new_user_with_no_run_key(self):
        self.registry.side_effect = FileNotFoundError
        with patch.object(winreg, "CreateKeyEx") as create, patch.object(winreg, "SetValueEx") as save:
            self.assertTrue(api.set_autostart(False))
            create.assert_not_called()
            self.assertTrue(api.set_autostart(True))
            create.assert_called_once_with(winreg.HKEY_CURRENT_USER, api._RUN_KEY, 0, winreg.KEY_SET_VALUE)
            save.assert_called_once_with(create.return_value.__enter__.return_value,
                                         api._RUN_VALUE, 0, winreg.REG_SZ, api._startup_command())

    def test_autostart_and_bundled_node_without_system_path(self):
        pythonw = self.root / ".runtime/tools/pythonw.exe"
        pythonw.parent.mkdir(parents=True)
        node = pythonw.with_name("node.exe")
        node.touch()
        with patch.object(sys, "executable", str(pythonw)), \
             patch.object(api, "_dev_entry_point", return_value=str(self.root/"main.py")), \
             patch.object(ncm_console, "__file__", str(self.root/"nf/ncm_console.py")), \
             patch.object(ncm_console.shutil, "which", return_value="other-node.exe"):
            self.assertEqual(ncm_console._node_exe(), str(node))
            self.assertEqual(api._startup_command(),
                             f'"{pythonw}" -I -B -X utf8 "{self.root / "main.py"}" --minimized')

    def test_new_profile_uses_media_keys_and_correct_optional_player_shortcuts(self):
        from nf import config, control
        profile = config.Config(_persist_migrations=False)
        self.assertEqual(profile.get("behavior.control_method"), "media")
        self.assertFalse(profile.get("behavior.bare_arrows_global"))
        profile.set("behavior.control_method", "hotkey", save=False)
        actions = {"play": ("P", ord("P")), "prev": ("Left", 0x25), "next": ("Right", 0x27)}
        for action, (name, vk) in actions.items():
            with self.subTest(action=action), patch.object(config, "CONFIG", profile), \
                 patch.object(control, "_try_send_combo", return_value=True) as send, \
                 patch.object(control, "_send_media_events") as media:
                spec = profile.get(f"behavior.hotkey_{action}")
                self.assertEqual(spec, f"Ctrl+Alt+{name}")
                mods = control.MOD_CONTROL | control.MOD_ALT
                self.assertEqual(control.parse_combo(spec), (mods, vk))
                self.assertTrue(control.Controller().send(action, use_debugger=False))
                send.assert_called_once_with(mods, vk)
                media.assert_not_called()

    def test_partial_profile_keeps_custom_and_intentionally_blank_shortcuts(self):
        from nf.config import Config
        profile = Config(_persist_migrations=False)
        profile._load_values({"behavior": {"hotkey_play": "Shift+F8", "hotkey_prev": "",
                                             "own_hotkey_next": "F10"}})
        self.assertEqual(profile.get("behavior.hotkey_play"), "Shift+F8")
        self.assertEqual(profile.get("behavior.hotkey_prev"), "")
        self.assertEqual(profile.get("behavior.hotkey_next"), "Ctrl+Alt+Right")
        self.assertEqual(profile.get("behavior.own_hotkey_next"), "F10")


class SongMatching(unittest.TestCase):
    """Use a synthetic queue, isolated caches and no live HTTP requests."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.dict(os.environ, {"NETEASEFLIGHT_HOME": temp.name,
                                                 "LOCALAPPDATA": temp.name}))
        from nf import netease
        self.api = netease
        self.get = self.enterContext(patch.object(netease.requests, "get"))
        self.post = self.enterContext(patch.object(netease.requests, "post"))
        self.source = netease.CONFIG.as_dict()["source"]
        self.enterContext(patch.dict(self.source, enabled=True, resolve_mode="local", client_dir=""))
        self.client = Path(temp.name) / "我的 音乐" / "CloudMusic"
        queue = self.client / "webdata/file/playingList"
        queue.parent.mkdir(parents=True)
        queue.write_text(json.dumps([{"id": 8101, "name": "测试曲目", "artist": "本地作者"}]), "utf8")
        self.source["client_dir"] = str(self.client)

    def test_local_legacy_and_auto_prefer_playlist(self):
        for mode in ("local", "playinglist", "auto"):
            with self.subTest(mode=mode):
                self.source["resolve_mode"] = mode
                match = self.api.resolve_song("测试曲目", "本地作者")
                self.assertIsNotNone(match)
                self.assertEqual(match.song_id, 8101)
        self.post.assert_not_called()

    def test_local_uses_same_path_formats_as_player_discovery(self):
        self.source["client_dir"] = r'"%LOCALAPPDATA%\我的 音乐\CloudMusic\cloudmusic.exe"'
        self.assertIsNotNone(self.api.resolve_song("测试曲目", "本地作者"))
        self.source["client_dir"] = str(self.client.parent)
        self.assertIsNotNone(self.api.resolve_song("测试曲目", "本地作者"))
        self.post.assert_not_called()

    def test_online_fallback_and_search_only(self):
        for mode, name, should_search in (("auto", "未缓存", True), ("search", "测试曲目", True),
                                           ("local", "未缓存", False), ("playinglist", "未缓存", False)):
            self.source["resolve_mode"] = mode
            with self.subTest(mode=mode), patch.object(self.api, "search_song") as search:
                match = self.api.resolve_song(name, "本地作者")
                if should_search:
                    search.assert_called_once_with(name, "本地作者")
                    self.assertIs(match, search.return_value)
                else:
                    search.assert_not_called()
                    self.assertIsNone(match)

    def test_disabled_network_never_searches_or_downloads(self):
        self.source["enabled"] = False
        for mode in ("local", "playinglist", "auto", "search"):
            self.source["resolve_mode"] = mode
            self.assertIsNone(self.api.resolve_song("未缓存", "本地作者"))
        self.api.search_song("未缓存", "本地作者")
        self.api.fetch_song_detail(99999)
        self.api.fetch_cover(99999, "https://example.invalid/cover")
        self.api.fetch_lyrics(99999)
        self.get.assert_not_called()
        self.post.assert_not_called()

    def test_engine_resolves_missing_id_offline_and_preserves_known_id(self):
        from nf.ui.sync_engine import SyncEngine
        self.source["enabled"] = False
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine._nstate = False
        # Run callbacks synchronously so a failure cannot be hidden by a retry.
        with patch.object(engine._assets, "submit", side_effect=lambda _, job: job()), \
             patch.object(engine._cache_work, "submit", side_effect=lambda _, job: job()):
            engine._load_track("测试曲目", "本地作者")
            self.assertEqual(engine.song.song_id, 8101)
            engine._load_track("已识别曲目", "本地作者", {"id": 8102})
            self.assertEqual(engine.song.song_id, 8102)
        self.get.assert_not_called()
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
