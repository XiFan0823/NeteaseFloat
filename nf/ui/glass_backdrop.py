"""Bounded Windows desktop sampling for the glass renderer."""

import ctypes
import logging
import math
import os
import statistics
import sys
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass

from PySide6.QtCore import QObject, QRectF, QTimer, Qt, Signal
from PySide6.QtGui import QGuiApplication, QImage, QPainter

from ..config import CONFIG
from .background_contrast import BitmapInfo
from .colors import _srgb_to_linear
from .glass_window_capture import CompositedCapture
from .liquid_glass import GlassTexture, lens_outline, prepare_texture


_INTERVAL_MS = 16
_DXGI_WAIT_MS = 12
_STREAM_INTERVAL = .008
_HALO = 20.0
_SAMPLE_SPACING = .8
_MOVING_ATLAS_LIMIT = (160, 80)
_MOTION_SETTLE_S = 2 * _INTERVAL_MS / 1000
_MAX_PIXELS = 3_500_000
_MAX_AGE = 1.0
_GWL_EXSTYLE = -20
_WS_EX_LAYERED = 0x00080000
_WS_EX_NOREDIRECTIONBITMAP = 0x00200000
_LWA_ALPHA = 0x00000002
_SRCCOPY = 0x00CC0020
_CAPTUREBLT = 0x40000000
_EXCLUDE_FROM_CAPTURE = 0x11
_MAX_WINDOWS = 128
_MAX_WINDOW_WALK = 1024
_MAX_BLITS = 32
_DESKTOP_CLASSES = ('Progman', 'WorkerW')
_ENUM_WINDOWS = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


@dataclass(frozen=True)
class _Viewport:
    hwnd: int
    x: int
    y: int
    dpr: float
    desktop: tuple[int, int, int, int]

    def bounds(self, rect):
        left, top, right, bottom = self.desktop
        return (
            max(left, self.x + math.floor(rect.left() * self.dpr)),
            max(top, self.y + math.floor(rect.top() * self.dpr)),
            min(right, self.x + math.ceil(rect.right() * self.dpr)),
            min(bottom, self.y + math.ceil(rect.bottom() * self.dpr)),
        )

    def placement(self, bounds):
        left, top, right, bottom = bounds
        return QRectF((left - self.x) / self.dpr, (top - self.y) / self.dpr,
                      (right - left) / self.dpr, (bottom - top) / self.dpr)

    def lens(self, rect):
        return (self.x + rect.x() * self.dpr, self.y + rect.y() * self.dpr,
                rect.width() * self.dpr, rect.height() * self.dpr)


@dataclass(frozen=True)
class _Request:
    generation: int
    hwnd: int
    bounds: tuple[int, int, int, int]
    dpr: float
    blur: float = .55
    live: bool = False
    lens: tuple[float, float, float, float] | None = None
    strength: float = .55
    outline: tuple[tuple[float, float], ...] = ()
    moving: bool = False
    window_capture: bool = False

    def lens_in_crop(self):
        if self.lens is None:
            return None
        x, y, width, height = self.lens
        return QRectF((x - self.bounds[0]) / self.dpr, (y - self.bounds[1]) / self.dpr,
                      width / self.dpr, height / self.dpr)


