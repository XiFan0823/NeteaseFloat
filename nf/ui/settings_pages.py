"""设置页构建。

用户第 6 条："窗内文字以及音频条和背景不都是灵动岛里的内容吗，
给我加进去，以及优化里面的排版布局以及功能"

所以这一版把原来独立的三页（「窗内文字与歌词」「音频条」「背景」）
**合并进「灵动岛」页**，作为三个分组；同时新增「暂停显示」页。

页序:
    ① 灵动岛          窗口本身 + 显示内容 + 窗内文字与歌词 + 音频条 + 背景
    ② 右键面板
    ③ 暂停显示        收起条件 / 动画 / 暂停胶囊 / 时间的显示
    ④ 独立歌词窗
    ⑤ 播放控制与热键
    ⑥ 音乐源与缓存
    ⑦ 其他设置

每页底部有一个「重置位置」按钮（用户第 3 条）：
  · 灵动岛 -> 回到屏幕顶部居中，**连带**把跟随中的辅助窗一起复位
  · 歌词窗 / 唱片窗 -> 若在跟随模式，等价于重置主窗（因为它们跟着主窗走）
"""
from __future__ import annotations

from ..config import CONFIG
from .settings_core import Page

LANG_ITEMS = [
    ("原文", "original"),
    ("翻译", "translation"),
    ("原文 + 翻译", "both"),
]

# ---------------------------------------------------------------- 重置位置
#
# 动作按钮需要一个"谁来执行"的接收者。设置模块不应该反向导入 overlay
# （会形成循环导入：overlay 引 settings_pages 拿语言选项）。
# 所以用**注入回调**：`nf.app` 启动时把 overlay 的 reset 方法塞进来。
_reset_target: dict = {"fn": None, "pos": None}

# 已经建出来的所有 Page（供"重置后回填 X/Y 控件"用）。
#
# ⚠️ 为什么需要它：用户反馈"点重置后它会回到默认位置，但点保存后又回去了"。
# 根因是重置只改了**配置**，而设置面板里的 X/Y 输入框还是旧值 ——
# 用户一点 Apply/OK，`Page.collect()` 就读那两个旧控件、
# 把刚重置好的坐标**覆盖回去**。所以重置完必须把控件也同步成新值。
_built_pages: list = []


def set_reset_handler(fn, pos_fn=None) -> None:
    """由 `nf.app` 注入"重置位置"的执行者。

    `pos_fn()` 返回主窗口**重置之后的** (x, y)，用来回填设置面板里的
    X/Y 输入框 —— 不回填的话用户一点保存就把旧坐标写回去了。
    """
    _reset_target["fn"] = fn
    _reset_target["pos"] = pos_fn


def _sync_xy_widgets(x: int, y: int) -> None:
    """把 X/Y 两个输入框更新成给定坐标（`blockSignals` 避免被当成用户改动）。"""
    for pg in _built_pages:
        for f in getattr(pg, "fields", []):
            if f.widget is None:
                continue
            if f.key == "window.x":
                f.widget.blockSignals(True)
                f.widget.setValue(int(x))
                f.widget.blockSignals(False)
            elif f.key == "window.y":
                f.widget.blockSignals(True)
                f.widget.setValue(int(y))
                f.widget.blockSignals(False)


def _do_reset(which: str) -> None:
    fn = _reset_target.get("fn")
    if fn is None:
        return
    try:
        fn(which)
    except Exception:
        pass
    # 重置完把 X/Y 控件同步过去，否则点保存会把旧坐标写回来
    try:
        pos = _reset_target.get("pos")
        if pos is not None:
            x, y = pos()
            _sync_xy_widgets(int(x), int(y))
    except Exception:
        pass


