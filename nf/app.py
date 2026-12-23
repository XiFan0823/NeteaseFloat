"""应用入口：装配轮询引擎、悬浮窗、托盘菜单、全局热键。"""
from __future__ import annotations

import argparse
import ctypes
import logging
import logging.handlers
import sys
import threading
import time
from ctypes.wintypes import MSG
from pathlib import Path

from PySide6.QtCore import (QAbstractNativeEventFilter, QObject, Qt, QTimer,
                            Signal)
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from . import __version__, ncm_boot, netease, win32_api
from .instance import _acquire_single_instance
from .config import CONFIG, cache_dir, log_path
from .ui import icons
from .ui.overlay import Overlay
from .ui.styles import style_enabled
from .ui.settings_dialog import SettingsDialog
from .ui.sync_engine import SyncEngine

log = logging.getLogger("neteasefloat")


def setup_logging(verbose: bool = False) -> None:
    logger = logging.getLogger()
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(logger.handlers):
        logger.removeHandler(h)
        h.close()
    try:
        fh = logging.handlers.RotatingFileHandler(
            log_path(), maxBytes=512 * 1024, backupCount=2, encoding="utf-8")
        fh.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(fh)
    except Exception as exc:
        log.debug("忽略异常（app）: %r", exc)
    if sys.stderr is not None and sys.stderr.isatty():
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("%(levelname)-7s %(name)s: %(message)s"))
        logger.addHandler(sh)


class HotkeyFilter(QAbstractNativeEventFilter):
    """显示/隐藏键由 Qt 分发，播放快捷键由独立的 Windows 消息线程分发。"""

    HOTKEY_ID = 0x4E46  # 'NF' —— 程序自己的显示/隐藏热键

    def __init__(self, overlay, on_trigger, on_play_action=None):
        super().__init__()
        self._overlay = overlay
        self._on_trigger = on_trigger
        self._on_play_action = on_play_action      # 回调: f(action) -> None
        self._active = False
        self._overlay_focused = False
        self.listener = None                       # control.HotkeyListener

    def register(self) -> bool:
        self._unregister_display()
        if not CONFIG.get("behavior.hotkey_enabled", False):
            return False
        spec = str(CONFIG.get("behavior.hotkey", "Ctrl+Alt+L"))
        mods, vk = _parse_hotkey(spec)
        if vk == 0:
            log.warning("无法解析热键: %s", spec)
            return False
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                          ctypes.c_uint, ctypes.c_uint]
        user32.RegisterHotKey.restype = ctypes.c_bool
        ok = bool(user32.RegisterHotKey(None, self.HOTKEY_ID, mods | 0x4000, vk))
        self._active = ok
        if ok:
            log.info("已注册全局热键 %s", spec)
        else:
            log.warning("注册全局热键失败（可能已被占用）: %s", spec)
        return ok

    def register_listener(self) -> int:
        """Start listening for the configured player controls; return the count."""
        self.unregister_listener()
        if not CONFIG.get("behavior.own_hotkeys_enabled", True):
            return 0
        if self._on_play_action is None:
            return 0
        try:
            from . import control
        except Exception:
            return 0

        self.listener = control.HotkeyListener(
            on_action=self._on_play_action,
            is_active=self._hotkey_active, on_media_key=self._observe_media_key)
        count = self.listener.start(wait=False)
        if count:
            return count
        self.listener = None
        return 0

    @staticmethod
    def _observe_media_key(when: float) -> None:
        # Only the active fallback reader can use this hint. Never start a
        # reader or send a playback command in response to a system media key.
        from . import netease_state
        observe = getattr(netease_state.source(), "observe_media_key", None)
        if observe is not None:
            observe(when)

    def _hotkey_active(self) -> bool:
        """Called on the hook thread. Only read flags owned by the GUI."""
        return bool(getattr(self._overlay, "_hover", False) or self._overlay_focused)

    def attach_overlay(self, overlay, app) -> None:
        self._overlay = overlay
        def remember_focus(window):
            self._overlay_focused = window is not None and window == overlay.windowHandle()
        app.focusWindowChanged.connect(remember_focus)
        remember_focus(app.focusWindow())

    def unregister_listener(self) -> None:
        if self.listener is not None:
            try:
                self.listener.stop()
            except Exception as exc:
                log.debug("忽略异常（app）: %r", exc)
            self.listener = None

    def unregister(self) -> None:
        self.unregister_listener()
        self._unregister_display()

    def _unregister_display(self) -> None:
        if not self._active:
            return
        import ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.UnregisterHotKey.argtypes = [ctypes.c_void_p, ctypes.c_int]
        user32.UnregisterHotKey.restype = ctypes.c_bool
        user32.UnregisterHotKey(None, self.HOTKEY_ID)
        self._active = False

    def _notify_device_change(self, wparam: int) -> None:
        """WM_DEVICECHANGE -> 让悬浮窗重开频谱采集。

        加**去抖**：一次插拔常常连发好几个 WM_DEVICECHANGE
        （DBT_DEVNODES_CHANGED 会来好几轮），每次都重开采集既浪费
        又会把刚攒的缓冲反复清空。1.5 秒内只处理一次。
        另外整个动作延后 0.8 秒执行 —— 事件到达时系统往往还没把
        默认设备切好，立刻重开会打开**旧设备**。
        """
        now = time.monotonic()
        if now - getattr(self, "_dev_evt_at", 0.0) < 1.5:
            return
        self._dev_evt_at = now
        overlay = self._overlay
        QTimer.singleShot(
            800, overlay,
            lambda: overlay.on_audio_device_changed(f"wParam=0x{wparam:04X}")
            if not getattr(overlay, "_resources_released", False) else None)

    def nativeEventFilter(self, event_type, message):  # noqa: N802
        try:
            if event_type in (b"windows_generic_MSG", b"windows_dispatcher_MSG"):
                address = int(message)
                if address <= 0:
                    return False, 0
                # ctypes caches pointer types. A local Structure would keep
                # a new type alive for every timer, paint and input message.
                msg = MSG.from_address(address)
                if msg.message == 0x0312:          # WM_HOTKEY
                    if int(msg.wParam) == self.HOTKEY_ID:
                        self._on_trigger()
                        return True, 0
                # 音频设备变化：WM_DEVICECHANGE (0x0219)。
                # 用户切换输出设备（耳机/音箱/HDMI）后，WASAPI 的环回流
                # 不会跟着走，条子就再也不动了 —— 必须让界面重开采集。
                # 这里只转发事件，成本极低（设备变化本身很罕见）。
                elif msg.message == 0x0219:
                    wparam = int(msg.wParam)
                    # 0x8000=DBT_DEVICEARRIVAL, 0x8004=DBT_DEVICEREMOVECOMPLETE,
                    # 0x0007=DBT_DEVNODES_CHANGED（最常收到的一个）
                    if wparam in (0x8000, 0x8004, 0x0007):
                        self._notify_device_change(wparam)
        except Exception:
            log.debug("热键事件过滤异常", exc_info=True)
        return False, 0