class _WindowsDesktop:
    def __init__(self):
        self.on_frame = None
        self.composited = CompositedCapture(self._native_frame_ready, self._wallpaper_region)
        self.user = user = ctypes.WinDLL('user32')
        self.gdi = gdi = ctypes.WinDLL('gdi32')
        self.dwm = dwm = ctypes.WinDLL('dwmapi')
        user.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        user.ClientToScreen.restype = wintypes.BOOL
        user.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.window_style = getattr(user, 'GetWindowLongPtrW', user.GetWindowLongW)
        self.window_style.argtypes = [wintypes.HWND, ctypes.c_int]
        self.window_style.restype = ctypes.c_ssize_t
        user.GetLayeredWindowAttributes.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD),
                                                     ctypes.POINTER(wintypes.BYTE),
                                                     ctypes.POINTER(wintypes.DWORD)]
        user.GetLayeredWindowAttributes.restype = wintypes.BOOL
        user.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user.GetWindow.restype = wintypes.HWND
        user.GetTopWindow.argtypes = [wintypes.HWND]
        user.GetTopWindow.restype = wintypes.HWND
        user.EnumChildWindows.argtypes = [wintypes.HWND, _ENUM_WINDOWS, wintypes.LPARAM]
        user.EnumChildWindows.restype = wintypes.BOOL
        user.GetWindowDisplayAffinity.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowDisplayAffinity.restype = wintypes.BOOL
        user.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        user.SetWindowDisplayAffinity.restype = wintypes.BOOL
        user.GetShellWindow.argtypes = []
        user.GetShellWindow.restype = wintypes.HWND
        user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user.GetWindowRect.restype = wintypes.BOOL
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        user.IsWindowVisible.argtypes = [wintypes.HWND]
        user.IsWindowVisible.restype = wintypes.BOOL
        user.IsIconic.argtypes = [wintypes.HWND]
        user.IsIconic.restype = wintypes.BOOL
        user.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user.GetClassNameW.restype = ctypes.c_int
        user.GetWindowDC.argtypes = [wintypes.HWND]
        user.GetWindowDC.restype = wintypes.HDC
        user.GetDC.argtypes = [wintypes.HWND]
        user.GetDC.restype = wintypes.HDC
        user.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        dwm.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                             ctypes.c_void_p, wintypes.DWORD]
        dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi.CreateCompatibleDC.restype = wintypes.HDC
        gdi.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(BitmapInfo),
                                       wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
                                       wintypes.HANDLE, wintypes.DWORD]
        gdi.CreateDIBSection.restype = wintypes.HBITMAP
        gdi.SelectObject.argtypes = [wintypes.HDC, wintypes.HANDLE]
        gdi.SelectObject.restype = wintypes.HANDLE
        gdi.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int,
                              wintypes.DWORD]
        gdi.BitBlt.restype = wintypes.BOOL
        gdi.GdiFlush.argtypes = []
        gdi.GdiFlush.restype = wintypes.BOOL
        gdi.DeleteObject.argtypes = [wintypes.HANDLE]
        gdi.DeleteDC.argtypes = [wintypes.HDC]
        self._live_generation = None
        self._desktop_crop = None
        self._live_image = None
        self.used_dxgi = False
        self.used_window_capture = False
        self._window_pool = None
        self._window_image = None
        self._recent_windows = {}
        self._wallpaper_cache = None
        self._capture_lens = None

    def _native_frame_ready(self):
        callback = self.on_frame
        if callback is not None:
            callback()

    def _wallpaper_region(self, key, area):
        cached = self._wallpaper_cache
        if cached is None or not any(host[:3] == key for host in cached[1]):
            return None
        return _intersection(area, self._capture_lens) if self._capture_lens is not None else area

    def affinity(self, hwnd):
        value = wintypes.DWORD()
        if self.user.GetWindowDisplayAffinity(hwnd, ctypes.byref(value)):
            return value.value
        return None

    def set_affinity(self, hwnd, value):
        return bool(self.user.SetWindowDisplayAffinity(hwnd, value))

    def viewport(self, widget):
        hwnd = int(widget.winId())
        # The alpha surface is required both for the glass path and for capture
        # exclusion on the modern Windows compositor.
        if not self.window_style(hwnd, _GWL_EXSTYLE) & _WS_EX_LAYERED:
            return None
        origin = wintypes.POINT()
        if not self.user.ClientToScreen(hwnd, ctypes.byref(origin)):
            return None
        metrics = self.user.GetSystemMetrics
        x, y = metrics(76), metrics(77)
        desktop = (x, y, x + metrics(78), y + metrics(79))
        return _Viewport(hwnd, origin.x, origin.y, widget.devicePixelRatioF(), desktop)

    def _underlying_windows(self, overlay):
        user = self.user
        seen = {overlay}
        hwnd = overlay
        visible = 0
        for _ in range(_MAX_WINDOW_WALK):
            hwnd = user.GetWindow(hwnd, 2)  # GW_HWNDNEXT, below in z-order
            if not hwnd or hwnd in seen:
                break
            seen.add(hwnd)
            if user.IsWindowVisible(hwnd):
                yield hwnd
                visible += 1
                if visible >= _MAX_WINDOWS:
                    break
        shell = user.GetShellWindow()
        if shell and shell not in seen:
            yield shell

    def _wallpaper_hosts(self):
        """Find desktop hosts with visible renderers from another process.

        A WorkerW DC contains Explorer's static wallpaper, even when Wallpaper
        Engine paints a video into its child. PrintWindow on the *host* includes
        that child; capturing the child itself can return an empty surface.
        """
        now = time.monotonic()
        cached = self._wallpaper_cache
        if cached is not None and now - cached[0] < .35:
            return cached[1]
        user, hosts = self.user, []
        hwnd = user.GetTopWindow(None)
        seen = set()
        for _ in range(_MAX_WINDOW_WALK):
            if not hwnd or hwnd in seen:
                break
            seen.add(hwnd)
            name = ctypes.create_unicode_buffer(128)
            if user.IsWindowVisible(hwnd):
                user.GetClassNameW(hwnd, name, len(name))
            if name.value in _DESKTOP_CLASSES:
                owner, outer = wintypes.DWORD(), wintypes.RECT()
                user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                if owner.value and user.GetWindowRect(hwnd, ctypes.byref(outer)):
                    origin = outer.left, outer.top, outer.right, outer.bottom
                    coverage = []

                    @_ENUM_WINDOWS
                    def child(handle, _):
                        if user.IsWindowVisible(handle):
                            pid, rect = wintypes.DWORD(), wintypes.RECT()
                            user.GetWindowThreadProcessId(handle, ctypes.byref(pid))
                            if (pid.value and pid.value != owner.value
                                    and user.GetWindowRect(handle, ctypes.byref(rect))):
                                area = _intersection(origin, (rect.left, rect.top, rect.right, rect.bottom))
                                if area is not None and area not in coverage:
                                    coverage.append(area)
                        return True

                    user.EnumChildWindows(hwnd, child, 0)
                    if coverage:
                        hosts.append((hwnd, owner.value, origin, tuple(coverage)))
            hwnd = user.GetWindow(hwnd, 2)
        result = tuple(hosts)
        self._wallpaper_cache = now, result
        return result

    def _capture_sources(self, overlay, own_pid, area):
        desktop_inserted = False
        for hwnd in self._underlying_windows(overlay):
            info = self._window_bounds(hwnd, own_pid, area)
            if info is None:
                continue
            pid, origin, bounds = info
            name = ctypes.create_unicode_buffer(128)
            self.user.GetClassNameW(hwnd, name, len(name))
            if name.value in _DESKTOP_CLASSES and not desktop_inserted:
                desktop_inserted = True
                # Desktop icon hosts can span the entire virtual screen while
                # having no pixels here. Resolve the actual wallpaper first,
                # but only after every higher application has been composited.
                for host, host_pid, host_origin, coverage in self._wallpaper_hosts():
                    current = self._window_bounds(host, own_pid, area)
                    if current is None or current[0] != host_pid:
                        continue
                    rect = current[1]
                    if host_origin != (rect.left, rect.top, rect.right, rect.bottom):
                        self._wallpaper_cache = None
                        continue
                    for region in coverage:
                        overlap = _intersection(region, current[2])
                        if overlap is not None and _intersection(overlap, area) is not None:
                            yield host, host_pid, rect, overlap, 'wallpaper'
                # The icon host may have no pixels in this crop. When the
                # live wallpaper leaves, use the shell's desktop bitmap
                # before that empty host can claim the remaining desktop.
                shell = self.user.GetShellWindow()
                if shell and shell != hwnd:
                    backing = self._window_bounds(shell, own_pid, area)
                    if backing is not None:
                        yield shell, *backing, 'window'
            mode = 'window'
            if name.value == 'XamlExplorerHostIslandWindow':
                # Snap Layouts uses a very wide layered popup with transparent
                # margins. PrintWindow loses that alpha and can put a black
                # rectangle over the visible desktop while a drag is held.
                composited = _WS_EX_LAYERED | _WS_EX_NOREDIRECTIONBITMAP
                if self.window_style(hwnd, _GWL_EXSTYLE) & composited == composited:
                    mode = 'compositor'
            yield hwnd, pid, origin, bounds, mode

    def _window_bounds(self, hwnd, own_pid, area):
        user = self.user
        if not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd):
            return None
        pid = wintypes.DWORD()
        if not user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or pid.value == own_pid:
            return None
        rect = wintypes.RECT()
        if not user.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        if _intersection((rect.left, rect.top, rect.right, rect.bottom), area) is None:
            return None
        cloaked = wintypes.DWORD()
        get_attribute = self.dwm.DwmGetWindowAttribute
        if get_attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return None
        if self.window_style(hwnd, _GWL_EXSTYLE) & _WS_EX_LAYERED:
            alpha, flags = wintypes.BYTE(), wintypes.DWORD()
            # Some overlays stay WS_VISIBLE with an empty, screen-sized host.
            # A confirmed zero window opacity cannot hide any background.
            if (user.GetLayeredWindowAttributes(hwnd, None, ctypes.byref(alpha), ctypes.byref(flags))
                    and flags.value & _LWA_ALPHA and alpha.value == 0):
                return None
        frame = wintypes.RECT()
        if get_attribute(hwnd, 9, ctypes.byref(frame), ctypes.sizeof(frame)) != 0:
            frame = rect
        bounds = (max(rect.left, frame.left), max(rect.top, frame.top),
                  min(rect.right, frame.right), min(rect.bottom, frame.bottom))
        return pid.value, rect, bounds

    def _live_occlusions(self, request):
        user = self.user
        if self.affinity(request.hwnd) != _EXCLUDE_FROM_CAPTURE:
            return None
        occluded = []
        hwnd = user.GetTopWindow(None)
        for _ in range(_MAX_WINDOWS):
            if hwnd == request.hwnd:
                break
            if not hwnd:
                return None
            window = self._window_bounds(hwnd, None, request.bounds)
            if window is not None:
                overlap = _intersection(window[2], request.bounds)
                if overlap is not None:
                    occluded.append(overlap)
            hwnd = user.GetWindow(hwnd, 2)
        else:
            return None
        generation = request.hwnd, request.generation
        if generation != self._live_generation:
            self.close_live()
            # Wait for the first compositor frame with the new affinity.
            self.dwm.DwmFlush()
            self._live_generation = generation
        return tuple(occluded)

    def close_live(self):
        if self._desktop_crop is not None:
            self._desktop_crop.close()
            self._desktop_crop = None
        self._live_image = None

    def _copy_screen_dc(self, memory, request):
        user = self.user
        source = user.GetDC(None)
        if not source:
            return False
        left, top, right, bottom = request.bounds
        try:
            return bool(self.gdi.BitBlt(memory, 0, 0, right - left, bottom - top, source,
                                        left, top, _SRCCOPY | _CAPTUREBLT))
        finally:
            user.ReleaseDC(None, source)

    def _paint_underlay(self, memory, request):
        user, gdi = self.user, self.gdi
        own_pid = os.getpid()
        pid = wintypes.DWORD()
        if not user.GetWindowThreadProcessId(request.hwnd, ctypes.byref(pid)) or pid.value != own_pid:
            return [], [], [request.bounds]
        left, top, _, _ = request.bounds
        painted = []
        uncovered = [request.bounds]
        unavailable = []
        blits = 0
        for hwnd, pid, origin, bounds, mode in self._capture_sources(
                request.hwnd, own_pid, request.bounds):
            target = (hwnd, pid, (origin.left, origin.top, origin.right, origin.bottom),
                      _intersection(request.bounds, (origin.left, origin.top, origin.right, origin.bottom)
                                    if mode == 'wallpaper' else bounds))
            visible = [(area, _intersection(area, bounds)) for area in uncovered]
            if not any(overlap is not None for _, overlap in visible):
                continue
            source = user.GetWindowDC(hwnd) if mode == 'window' else None
            try:
                uncovered = []
                for area, overlap in visible:
                    if overlap is None or blits >= _MAX_BLITS:
                        uncovered.append(area)
                        continue
                    blits += 1
                    x, y, right, bottom = overlap
                    if source and gdi.BitBlt(memory, x - left, y - top, right - x, bottom - y,
                                             source, x - origin.left, y - origin.top, _SRCCOPY):
                        painted.append((overlap, target))
                    elif mode == 'compositor':
                        # The actual popup and desktop already show through
                        # the glass tint. Do not cover either with a snapshot.
                        unavailable.append((overlap, None))
                    else:
                        unavailable.append((overlap, target))
                    # A window still covers this area even when its pixels can't
                    # be read. Let the compositor show it through the material.
                    uncovered.extend(_subtract(area, overlap))
            finally:
                if source:
                    user.ReleaseDC(hwnd, source)
            if not uncovered or blits >= _MAX_BLITS:
                break
        return painted, unavailable, uncovered

    def capture(self, request, wait_ms=0):
        self.used_dxgi = False
        self.used_window_capture = False
        self.composited.poll()
        if request.lens is None:
            self._capture_lens = None
        else:
            x, y, w, h = request.lens
            self._capture_lens = (math.floor(x), math.floor(y), math.ceil(x+w), math.ceil(y+h))
        left, top, right, bottom = request.bounds
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0 or width * height > _MAX_PIXELS:
            return None
        if request.window_capture:
            return self._capture_windows(request)
        if self._window_pool is not None:
            self._window_pool.request_batch(())
        occluded = self._live_occlusions(request) if request.live else None
        if occluded is not None:
            if self._desktop_crop is None:
                from .glass_dxgi import DesktopCrop
                self._desktop_crop = DesktopCrop()
            desktop = self._desktop_crop.capture(request.bounds, wait_ms)
            if desktop is not None:
                self.used_dxgi = True
                cached = self._live_image
                if cached is not None:
                    old_key, old_pixels, old_image = cached
                    old_bounds, _, old_occlusions = old_key
                    if desktop is old_pixels and request.bounds == old_bounds:
                        occluded = tuple(dict.fromkeys((*old_occlusions, *occluded)))
                key = (request.bounds, request.dpr, occluded)
                if cached is not None and key == old_key and desktop == old_pixels:
                    return old_image
                image = QImage(desktop, width, height, width * 4, QImage.Format_RGB32)
                image = self._live_texture(image, request, occluded)
                self._live_image = key, desktop, image
                return image
        elif not request.live:
            self.close_live()
        gdi = self.gdi
        memory = bitmap = original = None
        try:
            memory = gdi.CreateCompatibleDC(None)
            if not memory:
                return None
            info = BitmapInfo()
            info.size, info.width, info.height = 40, width, -height
            info.planes, info.bits = 1, 32
            pixels = ctypes.c_void_p()
            bitmap = gdi.CreateDIBSection(memory, ctypes.byref(info), 0,
                                          ctypes.byref(pixels), None, 0)
            if not bitmap or not pixels:
                return None
            original = gdi.SelectObject(memory, bitmap)
            if not original or original == ctypes.c_void_p(-1).value:
                original = None
                return None
            live = occluded is not None and self._copy_screen_dc(memory, request)
            if not live:
                painted, unavailable, uncovered = self._paint_underlay(memory, request)
                if not painted and not unavailable:
                    image = QImage(1, 1, QImage.Format_ARGB32_Premultiplied)
                    image.fill(Qt.transparent)
                    return image
            gdi.GdiFlush()
            # The GDI image has no defined alpha. Make captured pixels opaque.
            data = bytearray(ctypes.string_at(pixels, width * height * 4))
        finally:
            if original:
                gdi.SelectObject(memory, original)
            if bitmap:
                gdi.DeleteObject(bitmap)
            if memory:
                gdi.DeleteDC(memory)
        data[3::4] = b'\xff' * (width * height)
        image = QImage(data, width, height, width * 4, QImage.Format_ARGB32_Premultiplied)
        if live:
            return self._live_texture(image, request, occluded)
        self._patch_unavailable(image, data, request, painted, unavailable, uncovered)
        return self._downsample(image, request.dpr)

    def _capture_windows(self, request):
        """Composite only the windows behind the island, without capture exclusion."""
        if self._window_pool is None:
            from .glass_wgc import WindowCapturePool
            self._window_pool = WindowCapturePool(on_update=self.on_frame)
        own_pid = os.getpid()
        uncovered = [request.bounds]
        layers, targets, composite_only = [], [], set()
        for hwnd, pid, origin, bounds, mode in self._capture_sources(
                request.hwnd, own_pid, request.bounds):
            fragments, remaining = [], []
            for area in uncovered:
                overlap = _intersection(area, bounds)
                if overlap is not None:
                    fragments.append(overlap)
                    remaining.extend(_subtract(area, overlap))
                else:
                    remaining.append(area)
            if not fragments:
                continue
            uncovered = remaining
            if mode == 'compositor':
                if not uncovered:
                    break
                continue
            target = (hwnd, pid, (origin.left, origin.top, origin.right, origin.bottom),
                      _intersection(request.bounds, (origin.left, origin.top, origin.right, origin.bottom)
                                    if mode == 'wallpaper' else bounds))
            layers.append((target, fragments))
            if mode == 'wallpaper':
                composite_only.add(target)
            name = ctypes.create_unicode_buffer(128)
            self.user.GetClassNameW(hwnd, name, len(name))
            if mode == 'window' and name.value not in (*_DESKTOP_CLASSES, 'Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
                targets.append(target)
            if not uncovered or len(layers) >= _MAX_BLITS:
                break
        patches = self._window_pool.request_batch(targets)
        self.used_window_capture = bool(patches)
        resolved, pending = {}, []
        for target, _ in layers:
            patch = patches.get(target)
            if patch is not None:
                resolved[target] = patch.area, patch.image
                continue
            image = None if target in composite_only else self._window_dc_patch(target)
            if image is not None:
                resolved[target] = target[3], image
            else:
                pending.append(target)
        # GDI-only/older Windows and not-yet-ready WGC sources remain bounded.
        # The round-robin helper avoids a slow window blocking all other sources.
        for target, (area, pixels) in self.composited.request_batch(pending).items():
            x, y, r, b = area
            # PrintWindow may report success with an untouched black buffer
            # while its source is inside Windows' move/size modal loop.
            if not _black_rect(pixels, r-x, x, y, area):
                resolved[target] = area, QImage(pixels, r-x, b-y, (r-x)*4, QImage.Format_RGB32).copy()
        # A dropped frame must not briefly remove the blur. Retain only a short
        # crop from the same HWND/PID/geometry, never pixels from the previous app.
        now = time.monotonic()
        recent = {key: item for key, item in self._recent_windows.items()
                  if now - item[0] <= .20}
        for target, _ in layers[:3]:
            key = target[:3]
            if target in resolved:
                recent[key] = now, resolved[target]
            else:
                hwnd, pid, origin = key
                for old_key, (stamp, (area, texture)) in tuple(recent.items()):
                    old_hwnd, old_pid, old_origin = old_key
                    if ((old_hwnd, old_pid) != (hwnd, pid)
                            or (old_origin[2]-old_origin[0], old_origin[3]-old_origin[1])
                            != (origin[2]-origin[0], origin[3]-origin[1])):
                        continue
                    dx, dy = origin[0]-old_origin[0], origin[1]-old_origin[1]
                    shifted = area[0]+dx, area[1]+dy, area[2]+dx, area[3]+dy
                    if _intersection(shifted, target[3]) == target[3]:
                        resolved[target] = shifted, texture
                        recent[key] = stamp, resolved[target]
                        break
        wanted_keys = {target[:3] for target, _ in layers[:3]}
        self._recent_windows = {key: item for key, item in recent.items() if key in wanted_keys}
        left, top, right, bottom = request.bounds
        image = QImage(right-left, bottom-top, QImage.Format_ARGB32_Premultiplied)
        image.fill(Qt.transparent)
        with QPainter(image) as painter:
            painter.setCompositionMode(QPainter.CompositionMode_Source)
            for target, fragments in layers:
                sample = resolved.get(target)
                if sample is None:
                    continue
                (x, y, _, _), texture = sample
                for l, t, r, b in fragments:
                    painter.drawImage(QRectF(l-left, t-top, r-l, b-t), texture,
                                      QRectF(l-x, t-y, r-l, b-t))
        image = self._downsample(image, request.dpr)
        if self._window_image is not None and image == self._window_image:
            return self._window_image
        self._window_image = image
        return image

    def _window_dc_patch(self, target):
        """Small compatibility crop used only until a native window stream is ready."""
        hwnd, _, origin, area = target
        left, top, right, bottom = area
        width, height = right-left, bottom-top
        source = memory = bitmap = original = None
        try:
            source = self.user.GetWindowDC(hwnd)
            memory = self.gdi.CreateCompatibleDC(None)
            if not source or not memory:
                return None
            info = BitmapInfo()
            info.size, info.width, info.height = 40, width, -height
            info.planes, info.bits = 1, 32
            pixels = ctypes.c_void_p()
            bitmap = self.gdi.CreateDIBSection(memory, ctypes.byref(info), 0,
                                              ctypes.byref(pixels), None, 0)
            if not bitmap or not pixels:
                return None
            original = self.gdi.SelectObject(memory, bitmap)
            if not original or original == ctypes.c_void_p(-1).value:
                original = None
                return None
            if not self.gdi.BitBlt(memory, 0, 0, width, height, source,
                                   left-origin[0], top-origin[1], _SRCCOPY):
                return None
            self.gdi.GdiFlush()
            data = bytearray(ctypes.string_at(pixels, width*height*4))
            data[3::4] = b'\xff' * (width*height)
            if _black_rect(data, width, left, top, area):
                return None
            return QImage(data, width, height, width*4, QImage.Format_RGB32).copy()
        finally:
            if original:
                self.gdi.SelectObject(memory, original)
            if bitmap:
                self.gdi.DeleteObject(bitmap)
            if memory:
                self.gdi.DeleteDC(memory)
            if source:
                self.user.ReleaseDC(hwnd, source)

    def _live_texture(self, image, request, occluded):
        # Remove foreground windows from the sampled pixels before blurring.
        # The visible part of the island can still use the live desktop frame.
        if occluded:
            image = image.convertToFormat(QImage.Format_ARGB32_Premultiplied)
            left, top, _, _ = request.bounds
            with QPainter(image) as painter:
                painter.setCompositionMode(QPainter.CompositionMode_Clear)
                for x, y, right, bottom in occluded:
                    painter.fillRect(x - left, y - top, right - x, bottom - y, Qt.transparent)
        return self._downsample(image, request.dpr)

    @staticmethod
    def _downsample(image, dpr):
        width, height = image.width(), image.height()
        spacing = max(1.0, dpr * _SAMPLE_SPACING)
        sample_width, sample_height = math.ceil(width / spacing), math.ceil(height / spacing)
        if (sample_width, sample_height) == (width, height):
            return image.copy()
        return image.scaled(sample_width, sample_height, Qt.IgnoreAspectRatio,
                            Qt.SmoothTransformation)

    def _patch_unavailable(self, image, data, request, painted, unavailable, uncovered):
        left, top, _, _ = request.bounds
        # Hardware-composited windows can return success with empty pixels.
        unavailable.extend((area, target) for area, target in painted
                           if _black_rect(data, image.width(), left, top, area))
        uncovered.extend(area for area, _ in unavailable)
        if not uncovered:
            return
        patches = self.composited.request_batch(target for _, target in unavailable if target is not None)
        with QPainter(image) as painter:
            painter.setCompositionMode(QPainter.CompositionMode_Clear)
            for x, y, right, bottom in uncovered:
                painter.fillRect(x - left, y - top, right - x, bottom - y, Qt.transparent)
            painter.setCompositionMode(QPainter.CompositionMode_SourceOver)
            for area, target in unavailable:
                patch = patches.get(target)
                if patch is None:
                    continue
                (px, py, pr, pb), pixels = patch
                if _black_rect(pixels, pr - px, px, py, area):
                    continue
                x, y, right, bottom = area
                source = QRectF(x - px, y - py, right - x, bottom - y)
                destination = QRectF(x - left, y - top, source.width(), source.height())
                texture = QImage(pixels, pr - px, pb - py, (pr - px) * 4, QImage.Format_RGB32)
                painter.drawImage(destination, texture, source)


def _black_rect(data, width, left, top, area):
    x, y, right, bottom = area
    row = b'\x00\x00\x00\xff' * (right - x)
    start = ((y - top) * width + x - left) * 4
    stop = start + (bottom - y) * width * 4
    return all(data[i:i + len(row)] == row for i in range(start, stop, width * 4))


def _intersection(first, second):
    left, top = max(first[0], second[0]), max(first[1], second[1])
    right, bottom = min(first[2], second[2]), min(first[3], second[3])
    return (left, top, right, bottom) if left < right and top < bottom else None


def _subtract(area, covered):
    left, top, right, bottom = area
    x, y, r, b = covered
    if top < y:
        yield left, top, right, y
    if b < bottom:
        yield left, b, right, bottom
    if left < x:
        yield left, y, x, b
    if r < right:
        yield r, y, right, b


def local_glass_luminance(backdrop, area, tint, lens_rect=None):
    """Read a small region of the existing glass texture in window coordinates."""
    if backdrop is None:
        return None
    source, placement = backdrop
    image = source.image
    if source.refracted is not None and lens_rect is not None:
        warp = source.lens.translated(placement.topLeft())
        if warp.adjusted(-.5, -.5, .5, .5).contains(lens_rect) and (
                lens_rect.adjusted(-.5, -.5, .5, .5).contains(warp)) and warp.contains(area):
            image, placement = source.refracted, warp
    if not placement.contains(area) or image.isNull():
        return None
    sx, sy = image.width() / placement.width(), image.height() / placement.height()
    samples = []
    for v in (.24, .50, .76):
        y = int((area.top() - placement.top() + area.height() * v) * sy)
        for u in (.10, .30, .50, .70, .90):
            x = int((area.left() - placement.left() + area.width() * u) * sx)
            color = image.pixelColor(x, y)
            r, g, b, alpha = color.getRgbF()
            if alpha >= .9:
                channels = (_srgb_to_linear(channel + (1.0 - channel) * tint)
                            for channel in (r, g, b))
                samples.append(sum(weight * value for weight, value in zip((.2126, .7152, .0722), channels)))
    return statistics.median(samples) if len(samples) >= 8 else None


class GlassBackdrop(QObject):
    """Return the latest screen-aligned frame without waiting for a capture."""

    _completed = Signal()

    def __init__(self, overlay):
        super().__init__(overlay)
        self._overlay = overlay
        self._desktop = None
        if sys.platform == 'win32' and QGuiApplication.platformName() == 'windows':
            try:
                self._desktop = _WindowsDesktop()
            except (OSError, AttributeError):
                logging.getLogger(__name__).exception('Desktop capture unavailable')
        self._capture_state = threading.Condition()
        self._capture_revision = 0
        if self._desktop is not None:
            self._desktop.on_frame = self._capture_updated
        self._desired_request = self._ready_frame = None
        self._notification_pending = False
        self._stopped = threading.Event()
        self._worker = None
        self._generation = 0
        self._live_hwnd = None
        self._affinity_before = None
        self._wanted = self._capture_rect = None
        self._moving_until = 0.0
        self._outline_path = None
        self._outline = ()
        self._frame_request = self._frame = None
        self._last_capture_at = 0.0
        self._backdrop_lightness = None
        self._dark_ink = False
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.PreciseTimer)
        self._timer.setInterval(_INTERVAL_MS)
        self._timer.timeout.connect(self._sample)
        self._kick = QTimer(self)
        self._kick.setSingleShot(True)
        self._kick.timeout.connect(self._sample)
        self._completed.connect(self._received, Qt.QueuedConnection)
        overlay.destroyed.connect(self.close)

    def image_for(self, rect: QRectF, capture_rect: QRectF | None = None, path=None
                  ) -> tuple[GlassTexture, QRectF] | None:
        """Place the frame in overlay-local coordinates and refresh in the background.

        A transition may request a larger future capture area while still
        displaying the smaller visible rect. Both rects are overlay-local.
        """
        if (self._desktop is None or self._stopped.is_set() or not rect.isValid()
                or not self._overlay.isVisible()):
            return None
        previous_capture = self._capture_rect
        now = time.monotonic()
        if capture_rect is None:
            self._moving_until = 0.0
        elif self._wanted is not None and rect != self._wanted:
            self._moving_until = now + _MOTION_SETTLE_S
        self._wanted = QRectF(rect)
        self._capture_rect = rect.united(capture_rect) if capture_rect is not None else self._wanted
        if path != self._outline_path:
            self._outline_path = path
            self._outline = lens_outline(path) if path is not None else ()
        if not self._timer.isActive():
            self._timer.start()
            self._request_soon()
        elif capture_rect is not None and not previous_capture.adjusted(-8, -8, 8, 8).contains(self._capture_rect):
            self._request_soon()
        request = self._frame_request
        if request is None or now - self._last_capture_at > _MAX_AGE:
            return None
        viewport = self._desktop.viewport(self._overlay)
        if viewport is None or viewport.hwnd != request.hwnd or viewport.dpr != request.dpr:
            return None
        left, top, right, bottom = viewport.bounds(rect)
        x0, y0, x1, y1 = request.bounds
        # During expansion the old crop can still cover the center. The
        # renderer clips the sample to its screen-aligned placement.
        if max(x0, left) >= min(x1, right) or max(y0, top) >= min(y1, bottom):
            return None
        return self._frame, viewport.placement(request.bounds)

    def _request_soon(self):
        self._kick.start(0)

    def geometry_changed(self):
        if self._timer.isActive():
            self._request_soon()

    def _sync_capture_affinity(self, hwnd):
        if hwnd != self._live_hwnd:
            if self._live_hwnd is not None and self._affinity_before is not None:
                self._desktop.set_affinity(self._live_hwnd, self._affinity_before)
            self._live_hwnd = hwnd
            self._affinity_before = None
            self._generation += 1
            if hwnd is not None:
                before = self._desktop.affinity(hwnd)
                if before is not None and self._desktop.set_affinity(hwnd, _EXCLUDE_FROM_CAPTURE):
                    self._affinity_before = before
        return self._affinity_before is not None

    def _sample(self):
        if self._stopped.is_set() or self._wanted is None:
            return
        active = getattr(self._overlay, '_liquid_glass_active', None)
        if (not self._overlay.isVisible() or (active is not None and not active())
                or CONFIG.get('window.liquid_glass_opacity', 1.0) <= 0.0):
            self.reset()
            return
        viewport = self._desktop.viewport(self._overlay)
        if viewport is None:
            self.reset()
            return
        bounds = viewport.bounds(self._capture_rect.adjusted(-_HALO, -_HALO, _HALO, _HALO))
        left, top, right, bottom = bounds
        if (right - left) * (bottom - top) > _MAX_PIXELS:
            bounds = viewport.bounds(self._wanted.adjusted(-_HALO, -_HALO, _HALO, _HALO))
            left, top, right, bottom = bounds
        if not (left < right and top < bottom) or (right - left) * (bottom - top) > _MAX_PIXELS:
            return
        use_window_stream = (CONFIG.get('window.liquid_glass_realtime', True)
                             and sys.getwindowsversion().build >= 19041)
        # The old desktop-duplication path required WDA_EXCLUDEFROMCAPTURE.
        # Capture underlying HWNDs instead so screen recorders can see the island.
        self._sync_capture_affinity(None)
        blur = CONFIG.get('window.liquid_glass_blur', .55)
        strength = CONFIG.get('window.liquid_glass_strength', .55)
        request = _Request(self._generation, viewport.hwnd, bounds, viewport.dpr,
                           blur, False, viewport.lens(self._wanted), strength, self._outline,
                           moving=time.monotonic() < self._moving_until,
                           window_capture=use_window_stream)
        try:
            if self._worker is None:
                worker = threading.Thread(target=self._work, daemon=True, name='nf-glass-backdrop')
                worker.start()
                self._worker = worker
            with self._capture_state:
                if request != self._desired_request:
                    self._desired_request = request
                    self._capture_state.notify()
        except RuntimeError:
            return

    def _capture_updated(self):
        # Native frame arrival wakes the sampler directly. Timed polling alone
        # adds another Windows timer quantum before the new pixels can be used.
        with self._capture_state:
            self._capture_revision += 1
            self._capture_state.notify()

    def _work(self):
        try:
            self._capture_loop()
        finally:
            self._desktop.close_live()
            self._desktop.composited.close()
            if self._desktop._window_pool is not None:
                self._desktop._window_pool.close(timeout=.75)

    def _capture_loop(self):
        previous_request = previous_image = None
        logged_error = False
        condition = self._capture_state
        while not self._stopped.is_set():
            with condition:
                request = self._desired_request
                revision = self._capture_revision
            if request is None:
                self._desktop.close_live()
                if self._desktop._window_pool is not None:
                    self._desktop._window_pool.request_batch(())
                self._desktop.composited.poll()
                with condition:
                    condition.wait_for(
                        lambda: self._desired_request is not None or self._stopped.is_set(),
                        timeout=.18 if self._desktop.composited.waiting else None,
                    )
                continue
            started = time.perf_counter()
            try:
                image = self._desktop.capture(request, _DXGI_WAIT_MS)
                if image is not None and not image.isNull():
                    self._last_capture_at = time.monotonic()
                    if request != previous_request or image != previous_image:
                        left, top, right, bottom = request.bounds
                        with condition:
                            desired = self._desired_request
                        if desired is None or desired.generation != request.generation:
                            continue
                        if desired != request:
                            # A newer contour is already queued. Keep fresh scene
                            # pixels, without spending a frame on an obsolete warp.
                            frame = prepare_texture(image, (right-left)/request.dpr,
                                                    (bottom-top)/request.dpr, request.blur)
                        else:
                            frame = prepare_texture(image, (right - left) / request.dpr,
                                                    (bottom - top) / request.dpr, request.blur,
                                                    request.lens_in_crop(), request.strength, request.outline,
                                                    atlas_limit=_MOVING_ATLAS_LIMIT if request.moving else None)
                        previous_request, previous_image = request, image
                        self._publish(request, frame)
                elif previous_request is not None and time.monotonic() - self._last_capture_at > _MAX_AGE:
                    previous_request = previous_image = None
                    self._publish(request, None)
            except Exception:
                if not logged_error:
                    logging.getLogger(__name__).exception('Desktop capture failed')
                    logged_error = True
            interval = (_STREAM_INTERVAL if self._desktop.used_dxgi or self._desktop.used_window_capture
                        else _INTERVAL_MS / 1000)
            remaining = interval - (time.perf_counter() - started)
            if remaining > 0:
                with condition:
                    condition.wait_for(
                        lambda: (self._desired_request != request or self._stopped.is_set()
                                 or self._capture_revision != revision),
                        timeout=remaining,
                    )

    def _publish(self, request, frame):
        with self._capture_state:
            wanted = self._desired_request
            if wanted is None or request.generation != wanted.generation or self._stopped.is_set():
                return
            self._ready_frame = request, frame
            if self._notification_pending:
                return
            self._notification_pending = True
        try:
            self._completed.emit()
        except RuntimeError:
            self._stopped.set()

    def _received(self):
        with self._capture_state:
            packet = self._ready_frame
            self._ready_frame = None
            self._notification_pending = False
        if packet is None or self._stopped.is_set():
            return
        request, frame = packet
        if request.generation != self._generation:
            return
        self._frame_request, self._frame = (request, frame) if frame is not None else (None, None)
        if frame is not None:
            self._update_lightness(request, frame.image)
        if self._overlay.isVisible():
            panel = getattr(self._overlay, '_quick_panel', None)
            playback_paint = getattr(self._overlay, '_glass_paints_on_playback_clock', None)
            if getattr(self._overlay, '_expand_anim', False) or (playback_paint and playback_paint()):
                return  # The existing animation clock already has a paint scheduled.
            dirty = self._wanted.toAlignedRect().adjusted(-2, -2, 2, 2)
            if panel is not None and panel.isVisible():
                panel.update(dirty.translated(-panel.x(), -panel.y()))
            else:
                self._overlay.update(dirty)

    @property
    def dark_ink(self):
        if self._backdrop_lightness is not None:
            tint = (CONFIG.get('window.liquid_glass_tint', .08)
                    * CONFIG.get('window.liquid_glass_opacity', 1.0))
            level = self._backdrop_lightness
            level += (255 - level) * tint
            self._dark_ink = level > (118 if self._dark_ink else 136)
        return self._dark_ink

    def _update_lightness(self, request, image):
        left, top, right, bottom = request.bounds
        width, height = (right - left) / request.dpr, (bottom - top) / request.dpr
        lens = request.lens_in_crop() or QRectF(0, 0, width, height)
        samples = []
        for v in (.25, .5, .75):
            for u in (.25, .5, .75):
                x = int((lens.left() + lens.width() * u) / width * image.width())
                y = int((lens.top() + lens.height() * v) / height * image.height())
                if not (0 <= x < image.width() and 0 <= y < image.height()):
                    continue
                color = image.pixelColor(x, y)
                if color.alpha() > 180:
                    samples.append((54 * color.red() + 183 * color.green() + 19 * color.blue()) / 256)
        if samples:
            self._backdrop_lightness = statistics.median(samples)

    def reset(self):
        """Drop queued results and stop sampling until another paint needs glass."""
        self._timer.stop()
        self._kick.stop()
        self._sync_capture_affinity(None)
        self._generation += 1
        self._wanted = self._capture_rect = None
        self._moving_until = 0.0
        self._outline_path = None
        self._outline = ()
        self._frame_request = self._frame = None
        with self._capture_state:
            self._desired_request = self._ready_frame = None
            self._capture_state.notify()

    def close(self):
        if self._stopped.is_set():
            return
        self.reset()
        self._stopped.set()
        with self._capture_state:
            self._capture_state.notify()
        # Native frame callbacks must finish before Python/Qt tear down. This
        # bounded wait happens only when the overlay is released, never on hide.
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(1.0)
