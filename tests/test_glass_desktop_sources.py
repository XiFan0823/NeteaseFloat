"""Verify which desktop layers supply the pixels underneath the glass."""

import os
from ctypes import wintypes
from pathlib import Path
from queue import Queue
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PySide6.QtGui import QColor, QImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, NETEASEFLIGHT_HOME=home):
    from nf.ui import glass_backdrop as glass


APP, SHELL, ANIMATED_WALLPAPER, WRONG_WINDOW_DC = (
    (20, 100, 205), (150, 75, 25), (30, 205, 95), (190, 22, 170),
)


def solid_crop(area, color):
    left, top, right, bottom = area
    image = QImage(right - left, bottom - top, QImage.Format_RGB32)
    image.fill(QColor(*color))
    return image


def desktop_fixture(z_order, windows, wallpaper_hosts):
    desktop = object.__new__(glass._WindowsDesktop)
    desktop._window_pool = SimpleNamespace(request_batch=Mock(return_value={}))
    desktop._window_image = None
    desktop._recent_windows = {}
    desktop._underlying_windows = Mock(return_value=z_order)
    desktop._wallpaper_hosts = Mock(return_value=wallpaper_hosts)
    wallpaper_hwnds = {hwnd for hwnd, *_ in wallpaper_hosts}

    def window_bounds(hwnd, _own_pid, area):
        _name, pid, bounds = windows[hwnd]
        if glass._intersection(bounds, area) is None:
            return None
        return pid, wintypes.RECT(*bounds), bounds

    def class_name(hwnd, buffer, _capacity):
        buffer.value = windows[hwnd][0]
        return len(buffer.value)

    def dc_patch(target):
        hwnd, _pid, _origin, area = target
        if hwnd in wallpaper_hwnds:
            return solid_crop(area, WRONG_WINDOW_DC)
        return solid_crop(area, APP if windows[hwnd][0] == 'NormalApp' else SHELL)

    def print_window(targets):
        red, green, blue = ANIMATED_WALLPAPER
        patches = {}
        for target in targets:
            if target[0] in wallpaper_hwnds:
                left, top, right, bottom = area = target[3]
                pixels = bytes((blue, green, red, 255)) * ((right - left) * (bottom - top))
                patches[target] = area, pixels
        return patches

    desktop.user = SimpleNamespace(GetClassNameW=class_name, GetShellWindow=lambda: 0)
    desktop._window_bounds = Mock(side_effect=window_bounds)
    desktop._window_dc_patch = Mock(side_effect=dc_patch)
    desktop.composited = SimpleNamespace(poll=Mock(), request_batch=Mock(side_effect=print_window))
    return desktop


