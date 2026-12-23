"""Settings transactions, interrupted transitions and audio lifetime regressions."""
import copy
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
os.environ['NETEASEFLIGHT_HOME'] = tempfile.mkdtemp(prefix='nf_settings_isolation_')
from PySide6.QtCore import QAbstractAnimation, QEventLoop, QTimer, Qt
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.ui.settings_dialog import SettingsDialog
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine
from nf.ui.quick_panel import QuickPanel
from nf.ui.lyric_window import LyricWindow
from nf.ui import motion
from nf.app import Application, HotkeyFilter


def flatten(data, prefix=''):
    result = {}
    for key, value in data.items():
        key = prefix + key
        if isinstance(value, dict):
            result.update(flatten(value, key + '.'))
        else:
            result[key] = value
    return result


def pump(ms):
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def check_settings_page_motion(dialog, app):
    CONFIG.set('window.animations_off', True, save=False)
    dialog.show()
    app.processEvents()
    stack_bounds = dialog.stack.geometry()
    dialog.goto_page(0)
    app.processEvents()
    assert dialog.stack.geometry() == stack_bounds, 'the back button moved the page viewport'
    page_bounds = dialog.page_widgets[0].geometry()
    dialog.goto_home()

    CONFIG.set('window.animations_off', False, save=False)
    CONFIG.set('window.anim_scale', 3.0, save=False)
    dialog.goto_page(0)
    app.processEvents()
    assert dialog.page_widgets[0].geometry() == page_bounds, 'navigation moved the page layout'
    fade = dialog._page_fade
    animation = fade._animation
    assert fade.isVisible() and fade.testAttribute(Qt.WA_TransparentForMouseEvents)
    assert animation.duration() == 160 and animation.state() == QAbstractAnimation.Running
    incoming = dialog.stack.currentWidget()
    assert fade._brush == incoming.palette().brush(incoming.backgroundRole())
    animation.setCurrentTime(40)
    assert abs(fade._opacity - .30 * .75 ** 3) < 1e-6, fade._opacity

    for _ in range(12):
        dialog.goto_home()
        dialog.goto_page(0)
        app.processEvents()
        assert dialog._page_fade._animation is animation
        assert dialog.stack.currentIndex() == 1
        assert dialog.stack.geometry() == stack_bounds
        assert fade.isVisible(), 'the incoming page fade was cancelled by layout'
        assert dialog.page_widgets[0].geometry() == page_bounds
    animation.setCurrentTime(animation.duration())
    assert animation.state() == QAbstractAnimation.Stopped and not fade.isVisible()
    CONFIG.set('window.anim_scale', .30, save=False)
    dialog.goto_home()
    assert animation.duration() == 36
    dialog.hide()
    assert animation.state() == QAbstractAnimation.Stopped
    CONFIG.set('window.animations_off', True, save=False)
    dialog.show()
    dialog.goto_page(0)
    assert not fade.isVisible() and dialog.page_widgets[0].geometry() == page_bounds
    dialog.hide()
    print('PASS settings page bounds, capped easing, rapid navigation, and animations-off')