def _build_pages() -> list[Page]:
    pages: list[Page] = []

    # ================================================== 1 灵动岛
    #
    # 删减版：这是**唯一的主窗口**页，所以"窗口本身"的大小/位置也在这里。
    # 用户第 6 条要求把「窗内文字与歌词」「音频条」「背景」也并进来 ——
    # 它们本来就是岛的内容，分三页反而要来回翻。
    p = Page("灵动岛",
             "黑色胶囊：左侧圆角封面 + 右侧跳动音频条 + 中间歌名与歌词。"
             "本程序只有这一个主窗口。")

    # ---------------------------------------------------------- 大小与位置
    p.group("大小与位置")
    # 上限按主屏宽度量级给（2560），别卡在 1020 —— 用户实际把岛设到 510，
    # 再想加宽就没余量了（反馈原话："没文字时的长度要可以调更长"）。
    p.field("window.width", "宽度", "int", 60, 4096, unit="px",
            tip="胶囊窗口的宽度。调大后封面与字号会跟着「整岛缩放」变")
    p.field("window.height", "高度", "int", 20, 2048, unit="px",
            tip="胶囊窗口的高度。封面尺寸与字号都按它等比缩放")

    # ⚠️ **`window.scale` 必须是"整岛等比缩放"，不能只缩内部。**
    #
    # 用户反馈："无法整体调整岛的缩放"。
    # 原因：滑杆只写了 `window.scale`，而它在绘制时**只影响封面/字号/圆角/
    # 行距**（见 `Overlay._s` / `_fs`），**不动窗口宽高**；更关键的是
    # `apply_config()` 里还会 `_apply_geometry_from_config()`，
    # **用 `window.width/height` 把窗口尺寸覆盖回去** —— 所以 scale 无论
    # 怎么调，岛的外框永远不变，看着就是"调了没用"。
    # 而滚轮调缩放（`Overlay._nudge_scale`）是连窗口尺寸一起改的，那才对。
    #
    # 现在滑杆也这么做：以**当前宽高比**为基准，同步算出新的宽度与高度，
    # 并且**把旁边两个数值框也一起更新**。
    #
    # ⚠️ 最后这点是必须的，否则会撞上反馈环：数值框里还是旧宽高，
    # 用户一点 Apply，`collect()` 就会用旧值把新的宽高**覆盖回去**，
    # 等于缩放又白调了（"宽高反馈环"在这个项目里已经出过两次事故）。
    #
    # 单位换算：配置存"倍数"（1.5）、滑杆是"百分数"（150），
    # 由 `scale_x100=True` 声明，交给
    # `Field.slider_config_value/slider_position` 统一换算 ——
    # **不要再自己写 `位置/factor`**（两处各算一套必然对不上，
    # 已经因此出过"显示 58%""拖到 300 存成 3.0"两次 bug）。
    def _apply_scale(field, page) -> None:
        """按页面草稿的宽高等比缩放；只在 Apply/OK 时提交。

        保存基准尺寸，避免来回拖动累积整数舍入误差。手动改过宽高时，
        以新的尺寸重新建立基准；取消不会留下隐藏的配置改动。
        """
        pos = field.widget._slide.value() if field.widget is not None else None
        if pos is None:
            return
        new = field.slider_config_value(pos)
        try:
            cur = float(getattr(page, "_scale_last", new) or new)
        except (TypeError, ValueError):
            cur = new
        fields = {f.key: f for f in page.fields}
        cw = fields['window.width'].widget.value()
        ch = fields['window.height'].widget.value()
        if (cw, ch) != getattr(page, '_scale_dimensions', None):
            page._scale_basis = (cw / cur, ch / cur)
        bw, bh = page._scale_basis
        if abs(new - cur) > 1e-4 and cw > 0 and ch > 0:
            nw = max(60, min(4096, int(round(bw * new))))
            nh = max(20, min(2048, int(round(bh * new))))
            for x in page.fields:
                if x.key == "window.width" and x.widget is not None:
                    x.widget.blockSignals(True)
                    x.widget.setValue(int(nw))
                    x.widget.blockSignals(False)
                elif x.key == "window.height" and x.widget is not None:
                    x.widget.blockSignals(True)
                    x.widget.setValue(int(nh))
                    x.widget.blockSignals(False)
            page._scale_dimensions = (nw, nh)
        page._scale_last = new

    # 记下"这一页上次看到的缩放值"，供 `_apply_scale` 算增量。
    # 必须在建控件**之前**设成当前配置值，否则第一次拖动会拿默认值当基准、
    # 把宽高算错（踩过：340x46 在 100% 下拖到 200% 算出别的尺寸）。
    try:
        _p0 = float(CONFIG.get("window.scale", 1.0) or 1.0)
    except (TypeError, ValueError):
        _p0 = 1.0
    p._scale_last = _p0

    p.field("window.scale", "整体缩放", "slider", 30, 300, unit="%",
            factor=1.0,
            scale_x100=True,
            on_set=lambda f, _p=p: _apply_scale(f, _p),
            tip="整岛等比缩放：窗口宽高、封面、字号、间距、圆角一起变。"
                "只想单独改某一项就调上面的宽度 / 高度")
    p.field("window.x", "X 坐标", "int", -16000, 16000, unit="px",
            tip="-1 = 自动放到主屏顶部居中。一般直接拖窗口更方便")
    p.field("window.y", "Y 坐标", "int", -16000, 16000, unit="px",
            tip="-1 = 自动放到主屏顶部居中")
    p.field("window.lock_position", "锁定位置", "bool",
            tip="锁定灵动岛和独立歌词的位置。锁定时鼠标可以穿透歌词。")
    p.field("window.always_on_top", "始终置顶", "bool")
    p.field("window.opacity", "整窗不透明度", "slider", 20, 100, unit="%",
            factor=100)

    # ---------------------------------------------------------- 全屏时
    p.group("全屏时")
    p.field("behavior.hide_when_fullscreen", "全屏时隐藏", "bool",
            tip="检测到全屏应用（游戏 / 播放器）时自动隐藏悬浮窗。\n"
                "· 打开（默认）：玩游戏时自动让位，退出全屏后自动恢复\n"
                "· 关闭：任何情况下都显示\n"
                "注：**独占全屏**的游戏（如多数 FPS）由系统限制，"
                "任何窗口都无法覆盖其上；想让悬浮窗显示在游戏里，"
                "请把游戏改成「无边框窗口」模式。")

    # ------------------------------------------------------ 显示内容（岛）
    p.group("显示内容")
    p.field("window.show_text", "显示歌名与歌词", "bool",
            tip="关掉后胶囊会收窄成只包住封面和音频条")
    p.field("window.cover_enabled", "显示封面", "bool")
    p.field("window.bars_enabled", "显示音频条", "bool")

    # -------------------------------------------------------- 胶囊形状
    p.group("胶囊形状")
    p.field("window.corner_ratio", "两端圆弧", "slider", 0, 50, unit="%",
            factor=100,
            tip="0.50 = 两端各一条完整半圆弧（胶囊形）。调小会越来越方。")
    p.field("window.cover_ratio", "封面占比", "slider", 40, 92, unit="%",
            factor=100,
            tip="封面占胶囊高度的比例。")
    # ⚠️ **上限必须给足，别卡在 300%。**
    #
    # 用户反馈（第三次）："隐藏文字时的间距要可以调的更高，你为什么还没改"。
    # 真因：`_hug_capsule_width()` 里允许到 **8.0**（=800%），
    # 但滑杆上限写的是 300 —— 用户拖到头也只有 3.0，看着就是"调不上去"。
    # 现在滑杆给到 800%，与代码上限对齐。
    #
    # 提示里要说明代价：这个值越大胶囊越宽，而胶囊最宽只能等于窗口宽度 ——
    # 所以拖到很大时要么调大上面的「宽度」，要么它会顶到窗口宽度为止。
    p.field("window.text_hidden_gap", "隐藏文字时的间距", "slider", 0, 800,
            unit="%", factor=100,
            tip="关掉文字后，封面与音频条之间的空隙（占封面宽度的倍数）。\n"
                "1.00 = 一个封面宽；调大更松。\n"
                "调得很大时胶囊会变宽，但**最宽只能等于上面的「宽度」**——"
                "想更松就同时把「宽度」也调大（或设「没有歌词时的长度」）。")
    p.field("window.no_text_width", "没有歌词时的长度", "int", 0, 2560,
            unit="px",
            tip="没有歌词可显示时胶囊有多长。\n"
                "· 0 = 自动（刚好包住封面和音频条）\n"
                "· 大于 0 = 用这个长度；**可以比上面的「宽度」更长**，\n"
                "  窗口会跟着一起变宽（从中间展开）")

    # ------------------------------------------- 窗内文字与歌词（并进来的）
    p.group("窗内文字与歌词")
    # ⚠️ **"显示歌名与歌词"用共享键 `window.show_text`**（在上面「显示内容」
    # 里），不用分形态键。原因：用户反馈"这个设置在两个界面不同步" ——
    # 两页原来各写一个键，回落规则"分形态优先"让共享值永久失效。
    p.field("window.font_family", "字体", "text",
            tip="留空 = 自动挑一个系统中文字体。"
                "填字体名（如 微软雅黑）即可强制指定。")
    p.field("window.text_color", "文字颜色", "color")
    p.field("window.accent_color", "强调色", "color",
            tip="音频条与歌词渐变用的主色"
                "（开「跟随封面取色」时以封面为准）。")
    p.field("behavior.lyric_animation", "歌词切换动画", "bool",
            tip="旧行淡出上滑、新行淡入上滑。")
    p.field("behavior.lyric_offset_ms", "歌词延后", "int", -3000, 3000,
            unit="ms",
            tip="正数延后，负数提前，1000 ms 等于 1 秒。\n"
                "点「应用」或「确定」后同步调整独立歌词、岛内和展开面板的换句时间，不改变播放进度。")

    # ------------------------------------------------- 音频条（并进来的）
    p.group("音频条")
    p.field("window.bar_sensitivity", "响应幅度", "slider", 40, 400, unit="%",
            factor=100,
            tip="条子跳动的幅度。100% = 默认；觉得不够活泼就调大。")
    p.field("window.bar_response", "响应速度", "slider", 0, 100, unit="%",
            factor=100,
            tip="越大越跟手，越小越平滑。")
    p.field("window.gradient_strength", "渐变强度", "slider", 0, 85, unit="%",
            factor=100,
            getter=lambda: CONFIG.get('window.gradient_strength', CONFIG.get('window.bar_gradient', 0.62)),
            tip="条子从上到下的颜色渐变程度（同时影响歌词渐变）。")
    p.field("window.bar_scroll_speed", "滚动速度", "slider", 1, 200,
            unit="px/秒", factor=1,
            tip="歌名太长时横向滚动的速度。")
    p.field("window.bar_sample_ms", "采样间隔", "int", 12, 120, unit="ms",
            tip="越小越灵敏、越费 CPU。12ms 约等于每秒 83 次。")
    p.field("window.bar_scale", "条子大小", "slider", 40, 200, unit="%",
            factor=100,
            tip="条子的整体大小。100% = 默认；调小变矮，调大更高。")
    p.field("window.bar_width", "条子宽度", "slider", 1, 8, unit="px",
            factor=1.0,
            tip="单根条子的宽度（像素）。调宽更醒目。")
    p.field("window.bar_count", "条子数量", "slider", 3, 16, unit="根",
            factor=1.0,
            tip="显示几根音频条（3~16）。越多越密。")
    p.field("window.bar_fall_ms", "落下时长", "slider", 80, 1200, unit="ms",
            factor=1.0,
            tip="暂停时音频条落到底所用的时间。越大下落越慢。")
    # ⚠️ `window.pause_fade_ms` **只在「暂停显示」页出现**。
    # 它虽然也影响条子的渐弱，但同时是"多久变纯黑"的一部分；
    # 放两页会踩"跨页重复"的坑：`collect()` 按页序写回，谁在后面谁生效，
    # 用户在 A 页改的会被 B 页的旧值覆盖（已经有专门的测试盯着这条）。
    p.field("behavior.no_lyric_poll_ms", "（无歌词时）检测间隔", "int",
            50, 1000, unit="ms",
            tip="这首歌没有歌词时的进度检测间隔。")

    # --------------------------------------------------- 背景（并进来的）
    p.group("背景")
    p.field("window.bg_enabled", "显示背景", "bool",
            tip="关闭后保留封面、文字和音频条。")
    p.field("window.liquid_glass_enabled", "液态玻璃", "bool",
            tip="正常、暂停和展开时都使用玻璃背景。")
    p.field("window.liquid_glass_strength", "玻璃强度", "slider", 0, 100,
            unit="%", factor=100,
            tip="调节桌面背景的折射与边缘高光。")
    p.field("window.liquid_glass_blur", "背景模糊度", "slider", 0, 100,
            unit="%", factor=100)
    p.field("window.liquid_glass_tint", "白色染色", "slider", 0, 50,
            unit="%", factor=100)
    p.field("window.liquid_glass_opacity", "玻璃不透明度", "slider", 0, 100,
            unit="%", factor=100)
    p.field("window.liquid_glass_realtime", "实时背景", "bool")
    p.field("window.bg_mode", "背景模式", "choice",
            items=[("纯色", "solid"), ("毛玻璃", "glass"),
                   ("跟随封面", "cover"), ("自定义图片", "image")])
    p.field("window.bg_color", "底色", "color")
    p.field("window.bg_opacity", "背景不透明度", "slider", 20, 100,
            unit="%", factor=100,
            tip="只影响背景层，不影响封面与文字。")
    p.field("window.corner_radius", "圆角", "int", 0, 40, unit="px")
    p.field("window.bg_image", "自定义图片", "path")
    p.field("window.color_from_cover", "跟随封面取色", "bool",
            tip="从封面自动提取文字色与强调色。")
    p.field("window.cover_flip_ms", "封面翻转时长", "int", 0, 2000,
            unit="ms",
            tip="切歌时封面翻转的时长。0 = 不翻转。")
    p.field("window.cover_border", "封面描边", "bool",
            tip="加一圈细描边，避免深色封面在浅背景上糊边。")
    p.field("window.cover_source_px", "封面源图边长", "int", 100, 2000,
            unit="px",
            tip="向服务端请求的封面边长。越大越清晰、流量越大。"
                "封面显示得很大时调大它才不会糊。")
    p.field("window.island_fps", "帧率", "choice",
            items=[("60 fps", 60), ("90 fps", 90), ("120 fps", 120),
                   ("144 fps", 144), ("165 fps", 165), ("240 fps", 240)],
            tip="越高越顺滑、越费电。显示器刷新率以下才有意义。")

    # 唯一的主窗口**不给"总开关"** —— 关掉就什么都不剩了。

    p.button("把灵动岛移回屏幕顶部中间",
             lambda: _do_reset("island"),
             "跟随模式下的歌词窗 / 唱片窗会一起回位。")
    pages.append(p)

    # ================================================== 右键面板（独立页）
    p = Page("右键面板",
             "右键灵动岛时展开的那张大卡片，单独一页设置。")
    p.group("大小")
    p.field("window.expand_scale", "整体大小", "slider", 40, 200, unit="%",
            factor=100,
            tip="展开卡片的整体缩放。100% = 600x274")
    p.group("动画")
    p.field("window.expand_ms", "展开时长", "int", 80, 800, unit="ms",
            tip="右键展开的动画时长；低刷新率屏幕会保证至少约 15 帧")
    p.field("window.collapse_ms", "收起时长", "int", 80, 800, unit="ms",
            tip="再右键收回的动画时长；低刷新率屏幕会保证至少约 15 帧")
    p.group("外观")
    p.field("window.panel_radius", "圆角大小", "slider", 0, 140, unit="%",
            factor=100,
            tip="卡片圆角。100% = 和网页版一致")
    p.group("显示内容")
    p.field("window.panel_bars", "显示音频条", "bool",
            tip="右上角那几根跳动的条子")
    p.field("window.panel_progress", "显示进度条", "bool",
            tip="中间的播放进度和时间")
    pages.append(p)

    # ================================================== 2 暂停时纯黑
    #
    # 用户第 5 条："暂停后或无音频时变成全黑以及全黑后显示时间的选项呢？
    # 也是直接用回之前版本的代码。……上述所有内容在设置里单独做一个框"
    p = Page("暂停显示",
             "暂停 / 长时间没播放 / 没打开音乐软件时，"
             "窗口收成一条短胶囊，沿用灵动岛背景，可在中央显示时间。")
    p.group("收起条件")
    p.field("window.blank_when_idle", "暂停后收起", "bool",
            tip="打开后：暂停、长时间没播放、或没检测到音乐软件时，"
                "内容淡出并收成一条短胶囊。")
    p.field("window.blank_after_idle_ms", "没播放多久后收起", "int",
            0, 600000, unit="ms",
            tip="软件开着但持续没在播放，超过这个时间就收起。\n"
                "0 = 仅在没检测到音乐软件时收起。")
    p.group("动画")
    p.field("window.pause_fade_ms", "暂停渐弱时长", "int", 0, 4000,
            unit="ms",
            tip="暂停后内容淡出的时长。")
    p.field("window.blank_width_anim_ms", "形变时长", "int", 0, 2000,
            unit="ms",
            tip="从正常状态收成暂停胶囊的时长。")
    p.group("暂停胶囊")
    p.field("window.blank_width", "暂停胶囊长度", "int", 0, 2560, unit="px",
            tip="0 = 暂停时隐藏灵动岛（恢复播放后显示）。\n"
                "大于 0 = 固定这个长度；可以比正常状态更短或更长。")
    p.group("时间的显示")
    p.field("window.blank_clock", "显示时间", "bool")
    p.field("window.blank_clock_scale", "时间大小", "slider", 10, 80,
            unit="%", factor=100,
            tip="时间字号占胶囊高度的比例。")
    p.field("window.blank_clock_follow_accent", "跟随强调色", "bool",
            tip="时间颜色跟着封面取色 / 强调色走。")
    p.field("window.blank_clock_color", "自定义颜色", "color",
            tip="「跟随强调色」关掉时用这个颜色。")
    p.field("window.blank_clock_seconds", "显示秒", "bool",
            tip="显示成 HH:MM:SS。")
    p.field("window.blank_clock_fade_ms", "淡入淡出时长", "int", 0, 2000,
            unit="ms",
            tip="时间出现 / 消失的过渡时长。\n"
                "0 = 跟着上面的「形变时长」一起收尾（推荐，无缝衔接）。")
    p.switch_key = "window.blank_when_idle"
    pages.append(p)

    # ================================================== 3 独立歌词窗
    p = Page("独立歌词窗",
             "在悬浮窗之外单独开一个歌词窗口，两行显示、颜色可自定义。")
    p.group("开关")
    p.field("lyric.enabled", "启用独立歌词窗", "bool")
    p.group("位置")
    p.field("lyric.follow", "跟随悬浮窗", "bool",
            tip="勾选后歌词跟随悬浮窗。关闭「锁定位置」后可拖动歌词，松手后记住位置并停止跟随。")
    p.field("lyric.align_horizontal", "只与灵动岛水平对齐", "bool",
            tip="独立放置时仍与灵动岛水平居中。解锁后可以上下拖动调整高度。")
    p.field("lyric.gap", "与悬浮窗的间距", "int", 0, 200, unit="px",
            tip="仅跟随模式。窗与窗之间的竖直距离"
                "（窗内两行之间叫「行距」）。")
    p.group("大小")
    # 用户第 1 条："独立歌词窗没有单独整体调整大小的选项"
    p.field("lyric.scale", "整体缩放", "slider", 30, 300, unit="%",
            factor=100,
            tip="整窗等比缩放：字号、行距、内边距、宽度一起变。\n"
                "只想单独改某一项就调下面的字号 / 宽度。")
    p.field("lyric.size", "歌词字号", "int", 12, 96, unit="px")
    p.field("lyric.trans_scale", "翻译字号比例", "slider", 40, 100,
            unit="%", factor=100,
            tip="译文相对原文的字号比例。")
    p.field("lyric.width", "窗口宽度", "int", 0, 2000, unit="px",
            tip="0 = 按当前这句文字自适应\n"
                "（不推荐：每换一句就 resize 一次，会卡也会跳）。")
    p.field("lyric.pad_x", "左右留白", "int", 0, 200, unit="px")
    p.field("lyric.pad_y", "上下留白", "int", 0, 200, unit="px")
    p.group("文字与颜色")
    p.field("lyric.color_mode", "颜色来源", "choice",
            items=[("跟音频条一样", "bar"), ("自定义", "custom")],
            tip="跟音频条一样 = 用同一个强调色与渐变，两者颜色完全一致。")
    p.field("lyric.color", "自定义颜色", "color",
            tip="「颜色来源」选“自定义”时生效。\n"
                "留空 = 用悬浮窗的文字色。")
    p.field("lyric.gradient", "竖向渐变", "bool",
            tip="歌词文字本身从上到下做渐变。")
    p.group("两行与动画")
    p.field("lyric.line_gap", "行距", "int", 0, 40, unit="px")
    p.field("lyric.transition", "切换动效", "choice",
            items=[("原版 · 整组淡入淡出", "classic"), ("A · 连续上推", "continuous")])
    p.field("lyric.anim_ms", "切换动画时长", "int", 80, 1500, unit="ms",
            tip="每句歌词推动的时长。")
    p.switch_key = 'lyric.enabled'
    p.button("把歌词窗移回屏幕顶部中间",
             lambda: _do_reset("lyric"),
             "跟随模式时等价于重置灵动岛（歌词窗跟着它走）。")
    pages.append(p)

    # ================================================== 5 播放控制与热键
    p = Page("播放控制与热键",
             "自己的播放快捷键，以及转发给网易云的按键。")
    p.group("开关")
    p.field("behavior.own_hotkeys_enabled", "启用播放快捷键", "bool")
    p.group("本程序的播放快捷键")
    p.field("behavior.own_hotkey_play", "播放/暂停", "text",
            tip="形如 Up / Left / Ctrl+Alt+P。")
    p.field("behavior.own_hotkey_prev", "上一首", "text")
    p.field("behavior.own_hotkey_next", "下一首", "text")
    p.group("转发给网易云")
    p.field("behavior.own_hotkey_sends", "注入网易云", "bool",
            tip="把上面的快捷键转发给网易云客户端，从而真正控制播放。")
    p.field("behavior.hotkey_play", "网易云-播放/暂停", "text")
    p.field("behavior.bare_arrows_global", "方向键全局控制", "bool",
            tip="打开后，设为单个方向键的播放快捷键在其他程序中也能使用"
                "（会占用系统方向键）；关掉则只在鼠标悬停悬浮窗时生效。")
    p.field("behavior.hotkey_prev", "网易云-上一首", "text")
    p.field("behavior.hotkey_next", "网易云-下一首", "text")
    p.field("behavior.control_method", "控制方式", "choice",
            items=[("系统媒体键", "media"),
                   ("网易云全局快捷键", "hotkey"),
                   ("先试快捷键，再用媒体键", "auto")],
            tip="系统媒体键用于后台播放控制。媒体键未能发出时，播放栏仅在合适的前台窗口下作为备用。\n"
                "选用网易云全局快捷键时，请与网易云里的键位保持一致。")
    p.group("显示/隐藏悬浮窗的全局热键")
    p.field("behavior.hotkey_enabled", "启用全局热键", "bool",
            tip="在**任何程序**里按这个热键都能显示/隐藏悬浮窗。")
    p.field("behavior.hotkey", "热键", "text",
            tip="形如 Ctrl+Alt+L。被别的程序占用时注册会失败（看日志）。")
    p.switch_key = 'behavior.own_hotkeys_enabled'
    pages.append(p)

    # ================================================== 6 音乐源与缓存
    p = Page("音乐源与缓存", "网易云客户端检测、歌词解析与缓存。")
    p.group("开关")
    p.field("source.enabled", "联网获取歌词与封面", "bool",
            tip="关掉后不再向网易云请求，只用**本地缓存**里已有的内容。\n"
                "完全离线、或不想让它联网时用。")
    p.group("客户端")
    p.field("source.client_dir", "安装目录", "path",
            tip="留空 = 自动检测。检测不到时手动指定网易云安装目录。")
    p.field("behavior.ncm_control_on_launch", "允许最小化时拖动进度条", "bool")
    p.group("解析")
    p.field("source.resolve_mode", "曲目匹配", "choice",
            items=[("自动", "auto"), ("仅搜索", "search"),
                   ("仅本地", "local")])
    p.field("behavior.reflow_interval_ms", "换歌检测间隔", "int", 100, 5000,
            unit="ms")
    p.field("source.request_timeout", "请求超时", "int", 1, 60, unit="秒",
            tip="访问网易云接口的超时。网络慢时可以调大。")
    p.group("缓存")
    p.field("source.cache_days", "保留时长", "int", 0, 365, unit="天",
            tip="歌词与封面的本地缓存保留天数。")
    p.switch_key = "source.enabled"
    pages.append(p)

    # ================================================== 7 其他设置
    p = Page("其他设置", "放不进取件的杂项。")
    p.group("动画")
    p.field("window.animations_off", "关闭所有动画", "bool",
            tip="打开后所有过渡动画立即完成（窗口变化、歌词推动、唱片转动\n"
                "都不再做动画）。低配机器或不喜欢动画时用。")
    p.field("window.anim_scale", "动画总倍率", "slider", 30, 300, unit="%",
            factor=100,
            tip="统一加快或放慢所有过渡动画。被上面那个开关覆盖。")
    p.group("启动")
    p.field("behavior.autostart", "开机启动", "bool")
    p.field("behavior.start_minimized", "启动时最小化", "bool")
    p.group("界面")
    p.field("behavior.always_show_buttons", "按钮常驻", "bool",
            tip="鼠标不悬停时也显示控制按钮。")
    p.switch_key = "window.animations_off"
    pages.append(p)

    # Older profiles legitimately omit these keys. The settings must show
    # what the renderer actually uses, without materializing new preferences.
    from .island import ISLAND_CORNER_RATIO
    inherited = {
        "window.corner_ratio": ISLAND_CORNER_RATIO, "window.cover_ratio": .72,
        "window.cover_source_px": 500, "window.anim_scale": 1.,
        "lyric.follow": True, "lyric.scale": 1., "lyric.size": 30,
        "lyric.trans_scale": .72, "lyric.gap": 6, "lyric.width": 760,
        "lyric.pad_x": 24, "lyric.pad_y": 14, "lyric.line_gap": 8,
        "lyric.gradient": True, "lyric.transition": "classic", "lyric.anim_ms": 400,
    }
    for page in pages:
        for f in page.fields:
            if f.key in inherited:
                f.getter = lambda key=f.key, fallback=inherited[f.key]: CONFIG.get(key, fallback)
            elif f.key == "window.cover_flip_ms":
                f.getter = lambda: CONFIG.get("window.cover_flip_ms", CONFIG.get("window.flip_ms", 520))
            elif f.key == "lyric.color":
                f.getter = lambda: CONFIG.get("lyric.color", "") or CONFIG.get("window.text_color", "#FFFFFF")
    _tidy_pages(pages)
    return pages


