"""配置管理：读写 JSON 配置，提供默认值与原子落盘。

配置文件位置：%APPDATA%\\NeteaseFloat\\config.json
"""
from __future__ import annotations

from copy import copy, deepcopy
import json
import hashlib
import logging
import math
import os
import tempfile
import threading
from pathlib import Path
from typing import Any

APP_NAME = "NeteaseFloat"
log = logging.getLogger(__name__)
_save_lock = threading.RLock()

# 布局版本号。改动窗口默认尺寸时把它 +1，并在这里补上迁移逻辑，
# 否则老用户配置文件里存的旧高度会盖掉新默认值，看起来像"没生效"。
LAYOUT_REV = 3

# 「歌词延后」语义版本号。旧版本的说明与实现相反，且只在 LRC 带 offset 时
# 才应用（等于没生效），所以旧值必须丢弃。单独用一个版本号，
# 免得为了重置一个毫秒值把用户的窗口尺寸也一起重置掉。
LYRIC_OFFSET_REV = 1

# 封面边距版本号。旧基准高度是 76（= 封面 62 + 上下各 7），
# 导致封面到上下边只有 7px、到左边却有 10px，看起来偏下。
# 新基准 82（= 62 + 10×2）让三边等宽。
# 又单独一个版本号：只为了一件事改高度，不该顺带重置别的设置。
COVER_MARGIN_REV = 1

# 样式尺寸版本号。
#
# 每次调整某个样式的**基准尺寸**就 +1，并在 _migrate_style_size 里
# 把"看起来还是上一版默认值"的窗口尺寸更新到新值。
#
# 为什么必须这么做：尺寸存在用户配置里，只改代码里的常量对老用户无效。
# 实际踩过：岛样式从 54 改到 65，而用户配置里还是 52，
# 结果 50px 的封面塞进 52px 的胶囊，看起来"封面特别大"。
#
# 版本历史：
#   1 -> 灵动岛 340x54（首版）
#   2 -> 灵动岛 340x65（照参考图量出来的比例）
#   3 -> 灵动岛 340x54（用户要求"整体更扁"）
#   4 -> 灵动岛 340x49（用户要求"高度再低一点"）
STYLE_SIZE_REV = 4

# 各样式在**上一版**的基准尺寸。用来判断用户配置里的值
# 是否"只是旧默认值"——只有旧默认值才自动更新，
# 用户手动调过的尺寸一律保留。
STYLE_SIZE_PREV: dict[str, list[tuple[int, int]]] = {
    # 340x51/269x51 是用户实际调出过的尺寸：它们比新基准"方"，
    # 所以一并纳入迁移 —— 用户要的正是"更扁"，留着旧值就看不到效果。
    "island": [(340, 52), (340, 54), (340, 65), (340, 51), (269, 51),
               (270, 51), (269, 50)],
    "card": [(340, 76)],
}

# 各样式当前的**基准尺寸**（未缩放）。
#
# 放在 config 里而不是各自的 UI 模块里，是因为：
#   * 配置迁移需要知道基准值来判断"这是不是旧默认值"
#   * 设置面板切换样式时也要用它
#   * config 是底层模块，若反过来导入 UI 模块会形成循环导入
# UI 模块（island.py / overlay.py）从这里读取，保证只有一个真实来源。
#
# 版本历史：
#   card   340x76 -> 340x82（封面三边等宽）
#   island 340x52 -> 340x54 -> 340x65（照参考图量的比例）
STYLE_BASE: dict[str, tuple[int, int]] = {
    "card": (340, 82),
    "island": (340, 65),
}

# 暂停识别时序版本号。阈值从可配置项改为内置常量，因为用户配置里可能
# 留着导致功能失效的旧值（例如 1200ms），而且这类时序参数本来也不该让用户调。
PAUSE_TIMING_REV = 1

# 共享显示开关合并（`island_show_text` -> `show_text`）的迁移版本号。
TEXT_MERGE_REV = 1
# 「纯黑时钟过渡时长」从固定 420ms 改成 0（跟随形变）的迁移版本号。
CLOCK_FADE_REV = 1
# 「暂停渐弱时长」默认值 1000 -> 1300 的迁移版本号。
PAUSE_FADE_REV = 1