def _parse_hotkey(spec: str) -> tuple[int, int]:
    """'Ctrl+Alt+L' -> (MOD_CONTROL|MOD_ALT, VK_L)。"""
    MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN = 0x0001, 0x0002, 0x0004, 0x0008
    parts = [p.strip().upper() for p in spec.replace("_", "+").split("+") if p.strip()]
    mods = 0
    vk = 0
    for p in parts:
        if p in ("CTRL", "CONTROL"):
            mods |= MOD_CONTROL
        elif p == "ALT":
            mods |= MOD_ALT
        elif p == "SHIFT":
            mods |= MOD_SHIFT
        elif p in ("WIN", "META", "SUPER"):
            mods |= MOD_WIN
        elif len(p) == 1 and (p.isalnum()):
            vk = ord(p)
        elif p.startswith("F") and p[1:].isdigit() and 1 <= int(p[1:]) <= 24:
            vk = 0x70 + int(p[1:]) - 1
    return mods, vk


class _PlayingChanged(QObject):
    """把"播放状态变了"从后台线程安全地转回 UI 线程。

    为什么需要它
    ------------
    播放状态是在**后台线程**里轮询出来的（`netease_state`：
    现在走调试通道的 CDP 轮询）。线程发现变化后若直接去碰控件，
    Qt 会崩或出现随机绘制错乱 —— 必须用**队列信号**切回主线程。

    这个类只做一件事：提供一个无参的 `fired` 信号，
    由 `Application` 用 `Qt.QueuedConnection` 连到 `overlay.refresh_from_engine`。
    """

    fired = Signal()