def main():
    app = QApplication([])
    for key, value in {'window.style': 'island', 'window.width': 292,
                       'window.height': 37, 'window.scale': .45,
                       'window.opacity': .9537, 'window.x': 110, 'window.y': 16,
                       'window.blank_width': 0, 'window.blank_clock': False,
                       'window.show_text': False, 'window.island_fps': 240}.items():
        CONFIG.set(key, value, save=False)
    base = copy.deepcopy(CONFIG.as_dict())
    d = SettingsDialog()
    # Reload must not invoke scale callbacks or round unrelated values.
    d.reload()
    d._collect()
    assert CONFIG.as_dict() == base, 'no-op save mutated settings'
    check_settings_page_motion(d, app)
    CONFIG._data = copy.deepcopy(base)
    checked = 0
    for page in d.pages:
        for field in page.fields:
            if field.widget is None:
                continue
            CONFIG._data = copy.deepcopy(base)
            d.reload()
            before = flatten(CONFIG.as_dict())
            current = page.values()[field.key]
            if field.kind == 'bool':
                value = not current
            elif field.kind == 'choice':
                options = [v for _, v in field.items if v != current]
                if not options:
                    continue
                value = options[0]
            elif field.kind in ('int', 'float'):
                value = field.lo if current != field.lo else field.hi
            elif field.kind == 'slider':
                position = field.lo if field.slider_position(current) != field.lo else field.hi
                # Actual widget signal exercises scale coupling too.
                field.widget._slide.setValue(int(position))
                value = page.values()[field.key]
            elif field.kind == 'color':
                value = '#123456' if current != '#123456' else '#654321'
            else:
                value = 'test-value'
            if field.kind != 'slider':
                page._apply(field, value)
            assert CONFIG.as_dict() == base, ('editing leaked before Apply', field.key)
            d._collect()
            after = flatten(CONFIG.as_dict())
            differences = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
            allowed = {field.key}
            if field.key == 'window.scale':
                allowed |= {'window.width', 'window.height'}
            assert differences <= allowed, (field.key, differences)
            assert after[field.key] == value, (field.key, after[field.key], value)
            checked += 1
    CONFIG._data = copy.deepcopy(base)
    d.reload()
    fields = {f.key: f for p in d.pages for f in p.fields}
    fields['window.width'].widget.setValue(360)
    fields['window.scale'].widget._slide.setValue(90)
    assert fields['window.width'].widget.value() == 720
    for _ in range(20):
        fields['window.scale'].widget._slide.setValue(45)
        fields['window.scale'].widget._slide.setValue(90)
    assert fields['window.width'].widget.value() == 720
    assert fields['window.height'].widget.value() == 74
    d.goto_page(0)
    d.goto_home()
    d.goto_page(0)
    assert fields['window.width'].widget.value() == 720, 'navigation lost draft'
    d.reject()
    assert CONFIG.as_dict() == base, 'Cancel changed scale/config'
    d.reload()
    CONFIG.set('lyric.x', 500, save=False)
    CONFIG.set('lyric.follow', False, save=False)
    fields['window.lock_position'].widget.setChecked(True)
    d._collect()
    assert CONFIG.get('lyric.x') == 500 and CONFIG.get('lyric.follow') is False
    assert CONFIG.get('window.opacity') == .9537
    print('PASS isolated writes for', checked, 'fields; drafts, Cancel, scale roundtrips and external positions')

    CONFIG._data = copy.deepcopy(base)
    with patch.object(Overlay, '_ensure_spectrum'), patch.object(Overlay, '_poll'):
        w = Overlay(SyncEngine())
        w._should_blank = lambda: False
        w.show()
        pump(30)
        geom = w.geometry()
        w._user_hidden = True
        w.hide()
        with patch.object(w, '_apply_geometry_from_config') as layout, patch.object(w, '_maybe_rebuild_cover') as cover:
            CONFIG.set('window.accent_color', '#123456', save=False)
            w.apply_config()
            assert not layout.called and not cover.called
        assert w.geometry() == geom and not w.isVisible(), 'saving color revealed/moved island'
        w._user_hidden = False
        w.show()
        w._toggle_panel()
        CONFIG.set('window.height', 46, save=False)
        host = w.geometry()
        w.apply_config()
        assert w.geometry() == host and w._settings_pending
        pump(600)
        w._toggle_panel()
        pump(700)
        assert not w._expand_anim and not w._settings_pending and w.height() == 46
        CONFIG.set('behavior.reflow_interval_ms', 250, save=False)
        w.apply_config()
        assert w._poll_timer.interval() == 250
        lyric = LyricWindow(w)
        CONFIG.set('lyric.follow', False, save=False)
        CONFIG.set('lyric.x', 0, save=False)
        CONFIG.set('lyric.y', 0, save=False)
        lyric.apply_geometry()
        assert (lyric.x(), lyric.y()) == (0, 0), 'free lyrics ignored zero coordinates'
        lyric.set_pair('第一句', 'First line', (1, 1))
        lyric.set_pair('Second line', '第二句', (1, 2))
        assert lyric._anim_k == 0.0
        at = lyric._anim_at
        with patch('nf.ui.motion.now', return_value=at + .1):
            lyric.tick()
            progress = lyric._anim_from / lyric._anim_to
            CONFIG.set('window.anim_scale', 2., save=False)
            CONFIG.set('lyric.size', 40, save=False)
            lyric.reload_config()
            lyric.tick()
            assert abs(lyric._anim_from / lyric._anim_to - progress) < 1e-8
        lyric.close()
        CONFIG.set('window.anim_scale', 1., save=False)
        # Changing size and an explicit x together must respect the new x.
        CONFIG.set('window.x', 200, save=False)
        CONFIG.set('window.width', 400, save=False)
        w.apply_config()
        logical = w._collapse_host_target or w.geometry()
        assert logical.x() == 200, logical
        w.release_resources()
    print('PASS selective layout, hidden state, transition save, poll interval and explicit position')

    # Closing a capture while read is in flight used to risk native crashes.
    entered, leave, closed = threading.Event(), threading.Event(), threading.Event()
    capture = SimpleNamespace(read=lambda: (entered.set(), leave.wait(2), [99])[-1],
                              close=closed.set)
    fake = SimpleNamespace(_spectrum=capture, _snap=SimpleNamespace(is_playing=True),
                           _should_blank=lambda: False, _spec_thread=None,
                           _spec_manual=False, _spec_recheck=False)
    fake._spectrum_sample_once = lambda cap: Overlay._spectrum_sample_once(fake, cap)
    fake._stop_spectrum_thread = lambda: Overlay._stop_spectrum_thread(fake)
    Overlay._start_spectrum_thread(fake)
    assert entered.wait(1)
    begin = time.monotonic()
    Overlay._retire_spectrum(fake)
    assert time.monotonic() - begin < .05 and not closed.is_set()
    fake._spectrum = object()
    leave.set()
    assert closed.wait(1)
    assert fake._spec_levels is None, 'old capture overwrote new spectrum'
    print('PASS audio retire is nonblocking, no close/read race or stale samples')

    def panel_at(intervals):
        panel = SimpleNamespace(_anim_tick_at=0., _btn_target={'play': 1.},
            _btn_press={'play': 0.}, _bar_hover=0., _bar_target=1., _cover_fade=1.,
            _hover=True, _hover_p=0., _content_e=0., update=lambda: None,
            _anim_timer=SimpleNamespace(stop=lambda: None))
        clock = 0.
        for delta in intervals:
            clock += delta
            with patch('nf.ui.motion.now', return_value=clock):
                QuickPanel._anim_step(panel)
        return (panel._btn_press['play'], panel._bar_hover, panel._hover_p, panel._content_e)
    slow, fast = panel_at([.016]*6), panel_at([.008]*12)
    assert all(abs(a-b) < 1e-8 for a,b in zip(slow,fast)), (slow,fast)
    assert all(abs(a-b) < 1e-8 for a,b in zip(slow,panel_at([.01,.03,.006,.05])))
    def bands(interval, count, response):
        CONFIG.set('window.bar_response', response, save=False)
        owner = SimpleNamespace(_band_env=SimpleNamespace(values=[0.]), _band_smooth_at=0.)
        for i in range(count):
            Overlay._smooth_bands(owner, (i+1)*interval, [1.])
        return owner._band_env.values[0]
    assert abs(bands(.008, 12, .7) - bands(.016, 6, .7)) < 1e-8
    assert bands(.016, 6, 1.) > bands(.016, 6, 0.)
    owner = SimpleNamespace(hotkey=Mock(), _hotkey_settings=Application._hotkey_config(),
                            _hotkey_config=Application._hotkey_config)
    Application._apply_hotkey_settings(owner)
    assert not owner.hotkey.register.called
    CONFIG.set('behavior.own_hotkeys_enabled', False, save=False)
    listener = SimpleNamespace(unregister_listener=Mock())
    assert HotkeyFilter.register_listener(listener) == 0
    assert listener.unregister_listener.called
    for value in (.3, 3.):
        CONFIG.set('window.anim_scale', value, save=False)
        assert motion.scale() == value
    print('PASS time-based motion across 60/120Hz/jitter; hotkey isolation and advertised speed range')
    d.close()
    app.quit()


if __name__ == '__main__':
    main()
