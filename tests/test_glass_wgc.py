"""Exercise WGC geometry and lifecycle without a desktop capture session."""

import threading
import time
import unittest
from unittest.mock import patch

from nf.ui import glass_wgc


class FakeGeometry:
    def __init__(self):
        self.windows = {i: (100 + i, (10, 20, 82, 92), (14, 24, 78, 88)) for i in range(1, 5)}

    def read(self, hwnd, pid):
        record = self.windows.get(hwnd)
        return record[1:] if record is not None and record[0] == pid else None

    def target(self, hwnd, area):
        pid, outer, _ = self.windows[hwnd]
        return hwnd, pid, outer, area


class FakeFrame:
    color_format = 'bgra8'

    def __init__(self, width, height, red_offset=0):
        self.bytes_per_row = width * 4
        self.data = bytes(channel for y in range(height) for x in range(width)
                          for channel in (15, y % 256, (x + red_offset) % 256, 255))

    def buffer_view(self):
        return memoryview(self.data)


class FakeNative:
    def __init__(self):
        self.controls = {}
        self.active = set()
        self.peak = 0
        self.started = threading.Event()
        self.allow_start = threading.Event()
        self.allow_start.set()

    def __call__(self, arrived, ended, *, window_hwnd, **options):
        owner = self

        class Control:
            def start_free_threaded(self):
                owner.started.set()
                if not owner.allow_start.wait(1):
                    raise TimeoutError('test did not release capture startup')
                owner.active.add(window_hwnd)
                owner.peak = max(owner.peak, len(owner.active))
                owner.controls[window_hwnd] = self
                return self

            def emit(self, width, height, red_offset=0):
                frame = FakeFrame(width, height, red_offset)
                arrived(frame, len(frame.data), width, height, None, 0)

            def is_finished(self):
                return window_hwnd not in owner.active

            def stop(self):
                owner.active.remove(window_hwnd)
                ended()

        return Control()