DEFAULTS: dict[str, Any] = {
    "layout_rev": LAYOUT_REV,
    "lyric_offset_rev": LYRIC_OFFSET_REV,
    "cover_margin_rev": COVER_MARGIN_REV,
    "style_size_rev": STYLE_SIZE_REV,
    # ---- 窗口 ----
    "window": {
        "x": -1,
        "cx": -1,              # -1 表示首次启动自动放到默认位置（主屏顶部居中）
        "y": -1,
        # 删减版：**只有灵动岛一种形态**，`style` 键保留但恒为 "island"。
        #
        # 为什么保留这个键而不是删掉：老用户配置里有 `style: "card"`，
        # 删键会让 `overlay_style()` 读到 None；保留它并做一次迁移
        # （见 load() 里的 "card" -> "island"）更稳，也方便以后回滚。
        "style": "island",
        # ---- 各组件的"真开关"（用户要求"每张卡片都给一个真开关"）----
        #
        # 删减版去掉了 `card_enabled` 与 `island_enabled`：
        # 灵动岛是这个程序**唯一的主窗口**，给它一个"总开关"只会让人
        # 误以为关掉之后就什么都不剩。要隐藏窗口用右键菜单或"全屏时隐藏"。
        "bars_enabled": True,          # 音频条
        "cover_enabled": True,         # 封面
        "bg_enabled": True,            # 背景（关掉 = 透明无背景）
        "liquid_glass_enabled": False,
        "liquid_glass_strength": 0.55,
        "liquid_glass_blur": 0.55,
        "liquid_glass_tint": 0.08,
        "liquid_glass_opacity": 1.0,
        "liquid_glass_realtime": True,
        "width": 510,
        "height": 69,
        "scale": 1.5,          # 整体缩放：宽高/封面/字号/圆角一起按比例变
        "opacity": 1.0,        # 整窗不透明度（连封面与文字一起）
        "bg_opacity": 0.92,    # 背景层单独的不透明度（不影响封面与文字）
        "bg_mode": "glass",    # solid | glass | cover | image
        "bg_color": "#12141A", # solid 模式底色
        "bg_image": "",        # image 模式图片路径
        "bg_image_fit": "cover",
        "corner_radius": 12,
        "cover_border": True,  # 封面加细描边，避免深色封面在浅背景上糊边
        "always_on_top": True,
        "lock_position": False,
        "font_family": "",     # 空 = 自动挑选系统中文字体
        "lyric_size": 15,
        "title_size": 13,
        # ---- 中日英三语分别选择"显示原文还是翻译" ----
        # 逐行判定该句属于哪种语言，再按对应设置决定显示什么：
        #   "original"    显示原文
        #   "translation" 显示翻译（该行没有译文时**回退到原文**）
        # 用途：日语歌想看中文翻译，同时中文歌仍保留原文。
        "lyric_zh_mode": "original",
        "lyric_ja_mode": "original",
        "lyric_en_mode": "original",
        # ---- 分形态的"文字 / 歌词"设置 ----
        #
        # 上面那批（`show_text` / `title_size` / `lyric_size` /
        # `lyric_*_mode`）是**共享的兜底值**：没设过自己的值时就用它。
        # 下面这批是**灵动岛自己的值**，一旦设过就只影响它。
        # 取值见 `nf/ui/styles.py` 里的 `style_text_cfg()`。
        #
        # 删减版：`card_*` 这批已删（卡片形态不存在）。
        # **`island_*` 必须保留** —— 用户现有配置里存的就是这些键，
        # 删掉会让字号读成 None、文字直接消失。
        "island_show_text": None,
        "text_color": "#FFFFFF",
        "accent_color": "#FA5C5C",
        "show_title": True,    # 是否显示歌名（去掉歌手是固定行为）
        # 是否显示歌词与歌名。关闭后胶囊里只剩封面与音频条。
        # 用户要求："可以关闭歌词歌名显示，只留封面和条子"。
        "show_text": True,
        # 关闭文字时，封面与音频条之间空隙的大小（**占封面宽度的倍数**）。
        # 用户要求"封面和条子中间的空隙大小要可以自定义"。
        # 用倍数而不是像素：这样在不同缩放/尺寸下比例一致。
        # 1.35 约等于参考图的观感；调大更松、调小更紧。
        "text_hidden_gap": 1.35,
        # 关闭文字时，封面与音频条之间空隙的大小（占封面宽度的倍数）。
        # 用户要求"封面和条子中间的空隙大小要可以自定义"。
        # 1.35 ≈ 参考图的观感；调大就更松、调小就更紧。
        "text_hidden_gap": 1.35,
        # 是否显示歌词与歌名。关闭后胶囊里只剩封面与音频条（中间留一点空）。
        # 用户要求："可以关闭歌词歌名显示，只留封面和条子"。
        "show_text": True,
        # 从封面自动提取文字色与强调色（设置里可开关）。
        # 开启后两者都跟封面走，但**同源而略有区别**：
        # 文字提亮偏柔和，强调色更饱和并与文字拉开色相/明度差，
        # 这样"一眼看出跟封面同色系"，同时文字与强调元素仍能分清。
        # 封面接近纯黑或纯白时提取不到颜色，会自动保留下面这两项设置。
        "color_from_cover": False,
        # 灵动岛音频条的帧率上限。0 = 按显示器刷新率自动（上限 120）。
        # 数值越高越顺滑，代价是重绘次数线性增长。
        "island_fps": 120,
        # ---- 音频条表现（设置面板可调）----
        # 灵敏度：直接乘在频谱电平上。调大 -> 更容易冲高（1.0 为内置值）。
        "bar_sensitivity": 1.0,
        # 响应速度：包络的起音系数，越大跟得越紧（0.2~1.0）。
        # 调小会更平滑但显得"慢半拍"。
        "bar_response": 0.90,
        # 频谱采样间隔（毫秒）。这是**延迟的主要来源**：
        # 采样越密跟得越紧，代价是 CPU（每次约 2.2ms 的 Goertzel 计算）。
        #   16ms ≈ 60Hz 采样，约 14% 单核
        #   33ms ≈ 30Hz 采样，约 7% 单核
        #   50ms ≈ 20Hz 采样，约 4.4% 单核
        "bar_sample_ms": 33,
        # ---- 音频条几何（可调大小 / 位置）----
        # 整体高度缩放：1.0 = 默认比例；0.4 = 矮一半多；2.0 = 高两倍
        "bar_scale": 1.0,
        # 单条宽度（像素基准值，会随岛缩放）
        "bar_width": 2.5,
        # 音频条数量（3~16 根）
        "bar_count": 6,
        # 暂停时音频条"落下"的时长（毫秒）
        "bar_fall_ms": 260,
        # 右键展开面板的尺寸（设计稿 1096x500 的等比缩放结果）
        "expand_width": 600,
    "expand_scale": 1.0,
    "expand_ms": 260,
    "collapse_ms": 260,
    # 展开面板的显示开关 / 圆角
    "panel_bars": True,
    "panel_progress": True,
    "panel_radius": 1.0,
        "expand_height": 274,
        # 条与条之间的间距（像素基准值）
        "bar_gap": 2.0,
        # 音频条右端到胶囊右边缘的距离（像素基准值）
        "bar_right_pad": 12,
        # 文字区最大宽度（占窗口宽度的比例）。
        # 短歌词时右侧会是大片空白、长歌词会贴到音频条上，
        # 所以给个上限；调大就是"文字可以更长"。
        # 灵动岛里过长歌词的滚动速度（像素/秒，30~200）。只在岛样式下生效：
        # 卡片样式不滚动，歌词直接省略号截断。
        # 注意：overlay 早就读了这个键，但配置里一直没有定义 ——
        # 一直取的是代码兜底值 78，等于这项形同虚设（静态扫描查出来的）。
        "bar_scroll_speed": 78.0,

        # ---- 暂停 / 无音频时变纯黑 ----
        #
        # 用户要求："暂停后可以设置立即做动画变纯黑或等待一段时间后再变纯黑，
        # 以及未打开音乐软件时也是纯黑。以及可以设置纯黑的时候是否显示时间"。
        "blank_when_idle": False,          # 总开关
        "blank_after_idle_ms": 60000,      # 持续没播放多久后变纯黑
        "blank_width": 0,                  # 纯黑胶囊宽度；0 = 暂停时不显示
        "blank_width_anim_ms": 260,        # 收成纯黑 / 展开的动画时长
        "blank_clock": False,              # 纯黑时是否显示时间
        "blank_clock_follow_accent": True, # 时间颜色跟随封面取色
        "blank_clock_color": "#FFFFFF",
        "blank_clock_seconds": False,      # 是否显示秒
        "blank_clock_scale": 0.34,         # 字号占胶囊高度的比例
        # 0 = 与 `blank_width_anim_ms` 同步收尾（避免中间空一段纯黑）
        "blank_clock_fade_ms": 0,

        # 暂停时音频条"渐弱到最短"的时长（毫秒）。
        #
        # 用户反馈过两次：先要"半秒左右"，看到效果后改成"一秒左右"；
        # 后来又要求"不要消失一下，而是直接减弱成最小"，
        # 所以现在是**只收缩高度、不做透明度淡出**，时长默认 1300ms。
        # 注意：这个默认值变过（500 -> 1000 -> 1300），
        # 老配置里存着旧值，靠 `_migrate_pause_fade()` 迁移。
        "pause_fade_ms": 1300,
    },
    # ---- 独立歌词窗口（字段默认值由窗口和设置页提供） ----
    "lyric": {},
    # ---- 行为 ----
    "behavior": {
        "autostart": False,
        "start_minimized": False,
        # ---- 网易云调试通道（CDP）----
        #
        # 用户要求："将之前版本的控制和识别方式换成这个"。
        # 原来的识别是 UI Automation（只能读"在播/暂停"，且 CEF 的 UIA 树
        # 会休眠，要反复唤醒）；控制是媒体键 / 全局热键（热键本机不生效、
        # 媒体键会被别的播放器抢）。
        #
        # 新通道：用 `--remote-debugging-port` 启动网易云，通过 CDP 直接
        # 读 store、拿真实进度与歌词、派发播放动作。详见 nf/ncm_console.py。
        #
        # `ncm_enabled=False` 可强制回到旧通路（排错时用）。
        "ncm_enabled": True,
        # 由灵动岛启动全新的网易云实例时，允许使用本机控制通道。
        "ncm_control_on_launch": False,
        # 调试端口。网易云只绑 127.0.0.1，不要改成对外地址。
        "ncm_port": 9223,
        # 网易云可执行文件路径。留空 = 自动探测常见安装位置。
        "ncm_exe": "",
        # 悬浮窗启动时打开网易云。已有正常窗口时保留当前实例。
        "ncm_auto_launch": True,
        "reflow_interval_ms": 400,     # 轮询网易云窗口标题的间隔
        # **不显示歌词时**的轮询间隔（毫秒）。
        #
        # 用户要求："不显示歌词的时候就不用通过倒计时判断切歌了，
        # 直接根据音乐软件的数据判断就行"。
        # 歌词关掉后没有任何"倒计时"要维护 —— 歌名/封面/进度都是音乐
        # 软件直接给的数据，只要尽快发现"换歌了"即可，所以这里用很短的
        # 间隔（默认 150ms，几乎是立刻反映）。
        "no_lyric_poll_ms": 150,
        # 控制按钮（上一首/播放/下一首）是否**一直显示**。
        #   False（默认）= 只在鼠标悬停时出现
        #   True          = 常驻显示（右键菜单里的"固定显示控制按钮"）
        #
        # 早先这里是 show_controls_on_hover，而右键菜单里的"固定显示"改的是
        # overlay 的一个**内存变量** _buttons_pinned —— 两者互不相干，
        # 于是设置面板里的勾选框控制不了那个开关，右键切换重启后也丢失。
        # 现在合并成同一个配置键，两处入口改的是同一个值。
        "always_show_buttons": False,
        # 灵动岛里过长歌词的滚动速度（像素/秒）。只在岛样式下生效：
        # 卡片样式不滚动，歌词直接省略号截断。
        # 早先 overlay 里读了这个键但配置里没有定义 —— 一直取的是代码里的
        # 兜底值 78，等于设置项形同虚设（静态扫描查出来的）。
        "bar_scroll_speed": 78.0,
        "hide_when_no_music": False,
        "hide_when_fullscreen": True,
        "show_translation": False,     # 旧开关，已被 window.lyric_*_mode 取代
        "lyric_animation": True,       # 歌词切换动画
        "lyric_offset_ms": 150,        # 歌词整体偏移：正数=歌词延后（听得更准）
        "auto_latency_trim": True,     # 自动补偿「开始出声 -> 检测到换歌」的延迟
        # 注意：以下三项**刻意不放在配置里**，由代码内置常量决定：
        #   · 暂停识别时序（确认阈值、检测节拍）
        #   · 是否用音频会话自动判断播放/暂停
        #   · 是否用只读内存读播放位置
        # 原因：它们在本机实测都不可靠（会话状态恒报 Inactive、
        # 内存定位会选中静态字段），配错了会让歌词乱停或进度错位；
        # 而且旧配置文件里的残留值会顶掉新默认值，导致"改了默认值却不生效"
        # —— 这个坑踩过两次，所以从配置面移出去。
        "hotkey_enabled": False,
        "hotkey": "Ctrl+Alt+L",
        # ---- 播放控制（2026-10 实测两条通路都可用）----
        # 发指令的方式：
        #   "hotkey" 只发网易云自身的全局快捷键（最干净，不会误控别的播放器）
        #   "media"  优先使用网易云播放栏，无法调用按钮时使用系统媒体键
        #   "both"   优先 hotkey，发不出去时退回 media
        #            注意**不能两条都发** —— 那样按一次会切换两次，等于没反应
        "control_method": "media",
        # 网易云「设置 → 快捷键」里的键位。默认值只是参考，
        # 用户改过就要在这里同步改（设置面板可改）。
        # 方向键是否**全局**生效：
        #   True  -> ↑ 播放/暂停、← 上一首、→ 下一首 在任何程序里都生效
        #            （副作用：系统方向键被本程序接管）
        #   False -> 只在鼠标悬停悬浮窗时生效，不影响其它程序
        "bare_arrows_global": False,
        "own_hotkeys_enabled": True,
        "own_hotkey_play": "Up",
        "own_hotkey_prev": "Left",
        "own_hotkey_next": "Right",
        "hotkey_play": "Ctrl+Alt+P",
        "hotkey_next": "Ctrl+Alt+Right",
        "hotkey_prev": "Ctrl+Alt+Left",
        # 监听用户自己按这些快捷键，好让歌词跟着同步
        "listen_hotkeys": True,
        # 程序自己按下的"暂停/播放"快捷键（全局，任意界面可用；留空则关闭）
        "own_toggle_key": "",
        "pause_timing_rev": PAUSE_TIMING_REV,
    },
    # ---- 诊断 ----
    # 供外部（开发/排障）请求应用执行一次诊断并把结果写进日志。
    # 之所以要这个机制：某些环境（沙箱）下无法直接读取网易云进程，
    # 但**用户自己启动的实例**有权限 —— 借它去取真实数据。
    "diag": {
        "request": "",        # "fields" = 分析播放位置字段
        "seconds": 8.0,
    },
    # ---- 数据源 ----
    "source": {
        # **联网总开关**（用户要求"每张卡片都给一个真开关"）。
        #
        # 关掉后：不再向网易云请求歌词/封面，只用**本地缓存**里已有的内容。
        # 用途：完全离线、或者不想让本程序联网时仍然能看到缓存过的歌词。
        "enabled": True,
        "client_dir": "",              # 网易云安装目录，留空自动探测
        "resolve_mode": "auto",        # auto | playinglist | search
        "use_desktop_lyric": True,     # 读桌面歌词做同步校正
        "cache_days": 30,
        "request_timeout": 12,
    },
}


