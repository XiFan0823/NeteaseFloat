"""校验整体缩放：宽高、封面、内边距、字号、按钮是否严格按比例变化。

直接调用 Overlay 自己的换算函数，比从截图里量像素可靠得多
（截图里有背景、文字、抗锯齿等干扰）。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_test_home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = _test_home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication  # noqa: E402

from nf.config import CONFIG  # noqa: E402
from nf.ui import overlay as ov  # noqa: E402
from nf.ui.overlay import Overlay  # noqa: E402
from nf.ui.sync_engine import SyncEngine  # noqa: E402

SCALES = [0.5, 0.6, 0.75, 1.0, 1.25, 1.5, 2.0]


def main() -> int:
    CONFIG.set("behavior.hide_when_fullscreen", False, save=False)
    # 记住用户设定的**基准**字号。
    # 不能把默认值 15 写死在断言里：用户会在设置里调字号（实际调到过 14），
    # 那样断言就会误报"缩放有问题" —— 缩放本身是好的，是判据写死了。
    base_lyric = int(CONFIG.get("window.lyric_size", 15))
    base_title = int(CONFIG.get("window.title_size", 13))
    app = QApplication(sys.argv[:1])
    engine = SyncEngine()
    engine.poll = lambda: False
    win = Overlay(engine)
    win._ensure_spectrum = lambda: None
    win.show()

    print("=" * 78)
    print(f"整体缩放校验（基准：窗口 {ov.BASE_W}x{ov.BASE_H}、"
          f"封面 {ov.BASE_COVER}、内边距 {ov.BASE_PAD}、"
          f"歌词字号 {base_lyric}）")
    print("=" * 78)
    print(f"{'缩放':>6} {'窗口':>10} {'封面':>6} {'内边距':>7} {'文字左':>7} "
          f"{'歌词字号':>8} {'按钮':>6} {'按钮/窗口':>9}")
    print("-" * 78)

    base_ratio = None
    rows = []
    for s in SCALES:
        CONFIG.set("window.scale", s, save=False)
        CONFIG.set("window.width", int(round(ov.BASE_W * s)), save=False)
        CONFIG.set("window.height", int(round(ov.BASE_H * s)), save=False)
        win.apply_scale_layout(400, 400)
        app.processEvents()

        w, h = win.width(), win.height()
        cover = win._s(ov.BASE_COVER)
        pad = win._s(ov.BASE_PAD)
        text_left = win._text_left()
        lyric_px = win._s(CONFIG.get("window.lyric_size", 15))
        # 标题字号也要在**循环内**采集 —— 放到循环外算会用最后一次的缩放值，
        # 于是每个比例都显示同一个数（本测试踩过这个坑）。
        title_px = win._s(CONFIG.get("window.title_size", 13))
        btn = win._buttons[0].width()
        ratio = btn / h

        if base_ratio is None:
            base_ratio = ratio

        rows.append((s, w, h, cover, pad, text_left, lyric_px, btn, ratio,
                     title_px))
        print(f"{int(s * 100):>5}% {w:>4}x{h:<5} {cover:>6} {pad:>7} "
              f"{text_left:>7.0f} {lyric_px:>8} {btn:>6} {ratio:>9.3f}")

    print()
    print("=" * 78)
    print("判定：所有比例关系应与缩放系数严格一致")
    print("=" * 78)

    ok = True
    for s, w, h, cover, pad, text_left, lyric_px, btn, ratio, title_px in rows:
        exp_w = round(ov.BASE_W * s)
        exp_h = round(ov.BASE_H * s)
        exp_cover = round(62 * s)
        exp_pad = round(10 * s)
        # 按钮有 12px 下限（保证极小缩放下仍可点击），
        # 所以低于该阈值时不要求严格等比 —— 这是有意的设计。
        exp_btn = max(12, round(20 * s))
        # 字号按**用户设定的基准**缩放，不写死默认值。
        # 取值方式与歌词一致：_s(字号基准本身)，基准从配置读。
        exp_lyric = max(1, round(base_lyric * s))
        exp_title = max(1, round(base_title * s))
        checks = [
            (abs(w - exp_w) <= 1, f"宽 {w} vs {exp_w}"),
            (abs(h - exp_h) <= 1, f"高 {h} vs {exp_h}"),
            (abs(cover - exp_cover) <= 1, f"封面 {cover} vs {exp_cover}"),
            (abs(pad - exp_pad) <= 1, f"内边距 {pad} vs {exp_pad}"),
            (abs(btn - exp_btn) <= 1, f"按钮 {btn} vs {exp_btn}"),
            (abs(lyric_px - exp_lyric) <= 1,
             f"歌词字号 {lyric_px} vs {exp_lyric}"),
            (abs(title_px - exp_title) <= 1,
             f"标题字号 {title_px} vs {exp_title}"),
        ]
        bad = [msg for good, msg in checks if not good]
        if bad:
            ok = False
            print(f"  {int(s * 100)}%: 不符 -> " + "; ".join(bad))
        else:
            print(f"  {int(s * 100):>3}%: 全部一致"
                  + ("（按钮受 12px 下限影响，有意偏大）" if 20 * s < 12 else ""))

    print()
    print("[通过] 整体等比缩放工作正常" if ok else "[失败] 缩放比例有问题")
    win.release_resources()
    win.close()
    engine.close()
    app.quit()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
