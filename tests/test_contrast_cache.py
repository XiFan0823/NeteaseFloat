import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
os.environ['QT_QPA_PLATFORM'] = 'offscreen'
home = tempfile.TemporaryDirectory()
os.environ['NETEASEFLIGHT_HOME'] = home.name
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QColor, QPixmap, QPainter
from PySide6.QtCore import QPointF, Qt
from nf.ui.overlay import Overlay
from nf.ui.lyric_window import LyricWindow
from nf.ui.sync_engine import SyncEngine
from nf.ui.background_contrast import LyricBackdrop, dark_background, island_brightness, srgb_luminance

app = QApplication([])
w = Overlay(SyncEngine())
lyric = LyricWindow(w)
lyric._line1, lyric._line2 = '测试描边缓存', 'Test lyric outlines'
lyric.text_colors = lambda: (QColor('#501b37'), QColor('#75344f'))
calls = []
original = lyric._draw_line
def traced(*args, **kwargs):
    calls.append(1)
    return original(*args, **kwargs)
lyric._draw_line = traced
strip = lyric._text_strip()
color_calls = []
colors = lyric.text_colors
def traced_colors():
    color_calls.append(1)
    return colors()
lyric.text_colors = traced_colors
pm = QPixmap(lyric.size())
pm.fill(Qt.transparent)
p = QPainter(pm)
with patch.object(lyric, '_edge_from_alpha', wraps=lyric._edge_from_alpha) as build_edge:
    for alpha in (0.1, 0.4, 0.7, 1.0, 0.5, 0.0, 1.0):
        lyric._background_contrast._changed(alpha)
        lyric._draw_cached_strip(p, QPointF(0, 0), strip)
p.end()
assert len(calls) == 2, f'Fade rebuilt glyphs: {len(calls)}'
build_edge.assert_called_once()
# A cached palette may be shared by both strips; fading must not cause more
# than their initial lookups regardless of that cache being warm or cold.
assert len(color_calls) <= 2, f'Fade recomputed cover palette: {len(color_calls)}'
assert all(island_brightness(i, i, i) == i for i in range(256))
assert dark_background([0]*32)
assert dark_background([12]*32)
assert not dark_background([13]*32)
assert dark_background([17]*32, True)
assert not dark_background([18]*32, True)
assert not dark_background([180]*32)
assert dark_background([8]*22 + [220]*10), 'bright text prevented detection'
assert not dark_background([8]*21 + [80]*11), 'a partial dark area enabled the rim'
assert dark_background([8]*21 + [80]*11, True), 'one pixel should not toggle the rim'
assert not dark_background([8]*16 + [80]*16, True)
assert dark_background([100]*7, True) and not dark_background([0]*7)
navy = [island_brightness(*p) for p in ((6,22,47), (7,23,49), (7,24,50), (8,25,53))] * 8
for prior in (True, False):
    assert not dark_background(navy, prior), 'blue desktop is distinct from the black island'
    assert not dark_background([island_brightness(0, 0, 155)]*32, prior)
    assert dark_background([island_brightness(3, 7, 16)]*32, prior)
island = w._background_contrast
island._received(navy)
assert not island.dark and w._contrast_alpha == 0
island._received([0]*32)
island.fade.setCurrentTime(island.fade.duration())
assert island.dark and w._contrast_alpha > .99
island._received(navy)
island.fade.setCurrentTime(island.fade.duration() // 2)
assert not island.dark and 0 < w._contrast_alpha < 1
island.fade.setCurrentTime(island.fade.duration())
assert w._contrast_alpha == 0
m = lyric._background_contrast
m._changed(0.0)

def sample(at, main_gray, translation_gray=None):
    colors = (main_gray, main_gray if translation_gray is None else translation_gray)
    rows = tuple((srgb_luminance(gray, gray, gray),) * 32 for gray in colors)
    backdrop = LyricBackdrop(lines=rows, strip_key=lyric._text_strip().cacheKey())
    with patch('nf.ui.background_contrast.time.monotonic', return_value=at):
        m._received(backdrop)

def render_strip(strip, background):
    image = QPixmap(strip.size())
    image.setDevicePixelRatio(strip.devicePixelRatio())
    image.fill(background)
    with QPainter(image) as painter:
        lyric._draw_cached_strip(painter, QPointF(), strip)
    return image.toImage()

unoutlined_dark = render_strip(strip, Qt.black)
sample(10., 10)
sample(10.28, 10)
assert not m.dark, 'a brief dark patch enabled the outline'
sample(10.31, 10)
assert m.dark, 'a stable low-contrast backdrop was ignored'
m.fade.setCurrentTime(m.fade.duration() // 2)
before = lyric._contrast_alpha
assert 0 < before < 1
assert render_strip(strip, Qt.black) != unoutlined_dark, 'dark lyrics have no visible light outline'
sample(10.5, 246)
sample(10.81, 246)
assert m.fade.startValue() == before, 'reversal jumped instead of continuing'
m.fade.setCurrentTime(m.fade.duration())

# A bright background calls for a separate dark, fine outline. Fading it in
# must leave the lyric's original foreground raster and gradient intact.
lyric.text_colors = lambda: (QColor('#ffc3d5'), QColor('#fff1f6'))
lyric._strip_key = None
pastel = lyric._text_strip()
assert len(lyric._contrast_sample_lines) == 2
assert all(0 < rect.width() < lyric.width() for rect in lyric._contrast_sample_lines)
sample(11., 25, 244)
sample(11.31, 25, 244)
m.fade.setCurrentTime(m.fade.duration())
assert lyric._contrast_alpha == 0 and lyric._dark_contrast_alpha > .9
sample(11.5, 182)
sample(11.81, 182)
assert m.bright and lyric._dark_contrast_alpha > .9, 'small brightness drift should not switch the outline off'
def render(amount):
    m._changed(-amount)
    return render_strip(pastel, Qt.white)

plain = render(0)
outlined = render(1)
dark_pixels = [(x,y) for y in range(plain.height()) for x in range(plain.width())
               if plain.pixelColor(x,y).red() >= 248 and outlined.pixelColor(x,y).red() < 225]
assert dark_pixels, 'pale lyric has no dark outline on white'
x, y = dark_pixels[len(dark_pixels) // 2]
assert outlined.pixelColor(x,y).red() < render(.5).pixelColor(x,y).red() < plain.pixelColor(x,y).red()
assert lyric._text_strip().cacheKey() == pastel.cacheKey()
count = len(calls)
for alpha in (.15, .62, 1, .2):
    render(alpha)
assert len(calls) == count, 'dark outline fade rebuilt glyphs'
sample(12., 20)
sample(12.31, 20)
m.fade.setCurrentTime(m.fade.duration())
assert lyric._dark_contrast_alpha == 0, 'leaving a bright background did not clear the outline'
lyric.text_colors = lambda: (QColor('#501b37'), QColor('#75344f'))
lyric._strip_key = None
dark_strip = lyric._text_strip()
sample(12.5, 255)
sample(12.81, 255)
m.fade.setCurrentTime(m.fade.duration())
assert lyric._dark_contrast_alpha == 0, 'dark lyric incorrectly gained a dark outline on white'
assert lyric._text_strip().cacheKey() == dark_strip.cacheKey()
lyric._background_contrast.close()
w.release_resources()
print('PASS: dark and white outlines fade on cached glyphs; dark text keeps its original edges')
