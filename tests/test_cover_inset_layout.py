"""Cover insets use height, preserve fractional positions, and refresh on settings."""
import math
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main():
    os.environ['QT_QPA_PLATFORM'] = 'offscreen'
    with tempfile.TemporaryDirectory() as directory:
        os.environ['NETEASEFLIGHT_HOME'] = directory
        from PySide6.QtCore import QPointF, QRect, QTimer, Qt
        from PySide6.QtGui import QPixmap
        from PySide6.QtWidgets import QApplication
        from nf.config import CONFIG
        from nf.ui import island
        from nf.ui.overlay import Overlay
        from nf.ui.sync_engine import SyncEngine

        app = QApplication([])
        for key, value in {'window.style':'island', 'window.scale':1.,
                           'window.width':1000, 'window.height':39,
                           'window.show_text':False, 'window.island_show_text':False,
                           'window.cover_enabled':True, 'window.color_from_cover':False,
                           'window.bar_count':6, 'window.bar_width':2.5,
                           'window.text_hidden_gap':1.35, 'lyric.enabled':False}.items():
            CONFIG.set(key, value, save=False)
        engine = SyncEngine()
        engine.poll = lambda: False
        engine.position = lambda: 0.0
        engine.is_playing_now = lambda: True
        engine._nstate = False
        engine._nstate_retry_at = math.inf
        with patch('nf.ncm_console.NcmConsole._get', side_effect=AssertionError('unexpected player I/O')) as network:
            window = Overlay(engine)
            for timer in window.findChildren(QTimer):
                timer.stop()
            window.setUpdatesEnabled(False)
            window._paint_island_bars = lambda *args: None
            window._paint_island_text = lambda *args: None
            window._cover_pm = QPixmap(12, 12)
            window._cover_pm.fill(Qt.blue)

            class DrawCapture:
                def __init__(self): self.points = []
                def drawPixmap(self, point, pixmap):
                    assert isinstance(point, QPointF), 'cover position was converted to integer coordinates'
                    self.points.append(point)

            fractional_x = fractional_y = False
            cases = 0
            try:
                for width in (1000, 80):  # Normal and deliberately narrow/tall hosts.
                    for height in (28, 39, 65, 100):
                        window.resize(width, height)
                        for ratio in (.35, .60, .72, .95):
                            CONFIG.set('window.cover_ratio', ratio, save=False)
                            cached = window._island_cache()
                            size = max(8, round(height * ratio))
                            expected_pad = max(3., 12.*height/65., .55*height-size/2.)
                            assert cached['cover_sz'] == size
                            assert math.isclose(cached['pad_l'], expected_pad, abs_tol=1e-10)
                            assert math.isclose(cached['cover_y']+size/2., height/2., abs_tol=1e-10)
                            if ratio <= .72:
                                assert math.isclose(cached['pad_l']+size/2., .55*height, abs_tol=1e-10)
                            explicit = window._hug_capsule_width(cached['pad_l'], size,
                                                                  cached['bars_w'], cached['bars_r'])
                            assert math.isclose(window._hug_capsule_width(), explicit, abs_tol=1e-10)
                            assert math.isclose(window._hug_capsule_width(cover_sz=size), explicit, abs_tol=1e-10)
                            assert window._island_cache() is cached, 'unchanged layout did not reuse the cache'
                            capture = DrawCapture()
                            window._paint_island_content(capture, window._snap, cached, .375, 300., height)
                            point, = capture.points
                            assert math.isclose(point.x(), .375+expected_pad, abs_tol=1e-10)
                            assert math.isclose(point.y(), (height-size)/2., abs_tol=1e-10)
                            fractional_x |= not point.x().is_integer()
                            fractional_y |= not point.y().is_integer()
                            cases += 1
                # Only change the ratio: no apply_config or manual cache reset.
                window.resize(311, 39)
                CONFIG.set('window.cover_ratio', .60, save=False)
                before = window._island_cache()
                CONFIG.set('window.cover_ratio', .72, save=False)
                after = window._island_cache()
                assert after is not before and after['cover_sz'] != before['cover_sz']
                # A collapse retains a larger native host, but the target is the layout authority.
                window.resize(80, 100)
                window._collapse_host_target = QRect(50, 20, 311, 39)
                target = window._island_cache()
                assert (target['w'], target['h']) == (311, 39)
                for key in ('pad_l', 'cover_sz', 'cover_y', 'bars_w', 'bars_r'):
                    assert target[key] == after[key], (key, target[key], after[key])
                assert math.isclose(window._hug_capsule_width(),
                                    window._hug_capsule_width(target['pad_l'], target['cover_sz'],
                                                              target['bars_w'], target['bars_r']), abs_tol=1e-10)
                assert fractional_x and fractional_y and not window.isVisible()
                assert all(not timer.isActive() for timer in window.findChildren(QTimer))
                network.assert_not_called()
                print(f'PASS {cases} cover layouts: normal/narrow, height 28/39/65/100, '
                      'ratio .35/.60/.72/.95; pad/centerY, actual fractional drawing, '
                      'hug equivalence, ratio cache invalidation, collapse host target; hidden/no player I/O')
            finally:
                window.release_resources()
                window.close()
                engine.close()
                app.quit()


if __name__ == '__main__':
    main()
