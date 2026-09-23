# -*- coding: utf-8 -*-
"""卡片渲染：把播报数据画成 PNG 图片（事件用卡片，日常用文字）。

没有 PIL 或找不到中文字体时，render_card 返回 None，
调用方自动退回纯文本播报 —— 渲染永远不是硬依赖。
"""

from __future__ import annotations

import io
import os

try:
    from PIL import Image, ImageDraw, ImageFont
    _PIL_OK = True
except Exception:      # pragma: no cover - 环境缺 PIL 时静默降级
    _PIL_OK = False

from .broadcast import fmt_duration

# ── 配色（深色，与本地 GUI 同一套语言）──
BG = (22, 22, 30)
CARD = (30, 30, 42)
BORDER = (48, 48, 66)
TEXT = (228, 228, 236)
MUTED = (140, 140, 158)
ACCENT = (122, 162, 247)
GREEN = (158, 206, 106)
ORANGE = (255, 158, 100)

# 候选字体：插件自带 → 复用现有插件的字体包 → 系统字体
FONT_CANDIDATES = [
    "assets/fonts/MiSans-Regular.ttf",
    "assets/fonts/MiSans-Bold.ttf",
    "data/steam_status_monitor/fonts/MiSans-Regular.ttf",
    "data/steam_status_monitor/fonts/NotoSansHans-Regular.otf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
]

_font_cache = {}
_resolved = {"regular": None, "bold": None, "done": False}


def _pick(explicit: str = "") -> str | None:
    """定位一个可用中文字体，结果缓存"""
    if _resolved["done"] and not explicit:
        return _resolved["regular"]
    cands = ([explicit] if explicit else []) + FONT_CANDIDATES
    for path in cands:
        if path and os.path.exists(path):
            _resolved["regular"] = path
            bold_guess = (path.replace("Regular", "Bold")
                              .replace("regular", "bold")
                              .replace("Light", "Bold"))
            _resolved["bold"] = bold_guess if os.path.exists(bold_guess) else path
            _resolved["done"] = True
            return path
    _resolved["done"] = True
    return None


def _font(size: int, bold: bool = False, explicit: str = ""):
    if not _PIL_OK:
        return None
    path = _pick(explicit)
    if not path:
        return None
    if bold and _resolved.get("bold"):
        path = _resolved["bold"]
    key = (path, size)
    if key not in _font_cache:
        try:
            _font_cache[key] = ImageFont.truetype(path, size)
        except Exception:
            return None
    return _font_cache[key]


def available(font_path: str = "") -> bool:
    """能否渲染卡片（PIL + 中文字体都在）"""
    return bool(_PIL_OK and _pick(font_path))


# ══════════════════════════ 绘制基元 ══════════════════════════

def _round_rect(d, box, radius, fill=None, outline=None, width=1):
    try:
        d.rounded_rectangle(box, radius=radius, fill=fill,
                            outline=outline, width=width)
    except Exception:
        d.rectangle(box, fill=fill, outline=outline, width=width)


def _text(d, xy, s, font, fill):
    d.text(xy, str(s), font=font, fill=fill)


def _text_w(d, s, font) -> int:
    try:
        return int(d.textlength(str(s), font=font))
    except Exception:
        return len(str(s)) * 10


def _canvas(w: int, h: int):
    img = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(img)
    _round_rect(d, (0, 0, w - 1, h - 1), 18, fill=CARD, outline=BORDER, width=1)
    d.rectangle((0, 0, w - 1, 4), fill=ACCENT)
    return img, d