class Application(QObject):
    """把各部分串起来。"""

    client_opened = Signal(object)

    def __init__(self, app: QApplication, start_minimized: bool = False):
        super().__init__()
        self.app = app
        self._shutting_down = False
        self.engine = SyncEngine(readonly_snapshot_rows=True)
        # Start accepting player keys before font/overlay/tray construction.
        # The play command worker does not need Qt widgets or an initial song.
        self.hotkey = HotkeyFilter(None, self.toggle_components,
                                   self.engine.control_from_hotkey)
        self.hotkey.register_listener()
        self.client_opened.connect(self._client_open_finished, Qt.QueuedConnection)
        self._opening_client = False
        from .ui_watchdog import UiWatchdog
        self._ui_watchdog = UiWatchdog(self, log_path().with_name('last-ui-stall.txt'))

        # 卡片与灵动岛是**两个独立组件**（用户要求），可以同时开着。
        # 主窗口用全局偏好 `window.style` 对应的形态，如果另一个形态也
        # 开着，就再建一个 Overlay 显示它。辅助窗（独立歌词/唱片）
        # 只挂在主窗口上（见 Overlay._owns_aux）。
        # **提高 Windows 计时精度到 1ms**：
        # 默认精度是 15.6ms，8ms 的定时器实际只能跑到约 60fps，
        # 而岛的目标帧率是 120fps（实测 update() 只有 61 次/秒）。
        # timeBeginPeriod 是系统级设置，退出时必须还回去。
        try:
            self._timer_res_raised = ctypes.windll.winmm.timeBeginPeriod(1) == 0
        except Exception:
            self._timer_res_raised = False

        # **启动预热**：控制通道第一次连 TCP 通常要 300~1000ms
        # （新建连接 + 让 Node 服务去连 CDP）。在后台先摸一次，
        # 用户第一次点"播放/下一首"就不会卡一下。
        def _warm_up_console() -> None:
            try:
                from . import ncm_console
                c = ncm_console.console()
                t0 = time.perf_counter()
                c.recover_service()
                if ncm_boot.port_open():
                    c.state()
                c.audio()
                log.info("控制通道预热完成（%.0fms）",
                         (time.perf_counter() - t0) * 1000)
            except Exception as exc:
                log.debug("控制通道预热失败: %r", exc)

        try:
            if CONFIG.get("behavior.ncm_enabled", True):
                threading.Thread(target=_warm_up_console, daemon=True,
                                 name="nf-warm-up").start()
        except Exception as exc:
            log.debug("启动预热线程失败: %r", exc)

        if CONFIG.get("behavior.ncm_auto_launch", True):
            QTimer.singleShot(1500, lambda: self._request_client(activate=False))

        # Load bundled UI fonts before any visible animation or first right click.
        from .ui.quick_panel import _load_panel_fonts
        _load_panel_fonts()
        self.overlay = Overlay(self.engine)
        self.overlay.request_quit.connect(self.quit)
        self.overlay.request_settings.connect(self.open_settings)
        self.overlay.request_open_client.connect(self._focus_client)
        self._second: Overlay | None = None
        # 形态指派（主窗口用哪个、要不要第二个窗口）统一由它负责
        self._sync_second_overlay()
        self.overlay.prepare_panel_surface()

        # 引擎在**后台线程**发现网易云播放状态变了（UIA 轮询）时，
        # 必须让界面立刻跟上 —— 否则引擎已经知道"已暂停"，
        # 界面层的快照还是"播放中"，音频条会继续跟着系统声音跳。
        #
        # 用 Qt 队列信号把它切回主线程：绝不能在后台线程里直接碰控件。
        self._playing_changed = _PlayingChanged()
        self._playing_changed.fired.connect(self.overlay.refresh_from_engine,
                                            Qt.QueuedConnection)
        self.engine.on_playing_changed = self._playing_changed.fired.emit

        # **把"移回屏幕顶部中间"按钮接上**。
        # 设置页里的按钮通过 `settings_pages.set_reset_handler` 找执行者，
        # 而重建后的代码里**没有任何地方调用它** —— 所以三个按钮点了都没反应。
        try:
            from .ui import settings_pages as _sp
            _sp.set_reset_handler(self._reset_positions, self._reset_pos)
        except Exception as exc:
            log.info("注册重置位置回调失败: %r", exc)

        self.settings_dialog: SettingsDialog | None = None

        self.tray = self._build_tray()
        self.hotkey.attach_overlay(self.overlay, app)
        app.installNativeEventFilter(self.hotkey)
        self.hotkey.register()
        self._hotkey_settings = self._hotkey_config()

        if start_minimized:
            self.overlay.hide()
            self.overlay._user_hidden = True
        else:
            self.overlay.show()

        # The configured poll interval controls refreshes, not first discovery.
        # At this point the view, queued signal receivers and visibility exist.
        self.overlay._poll()

        # 启动时清理一次过期缓存（放后台，不阻塞界面）
        QTimer.singleShot(2500, self._clean_cache)

    # ------------------------------------------------------------ 托盘
    def _toggle_play(self) -> None:
        """托盘菜单里的播放/暂停。

        和悬浮窗上的按钮走同一条路径：先按用户意图立刻冻结/恢复歌词，
        再把指令发给网易云，之后异步校验。
        """
        self.engine.toggle_play(origin="tray")
        self.overlay.repaint()

    def _build_tray(self) -> QSystemTrayIcon:
        tray = QSystemTrayIcon(icons.app_icon(), self.app)
        tray.setToolTip("NeteaseFloat")

        menu = QMenu()
        self.act_show = QAction("显示 / 隐藏全部悬浮组件", menu)
        self.act_show.triggered.connect(self.toggle_components)
        menu.addAction(self.act_show)

        self.act_focus = QAction("打开网易云音乐", menu)
        self.act_focus.triggered.connect(self._focus_client)
        menu.addAction(self.act_focus)

        menu.addSeparator()

        # 播放控制放在托盘菜单里，这样不必先把鼠标移到悬浮窗上再找按钮 ——
        # 悬浮窗上的按钮只有悬停时才出现，对不熟悉的用户太隐蔽。
        self.act_prev = QAction("上一首", menu)
        self.act_prev.triggered.connect(self.engine.prev_track)
        menu.addAction(self.act_prev)

        self.act_play = QAction("播放 / 暂停", menu)
        self.act_play.triggered.connect(self._toggle_play)
        menu.addAction(self.act_play)

        self.act_next = QAction("下一首", menu)
        self.act_next.triggered.connect(self.engine.next_track)
        menu.addAction(self.act_next)

        menu.addSeparator()

        self.act_settings = QAction("设置…", menu)
        self.act_settings.triggered.connect(self.open_settings)
        menu.addAction(self.act_settings)

        self.act_boot = QAction("开机自启动", menu)
        self.act_boot.setCheckable(True)
        self.act_boot.setChecked(win32_api.autostart_enabled())
        self.act_boot.triggered.connect(self._toggle_autostart)
        menu.addAction(self.act_boot)

        menu.addSeparator()

        self.act_quit = QAction("退出", menu)
        self.act_quit.triggered.connect(self.quit)
        menu.addAction(self.act_quit)

        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        return tray

    def _on_tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.toggle_components()

    def toggle_components(self) -> None:
        overlays = tuple(ov for ov in (self.overlay, self._second) if ov is not None)
        # Pause can hide the island without changing the user's visibility
        # preference. Toggle from the visible group, not the saved intent.
        hide = any(ov.isVisible() for ov in overlays)
        for ov in overlays:
            ov._user_hidden = hide
            if hide:
                ov.hide()
                for child in (getattr(ov, '_lyric_win', None),
                              getattr(ov, '_quick_panel', None)):
                    if child is not None:
                        child.hide()
            else:
                ov.force_show()

    def _focus_client(self) -> None:
        self._request_client(activate=True)

    def _request_client(self, *, activate: bool) -> None:
        if self._opening_client:
            self._activate_client_on_finish |= activate
            return
        self._opening_client = True
        self._client_request_manual = activate
        self._activate_client_on_finish = False

        def worker():
            try:
                result = ncm_boot.open_client(activate=activate)
            except Exception:
                log.exception("打开网易云失败")
                result = ncm_boot.OpenResult.UNAVAILABLE
            self.client_opened.emit(result)

        threading.Thread(target=worker, daemon=True, name="nf-open-client").start()

    def _client_open_finished(self, result: ncm_boot.OpenResult) -> None:
        self._opening_client = False
        log.info("打开网易云结果: %s", result.name)
        if result in (ncm_boot.OpenResult.OPENED, ncm_boot.OpenResult.BACKGROUND_READY):
            if self._activate_client_on_finish and not self._client_request_manual:
                self._focus_client()
            return
        if not (self._client_request_manual or self._activate_client_on_finish):
            return
        messages = {
            ncm_boot.OpenResult.NOT_FOUND: "请在「设置 → 数据源」里指定网易云安装目录。",
            ncm_boot.OpenResult.NOT_READY: "网易云暂未显示窗口。请检查系统托盘后重试。",
            ncm_boot.OpenResult.STALLED: "网易云进程没有创建播放器窗口，无法自动关闭。请重启电脑后再试。",
            ncm_boot.OpenResult.UNAVAILABLE: "无法从当前桌面启动网易云。请打开系统桌面后重试。",
        }
        if result in messages:
            QMessageBox.information(None, "打开网易云音乐", messages[result])

    def _toggle_autostart(self, checked: bool) -> None:
        previous_system = win32_api.autostart_enabled()
        previous_config = CONFIG.get("behavior.autostart", False)
        if previous_system != checked and not win32_api.set_autostart(checked):
            self.act_boot.setChecked(win32_api.autostart_enabled())
            QMessageBox.warning(None, "设置失败", "写入开机自启项失败，请检查系统权限。")
            return
        CONFIG.set("behavior.autostart", checked, save=False)
        if CONFIG.save():
            self.act_boot.setChecked(checked)
            return
        CONFIG.set("behavior.autostart", previous_config, save=False)
        message = "无法保存开机自启动设置，请稍后重试。"
        if previous_system != checked and not win32_api.set_autostart(previous_system):
            CONFIG.set("behavior.autostart", win32_api.autostart_enabled(), save=False)
            message = "无法保存设置，系统启动项也未能还原。菜单已显示当前系统状态。"
        self.act_boot.setChecked(win32_api.autostart_enabled())
        QMessageBox.warning(None, "设置失败", message)

    def _clean_cache(self) -> None:
        if getattr(self, '_cache_clean_busy', False):
            return
        self._cache_clean_busy = True
        def worker():
            try:
                n = netease.clean_cache()
                if n:
                    log.info("清理过期缓存 %d 个文件", n)
            except Exception as exc:
                log.debug("清理缓存失败: %r", exc)
            finally:
                self._cache_clean_busy = False
        try:
            threading.Thread(target=worker, daemon=True, name='nf-cache-clean').start()
        except Exception:
            self._cache_clean_busy = False
            log.exception('无法启动缓存清理线程')

    # ------------------------------------------------------------ 设置
    def _assign_styles(self) -> tuple[str, str | None]:
        """决定主窗口用哪个形态、第二窗口用哪个。

        **删减版：只有一个形态（灵动岛），所以第二窗口恒为 None。**

        完整版这里要在 `card` / `island` 之间挑（还踩过"灵动岛明明开着、
        屏幕上却只有卡片"的坑，见下面的历史注释）。删掉卡片形态后，
        「挑哪一个」这个问题本身就不存在了 —— 直接返回 `("island", None)`。

        保留这个函数（而不是把调用处删掉）是因为
        `_sync_second_overlay()` / 启动流程 / 测试都通过它拿形态，
        保留单一入口比散落各处的常量好维护。
        """
        return "island", None

    def _sync_second_overlay(self) -> None:
        """按需创建/销毁"第二个形态"的窗口。

        用户要求卡片与灵动岛是两个独立组件、**互不排斥**（两个都开就同时
        显示两个窗口）。主窗口负责挂辅助窗，第二个窗口只画自己。
        """
        try:
            primary, second = self._assign_styles()
        except Exception as exc:
            log.debug("判断形态失败: %r", exc)
            return
        self.overlay._own_style = primary

        if second and self._second is None:
            try:
                self._second = Overlay(self.engine, style=second)
                self._second.request_open_client.connect(self._focus_client)
                self._second._owns_aux = False       # 辅助窗只由主窗口管
                self._second._own_style = second
                # 位置错开，否则两个窗口完全重叠、看着像一个
                g = self.overlay.frameGeometry()
                self._second.move(g.x() + 60, g.y() + self.overlay.height() + 80)
                self._second.show()
                log.info("第二个形态窗口已创建：%s（主窗口=%s）", second, primary)
            except Exception as exc:
                log.info("创建第二个形态窗口失败: %r", exc)
                self._second = None
        elif self._second is not None:
            # 形态分配变了（用户改了开关）或不再需要第二个窗口
            if self._second._own_style != second or second is None:
                try:
                    self._second.release_resources()
                    self._second.close()
                except Exception as exc:
                    log.debug("关闭第二个形态窗口失败: %r", exc)
                self._second = None
                if second:
                    # 还需要，但形态换了：重建
                    self._sync_second_overlay()
                else:
                    log.info("第二个形态窗口已关闭")

    def _all_overlays(self) -> list:
        """所有在显示的浮窗（主 + 可能的第二个形态）。"""
        out = [self.overlay]
        if self._second is not None:
            out.append(self._second)
        return out

    def open_settings(self) -> None:
        if self.settings_dialog is None:
            self.settings_dialog = SettingsDialog()
            self.settings_dialog.applied.connect(self._on_settings_applied)
            # 让设置面板里"勾上/取消某个形态的开关"能**立刻**重算窗口分配
            # （不必等按"确定"）—— 否则用户勾了灵动岛却半天不出现。
            try:
                from .ui import settings_pages as _sp
                _sp._restat.callback = self._on_style_switch_live
            except Exception as exc:
                log.debug("注入形态开关回调失败: %r", exc)
        self.settings_dialog.reload()
        self.settings_dialog.show()
        self.settings_dialog.raise_()
        self.settings_dialog.activateWindow()

    def _on_style_switch_live(self) -> None:
        """形态开关刚被改动时的即时重算（不落盘，也不重注册热键）。"""
        try:
            self._apply_hotkey_settings()
            self._sync_second_overlay()
            self.overlay.apply_config()
            if self._second is not None:
                self._second.apply_config()
                self._second.refresh_from_engine()
        except Exception as exc:
            log.debug("即时重算形态失败: %r", exc)

    def _on_settings_applied(self) -> None:
        # 形态指派可能刚被改过（用户换了"全局偏好形态"、或在设置首页开了
        # 另一个形态的开关），先重算再应用配置，否则改完看不到变化。
        self._sync_second_overlay()
        self.overlay.apply_config()
        if self._second is not None:
            self._second.apply_config()
            self._second.refresh_from_engine()
        self.act_boot.setChecked(win32_api.autostart_enabled())
        self._apply_hotkey_settings()
        if self.settings_dialog is not None:
            # 尺寸变化后实际坐标可能更新，同步下一次保存的基线。
            self.settings_dialog.reload()

    def _apply_hotkey_settings(self):
        hotkeys = self._hotkey_config()
        if hotkeys != getattr(self, '_hotkey_settings', None):
            self.hotkey.register()
            n = self.hotkey.register_listener()
            self._hotkey_settings = hotkeys
            log.info("快捷键设置已应用；已请求监听 %d 个播放快捷键", n)

    @staticmethod
    def _hotkey_config():
        keys = ('hotkey_enabled', 'hotkey', 'own_hotkeys_enabled',
                'own_hotkey_play', 'own_hotkey_next', 'own_hotkey_prev',
                'hotkey_play', 'hotkey_next', 'hotkey_prev', 'bare_arrows_global', 'control_method')
        return tuple(CONFIG.get('behavior.' + key) for key in keys)

    # ------------------------------------------------------------ 诊断
    def dump_diagnostics(self) -> None:
        """把关键状态写进日志，用于排查「悬浮窗不显示」这类问题。

        打包成 exe 后没有控制台，只能靠日志 —— 所以这里尽量把
        判断所需的全部信息一次性打印出来。
        """
        o = self.overlay
        snap = self.engine.snapshot()
        lines = [
            "===== 诊断信息 =====",
            f"悬浮窗 isVisible   = {o.isVisible()}",
            f"悬浮窗 isHidden    = {o.isHidden()}",
            f"悬浮窗 geometry    = {o.geometry()}",
            f"悬浮窗 size        = {o.width()}x{o.height()}",
            f"悬浮窗 winId       = 0x{int(o.winId()):X}",
            f"悬浮窗 windowFlags = {int(o.windowFlags())}",
            f"整窗 opacity       = {o.windowOpacity()}",
            f"_user_hidden       = {o._user_hidden}",
            f"_hidden_by_fullscreen = {o._hidden_by_fullscreen}",
            f"暂停自动隐藏       = {getattr(o, '_pause_auto_hidden', False)}",
            f"歌词窗可见         = {o._lyric_win is not None and o._lyric_win.isVisible()}",
            f"screen             = {o.screen().name() if o.screen() else '?'}",
            f"availableGeometry  = {o.screen().availableGeometry() if o.screen() else '?'}",
            f"前台是否全屏       = {win32_api.is_fullscreen_foreground()}",
            f"网易云在运行       = {win32_api.is_netease_running()}",
            f"网易云 PID         = {sorted(win32_api.netease_window_pids())}",
            f"托盘可见           = {self.tray.isVisible()}",
            f"sync state         = {self.engine.state}",
            f"当前曲目           = {self.engine.song.name if self.engine.song else '<无>'}",
            f"歌词行数           = {len(self.engine.lyrics.lines)}",
            f"当前歌词索引       = {snap.index}",
            f"已取得进度         = {snap.position_ready}",
            f"配置 window        = x={CONFIG.get('window.x')} y={CONFIG.get('window.y')} "
            f"{CONFIG.get('window.width')}x{CONFIG.get('window.height')}",
            f"歌词延后           = {CONFIG.get('behavior.lyric_offset_ms')} ms",
            f"界面播放状态       = {'播放' if self.engine.is_playing_now() else '暂停'}",
            f"客户端播放状态     = {self.engine._real_playing()}",
            f"虚拟时钟速率       = {self.engine._rate}",
            f"当前位置           = {self.engine.position():.2f}s",
        ]

        # Inspect the lyric widget actually on screen. Loaded rows alone do not
        # prove that the independent window displayed the current cue.
        import hashlib
        import json
        window = o._lyric_win
        rendered = getattr(window, "_line1", "")
        visible = bool(window and window.isVisible() and window.windowOpacity() > 0)
        ink_pixels = 0
        if visible:
            from PySide6.QtGui import QImage
            # Only the diagnostic command renders a copy of our transparent
            # lyric widget. No desktop/window behind the player is captured.
            bitmap = window.grab().toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            if not bitmap.isNull():
                ink_pixels = sum(a >= 64 for a in bitmap.constBits()[3::4])
        receipt = {
            "observed_at": time.time(),
            "version": __version__,
            "song_id": snap.song_id,
            "position_s": snap.raw_position,
            "clock_known": snap.position_ready,
            "playing": snap.is_playing,
            "cue": getattr(window, "_cue", None),
            "visible": visible,
            "ink_pixels": ink_pixels,
            "line_sha256": hashlib.sha256(rendered.encode("utf8")).hexdigest() if rendered else None,
        }
        lines.append("lyric_display=" + json.dumps(receipt))
        lines.append("====================")
        for ln in lines:
            log.info(ln)

    # ------------------------------------------------------------ 退出
    def _reset_positions(self, which: str = "island") -> None:
        """把窗口移回屏幕顶部中间（设置页三个"移回"按钮的统一实现）。"""
        ov = self.overlay
        if ov is None:
            return
        if which == "lyric" and not CONFIG.get("lyric.follow", True):
            win = ov._ensure_lyric_window()
            if win is not None:
                try:
                    win.reset_position()
                except Exception as exc:
                    log.debug("重置歌词窗位置失败: %r", exc)
            return
        # 灵动岛 / 唱片窗（唱片窗已移除，保留分支兼容旧按钮）
        try:
            # `_default_position(w, h)` 需要尺寸：先按当前目标宽度算，
            # 再**写进配置**。只 move() 不写配置的话，紧接着的 apply_config()
            # 会按旧坐标把窗口挪回去 —— 这就是按钮"点了没反应"的原因。
            from .config import CONFIG as _C
            w = int(ov._target_width())
            h = int(_C.get("window.height", ov.height()))
            x, y = ov._default_position(w, h)
            _C.set("window.x", int(x), save=False)
            _C.set("window.y", int(y), save=False)
            _C.save()
            ov.apply_config()
            # apply_config 可能按封面/音频条间距把窗口扩宽；旧的目标宽度
            # 已不再等于最终可见宽度，不能继续使用上面计算的左坐标。
            screen = ov.screen() or QGuiApplication.primaryScreen()
            if screen is not None:
                area = screen.availableGeometry()
                center = area.left() + area.width() / 2.0
                if getattr(ov, '_expanded', False):
                    local_center = ov.width() / 2.0
                else:
                    visible_width = ov._capsule_width()
                    local_center = ov._capsule_x(visible_width) + visible_width / 2.0
                x = round(center - local_center)
                y = area.top() + ov.TOP_MARGIN
            ov.move(int(x), int(y))
            ov._remember_center()
            ov._save_position()
            ov._config_show = True
            try:
                ov.show()
            finally:
                ov._config_show = False
            ov._sync_lyric_window()
            log.info("已把灵动岛移回顶部中间: (%d, %d)", x, y)
        except Exception as exc:
            log.info("重置灵动岛位置失败: %r", exc)

    def _reset_pos(self) -> tuple[int, int]:
        """重置之后的 (x, y)，供设置面板回填 X/Y 输入框。"""
        ov = self.overlay
        try:
            return int(ov.x()), int(ov.y())
        except Exception:
            return 0, 0

    def quit(self) -> None:
        self._shutdown()
        self.app.quit()

    def _shutdown(self) -> None:
        if self._shutting_down:
            return
        self._shutting_down = True
        self.app.removeNativeEventFilter(self.hotkey)
        self.hotkey.unregister()
        self.engine.close()
        if hasattr(self, '_ui_watchdog'):
            self._ui_watchdog.close()
        # 还原系统计时精度（与 __init__ 里的 timeBeginPeriod(1) 配对）
        if getattr(self, "_timer_res_raised", False):
            try:
                ctypes.windll.winmm.timeEndPeriod(1)
            except Exception as exc:
                log.debug("忽略异常（app）: %r", exc)
            self._timer_res_raised = False
        try:
            self.overlay._save_position()
            CONFIG.save()
        except Exception as exc:
            log.debug("忽略异常（app）: %r", exc)
        # 释放频谱采集：不关的话 WASAPI 环回会话会留在音频引擎里，
        # 反复启停程序会累积多个采集流。
        try:
            for ov in (self.overlay, self._second):
                if ov is not None:
                    ov.release_resources()
            from PySide6.QtWidgets import QApplication
            for window in QApplication.topLevelWidgets():
                window.hide()
        except Exception as exc:
            log.debug("忽略异常（app）: %r", exc)
        self.tray.hide()
        from . import ncm_console, netease_state
        try:
            netease_state.stop()
        finally:
            ncm_console.stop_owned_service()


