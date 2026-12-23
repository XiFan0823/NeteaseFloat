"""Per-window Windows Graphics Capture crops for the live glass background."""

import ctypes
import importlib.util
import logging
import sys
import threading
from ctypes import wintypes
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from time import perf_counter

from PySide6.QtCore import QRect
from PySide6.QtGui import QImage


_NATIVE = Path(__file__).resolve().parents[1] / 'native' / 'windows_capture.pyd'
_LIMIT = 3
_IDLE_SECONDS = 2.0
_RETRY_SECONDS = 2.0
_FIRST_FRAME_TIMEOUT = 1.25
_FRESH_SECONDS = 1.0
_SAMPLE_INTERVAL = .008
_SAMPLE_EARLY_TOLERANCE = .0015
_AREA_MARGIN = 32
_MAX_CROP_PIXELS = 3_500_000
_LOG = logging.getLogger(__name__)

_Bounds = tuple[int, int, int, int]
_Target = tuple[int, int, _Bounds, _Bounds]
_Key = tuple[int, int]


@dataclass(frozen=True)
class WindowPatch:
    area: _Bounds
    image: QImage
    serial: int
    captured_at: float


@dataclass(frozen=True)
class _Crop:
    outer: _Bounds
    frame: _Bounds
    area: _Bounds


@dataclass
class _Session:
    key: _Key
    crop: _Crop
    used_at: float
    deadline: float
    control: object = None
    patch: WindowPatch | None = None
    next_sample_at: float = 0.0
    ended: bool = False


def _contains(outer, inner):
    return outer[0] <= inner[0] < inner[2] <= outer[2] and outer[1] <= inner[1] < inner[3] <= outer[3]


def _union(first, second):
    return (min(first[0], second[0]), min(first[1], second[1]),
            max(first[2], second[2]), max(first[3], second[3]))


def _translate(rect, dx, dy):
    left, top, right, bottom = rect
    return left + dx, top + dy, right + dx, bottom + dy


def _pixels(rect):
    return (rect[2] - rect[0]) * (rect[3] - rect[1])


@lru_cache(maxsize=1)
def _load_native():
    # The distribution's high-level wrapper imports NumPy and OpenCV.
    spec = importlib.util.spec_from_file_location('windows_capture', _NATIVE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.NativeWindowsCapture


class _WindowsGeometry:
    def __init__(self):
        self.user = user = ctypes.WinDLL('user32')
        self.dwm = dwm = ctypes.WinDLL('dwmapi')
        user.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user.GetWindowRect.restype = wintypes.BOOL
        user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        dwm.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ]
        dwm.DwmGetWindowAttribute.restype = ctypes.c_long

    def read(self, hwnd, expected_pid):
        pid = wintypes.DWORD()
        if not self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or pid.value != expected_pid:
            return None
        rect = wintypes.RECT()
        if not self.user.GetWindowRect(hwnd, ctypes.byref(rect)):
            return None
        outer = rect.left, rect.top, rect.right, rect.bottom
        # DWMWA_EXTENDED_FRAME_BOUNDS is normally the size of the WGC frame.
        if self.dwm.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)) == 0:
            frame = rect.left, rect.top, rect.right, rect.bottom
            if _contains(outer, frame):
                return outer, frame
        return outer, outer


