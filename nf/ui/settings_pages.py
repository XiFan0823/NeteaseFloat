"""Public settings schema. Labels may change without renaming stored keys."""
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

    try:
        _p0 = float(CONFIG.get("window.scale", 1.0) or 1.0)
    except (TypeError, ValueError):
        _p0 = 1.0

    p = Page("灵动岛", "选择显示内容，调整大小、位置、背景和音频条。")
    p._scale_last = _p0
    p.group("显示内容")
    p.field('window.show_text', '显示歌名与歌词', 'bool',
            tip='关闭后只保留已启用的封面和音频条。')
    p.field('window.cover_enabled', '显示专辑封面', 'bool')
    p.field('window.bars_enabled', '显示音频条', 'bool')
    p.field('window.always_on_top', '始终置顶', 'bool')
    p.field('behavior.hide_when_fullscreen', '全屏时隐藏', 'bool',
            tip='退出全屏应用后自动恢复。独占全屏时，系统可能无法显示悬浮窗。')
    p.group("大小与位置")
    p.field('window.scale', '整体缩放', 'slider', 30, 300, unit='%', factor=1.0, scale_x100=True,
            on_set=lambda f, _p=p: _apply_scale(f, _p),
            tip='同时调整宽高、封面、字号和间距。')
    p.field('window.width', '窗口宽度', 'int', 60, 4096, unit='px')
    p.field('window.height', '窗口高度', 'int', 20, 2048, unit='px')
    p.field('window.x', '水平位置', 'int', -16000, 16000, unit='px',
            tip='填入屏幕横坐标，−1 表示自动居中。')
    p.field('window.y', '垂直位置', 'int', -16000, 16000, unit='px',
            tip='填入屏幕纵坐标，−1 表示使用默认的顶部位置。')
    p.field('window.lock_position', '锁定位置', 'bool',
            tip='锁定后无法拖动灵动岛和独立歌词窗，鼠标可穿透歌词。')
    p.field('window.opacity', '窗口不透明度', 'slider', 20, 100, unit='%', factor=100,
            tip='同时影响背景、封面和文字。')
    p.group("胶囊形状")
    p.field('window.corner_ratio', '两端圆弧', 'slider', 0, 50, unit='%', factor=100,
            tip='设为 50% 时两端呈半圆形，调低后更接近矩形。')
    p.field('window.cover_ratio', '封面占比', 'slider', 40, 92, unit='%', factor=100,
            tip='封面高度占灵动岛高度的比例。')
    p.field('window.text_hidden_gap', '隐藏文字时的间距', 'slider', 0, 800, unit='%', factor=100,
            tip='100% 表示封面和音频条之间相隔一个封面宽度。间距受窗口宽度限制。')
    p.field('window.no_text_width', '无文字时的宽度', 'int', 0, 2560, unit='px',
            tip='设为 0 时根据封面和音频条自动调整，也可指定固定宽度。')
    p.group("背景")
    p.field('window.bg_enabled', '显示背景', 'bool',
            tip='关闭后仍可显示文字、封面和音频条。')
    p.field('window.bg_mode', '背景样式', 'choice',
            items=[('纯色', 'solid'), ('毛玻璃', 'glass'), ('跟随封面', 'cover'), ('自定义图片', 'image')],
            tip='选择自定义图片后，在下方浏览并选择图片文件。')
    p.field('window.bg_color', '背景颜色', 'color')
    p.field('window.bg_opacity', '背景不透明度', 'slider', 20, 100, unit='%', factor=100,
            tip='仅调整背景，封面和文字保持清晰。')
    p.field('window.corner_radius', '背景圆角', 'int', 0, 40, unit='px')
    p.field('window.bg_image', '背景图片', 'path')
    p.group("液态玻璃")
    p.field('window.liquid_glass_enabled', '启用液态玻璃', 'bool',
            tip='在播放、暂停和展开面板时使用玻璃效果。').tip_row = True
    p.field('window.liquid_glass_strength', '折射与高光', 'slider', 0, 100, unit='%', factor=100,
            tip='调高可使玻璃边缘的折射和高光更明显。')
    p.field('window.liquid_glass_blur', '背景模糊度', 'slider', 0, 100, unit='%', factor=100,
            tip='调低可看清后面的内容，设为 0% 时关闭模糊。')
    p.field('window.liquid_glass_tint', '白色叠加强度', 'slider', 0, 50, unit='%', factor=100,
            tip='调高可让玻璃更明亮，设为 0% 时保留背景本色。')
    p.field('window.liquid_glass_opacity', '玻璃不透明度', 'slider', 0, 100, unit='%', factor=100,
            tip='调低可透出更多背景，设为 0% 时隐藏玻璃效果。')
    p.field('window.liquid_glass_realtime', '实时更新背景', 'bool',
            tip='采集灵动岛下方的窗口画面来更新玻璃效果。出现闪烁或卡顿时可关闭，改用兼容模式。').tip_row = True
    p.group("文字与歌词")
    p.field('window.font_family', '字体名称', 'text',
            tip='填写系统已安装的字体名称，例如微软雅黑。留空时自动选择。')
    p.field('window.text_color', '文字颜色', 'color')
    p.field('window.accent_color', '强调色', 'color',
            tip='用于音频条和歌词渐变。开启自动取色后随封面变化。')
    p.field('behavior.lyric_animation', '岛内歌词换句动画', 'bool',
            tip='旧句向上淡出，新句同时淡入。独立歌词窗的动画可单独设置。')
    p.field('behavior.lyric_offset_ms', '歌词时间偏移', 'int', -3000, 3000, unit='ms',
            tip='正数让歌词晚出现，负数让歌词早出现。1000 ms 等于 1 秒，同时影响灵动岛、右键面板和独立歌词窗。').tip_row = True
    p.field('window.bar_scroll_speed', '长标题滚动速度', 'slider', 1, 200, unit='px/秒', factor=1,
            tip='标题放不下时，文字每秒横向移动的距离。')
    p.group("封面")
    p.field('window.color_from_cover', '跟随封面取色', 'bool',
            tip='根据当前专辑封面自动选择配色。')
    p.field('window.cover_flip_ms', '切歌翻转时长', 'int', 0, 2000, unit='ms',
            tip='设为 0 时关闭封面翻转动画。')
    p.field('window.cover_border', '显示封面描边', 'bool',
            tip='让封面边缘在相近的背景色上更清晰。')
    p.field('window.cover_source_px', '封面分辨率', 'int', 100, 2000, unit='px',
            tip='按指定边长请求封面。更大的图片会消耗更多流量。')
    p.group("音频条")
    p.field('window.bar_sensitivity', '跳动幅度', 'slider', 40, 400, unit='%', factor=100,
            tip='调高后，较轻的声音也会产生明显的起伏。')
    p.field('window.bar_response', '响应速度', 'slider', 0, 100, unit='%', factor=100,
            tip='调高后更紧跟节奏，调低后变化更平缓。')
    p.field('window.gradient_strength', '渐变强度', 'slider', 0, 85, unit='%', factor=100,
            getter=lambda: CONFIG.get('window.gradient_strength', CONFIG.get('window.bar_gradient', 0.62)),
            tip='控制音频条从上到下的颜色变化，也会影响歌词渐变。')
    p.field('window.bar_scale', '整体大小', 'slider', 40, 200, unit='%', factor=100)
    p.field('window.bar_width', '单条宽度', 'slider', 1, 8, unit='px', factor=1.0)
    p.field('window.bar_count', '音频条数量', 'slider', 3, 16, unit='根', factor=1.0)
    p.field('window.bar_fall_ms', '暂停回落时长', 'slider', 80, 1200, unit='ms', factor=1.0,
            tip='暂停后音频条降至最低点所需的时间。')
    p.field('window.bar_sample_ms', '音频采样间隔', 'int', 12, 120, unit='ms',
            tip='间隔越短，响应越快，处理器占用也越高。')
    p.group("性能")
    p.field('window.island_fps', '动画帧率上限', 'choice',
            items=[('跟随屏幕刷新率', 0), ('30 帧/秒', 30), ('60 帧/秒', 60), ('90 帧/秒', 90), ('120 帧/秒', 120)],
            tip='实际帧率最高为 120 帧/秒，且不会超过屏幕刷新率。减少耗电可选 60 帧/秒。')
    p.field('behavior.no_lyric_poll_ms', '无歌词时检测间隔', 'int', 50, 1000, unit='ms',
            tip='歌曲没有歌词时，检查播放进度的时间间隔。')
    p.button("将灵动岛移回屏幕顶部中央", lambda: _do_reset("island"),
             "跟随灵动岛的歌词窗也会一起移动。")
    pages.append(p)

    p = Page("右键面板", "右键单击灵动岛展开播放面板，再次右键收起。")
    p.group("面板外观")
    p.field('window.expand_scale', '面板缩放', 'slider', 40, 200, unit='%', factor=100,
            tip='100% 时面板的基准尺寸为 600 × 274 像素。')
    p.field('window.panel_radius', '圆角大小', 'slider', 0, 140, unit='%', factor=100,
            tip='数值越大，面板边角越圆润。')
    p.field('window.panel_bars', '显示音频条', 'bool')
    p.field('window.panel_progress', '显示播放进度', 'bool',
            tip='显示进度条、当前时间和歌曲总时长。')
    p.group("展开与收起")
    p.field('window.expand_ms', '展开时长', 'int', 80, 800, unit='ms')
    p.field('window.collapse_ms', '收起时长', 'int', 80, 800, unit='ms')
    pages.append(p)

    p = Page("暂停显示", "设置暂停多久后收起灵动岛，以及是否显示时钟。")
    p.switch_key = "window.blank_when_idle"
    p.group("收起条件")
    p.field('window.blank_when_idle', '暂停后收起灵动岛', 'bool',
            tip='恢复播放后自动展开。')
    p.field('window.blank_after_idle_ms', '收起前等待', 'int', 0, 600000, unit='ms',
            tip='设为 0 时只在未检测到播放器时收起。1000 ms 等于 1 秒。').tip_row = True
    p.field('window.blank_width', '收起后宽度', 'int', 0, 2560, unit='px',
            tip='设为 0 时隐藏灵动岛，恢复播放后重新显示。').tip_row = True
    p.group("收起动画")
    p.field('window.pause_fade_ms', '内容淡出时长', 'int', 0, 4000, unit='ms')
    p.field('window.blank_width_anim_ms', '宽度变化时长', 'int', 0, 2000, unit='ms')
    p.group("时钟")
    p.field('window.blank_clock', '显示时钟', 'bool')
    p.field('window.blank_clock_scale', '时钟字号比例', 'slider', 10, 80, unit='%', factor=100,
            tip='时钟字号相对于灵动岛高度的比例。')
    p.field('window.blank_clock_follow_accent', '使用强调色', 'bool',
            tip='时钟颜色随灵动岛的强调色变化。')
    p.field('window.blank_clock_color', '自定义时钟颜色', 'color',
            tip='关闭「使用强调色」后生效。')
    p.field('window.blank_clock_seconds', '显示秒数', 'bool')
    p.field('window.blank_clock_fade_ms', '时钟淡入淡出时长', 'int', 0, 2000, unit='ms',
            tip='选择「与收起动画同步」时，时钟随灵动岛一起淡入或淡出。').tip_row = True
    pages.append(p)

    p = Page("独立歌词窗", "有翻译时显示原文和译文，没有翻译时预告下一句。")
    p.switch_key = "lyric.enabled"
    p.group("换句动画")
    p.field('lyric.enabled', '显示独立歌词窗', 'bool',
            tip='在灵动岛外显示两行歌词。')
    p.field('lyric.transition', '换句方式', 'choice',
            items=[('整组淡入淡出', 'classic'), ('逐行上推', 'continuous')],
            tip='选择两行一起淡入淡出，或让下一句逐行上推。')
    p.field('lyric.anim_ms', '换句时长', 'int', 80, 1500, unit='ms',
            tip='两种方式共用此时长。数值越大，换句越慢。点击「应用」后从下一句生效。').tip_row = True
    p.group("文字与颜色")
    p.field('lyric.size', '主行字号', 'int', 12, 96, unit='px')
    p.field('lyric.trans_scale', '第二行字号比例', 'slider', 40, 100, unit='%', factor=100,
            tip='译文或下一句相对于主行的字号。')
    p.field('lyric.line_gap', '两行间距', 'int', 0, 40, unit='px')
    p.field('lyric.color_mode', '颜色来源', 'choice',
            items=[('跟随音频条', 'bar'), ('自定义', 'custom')],
            tip='跟随音频条时，歌词使用相同的强调色和渐变。')
    p.field('lyric.color', '自定义文字颜色', 'color',
            tip='将颜色来源设为「自定义」后生效。')
    p.field('lyric.gradient', '垂直渐变', 'bool',
            tip='让文字颜色从上到下逐渐变化。')
    p.group("位置")
    p.field('lyric.follow', '跟随灵动岛', 'bool',
            tip='关闭后可独立放置。要拖动歌词，请先在「灵动岛」中关闭「锁定位置」。').tip_row = True
    p.field('lyric.align_horizontal', '保持水平居中', 'bool',
            tip='关闭跟随后，歌词仍与灵动岛水平居中，可上下拖动。')
    p.field('lyric.gap', '与灵动岛的间距', 'int', 0, 200, unit='px',
            tip='仅在跟随时生效。要调整两行歌词的距离，请更改「两行间距」。')
    p.group("窗口大小")
    p.field('lyric.scale', '整体缩放', 'slider', 30, 300, unit='%', factor=100,
            tip='同步调整字号、间距和窗口尺寸。')
    p.field('lyric.width', '窗口宽度', 'int', 0, 2000, unit='px',
            tip='设为 0 时随歌词长度变化。使用固定宽度可减少换句时的跳动。')
    p.field('lyric.pad_x', '左右留白', 'int', 0, 200, unit='px')
    p.field('lyric.pad_y', '上下留白', 'int', 0, 120, unit='px')
    p.button("将歌词窗移回屏幕顶部中央", lambda: _do_reset("lyric"),
             "跟随模式下，灵动岛和歌词窗会一起移动。")
    pages.append(p)

    p = Page("播放控制与热键", "设置播放控制方式、悬停时可用的按键和全局快捷键。")
    p.switch_key = "behavior.own_hotkeys_enabled"
    p.group("播放控制")
    p.field('behavior.own_hotkeys_enabled', '启用播放快捷键', 'bool',
            tip='关闭后仍可使用灵动岛的播放按钮。')
    p.field('behavior.control_method', '控制方式', 'choice',
            items=[('系统媒体键', 'media'), ('网易云全局快捷键', 'hotkey'), ('快捷键优先，媒体键备用', 'auto')],
            tip='系统媒体键可能控制其他播放器。选用网易云快捷键时，请先在客户端开启全局快捷键并核对下方键位。').tip_row = True
    p.field('behavior.own_hotkey_sends', '转发播放指令', 'bool')
    p.group("灵动岛播放快捷键")
    p.field('behavior.own_hotkey_play', '播放或暂停', 'text',
            tip='输入 Up、Left 或 Ctrl+Alt+P 等键名，留空可停用该快捷键。')
    p.field('behavior.own_hotkey_prev', '上一首', 'text')
    p.field('behavior.own_hotkey_next', '下一首', 'text')
    p.field('behavior.bare_arrows_global', '全局使用方向键', 'bool',
            tip='默认仅在鼠标悬停于灵动岛时响应单独的方向键。开启后会占用其他程序中的方向键。').tip_row = True
    p.group("网易云音乐全局快捷键")
    p.field('behavior.hotkey_play', '播放或暂停', 'text',
            tip='与网易云音乐「设置 → 快捷键」中的全局快捷键保持一致。')
    p.field('behavior.hotkey_prev', '上一首', 'text')
    p.field('behavior.hotkey_next', '下一首', 'text')
    p.group("显示或隐藏悬浮窗")
    p.field('behavior.hotkey_enabled', '启用全局快捷键', 'bool',
            tip='在其他应用中也可显示或隐藏悬浮窗。')
    p.field('behavior.hotkey', '切换显示的组合键', 'text',
            tip='建议使用未被占用的字母、数字或功能键组合。')
    pages.append(p)

    p = Page("音乐源与缓存", "选择安装目录，设置曲目匹配和缓存保留时间。")
    p.switch_key = "source.enabled"
    p.group("客户端")
    p.field('source.enabled', '联网获取歌词与封面', 'bool',
            tip='关闭后优先使用本地已有的歌词和封面。')
    p.field('source.client_dir', '安装目录', 'path',
            tip='留空时自动查找网易云音乐。找不到时，选择包含 cloudmusic.exe 的文件夹。').tip_row = True
    p.field('behavior.ncm_control_on_launch', '最小化时允许调进度', 'bool',
            tip='网易云音乐完全退出后，下次由灵动岛启动时生效。此功能会开启仅限本机访问的调试接口，其他本机程序也可能访问。').tip_row = True
    p.group("歌曲识别")
    p.field('source.resolve_mode', '曲目匹配', 'choice',
            items=[('自动匹配', 'auto'), ('仅联网搜索', 'search'), ('仅本地播放列表', 'local')],
            tip='未获取到歌曲编号时，自动模式先查本地播放列表，找不到再联网搜索。选择本地匹配仍可联网下载歌词与封面。').tip_row = True
    p.field('behavior.reflow_interval_ms', '切歌检测间隔', 'int', 100, 5000, unit='ms')
    p.field('source.request_timeout', '网络请求超时', 'int', 1, 60, unit='秒',
            tip='设置曲目搜索的最长等待时间。歌词和封面下载另有较短的超时限制。')
    p.group("缓存")
    p.field('source.cache_days', '缓存保留时间', 'int', 0, 365, unit='天',
            tip='按文件存放天数清理歌词和封面。选择「不自动清理」可一直保留。').tip_row = True
    pages.append(p)

    p = Page("其他设置", "管理登录启动、动画时长和播放按钮的显示方式。")
    p.switch_key = "window.animations_off"
    p.group("动画")
    p.field('window.animations_off', '关闭所有动画', 'bool',
            tip='跳过换句和窗口过渡动画，便于减少画面移动。')
    p.field('window.anim_scale', '动画时长倍率', 'slider', 30, 300, unit='%', factor=100,
            tip='100% 使用各项设置的时长，200% 会让动画用时加倍。关闭所有动画时不生效。').tip_row = True
    p.group("启动")
    p.field('behavior.autostart', '登录 Windows 时启动', 'bool',
            tip='只对当前 Windows 账户生效。')
    p.field('behavior.start_minimized', '启动时隐藏悬浮窗', 'bool',
            tip='从系统托盘的 NeteaseFloat 图标可以重新显示悬浮窗。')
    p.group("播放按钮")
    p.field('behavior.always_show_buttons', '始终显示播放按钮', 'bool',
            tip='关闭后，鼠标移到灵动岛上才会显示播放按钮。')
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

            elif f.key == "source.resolve_mode":
                f.getter = lambda: "local" if CONFIG.get("source.resolve_mode") == "playinglist" else CONFIG.get("source.resolve_mode", "auto")
            elif f.key == "behavior.control_method":
                f.getter = lambda: "auto" if CONFIG.get("behavior.control_method") == "both" else CONFIG.get("behavior.control_method", "media")
            elif f.key == "window.island_fps":
                f.getter = lambda: min(120, int(CONFIG.get("window.island_fps", 120) or 0))
            f.hidden = f.key in (page.switch_key, "behavior.own_hotkey_sends")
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