def main(argv: list[str] | None = None, *, instance_acquired: bool = False) -> int:
    parser = argparse.ArgumentParser(prog="NeteaseFloat", add_help=True)
    parser.add_argument("--minimized", action="store_true",
                        help="启动后隐藏悬浮窗，仅驻留托盘（开机自启用）")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    parser.add_argument("--reset-position", action="store_true",
                        help="把悬浮窗位置重置到右下角")
    parser.add_argument("--diagnose", action="store_true",
                        help="启动后输出窗口诊断信息（排查悬浮窗不显示的问题）")
    parser.add_argument("--probe-playstate", nargs="?", type=float, const=20.0,
                        default=None, metavar="SECONDS",
                        help="播放状态识别自测：采样若干秒，期间暂停网易云即可验证")
    parser.add_argument("--probe-memory", action="store_true",
                        help="只读定位网易云的播放位置字段并连续读取（验证内存方式）")
    args = parser.parse_args(argv)

    setup_logging(args.verbose or args.diagnose)

    # 自测模式：纯命令行，不开界面。
    # 打包成 GUI 程序后没有控制台，所以结果主要看日志文件。
    if args.probe_playstate is not None:
        from .playstate_probe import run as probe_run
        print("正在采样，请在此期间暂停网易云…")
        print(f"（结果同时写入日志: {log_path()}）")
        n = probe_run(float(args.probe_playstate))
        print(f"\n完成：捕捉到 {n} 次状态变化 -> {log_path()}")
        return 0

    # 单实例检查要放在写"启动"日志**之前**。
    # 否则重复启动时会先记一条"启动"，再被互斥体挡掉，
    # 日志里看起来像启动了两次（排查时极具误导性 —— 实际踩过）。
    if not instance_acquired and not _acquire_single_instance():
        return 0

    from .crash_log import install_crash_logging
    install_crash_logging(log_path().parent)
    log.info("NeteaseFloat 启动 %s", __version__)

    if args.reset_position:
        CONFIG.reset_window()

    # 高分屏适配
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    app = QApplication(sys.argv[:1])
    app.setApplicationName("NeteaseFloat")
    app.setApplicationDisplayName("网易云歌词悬浮窗")
    app.setQuitOnLastWindowClosed(False)   # 关掉悬浮窗不等于退出

    # 单实例检查已经在本函数开头做过（那里更早，能避免日志里出现误导性的
    # "启动"记录），这里不再重复。

    start_minimized = args.minimized or bool(CONFIG.get("behavior.start_minimized", True))
    controller = Application(app, start_minimized=start_minimized)
    app.aboutToQuit.connect(controller._shutdown)
    log.info("进入事件循环")

    if args.diagnose:
        QTimer.singleShot(3500, controller.dump_diagnostics)

    try:
        code = app.exec()
    finally:
        controller._shutdown()
    log.info("退出，代码 %d", code)
    return code