def config_dir() -> Path:
    """配置与缓存根目录。

    优先读环境变量 `NETEASEFLIGHT_HOME`（便于便携使用与开发调试），
    否则用 `%APPDATA%\\NeteaseFloat`。

    ⚠️ **测试/探针环境下强制隔离**（见 `_force_test_isolation`）。
    这是踩过一次惨痛教训之后加的保险：`tests/` 下有 33 个脚本没有设置
    `NETEASEFLIGHT_HOME`，而 `CONFIG.set(path, value)` 的 `save` 默认是
    True —— 它们的调参于是**直接写进了用户的真实配置**。
    用户反馈的"设置里无法保存"、"灵动岛歌词不见了"，
    真因就是测试把 `window.island_show_text` 从 True 改成了 False。
    """
    _force_test_isolation()
    override = os.environ.get("NETEASEFLIGHT_HOME")
    if override:
        d = Path(override)
    else:
        base = os.environ.get("APPDATA") or str(Path.home())
        d = Path(base) / APP_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


# 是否已经做过"测试隔离"检查（只做一次）
_ISOLATION_DONE = False


def _force_test_isolation() -> None:
    """在**测试/探针脚本**里把配置目录强制指到仓库的 `.devdata`。

    判据（任一成立即当作测试环境）：
      · 主脚本名以 test_ / probe_ / check_ / diag_ / measure_ / capture_ 开头
      · 命令行里出现 pytest / unittest
      · 用户已经显式设了 `NETEASEFLIGHT_HOME`（那就不管）

    为什么放在这里，而不是让每个测试脚本自己设：靠"记得设"是不可靠的 ——
    实测有 33 个脚本忘了，而遗忘的代价是**改坏用户的配置**。
    这个函数让"忘记"变得无害。
    """
    global _ISOLATION_DONE
    if _ISOLATION_DONE:
        return
    _ISOLATION_DONE = True
    if os.environ.get("NETEASEFLIGHT_HOME"):
        return
    try:
        argv0 = os.path.basename(sys.argv[0] or "")
        joined = " ".join(sys.argv[:3]).lower()
        # ⚠️ **`final_check` / `monitor` / `stress_` 一类也要算测试环境。**
        #
        # 踩过（第二次改坏用户配置）：这些脚本不以 `test_`/`check_` 开头，
        # 被这个判据漏掉了。而 `final_check.py` 的"改设置压力测试"会
        # **大面积改配置**（缩放 / 显示文字 / 全屏隐藏 / 歌词窗 / 唱片窗），
        # `stress_settings.py` 同理。它们虽然自己有备份还原，
        # 但只要中途异常退出（或备份时机不对），用户的真实配置就被改坏了 ——
        # 用户看到的就是"设置改了没反应""关掉的窗口又自己冒出来"。
        #
        # 判据宁宽勿漏：这些名字都是**开发/验证脚本**，不可能作为
        # 用户运行的入口，所以误判也没有代价。
        is_test = (argv0.startswith(("test_", "probe_", "check_", "diag_",
                                     "measure_", "capture_", "hotkey_e2e",
                                     "final_check", "monitor",
                                     "why_island_hides", "stress_",
                                     "inventory_", "audit_", "visual_",
                                     "compare_", "pixel_"))
                   or "pytest" in joined or "unittest" in joined)
        # ⚠️ **再补一条：脚本在 `tests/` 或 `tools/` 目录下就算测试。**
        #
        # 为什么光看文件名不够（踩过）：`tests/` 下有大量不以
        # `test_`/`probe_` 开头的辅助脚本（`pause_netease.py`、
        # `restore_user_config.py`、`hotkey_e2e.py` …），
        # 以及 `tools/` 下我临时写的脚本。按名字判断必然漏。
        # 按**目录**判断不会漏，而这两个目录永远不是用户的运行入口。
        if not is_test:
            try:
                if Path(sys.argv[0]).resolve().parent.name.lower() in (
                        "tests", "tools"):
                    is_test = True
            except Exception:
                pass
        if not is_test:
            return
        repo = Path(__file__).resolve().parent.parent
        home = repo / ".devdata"
        home.mkdir(parents=True, exist_ok=True)
        os.environ["NETEASEFLIGHT_HOME"] = str(home)
    except Exception:
        pass