def _png(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _bar(d, x, y, w, h, ratio, color=ACCENT, bg=(48, 48, 66)):
    ratio = max(0.0, min(1.0, float(ratio or 0)))
    _round_rect(d, (x, y, x + w, y + h), h // 2, fill=bg)
    if ratio > 0:
        _round_rect(d, (x, y, x + int(w * ratio), y + h), h // 2, fill=color)


# ══════════════════════════ 三种卡片 ══════════════════════════

def _card_status(data: dict, font_path: str = "") -> bytes | None:
    name = str(data.get("nickname") or "主人")
    label = str(data.get("label") or data.get("activity") or "未知")
    duration = float(data.get("duration") or 0)
    focus = data.get("focus_today") or {}
    total = sum(float(v) for v in focus.values())

    W, H = 760, 300
    img, d = _canvas(W, H)
    f_small = _font(20, False, font_path)
    f_title = _font(46, True, font_path)
    f_body = _font(24, False, font_path)
    if not (f_small and f_title and f_body):
        return None

    _text(d, (36, 40), "正在做什么", f_small, MUTED)
    _text(d, (36, 74), "%s · %s" % (name, label), f_title, TEXT)

    # 已持续时间
    _text(d, (36, 156), "已持续", f_small, MUTED)
    _text(d, (36, 184), fmt_duration(duration), f_body, ACCENT)

    # 今日专注
    _text(d, (300, 156), "今日专注", f_small, MUTED)
    _text(d, (300, 184), fmt_duration(total), f_body, GREEN)

    # 番茄钟状态
    pomo = data.get("pomodoro") or {}
    if str(pomo.get("state")) == "running":
        _text(d, (560, 156), "番茄钟", f_small, MUTED)
        _text(d, (560, 184), "还剩 %s" % fmt_duration(pomo.get("remaining")), f_body, ORANGE)
        _bar(d, 36, 246, W - 72, 10, pomo.get("progress") or 0, ORANGE)
    else:
        # 没有番茄钟时，进度条表示「当前活动占今日专注的比例」——
        # 之前用 duration/(duration+3600) 是个没有语义的假进度。
        cur_secs = float(focus.get(str(data.get("activity"))) or 0)
        _bar(d, 36, 246, W - 72, 10, (cur_secs / total) if total else 0.0, ACCENT)
    return _png(img)


def _card_pomodoro(data: dict, font_path: str = "") -> bytes | None:
    name = str(data.get("nickname") or "主人")
    phase = str(data.get("phase") or "start")
    minutes = data.get("minutes") or 25
    pomo = data.get("pomodoro") or {}

    W, H = 760, 300
    img, d = _canvas(W, H)
    f_small = _font(20, False, font_path)
    f_title = _font(44, True, font_path)
    f_body = _font(26, False, font_path)
    if not (f_small and f_title and f_body):
        return None

    if phase == "done":
        head, sub, color = "专注完成", "休息一下吧，站起来动一动", GREEN
        ratio = 1.0
    else:
        head, sub, color = "开始专注", "%s 分钟不看手机" % minutes, ACCENT
        ratio = float(pomo.get("progress") or 0.0)

    _text(d, (36, 40), "番茄钟", f_small, MUTED)
    _text(d, (36, 74), "%s · %s" % (name, head), f_title, TEXT)
    _text(d, (36, 150), sub, f_body, color)

    _text(d, (36, 200), "本轮 %s 分钟" % minutes, f_small, MUTED)
    if str(pomo.get("state")) == "running" and pomo.get("remaining"):
        _text(d, (330, 200), "还剩 %s" % fmt_duration(pomo.get("remaining")), f_small, ORANGE)
    _bar(d, 36, 246, W - 72, 10, ratio, color)
    return _png(img)


def _card_daily(data: dict, font_path: str = "") -> bytes | None:
    focus = data.get("focus") or {}
    apps = data.get("apps") or []
    total = float(data.get("total") or 0)
    date = str(data.get("date") or "")
    name = str(data.get("nickname") or "")

    W, H = 760, 380
    img, d = _canvas(W, H)
    f_small = _font(20, False, font_path)
    f_title = _font(40, True, font_path)
    f_body = _font(22, False, font_path)
    if not (f_small and f_title and f_body):
        return None

    _text(d, (36, 34), ("%s 的今日战报" % name) if name else "今日战报", f_small, MUTED)
    _text(d, (36, 62), date, f_title, TEXT)
    _text(d, (36, 120), "专注时长", f_small, MUTED)
    _text(d, (150, 114), fmt_duration(total), f_body, GREEN)

    # 分类条形图（Top 4）
    ranked = sorted(focus.items(), key=lambda kv: -float(kv[1] or 0))[:4]
    top = max([float(v) for _, v in ranked] + [1.0])
    y = 168
    for cat, secs in ranked:
        _text(d, (36, y), str(cat)[:12], f_small, TEXT)
        _bar(d, 210, y + 4, 400, 12, float(secs) / top)
        _text(d, (626, y), fmt_duration(secs), f_small, MUTED)
        y += 34

    if apps:
        line = " · ".join("%s %s" % (str(a[0]).replace(".exe", ""), fmt_duration(a[1]))
                          for a in apps[:3])
        _text(d, (36, H - 52), line, f_small, MUTED)
    return _png(img)


_RENDERERS = {
    "status": _card_status,
    "pomodoro": _card_pomodoro,
    "daily": _card_daily,
}


def render_card(kind: str, data: dict, font_path: str = "") -> bytes | None:
    """按卡片类型渲染 PNG；不可用时返回 None（调用方退回文字）"""
    fn = _RENDERERS.get(str(kind))
    if not fn or not _PIL_OK:
        return None
    try:
        return fn(data or {}, font_path)
    except Exception:
        return None
