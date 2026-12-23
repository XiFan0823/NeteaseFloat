"""Round-trip the currently shipped settings in an isolated Windows/Qt profile."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

home = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=home.name, QT_QPA_PLATFORM='offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QColorDialog, QFileDialog, QPushButton
from nf.config import CONFIG, Config, config_path
from nf.ui.settings_dialog import SettingsDialog


def choose(field):
    """Drive each kind through the actual widget, derive the expected config independently."""
    w = field.widget
    if field.kind == 'bool':
        w.click()
        return w.isChecked()
    if field.kind in ('int', 'float'):
        n = w.value() + w.singleStep()
        if n > w.maximum():
            n = w.value() - w.singleStep()
        w.setValue(n)
        return n
    if field.kind == 'choice':
        assert w.count() > 1, field.key
        w.setCurrentIndex((w.currentIndex()+1) % w.count())
        return w.currentData()
    if field.kind == 'slider':
        s = w._slide
        n = s.value() + 1 if s.value() < s.maximum() else s.value() - 1
        s.setValue(n)
        return round(n / field.factor / (100 if field.scale_x100 else 1), 4)
    if field.kind == 'text':
        value = 'Ctrl+Shift+F16' if 'hotkey' in field.key else 'Test Sans'
        w.setText(value)
        return value
    if field.kind == 'color':
        value = '#368B7C'
        with patch.object(QColorDialog, 'getColor', return_value=QColor(value)):
            w.click()
        return value
    if field.kind == 'path':
        if field.key == 'source.client_dir':
            with patch.object(QFileDialog, 'getExistingDirectory', return_value=home.name) as browse, \
                 patch.object(QFileDialog, 'getOpenFileName', return_value=('', '')):
                w.findChild(QPushButton).click()
                browse.assert_called_once()
            return home.name
        value = str(Path(home.name) / 'artwork.png')
        with patch.object(QFileDialog, 'getOpenFileName', return_value=(value, 'PNG')):
            w.findChild(QPushButton).click()
        return value
    raise AssertionError(f'untested settings field: {field.key}/{field.kind}')


class SettingsWiring(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.d = SettingsDialog()
        self.addCleanup(self.d.close)

    def test_all_editors_survive_failure_retry_restart_and_navigation(self):
        d = self.d
        fields = [(p, f) for p in d.pages for f in p.fields if not f.hidden]
        self.assertEqual(len(d.pages), 7)
        self.assertGreater(len(fields), 90)
        self.assertEqual(len(set(f.key for p,f in fields)), len(fields))
        self.assertTrue(CONFIG.save())
        disk_before = config_path().read_bytes()
        live_before = deepcopy(CONFIG.as_dict())
        expected = {}
        # A scale edit intentionally changes width and height. Edit those
        # afterward so their independent values are verified as well.
        for page, field in sorted(fields, key=lambda x:x[1].key != 'window.scale'):
            with self.subTest(field=field.key):
                d.goto_page(d.pages.index(page))
                old = d._page_value(page, field)
                expected[field.key] = choose(field)
                self.assertNotEqual(expected[field.key], old, field.key)
                self.assertEqual(d._page_value(page, field), expected[field.key], field.key)
                d.goto_home()
        self.assertEqual(CONFIG.as_dict(), live_before, 'unapplied drafts modified live settings')
        self.assertEqual(config_path().read_bytes(), disk_before)
        changed = Mock()
        d.applied.connect(changed)
        with patch('nf.ui.settings_dialog._fix_autostart', return_value=True) as startup:
            with patch('nf.config.os.replace', side_effect=PermissionError('test busy destination')):
                self.assertFalse(d._on_apply())
            startup.assert_not_called()
            changed.assert_not_called()
            self.assertEqual(CONFIG.as_dict(), live_before)
            self.assertEqual(config_path().read_bytes(), disk_before)
            for p,f in fields:
                self.assertEqual(d._page_value(p,f), expected[f.key], f.key)
            self.assertTrue(d._on_apply())
            startup.assert_called_once()
            changed.assert_called_once()
        fresh = Config()
        for key, value in expected.items():
            self.assertEqual(fresh.get(key), value, key)
        d.reload()
        for p,f in fields:
            self.assertEqual(d._page_value(p,f), expected[f.key], f.key)
        # Verify each immediate component switch, including a failed write on
        # the home card, a successful detail toggle and a full disk reload.
        for page in d.pages:
            key = page.switch_key
            if not key:
                continue
            card, detail = d._cards[key], d._page_switches[key]
            old = card.isChecked()
            self.assertEqual(detail.isChecked(), old)
            with patch.object(CONFIG, 'save', return_value=False):
                card.click()
            self.assertEqual(card.isChecked(), old, key)
            self.assertEqual(detail.isChecked(), old, key)
            detail.click()
            self.assertIs(Config().get(key), not old, key)
            self.assertEqual(card.isChecked(), not old, key)
            card.click()
            self.assertIs(Config().get(key), old, key)
            self.assertEqual(detail.isChecked(), old, key)
        print(f'Verified {len(fields)} editors and {len(d._cards)} component switches across {len(d.pages)} pages.')

    def test_rejected_login_registration_keeps_previous_profile_and_editable_draft(self):
        d = self.d
        field = next(f for p in d.pages for f in p.fields if f.key == 'behavior.autostart')
        before = field.widget.isChecked()
        field.widget.click()
        changed = Mock()
        d.applied.connect(changed)
        with patch('nf.win32_api.autostart_enabled', return_value=before), \
             patch('nf.win32_api.set_autostart', return_value=False) as write:
            self.assertFalse(d._on_apply())
        write.assert_called_once_with(not before)
        changed.assert_not_called()
        self.assertEqual(Config().get(field.key), before)
        self.assertEqual(CONFIG.get(field.key), before)
        self.assertEqual(field.widget.isChecked(), not before)
        with patch('nf.win32_api.autostart_enabled', return_value=not before), \
             patch('nf.win32_api.set_autostart') as write:
            self.assertTrue(d._on_apply())
        write.assert_not_called()
        self.assertEqual(Config().get(field.key), not before)

    def test_defaults_on_screen_match_the_renderer_even_on_a_new_profile(self):
        # Use a fresh profile regardless of earlier test order.
        previous = deepcopy(CONFIG.as_dict())
        self.addCleanup(lambda: (CONFIG.as_dict().clear(), CONFIG.as_dict().update(previous)))
        from nf.config import DEFAULTS
        CONFIG.as_dict().clear()
        CONFIG.as_dict().update(deepcopy(DEFAULTS))
        self.d.reload()
        effective = {
            'lyric.follow': True, 'lyric.scale': 1., 'lyric.size': 30,
            'lyric.trans_scale': .72, 'lyric.gap': 6, 'lyric.width': 760,
            'lyric.pad_x': 24, 'lyric.pad_y': 14, 'lyric.line_gap': 8,
            'lyric.gradient': True, 'lyric.transition': 'classic', 'lyric.anim_ms': 400,
            'window.corner_ratio': .13, 'window.cover_ratio': .72,
            'window.anim_scale': 1., 'window.cover_source_px': 500,
            'window.cover_flip_ms': CONFIG.get('window.flip_ms', 520),
        }
        for p in self.d.pages:
            for f in p.fields:
                if f.key in effective:
                    self.assertEqual(self.d._page_value(p,f), effective.pop(f.key),f.key)
        self.assertFalse(effective, effective)


if __name__ == '__main__':
    unittest.main(verbosity=2)
