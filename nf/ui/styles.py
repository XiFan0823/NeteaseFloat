"""形态定义。

删减说明（本版相对完整版的改动）
================================

用户要求删掉"经典卡片"形态，只留**灵动岛**。所以这里：

  · `STYLES` 里**不再有 card** —— 设置界面、日志、诊断都从这一份读，
    删掉它等于全局删掉"卡片"这个概念
  · `overlay_style()` 固定返回 `"island"`（不再是"读配置"）
  · `style_enabled()` 固定返回 True（灵动岛没有开关，它就是这个程序）

**保留**的部分（不要动）
========================

`style_text_cfg()` 的三层回落逻辑**原样保留**：

    window.island_<key>  →  window.<key>  →  内置默认

为什么留着：用户现有配置里存的是 `window.island_title_size=18` 这类
**分形态键**，而 `window.show_text` 这类共享键也在用。删掉回落会让
升级后字号读成 None、文字直接消失（完整版早期踩过这个坑）。
所以「只留一个形态」不等于「可以删掉取值回落」—— 回落是**数据兼容层**，
和 UI 上的形态选择器是两件事。
"""
from __future__ import annotations

from ..config import CONFIG

# 形态标识 -> 界面显示名。
#
# 只剩灵动岛。历史上 `card` 是"经典卡片"，按用户要求已删。
# 保留成元组形式（而不是散落的常量），是为了让所有"遍历形态"的地方
# 继续只需要改这一处。
STYLES: tuple[tuple[str, str], ...] = (
    ("island", "灵动岛"),
)

STYLE_LABELS = dict(STYLES)
STYLE_KEYS = tuple(k for k, _n in STYLES)


def style_enabled(style: str) -> bool:
    """该形态是否启用。

    只剩灵动岛，且它是这个程序的**唯一主窗口** —— 所以恒为 True。
    不再读 `window.island_enabled`：那个键是"两个形态并存"时代的产物，
    留着会让用户误以为能关掉整个悬浮窗（关掉就什么都不剩了）。
    要隐藏窗口用右键菜单或"全屏时隐藏"。
    """
    return style == "island"


def active_styles() -> list[str]:
    """当前应该显示哪些形态。删减后恒为 `["island"]`。"""
    return [s for s in STYLE_KEYS if style_enabled(s)]


def style_text_cfg(style: str) -> dict:
    """取该形态要用的"文字 / 歌词"配置。

    返回的键与共享配置同名（`show_text`、`title_size`、`lyric_size`、
    `lyric_zh_mode` …），所以绘制代码拿到之后不用关心它来自哪里。

    **回落规则**：`window.<style>_<key>` 为 None 时用 `window.<key>`，
    再没有就用内置默认。`None`（而不是 0/空串）专门表示
    "这个形态没单独设过"，这样"把字号设成 0"这种真实取值不会被误判。
    """
    out: dict = {}
    for key, shared_default in (
        ("show_text", True),
        ("title_size", None),
        ("lyric_size", None),
        ("lyric_zh_mode", "original"),
        ("lyric_ja_mode", "original"),
        ("lyric_en_mode", "original"),
    ):
        own = CONFIG.get(f"window.{style}_{key}", None)
        if own is None:
            out[key] = CONFIG.get(f"window.{key}", shared_default)
        else:
            out[key] = own
    return out


def set_style_text_cfg(style: str, key: str, value) -> None:
    """写该形态自己的"文字 / 歌词"配置（不落盘，由调用方统一 save）。"""
    CONFIG.set(f"window.{style}_{key}", value, save=False)


def overlay_style(win) -> str:
    """取某个 overlay 实例该用的形态 —— 固定 `"island"`。

    完整版这里读 `win._own_style` / `window.style`，因为两个形态可能
    各开一个窗口。删减后只有一个形态，所以直接返回常量：
    少一处"读到意外值"的可能（比如用户旧配置里 `style='card'`）。
    """
    return "island"


def overlay_text_cfg(win) -> dict:
    """取某个 overlay 实例要用的"文字 / 歌词"配置。"""
    return style_text_cfg(overlay_style(win))