def _restat(_f=None) -> None:
    """形态开关变化后要重算窗口分配 —— 由对话框注册的回调接手。"""
    fn = _restat.callback
    if fn is not None:
        try:
            fn()
        except Exception:
            pass


_restat.callback = None      # 由 SettingsDialog 在构造时注入


# ---------------------------------------------------------------- 整理
# 页面内分组的显示顺序（不写 = 保持声明顺序）
_GROUP_ORDER = {
    "灵动岛": ["显示内容", "大小与位置", "胶囊形状", "背景",
               "音频条", "窗内文字与歌词", "全屏时"],
    "暂停显示": ["收起条件", "动画", "暂停胶囊", "时间的显示"],
    "独立歌词窗": ["开关", "位置", "大小", "两行与动画", "文字与颜色"],
    "播放控制与热键": ["开关", "本程序的播放快捷键", "转发给网易云",
                       "显示/隐藏悬浮窗的全局热键"],
    "音乐源与缓存": ["开关", "客户端", "解析", "缓存"],
    "其他设置": ["动画", "启动", "界面"],
}

# 少数关键项手写文案（其余自动精简）
_TIPS = {
    "behavior.ncm_control_on_launch": "网易云完全退出后，由灵动岛下次启动时生效。"
                                      "开启后，网易云会开放仅限本机访问的通用调试接口。",
    "window.scale": "整体放大缩小，窗口尺寸会一起变",
    "window.width": "胶囊宽度（像素）",
    "window.height": "胶囊高度（像素）",
    "window.corner_ratio": "两端弧度：越大越圆",
    "window.bg_opacity": "背景越透明，桌面透出来的越多",
    "window.liquid_glass_blur": "调节玻璃后方的模糊程度，0% 关闭模糊",
    "window.liquid_glass_tint": "调节玻璃的白色底色，0% 关闭染色",
    "window.liquid_glass_opacity": "调低可透出更多背景，0% 隐去玻璃材质",
    "window.liquid_glass_realtime": "直接采集下方窗口以实时更新玻璃背景，兼容系统截图和录屏。"
                                   "关闭后使用兼容采样，背景更新可能较慢。",
    "window.show_text": "在岛中间显示歌名与歌词",
    "window.bar_sensitivity": "条子跳得高不高",
    "window.bar_scale": "条子的整体大小",
    "window.bar_width": "单根条子的粗细",
    "window.bar_count": "显示几根条子",
    "window.bar_fall_ms": "暂停时条子落到底用的时间",
    "window.anim_scale": "所有动画的整体快慢",
    "window.blank_after_idle_ms": "暂停后多久收成小黑条",
    "window.blank_width_anim_ms": "收起来那一下的时长",
    "window.blank_clock_seconds": "时间显示到秒",
    "lyric.transition": "原版两行一起上移淡化。A 把下一句上推放大，双语歌词按组滚动。",
    "lyric.anim_ms": "两种动效共用，应用后从下次换句生效。数值越大，动作越慢。",
}


