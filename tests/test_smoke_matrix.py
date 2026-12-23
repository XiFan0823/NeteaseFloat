"""冒烟测试：所有样式组合都能建窗口、画一帧、不抛异常。

为什么要这一条：
    这个程序的可配置项很多（样式 2 种 × 显示文字 开/关 × 取色 开/关 ×
    数据源 2 种 × 缩放 2 种 = 32 个组合）。单元测试各自只覆盖一小块，
    真正容易出问题的是**组合** —— 例如"关掉文字 + 灵动岛"会走一条
    收窄胶囊的独立分支，"Apple Music + 无歌词"又走另一条。

    本用例把组合铺开，每个组合都真的构造 Overlay 并渲染一帧
    （注入假封面与假快照，保证走正常绘制路径），任何异常都算失败。
"""
from __future__ import annotations

import itertools
import ctypes
import os
import pathlib
import sys
import traceback

if os.name == "nt":
    # 原生 Qt 崩溃时返回非零退出码即可，不在用户桌面弹系统错误窗。
    ctypes.windll.kernel32.SetErrorMode(0x0002)

os.environ.setdefault("NETEASEFLIGHT_HOME",
                      str(pathlib.Path(__file__).resolve().parent.parent
                          / ".devdata"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from PySide6.QtCore import QBuffer, QByteArray  # noqa: E402
from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from nf import netease  # noqa: E402
from nf.config import CONFIG  # noqa: E402

PASS = "[通过]"
FAIL = "[失败]"


def _fake_cover() -> bytes:
    img = QImage(64, 64, QImage.Format_RGB32)
    img.fill(QColor(90, 140, 200))
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QBuffer.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba)


def test_matrix(app) -> bool:
    print("\n=== 样式组合冒烟（建窗 + 渲染一帧）===")
    from nf.ui import island, overlay as ov
    from nf.ui.sync_engine import State, SyncEngine

    OK = True
    combos = list(itertools.product(
        ("island", "card"),          # 样式
        (True, False),               # 显示文字
        (True, False),               # 跟随封面取色
        ("netease", "apple"),        # 数据源
        (0.79, 1.0),                 # 缩放
    ))
    failures = []
    for style, show_text, from_cover, source, scale in combos:
        tag = (f"{style}/文字{'开' if show_text else '关'}/取色"
               f"{'开' if from_cover else '关'}/{source}/{scale}")
        try:
            CONFIG.set("window.style", style, save=False)
            CONFIG.set("window.show_text", show_text, save=False)
            CONFIG.set("window.color_from_cover", from_cover, save=False)
            CONFIG.set("behavior.music_source", source, save=False)
            CONFIG.set("window.scale", scale, save=False)
            CONFIG.set("behavior.hide_when_fullscreen", False, save=False)
            base = {"card": (340, 82), "island": (340, 46)}[style]
            CONFIG.set("window.width", int(round(base[0] * scale)), save=False)
            CONFIG.set("window.height", int(round(base[1] * scale)), save=False)

            engine = SyncEngine()
            engine.state = State.READY
            engine._is_playing = True
            engine._reanchor(12.0)
            engine.cover = _fake_cover()
            engine.cover_rev = 1
            engine.song = netease.SongInfo(
                song_id=1, name="测试歌名", artists="测试歌手",
                duration_ms=200_000)
            engine.lyrics = netease.Lyrics(
                song_id=1, lines=[(0.0, "第一句足够长的测试歌词内容"),
                                  (10.0, "A very long english lyric line"),
                                  (20.0, "第二句")])

            win = ov.Overlay(engine)
            win.show()
            app.processEvents()
            win._snap = engine.snapshot()
            # 给频谱条一组确定值，避免依赖真实音频
            if style == "island":
                win._band_env = island.BandEnvelope(island.ISLAND_BARS)
                for _ in range(8):
                    win._band_env.update([0.2] * island.ISLAND_BARS)
            win.repaint()
            app.processEvents()
            img = win.grab()
            if img.isNull() or img.width() < 10:
                raise AssertionError(
                    f"渲染结果异常: {img.width()}x{img.height()}")
            win.close()
            win.deleteLater()
            app.processEvents()
        except Exception:
            OK = False
            failures.append((tag, traceback.format_exc()))

    print(f"  组合数 = {len(combos)}，失败 = {len(failures)}")
    for tag, tb in failures[:4]:
        print(f"  {FAIL} {tag}")
        for line in tb.strip().splitlines()[-4:]:
            print(f"        {line}")
    if not failures:
        print(f"  {PASS} 全部 {len(combos)} 个组合都能正常建窗并渲染")
    return OK


def test_panel_toggle(app) -> bool:
    """当前右键动作：岛展开成面板，再收回岛。"""
    import time
    print("\n=== 右键展开与收回 ===")
    from nf.ui import overlay as ov
    from nf.ui.sync_engine import State, SyncEngine

    OK = True
    CONFIG.set("window.style", "island", save=False)
    CONFIG.set("behavior.music_source", "netease", save=False)

    for show_text in (True, False):
        CONFIG.set("window.show_text", show_text, save=False)
        engine = SyncEngine()
        engine.state = State.READY
        engine.poll = lambda: False
        win = ov.Overlay(engine)
        win.show()
        app.processEvents()
        win._spectrum = False
        win._spectrum_retry_at = time.monotonic()
        win._toggle_panel()
        deadline = time.monotonic() + 1.5
        while win._expand_anim and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        opened = win._expanded and win._quick_panel is not None \
            and win._quick_panel.isVisible()
        win._toggle_panel()
        deadline = time.monotonic() + 1.5
        while win._expand_anim and time.monotonic() < deadline:
            app.processEvents()
            time.sleep(0.005)
        good = opened and not win._expanded and not win._expand_anim
        OK &= good
        print(f"  {PASS if good else FAIL} 显示文字={show_text}，"
              f"展开={opened}，收回={not win._expanded}")
        win.close()
        win.deleteLater()
        app.processEvents()
    return OK


def main() -> int:
    print("=" * 66)
    print("冒烟测试（样式组合 + 右键展开）")
    print("=" * 66)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    results = {
        "样式组合": test_matrix(app),
        "右键展开": test_panel_toggle(app),
    }
    print("\n" + "=" * 66)
    for name, ok in results.items():
        print(f"  {PASS if ok else FAIL} {name}")
    bad = [n for n, ok in results.items() if not ok]
    print("=" * 66)
    if bad:
        print(f"  有项目未通过: {', '.join(bad)}")
        return 1
    print("  全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
