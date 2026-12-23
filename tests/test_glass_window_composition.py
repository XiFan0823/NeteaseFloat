"""Exercise the glass capture path without creating native capture sessions."""

import os
from ctypes import wintypes
from pathlib import Path
import sys
import tempfile
import threading
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QImage

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, NETEASEFLIGHT_HOME=home):
    from nf.ui import glass_backdrop as glass


def pixel(layer, x, y):
    return QColor(layer, x % 256, y % 256)


def texture(layer, area):
    left, top, right, bottom = area
    image = QImage(right - left, bottom - top, QImage.Format_RGB32)
    for y in range(top, bottom):
        for x in range(left, right):
            image.setPixelColor(x - left, y - top, pixel(layer, x, y))
    return image


def desktop_fixture(windows):
    desktop = object.__new__(glass._WindowsDesktop)
    desktop._window_pool = SimpleNamespace(request_batch=Mock(return_value={}))
    desktop._window_image = None
    desktop._recent_windows = {}
    desktop._wallpaper_hosts = Mock(return_value=())
    desktop._underlying_windows = Mock(return_value=windows)
    desktop._window_bounds = Mock(side_effect=lambda hwnd, *_: windows[hwnd][1])
    desktop._window_dc_patch = Mock(return_value=None)
    desktop.composited = SimpleNamespace(poll=Mock(), request_batch=Mock(return_value={}))

    def class_name(hwnd, buffer, _capacity):
        buffer.value = windows[hwnd][0]
        return len(buffer.value)

    desktop.user = SimpleNamespace(GetClassNameW=class_name, GetShellWindow=lambda: 0)
    return desktop


def test_padded_patches_composite_only_the_visible_fragments():
    # Physical screen coordinates can be negative on a secondary monitor.
    bounds = (-30, 40, -22, 46)
    top = (10, 110, (-35, 38, -26, 43), (-30, 40, -26, 43))
    lower = (20, 120, (-28, 41, -15, 45), (-28, 41, -22, 45))
    shell = (30, 130, (-100, 0, 100, 100), bounds)
    windows = {
        hwnd: (name, (pid, wintypes.RECT(*origin), visible))
        for (hwnd, pid, origin, visible), name in (
            (top, 'TopApp'), (lower, 'LowerApp'), (shell, 'WorkerW')
        )
    }
    desktop = desktop_fixture(windows)
    padded_top = (-33, 39, -24, 45)
    padded_lower = (-29, 39, -19, 46)
    desktop._window_pool.request_batch.return_value = {
        top: SimpleNamespace(area=padded_top, image=texture(top[0], padded_top)),
        lower: SimpleNamespace(area=padded_lower, image=texture(lower[0], padded_lower)),
    }
    desktop._window_dc_patch.return_value = texture(shell[0], bounds)
    image = desktop.capture(glass._Request(0, 1, bounds, 1.0, window_capture=True))

    targets, = desktop._window_pool.request_batch.call_args.args
    assert tuple(targets) == (top, lower), targets
    desktop._window_dc_patch.assert_called_once_with(shell)
    assert desktop.used_window_capture and not desktop.used_dxgi
    assert (image.width(), image.height()) == (8, 6)
    for y in range(40, 46):
        for x in range(-30, -22):
            layer = shell[0]
            if x < -26 and y < 43:
                layer = top[0]
            elif x >= -28 and 41 <= y < 45:
                layer = lower[0]
            assert image.pixelColor(x + 30, y - 40) == pixel(layer, x, y), (x, y, layer)


def test_pure_desktop_uses_the_shell_patch_without_wgc():
    bounds = (14, 20, 18, 23)
    shell = (30, 130, (0, 0, 100, 100), bounds)
    desktop = desktop_fixture({30: ('Progman', (130, wintypes.RECT(*shell[2]), bounds))})
    wallpaper = texture(shell[0], bounds)
    desktop._window_dc_patch.return_value = wallpaper

    image = desktop.capture(glass._Request(0, 1, bounds, 1.0, window_capture=True))

    targets, = desktop._window_pool.request_batch.call_args.args
    assert not targets
    desktop._window_dc_patch.assert_called_once_with(shell)
    assert not desktop.used_window_capture and not desktop.used_dxgi
    assert image == wallpaper.convertToFormat(image.format())