class WindowCapturePoolTests(unittest.TestCase):
    def setUp(self):
        self.native = FakeNative()
        self.geometry = FakeGeometry()
        native_mock = patch.object(glass_wgc, '_load_native', return_value=self.native)
        throttle_mock = patch.object(glass_wgc, '_SAMPLE_INTERVAL', 0)
        native_mock.start()
        throttle_mock.start()
        self.addCleanup(native_mock.stop)
        self.addCleanup(throttle_mock.stop)
        self.on_update = None
        self.pool = glass_wgc.WindowCapturePool(on_update=self.notify)
        self.pool._geometry = self.geometry
        self.addCleanup(self.close_pool)

    def notify(self):
        if self.on_update is not None:
            self.on_update()

    def close_pool(self):
        self.native.allow_start.set()
        self.pool.close()
        if self.pool._thread is not None:
            self.pool._thread.join(2)
            self.assertFalse(self.pool._thread.is_alive())
        self.assertFalse(self.native.active)

    def wait_until(self, predicate):
        deadline = time.perf_counter() + 1.5
        while not predicate() and time.perf_counter() < deadline:
            time.sleep(.005)
        self.assertTrue(predicate())

    def test_crops_dwm_bounds_and_deduplicates_static_pixels(self):
        target = self.geometry.target(1, (30, 38, 50, 58))
        other = self.geometry.target(1, (38, 38, 56, 62))
        self.assertEqual(self.pool.request_batch((target, other)), {})
        self.wait_until(lambda: 1 in self.native.controls)
        self.native.controls[1].emit(64, 64)
        samples = self.pool.request_batch((target, other))
        first = samples[target]
        self.assertIs(samples[other], first)
        left, top, right, bottom = first.area
        self.assertEqual((first.image.width(), first.image.height()), (right - left, bottom - top))
        self.assertEqual(first.image.pixelColor(30 - left, 38 - top).getRgb(), (16, 14, 15, 255))

        self.native.controls[1].emit(64, 64)
        same_pixels = self.pool.request_batch((target, other))[target]
        self.assertEqual(same_pixels.serial, first.serial)
        self.assertIs(same_pixels.image, first.image)
        self.assertGreater(same_pixels.captured_at, first.captured_at)
        self.native.controls[1].emit(64, 64, red_offset=5)
        changed = self.pool.request_batch((target, other))[target]
        self.assertGreater(changed.serial, first.serial)
        self.assertEqual(changed.image.pixelColor(30 - left, 38 - top).red(), 21)

    def test_start_is_async_and_old_dimensions_cannot_replace_resized_crop(self):
        target = self.geometry.target(1, (30, 38, 50, 58))
        self.native.allow_start.clear()
        self.assertEqual(self.pool.request_batch((target,)), {})
        self.assertTrue(self.native.started.wait(.5))
        self.assertTrue(self.pool.waiting)
        self.native.allow_start.set()
        self.wait_until(lambda: 1 in self.native.controls)
        self.native.controls[1].emit(64, 64)
        self.assertIn(target, self.pool.request_batch((target,)))

        self.geometry.windows[1] = 101, (10, 20, 98, 92), (14, 24, 94, 88)
        resized = self.geometry.target(1, target[3])
        self.native.controls[1].emit(64, 64)
        self.assertEqual(self.pool.request_batch((resized,)), {})
        self.native.controls[1].emit(64, 64)
        self.assertEqual(self.pool.request_batch((resized,)), {})
        self.native.controls[1].emit(80, 64)
        self.assertIn(resized, self.pool.request_batch((resized,)))
        self.assertEqual(self.pool.request_batch((target,)), {})

        self.geometry.windows[1] = 201, (10, 20, 98, 92), (14, 24, 94, 88)
        self.assertEqual(self.pool.request_batch((resized,)), {})

    def test_evicts_unused_session_before_opening_fourth_window(self):
        targets = tuple(self.geometry.target(i, (30, 38, 50, 58)) for i in range(1, 5))
        self.pool.request_batch(targets)
        self.wait_until(lambda: self.native.active == {1, 2, 3})
        fourth = targets[3]
        self.pool.request_batch((fourth,))
        self.wait_until(lambda: 4 in self.native.active)
        self.assertEqual(self.native.peak, 3)
        self.native.controls[4].emit(64, 64)
        first = self.pool.request_batch((fourth,))[fourth]
        self.pool.request_batch(())
        self.assertIs(self.pool.request_batch((fourth,))[fourth], first)

    def test_silent_stream_falls_back_and_resumes_without_restarting(self):
        target = self.geometry.target(1, (30, 38, 50, 58))
        self.pool.request_batch((target,))
        self.wait_until(lambda: 1 in self.native.controls)
        control = self.native.controls[1]
        control.emit(64, 64)
        first = self.pool.request_batch((target,))[target]

        with patch.object(glass_wgc, 'perf_counter', return_value=first.captured_at + 1.01):
            self.assertEqual(self.pool.request_batch((target,)), {})
            self.assertEqual(self.native.active, {1})

        control.emit(64, 64)
        resumed = self.pool.request_batch((target,))[target]
        self.assertIs(self.native.controls[1], control)
        self.assertEqual(resumed.serial, first.serial)
        self.assertGreater(resumed.captured_at, first.captured_at)

    def test_notifies_on_changes_and_resume_outside_pool_lock(self):
        target = self.geometry.target(1, (30, 38, 50, 58))
        notices = []

        def updated():
            if not self.pool._lock.acquire(blocking=False):
                notices.append('locked')
                return
            self.pool._lock.release()
            notices.append(self.pool.request_batch((target,))[target].serial)

        self.on_update = updated
        self.pool.request_batch((target,))
        self.wait_until(lambda: 1 in self.native.controls)
        control = self.native.controls[1]
        control.emit(64, 64)
        first = self.pool.request_batch((target,))[target]
        control.emit(64, 64)
        self.assertEqual(notices, [first.serial])

        control.emit(64, 64, red_offset=5)
        changed = self.pool.request_batch((target,))[target]
        self.assertEqual(notices, [first.serial, changed.serial])

        with patch.object(glass_wgc, 'perf_counter', return_value=changed.captured_at + 1.01):
            self.assertEqual(self.pool.request_batch((target,)), {})
            control.emit(64, 64, red_offset=5)
        self.assertEqual(notices, [first.serial, changed.serial, changed.serial])

    def test_moving_crop_reuses_previous_coverage_and_bounds_growth(self):
        window = (0, 0, 900, 160)
        self.geometry.windows[1] = (101, window, window)
        first_target = self.geometry.target(1, (40, 40, 120, 100))
        nearby_target = self.geometry.target(1, (120, 40, 200, 100))
        far_target = self.geometry.target(1, (810, 40, 890, 100))
        self.pool.request_batch((first_target,))
        self.wait_until(lambda: 1 in self.native.controls)
        control = self.native.controls[1]
        control.emit(900, 160)
        first = self.pool.request_batch((first_target,))[first_target]

        self.assertEqual(self.pool.request_batch((nearby_target,)), {})
        self.assertIs(self.pool.request_batch((first_target,))[first_target], first)
        control.emit(900, 160)
        nearby = self.pool.request_batch((nearby_target,))[nearby_target]
        self.assertTrue(glass_wgc._contains(nearby.area, first_target[3]))
        self.assertIs(self.pool.request_batch((first_target,))[first_target], nearby)

        self.assertEqual(self.pool.request_batch((far_target,)), {})
        control.emit(900, 160)
        far = self.pool.request_batch((far_target,))[far_target]
        self.assertFalse(glass_wgc._contains(far.area, first_target[3]))
        self.assertLess(glass_wgc._pixels(far.area), 65_536)

    def test_source_translation_relocates_existing_pixels_but_decoration_change_invalidates(self):
        area = (30, 38, 50, 58)
        target = self.geometry.target(1, area)
        self.pool.request_batch((target,))
        self.wait_until(lambda: 1 in self.native.controls)
        control = self.native.controls[1]
        control.emit(64, 64)
        first = self.pool.request_batch((target,))[target]

        self.geometry.windows[1] = 101, (13, 24, 85, 96), (17, 28, 81, 92)
        moved_target = self.geometry.target(1, area)
        moved = self.pool.request_batch((moved_target,))[moved_target]
        self.assertIs(moved.image, first.image)
        self.assertEqual(moved.serial, first.serial)
        self.assertEqual(moved.captured_at, first.captured_at)
        self.assertEqual(moved.area, (17, 28, 81, 92))
        self.assertEqual(moved.image.pixelColor(30 - moved.area[0], 38 - moved.area[1]).getRgb(),
                         (13, 10, 15, 255))

        self.geometry.windows[1] = 101, (13, 24, 85, 96), (18, 28, 82, 92)
        self.assertEqual(self.pool.request_batch((moved_target,)), {})
        control.emit(64, 64)
        decorated = self.pool.request_batch((moved_target,))[moved_target]
        self.assertGreater(decorated.serial, moved.serial)
        self.assertEqual(decorated.image.pixelColor(30 - decorated.area[0], 38 - decorated.area[1]).getRgb(),
                         (12, 10, 15, 255))


if __name__ == '__main__':
    unittest.main()