def config_path() -> Path:
    return config_dir() / "config.json"


def cache_dir() -> Path:
    d = config_dir() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def cover_cache_dir() -> Path:
    d = cache_dir() / "cover"
    d.mkdir(parents=True, exist_ok=True)
    return d


def lyric_cache_dir() -> Path:
    d = cache_dir() / "lyric"
    d.mkdir(parents=True, exist_ok=True)
    return d


def log_path() -> Path:
    return config_dir() / "app.log"


def _deep_merge(base: dict, override: dict) -> dict:
    out = deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(base.get(k), dict):
            if isinstance(v, dict):
                out[k] = _deep_merge(base[k], v)
        else:
            out[k] = v
    return out


def _apply_edits(previous: dict, edited: dict, recovered: dict) -> None:
    """Reapply local edits on top of another writer's copy of the profile."""
    for key in previous.keys() - edited.keys():
        recovered.pop(key, None)
    for key, value in edited.items():
        if key in previous and previous[key] == value:
            continue
        if isinstance(value, dict) and isinstance(recovered.get(key), dict):
            old_section = previous.get(key)
            _apply_edits(old_section if isinstance(old_section, dict) else {}, value, recovered[key])
        else:
            recovered[key] = deepcopy(value)


def _read_profile(path: Path) -> dict | None:
    """Return None only after preserving the exact bytes of a damaged profile."""
    try:
        original = path.read_bytes()
    except FileNotFoundError:
        return {}
    try:
        raw = json.loads(original.decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("设置根节点必须是对象")
        return raw
    except (ValueError, RecursionError) as exc:
        backup = path.with_name("config.invalid-" + hashlib.sha256(original).hexdigest()[:16] + ".json")
        try:
            with backup.open("xb") as f:
                f.write(original)
        except FileExistsError:
            if backup.read_bytes() != original:
                raise OSError("设置备份内容不完整") from exc
        log.warning("设置文件解析失败，原文件已备份：%s", exc)
        return None


def _reorder_like(data: dict, ref: dict) -> dict:
    """按 `ref` 的键序重排 `data`（递归），`ref` 里没有的键追加在后面。

    为什么需要它：`self._data` 是"`DEFAULTS` 深拷贝 + 磁盘值合并"的产物，
    键序跟磁盘上的不一定相同。写盘时若不重排，即使只改了一个值，
    **整个文件的键序都会变**（diff 看着像改了一大片），
    外部按哈希/差异判断的工具也会误报"配置被大量改动"。

    按磁盘键序重排后，真正变化的部分就只剩用户改的那几个键。
    """
    if not isinstance(data, dict) or not isinstance(ref, dict):
        return data
    out: dict = {}
    for k in ref:
        if k in data:
            v = data[k]
            r = ref[k]
            out[k] = (_reorder_like(v, r)
                      if isinstance(v, dict) and isinstance(r, dict) else v)
    for k, v in data.items():
        if k not in out:
            out[k] = v
    return out


def _log_migration(rev_from: int, rev_to: int, w0, h0, xy0, w1, h1, xy1) -> None:
    """把迁移结果写进日志。

    打包成 exe 后没有控制台，配置迁移又只在升级时发生一次，
    出了问题很难复现 —— 所以这里固定留一条日志。
    """
    try:
        import logging
        logging.getLogger(__name__).info(
            "配置迁移 layout_rev %s -> %s | 窗口 %sx%s%s -> %sx%s%s",
            rev_from, rev_to, w0, h0, f"@{xy0[0]},{xy0[1]}" if xy0 else "",
            w1, h1, f"@{xy1[0]},{xy1[1]}",
        )
    except Exception:
        pass


class Config:
    """带点号路径访问的配置对象，例如 cfg.get('window.opacity')。"""

    def __init__(self, *, _persist_migrations: bool = True) -> None:
        self._data: dict[str, Any] = deepcopy(DEFAULTS)
        self.load(_persist_migrations=_persist_migrations)

    # ---- 读写 ----
    def load(self, *, _persist_migrations: bool = True) -> None:
        self._read_failed = False
        self._unread_snapshot = None
        self._disk_snapshot = None
        try:
            raw = _read_profile(config_path())
        except OSError as exc:
            self._read_failed = True
            self._unread_snapshot = deepcopy(self._data)
            log.warning("暂时无法读取设置，将使用内存中的设置：%s", exc)
            return
        if raw is None:
            return
        self._disk_snapshot = deepcopy(raw)
        self._load_values(raw)
        if _persist_migrations and raw != self._data:
            self.save()

    def _load_values(self, raw: dict) -> None:
        """Apply defaults, validation and migrations in memory as one update."""
        for key, attr in (("layout_rev", "_disk_rev"), ("lyric_offset_rev", "_disk_offset_rev"),
                          ("cover_margin_rev", "_disk_cover_rev"), ("style_size_rev", "_disk_style_rev"),
                          ("clock_fade_rev", "_disk_clock_fade_rev"), ("pause_fade_rev", "_disk_fade_rev")):
            value = raw.get(key)
            setattr(self, attr, value if isinstance(value, int) else 0)
        behavior = raw.get("behavior", {})
        pause_rev = behavior.get("pause_timing_rev") if isinstance(behavior, dict) else None
        self._disk_pause_rev = pause_rev if isinstance(pause_rev, int) else 0
        self._data = _deep_merge(DEFAULTS, raw)
        # The three geometry values enter both Qt sizing and legacy migrations.
        # A single invalid value must not make the whole profile unbootable.
        window = self._data["window"]
        for key in ("width", "height", "scale"):
            try:
                value = float(window[key])
                if not math.isfinite(value) or value <= 0 or value > 2**31 - 1:
                    raise ValueError
                window[key] = value if key == "scale" else max(1, int(round(value)))
            except (TypeError, ValueError, OverflowError):
                window[key] = DEFAULTS["window"][key]
        for key in ("window.liquid_glass_enabled", "window.liquid_glass_strength",
                    "window.liquid_glass_blur", "window.liquid_glass_tint",
                    "window.liquid_glass_opacity", "window.liquid_glass_realtime"):
            self.set(key, self.get(key), save=False)
        # 迁移顺序：**先修布局/时序这类会改默认值的，再做"合并/改名"类的**。
        # 每个迁移内部都有各自的 *rev 做幂等，重复调用是安全的。
        self._migrate()
        self._migrate_lyric_offset()
        self._migrate_pause_timing()
        self._migrate_cover_margin()
        self._migrate_style_size()
        self._migrate_merge_show_text()
        self._migrate_clock_fade()
        self._migrate_pause_fade()

    def _migrate_merge_show_text(self) -> None:
        """把老的 `window.island_show_text` 合并进共享的 `window.show_text`。

        为什么：用户反馈"显示歌名歌词这个设置在两个界面不同步"。
        根因是同一个开关存在**两个配置键** —— 第 1 页「灵动岛」写共享键
        `window.show_text`，「窗内文字与歌词」页写分形态键
        `window.island_show_text`。而取值规则是"分形态优先"，
        于是**只要分形态值被设过一次，共享值就永远被忽略**，
        两个页面各改各的，互相看不见。

        删掉卡片形态后只剩灵动岛，这个"分形态开关"没有可分的对象，
        所以统一成一个键。迁移规则：

          · 分形态值存在 -> **以它为准**写进共享键（尊重用户最后的选择，
            否则会出现"我明明关掉了文字，升级后自己又开了"），
            然后把分形态值清成 `None`（表示"没单独设过"，回落共享值）
          · 分形态值本来就是 `None` -> 什么都不做

        用 `text_merge_rev` 做幂等标记：迁移只跑一次，
        之后用户在设置里怎么改都不会再被覆盖。
        """
        w = self._data.get("window")
        if not isinstance(w, dict):
            return
        rev = self._data.get("text_merge_rev")
        if isinstance(rev, int) and rev >= TEXT_MERGE_REV:
            return
        own = w.get("island_show_text", None)
        if own is not None:
            w["show_text"] = bool(own)
            w["island_show_text"] = None
        self._data["text_merge_rev"] = TEXT_MERGE_REV
        import logging
        logging.getLogger(__name__).info(
            "配置迁移：文字开关合并为共享键 window.show_text=%s"
            "（原 island_show_text=%s）", w.get("show_text"), own)

    def _migrate_style_size(self) -> None:
        """把"上一版的样式默认尺寸"更新成当前版本的基准尺寸。

        为什么需要：窗口尺寸存在用户配置里，只改代码常量对老用户无效。
        实际踩过：灵动岛从 54 改到 65，而用户配置里还是 52，
        于是 50px 的封面塞进 52px 的胶囊 —— 用户看到"封面特别大"，
        而我改代码改得没错，是配置没跟上。

        只动**确实是上一版默认值**的情况：用户手动调过的尺寸一律保留。
        """
        rev = self._disk_style_rev
        if rev >= STYLE_SIZE_REV:
            return

        w = self._data.setdefault("window", {})
        style = str(w.get("style", "card"))
        cur_w = w.get("width")
        cur_h = w.get("height")
        scale = float(w.get("scale", 1.0) or 1.0)
        prev_list = STYLE_SIZE_PREV.get(style, [])

        # 判断"当前尺寸是不是上一版默认值（含任意缩放）"。
        #
        # 早先只枚举几个固定缩放系数（1.0/1.25/1.5/2.0/0.75/0.5）去比对
        # 精确值，结果用户在设置面板里把缩放拉到 79% 时，尺寸变成
        # 269x43（=340x49 × 0.79），**匹配不上任何一个候选**，
        # 于是被当成"用户自定义"而跳过迁移，新设计永远看不到。
        #
        # 改成按**比例**判断：只要当前尺寸与某个旧基准的宽、高
        # 都吻合（误差 ≤3%），就认为它只是"旧默认值 + 缩放"。
        def looks_like_default() -> bool:
            if not cur_w or not cur_h:
                return False
            for bw, bh in prev_list:
                if bw <= 0 or bh <= 0:
                    continue
                if (abs(cur_w / bw - cur_h / bh) <= 0.03
                        and abs(cur_w / bw - scale) <= 0.12):
                    return True
            return False

        fresh = DEFAULTS["window"]
        new_w = int(round((STYLE_BASE.get(style) or (fresh["width"],
                                                     fresh["height"]))[0]
                          * scale))
        new_h = int(round((STYLE_BASE.get(style) or (fresh["width"],
                                                     fresh["height"]))[1]
                          * scale))

        if looks_like_default():
            w["width"], w["height"] = new_w, new_h
            import logging
            logging.getLogger(__name__).info(
                "样式尺寸迁移（%s）：%sx%s -> %sx%s",
                style, cur_w, cur_h, new_w, new_h)
        else:
            # 用户自己调过，不动它
            import logging
            logging.getLogger(__name__).info(
                "样式尺寸保留（%s）：%sx%s 看起来是自定义尺寸",
                style, cur_w, cur_h)
        self._data["style_size_rev"] = STYLE_SIZE_REV
        self._disk_style_rev = STYLE_SIZE_REV

    def _migrate_cover_margin(self) -> None:
        """把旧基准高度 76 的窗口改成 82，让封面三边等宽。

        只动"看起来还是旧默认值"的情况：
          * 高清屏上缩放常是 1.25，76 × 1.25 = 95，所以 95 也算旧默认
          * 用户手动调过的其它高度一律保留
        """
        rev = self._disk_cover_rev
        if rev >= COVER_MARGIN_REV:
            return

        w = self._data.setdefault("window", {})
        old_h = w.get("height")
        # 76 是旧基准；95 = 76×1.25；38 = 76×0.5
        if old_h in (76, 95, 38):
            new_h = int(round(old_h / 76 * DEFAULTS["window"]["height"]))
            w["height"] = new_h
            self._data["cover_margin_rev"] = COVER_MARGIN_REV
            self._disk_cover_rev = COVER_MARGIN_REV
            try:
                import logging
                logging.getLogger(__name__).info(
                    "封面边距迁移：窗口高度 %s -> %s（让封面三边等宽）",
                    old_h, new_h)
            except Exception:
                pass
        else:
            # 用户自己调过高度，不动它，但记下版本免得每次启动都检查
            self._data["cover_margin_rev"] = COVER_MARGIN_REV
            self._disk_cover_rev = COVER_MARGIN_REV

    def _migrate(self) -> None:
        """把旧版本的配置迁移到当前布局。

        布局版本变了就丢弃窗口尺寸/位置（否则旧高度会让新布局显示不全），
        但保留用户自定义的外观类设置，例如颜色、背景、字体。
        """
        rev = self._disk_rev
        if rev >= LAYOUT_REV:
            return

        w = self._data.setdefault("window", {})
        old_h = w.get("height")
        old_w = w.get("width")
        old_xy = (w.get("x"), w.get("y"))

        # 只在「看起来还是旧默认值」时才重置尺寸，
        # 这样用户如果手动调过宽高就不会被我们覆盖掉。
        if old_h in (None, 104, 156, 90):
            w["height"] = DEFAULTS["window"]["height"]
        if old_w in (None, 340):
            w["width"] = DEFAULTS["window"]["width"]
        w["x"] = -1
        w["y"] = -1

        self._data["layout_rev"] = LAYOUT_REV
        self._disk_rev = LAYOUT_REV
        _log_migration(rev, LAYOUT_REV, old_w, old_h, old_xy,
                       w.get("width"), w.get("height"), (w.get("x"), w.get("y")))

    def _migrate_lyric_offset(self) -> None:
        """丢弃旧版本语义的「歌词延后」值。

        旧版本的说明写的是"正数=歌词提前"，但实现算出来是延后；而且旧代码
        只在 LRC 自带 offset 标签时才应用它，等于长期没生效。现在它接进了
        位置计算、语义统一为「正数=延后」，继续沿用旧值会突然产生
        半秒级偏移，所以用独立版本号把它重置为新默认值。
        """
        if self._disk_offset_rev >= LYRIC_OFFSET_REV:
            return
        b = self._data.setdefault("behavior", {})
        old = b.get("lyric_offset_ms", 0)
        new = DEFAULTS["behavior"]["lyric_offset_ms"]
        b["lyric_offset_ms"] = new
        self._data["lyric_offset_rev"] = LYRIC_OFFSET_REV
        self._disk_offset_rev = LYRIC_OFFSET_REV
        if old != new:
            try:
                import logging
                logging.getLogger(__name__).info(
                    "已重置「歌词延后」：旧值 %sms 语义有歧义（说明与实现相反），"
                    "改为默认 %sms。想微调请在设置里改。", old, new)
            except Exception:
                pass

    def _migrate_pause_timing(self) -> None:
        """清掉旧配置里残留的暂停识别时序键。

        这些键已经不再是配置项（改成了 sync_engine 里的内置常量）。
        必须删掉，否则它们会继续覆盖代码里的新值 ——
        用户会遇到"明明更新了版本，暂停还是十秒才反应过来"，
        而实际上是磁盘上的旧阈值 1200ms 把修复吃掉了。
        """
        if self._disk_pause_rev >= PAUSE_TIMING_REV:
            return
        b = self._data.setdefault("behavior", {})
        removed = {}
        for k in ("pause_confirm_ms", "pause_confirm_track_ms",
                  "state_poll_interval_ms"):
            if k in b:
                removed[k] = b.pop(k)
        b["pause_timing_rev"] = PAUSE_TIMING_REV
        self._data["pause_timing_rev"] = PAUSE_TIMING_REV
        self._disk_pause_rev = PAUSE_TIMING_REV
        if removed:
            try:
                import logging
                logging.getLogger(__name__).info(
                    "已清除过时的暂停识别阈值 %s，改用内置时序（暂停响应 0.4 秒内）",
                    removed)
            except Exception:
                pass

    def _migrate_clock_fade(self) -> None:
        """把「时间过渡时长」从旧的固定值 420ms 改成 0（= 跟形变取齐）。

        用户反馈："暂停动画后到时间之间有一段时间是全黑的，没有无缝衔接"。
        原因就是 420ms 比形变（260ms）长、且时间轴晚启动，中间空一段。
        现在 0 表示"跟随 `blank_width_anim_ms`"，两者同时收尾。

        只在值**正好等于旧默认 420** 时才改 —— 用户自己调过就保留。
        """
        if self._disk_clock_fade_rev >= CLOCK_FADE_REV:
            return
        w = self._data.setdefault("window", {})
        old = w.get("blank_clock_fade_ms", None)
        new = DEFAULTS["window"]["blank_clock_fade_ms"]
        if old in (None, 420):
            w["blank_clock_fade_ms"] = new
            changed = old not in (None, new)
        else:
            changed = False          # 用户自己调过，保留
        self._data["clock_fade_rev"] = CLOCK_FADE_REV
        self._disk_clock_fade_rev = CLOCK_FADE_REV
        if changed:
            try:
                import logging
                logging.getLogger(__name__).info(
                    "「时间过渡时长」已从 %sms 改为跟随形变（0）", old)
            except Exception:
                pass

    def _migrate_pause_fade(self) -> None:
        """把「暂停渐弱时长」从旧的默认值 1000ms 提到新默认 1300ms。

        为什么需要单独迁移：
            这个值是**默认值**变了（500 -> 1000 -> 1300），而配置一旦存到
            磁盘就固定下来 —— 光改 DEFAULTS 对已装好的用户**完全无效**
            （实测：两处配置都还存着 1000，所以用户看到的仍是 1 秒）。

        只在这个值**正好等于旧默认**时才改：用户如果自己拖过滑杆，
        说明他有明确偏好，不能覆盖。
        """
        if self._disk_fade_rev >= PAUSE_FADE_REV:
            return
        w = self._data.setdefault("window", {})
        old = w.get("pause_fade_ms", None)
        new = DEFAULTS["window"]["pause_fade_ms"]
        if old in (None, 500, 1000):
            w["pause_fade_ms"] = new
            changed = old != new
        else:
            changed = False          # 用户自己调过，保留
        self._data["pause_fade_rev"] = PAUSE_FADE_REV
        self._disk_fade_rev = PAUSE_FADE_REV
        if changed:
            try:
                import logging
                logging.getLogger(__name__).info(
                    "「暂停渐弱时长」已从 %sms 更新为默认 %sms"
                    "（用户若自己调过则不会被动）", old, new)
            except Exception:
                pass

    def save(self) -> bool:
        """Persist the current configuration and report whether it reached disk."""
        with _save_lock:
            return self._save()

    def _save(self) -> bool:
        if self._read_failed:
            if self._unread_snapshot == self._data:
                return False
            recovered = Config(_persist_migrations=False)
            if recovered._read_failed:
                return False
            _apply_edits(self._unread_snapshot, self._data, recovered._data)
            if not recovered.save():
                return False
            self._data.clear()
            self._data.update(recovered._data)
            self._disk_snapshot = recovered._disk_snapshot
            self._read_failed = False
            self._unread_snapshot = None
            return True
        try:
            p = config_path()

            old = _read_profile(p)
            desired = self._data
            if old and self._disk_snapshot is not None and old != self._disk_snapshot:
                # An editor or another instance saved since our last read.
                # Keep its unrelated edits. Local edits win on the same key.
                merged = deepcopy(old)
                _apply_edits(self._disk_snapshot, self._data, merged)
                candidate = copy(self)
                candidate._load_values(merged)
                desired = candidate._data
            if old != desired:
                ordered = _reorder_like(desired, old) if old else desired
                payload = json.dumps(ordered, ensure_ascii=False, indent=2)
                fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".cfg", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as f:
                        f.write(payload)
                    os.replace(tmp, p)
                finally:
                    if os.path.exists(tmp):
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
            if desired is not self._data:
                self._data.clear()
                self._data.update(desired)
            if self._disk_snapshot != desired:
                self._disk_snapshot = deepcopy(desired)
            return True
        except (OSError, TypeError, ValueError) as exc:
            log.warning("无法保存设置：%s", exc)
            return False

    # ---- 访问 ----
    def get(self, path: str, default: Any = None) -> Any:
        cur: Any = self._data
        for part in path.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    def set(self, path: str, value: Any, save: bool = True) -> None:
        parts = path.split(".")
        if path in ("window.liquid_glass_enabled", "window.liquid_glass_realtime"):
            value = value is True
        elif path in ("window.liquid_glass_strength", "window.liquid_glass_blur",
                      "window.liquid_glass_tint", "window.liquid_glass_opacity"):
            default = DEFAULTS["window"][parts[-1]]
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError):
                value = default
            limit = 0.5 if path == "window.liquid_glass_tint" else 1.0
            value = max(0.0, min(limit, value)) if math.isfinite(value) else default
        cur = self._data
        for part in parts[:-1]:
            if not isinstance(cur.get(part), dict):
                cur[part] = {}
            cur = cur[part]
        cur[parts[-1]] = value
        if save:
            self.save()

    def as_dict(self) -> dict[str, Any]:
        return self._data

    def reset_window(self) -> None:
        self.set("window.x", -1, save=False)
        self.set("window.y", -1)

    def drop_junk_keys(self) -> list[str]:
        """删掉形如 `per_style:xxx` 的脏键（早期版本误写进配置的）。

        这些键不是合法配置项：它们本该被展开成 `window.<形态>_xxx`。
        留着不影响运行，但会污染配置、也让"配置项核对"没法做干净。
        返回被删掉的键名列表。
        """
        def clean(d: dict, prefix: str = "") -> list[str]:
            gone = []
            for k in list(d.keys()):
                if ":" in str(k):
                    d.pop(k, None)
                    gone.append(prefix + str(k))
                elif isinstance(d.get(k), dict):
                    gone += clean(d[k], prefix + str(k) + ".")
            return gone

        gone = clean(self._data)
        if gone:
            self.save()
        return gone


CONFIG = Config()
