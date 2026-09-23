# -*- coding: utf-8 -*-
"""本地活动追踪播报插件（AstrBot）。

链路：

    本地 ActivityTracker.exe ──HTTP 上报──> state_server ──HTTP 查询──> 本插件 ──> QQ 群

设计原则：
  * 播报决策（节流/文案）全在 src/broadcast.py，纯逻辑可单测；
  * 渲染失败/没字体/没 PIL 一律退回纯文本，不影响播报；
  * 状态服务不可达时只记日志，不抛异常打断轮询。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from datetime import datetime

from astrbot.api.event import filter, AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

from .src.broadcast import CATEGORY_LABELS, BroadcastEngine, fmt_duration
from .src.client import ActivityClient
from .src.render import available as card_available
from .src.render import render_card
from .src.store import PluginStore

try:
    from astrbot.api import logger
except Exception:  # pragma: no cover
    import logging
    logger = logging.getLogger("astrbot_plugin_activity_tracker")

_AT_RE = re.compile(r"\[CQ:at,qq=(\d+)\]|\[At:(\d+)\]|@.+?\((\d+)\)|@(\d+)")


def _now_hm(ts=None) -> str:
    return datetime.fromtimestamp(ts or time.time()).strftime("%H:%M")


def _clip(text, limit=40) -> str:
    """窗口标题可能很长，截断显示"""
    s = str(text or "").strip()
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _short_exe(exe) -> str:
    s = str(exe or "?")
    return s[:-4] if s.lower().endswith(".exe") else s


def _fresh(ts) -> str:
    """数据新鲜度文案（多久之前上报的）"""
    try:
        sec = max(0.0, time.time() - float(ts))
    except (TypeError, ValueError):
        return "?"
    return "刚刚更新" if sec < 5 else "%s前" % fmt_duration(sec)


def _alloc_minutes(ranked, total_sec):
    """按占比把总分钟数分给各分类，保证各项之和恰好等于总数（最大余数法）。

    逐项独立取整会让「明细之和 ≠ 活跃」——实测出现过「活跃 35 分钟」
    而明细加起来只有 33 分钟。这里先各自取整，再把剩下的分钟按小数部分
    从大到小补回去，因此每项误差 < 1 分钟且总和严格相等。
    """
    total_min = int(round(float(total_sec or 0) / 60.0))
    if total_min <= 0 or not ranked:
        return [(k, 0) for k, _ in ranked]
    sec_sum = sum(float(s or 0) for _, s in ranked) or 1.0
    raw = [float(s or 0) / sec_sum * total_min for _, s in ranked]
    base = [int(v) for v in raw]
    rest = total_min - sum(base)
    order = sorted(range(len(raw)), key=lambda i: -(raw[i] - base[i]))
    for i in order[:max(0, rest)]:
        base[i] += 1
    return [(ranked[i][0], base[i]) for i in range(len(ranked))]


class Main(Star):
    """插件入口：指令 + 后台轮询 + 播报"""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.context = context
        self.config = config or {}

        # ── 配置 ──
        self.server_url = str(self.config.get("server_url") or "").rstrip("/")
        self.server_token = str(self.config.get("server_token") or "")
        self.nickname = str(self.config.get("nickname") or "主人")
        self.enabled = bool(self.config.get("enabled", True))
        self.poll_interval = max(5, int(self.config.get("poll_interval", 20) or 20))
        self.card_enabled = bool(self.config.get("card_enabled", True))
        self.font_path = str(self.config.get("font_path") or "")
        self.owner_qq = str(self.config.get("owner_qq") or "").strip()
        self.interact_query = bool(self.config.get("interact_query", True))
        self.interact_cheer = bool(self.config.get("interact_cheer", True))
        self.interact_focus_reply = bool(self.config.get("interact_focus_reply", True))
        self.bc_status = bool(self.config.get("bc_status", True))
        self.bc_afk = bool(self.config.get("bc_afk", True))
        self.bc_pomodoro = bool(self.config.get("bc_pomodoro", True))
        self.bc_long_work = bool(self.config.get("bc_long_work", True))
        self.bc_rapid = bool(self.config.get("bc_rapid", True))
        self.bc_daily = bool(self.config.get("bc_daily", True))
        self.rapid_window = max(60, int(float(self.config.get("rapid_window_minutes", 10) or 10) * 60))

        # ── 数据目录 & 持久化 ──
        self.data_dir = os.path.join("data", "activity_tracker")
        self.card_dir = os.path.join(self.data_dir, "cards")
        for d in (self.data_dir, self.card_dir):
            try:
                os.makedirs(d, exist_ok=True)
            except Exception as e:
                logger.warning(f"[ActivityTracker] 创建目录失败 {d}: {e}")
        self.store = PluginStore(self.data_dir)

        # ── 客户端 + 播报状态机 ──
        self.client = ActivityClient(self.server_url, self.server_token)
        self.engine = BroadcastEngine(self._engine_config(),
                                      self.store.data.get("engine") or {})
        self.last_event_id = int(self.store.data.get("last_event_id") or 0)

        # ── 运行态 ──
        self._task = None
        self._last_snap = {}
        self._last_stats = {}
        self._last_ok = 0.0
        self._fail_count = 0
        self._last_error = ""

        if not self.server_url:
            logger.warning("[ActivityTracker] 未配置 server_url，播报轮询不会启动")
        elif not self.enabled:
            logger.info("[ActivityTracker] enabled=false，仅指令可用，不主动播报")
        else:
            self._task = asyncio.create_task(self._poll_loop())
            logger.info(f"[ActivityTracker] 播报轮询已启动 → {self.server_url} "
                        f"(间隔 {self.poll_interval}s，订阅群 {len(self.store.groups)} 个)")

    # ══════════════════ 配置 ══════════════════

    def _engine_config(self) -> dict:
        """WebUI 配置（分钟/小时）→ 状态机配置（秒）"""
        c = self.config

        def num(key, default):
            try:
                return float(c.get(key, default))
            except (TypeError, ValueError):
                return float(default)

        return {
            "nickname": self.nickname,
            "allowed_categories": str(c.get("allowed_categories") or ""),
            "status_min_duration": num("status_min_duration_minutes", 5) * 60,
            "status_min_interval": num("status_min_interval_minutes", 10) * 60,
            "status_max_per_hour": int(num("status_max_per_hour", 6)),
            "afk_min_seconds": num("afk_min_minutes", 15) * 60,
            "long_work_seconds": num("long_work_hours", 3) * 3600,
            "long_work_interval": num("long_work_interval_minutes", 60) * 60,
            "rapid_window": self.rapid_window,
            "rapid_count": int(num("rapid_count", 20)),
            "rapid_interval": num("rapid_interval_minutes", 30) * 60,
            "daily_hour": int(num("daily_hour", 22)),
            "daily_minute": int(num("daily_minute", 0)),
        }

    # ══════════════════ 后台轮询 ══════════════════

    async def _poll_loop(self):
        await asyncio.sleep(6)      # 等 AstrBot 起完
        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                logger.info("[ActivityTracker] 播报轮询已取消")
                raise
            except Exception as e:
                self._last_error = str(e)[:120]
                logger.error(f"[ActivityTracker] 轮询异常: {e}")
            await asyncio.sleep(self.poll_interval)

    async def _tick(self):
        snap, stats = await self._fetch()
        self._last_ok = time.time()
        self._last_snap, self._last_stats = snap, stats

        ev = await asyncio.to_thread(self.client.get_events, self.last_event_id)
        events = ev.get("events") or []
        self.last_event_id = int(ev.get("last_id") or self.last_event_id)
        self.store.data["last_event_id"] = self.last_event_id

        # 没有订阅群时消息发不出去：仍然推进基线，但不消耗「已播报」标记
        msgs = self.engine.evaluate(snap, stats, events, now=time.time(),
                                    deliver=bool(self.store.groups))
        self.store.set_engine_state(self.engine.state)   # 内部已 save

        for m in msgs:
            if not self._kind_enabled(m.get("kind")):
                continue
            await self._broadcast(m)

    def _kind_enabled(self, kind) -> bool:
        return {
            "status_change": self.bc_status,
            "afk": self.bc_afk,
            "back": self.bc_afk,
            "pomodoro_start": self.bc_pomodoro,
            "pomodoro_done": self.bc_pomodoro,
            "long_work": self.bc_long_work,
            "rapid_switch": self.bc_rapid,
            "daily": self.bc_daily,
        }.get(str(kind), True)

    async def _fetch(self):
        """并行拉快照 + 统计；失败时返回上次缓存（播报不中断）"""
        try:
            snap, stats = await asyncio.gather(
                asyncio.to_thread(self.client.get_state),
                asyncio.to_thread(self.client.get_stats, self.rapid_window),
            )
            self._fail_count = 0
            self._last_error = ""
            return snap or {}, stats or {}
        except Exception as e:
            self._fail_count += 1
            self._last_error = str(e)[:120]
            if self._fail_count in (1, 5) or self._fail_count % 50 == 0:
                logger.warning(f"[ActivityTracker] 状态服务不可达({self._fail_count}): {self._last_error}")
            return self._last_snap or {}, self._last_stats or {}

    # ══════════════════ 播报发送 ══════════════════

    async def _broadcast(self, msg: dict):
        groups = dict(self.store.groups)
        if not groups:
            return
        chain = []
        if msg.get("card") and self.card_enabled:
            path = await self._render_to_file(msg)
            if path:
                chain.append(Image.fromFileSystem(path))
        if not chain:
            chain.append(Plain(msg.get("text") or ""))
        for gid, umo in groups.items():
            try:
                await self.context.send_message(umo, MessageChain(chain))
            except Exception as e:
                logger.error(f"[ActivityTracker] 推送到群 {gid} 失败: {e}")

    async def _render_to_file(self, msg: dict) -> str | None:
        data = dict(msg.get("data") or {})
        data.setdefault("nickname", self.nickname)
        png = await asyncio.to_thread(render_card, msg.get("card"), data, self.font_path)
        if not png:
            return None
        try:
            name = "card_%s_%d.png" % (msg.get("card"), int(time.time() * 1000))
            path = os.path.join(self.card_dir, name)
            with open(path, "wb") as f:
                f.write(png)
            self._cleanup_cards()
            return path
        except Exception as e:
            logger.warning(f"[ActivityTracker] 写卡片文件失败: {e}")
            return None

    def _cleanup_cards(self, keep: int = 30):
        try:
            files = sorted(
                (os.path.join(self.card_dir, f) for f in os.listdir(self.card_dir)
                 if f.endswith(".png")),
                key=os.path.getmtime)
            for path in files[:-keep]:
                os.remove(path)
        except Exception:
            pass

    # ══════════════════ 指令 ══════════════════

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("activity on")
    async def activity_on(self, event: AstrMessageEvent):
        """本群开启活动播报"""
        gid = self._group_id(event)
        if not gid:
            yield event.plain_result("请在群聊中使用该指令。")
            return
        if not self.server_url:
            yield event.plain_result("插件未配置 server_url，请先在 WebUI 填写状态服务地址。")
            return
        added = self.store.add_group(gid, event.unified_msg_origin)
        tip = "已开启" if added else "本来就开着"
        yield event.plain_result(
            f"✅ 本群活动播报{tip}（{self.nickname} 的状态会播报到这里）\n"
            f"用 /activity status 查询当前状态，/activity help 看全部指令。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("activity off")
    async def activity_off(self, event: AstrMessageEvent):
        """本群关闭活动播报"""
        gid = self._group_id(event)
        if not gid:
            yield event.plain_result("请在群聊中使用该指令。")
            return
        removed = self.store.remove_group(gid)
        yield event.plain_result("已关闭本群活动播报。" if removed else "本群本来就没开启播报。")

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("activity status")
    async def activity_status(self, event: AstrMessageEvent):
        """查询当前在做什么"""
        async for r in self._status_impl(event):
            yield r

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("在干嘛")
    async def activity_zai_gan_ma(self, event: AstrMessageEvent):
        """在干嘛（别名）"""
        async for r in self._status_impl(event):
            yield r

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("activity rank")
    async def activity_rank(self, event: AstrMessageEvent):
        """今日专注排行"""
        snap, stats = await self._fetch()
        focus = stats.get("focus_today") or snap.get("today_focus") or {}
        if not focus:
            yield event.plain_result("今天还没有专注记录。")
            return
        ranked = sorted(focus.items(), key=lambda kv: -float(kv[1] or 0))[:6]
        lines = ["📊 今日专注排行（%s）" % datetime.now().strftime("%m-%d")]
        for cat, secs in ranked:
            lines.append("· %s %s" % (CATEGORY_LABELS.get(cat, cat), fmt_duration(secs)))
        total = sum(float(v or 0) for v in focus.values())
        lines.append("合计 %s" % fmt_duration(total))
        yield event.plain_result("\n".join(lines))

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("activity cheer")
    async def activity_cheer(self, event: AstrMessageEvent):
        """给正在专注的人发一句加油（本地弹通知）"""
        async for r in self._cheer_impl(event):
            yield r

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("加油")
    async def activity_cheer_alias(self, event: AstrMessageEvent):
        """加油（别名）"""
        async for r in self._cheer_impl(event):
            yield r

    @filter.permission_type(filter.PermissionType.MEMBER)
    @filter.command("activity help")
    async def activity_help(self, event: AstrMessageEvent):
        """指令帮助"""
        yield event.plain_result(self._help_text())

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("activity test")
    async def activity_test(self, event: AstrMessageEvent):
        """立即推一条测试播报"""
        gid = self._group_id(event)
        if gid and str(gid) not in self.store.groups:
            self.store.add_group(gid, event.unified_msg_origin)
        snap, stats = await self._fetch()
        cur = snap.get("current") or {}
        if not snap:
            yield event.plain_result("拿不到状态：请检查 server_url / token，以及本地 ActivityTracker 是否在跑。")
            return
        await self._broadcast({
            "kind": "test", "card": "status",
            "text": "%s 现在在%s" % (self.nickname, cur.get("label") or "摸鱼"),
            "data": {"activity": cur.get("activity"), "label": cur.get("label"),
                     "duration": cur.get("duration") or 0,
                     "pomodoro": cur.get("pomodoro") or {},
                     "focus_today": snap.get("today_focus") or {}},
        })
        yield event.plain_result("已推送测试播报。")

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("activity debug")
    async def activity_debug(self, event: AstrMessageEvent):
        """诊断：服务连通性 + 订阅群 + 游标"""
        ok = await asyncio.to_thread(self.client.healthy)
        snap, stats = await self._fetch()
        cur = snap.get("current") or {}
        lines = [
            "server_url : %s" % (self.server_url or "(未配置)"),
            "健康检查   : %s" % ("✅ 通" if ok else "❌ 不通"),
            "最近错误   : %s" % (self._last_error or "无"),
            "本地在线   : %s" % ("是" if stats.get("online") else "否"),
            "当前状态   : %s / %s（已持续 %s）" % (
                cur.get("activity"), cur.get("label"),
                fmt_duration(cur.get("duration") or 0)),
            "连续工作   : %s" % fmt_duration(stats.get("work_streak") or 0),
            "10min 切换 : %s 次" % stats.get("switches", 0),
            "事件游标   : %s" % self.last_event_id,
            "订阅群     : %s" % (", ".join(self.store.groups) or "(无)"),
            "卡片渲染   : %s" % ("可用" if card_available(self.font_path) else "不可用（退回文字）"),
        ]
        yield event.plain_result("\n".join(lines))

    # ── 指令实现 ──

    async def _status_impl(self, event: AstrMessageEvent):
        if not self.interact_query:
            yield event.plain_result("状态查询已关闭。")
            return
        if not self.server_url:
            yield event.plain_result("插件未配置 server_url。")
            return
        snap, stats = await self._fetch()
        if not snap and not stats:
            yield event.plain_result("拿不到状态：状态服务可能没启动。")
            return
        yield event.plain_result(self._format_status(snap, stats))

    def _format_status(self, snap: dict, stats: dict) -> str:
        """详细状态卡：紧凑列表式（每行 `· 键 值`），不用进度条、不硬凑对齐"""
        cur = snap.get("current") or {}
        online = bool(stats.get("online", snap.get("online")))
        name = self.nickname
        focus = stats.get("focus_today") or snap.get("today_focus") or {}
        ranked = sorted(focus.items(), key=lambda kv: -float(kv[1] or 0))
        active = float(stats.get("active_today") or snap.get("today_active")
                       or sum(float(v or 0) for v in focus.values()))
        afk = float(stats.get("afk_today") or snap.get("afk_today") or 0)
        media_sec = float(stats.get("media_today") or snap.get("media_today") or 0)
        media_apps = stats.get("media_apps") or []
        media_name = str(media_apps[0][0]) if media_apps else "媒体"
        first = stats.get("first_seen_today") or snap.get("first_seen_today")
        seen = stats.get("last_seen") or snap.get("last_seen") or 0

        if not online:
            tip = ("，最后在线 %s" % _now_hm(seen)) if seen else ""
            lines = ["%s 现在不在线%s" % (name, tip)]
            lines += self._overview_lines(active, afk, ranked, first, media_sec, media_name)
            if seen:
                lines.append("📡 数据 %s" % _fresh(seen))
            return "\n".join(lines)

        # ── 实时状态 ──
        activity = cur.get("activity")
        label = (cur.get("label") or CATEGORY_LABELS.get(activity)
                 or activity or "未知")
        lines = ["%s 正在%s" % (name, label)]

        exe = cur.get("detail")
        title = str(cur.get("title") or "").strip()
        if exe:
            app = _short_exe(exe)
            # 窗口标题常常就等于应用名（QQ.exe / 标题 "QQ"），重复显示没意义
            if title and title.lower() != app.lower():
                lines.append("· 应用 %s — %s" % (app, _clip(title, 28)))
            else:
                lines.append("· 应用 %s" % app)

        dur = float(cur.get("duration") or 0)
        row = "· 持续 %s" % ("刚切过来" if dur < 60 else fmt_duration(dur))
        n = cur.get("online_count")
        if n is not None:
            row += " · 同时在线 %s 个" % n
        lines.append(row)

        side = cur.get("side") or []
        if side:
            lines.append("· 并列可见 %s" % "、".join(_short_exe(s) for s in side[:5]))

        media = cur.get("media")
        if isinstance(media, (list, tuple)) and len(media) >= 2 and media[1]:
            artist = str(media[2]) if len(media) > 2 and media[2] else ""
            lines.append("· 媒体 %s%s" % (media[1], (" - " + artist) if artist else ""))

        pomo = cur.get("pomodoro") or {}
        state = str(pomo.get("state"))
        if state == "running":
            lines.append("· 番茄钟 还剩 %s（本轮 %s 分钟）"
                         % (fmt_duration(pomo.get("remaining")),
                            pomo.get("minutes") or "?"))
        elif state == "paused":
            lines.append("· 番茄钟 已暂停")

        tail = []
        streak = float(stats.get("work_streak") or 0)
        sw = int(stats.get("switches") or 0)
        if streak >= 60:
            tail.append("连续工作 %s" % fmt_duration(streak))
        if sw:
            tail.append("近 10 分钟切换 %d 次" % sw)
        if tail:
            lines.append("· " + " · ".join(tail))

        # ── 今日概览 / 分类明细 ──
        lines += self._overview_lines(active, afk, ranked, first, media_sec, media_name)

        # ── 应用 Top（一行列出，不再画进度条）──
        apps = stats.get("top_apps") or []
        if apps:
            lines.append("")
            lines.append("🖥 应用 Top %d" % min(5, len(apps)))
            lines.append("· " + " · ".join(
                "%s %s" % (_short_exe(e), fmt_duration(s)) for e, s in apps[:5]))

        # ── 最近动态 ──
        recent = stats.get("recent_states") or []
        if recent:
            lines.append("")
            lines.append("🕐 最近动态")
            for item in recent[-4:]:
                cat = item.get("activity")
                what = (item.get("label") or CATEGORY_LABELS.get(cat) or cat or "?")
                detail = item.get("detail")
                lines.append("· %s %s%s"
                             % (_now_hm(item.get("ts")), what,
                                ("（%s）" % _short_exe(detail)) if detail else ""))

        if seen:
            lines.append("")
            lines.append("📡 数据 %s" % _fresh(seen))
        return "\n".join(lines)

    def _overview_lines(self, active, afk, ranked, first,
                        media=0.0, media_name="媒体") -> list:
        """今日概览 + 分类明细（紧凑一行式，离线时也复用）

        明细用最大余数法分配分钟，保证「各项之和 == 活跃」——
        逐项独立取整会出现 35 分钟 vs 33 分钟这种对不上的情况。
        媒体是**可重叠层**（后台放歌时焦点在别处），单独列出、不进明细。
        """
        if not active and not afk and not media:
            return []
        head = "📅 今日概览（截至 %s" % _now_hm()
        if first:
            head += " · 首次活跃 %s" % _now_hm(first)
        head += "）"
        lines = ["", head]

        # 「活跃」必须和明细用同一个取整口径（都走 round 到分钟），
        # 否则会出现「活跃 39 分钟」而明细加起来 40 分钟。
        total_min = int(round(float(active or 0) / 60.0))
        row = ["活跃 %s" % ("%d 分钟" % total_min if total_min >= 1
                            else fmt_duration(active))]
        if media >= 60:
            row.append("媒体 %d 分钟（%s）" % (round(media / 60.0), media_name))
        if afk >= 60:
            row.append("离开 %s" % fmt_duration(afk))
        lines.append("· " + " · ".join(row))

        if ranked:
            alloc = _alloc_minutes(ranked, active)
            shown = sum(m for _, m in alloc)
            parts = ["%s %d 分钟" % (CATEGORY_LABELS.get(c, c), m)
                     for c, m in alloc if m > 0]
            tiny = sum(1 for _, m in alloc if m <= 0)
            if tiny:
                parts.append("其余 %d 项 <1 分钟" % tiny)
            top_cat, top_min = alloc[0]
            pct = (top_min / float(shown) * 100) if shown else 0
            lines.append("· 最多 %s %d 分钟（%.0f%%）"
                         % (CATEGORY_LABELS.get(top_cat, top_cat), top_min, pct))
            lines.append("")
            lines.append("📊 分类明细")
            lines.append("· " + " · ".join(parts))
        return lines

    async def _cheer_impl(self, event: AstrMessageEvent):
        if not self.interact_cheer:
            yield event.plain_result("加油功能已关闭。")
            return
        if not self.server_url:
            yield event.plain_result("插件未配置 server_url。")
            return
        sender = event.get_sender_name() or "群友"
        try:
            await asyncio.to_thread(self.client.push, {
                "type": "cheer", "from": sender, "ts": time.time(),
                "text": "加油",
            })
        except Exception as e:
            yield event.plain_result(f"转达失败：{e}")
            return
        yield event.plain_result(f"已把「{sender} 的加油」转达到桌面了 ✓")

    def _help_text(self) -> str:
        return (
            "📋 活动追踪插件指令\n"
            "———————————————\n"
            "在干嘛 / activity status   查看当前在做什么\n"
            "activity rank              今日专注排行\n"
            "加油                       给正在专注的人加油（本地弹通知）\n"
            "activity help              本帮助\n"
            "———————————————\n"
            "activity on / off          （管理员）开关本群播报\n"
            "activity test              （管理员）推一条测试播报\n"
            "activity debug             （管理员）诊断连通性\n"
            "———————————————\n"
            "播报内容：专注开始/完成、状态变化、离开/回来、"
            "连续工作关怀、切窗口频繁吐槽、每日战报。"
        )

    # ══════════════════ @ 自动挡 ══════════════════

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def activity_at_guard(self, event: AstrMessageEvent):
        """专注时被 @ 自动挡一下"""
        if not self.interact_focus_reply or not self.owner_qq:
            return
        if not self._group_id(event):
            return
        if str(event.get_sender_id() or "") == self.owner_qq:
            return
        if not self._mentions_owner(event):
            return
        pomo = (self._last_snap.get("current") or {}).get("pomodoro") or {}
        if str(pomo.get("state")) != "running":
            return
        remain = pomo.get("remaining")
        tip = ("，还剩 %s" % fmt_duration(remain)) if remain else ""
        yield event.plain_result(
            "%s 正在专注%s，稍后回复你～" % (self.nickname, tip))

    def _mentions_owner(self, event: AstrMessageEvent) -> bool:
        try:
            for comp in event.get_messages():
                qq = getattr(comp, "qq", None)
                if qq is not None and str(qq) == self.owner_qq:
                    return True
        except Exception:
            pass
        try:
            raw = event.get_message_str() or ""
        except Exception:
            raw = ""
        for m in _AT_RE.finditer(raw):
            if any(g and g == self.owner_qq for g in m.groups()):
                return True
        return False

    # ══════════════════ 工具 ══════════════════

    @staticmethod
    def _group_id(event: AstrMessageEvent):
        try:
            gid = event.get_group_id()
        except Exception:
            gid = None
        if gid:
            return str(gid)
        umo = str(getattr(event, "unified_msg_origin", "") or "")
        if ":GroupMessage:" in umo:
            return umo.rsplit(":", 1)[-1]
        return None

    # ══════════════════ 生命周期 ══════════════════

    async def terminate(self):
        """插件卸载/停用时取消后台任务并落盘"""
        task = getattr(self, "_task", None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            self.store.save()
        except Exception:
            pass
        logger.info("[ActivityTracker] 插件已停止")
