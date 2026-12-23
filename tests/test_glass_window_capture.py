"""Exercise the recording-friendly patch scheduler with a deterministic helper."""
import io
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nf.ui import glass_window_capture as capture


def target(hwnd):
    return hwnd, hwnd + 1, (0, 0, 8, 8), (0, 0, 4, 4)


class ReplyPipe:
    def __init__(self, clock):
        self.clock = clock
        self.sent = []
        self._reply = None
        self.stdin = self

    def poll(self):
        return None

    def write(self, command):
        assert self._reply is None, 'the helper can accept only one in-flight patch'
        hwnd, _, _, _, _, _, left, top, right, bottom = capture._COMMAND.unpack(command)
        self.sent.append(hwnd)
        pixels = b'\x22\x44\x66\xff' * ((right - left) * (bottom - top))
        self._reply = self.clock[0] + .004, pixels

    def flush(self):
        pass

    def get_nowait(self):
        if self._reply is None or self.clock[0] < self._reply[0]:
            raise capture.queue.Empty
        _, pixels = self._reply
        self._reply = None
        return pixels


def sampler(clock):
    provider = capture.CompositedCapture()
    pipe = ReplyPipe(clock)
    provider._process = provider._output = pipe
    return provider, pipe


def test_immediate_dispatch_after_poll():
    at = [100.0]
    provider, pipe = sampler(at)
    window = target(10)
    with patch.object(capture.time, 'perf_counter', lambda: at[0]):
        assert provider.request(*window) is None and pipe.sent == [10]
        at[0] += .010
        provider.poll()
        assert provider.request(*window) is not None and pipe.sent == [10]
        at[0] += .007
        provider.poll()
        assert provider.request(*window) is not None
        assert pipe.sent == [10, 10], 'a completed reply must not consume another sampler tick'


def test_visible_windows_share_the_helper():
    at = [200.0]
    provider, pipe = sampler(at)
    first, second, third = map(target, (10, 20, 30))
    with patch.object(capture.time, 'perf_counter', lambda: at[0]):
        for _ in range(9):
            provider.poll()
            patches = provider.request_batch((first, first, second, third))
            at[0] += .017
        assert pipe.sent == [10, 20, 30] * 3
        assert set(patches) == {first, second, third}

        provider.poll()
        provider._failed[first[:3]] = at[0] + 1.0
        assert first in provider.request_batch((first, second, third))
        assert pipe.sent[-1] == 20, 'a window in backoff must not prevent another window refreshing'


def test_helper_wakes_sampler_after_enqueuing_frame():
    frames = capture.queue.Queue(maxsize=1)
    pixels = b'\x01\x02\x03\xff' * 4
    arrived = []
    pipe = io.BytesIO(capture._LENGTH.pack(len(pixels)) + pixels)
    capture.CompositedCapture._read(pipe, frames, lambda: arrived.append(frames.get_nowait()))
    assert arrived == [pixels]


def test_empty_frame_backs_off_without_displacing_valid_cache():
    at = [300.0]
    provider, pipe = sampler(at)
    window = target(10)
    with patch.object(capture.time, 'perf_counter', lambda: at[0]):
        provider.request(*window)
        at[0] += .008
        provider.poll()
        good = provider.request(*window)
        at[0] += .016
        provider.request(*window)
        pipe._reply = (at[0], b'\x00\x00\x00\xff' * 16)
        provider.poll()
        at[0] += .020
        assert provider.request(*window) == good
        assert pipe.sent == [10, 10]
        at[0] += .26
        assert provider.request(*window) == good
        assert pipe.sent == [10, 10, 10]


def test_short_wallpaper_flash_never_replaces_the_last_good_patch():
    at = [400.0]
    provider, pipe = sampler(at)
    wallpaper, application = target(10), target(20)
    provider._wallpaper_region = lambda key, area: area if key == wallpaper[:3] else None
    baseline, flash = b'\x21\x31\x41\xff' * 16, b'\xf2\xfb\xf1\xff' * 16

    def receive(window, seconds, pixels):
        at[0] = 400.0 + seconds
        provider.request(*window)
        pipe._reply = at[0], pixels
        provider.poll()
        return provider.request(*window)[1]

    with patch.object(capture.time, 'perf_counter', lambda: at[0]):
        assert receive(wallpaper, .00, baseline) == baseline
        assert receive(wallpaper, .04, flash) == baseline
        assert receive(wallpaper, .19, flash) == baseline
        assert receive(wallpaper, .21, baseline) == baseline
        assert receive(wallpaper, .25, flash) == baseline
        assert receive(wallpaper, .47, flash) == baseline
        assert receive(wallpaper, .51, flash) == flash, 'a persistent new scene must become visible'
        assert receive(application, .54, baseline) == baseline
        assert receive(application, .57, flash) == flash


def test_local_flash_in_the_lens_survives_unchanged_capture_margins():
    provider = capture.CompositedCapture()
    area, lens = (50, 0, 62, 12), (52, 2, 60, 10)
    key = (10, 11, (0, 0, 100, 100))
    stable = b'\x80\x80\x80\xff' * 144
    flash = bytearray(stable)
    for x, y, value in ((59, 6, 255), (55, 8, 175), (59, 8, 175)):
        offset = (y * 12 + x - area[0]) * 4
        flash[offset:offset+3] = bytes((value,)) * 3
    provider._cache[key] = 10.00, area, stable
    assert provider._hold_wallpaper_jump(key, area, lens, 10.04, flash)
    assert provider._hold_wallpaper_jump(key, area, lens, 10.18, flash)
    assert not provider._hold_wallpaper_jump(key, area, lens, 10.2, stable)


def test_empty_surface_exact_at_tile_boundaries():
    for size in (1, 16, 4095, 4096, 4097, 8192, 12001):
        frame = b'\0\0\0\xff' * size
        assert capture._empty_surface(frame)
        for pixel in {0, size // 2, size - 1, min(size - 1, 4096)}:
            for channel in range(4):
                varied = bytearray(frame)
                varied[4 * pixel + channel] ^= 1
                assert not capture._empty_surface(bytes(varied)), (size, pixel, channel)


if __name__ == '__main__':
    test_empty_surface_exact_at_tile_boundaries()
    test_immediate_dispatch_after_poll()
    test_visible_windows_share_the_helper()
    test_helper_wakes_sampler_after_enqueuing_frame()
    test_empty_frame_backs_off_without_displacing_valid_cache()
    test_short_wallpaper_flash_never_replaces_the_last_good_patch()
    test_local_flash_in_the_lens_survives_unchanged_capture_margins()
    print('PASS PrintWindow cadence, single in-flight patch, cache and multi-window fairness')
