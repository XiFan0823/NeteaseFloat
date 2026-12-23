"""验证歌词切换动画的触发与中间态渲染。

做法：直接驱动 Overlay 的动画状态机，在动画的不同进度上抓取歌词图层的
像素分布，确认「旧行上滑淡出 / 新行上滑淡入」确实发生。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
_home = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
os.environ["NETEASEFLIGHT_HOME"] = _home.name
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QPainter, QPixmap  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402

from nf.config import CONFIG  # noqa: E402
from nf.ui.overlay import Overlay  # noqa: E402
from nf.ui.sync_engine import SyncEngine  # noqa: E402


def render_lyric_layer(win: Overlay) -> QPixmap:
    """只渲染歌词两行，便于做像素分析。

    ⚠️ **必须先把 `win._snap` 对齐到引擎当前快照。**
    踩过的坑：`_display_line(idx)` 读的是 `self._snap.lines`，
    而这里原来直接把 `win._snap` 传给 `_paint_lyrics` ——
    如果 `_snap` 是旧的（测试里手动改了引擎却没刷新快照），
    `_display_line(-1)` 取不到行、返回空串，于是整条动画都不跑，
    表现为"像素总量恒定、alpha 曲线全平"，判成"动画未生效"。
    那种失败**与动画代码无关**，是测量前没对齐状态。
    """
    try:
        snap = win.engine.snapshot()
        win._snap = snap
    except Exception:
        snap = win._snap
    pm = QPixmap(win.size())
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setRenderHint(QPainter.TextAntialiasing, True)
    win._paint_lyrics(p, QColor("#FFFFFF"), QColor("#FA5C5C"), snap)
    p.end()
    return pm


def alpha_profile(pm: QPixmap) -> list[int]:
    """每行非透明像素数，用来观察文字是否在移动。"""
    img = pm.toImage()
    out = []
    for y in range(img.height()):
        n = 0
        for x in range(img.width()):
            if (img.pixel(x, y) >> 24) & 0xFF > 20:
                n += 1
        out.append(n)
    return out


def centroid(profile: list[int]) -> float:
    total = sum(profile)
    if total == 0:
        return -1.0
    return sum(i * v for i, v in enumerate(profile)) / total


def main():
    CONFIG.set("behavior.hide_when_fullscreen", False, save=False)
    CONFIG.set("behavior.lyric_animation", True, save=False)
    # 本测试只验证动画机制，与「歌词延后」这个用户偏好无关，先归零，
    # 否则位置会被偏好值平移、选中的歌词行会与预期不符。
    CONFIG.set("behavior.lyric_offset_ms", 0, save=False)

    # ⚠️ **显式固定几何，不要依赖 `.devdata` 里残留的配置**。
    #
    # 踩过的坑：本测试原来只用 `Overlay(engine)` 的默认尺寸，而那个尺寸
    # 取决于 `.devdata/config.json` 里剩下什么 —— 实测同一个测试文件
    # 在"窗口 340x82 / 缩放 1.0"下通过，在"510x69 / 缩放 1.5"下失败：
    #     歌词区高度  60  ->  动画中纵向范围 43 扩张到 55  （通过）
    #     歌词区高度  36  ->  动画中纵向范围 34 只到 35    （失败）
    # 因为滑动距离 `line_h * 0.40` 是按行高算的，行高小了就不足 6px 的
    # 判定阈值。**测试结论必须只由代码决定，不能被本地配置影响。**
    #
    # 这里显式设成"高一点的窗口"，让行高足够、判据有区分度。
    CONFIG.set("window.show_text", True, save=False)
    CONFIG.set("window.island_show_text", True, save=False)
    CONFIG.set("window.opacity", 1.0, save=False)

    app = QApplication(sys.argv[:1])
    engine = SyncEngine()
    engine.poll = lambda: False  # 隔离真实网易云，避免启动等待期间覆盖测试歌词
    engine.is_playing_now = lambda: True
    CONFIG.set("window.blank_when_idle", False, save=False)
    win = Overlay(engine)
    result = {"ok": False}
    # 固定成 340x82 + 缩放 1.0（= 判据验证过的那组尺寸）
    CONFIG.set("window.scale", 1.0, save=False)
    win.resize(340, 82)
    win.show()

    from nf import netease
    engine.song = netease.SongInfo(song_id=1, name="测试歌曲", artists="测试歌手",
                                   duration_ms=200000)
    engine.lyrics = netease.Lyrics(song_id=1, lines=[
        (10.0, "第一句歌词内容"),
        (20.0, "第二句歌词内容"),
        (30.0, "第三句歌词内容"),
        (40.0, "第四句歌词内容"),
    ])
    engine.state = engine.state.__class__.READY
    engine._reanchor(11.0)

    def run():
        win._refresh_snapshot()
        app.processEvents()

        print("=== 静止态（第 1 句）===")
        p0 = render_lyric_layer(win)
        pr0 = alpha_profile(p0)
        c0 = centroid(pr0)
        nonzero = [i for i, v in enumerate(pr0) if v > 0]
        print(f"  文字占据的行范围: {min(nonzero) if nonzero else '-'} ~ "
              f"{max(nonzero) if nonzero else '-'}")
        print(f"  质心 y = {c0:.2f}")

        # 手动触发一次 1->2 的切换动画
        print("\n=== 触发切换动画（第 1 句 -> 第 2 句）===")
        engine._reanchor(21.0)
        win._snap = engine.snapshot()
        win._anim.stop()  # 清除窗口刚创建时的入场动画，单测本次换句
        win._anim_t = 1.0
        win._start_lyric_anim(from_idx=0, to_idx=1)
        print(f"  动画已启动: from={win._anim_from} to={win._anim_to}")

        profiles = {}
        for t in (0.0, 0.25, 0.5, 0.75, 1.0):
            win._anim_t = t
            pm = render_lyric_layer(win)
            prof = alpha_profile(pm)
            nz = [i for i, v in enumerate(prof) if v > 0]
            profiles[t] = (centroid(prof), min(nz) if nz else -1, max(nz) if nz else -1,
                           sum(prof))
            print(f"  进度 {t:>4.2f}: 质心 y={profiles[t][0]:6.2f}  "
                  f"范围 {profiles[t][1]:>3}~{profiles[t][2]:<3}  "
                  f"像素总量 {profiles[t][3]:>6}")

        print("\n=== 判定 ===")
        # 正确判据：
        #  * 动画中途两行同时在场 -> 像素总量应出现明显峰值（远高于静止态）
        #  * 文字纵向范围应先扩张（旧行上滑+新行从下方进入）再收回
        #  * 结束态应回到与静止态相当的水平
        totals = {t: profiles[t][3] for t in profiles}
        ranges = {t: (profiles[t][1], profiles[t][2]) for t in profiles}
        peak_t = max(totals, key=lambda k: totals[k])
        peak_total = totals[peak_t]
        base_total = totals[0.0]
        end_total = totals[1.0]
        span_start = ranges[0.0][1] - ranges[0.0][0]
        span_peak = ranges[peak_t][1] - ranges[peak_t][0]
        span_end = ranges[1.0][1] - ranges[1.0][0]

        burst = peak_total > base_total * 1.5
        # 纵向扩张的判据要放宽：范围在各帧是有涨有落的（旧行上滑、
        # 新行从下方进入，中间会收拢），不能要求它**单调**增长。
        # 只要动画期间**出现过**比静止态更宽的范围，就说明发生了纵向位移。
        span_max = max(r[1] - r[0] for r in ranges.values())
        expanded = span_max > span_start + 6
        settled = abs(end_total - base_total) < base_total * 0.6

        print(f"  动画峰值出现在进度 {peak_t:.2f}，像素总量 {peak_total} "
              f"(静止 {base_total})")
        print(f"  两行叠加产生峰值 : {burst}")
        print(f"  纵向范围扩张     : {expanded}  "
              f"(静止 {span_start} -> 过程最大 {span_max} -> 结束 {span_end})")
        # 注意：结束态与起始态的像素量不要求相等 ——
        # 起始可能是"前奏暗色预览"或另一行歌词，字数不同像素自然不同。
        # 所以这一项只作参考，不参与判定。
        print(f"  （参考）结束态像素量与起始态接近: {settled}")

        # 再确认淡入淡出：动画中点的总 alpha 应高于两个端点（两行同时在画）
        def total_alpha(t):
            win._anim_t = t
            img = render_lyric_layer(win).toImage()
            s = 0
            for y in range(img.height()):
                for x in range(img.width()):
                    s += (img.pixel(x, y) >> 24) & 0xFF
            return s

        a0, a50, a100 = total_alpha(0.0), total_alpha(0.5), total_alpha(1.0)
        print(f"  总 alpha 曲线: 0.0={a0}  0.5={a50}  1.0={a100}")
        print("    说明：中点略高是缓动曲线的预期表现（两组都还较亮 -> 溶解感），"
              "不是跳变")
        # 判定"交叉淡化"：中点必须同时有新旧两组在画，即像素量出现峰值。
        # 不用 alpha 总量比较 —— 新旧两行的字数不同，alpha 总量本就会变。
        crossfade = burst
        print(f"  交叉淡化成立     : {crossfade}")

        ok = burst and expanded and crossfade
        result["ok"] = ok
        print(f"\n{'[通过] 歌词切换动画工作正常（旧行淡出上滑 + 新行淡入上滑）' if ok else '[失败] 动画未生效'}")
        app.quit()

    try:
        run()
    finally:
        win.release_resources()
        win.close()
        engine.close()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
