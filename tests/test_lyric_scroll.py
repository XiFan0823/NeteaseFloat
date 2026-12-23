"""验证长歌词会自动横向滚动，短歌词不动。

为什么要专门测：滚动是"随时间变化"的行为，静态截图只能看到省略号，
无法区分"实现了滚动"和"只是截断了"。这里直接驱动 _scroll_tick 推进时间，
检查偏移量确实在变、且只在放不下时才变。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PySide6.QtWidgets import QApplication  # noqa: E402

from nf import netease  # noqa: E402
from nf.config import CONFIG  # noqa: E402
from nf.ui import overlay as ov  # noqa: E402
from nf.ui.sync_engine import SyncEngine  # noqa: E402

PASS, FAIL = "[通过]", "[失败]"

LONG = "这是一句非常非常长的歌词用来验证它会自动横向滚动而不是被省略号截断掉"
SHORT = "短歌词"


def make(win, engine, lines, index=0):
    engine.song = netease.SongInfo(song_id=1, name="t", duration_ms=300000)
    engine.lyrics = netease.Lyrics(song_id=1, lines=[(0.0, t) for t in lines])
    engine.state = engine.state.__class__.READY
    engine._reanchor(10.0)
    snap = engine.snapshot()
    snap.is_playing = True
    snap.index = index
    win._snap = snap
    win._index_for_scroll = -1
    win._scroll_offset = 0.0
    win._scroll_hold = 0.0
    win._scroll_at = time.monotonic()
    return snap


def advance(win, snap, seconds, step=0.1):
    """模拟推进 seconds 秒（把 _scroll_tick 当成每 step 秒调一次）。"""
    moved = False
    t = 0.0
    while t < seconds:
        win._scroll_at = time.monotonic() - step
        if win._scroll_tick(snap):
            moved = True
        t += step
        time.sleep(0.001)
    return moved


def main() -> int:
    CONFIG.set("behavior.hide_when_fullscreen", False, save=False)
    CONFIG.set("window.width", ov.BASE_W, save=False)
    CONFIG.set("window.height", ov.BASE_H, save=False)
    CONFIG.set("window.scale", 1.0, save=False)

    app = QApplication(sys.argv[:1])
    engine = SyncEngine()
    win = ov.Overlay(engine)
    win.show()
    app.processEvents()

    print("=" * 70)
    print("长歌词自动滚动验证")
    print("=" * 70)
    ok = True

    # ---- 1. 长歌词应当开始滚动 ----
    print("\n=== 1. 长歌词（放不下）应自动滚动 ===")
    snap = make(win, engine, [LONG, "下一句"])
    rect = win._lyric_rect()
    from PySide6.QtGui import QFont, QFontMetrics

    f = QFont(win._font_family)
    f.setPixelSize(win._s(CONFIG.get("window.lyric_size", 15)))
    f.setBold(True)
    text_w = QFontMetrics(f).horizontalAdvance(LONG)
    print(f"  歌词区宽 {rect.width():.0f}px   文本宽 {text_w}px   "
          f"超出 {text_w - rect.width():.0f}px")

    # 先越过行首停顿（_scroll_offset 从负数涨到 0）
    advance(win, snap, 1.5)
    mid = win._scroll_offset
    advance(win, snap, 2.5)
    after = win._scroll_offset
    print(f"  滚动偏移: 启动后 {mid:.1f}px  ->  2.5 秒后 {after:.1f}px")
    scrolling = after > mid + 5
    ok &= scrolling
    print(f"  {PASS if scrolling else FAIL} 偏移随时间增大（确实在滚）")

    # ---- 2. 短歌词不应滚动 ----
    print("\n=== 2. 短歌词（放得下）不应滚动 ===")
    snap2 = make(win, engine, [SHORT, "下一句"])
    advance(win, snap2, 3.0)
    off2 = win._scroll_offset
    print(f"  滚动偏移: {off2:.2f}px（期望 0）")
    still = abs(off2) < 0.01
    ok &= still
    print(f"  {PASS if still else FAIL} 短歌词保持静止")

    # ---- 3. 暂停时不应滚动 ----
    print("\n=== 3. 暂停时文字应停在原地 ===")
    snap3 = make(win, engine, [LONG, "下一句"])
    advance(win, snap3, 1.5)
    before = win._scroll_offset
    snap3.is_playing = False          # 模拟用户点了暂停
    advance(win, snap3, 2.0)
    after2 = win._scroll_offset
    print(f"  暂停前 {before:.1f}px  ->  暂停 2 秒后 {after2:.1f}px")
    frozen = abs(after2 - before) < 0.01
    ok &= frozen
    print(f"  {PASS if frozen else FAIL} 暂停时不再滚动")
    snap3.is_playing = True

    # ---- 4. 滚到末尾后应回到行首重来 ----
    print("\n=== 4. 滚到末尾后应回到行首（循环）===")
    snap4 = make(win, engine, [LONG, "下一句"])
    advance(win, snap4, 1.5)
    over = max(0.0, text_w - rect.width())

    # 逐步推进，检查是否**曾经**到达末尾。
    # 不能一次性推 over/speed 秒 —— 那样会一口气滚完并回绕，
    # 采样时已经回到行首，看起来像"没滚到末尾"（踩过）。
    reached = False
    wrapped = False
    step = 0.08
    for _ in range(int((over / ov.Overlay.SCROLL_SPEED + 8.0) / step)):
        win._scroll_at = time.monotonic() - step
        win._scroll_tick(snap4)
        off = win._scroll_offset
        if off >= over - 2.0:
            reached = True
        elif reached and off < over * 0.5:
            wrapped = True
            break
        time.sleep(0.001)

    print(f"  目标位移 {over:.0f}px   结束时偏移 {win._scroll_offset:.1f}px")
    print(f"  {PASS if reached else FAIL} 曾滚到末尾")
    print(f"  {PASS if wrapped else FAIL} 已回绕到行首重来")
    ok &= reached and wrapped

    print()
    print("=" * 70)
    print("  全部通过" if ok else "  有项目未通过")
    print("=" * 70)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
