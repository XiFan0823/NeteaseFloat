"""Isolate synchronous PrintWindow calls from the renderer and desktop sampler."""

import ctypes
import queue
import struct
import subprocess
import sys
import threading
import time
from ctypes import wintypes as wt
from pathlib import Path


_COMMAND = struct.Struct('<QI8i')
_LENGTH = struct.Struct('<I')
_MAX_WINDOW_PIXELS = 8_400_000
_MAX_PATCH_PIXELS = 3_500_000
_TIMEOUT = .65
_INTERVAL = .016
_MAX_AGE = .65
_EMPTY_RETRY = .25
_WALLPAPER_JUMP_HOLD = .24
_WALLPAPER_JUMP_LEVEL = 32
_OPAQUE_BLACK = b'\x00\x00\x00\xff'
_BLACK_TILE = _OPAQUE_BLACK * 4096


def _empty_surface(data: bytes) -> bool:
    """Check BGRA pixels without constructing a second image each frame."""
    if not data.startswith(_OPAQUE_BLACK):
        return False
    size = len(data)
    tile_size = len(_BLACK_TILE)
    if size <= tile_size:
        return data.startswith(memoryview(_BLACK_TILE)[:size])
    # Check both edges first, then the interior. The last tile can overlap.
    if not data.endswith(_BLACK_TILE):
        return False
    return all(data.startswith(_BLACK_TILE, offset)
               for offset in range(0, size - tile_size, tile_size))