# 这些项的说明单独占一行（其余悬停显示）
_TIP_ROWS = {
    "behavior.ncm_control_on_launch",
    "window.scale", "window.bar_sensitivity", "window.bar_scale",
    "window.bar_width", "window.bar_count", "window.bar_fall_ms",
    "window.anim_scale", "window.blank_after_idle_ms",
    "window.liquid_glass_realtime",
}


def _short_tip(text: str) -> str:
    """把长说明压成一句短话。"""
    if not text:
        return text
    t = str(text).replace("（", "(").replace("）", ")")
    # 去掉括号里的技术注释
    out, depth = [], 0
    for ch in t:
        if ch == "(":
            depth += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            continue
        if depth == 0:
            out.append(ch)
    t = "".join(out).strip()
    for sep in ("。", "；", ";", "，,"):
        pass
    for sep in ("。", "；", ";", "，"):
        if sep in t:
            t = t.split(sep)[0]
            break
    t = t.strip(" 　")
    if len(t) > 30:
        t = t[:29] + "…"
    return t


def _tidy_pages(pages) -> None:
    """重排分组，隐藏尚未接入的选项。"""
    for page in pages:
        for field in page.fields:
            if field.key == "behavior.own_hotkey_sends":
                field.hidden = True
    for p in pages:
        want = _GROUP_ORDER.get(p.title)
        if want:
            by_name = dict(p._group_order)
            ordered = [(n, by_name.get(n, "")) for n in want if n in by_name]
            for n, t in p._group_order:          # 未列出的排到后面
                if n not in want:
                    ordered.append((n, t))
            p._group_order = ordered
        # 页面顶部已经有这个开关了，分组里不再重复显示
        if p.switch_key:
            for f in p.fields:
                if f.key == p.switch_key:
                    f.hidden = True
        for f in p.fields:
            if f.key in _TIPS:
                f.tip = _TIPS[f.key]
                f.tip_row = f.key in _TIP_ROWS
            elif f.tip:
                f.tip = _short_tip(f.tip)
