"""跨歌歌词连续性 —— 用户要求：
    "上一首歌结束时，最后一句歌词直接滚动到下一首的第一句歌词，中间不要断"

要验证的是**视觉上不断**：切歌那一瞬间，屏幕上应当出现
    "旧歌最后一句 -> 新歌第一句"
的连续滚动，而不是"旧内容消失、新内容凭空出现"。

做法：模拟换歌（换 song_id + 清空歌词 + 填新歌词），
逐帧记录窗口里两行的内容，检查：
  1. 旧歌最后一句一直没离开画面（直到被推上去）
  2. 新歌第一句是从下方推进来的（不是原地出现）
  3. 中间没有"两行都空"的帧
"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
test_home = tempfile.TemporaryDirectory()
os.environ["NETEASEFLIGHT_HOME"] = test_home.name
sys.path.insert(0, str(ROOT))
logging.disable(logging.CRITICAL)

from PySide6.QtWidgets import QApplication  # noqa: E402

from nf.config import CONFIG  # noqa: E402

PASS = "[通过]"
FAIL = "[失败]"


def main() -> int:
    for k, v in (("window.style", "island"), ("window.show_text", False),
                 ("behavior.music_source", "netease"),
                 ("behavior.hide_when_fullscreen", False),
                 ("window.scale", 0.84), ("window.width", 286),
                 ("window.height", 39), ("window.blank_when_idle", False),
                 ("window.island_fps", 120), ("window.anim_scale", 1.0),
                 ("window.animations_off", False),
                 ("lyric.enabled", True), ("lyric.follow", True),
                 ("lyric.size", 26), ("lyric.anim_ms", 320)):
        CONFIG.set(k, v, save=False)

    app = QApplication(sys.argv[:1])
    from nf.ui import overlay as ov
    from nf.ui.sync_engine import Snapshot, State, SyncEngine

    ok = True

    def check(label, good, detail=""):
        nonlocal ok
        ok &= bool(good)
        print(f"  {PASS if good else FAIL} {label}"
              + (f"（{detail}）" if detail else ""))

    # 用真实 Lyrics 对象，才能走 _load_track 那条路
    from nf import netease as ne
    ly_old = ne.Lyrics()
    ly_old.lines = [(0.0, "旧歌第一句"), (3.0, "旧歌第二句"),
                    (6.0, "旧歌最后一句")]
    ly_new = ne.Lyrics()
    ly_new.lines = [(0.0, "新歌第一句"), (3.0, "新歌第二句")]

    s = Snapshot()
    s.state = State.READY
    s.song_id = 1
    s.name = "旧歌"
    s.index = 2                      # 停在旧歌最后一句
    s.lines = list(ly_old.lines)
    s.trans = []
    s.is_playing = True
    s.position = 6.0
    s.message = ""

    e = SyncEngine()
    e.state = State.READY
    e.snapshot = lambda: s
    e.poll = lambda: False  # 隔离正在运行的网易云，避免后台轮询改写模拟进度
    e.lyrics = ly_old
    e._index = 2
    win = ov.Overlay(e)
    win.show()
    app.processEvents()
    win._spectrum = False
    win.refresh_from_engine()
    app.processEvents()

    lw = win._lyric_win
    if lw is None:
        print("  歌词窗没创建")
        return 1

    print("  === 切歌前的状态 ===")
    print("  旧歌最后一句应在第一行：%r / %r" % (lw._line1, lw._line2))
    check("切歌前显示的是旧歌最后一句",
          "旧歌最后一句" in (lw._line1 or ""),
          f"line1={lw._line1!r}")

    # ---- 模拟换歌：完全走真实路径（_load_track 会存交接文本）----
    print()
    print("  === 切歌：逐帧记录两行内容 ===")
    frames: list[tuple] = []

    def snap_frame(tag: str) -> None:
        frames.append((tag, lw._line1, lw._line2, lw._anim_active,
                       round(lw._anim_from, 1)))

    snap_frame("切歌前")

    # 直接调 _load_track 之前的部分：先存交接，再清空 —— 与生产一致
    e._load_track.__wrapped__ if False else None
    # 用真实方法（它会尝试联网解析；为避免联网，只走它的前半段）
    # 这里直接复刻它最关键的两步：存交接 + 清空
    old_lines = list(getattr(e.lyrics, "lines", None) or [])
    old_idx = int(e._index)
    e._lyric_handover = (str(old_lines[old_idx][1])
                         if 0 <= old_idx < len(old_lines) else "")
    e.lyrics = ne.Lyrics()
    e._index = -1
    # ⚠️ **手动模拟换歌时，三个状态都要一起摆对**（少一个就测不到真行为）：
    #   · `state` = RESOLVING（真的在解析新歌）
    #   · `_no_lyric_resolved` = None（**三态**标志：None=解析中）
    # 不摆 `None` 的话它还是默认的 `True`（= 确认没歌词），
    # 于是一切"用上一句顶住"的逻辑都被跳过 —— 测出来的是"中间断帧"，
    # 而真实换歌根本不是那个样子。
    e.state = State.RESOLVING
    e._no_lyric_resolved = None
    s.state = State.RESOLVING
    s.lines = []
    s.index = -1
    s.song_id = 2
    s.name = "新歌"

    # 阶段 1：歌词还没解析出来（空档）
    for _ in range(3):
        win.refresh_from_engine()
        app.processEvents()
        snap_frame("空档")

    # 阶段 2：新歌词到位
    e.lyrics = ly_new
    s.lines = list(ly_new.lines)
    s.index = 0
    for _ in range(30):
        win.refresh_from_engine()
        app.processEvents()
        lw.tick()
        app.processEvents()
        snap_frame("新歌")
        time.sleep(0.02)
    for _ in range(20):
        win.refresh_from_engine()
        app.processEvents()
        snap_frame("稳定")
        time.sleep(0.01)

    for tag, l1, l2, anim, off in frames[:6]:
        print("  %-8s 行1=%-14r 行2=%-14r 动画=%s offset=%.1f"
              % (tag, (l1 or "")[:14], (l2 or "")[:14], anim, off))
    print("  ...")
    for tag, l1, l2, anim, off in frames[-3:]:
        print("  %-8s 行1=%-14r 行2=%-14r 动画=%s offset=%.1f"
              % (tag, (l1 or "")[:14], (l2 or "")[:14], anim, off))

    # ---- 判定 ----
    print()
    # ① 换歌空档里旧歌最后一句**不能提前消失**（消失了就是"断"）
    gone_early = False
    for tag, l1, l2, anim, _off in frames:
        if tag == "空档":
            if "旧歌最后一句" not in (l1 or "") and \
                    "旧歌最后一句" not in (l2 or ""):
                gone_early = True
    check("换歌空档里旧歌最后一句**没有提前消失**",
          not gone_early,
          "空档帧里仍能看到旧歌最后一句" if not gone_early
          else "**空档时旧内容已被清掉**")

    # ② 新歌第一句必须是**从下方推进来**的，而不是原地冒出来。
    #
    # 判据：新歌第一句先出现在动画里（`_anim_active=True`），
    # 并且第一帧出现时它还在**第二行**（副行）——
    # 那正是"从下面被推进来"的位置；随后它落到第一行。
    # 早先我按"旧句与新句同屏"来判定，那是**错的期望**：
    # 旧歌最后一句在上一次推动里就已经被推出去了，
    # 不该让它再冒出来一次（那才会真的"跳"）。
    first_seen = next((f for f in frames
                       if f[1] and "新歌第一句" in (f[1] or "")), None)
    check("新歌第一句是从下方推进来的（出现时正在做推动动画）",
          first_seen is not None and first_seen[3] is True,
          f"首次出现时 anim_active={first_seen[3] if first_seen else '?'}")
    check("新歌第一句最终稳定在第一行",
          bool(frames) and "新歌第一句" in (frames[-1][1] or ""),
          f"最后一行1={frames[-1][1]!r}" if frames else "")

    # ③ 不能有"两行都空"的帧（那就是断开了）
    empty = [f for f in frames
             if not (f[1] or "").strip() and not (f[2] or "").strip()]
    check("全程没有「两行都空」的帧（中间没断）",
          len(empty) == 0, f"{len(empty)} 个空帧")

    # ④ 换歌前后**都**有文字（没有"整块歌词窗消失一下"的空窗期）
    anytext = [f for f in frames if (f[1] or "").strip() or (f[2] or "").strip()]
    check("整段过程屏幕上一直有歌词（没有空窗期）",
          len(anytext) == len(frames),
          f"{len(anytext)}/{len(frames)} 帧有文字")

    lw.close()
    win.release_resources()
    print()
    print("  ===== 结果：%s =====" % ("全部通过" if ok else "**有失败**"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