class CompositedCapture:
    """One in-flight patch, with a deadline and a short cache per visible window."""

    def __init__(self, on_update=None, wallpaper_region=None):
        self._process = None
        self._output = None
        self._pending = None
        self._pending_wallpaper_region = None
        self._cache = {}
        self._failed = {}
        self._next_request = 0.0
        self._last_window = None
        self._on_update = on_update
        self._wallpaper_region = wallpaper_region
        self._wallpaper_jumps = {}

    @property
    def waiting(self):
        return self._pending is not None

    def _start(self):
        if getattr(sys, 'frozen', False):
            # Launch the binary pipe worker, never a second GUI bootloader.
            cmd = [str(Path(sys.executable).with_name('NeteaseFloat-Glass.exe'))]
        else:
            cmd = [sys.executable, '-I', '-u', str(Path(__file__).resolve())]
        self._process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        self._output = queue.Queue(maxsize=1)
        threading.Thread(target=self._read, args=(self._process.stdout, self._output, self._on_update),
                         daemon=True, name='nf-glass-print-window').start()

    @staticmethod
    def _read(pipe, results, on_update):
        with pipe:
            try:
                while (header := pipe.read(_LENGTH.size)):
                    size, = _LENGTH.unpack(header)
                    if size > _MAX_PATCH_PIXELS * 4:
                        break
                    data = pipe.read(size)
                    if len(data) != size:
                        break
                    results.put_nowait(data)
                    if on_update is not None:
                        on_update()
            except (OSError, struct.error, queue.Full):
                pass

    def poll(self):
        if not self.waiting:
            return
        key, area, deadline = self._pending
        region = self._pending_wallpaper_region
        now = time.perf_counter()
        try:
            data = self._output.get_nowait()
        except queue.Empty:
            if now < deadline and self._process.poll() is None:
                return
            data = b''
            self.close()
        self._pending = None
        self._pending_wallpaper_region = None
        left, top, right, bottom = area
        if len(data) == (right - left) * (bottom - top) * 4:
            if _empty_surface(data):
                # An empty layered window can succeed forever. Do not ask
                # DWM to capture the same blank surface every refresh.
                self._failed[key] = now + _EMPTY_RETRY
                return
            if region is not None and self._hold_wallpaper_jump(key, area, region, now, data):
                return
            if len(self._cache) >= 3 and key not in self._cache:
                evicted = min(self._cache, key=lambda item: self._cache[item][0])
                del self._cache[evicted]
                self._wallpaper_jumps.pop(evicted, None)
            self._cache[key] = (now, area, data)
        else:
            self._failed[key] = now + 2.0

    def _hold_wallpaper_jump(self, key, area, region, now, data):
        # WorkerW sometimes emits short, fully opaque flashes. Compare only
        # fresh replies for the same source and crop, never cached reads.
        old = self._cache.get(key)
        if old is None or old[1] != area or now - old[0] >= _MAX_AGE:
            self._wallpaper_jumps.pop(key, None)
            return False
        left, top, right, _ = area
        stride = right - left
        x, y, r, b = region
        width, height = r - x, b - y
        previous = old[2]
        difference = 0
        strong_points = peak = 0
        for row in (1, 2, 3):
            start = (y - top + height * row // 4) * stride + x - left
            for col in (1, 3, 5, 7):
                offset = (start + width * col // 8) * 4
                delta = max(abs(data[offset+k] - previous[offset+k]) for k in range(3))
                difference += delta
                strong_points += delta >= _WALLPAPER_JUMP_LEVEL
                peak = max(peak, delta)
        # In a narrow lens a visible flash can affect only one side, with
        # most of the sample still showing a similar part of the wallpaper.
        if difference >= 12 * _WALLPAPER_JUMP_LEVEL or (strong_points >= 3 and peak >= 96):
            since = self._wallpaper_jumps.setdefault(key, now)
            if now - since < _WALLPAPER_JUMP_HOLD:
                return True
        self._wallpaper_jumps.pop(key, None)
        return False

    def request(self, hwnd, pid, origin, area):
        target = (hwnd, pid, origin, area)
        return self.request_batch((target,)).get(target)

    def request_batch(self, targets):
        """Return cached patches and schedule one refresh for the visible targets."""
        targets = list(dict.fromkeys(targets))
        now = time.perf_counter()
        patches = {}
        for target in targets:
            old = self._cache.get(target[:3])
            if old is not None and now - old[0] < _MAX_AGE:
                left, top, right, bottom = old[1]
                x, y, r, b = target[3]
                if left <= x < r <= right and top <= y < b <= bottom:
                    patches[target] = old[1], old[2]
        if targets and not self.waiting and now >= self._next_request:
            self._submit_next(targets, now)
        return patches

    def _submit_next(self, targets, now):
        self._failed = {key: end for key, end in self._failed.items() if end > now}
        # Start after the most recent dispatch so a window with no readable DC
        # cannot take every slot ahead of the other visible windows.
        for index, target in enumerate(targets):
            if target[:2] == self._last_window:
                targets = targets[index + 1:] + targets[:index + 1]
                break
        target = next((target for target in targets if target[:3] not in self._failed), None)
        if target is None:
            return
        hwnd, pid, origin, area = target
        key = hwnd, pid, origin
        self._last_window = hwnd, pid
        # Only dispatch time throttles submissions. The response may have been
        # polled just now even though the full interval has already elapsed.
        self._next_request = now + _INTERVAL
        try:
            if self._process is None:
                self._start()
            self._process.stdin.write(_COMMAND.pack(hwnd, pid, *origin, *area))
            self._process.stdin.flush()
            self._pending = key, area, now + _TIMEOUT
            self._pending_wallpaper_region = (
                self._wallpaper_region(key, area) if self._wallpaper_region is not None else None
            )
        except (OSError, RuntimeError):
            self.close()
            self._failed[key] = now + 2.0

    def close(self):
        if self._process is not None:
            try:
                self._process.kill()
            except OSError:
                pass
            try:
                self._process.stdin.close()
            except OSError:
                pass
            self._process = None
        self._pending = None
        self._pending_wallpaper_region = None


class _BitmapInfo(ctypes.Structure):
    _fields_ = [('size', wt.DWORD), ('width', wt.LONG), ('height', wt.LONG),
                ('planes', wt.WORD), ('bits', wt.WORD), ('compression', wt.DWORD),
                ('image_size', wt.DWORD), ('xppm', wt.LONG), ('yppm', wt.LONG),
                ('colors', wt.DWORD), ('important', wt.DWORD), ('color', wt.DWORD)]


def _run():
    user = ctypes.WinDLL('user32')
    gdi = ctypes.WinDLL('gdi32')
    user.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
    user.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))  # Per-monitor DPI v2
    user.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user.PrintWindow.argtypes = [wt.HWND, wt.HDC, wt.UINT]
    gdi.CreateCompatibleDC.argtypes = [wt.HDC]
    gdi.CreateCompatibleDC.restype = wt.HDC
    gdi.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(_BitmapInfo), wt.UINT,
                                   ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
    gdi.CreateDIBSection.restype = wt.HBITMAP
    gdi.SelectObject.argtypes = [wt.HDC, wt.HANDLE]
    gdi.SelectObject.restype = wt.HANDLE
    gdi.DeleteObject.argtypes = [wt.HANDLE]
    gdi.DeleteDC.argtypes = [wt.HDC]
    gdi.GdiFlush.argtypes = []

    dc = gdi.CreateCompatibleDC(None)
    if not dc:
        return
    bitmap = original = None
    size = None

    def release_bitmap():
        nonlocal bitmap, original, size
        if original:
            gdi.SelectObject(dc, original)
        if bitmap:
            gdi.DeleteObject(bitmap)
        bitmap = original = size = None

    def capture(hwnd, pid, x, y, r, b, left, top, right, bottom):
        nonlocal bitmap, original, size, pixels
        current = wt.RECT()
        owner = wt.DWORD()
        if (not user.GetWindowRect(hwnd, ctypes.byref(current))
                or not user.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
                or owner.value != pid
                or (x, y, r, b) != (current.left, current.top, current.right, current.bottom)):
            return b''
        width, height = r - x, b - y
        patch_width, patch_height = right - left, bottom - top
        if not (x <= left < right <= r and y <= top < bottom <= b
                and width * height <= _MAX_WINDOW_PIXELS
                and patch_width * patch_height <= _MAX_PATCH_PIXELS):
            return b''
        if size != (width, height):
            release_bitmap()
            info = _BitmapInfo()
            info.size, info.width, info.height = 40, width, -height
            info.planes, info.bits = 1, 32
            pixels = ctypes.c_void_p()
            bitmap = gdi.CreateDIBSection(dc, ctypes.byref(info), 0,
                                          ctypes.byref(pixels), None, 0)
            if not bitmap or not pixels:
                release_bitmap()
                return b''
            original = gdi.SelectObject(dc, bitmap)
            if not original or original == ctypes.c_void_p(-1).value:
                original = None
                release_bitmap()
                return b''
            size = width, height

        stride, row_bytes = width * 4, patch_width * 4
        start = pixels.value + (top - y) * stride + (left - x) * 4
        rows = range(start, start + patch_height * stride, stride)
        # A successful PrintWindow can leave pixels untouched. Clear just the
        # crop so an empty frame cannot pass off old pixels as a fresh sample.
        for row in rows:
            ctypes.memset(row, 0, row_bytes)
        if not user.PrintWindow(hwnd, dc, 2):  # PW_RENDERFULLCONTENT
            return b''
        gdi.GdiFlush()
        data = bytearray(b''.join(ctypes.string_at(row, row_bytes) for row in rows))
        data[3::4] = b'\xff' * (patch_width * patch_height)
        return data

    pixels = ctypes.c_void_p()
    try:
        while (command := sys.stdin.buffer.read(_COMMAND.size)):
            data = capture(*_COMMAND.unpack(command))
            sys.stdout.buffer.write(_LENGTH.pack(len(data)))
            sys.stdout.buffer.write(data)
            sys.stdout.buffer.flush()
    finally:
        release_bitmap()
        gdi.DeleteDC(dc)


if __name__ == '__main__':
    _run()
