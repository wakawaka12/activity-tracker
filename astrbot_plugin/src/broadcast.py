# -*- coding: utf-8 -*-
"""播报状态机。

把「状态快照 + 统计 + 增量事件」按节流规则转成待播报消息。

刻意做成纯逻辑、不依赖 astrbot / 网络，方便单独单测：

    engine = BroadcastEngine(config, state)
    msgs = engine.evaluate(snap, stats, events, now=time.time())
    # msgs: [{"kind": ..., "text": ..., "card": None|"status"|"pomodoro"|"daily",
    #         "data": {...}}]
    engine.state  # 交回调用方持久化

节流规则（来自设计稿）：

    状态变化   持续 ≥5min 且 间隔 ≥10min 且 类别白名单 且 <6 条/小时
    离开       离开 ≥15min 才播
    长时间工作 连续 ≥3h，间隔 ≥1h
    切窗口频繁 10min 内 ≥20 次，间隔 ≥30min
    专注开始/完成、每日战报  立即播
"""

from __future__ import annotations

import time
from datetime import datetime

# ── 节流默认值（可被插件配置覆盖）──
DEFAULTS = {
    "status_min_duration": 300.0,    # 状态持续多久才算"稳定"，可播
    "status_min_interval": 600.0,    # 两条状态播报最小间隔
    "status_max_per_hour": 6,        # 状态播报每小时上限
    "afk_min_seconds": 900.0,        # 离开多久才值得播
    "long_work_seconds": 3 * 3600.0,  # 连续工作多久触发关怀
    "long_work_interval": 3600.0,    # 关怀播报最小间隔
    "rapid_window": 600,             # 切窗口统计窗口（秒），与 /stats 一致
    "rapid_count": 20,               # 窗口内切换次数阈值
    "rapid_interval": 1800.0,        # 吐槽最小间隔
    "daily_hour": 22,                # 每日战报时间
    "daily_minute": 0,
    "allowed_categories": "",        # 逗号分隔白名单，空=全部允许
    "nickname": "主人",
}


# 本地 ActivityTracker 的分类 → 中文（与 activity_tracker_gui.py 的 DEFAULT_RULES 对齐）
CATEGORY_LABELS = {
    "coding": "写代码",
    "browsing": "浏览网页",
    "gaming": "玩游戏",
    "music": "听音乐",
    "chatting": "聊天",
    "writing": "写文档",
    "ai": "用 AI",
    "system": "系统操作",
    "media": "看视频",
    "afk": "离开",
    "other": "其他",
}


