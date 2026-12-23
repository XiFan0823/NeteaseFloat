"""Adjacent mixed-language lines scroll once, and lyrics keep ticking independently."""
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
temporary = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = temporary.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QImage, QPainter, QPixmap
from nf.config import CONFIG
from nf.ui.lyric_window import LyricWindow
from nf.ui.overlay import Overlay
from nf.ui.sync_engine import SyncEngine


def main():
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("lyric.anim_ms", 320, save=False)
    app = QApplication([])
    engine = SyncEngine()
    engine.poll = lambda: False
    overlay = Overlay(engine)
    lyric = LyricWindow(overlay)
    paints = []
    original_paint = lyric.paintEvent

    def trace_paint(event):
        paints.append(time.perf_counter())
        original_paint(event)

    lyric.paintEvent = trace_paint
    lyric.show()
    overlay._island_timer.stop()  # 歌词动画不能依赖主岛的时钟
    lyric.set_pair("你好", "Hello", cue=(1, 0))
    lyric.set_pair("Hello", "世界", cue=(1, 1))
    assert lyric._anim_active and lyric._push_timer.isActive()
    started_at = lyric._last_anim_at
    lyric.set_pair("Hello", "world", cue=(1, 1))  # 同行补全翻译
    lyric.set_pair("你好", "Hello", cue=(1, 0))  # 边界短暂回跳
    lyric.set_pair("Hello", "world", cue=(1, 1))
    assert lyric._last_anim_at == started_at
    assert lyric._pending_pair is None
    samples = []
    end = time.monotonic() + .55
    while time.monotonic() < end:
        app.processEvents()
        if lyric._anim_active:
            samples.append(lyric._anim_from)
        time.sleep(.002)
    assert not lyric._anim_active and not lyric._push_timer.isActive()
    assert lyric._line1 == "Hello" and lyric._line2 == "world"
    assert lyric._last_anim_at == started_at, "同一行被重复滚动"
    assert len(set(round(x, 2) for x in samples)) >= 10, "滚动帧被主岛停帧拖住"
    assert all(b >= a for a, b in zip(samples, samples[1:])), "滚动发生回退"
    gaps = [(b-a)*1000 for a, b in zip(paints, paints[1:])]
    assert len(paints) >= 12, "歌词窗实际绘制帧不足"
    print("lyric actual paints", len(paints), "max_gap_ms",
          round(max(gaps), 1) if gaps else 0)

    CONFIG.set("window.anim_scale", 1.0, save=False)
    clock = [100.0]
    with patch("nf.ui.motion.now", side_effect=lambda: clock[0]):
        lyric._motion_bursts = {}
        lyric.set_pair("第三句", "Third", cue=(1, 2))
        start, duration = lyric._anim_at, lyric._anim_ms / 1000.0
        fractions = []
        for part in (.1, .2, .3, .4, .5, .6, .7, .8, .9):
            clock[0] = start + part * duration
            lyric.tick()
            fractions.append(lyric._anim_from / lyric._anim_to)
        deltas = [b - a for a, b in zip(fractions, fractions[1:])]
        assert all(delta > 0 for delta in deltas), fractions
        assert .62 < fractions[4] < .75 and deltas[-1] < deltas[2] / 3, fractions

        clock[0] = start + .44 * duration - .0001
        lyric.tick()
        before = lyric._anim_from
        clock[0] += .0001
        lyric.tick()
        at_request = lyric._anim_from
        lyric.set_pair("Fourth", "第四句", cue=(1, 3))
        lyric.tick()
        assert abs(lyric._anim_from - at_request) < .001
        clock[0] += .0001
        lyric.tick()
        assert abs((lyric._anim_from - at_request) / (at_request - before) - 1) < .02

        opacities = []
        original_draw = lyric._draw_cached_strip
        lyric._draw_cached_strip = lambda painter, *_args: opacities.append(painter.opacity())
        try:
            target = QImage(lyric.size(), QImage.Format_ARGB32_Premultiplied)
            target.fill(Qt.transparent)
            with QPainter(target) as painter:
                painter.setOpacity(.35)
                lyric._paint(painter)
            assert len(opacities) == 2 and 0 < max(opacities) <= .35, opacities
        finally:
            lyric._draw_cached_strip = original_draw

        for dpr in (1.0, 1.5, 2.0):
            strip = QPixmap(round(32 * dpr), round(16 * dpr))
            strip.setDevicePixelRatio(dpr)
            strip.fill(Qt.transparent)
            with QPainter(strip) as painter:
                painter.fillRect(2, 4, 18, 4, Qt.white)
            frames = []
            for offset in (0.0, .125, .25, .375, .5, .625, .75, .875, 1.0):
                image = QImage(round(32 * dpr), round(16 * dpr), QImage.Format_ARGB32_Premultiplied)
                image.setDevicePixelRatio(dpr)
                image.fill(Qt.transparent)
                with QPainter(image) as painter:
                    painter.setRenderHint(QPainter.SmoothPixmapTransform)
                    lyric._draw_cached_strip(painter, QPointF(0, offset / dpr), strip)
                frames.append(bytes(image.constBits()))
            assert len(set(frames)) == 9, (dpr, len(set(frames)))
    lyric.close()
    overlay.close()
    app.quit()
    print("mixed-language lyric single transition OK", len(samples))


if __name__ == "__main__":
    main()