def test_production_sample_keeps_the_overlay_recordable():
    viewport = glass._Viewport(7, 100, 100, 1.0, (0, 0, 600, 500))
    desktop = SimpleNamespace(viewport=Mock(return_value=viewport), affinity=Mock(), set_affinity=Mock())
    provider = SimpleNamespace(
        _desktop=desktop, _overlay=SimpleNamespace(isVisible=lambda: True),
        _wanted=QRectF(0, 0, 180, 60), _capture_rect=QRectF(0, 0, 180, 60),
        _live_hwnd=None, _affinity_before=None, _generation=0, _outline=(), _moving_until=0.0,
        _stopped=threading.Event(), _capture_state=threading.Condition(),
        _worker=object(), _desired_request=None,
    )
    provider._sync_capture_affinity = MethodType(glass.GlassBackdrop._sync_capture_affinity, provider)
    for config, build, wants_window_capture in (
        ({}, 22631, True),
        ({'window.liquid_glass_realtime': False}, 22631, False),
        ({}, 18362, False),
    ):
        with patch.object(glass, 'CONFIG', config), patch.object(
            glass.sys, 'getwindowsversion', return_value=SimpleNamespace(build=build), create=True
        ):
            glass.GlassBackdrop._sample(provider)
        assert not provider._desired_request.live
        assert provider._desired_request.window_capture is wants_window_capture
    desktop.affinity.assert_not_called()
    desktop.set_affinity.assert_not_called()


def test_short_missing_frames_reuse_only_recent_pixels_from_the_same_window_and_crop():
    bounds = (14, 20, 18, 23)
    origin = (0, 0, 100, 100)
    hwnd, pid = 10, 110
    windows = {hwnd: ('App', (pid, wintypes.RECT(*origin), origin))}
    desktop = desktop_fixture(windows)
    area = (10, 18, 18, 24)
    frame = SimpleNamespace(area=area, image=texture(80, area))
    request = glass._Request(0, 1, bounds, 1.0, window_capture=True)
    with patch.object(glass.time, 'monotonic', return_value=100.0) as clock:
        desktop._window_pool.request_batch.return_value = {(hwnd, pid, origin, bounds): frame}
        original = desktop.capture(request)
        assert original.pixelColor(0, 0) == pixel(80, bounds[0], bounds[1])

        desktop._window_pool.request_batch.return_value = {}
        for now in (100.050, 100.160):
            clock.return_value = now
            assert desktop.capture(request) == original
        clock.return_value = 100.220
        assert desktop.capture(request).pixelColor(0, 0).alpha() == 0, 'stale pixels were reused'

        desktop._window_pool.request_batch.return_value = {(hwnd, pid, origin, bounds): frame}
        assert desktop.capture(request) == original
        desktop._window_pool.request_batch.return_value = {}
        partially_covered = glass._Request(0, 1, (17, 20, 20, 23), 1.0, window_capture=True)
        assert desktop.capture(partially_covered).pixelColor(0, 0).alpha() == 0

        windows[hwnd] = ('ReplacementApp', (pid + 1, wintypes.RECT(*origin), origin))
        assert desktop.capture(request).pixelColor(0, 0).alpha() == 0, 'same HWND reused another process snapshot'


def test_moving_window_keeps_glass_when_printwindow_returns_a_blank_frame():
    bounds = (14, 20, 18, 23)
    origin = (0, 0, 100, 100)
    hwnd, pid = 10, 110
    windows = {hwnd: ('App', (pid, wintypes.RECT(*origin), origin))}
    desktop = desktop_fixture(windows)
    padded_area = (10, 17, 23, 27)
    request = glass._Request(0, 1, bounds, 1.0, window_capture=True)
    desktop._window_pool.request_batch.return_value = {
        (hwnd, pid, origin, bounds): SimpleNamespace(area=padded_area, image=texture(80, padded_area)),
    }

    with patch.object(glass.time, 'monotonic', return_value=100.0) as clock:
        before = desktop.capture(request).pixelColor(0, 0)
        assert before == pixel(80, 14, 20)

        moved = (2, 1, 102, 101)
        windows[hwnd] = ('App', (pid, wintypes.RECT(*moved), moved))
        desktop._window_pool.request_batch.return_value = {}
        blank_pixels = b'\x00\x00\x00\xff' * 12
        desktop.composited.request_batch.return_value = {(hwnd, pid, moved, bounds): (bounds, blank_pixels)}
        clock.return_value = 100.050
        during = desktop.capture(request).pixelColor(0, 0)
        assert during == pixel(80, 12, 19), (before.getRgb(), during.getRgb())

        clock.return_value = 100.250
        expired = desktop.capture(request).pixelColor(0, 0)
        assert expired.alpha() == 0, ('retained pixels expired but the blank frame was painted', expired.getRgb())


if __name__ == '__main__':
    test_padded_patches_composite_only_the_visible_fragments()
    test_pure_desktop_uses_the_shell_patch_without_wgc()
    test_production_sample_keeps_the_overlay_recordable()
    test_short_missing_frames_reuse_only_recent_pixels_from_the_same_window_and_crop()
    test_moving_window_keeps_glass_when_printwindow_returns_a_blank_frame()
    print('PASS padded WGC patches, occlusion, shell fallback, recording-safe requests and bounded frame reuse')