def fmt_duration(sec) -> str:
    """秒 → 「1 小时 12 分」这种口语化时长"""
    sec = int(max(0, float(sec or 0)))
    h, m = divmod(sec // 60, 60)
    if h:
        return ("%d 小时 %d 分" % (h, m)) if m else ("%d 小时" % h)
    if m:
        return "%d 分钟" % m
    return "%d 秒" % sec


def _hm(ts) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


def _cfg(config, key):
    val = (config or {}).get(key)
    if val is None or val == "":
        return DEFAULTS[key]
    try:
        base = DEFAULTS[key]
        return type(base)(val) if not isinstance(base, str) else str(val)
    except (TypeError, ValueError):
        return DEFAULTS[key]


class BroadcastEngine:
    """无状态依赖的播报决策器（状态由外部持久化）"""

    def __init__(self, config: dict | None = None, state: dict | None = None):
        self.cfg = config or {}
        self.state = dict(state or {})

    # ══════════════ 内部工具 ══════════════

    @property
    def name(self) -> str:
        return str(_cfg(self.cfg, "nickname") or "主人")

    def _allowed(self, activity: str) -> bool:
        raw = str(_cfg(self.cfg, "allowed_categories") or "").strip()
        if not raw:
            return True
        allow = {x.strip().lower() for x in raw.split(",") if x.strip()}
        return str(activity or "").lower() in allow

    def _hour_count(self, now: float) -> int:
        if self.state.get("status_hour_bucket") != int(now // 3600):
            return 0
        return int(self.state.get("status_hour_count") or 0)

    def _hour_inc(self, now: float) -> None:
        bucket = int(now // 3600)
        if self.state.get("status_hour_bucket") != bucket:
            self.state["status_hour_bucket"] = bucket
            self.state["status_hour_count"] = 0
        self.state["status_hour_count"] = int(self.state.get("status_hour_count") or 0) + 1

    def _cooldown_ok(self, key: str, now: float, interval: float) -> bool:
        return (now - float(self.state.get(key) or 0)) >= interval

    # ══════════════ 主入口 ══════════════

    def evaluate(self, snap: dict | None, stats: dict | None,
                 events: list | None = None, now: float | None = None,
                 deliver: bool = True) -> list:
        """算出这一轮该播什么。

        deliver=False 表示"当前没有订阅群、消息发不出去"：
        基线照常推进（避免重复检测），但**不消耗**「已播报」类标记
        （日报已发日期、状态播报间隔、关怀/吐槽冷却），
        这样等群订阅上以后不会白白错过当天的播报。
        """
        now = float(now if now is not None else time.time())
        snap = snap or {}
        stats = stats or {}
        events = events or []
        out = []

        cur = snap.get("current") or stats.get("current") or {}
        online = bool(stats.get("online", snap.get("online")))
        name = self.name
        first_run = not self.state.get("initialized")

        # 首轮只建基线：插件刚启动（或刚接上状态服务）时，
        # 累积型指标（连续工作时长、切窗口次数）都是"历史存量"，
        # 直接播会把几小时前的事当新闻推给群里。
        # 抑制窗口只覆盖启动后的头一分钟，之后照常播 ——
        # 注意不能去设冷却时间戳，那会把正常关怀一起压掉一整个冷却周期。
        if first_run:
            self.state["first_seen_at"] = now
        warming_up = (now - float(self.state.get("first_seen_at") or now)) < 60

        # ── 1. 离开 / 回来（事件驱动）──
        for e in events:
            kind = e.get("event")
            ts = float(e.get("ts") or now)
            if kind == "afk":
                self.state["afk_since"] = ts
                self.state["afk_announced"] = False
            elif kind == "back":
                since = self.state.get("afk_since")
                if since:
                    dur = max(0.0, ts - float(since))
                    if dur >= _cfg(self.cfg, "afk_min_seconds") or self.state.get("afk_announced"):
                        out.append(self._msg(
                            "back",
                            "%s 回来了（离开 %s）" % (name, fmt_duration(dur)),
                            now=now))
                self.state["afk_since"] = None
                self.state["afk_announced"] = False

        # 离开太久且一直没回来 → 补一条"离开了"
        since = self.state.get("afk_since")
        if since and not self.state.get("afk_announced"):
            if now - float(since) >= _cfg(self.cfg, "afk_min_seconds"):
                out.append(self._msg(
                    "afk", "%s 离开了（%s）" % (name, _hm(float(since))), now=now))
                if deliver:
                    self.state["afk_announced"] = True

        # ── 2. 番茄钟事件（立即播，走卡片）──
        for e in events:
            kind = e.get("event")
            if kind == "pomodoro_start":
                minutes = e.get("minutes") or 25
                out.append(self._msg(
                    "pomodoro_start",
                    "%s 开始专注 %s 分钟 🍅" % (name, minutes),
                    card="pomodoro", now=now,
                    data={"phase": "start", "minutes": minutes,
                          "pomodoro": cur.get("pomodoro") or {}}))
            elif kind == "pomodoro_done":
                minutes = e.get("minutes") or (cur.get("pomodoro") or {}).get("minutes") or 25
                out.append(self._msg(
                    "pomodoro_done",
                    "%s 完成了一轮 %s 分钟专注 🎉" % (name, minutes),
                    card="pomodoro", now=now,
                    data={"phase": "done", "minutes": minutes,
                          "pomodoro": cur.get("pomodoro") or {}}))

        # ── 3. 状态变化（节流最重）──
        activity = cur.get("activity")
        label = cur.get("label") or activity
        duration = float(cur.get("duration") or 0)
        if online and activity and str(activity) != "afk" and duration >= _cfg(self.cfg, "status_min_duration"):
            if activity != self.state.get("last_status_kind"):
                self.state["last_status_kind"] = activity
                if not first_run \
                        and self._allowed(activity) \
                        and self._cooldown_ok("last_status_at", now, _cfg(self.cfg, "status_min_interval")) \
                        and self._hour_count(now) < int(_cfg(self.cfg, "status_max_per_hour")):
                    out.append(self._msg(
                        "status_change",
                        "%s 开始%s了" % (name, label),
                        card="status", now=now,
                        data={"activity": activity, "label": label,
                              "duration": duration,
                              "pomodoro": cur.get("pomodoro") or {},
                              "focus_today": snap.get("today_focus") or stats.get("focus_today") or {}}))
                    if deliver:
                        self.state["last_status_at"] = now
                        self._hour_inc(now)
        self.state["initialized"] = True

        # ── 4. 长时间工作关怀 ──
        streak = float(stats.get("work_streak") or 0)
        if (not warming_up) and online and streak >= _cfg(self.cfg, "long_work_seconds") \
                and self._cooldown_ok("last_long_work_at", now, _cfg(self.cfg, "long_work_interval")):
            out.append(self._msg(
                "long_work",
                "%s 已经连续工作 %s 了，该起来走走了 ☕" % (name, fmt_duration(streak)),
                now=now))
            if deliver:
                self.state["last_long_work_at"] = now

        # ── 5. 切窗口频繁吐槽 ──
        switches = int(stats.get("switches") or 0)
        win_min = int(_cfg(self.cfg, "rapid_window") // 60) or 10
        if (not warming_up) and online and switches >= int(_cfg(self.cfg, "rapid_count")) \
                and self._cooldown_ok("last_rapid_at", now, _cfg(self.cfg, "rapid_interval")):
            out.append(self._msg(
                "rapid_switch",
                "%s 这 %d 分钟切了 %d 次窗口，看起来有点焦躁 👀" % (name, win_min, switches),
                now=now))
            if deliver:
                self.state["last_rapid_at"] = now

        # ── 6. 每日战报（当天没发过就补发）──
        dt = datetime.fromtimestamp(now)
        today_key = dt.strftime("%Y-%m-%d")
        target = dt.replace(hour=int(_cfg(self.cfg, "daily_hour")),
                            minute=int(_cfg(self.cfg, "daily_minute")),
                            second=0, microsecond=0)
        if self.state.get("last_daily_date") != today_key and dt >= target:
            focus = stats.get("focus_today") or snap.get("today_focus") or {}
            apps = stats.get("top_apps") or []
            total = sum(float(v) for v in focus.values())
            out.append(self._msg(
                "daily",
                self._daily_text(total, focus, apps),
                card="daily", now=now,
                data={"date": today_key, "total": total, "focus": focus,
                      "apps": apps, "afk_today": stats.get("afk_today") or 0}))
            if deliver:
                self.state["last_daily_date"] = today_key

        return out

    # ══════════════ 文案 ══════════════

    def _msg(self, kind, text, card=None, now=None, data=None) -> dict:
        return {"kind": kind, "text": text, "card": card,
                "data": data or {}, "ts": float(now or time.time())}

    def _daily_text(self, total, focus, apps) -> str:
        lines = ["📊 %s 的今日战报 · %s" % (self.name, datetime.now().strftime("%m月%d日")),
                 "专注时长 %s" % fmt_duration(total)]
        ranked = sorted(focus.items(), key=lambda kv: -float(kv[1] or 0))[:3]
        if ranked:
            lines.append("最投入：" + " · ".join(
                "%s %s" % (self._label_of(k), fmt_duration(v)) for k, v in ranked))
        if apps:
            lines.append("应用：" + " · ".join(
                "%s %s" % (self._short_exe(a[0]), fmt_duration(a[1])) for a in apps[:3]))
        return "\n".join(lines)

    def _label_of(self, activity) -> str:
        """分类英文名 → 中文（自定义映射优先，其次内置表，最后原样返回）"""
        custom = getattr(self, "category_labels", None) or {}
        return (custom.get(activity) or CATEGORY_LABELS.get(activity)
                or str(activity))

    @staticmethod
    def _short_exe(exe) -> str:
        exe = str(exe or "?")
        return exe[:-4] if exe.lower().endswith(".exe") else exe
