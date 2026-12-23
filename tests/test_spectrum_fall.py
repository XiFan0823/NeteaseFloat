"""Check the heights sent to the painter throughout a configured pause fall."""
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class DrawCapture:
    def __init__(self):
        self.heights = []

    def drawEllipse(self, rect):
        self.heights.append(rect.height())

    def save(self):
        pass

    def restore(self):
        pass

    def setPen(self, pen):
        pass

    def setBrush(self, brush):
        pass


def capture_bars(painter, right_x, center_y, heights, *args, **kwargs):
    painter.heights.extend(heights)


def run_case(duration_ms, expanded):
    from PySide6.QtCore import QTimer
    from nf.config import CONFIG
    from nf.ui import island, overlay
    from nf.ui.quick_panel import QuickPanel
    from nf.ui.sync_engine import Snapshot, State, SyncEngine

    CONFIG.set('window.bar_fall_ms', duration_ms, save=False)
    CONFIG.set('window.blank_when_idle', False, save=False)
    engine = SyncEngine()
    engine.poll = lambda: False
    engine.position = lambda: 1.0
    engine._nstate = False
    engine._nstate_retry_at = float('inf')
    current = Snapshot(state=State.READY, song_id=1, name='Spectrum test', is_playing=True)
    engine.snapshot = lambda: current
    engine.is_playing_now = lambda: current.is_playing
    window = overlay.Overlay(engine)
    window.resize(311, 39)
    panel = QuickPanel(window)
    window._quick_panel = panel
    window._expanded = expanded
    window._ensure_spectrum = lambda: None
    window._flush_spectrum = lambda: None
    for timer in window.findChildren(QTimer):
        timer.stop()
    window._band_env = island.BandEnvelope(6)
    clock = [100.0]
    raw_levels = [.03, .08, .04, .12, .07, .055]

    def draw():
        capture = DrawCapture()
        if expanded:
            panel._paint_spectrum(capture)
        else:
            window._paint_island_bars(capture, window._snap, window._island_cache(), 0., 311., 39.)
        assert len(capture.heights) == 6, capture.heights
        return capture.heights

    try:
        with patch.object(island, 'paint_bars', capture_bars), \
                patch.object(overlay.time, 'monotonic', lambda: clock[0]), patch('nf.ui.motion.now', lambda: clock[0]), \
                patch.object(window, 'isVisible', return_value=True), \
                patch.object(window, 'update') as update, \
                patch.object(panel, 'isVisible', return_value=True), \
                patch.object(panel, 'update') as panel_update:
            window.refresh_from_engine()
            panel._snap = current
            for _ in range(30):
                clock[0] += .016
                window._band_target = raw_levels
                window._advance_spectrum(clock[0])
            before = draw()
            assert max(before) - min(before) > 2.0, before

            if not expanded:
                CONFIG.set('window.blank_when_idle', True, save=False)
                CONFIG.set('window.blank_after_idle_ms', 200, save=False)
                assert not window._should_blank()
            current = replace(current, is_playing=False)
            window.refresh_from_engine()
            panel._snap = current
            assert draw() == before, 'first pause paint changed the playing heights'

            start = clock[0]
            window._island_tick()
            assert draw() == before, 'pause fall did not start at the visible heights'
            elapsed = (.100, .200, .250, duration_ms / 1000 * .9)
            trace = []
            for offset in elapsed:
                clock[0] = start + offset
                window._island_tick()
                trace.append(draw())
                if not expanded:
                    assert not window._should_blank(), 'blank timeout cut off the fall'
            redraw = panel_update if expanded else update
            before_terminal_repaint = redraw.call_count
            clock[0] = start + duration_ms / 1000 + .001
            window._island_tick()
            resting = draw()
            assert redraw.call_count > before_terminal_repaint, 'terminal frame was not requested'
            if not expanded:
                assert window._should_blank(), 'blank timeout started again after the fall'
            clock[0] += .250
            window._island_tick()
            assert draw() == resting, 'resting bars changed after the fall ended'
            for previous, later in zip([before] + trace, trace + [resting]):
                assert all(a >= b-1e-9 for a, b in zip(previous, later)), (previous, later)
            assert all(a > b+1e-4 for a, b in zip(trace[-1], resting)), 'fall finished before the configured duration'
            assert all(a > b+1e-4 for a, b in zip(before, trace[1])), 'fall has no intermediate motion'

            if duration_ms == 347 and not expanded:
                current = replace(current, is_playing=True)
                window.refresh_from_engine()
                window._band_target = raw_levels
                window._advance_spectrum(clock[0])
                current = replace(current, is_playing=False)
                window.refresh_from_engine()
                window._advance_spectrum(clock[0])
                clock[0] += .100
                window._advance_spectrum(clock[0])
                interrupted = draw()
                assert max(interrupted) > max(resting)
                current = replace(current, is_playing=True)
                window.refresh_from_engine()
                assert draw() == interrupted, 'resume jumped away from the current heights'
                window._advance_spectrum(clock[0])
                assert draw() == interrupted, 'resume changed heights before any new audio arrived'
            return trace[2]
    finally:
        window.release_resources()
        window.close()
        engine.close()


def main():
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    with tempfile.TemporaryDirectory() as directory:
        os.environ['NETEASEFLIGHT_HOME'] = directory
        from PySide6.QtWidgets import QApplication
        from nf.config import CONFIG

        app = QApplication([])
        for key, value in {'window.style':'island', 'window.width':311, 'window.height':39,
                           'window.scale':1., 'window.blank_when_idle':False,
                           'window.bars_enabled':True, 'window.panel_bars':True,
                           'window.bar_count':6, 'window.bar_scale':1.,
                           'window.bar_sensitivity':1., 'window.anim_scale':1.,
                           'window.animations_off':False, 'window.color_from_cover':False,
                           'window.pause_fade_ms':2500, 'lyric.enabled':False}.items():
            CONFIG.set(key, value, save=False)
        try:
            for expanded in (False, True):
                short = run_case(347, expanded)
                long = run_case(1000, expanded)
                assert all(a < b for a, b in zip(short, long)), (short, long)
        finally:
            app.quit()
    print('PASS 347ms/1000ms spectrum falls in compact and expanded modes: continuous first paint, '
          'monotone intermediate frames, distinct durations, terminal redraw, '
          'short blank timeout and rapid resume')


if __name__ == '__main__':
    main()
