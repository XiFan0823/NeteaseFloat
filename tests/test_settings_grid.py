"""Structural/behavioral grid tests for the current single-island edition.

Every real editor is independently changed, saved and reloaded by
test_settings_wiring.py. Here verify ownership, external edits, browsing,
legacy-profile isolation, and fixed navigation while scrolled.
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

home = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=home.name, QT_QPA_PLATFORM='offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtWidgets import QApplication, QScrollArea
from nf.config import CONFIG
from nf.app import Application
from nf.ui.settings_dialog import SettingsDialog
from nf.ui import settings_pages, styles


class SettingsGrid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.d = SettingsDialog()
        self.addCleanup(self.d.close)

    def test_hidden_and_visible_controls_have_one_owner(self):
        d = self.d
        fields = [f for p in d.pages for f in p.fields]
        keys = [f.key for f in fields]
        self.assertEqual(len(keys), len(set(keys)))
        excluded = {f.key for f in fields if f.hidden}
        self.assertEqual(excluded, set(d._cards) | {'behavior.own_hotkey_sends'})
        self.assertEqual(set(d._cards), set(d._page_switches))
        self.assertEqual([p.title for p in d.pages if not p.switch_key], ['灵动岛', '右键面板'])
        self.assertTrue(all(p.fields and not p.per_style for p in d.pages))
        self.assertTrue(all(bool(f.hidden) == (f.widget is None) for f in fields))
        # Building a schema for inspection must never redirect the live page's
        # reset callback into dummy fields.
        settings_pages._build_pages()
        settings_pages._sync_xy_widgets(142, 23)
        row = {f.key:f.widget for f in d.pages[0].fields}
        self.assertEqual((row['window.x'].value(),row['window.y'].value()),(142,23))

    def test_reload_changes_only_the_expanded_keys_and_keeps_scroll_navigation_fixed(self):
        d = self.d
        for key, value in [('window.scale',1.65), ('window.bar_width',4), ('window.bar_scroll_speed',101),
                           ('window.text_color','#163A52'), ('window.show_text',True)]:
            CONFIG.set(key, value, save=False)
        d.reload()
        p = d.pages[0]
        for key in ('window.scale','window.bar_width','window.bar_scroll_speed','window.text_color','window.show_text'):
            field = next(f for f in p.fields if f.key==key)
            self.assertEqual(d._page_value(p,field),CONFIG.get(key),key)
        d.show()
        for i, p in enumerate(d.pages):
            d.goto_page(i)
            self.app.processEvents()
            scroll = d.stack.currentWidget()
            self.assertIsInstance(scroll,QScrollArea)
            self.assertFalse(scroll.isAncestorOf(d.btn_back))
            scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
            self.assertTrue(d.btn_back.isVisibleTo(d))
            d.btn_back.click()
            self.assertEqual(d.stack.currentIndex(),0)
        for old_pref, card_on, island_on in (('card',True,False),('card',False,True),('island',True,True)):
            CONFIG.set('window.style',old_pref,save=False)
            CONFIG.set('window.card_enabled',card_on,save=False)
            CONFIG.set('window.island_enabled',island_on,save=False)
            self.assertEqual(Application._assign_styles(None),('island',None))
            self.assertEqual(styles.active_styles(),['island'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
