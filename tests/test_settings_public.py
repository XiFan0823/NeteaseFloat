"""Check the public labels, search, drafts and compact layout in an isolated profile."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

home = tempfile.TemporaryDirectory()
os.environ.update(NETEASEFLIGHT_HOME=home.name, QT_QPA_PLATFORM='offscreen')
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from PySide6.QtWidgets import QApplication, QDialogButtonBox
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from nf.config import CONFIG
from nf.app import Application
from nf.ui.settings_dialog import SettingsDialog


class PublicSettings(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.d = SettingsDialog()
        self.addCleanup(self.d.close)
        self.d.show()
        self.app.processEvents()
        self.fields = {f.key: f for p in self.d.pages for f in p.fields}

    def test_motion_names_keep_saved_values(self):
        choice = self.fields['lyric.transition']
        self.assertEqual(choice.items, [('整组淡入淡出', 'classic'), ('逐行上推', 'continuous')])
        for name, value in choice.items:
            CONFIG.set(choice.key, value, save=False)
            self.d.reload()
            self.assertEqual(choice.widget.currentText(), name)
            self.assertIn('下一句' if value == 'continuous' else '两行', self.d.motion_hint.text())
        duration = self.fields['lyric.anim_ms'].widget
        self.assertEqual((duration.minimum(), duration.maximum()), (80, 1500))
        for f in self.fields.values():
            self.assertNotIn('**', f.tip)
            self.assertFalse(f.tip.endswith('…'), f.key)
            if f.widget is not None:
                self.assertEqual(f.widget.accessibleName(), f.label)
        self.assertIn('仅限本机', self.fields['behavior.ncm_control_on_launch'].tip)

    def test_search_reaches_visible_control_without_saving(self):
        d = self.d
        width = self.fields['window.width'].widget
        old_width = CONFIG.get('window.width')
        width.setValue(888)
        for text, target in [('上推','lyric.transition'), ('液态玻璃','window.liquid_glass_enabled'),
                             ('动画时长倍率','window.anim_scale'), ('换句时长','lyric.anim_ms')]:
            d.search.setFocus()
            d.search.setText(text)
            QTest.keyClick(d.search, Qt.Key_Return)
            self.app.processEvents()
            editor = self.fields[target].widget
            self.assertTrue(editor.isVisibleTo(d), text)
            area = d.stack.currentWidget().viewport()
            self.assertTrue(area.rect().contains(editor.mapTo(area, editor.rect().center())), text)
            self.assertTrue(d.isVisible())
        d.search.setFocus()
        d.search.setText('不存在的词')
        QTest.keyClick(d.search, Qt.Key_Return)
        self.assertTrue(d.isVisible())
        self.assertEqual(CONFIG.get('window.width'), old_width)
        self.assertEqual(width.value(), 888)
        self.assertIn('未找到', d.feedback.text())

    def test_reopening_visible_dialog_keeps_unsaved_changes(self):
        field = self.fields['lyric.anim_ms'].widget
        field.setValue(871)
        self.settings_dialog = self.d
        Application.open_settings(self)
        self.assertEqual(field.value(), 871)

    def test_keyboard_search_and_selection(self):
        d = self.d
        QTest.keyClick(d, Qt.Key_F, Qt.ControlModifier)
        self.app.processEvents()
        self.assertTrue(d.search.hasFocus())
        d.search.setText("上推")
        d._suggest("上推")
        self.app.processEvents()
        QTest.keyClick(d.search, Qt.Key_Return)
        self.app.processEvents()
        self.assertTrue(d.isVisible())
        self.assertEqual(d.stack.currentIndex(), 4)
        self.assertFalse(d.completer.popup().isVisible())
        self.fields["lyric.transition"].widget.setCurrentIndex(0)
        self.assertIn("两行", d.motion_hint.text())
        self.fields["lyric.transition"].widget.setCurrentIndex(1)
        self.assertIn("下一句", d.motion_hint.text())
        for key in ("lyric.anim_ms", "window.width"):
            editor = self.fields[key].widget
            self.assertGreater(editor.lineEdit().width(), 65)

    def test_compact_screen_and_labels(self):
        d = self.d
        d.resize(620, 410)
        self.app.processEvents()
        self.assertLessEqual(d.width(), 620)
        for i in range(8):
            d.goto_page(i-1) if i else d.goto_home()
            self.app.processEvents()
            self.assertEqual(d.stack.currentWidget().horizontalScrollBar().maximum(), 0, i)
            box = d.findChild(QDialogButtonBox)
            self.assertEqual(box.button(QDialogButtonBox.Apply).text(), "应用")
            self.assertTrue(box.isVisibleTo(d))


if __name__ == '__main__':
    unittest.main(verbosity=2)
