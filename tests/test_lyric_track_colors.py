"""A cross-track outgoing lyric keeps its own gradient through cache rebuilds."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
temp = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = temp.name

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication
from nf.config import CONFIG
from nf.netease import SongInfo
from nf.ui.lyric_window import LyricWindow


class Palette:
    def __init__(self):
        self.engine = SimpleNamespace(song=SongInfo(song_id=1, name='normal A'))
        self.color = QColor('#e23d7a')
        self._expand_anim = False

    def _colors(self):
        return QColor(self.color), QColor(self.color)

    def gradient_pair(self, base, amount):
        return QColor(self.color), QColor(self.color).lighter(130)


def invalidate(w):
    # These invalidations also happen when a new song's cover/palette arrives.
    w._strip_key = w._old_strip_key = None


def names(pair):
    return tuple(c.name() for c in pair)


def finish(w):
    w._anim_at -= 5
    w.tick()


def main():
    app = QApplication([])
    for key, value in {'lyric.follow': False, 'lyric.width': 750,
                       'lyric.color_mode': 'bar', 'lyric.gradient': True,
                       'window.animations_off': False, 'lyric.anim_ms': 320}.items():
        CONFIG.set(key, value, save=False)
    palette = Palette()
    w = LyricWindow(palette)
    try:
        w.set_pair('Original lyric', '原来的翻译', cue=(1, 3))
        w.apply_geometry()
        old_image = w._text_strip().toImage()
        old_colors = names(w.text_colors())
        palette.engine.song = SongInfo(song_id=2, name='instrumental B')
        palette.color = QColor('#28a8dc')
        invalidate(w)
        assert w._text_strip().toImage() == old_image, 'new cover dyed outgoing lyric'

        w.set_pair('纯音乐，请欣赏', '', cue=(2, -1))
        assert w._anim_active and w._old1 == 'Original lyric'
        assert names(w._old_colors) == old_colors
        assert w._old_text_strip().toImage() == old_image
        assert names(w.text_colors())[0] == '#28a8dc'
        invalidate(w)
        assert w._old_text_strip().toImage() == old_image, 'palette invalidation repainted old sentence'
        finish(w)
        assert not w._anim_active and w._line1 == '纯音乐，请欣赏'
        print('PASS: normal -> instrumental scrolls; outgoing gradient is pixel-identical during cover changes')

        pure_colors = names(w.text_colors())
        palette.engine.song = SongInfo(song_id=3, name='normal C')
        palette.color = QColor('#4eac65')
        invalidate(w)
        w.set_pair('New normal lyric', '新翻译', cue=(3, 0))
        assert w._anim_active and w._old1 == '纯音乐，请欣赏'
        assert names(w._old_colors) == pure_colors
        assert names(w.text_colors())[0] == '#4eac65'
        finish(w)
        assert w._line1 == 'New normal lyric'
        print('PASS: instrumental -> normal uses the same push with independently preserved outgoing colours')

        w.clear()
        palette.engine.song = SongInfo(song_id=4, name='instrumental D')
        w.set_pair('纯音乐，请欣赏', '', cue=(4, -1))
        w._text_strip()
        palette.engine.song = SongInfo(song_id=5, name='instrumental E')
        palette.color = QColor('#be72ca')
        invalidate(w)
        stamp = w._last_anim_at
        w.set_pair('纯音乐，请欣赏', '', cue=(5, -1))
        assert not w._anim_active and w._last_anim_at == stamp
        assert names(w.text_colors())[0] == '#be72ca'
        print('PASS: instrumental -> instrumental changes colours without replaying an identical message')

        palette.engine.song = SongInfo(song_id=6, name='normal F')
        palette.color = QColor('#d89b25')
        w.set_pair('Latest normal lyric', '最新翻译', cue=(6, 0))
        first_start = w._last_anim_at
        w.set_pair('Latest normal lyric', '最新翻译', cue=(6, 0))
        assert w._last_anim_at == first_start and w._pending_pair is None
        palette.engine.song = SongInfo(song_id=7, name='instrumental G')
        palette.color = QColor('#5f89d9')
        w.set_pair('纯音乐，请欣赏', '', cue=(7, -1))
        queued = w._pending_pair
        for _ in range(20):
            w.set_pair('纯音乐，请欣赏', '', cue=(7, -1))
        assert w._pending_pair == queued
        finish(w)
        assert w._line1 == '纯音乐，请欣赏' and w._anim_active
        assert names(w._old_colors)[0] == '#d89b25'
        finish(w)
        assert w._pending_pair is None and not w._anim_active
        assert names(w.text_colors())[0] == '#5f89d9'
        print('PASS: rapid mixed switches coalesce; repeated notifications do not replay a push')
    finally:
        w._background_contrast.close()
        w.close()
        app.processEvents()


if __name__ == '__main__':
    main()
