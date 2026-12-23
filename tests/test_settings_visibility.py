"""Exercise the actual settings cards, scroll pages and visible labelled controls."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

home = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=home.name, QT_QPA_PLATFORM='offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtWidgets import QApplication, QCheckBox, QFormLayout, QGroupBox, QPushButton
from nf.ui.settings_dialog import SettingsDialog

REQUIRED = {
    "灵动岛": ["window.width", "window.scale", "window.bar_sensitivity", "window.font_family", "window.liquid_glass_enabled"],
    "右键面板": ["window.expand_scale", "window.expand_ms", "window.collapse_ms"],
    "暂停显示": ["window.blank_width", "window.blank_clock_seconds"],
    "独立歌词窗": ["lyric.size", "lyric.gap", "lyric.align_horizontal", "lyric.anim_ms"],
    "播放控制与热键": ["behavior.own_hotkey_play", "behavior.bare_arrows_global"],
    "音乐源与缓存": ["source.client_dir", "behavior.ncm_control_on_launch", "source.resolve_mode"],
    "其他设置": ["window.anim_scale", "behavior.start_minimized"],
}


class SettingsNavigation(unittest.TestCase):
    def test_all_cards_lead_to_their_own_visible_labelled_fields_and_back(self):
        app = QApplication.instance() or QApplication([])
        d = SettingsDialog()
        self.addCleanup(d.close)
        d.show()
        self.assertEqual([p.title for p in d.pages], list(REQUIRED))
        self.assertEqual(d.stack.count(), 1 + len(REQUIRED))
        home_page = d.stack.widget(0)
        cards = {box.title(): box for box in home_page.findChildren(QGroupBox)}
        self.assertEqual(set(cards), set(REQUIRED))
        self.assertFalse(any("高级" in cb.text() for cb in d.findChildren(QCheckBox)))
        for idx, page in enumerate(d.pages):
            with self.subTest(page=page.title):
                self.assertEqual(d.stack.currentIndex(), 0)
                button, = cards[page.title].findChildren(QPushButton)
                button.click()   # deliver only a Qt signal to this test dialog
                app.processEvents()
                self.assertEqual(d.stack.currentIndex(), idx+1)
                self.assertTrue(d.btn_back.isVisibleTo(d))
                self.assertIn(page.title, d.lb_where.text())
                fields = {f.key:f for f in page.fields}
                for key in REQUIRED[page.title]:
                    f = fields[key]
                    w = f.widget
                    self.assertIsNotNone(w, key)
                    self.assertTrue(w.isVisibleTo(d), key)
                    group = w.parentWidget()
                    self.assertIsInstance(group, QGroupBox, key)
                    self.assertIsInstance(group.layout(), QFormLayout)
                    label = group.layout().labelForField(w)
                    self.assertEqual(label.text(), f.label, key)
                    self.assertTrue(label.isVisibleTo(d), key)
                if page.switch_key:
                    self.assertTrue(d._page_switches[page.switch_key].isVisibleTo(d))
                    self.assertIsNone(fields[page.switch_key].widget, "duplicate switch in page content")
                d.btn_back.click()
                app.processEvents()
                self.assertFalse(d.btn_back.isVisibleTo(d))
                self.assertTrue(button.isVisibleTo(d))


if __name__ == '__main__':
    unittest.main(verbosity=2)