class WindowCapturePool:
    """Keep the most recent small crop for up to three visible windows."""

    def __init__(self, on_update=None):
        self._geometry = _WindowsGeometry() if sys.platform == 'win32' and _NATIVE.is_file() else None
        self._on_update = on_update
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = None
        self._wanted = {}
        self._requested_at = 0.0
        self._sessions = {}
        self._failed = {}
        self._serial = 0
        self._minimum_update_interval = 8 if self._geometry and sys.getwindowsversion().build >= 26100 else None
        self._closed = False

    @property
    def waiting(self):
        with self._lock:
            now = perf_counter()
            if self._closed or now - self._requested_at >= _IDLE_SECONDS:
                return False
            return any(self._failed.get(key, 0.0) <= now
                       and (key not in self._sessions or self._sessions[key].patch is None)
                       for key in self._wanted)

    def request_batch(self, targets) -> dict[_Target, WindowPatch]:
        """Return crops already available and schedule missing targets in priority order."""
        if self._geometry is None or self._closed:
            return {}
        now = perf_counter()
        with self._lock:
            backoff = self._failed.copy()
        requested = list(dict.fromkeys(targets))
        wanted = {}
        for hwnd, pid, origin, area in requested:
            key = hwnd, pid
            if backoff.get(key, 0.0) > now or not _contains(origin, area):
                continue
            if key in wanted:
                crop = wanted[key]
                union = _union(crop.area, area)
                if origin == crop.outer and _contains(crop.frame, union) and _pixels(union) <= _MAX_CROP_PIXELS:
                    wanted[key] = _Crop(crop.outer, crop.frame, union)
                continue
            if len(wanted) == _LIMIT or _pixels(area) > _MAX_CROP_PIXELS:
                continue
            bounds = self._geometry.read(hwnd, pid)
            if bounds and bounds[0] == origin and _contains(bounds[1], area):
                wanted[key] = _Crop(*bounds, area)

        with self._lock:
            if self._closed:
                return {}
            for key, crop in wanted.items():
                session = self._sessions.get(key)
                if session is not None and not session.ended:
                    session.used_at = now
                    previous_area = self._align_crop(session, crop)
                    if previous_area is not None and _contains(previous_area, crop.area):
                        continue
                    expanded = self._padded(crop)
                    if previous_area is not None:
                        # Hold the old crop while new coverage is in flight.
                        # Reverse motion can immediately reuse its pixels.
                        area = _union(previous_area, expanded.area)
                        budget = min(_MAX_CROP_PIXELS, max(65_536, 2 * _pixels(crop.area)))
                        if _pixels(area) <= budget:
                            expanded = _Crop(crop.outer, crop.frame, area)
                    session.crop = expanded
                    session.deadline = now + _FIRST_FRAME_TIMEOUT
            changed = self._wanted.keys() != wanted.keys()
            self._wanted, self._requested_at = wanted, now
            if wanted and self._thread is None:
                self._thread = threading.Thread(
                    target=self._maintain, name='nf-window-graphics-capture', daemon=True,
                )
                self._thread.start()
            if changed:
                self._wake.set()
            patches = {}
            for target in requested:
                key = target[:2]
                session = self._sessions.get(key) if key in wanted else None
                if session is None or session.ended or session.patch is None:
                    continue
                patch = session.patch
                if (now - patch.captured_at <= _FRESH_SECONDS and session.crop.outer == target[2]
                        and _contains(patch.area, target[3])):
                    patches[target] = patch
            return patches

    @staticmethod
    def _align_crop(session, crop):
        previous = session.crop
        if (previous.outer, previous.frame) == (crop.outer, crop.frame):
            return previous.area
        dx = crop.outer[0] - previous.outer[0]
        dy = crop.outer[1] - previous.outer[1]
        if _translate(previous.outer, dx, dy) != crop.outer or _translate(previous.frame, dx, dy) != crop.frame:
            session.patch = None
            return None
        # The capture buffer is window-local. On a pure move only its desktop
        # placement changes, so the copied crop's pixels remain usable.
        area = _translate(previous.area, dx, dy)
        session.crop = _Crop(crop.outer, crop.frame, area)
        if session.patch is not None:
            session.patch = replace(session.patch, area=_translate(session.patch.area, dx, dy))
        return area

    @staticmethod
    def _padded(crop):
        left, top, right, bottom = crop.area
        frame_left, frame_top, frame_right, frame_bottom = crop.frame
        area = (max(frame_left, left - _AREA_MARGIN), max(frame_top, top - _AREA_MARGIN),
                min(frame_right, right + _AREA_MARGIN), min(frame_bottom, bottom + _AREA_MARGIN))
        return _Crop(crop.outer, crop.frame, area) if _pixels(area) <= _MAX_CROP_PIXELS else crop

    def close(self, timeout=0.0):
        """Release sessions on the maintenance thread, optionally waiting on exit."""
        with self._lock:
            self._closed = True
            thread = self._thread
        self._wake.set()
        if timeout > 0 and thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    def _maintenance_action(self):
        now = perf_counter()
        self._failed = {key: retry for key, retry in self._failed.items() if retry > now}
        if self._closed or now - self._requested_at >= _IDLE_SECONDS:
            self._wanted = {}
        for key, session in self._sessions.items():
            expired = now - session.used_at >= _IDLE_SECONDS
            finished = session.control is not None and session.control.is_finished()
            no_frames = session.patch is None and now >= session.deadline
            if self._closed or expired or session.ended or finished or no_frames:
                if session.ended or finished or no_frames:
                    self._failed[key] = now + _RETRY_SECONDS
                return self._stop, self._sessions.pop(key)

        key = next((key for key in self._wanted if key not in self._sessions and key not in self._failed), None)
        if key is None:
            return None
        if len(self._sessions) == _LIMIT:
            remove = min((session for session in self._sessions.values() if session.key not in self._wanted),
                         key=lambda session: session.used_at)
            return self._stop, self._sessions.pop(remove.key)
        session = _Session(key, self._padded(self._wanted[key]), self._requested_at, now + _FIRST_FRAME_TIMEOUT)
        self._sessions[key] = session
        return self._start, session

    def _maintain(self):
        while True:
            self._wake.wait(.25)
            self._wake.clear()
            while True:
                with self._lock:
                    action = self._maintenance_action()
                    if self._closed and action is None:
                        return
                if action is None:
                    break
                action[0](action[1])

    def _start(self, session):
        def arrived(frame, length, width, height, _stop, _timestamp):
            self._on_frame(session, frame, length, width, height)

        def ended():
            with self._lock:
                session.ended = True
            self._wake.set()

        def start(interval):
            capture = _load_native()(arrived, ended, cursor_capture=False, draw_border=False,
                                     minimum_update_interval=interval, window_hwnd=session.key[0])
            return capture.start_free_threaded()

        try:
            if self._geometry.read(*session.key) is None:
                ended()
                return
            try:
                control = start(self._minimum_update_interval)
            except Exception as error:
                if self._minimum_update_interval is None or 'interval' not in str(error).lower():
                    raise
                self._minimum_update_interval = None
                control = start(None)
            with self._lock:
                session.control = control
        except Exception:
            _LOG.debug('Windows graphics capture unavailable for source window', exc_info=True)
            ended()

    @staticmethod
    def _stop(session):
        if session.control is None:
            return
        try:
            session.control.stop()
        except Exception:
            _LOG.debug('Windows graphics capture session stopped with an error', exc_info=True)

    def _on_frame(self, session, frame, length, width, height):
        now = perf_counter()
        with self._lock:
            if (self._closed or self._sessions.get(session.key) is not session or session.ended
                    or session.key not in self._wanted
                    or now + _SAMPLE_EARLY_TOLERANCE < session.next_sample_at):
                return
            crop = session.crop
            previous = session.patch
            # Pace against the previous deadline. Small arrival jitter must
            # not make a regular 8 ms stream miss every other frame.
            session.next_sample_at = max(session.next_sample_at,
                                         now - _SAMPLE_EARLY_TOLERANCE) + _SAMPLE_INTERVAL

        bounds = next((rect for rect in (crop.frame, crop.outer)
                       if (rect[2] - rect[0], rect[3] - rect[1]) == (width, height)), None)
        stride = frame.bytes_per_row
        if bounds is None or frame.color_format != 'bgra8' or stride < width * 4 or length < stride * height:
            return
        image = QImage(frame.buffer_view(), width, height, stride, QImage.Format_ARGB32_Premultiplied)
        left, top, right, bottom = crop.area
        # The native mapping is retained only for this small detached copy.
        patch = image.copy(QRect(left - bounds[0], top - bounds[1], right - left, bottom - top))
        if patch.isNull():
            return
        unchanged = previous is not None and previous.area == crop.area and previous.image == patch
        notify = not unchanged or now - previous.captured_at > _FRESH_SECONDS
        with self._lock:
            if self._closed or self._sessions.get(session.key) is not session or session.ended or session.crop is not crop:
                return
            if unchanged:
                session.patch = WindowPatch(previous.area, previous.image, previous.serial, now)
            else:
                self._serial += 1
                session.patch = WindowPatch(crop.area, patch, self._serial, now)
        if notify and self._on_update is not None:
            try:
                self._on_update()
            except Exception:
                _LOG.debug('Windows graphics capture update callback failed', exc_info=True)
