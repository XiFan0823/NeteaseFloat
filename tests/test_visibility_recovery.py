"""All automatic hide reasons preserve user intent and recover when cleared."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name

from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.app import Application
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import State, SyncEngine

app = QApplication([])
CONFIG.set('window.style', 'island', save=False)
CONFIG.set('window.blank_width', 0, save=False)
CONFIG.set('window.blank_when_idle', True, save=False)
CONFIG.set('behavior.hide_when_fullscreen', True, save=False)
engine = SyncEngine()
engine.poll = lambda: False
engine._nstate = False
with patch.object(Overlay, '_ensure_spectrum'):
    w = Overlay(engine)

def show():
    w._config_show = True
    w.show()
    w._config_show = False

try:
    show()
    w._blank_morph = 1.
    w._sync_pause_visibility()
    assert w._pause_auto_hidden and not w.isVisible()
    with patch('nf.win32_api.is_fullscreen_foreground', return_value=True):
        w._fullscreen_guard()
    assert w._hidden_by_fullscreen
    w._blank_morph = .95
    w._sync_pause_visibility()
    assert not w.isVisible(), 'resume must not override fullscreen suppression'
    with patch('nf.win32_api.is_fullscreen_foreground', return_value=False):
        w._fullscreen_guard()
    assert w.isVisible(), 'resume must recover after fullscreen ends'

    # Fullscreen exits while still paused: no briefly visible native window.
    w._blank_morph = 1.
    w._sync_pause_visibility()
    w._hidden_by_fullscreen = True
    with patch('nf.win32_api.is_fullscreen_foreground', return_value=False):
        w._fullscreen_guard()
    assert not w.isVisible()
    w._blank_morph = .95
    w._sync_pause_visibility()
    assert w.isVisible()

    # User explicitly hides while suppressed; disabling the fullscreen option
    # or receiving a playing refresh may not countermand that decision.
    w.hide()
    w._user_hidden = True
    w._hidden_by_fullscreen = True
    CONFIG.set('behavior.hide_when_fullscreen', False, save=False)
    w._fullscreen_guard()
    assert not w.isVisible()
    w._pause_auto_hidden = True
    w._blank_morph = 0.
    w._sync_pause_visibility()
    assert not w.isVisible()

    # A tray click while the island is automatically hidden must not mark it
    # as manually hidden and leave it invisible when playback resumes.
    w._user_hidden = False
    w._hidden_by_fullscreen = False
    w._pause_auto_hidden = True
    w._blank_morph = w._blank_morph_want = 1.0
    engine.state = State.NO_LYRIC
    engine._apply_playing(False)
    w._snap = engine.snapshot()
    w._idle_since = -100.
    CONFIG.set('window.blank_after_idle_ms', 2000, save=False)
    controller = SimpleNamespace(overlay=w, _second=None)
    Application.toggle_components(controller)
    assert not w._user_hidden, 'tray action converted automatic pause hide into manual hide'
    assert not w.isVisible(), 'zero-width paused island must not open a blank window'
    engine._apply_playing(True)
    w.refresh_from_engine()
    w._tick()
    assert w.isVisible(), 'after resuming, the tray action must not prevent recovery'
    print('PASS: pause/fullscreen/user-hidden interactions recover without unintended shows')
finally:
    w.release_resources()
    w.close()
    engine.close()
    app.processEvents()
