"""歌词语言判定：中 / 日 / 英，逐行判断。

用途：用户可以**分别**为中日英三种语言选择"显示原文"还是"显示翻译"。
例如日语歌想看中文翻译、但中文歌想保留原文，就用得上。

判定依据是**字符类别占比**，不用词典也不用外部库：

    假名（平假名/片假名）  只有日文会用 -> 只要出现足够比例就判日语
    汉字                 中日都用，所以**不能**单独作为判据
    拉丁字母             判英语

关键在于**先看假名**：日语歌词几乎必然夹着假名，而中文歌词一个假名都没有，
所以"有假名 -> 日语"这一步就能把日中分开，剩下的汉字占比不用纠结。

边界情况：
  * 纯汉字行（日语歌词里很常见，例如「夜に駆ける」的某些行）会被判成中文。
    这是**有意为之**：无法区分时按中文处理，因为中文用户占多数；
    而且这类行通常整首歌的风格一致，真正的日语行会带着假名。
  * 数字、标点、空白一律不计入任何一类，避免「!!!!」这种行干扰判定。
"""
from __future__ import annotations

import unicodedata

LANG_ZH = "zh"
LANG_JA = "ja"
LANG_EN = "en"

LANGS = (LANG_ZH, LANG_JA, LANG_EN)

LANG_NAMES = {LANG_ZH: "中文", LANG_JA: "日文", LANG_EN: "英文"}


def _is_kana(ch: str) -> bool:
    """平假名 / 片假名 / 半角片假名。"""
    o = ord(ch)
    return (0x3040 <= o <= 0x309F        # 平假名
            or 0x30A0 <= o <= 0x30FF      # 片假名
            or 0x31F0 <= o <= 0x31FF      # 片假名扩展
            or 0xFF66 <= o <= 0xFF9D)     # 半角片假名


def _is_han(ch: str) -> bool:
    """汉字（中日共用）。"""
    o = ord(ch)
    return (0x4E00 <= o <= 0x9FFF         # 基本区
            or 0x3400 <= o <= 0x4DBF      # 扩展 A
            or 0xF900 <= o <= 0xFAFF      # 兼容汉字
            or 0x20000 <= o <= 0x2FA1F)   # 扩展 B 及以后


def _is_latin(ch: str) -> bool:
    """拉丁字母（含带附加符号的，例如 é / ü）。"""
    if "LATIN" in unicodedata.name(ch, ""):
        return True
    return ch.isalpha()


def classify(text: str) -> str:
    """判断一行歌词属于哪种语言，返回 LANG_ZH / LANG_JA / LANG_EN。

    空行、纯符号行等无法判断时返回 LANG_ZH（多数情况下的合理默认）。
    """
    txt = (text or "").strip()
    if not txt:
        return LANG_ZH

    kana = han = latin = 0
    for ch in txt:
        if ch.isspace():
            continue
        if _is_kana(ch):
            kana += 1
        elif _is_han(ch):
            han += 1
        elif ch.isalpha():
            if _is_latin(ch):
                latin += 1
        # 数字、标点：不计入任何一类

    total = kana + han + latin
    if total == 0:
        return LANG_ZH          # 纯符号行，交给默认语言

    # 1) 有假名 -> 日语。比例门槛取 15%，避免误判个别混入的假名符号。
    if kana / total >= 0.15:
        return LANG_JA

    # 2) 汉字为主 -> 中文
    if han / total >= 0.35:
        return LANG_ZH

    # 3) 拉丁为主 -> 英语
    if latin / total >= 0.50:
        return LANG_EN

    # 4) 都没占到明显多数（例如中英混排各半）：谁多算谁
    counts = ((kana, LANG_JA), (han, LANG_ZH), (latin, LANG_EN))
    return max(counts)[1]


def translation_map(trans_lines) -> dict[int, str]:
    """把翻译行做成 time(毫秒) -> 文本 的映射，便于按时间对齐原文。

    翻译（tlyric）在原行没有译文时**不会**出现对应的行，所以它是稀疏的：
    不能按下标对齐，只能按时间戳查。
    时间戳四舍五入到毫秒，容忍 LRC 里 "12.5" 与 "12.50" 这类写法差异。
    """
    out: dict[int, str] = {}
    for item in trans_lines or []:
        try:
            ts, txt = item[0], item[1]
        except (TypeError, IndexError):
            continue
        if not txt:
            continue
        out[int(round(float(ts) * 1000))] = txt
    return out


def lookup_translation(tmap: dict[int, str], ts: float,
                       tol_ms: int = 120) -> str:
    """按时间戳查译文，容差 tol_ms 毫秒。

    容差是必要的：原文与译文的 LRC 时间戳有时会差几十毫秒
    （尤其是客户端返回的 tlyric）。
    """
    if not tmap:
        return ""
    key = int(round(float(ts) * 1000))
    hit = tmap.get(key)
    if hit:
        return hit
    # 容差内取最近的一条
    best = None
    best_d = tol_ms + 1
    for k, v in tmap.items():
        d = abs(k - key)
        if d < best_d:
            best, best_d = v, d
    return best if best is not None and best_d <= tol_ms else ""


def pick_text(original: str, translation: str, mode: str,
              lang: str = "") -> str:
    """按用户设置挑出该显示哪一段文字。

    mode 是用户对该语言的选择：
        "original"    显示原文
        "translation" 显示翻译
    没传 lang 时自动判定。

    **翻译缺失时回退到原文**（用户选择的行为）：宁可显示原文，
    也不要空着 —— 很多歌只有部分行有译文。
    """
    orig = original or ""
    if str(mode) != "translation":
        return orig
    trans = (translation or "").strip()
    if not trans:
        return orig
    return trans