class WallpaperCaptureTests(unittest.TestCase):
    def capture(self, desktop, area):
        return desktop.capture(glass._Request(0, 1, area, 1.0, window_capture=True))

    def test_zero_opacity_host_does_not_mask_the_rendered_wallpaper(self):
        area = (20, 30, 28, 34)
        bounds = (0, 0, 200, 100)
        renderer = (31, 131, bounds, (bounds,))
        windows = {
            10: ('NormalApp', 110, bounds),
            30: ('Progman', 130, bounds),
            31: ('WorkerW', 131, bounds),
        }
        desktop = desktop_fixture((10, 30, 31), windows, (renderer,))
        desktop._window_bounds = glass._WindowsDesktop._window_bounds.__get__(desktop)
        desktop.window_style = lambda hwnd, _: glass._WS_EX_LAYERED if hwnd == 10 else 0
        desktop.dwm = SimpleNamespace(DwmGetWindowAttribute=lambda *_: -1)
        desktop.user.IsWindowVisible = lambda _: True
        desktop.user.IsIconic = lambda _: False

        def window_pid(hwnd, out):
            out._obj.value = windows[hwnd][1]
            return 1

        def window_rect(_, out):
            out._obj.left, out._obj.top, out._obj.right, out._obj.bottom = bounds
            return True

        def layered_attributes(_, _color_key, out_alpha, out_flags):
            out_alpha._obj.value = opacity
            out_flags._obj.value = flags
            return readable

        desktop.user.GetWindowThreadProcessId = window_pid
        desktop.user.GetWindowRect = window_rect
        desktop.user.GetLayeredWindowAttributes = layered_attributes
        for readable, flags, opacity, expected in (
            (True, glass._LWA_ALPHA, 0, ANIMATED_WALLPAPER),
            (True, glass._LWA_ALPHA, 255, APP),
            (True, 1, 0, APP),   # Color-key flag alone does not imply zero opacity.
            (False, 0, 0, APP),  # Per-pixel layered windows can lack this attribute.
        ):
            with self.subTest(readable=readable, flags=flags, opacity=opacity):
                image = self.capture(desktop, area)
                self.assertEqual(image.pixelColor(4, 2).getRgb()[:3], expected)

    def test_layered_snap_preview_does_not_paint_its_black_print_window_margins(self):
        area = (20, 30, 28, 34)
        popup = (0, 0, 200, 60)
        shell = (0, 0, 200, 100)
        desktop = desktop_fixture((10, 30), {
            10: ('XamlExplorerHostIslandWindow', 110, popup),
            30: ('Progman', 130, shell),
        }, ())
        desktop.window_style = Mock(return_value=0x2800a8)
        # The preview controls leave a nonblack pixel in the crop, so the
        # ordinary all-black test cannot detect the erased alpha channel.
        pixels = b'\x1c\x1c\x1c\xff' + b'\x00\x00\x00\xff' * 31
        target = (10, 110, popup, area)
        desktop._window_dc_patch.return_value = None
        desktop.composited.request_batch.side_effect = (
            lambda targets: {target: (area, pixels)} if target in targets else {}
        )

        image = self.capture(desktop, area)

        self.assertEqual(image.pixelColor(4, 2).alpha(), 0)
        desktop._window_dc_patch.assert_not_called()
        desktop._window_pool.request_batch.assert_called_once_with([])
        desktop.composited.request_batch.assert_called_once_with([])

    def test_renderer_behind_shell_covers_only_the_unobstructed_desktop(self):
        area = (20, 30, 28, 34)
        desktop_bounds = (0, 0, 200, 100)
        app_bounds = (17, 20, 23, 35)
        renderer = (31, 131, desktop_bounds, ((18, 25, 48, 40),))
        windows = {
            10: ('NormalApp', 110, app_bounds),
            30: ('Progman', 130, desktop_bounds),
            31: ('WorkerW', renderer[1], desktop_bounds),
        }
        desktop = desktop_fixture((10, 30, 31), windows, (renderer,))
        image = self.capture(desktop, area)

        for x in range(8):
            self.assertEqual(image.pixelColor(x, 2).getRgb()[:3], APP if x < 3 else ANIMATED_WALLPAPER, x)
        desktop._window_dc_patch.assert_called_once_with((10, 110, app_bounds, (20, 30, 23, 34)))
        desktop.composited.request_batch.assert_called_once_with([(31, 131, desktop_bounds, area)])
        desktop._wallpaper_hosts.assert_called_once()

    def test_child_coverage_limits_wallpaper_to_its_monitor(self):
        area = (-4, 10, 6, 14)
        desktop_bounds = (-1600, 0, 1920, 1080)
        left = (21, 121, desktop_bounds, ((-1600, 0, 0, 900),))
        offscreen = (22, 122, desktop_bounds, ((100, 0, 1920, 1080),))
        windows = {
            20: ('WorkerW', 120, desktop_bounds),
            21: ('WorkerW', left[1], desktop_bounds),
            22: ('WorkerW', offscreen[1], desktop_bounds),
        }
        desktop = desktop_fixture((20, 21, 22), windows, (left, offscreen))
        image = self.capture(desktop, area)

        for x in range(10):
            self.assertEqual(image.pixelColor(x, 1).getRgb()[:3], ANIMATED_WALLPAPER if x < 4 else SHELL, x)
        desktop._window_dc_patch.assert_called_once_with((20, 120, desktop_bounds, area))
        desktop.composited.request_batch.assert_called_once_with([(21, 121, desktop_bounds, area)])

    def test_regions_of_one_wallpaper_host_share_the_same_cached_patch(self):
        area = (11, 4, 21, 8)
        origin = (0, 0, 200, 100)
        renderer = (31, 131, origin, ((0, 0, 15, 90), (16, 0, 200, 100)))
        windows = {30: ('Progman', 130, origin), 31: ('WorkerW', 131, origin)}
        desktop = desktop_fixture((30, 31), windows, (renderer,))
        render_patch = desktop.composited.request_batch
        cache = desktop.composited = glass.CompositedCapture()
        cache._output = Queue(maxsize=1)

        def submit(targets, now):
            first = targets[0]
            cache._pending = first[:3], first[3], now + 1
            cache._next_request = now + .016
            cache._output.put_nowait(render_patch([first])[first][1])

        cache._submit_next = Mock(side_effect=submit)
        with patch.object(glass.time, 'perf_counter', return_value=100.0) as now:
            self.capture(desktop, area)
            now.return_value = 100.001
            cache.poll()
            image = self.capture(desktop, area)

        for x in range(10):
            self.assertEqual(image.pixelColor(x, 2).getRgb()[:3], SHELL if x == 4 else ANIMATED_WALLPAPER, x)
        cache._submit_next.assert_called_once_with([(31, 131, origin, area)], 100.0)

    def test_traditional_wallpaper_still_comes_from_the_shell_dc(self):
        area = (21, 30, 27, 35)
        desktop_bounds = (0, 0, 200, 100)
        desktop = desktop_fixture((30,), {30: ('Progman', 130, desktop_bounds)}, ())

        image = self.capture(desktop, area)

        self.assertEqual(image, solid_crop(area, SHELL).convertToFormat(image.format()))
        desktop._window_dc_patch.assert_called_once_with((30, 130, desktop_bounds, area))
        desktop.composited.request_batch.assert_called_once_with([])

    def test_exiting_wallpaper_falls_back_past_the_empty_icon_host(self):
        area = (20, 30, 28, 34)
        bounds = (0, 0, 200, 100)
        renderer = (21, 131, bounds, (bounds,))
        desktop = desktop_fixture((20, 21, 30), {
            20: ('WorkerW', 130, bounds),
            21: ('WorkerW', 131, bounds),
            30: ('Progman', 130, bounds),
        }, (renderer,))
        desktop.user.GetShellWindow = lambda: 30
        desktop._window_dc_patch.side_effect = lambda target: (
            solid_crop(area, SHELL) if target[0] == 30 else None
        )

        self.assertEqual(self.capture(desktop, area).pixelColor(4, 2).getRgb()[:3],
                         ANIMATED_WALLPAPER)
        desktop._wallpaper_hosts.return_value = ()
        self.assertEqual(self.capture(desktop, area).pixelColor(4, 2).getRgb()[:3], SHELL)
        desktop._window_dc_patch.assert_called_once_with((30, 130, bounds, area))

    def test_discovery_uses_visible_foreign_children_and_refreshes_its_cache(self):
        desktop = object.__new__(glass._WindowsDesktop)
        desktop._wallpaper_cache = None
        desktop_bounds = (-1600, 0, 1920, 1080)
        shell_pid = 130
        windows = {
            10: ('NormalApp', 110, desktop_bounds),
            30: ('WorkerW', shell_pid, desktop_bounds),
            31: ('ExplorerIcons', shell_pid, desktop_bounds),
            32: ('WallpaperRenderer', 140, (-1610, -10, 0, 900)),
            33: ('HiddenRenderer', 140, (0, 0, 1920, 1080)),
            34: ('OffscreenRenderer', 140, (2000, 0, 2100, 1080)),
        }
        visible = set(windows) - {33}

        def class_name(hwnd, buffer, _capacity):
            buffer.value = windows[hwnd][0]
            return len(buffer.value)

        def window_pid(hwnd, output):
            output._obj.value = windows[hwnd][1]
            return 1

        def window_rect(hwnd, output):
            rect = output._obj
            rect.left, rect.top, rect.right, rect.bottom = windows[hwnd][2]
            return True

        def enum_children(hwnd, callback, parameter):
            self.assertEqual(hwnd, 30)
            for child in (31, 32, 33, 34):
                if not callback(child, parameter):
                    break
            return True

        desktop.user = SimpleNamespace(
            GetTopWindow=Mock(return_value=10),
            GetWindow=Mock(side_effect=lambda hwnd, _: {10: 30, 30: 0}[hwnd]),
            IsWindowVisible=lambda hwnd: hwnd in visible,
            GetClassNameW=class_name,
            GetWindowThreadProcessId=window_pid,
            GetWindowRect=window_rect,
            EnumChildWindows=Mock(side_effect=enum_children),
        )
        expected = ((30, shell_pid, desktop_bounds, ((-1600, 0, 0, 900),)),)
        with patch.object(glass.time, 'monotonic', return_value=100.0) as now:
            self.assertEqual(desktop._wallpaper_hosts(), expected)
            visible.remove(32)
            now.return_value = 100.2
            self.assertEqual(desktop._wallpaper_hosts(), expected)
            desktop.user.EnumChildWindows.assert_called_once()
            now.return_value = 100.4
            self.assertEqual(desktop._wallpaper_hosts(), ())
            self.assertEqual(desktop.user.EnumChildWindows.call_count, 2)


if __name__ == '__main__':
    unittest.main()
