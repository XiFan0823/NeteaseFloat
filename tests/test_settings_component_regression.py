import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
profile_folder = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = profile_folder.name
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage, QPainter
from PySide6.QtCore import Qt
from nf.config import CONFIG, Config, DEFAULTS, LAYOUT_REV
from nf.ui.settings_dialog import SettingsDialog
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine
from nf.app import Application


def main():
    app = QApplication([])
    with tempfile.TemporaryDirectory() as folder:
        config_file = Path(folder) / "config.json"
        config_file.write_text(json.dumps({"layout_rev": LAYOUT_REV,
                                           "window": {"x": 230}, "behavior": None}),
                               encoding="utf-8")
        with patch('nf.config.config_path', return_value=config_file):
            profile = Config()
            assert profile.get("window.x") == 230
            assert profile.get("behavior.autostart") == DEFAULTS["behavior"]["autostart"]
            profile.set("behavior.autostart", True, save=False)
            assert DEFAULTS["behavior"]["autostart"] is False

    CONFIG.set('window.style', 'island', save=False)
    CONFIG.set('window.x', 100, save=False)
    CONFIG.set('window.y', 16, save=False)
    dialog = SettingsDialog()
    dialog.reload()
    fields = {f.key: f for p in dialog.pages for f in p.fields}
    seek_key = 'behavior.ncm_control_on_launch'
    seek_checkbox = fields[seek_key].widget
    assert not seek_checkbox.isChecked()
    seek_checkbox.setChecked(True)
    dialog.reload()
    assert not seek_checkbox.isChecked(), 'unsaved seek setting leaked into the profile'
    for enabled in (True, False):
        seek_checkbox.setChecked(enabled)
        assert dialog._on_apply()
        assert Config().get(seek_key) is enabled
        dialog.reload()
        assert seek_checkbox.isChecked() is enabled
    # Movement while the settings page is open must not be undone by locking.
    CONFIG.set('window.x', 230, save=False)
    fields['window.lock_position'].widget.setChecked(True)
    dialog._collect()
    assert CONFIG.get('window.lock_position') is True
    assert CONFIG.get('window.x') == 230
    fields['window.x'].widget.setValue(310)
    dialog._collect()
    assert CONFIG.get('window.x') == 310
    dialog.reload()
    assert fields['window.lock_position'].widget.isChecked()

    applied = Mock()
    dialog.applied.connect(applied)
    dialog.show()
    fields['window.x'].widget.setValue(360)
    with patch('nf.config.os.replace', side_effect=PermissionError('config busy')), \
         patch.object(dialog, '_flash_button') as feedback:
        dialog._on_ok()
        assert dialog.isVisible(), 'OK closed the settings after a failed write'
        assert CONFIG.get('window.x') == 310, 'failed write changed the live configuration'
        assert fields['window.x'].widget.value() == 360, 'failed write lost the draft'
        applied.assert_not_called()
        feedback.assert_called_once_with('保存失败，请重试')
    assert dialog._on_apply() is True
    assert CONFIG.get('window.x') == 360
    applied.assert_called_once_with()

    switch_key = 'lyric.enabled'
    before_switch = bool(CONFIG.get(switch_key, False))
    with patch('nf.config.os.replace', side_effect=PermissionError('config busy')), \
         patch('nf.ui.settings_pages._restat') as update_ui:
        dialog._cards[switch_key].setChecked(not before_switch)
        assert dialog._cards[switch_key].isChecked() == before_switch
        assert bool(CONFIG.get(switch_key, False)) == before_switch
        update_ui.assert_not_called()

    engine = SyncEngine()
    engine.poll = lambda: False
    ov = Overlay(engine)
    ov._should_blank = lambda: True
    CONFIG.set('window.blank_width', 0, save=False)
    assert ov._blank_width_px() == 0
    assert ov._target_width() >= 1
    ov._expanded = ov._expand_anim = False
    ov._blank_morph = 1.0
    image = QImage(400, 80, QImage.Format_ARGB32_Premultiplied)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    ov._paint_island(painter)
    painter.end()
    assert not any(image.pixelColor(x, y).alpha() for y in range(80) for x in range(400))
    for value in (2, 40, 120, 317, 600):
        CONFIG.set('window.blank_width', value, save=False)
        assert abs(ov._blank_width_px() - value) <= 1
    # Group hide must include secondary island, lyrics and expanded panel.
    class Part:
        def __init__(self): self.visible = True
        def hide(self): self.visible = False
        def isVisible(self): return self.visible
    class Host(Part):
        def __init__(self):
            super().__init__()
            self._lyric_win, self._quick_panel = Part(), Part()
            self._user_hidden = False
        def force_show(self):
            self.visible = True
            self._lyric_win.visible = True
    main_host, second = Host(), Host()
    owner = SimpleNamespace(overlay=main_host, _second=second)
    Application.toggle_components(owner)
    for host in (main_host, second):
        assert host._user_hidden and not host.visible
        assert not host._lyric_win.visible and not host._quick_panel.visible
    Application.toggle_components(owner)
    assert main_host.visible and second.visible and main_host._lyric_win.visible
    ov.close()
    dialog.close()
    app.quit()
    print('PASS: stale coordinates, position lock, zero/short blank width, all-component visibility')


if __name__ == '__main__':
    main()
