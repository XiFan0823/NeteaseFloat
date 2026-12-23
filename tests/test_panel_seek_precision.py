"""Exercise release coordinates, confirmed playhead corrections and burst ordering."""
import os
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ['QT_QPA_PLATFORM'] = 'offscreen'
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
home = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = home.name

from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from nf.command_queue import CommandQueue
from nf import netease_seek
from nf.netease import SongInfo
from nf.netease_state import NcmPlayState, UiaPlayState, UiaProgressSample
from nf.ui.sync_engine import SyncEngine
from nf.ui.quick_panel import QuickPanel


class PanelSeekPrecision(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        parent = QWidget()
        self.parent = parent
        self.panel = QuickPanel(parent)
        self.actual = 60.0
        parent.engine = SimpleNamespace(raw_position=lambda **_: self.actual)
        parent.engine.begin_panel_seek = Mock(return_value=object())
        parent.engine.panel_seek_current = Mock(return_value=True)
        parent.engine.apply_confirmed_seek = Mock(return_value=True)
        self.panel._snap = SimpleNamespace(song_id=1, duration=200.0, is_playing=False)

    def tearDown(self):
        self.panel.end()
        self.parent.close()

    def test_release_commits_its_own_coordinate_even_without_final_mousemove(self):
        panel = self.panel
        panel._drag = panel._bar_drag = True
        panel._seek_ms = 50_000
        bar = panel._bar_rect_win()
        pt = QPointF(bar.left() + bar.width() * .75, bar.center().y())
        event = QMouseEvent(QEvent.MouseButtonRelease, pt, pt, Qt.LeftButton,
                            Qt.NoButton, Qt.NoModifier)
        with patch.object(panel, '_commit_seek'):
            panel.mouseReleaseEvent(event)
        self.assertAlmostEqual(panel._seek_ms, 150_000)

    def test_disabled_bar_or_missing_duration_does_not_accept_a_drag(self):
        panel = self.panel
        point = panel._bar_rect_win().center().toPoint()
        for enabled, duration in ((False, 200.), (True, 0.), (True, -1.)):
            with self.subTest(enabled=enabled, duration=duration):
                panel._snap.duration = duration
                with patch('nf.ui.quick_panel.CONFIG.get', return_value=enabled), patch.object(panel, '_commit_seek'):
                    QTest.mousePress(panel, Qt.LeftButton, pos=point)
                    try:
                        self.assertFalse(panel._drag)
                    finally:
                        QTest.mouseRelease(panel, Qt.LeftButton, pos=point)

    def test_track_switch_without_ids_cancels_active_drag(self):
        panel = self.panel
        engine = self.parent.engine
        tracks = [SimpleNamespace(song_id=0, name=name, artist='Artist', duration=200.,
                                  is_playing=False) for name in ('First', 'Second')]
        engine.snapshot = Mock(side_effect=tracks)
        with patch.object(panel, '_sync_cover'), patch.object(panel, '_poll_cursor'):
            panel.refresh()
            point = panel._bar_rect_win().center().toPoint()
            QTest.mousePress(panel, Qt.LeftButton, pos=point)
            self.assertTrue(panel._drag)
            panel.refresh()
            self.assertFalse(panel._drag)
            with patch.object(panel, '_commit_seek') as commit:
                QTest.mouseRelease(panel, Qt.LeftButton, pos=point)
                commit.assert_not_called()

    def test_idless_release_uses_track_shown_at_press(self):
        panel = self.panel
        engine = self.parent.engine
        panel._snap = SimpleNamespace(song_id=0, name='First', artist='Artist', duration=200.,
                                      is_playing=False)
        engine._client_track = ('Second', 'Artist')
        engine._commands = SimpleNamespace(submit=lambda callback, **_: (callback(), True)[1])
        point = panel._bar_rect_win().center().toPoint()
        with patch.object(netease_seek, 'seek_with_receipt', return_value=None) as send:
            QTest.mouseClick(panel, Qt.LeftButton, pos=point)
        self.assertEqual(send.call_args.args[:2], ('First', 'Artist'))

    def test_pointer_grab_loss_cancels_but_release_outside_commits_once(self):
        panel = self.panel
        bar = panel._bar_rect_win()
        center = bar.center().toPoint()
        edge = QPointF(bar.right() + 20., bar.bottom() + 15.).toPoint()
        self.parent.engine._commands = Mock()
        submitted = []
        def capture(callback, **kwargs):
            submitted.append(callback)
            return True
        self.parent.engine._commands.submit.side_effect = capture
        QTest.mousePress(panel, Qt.LeftButton, pos=center)
        QApplication.sendEvent(panel, QEvent(QEvent.UngrabMouse))
        QTest.mouseRelease(panel, Qt.LeftButton, pos=edge)
        self.assertFalse(submitted)
        QTest.mousePress(panel, Qt.LeftButton, pos=center)
        QTest.mouseRelease(panel, Qt.LeftButton, pos=edge)
        self.assertEqual(len(submitted), 1)
        with patch.object(netease_seek, 'seek_with_receipt', return_value=netease_seek.SeekReceipt(200., 50., False)) as send:
            submitted[0]()
        self.assertEqual(send.call_args.args[3:], (200., 200.))

    def test_small_confirmed_backward_seek_in_client_matches_panel(self):
        self.panel._snap.is_playing = True
        self.assertEqual(self.panel._pos_ms(), 60_000)
        self.actual = 59.6
        self.assertEqual(self.panel._pos_ms(), 59_600)

    def test_burst_replaces_only_adjacent_pending_seeks(self):
        started, unblock, done = threading.Event(), threading.Event(), threading.Event()
        queue = CommandQueue(limit=4)
        output = []
        try:
            queue.submit(lambda: (started.set(), unblock.wait(2)))
            self.assertTrue(started.wait(1))
            for index in range(80):
                self.assertTrue(queue.submit(lambda i=index: output.append(i), replace_key='seek'))
            self.assertTrue(queue.submit(lambda: output.append('pause')))
            self.assertTrue(queue.submit(lambda: output.append(5), replace_key='seek'))
            self.assertTrue(queue.submit(done.set))
            unblock.set()
            self.assertTrue(done.wait(1))
            self.assertEqual(output, [79, 'pause', 5])
        finally:
            unblock.set()
            queue.close()

    def test_refused_seek_discards_preview_without_touching_play_state(self):
        engine = self.parent.engine
        def submit(callback, **kwargs):
            callback()
            return True
        engine._commands = SimpleNamespace(submit=submit)
        self.panel._seek_ms = 30_000
        with patch.object(netease_seek, 'seek_with_receipt', return_value=None):
            self.panel._commit_seek()
        self.assertIsNone(self.panel._seek_hold)
        self.assertEqual(self.panel._pos_ms(), 60_000)
        self.assertFalse(self.panel._snap.is_playing)

    def test_late_failure_from_superseded_request_keeps_newer_preview(self):
        pending = []
        engine = self.parent.engine
        def submit(callback, **kwargs):
            pending.append(callback)
            return True
        engine._commands = SimpleNamespace(submit=submit)
        for target in (21_000, 19_000):
            self.panel._seek_ms = target
            self.panel._commit_seek()
        with patch.object(netease_seek, 'seek_with_receipt', return_value=None):
            pending[0]()
        self.assertEqual(self.panel._pos_ms(), 19_000)

    def test_zero_return_commits_and_clears_preview(self):
        engine = self.parent.engine
        def submit(callback, **kwargs):
            callback()
            return True
        engine._commands = SimpleNamespace(submit=submit)
        self.panel._seek_ms = 400.
        with patch.object(netease_seek, 'seek_with_receipt', return_value=netease_seek.SeekReceipt(0., 45.7, False)):
            self.panel._commit_seek()
        self.assertEqual(engine.apply_confirmed_seek.call_args.args[1], 0.)
        self.assertEqual(engine.apply_confirmed_seek.call_args.args[2], 45.7)
        self.assertEqual(engine.apply_confirmed_seek.call_args.kwargs, {"playing": False})
        self.assertIsNone(self.panel._seek_hold)

    def test_expanded_subtitle_uses_the_confirmed_frame_before_next_poll(self):
        panel = self.panel
        old = SimpleNamespace(song_id=1, index=0, lines=[(0., 'before'), (21., 'after')])
        new = SimpleNamespace(song_id=1, index=1, lines=old.lines, name='song', artist='artist',
                              duration=200., is_playing=False, cover_rev=0)
        panel._snap = old
        self.parent.engine.snapshot = Mock(return_value=new)
        with patch.object(panel, 'isVisible', return_value=True), patch.object(panel, '_sync_cover'), patch.object(panel, '_poll_cursor'):
            panel._finish_seek_preview(panel._seek_serial, True)
        self.assertEqual(panel._sub_text(panel._snap), 'after')

    def test_shared_clock_uses_only_fresh_samples_after_confirmed_seek(self):
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine.song = SongInfo(song_id=1, name='Song', artists='Artist', duration_ms=200000)
        engine._nstate = src = UiaPlayState(lambda _: None)
        old = UiaProgressSample('Song', 'Artist', .75, 99.8, False)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=100.):
            engine._apply_playing(False)
            first = engine.begin_panel_seek(1, 'Song', 'Artist')
            last = engine.begin_panel_seek(1, 'Song', 'Artist')
            self.assertFalse(engine.apply_confirmed_seek(first, 18., 100.))
            self.assertTrue(engine.apply_confirmed_seek(last, 0., 100.))
            revision = engine._position_revision
            src._progress = old, 100.
            self.assertEqual(engine.raw_position(), 0.)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=100.5):
            src._progress = old, 100.5  # rereading an unchanged old fill is not new evidence
            self.assertEqual(engine.raw_position(), 0.)
            self.assertFalse(engine._is_playing)
            self.assertEqual(engine._position_revision, revision)
            engine._apply_playing(True)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=101.):
            self.assertAlmostEqual(engine.raw_position(), .5)
            switched = engine.begin_panel_seek(1, 'Song', 'Artist')
            engine._track_generation += 1  # same song reached again across a handoff
            self.assertFalse(engine.apply_confirmed_seek(switched, 44., 101.))

    def test_old_bridge_sample_does_not_override_confirmed_position(self):
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine.song = SongInfo(song_id=1, name='Song', artists='Artist', duration_ms=200000)
        engine._nstate = src = NcmPlayState(lambda _: None)
        def sample(pos):
            return dict(id=1, title='Song', artist='Artist', durationMs=200000,
                        positionMs=pos, playing=False)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=100.):
            src._commit_sample(sample(95000), 1, observed_at=99.9)
            token = engine.begin_panel_seek(1, 'Song', 'Artist')
            self.assertTrue(engine.apply_confirmed_seek(token, 12., 100.))
            self.assertEqual(engine.raw_position(), 12.)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=100.3):
            src._commit_sample(sample(12300), 2, observed_at=100.2)
            self.assertAlmostEqual(engine.raw_position(), 12.3)

    def test_confirmed_seek_repositions_lyrics_while_preserving_offset_and_playback(self):
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine.song = SongInfo(song_id=1, name='Song', artists='Artist', duration_ms=200000)
        engine.lyrics.lines = [(0., 'first'), (20., 'second')]
        engine._offset_correction = .5
        expected_lyric_time = engine._lyric_position(20.)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=100.):
            engine._apply_playing(True)
            engine._waiting_for_position = True
            token = engine.begin_panel_seek(1, 'Song', 'Artist')
            self.assertFalse(engine.apply_confirmed_seek(token, False, 100.))
            self.assertTrue(engine.apply_confirmed_seek(token, 20., 100.))
            snap = engine.snapshot()
            self.assertTrue(snap.position_ready)
            self.assertEqual(snap.position_revision, 1)
            self.assertEqual(snap.index, 1)
            self.assertAlmostEqual(snap.raw_position, 20.)
            self.assertAlmostEqual(snap.position, expected_lyric_time)
            self.assertTrue(engine._is_playing)

    def test_track_identity_and_delivery_precede_precise_source_refresh(self):
        source = Mock()
        with patch.object(netease_seek.ncm_boot, 'port_open', return_value=True), \
             patch.object(netease_seek.ncm_console, 'console') as get_console:
            console = get_console.return_value
            console.state.return_value = {'id': 67}
            self.assertFalse(netease_seek.seek(source, 'A', 'B', 1, 59.43, 200))
            console.control.assert_not_called()
            console.state.side_effect = [{'id': 1}, {'id': 1, 'positionMs': 2370},
                                         {'id': 1, 'positionMs': 59430, 'playing': False}]
            self.assertTrue(netease_seek.seek(source, 'A', 'B', 1, 59.43, 200))
            console.control.assert_called_once_with('seek', 59430)
            source.note_seek_request.assert_called_once_with(59.43, 1)

    def test_a_superseded_readback_never_reaches_the_lyric_clock(self):
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine.song = SongInfo(song_id=1, name='Song', artists='Artist', duration_ms=200000)
        source = engine._nstate = Mock()
        source.position_for_track.return_value = None
        source.progress_observation.return_value = None
        source.settling_audio_transition = False
        source.background_transition = None
        with patch('nf.ui.sync_engine.time.monotonic', return_value=10.50):
            engine._apply_playing(True)
            older = engine.begin_panel_seek(1, 'Song', 'Artist')
            latest = engine.begin_panel_seek(1, 'Song', 'Artist')
            self.assertFalse(engine.apply_confirmed_seek(older, 40., 10.0, playing=True))
            source.note_seek_request.assert_not_called()
            self.assertTrue(engine.apply_confirmed_seek(latest, 30., 10.1, playing=True))
            source.note_seek_request.assert_called_once_with(30., 1, observed_at=10.1, playing=True)
            self.assertAlmostEqual(engine._anchor_pos, 30.40)

    def test_pausing_during_readback_only_counts_the_playing_interval(self):
        engine = SyncEngine()
        self.addCleanup(engine.close)
        engine.song = SongInfo(song_id=1, name='Song', artists='Artist', duration_ms=200000)
        with patch('nf.ui.sync_engine.time.monotonic', return_value=10.50):
            engine._is_playing = False
            engine._rate = 0.
            engine._clock_state_since = 10.25
            token = engine.begin_panel_seek(1, 'Song', 'Artist')
            self.assertTrue(engine.apply_confirmed_seek(token, 20., 10.1, playing=True))
            self.assertAlmostEqual(engine.raw_position(), 20.15)

    def test_missing_background_service_never_launches_or_clicks_the_client(self):
        with patch.object(netease_seek.ncm_boot, 'port_open', return_value=False), \
             patch.object(netease_seek.ncm_console, 'console') as console:
            self.assertFalse(netease_seek.seek(None, 'A', 'B', 1, 30, 200))
            console.assert_not_called()

    def test_delivered_command_with_stale_position_is_not_reported_as_success(self):
        with patch.object(netease_seek.ncm_boot, 'port_open', return_value=True), \
             patch.object(netease_seek.ncm_console, 'console') as get_console, \
             patch.object(netease_seek.time, 'monotonic', side_effect=[10., 10.1, 11.]):
            console = get_console.return_value
            console.state.return_value = {'id': 1, 'positionMs': 65_000, 'playing': False}
            self.assertFalse(netease_seek.seek(None, 'A', 'B', 1, 30.25, 200))
            console.control.assert_called_once()


if __name__ == '__main__':
    unittest.main()
