# -*- coding: utf-8 -*-
"""
ActivityTracker 状态服务

职责：接收本地上报 → 存 SQLite + 维护内存态 → 供 NoneBot 插件查询 / 下发指令

零依赖：只用 Python 标准库，服务器上不用装任何东西。

接口：
    POST /report          本地上报状态/事件（Bearer token）
    GET  /poll?since=N    长轮询，取待下发指令（Bearer token）
    POST /push            往待下发队列塞指令（Bearer token，测试或插件调用）
    GET  /state           当前状态 + 今日汇总（Bearer token）
    GET  /events?since=N  增量事件（游标，插件播报用）（Bearer token）
    GET  /stats?window=N  切换频率/连续工作时长/今日分类时长（Bearer token）
    GET  /health          健康检查（免认证）

启动：
    python state_server.py --port 8765 --token your-secret --db state.db
"""

import argparse
import json
import queue
import sqlite3
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

# ══════════════════════════ 存储 ══════════════════════════

_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS status_log (
    id       INTEGER PRIMARY KEY,
    ts       REAL NOT NULL,
    activity TEXT,
    label    TEXT,
    detail   TEXT,
    title    TEXT,
    duration REAL,
    afk      INTEGER,
    media    TEXT,
    side     TEXT,
    online   INTEGER,
    pomodoro TEXT
);
CREATE INDEX IF NOT EXISTS idx_status_ts ON status_log(ts);

CREATE TABLE IF NOT EXISTS event_log (
    id     INTEGER PRIMARY KEY,
    ts     REAL NOT NULL,
    event  TEXT NOT NULL,
    payload TEXT
);
CREATE INDEX IF NOT EXISTS idx_event_ts ON event_log(ts);
"""


def day_start(ts=None):
    d = datetime.fromtimestamp(ts if ts is not None else time.time())
    return datetime(d.year, d.month, d.day).timestamp()


class StateStore:
    """当前状态放内存（查询快），历史落 SQLite"""

    def __init__(self, db_path):
        self.lock = threading.Lock()
        self.current = None            # 最近一条 status
        self.last_seen = 0.0           # 最近一次收到上报的时刻
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()

    # ── 写入 ──
    def put_status(self, m):
        now = time.time()
        with self.lock:
            self.current = dict(m)
            self.current["_received"] = now
            self.last_seen = now
        self.conn.execute(
            "INSERT INTO status_log(ts, activity, label, detail, title, duration,"
            " afk, media, side, online, pomodoro) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (m.get("ts", now), m.get("activity"), m.get("label"), m.get("detail"),
             m.get("title"), m.get("duration"), 1 if m.get("afk") else 0,
             json.dumps(m.get("media"), ensure_ascii=False),
             json.dumps(m.get("side"), ensure_ascii=False),
             m.get("online_count"),
             json.dumps(m.get("pomodoro"), ensure_ascii=False)))
        self.conn.commit()

    def put_event(self, m):
        now = time.time()
        with self.lock:
            self.last_seen = now
        self.conn.execute(
            "INSERT INTO event_log(ts, event, payload) VALUES (?,?,?)",
            (m.get("ts", now), m.get("event") or m.get("type") or "?",
             json.dumps(m, ensure_ascii=False)))
        self.conn.commit()

    # ── 读取 ──
    def is_online(self, timeout=90):
        return (time.time() - self.last_seen) < timeout

    # ── 时长统计（正确口径）──
    def _gap_totals(self, since, field="activity", max_gap=300):
        """按「相邻两条上报的时间差」把时长归属给各分类。

        不能直接 SUM(duration)：本地 heartbeat 每 30 秒上报一次，带的 duration
        是「当前状态已持续多久」——
          * 长状态段被重复累加，严重高估；
          * 短于上报间隔的状态段只有一条 duration≈0 的记录，直接漏算。
        用相邻上报的时间差归属，两种情形都对。
        """
        if field not in ("activity", "detail"):
            field = "activity"
        rows = list(self.conn.execute(
            "SELECT ts, %s FROM status_log WHERE ts >= ? AND %s IS NOT NULL "
            "ORDER BY ts" % (field, field), (since,)))
        now = time.time()
        acc = {}
        for i, (ts, key) in enumerate(rows):
            nxt = rows[i + 1][0] if i + 1 < len(rows) else now
            delta = nxt - ts
            if 0 < delta < max_gap:      # 断档（关机/离线/停止上报）不计入
                acc[key] = acc.get(key, 0.0) + delta
        return acc

    def _switch_count(self, since):
        """真正的状态切换次数：只有 activity 变化才算，heartbeat 不算。

        直接 COUNT(*) 会把每 30 秒一条的 heartbeat 当成切换 ——
        10 分钟 20 条心跳就会被误判成「切了 20 次窗口」。
        """
        rows = list(self.conn.execute(
            "SELECT ts, activity FROM status_log WHERE ts >= ? AND activity IS NOT NULL "
            "ORDER BY ts", (since,)))
        n, last = 0, None
        for _ts, act in rows:
            if act != last:
                n += 1
                last = act
        return max(0, n - 1)             # 第一条是窗口起点，不算切换

    def _afk_seconds(self, since):
        """离开时长：由 afk/back 事件对结算（离开期间上报里没有状态记录）"""
        rows = list(self.conn.execute(
            "SELECT ts, event FROM event_log WHERE event IN ('afk','back') AND ts >= ? "
            "ORDER BY ts", (since,)))
        total, start = 0.0, None
        for ts, ev in rows:
            if ev == "afk":
                start = ts
            elif ev == "back" and start is not None:
                total += max(0.0, ts - start)
                start = None
        if start is not None:            # 还在离开中
            total += max(0.0, time.time() - start)
        return total

    def _media_totals(self, since, max_gap=300):
        """今日媒体时长（听歌/看视频）：media 字段非空的上报按时间差归属。

        媒体层是**可重叠**的：后台放着网易云、焦点却在浏览器时，焦点层把它
        算成「浏览网页」，music 分类几乎拿不到时间（实测一整天只有 5 秒）。
        所以媒体时长单独统计，既不能并入焦点层分类，也不能进「分类明细」
        ——那会破坏「明细之和 == 活跃」。

        返回 (总秒数, {媒体应用: 秒数})。
        """
        rows = list(self.conn.execute(
            "SELECT ts, media FROM status_log WHERE ts >= ? ORDER BY ts", (since,)))
        now = time.time()
        total = 0.0
        apps = {}
        for i, (ts, media) in enumerate(rows):
            nxt = rows[i + 1][0] if i + 1 < len(rows) else now
            delta = nxt - ts
            if not (0 < delta < max_gap):
                continue
            if not media or media in ("null", "None", ""):
                continue
            total += delta
            try:
                app = (json.loads(media) or [None])[0] or "媒体"
            except Exception:
                app = "媒体"
            apps[app] = apps.get(app, 0.0) + delta
        return total, apps

    def recent_states(self, limit=6):
        """最近 N 次状态切换（跳过连续相同的 activity），按时间正序返回"""
        rows = list(self.conn.execute(
            "SELECT ts, activity, label, detail FROM status_log "
            "WHERE activity IS NOT NULL AND ts >= ? ORDER BY ts DESC LIMIT 300",
            (day_start(),)))
        out, last = [], None
        for ts, act, label, detail in rows:
            if act == last:
                continue
            last = act
            out.append({"ts": ts, "activity": act, "label": label, "detail": detail})
            if len(out) >= limit:
                break
        return list(reversed(out))

    def first_seen_today(self):
        row = self.conn.execute(
            "SELECT MIN(ts) FROM status_log WHERE ts >= ?", (day_start(),)).fetchone()
        return float(row[0]) if row and row[0] else None

    def snapshot(self):
        with self.lock:
            cur = dict(self.current) if self.current else None
            seen = self.last_seen
        since = day_start()
        focus = {k: float(v) for k, v in self._gap_totals(since).items() if k != "afk"}
        events = []
        for ev, ts, payload in self.conn.execute(
            "SELECT event, ts, payload FROM event_log "
            "WHERE ts >= ? ORDER BY id DESC LIMIT 20", (since,)):
            events.append({"event": ev, "ts": ts, "payload": payload})
        return {
            "online": self.is_online(),
            "last_seen": seen,
            "current": cur,
            "today_focus": focus,
            "today_active": sum(focus.values()),
            "afk_today": self._afk_seconds(since),
            "media_today": self._media_totals(since)[0],
            "first_seen_today": self.first_seen_today(),
            "recent_events": events,
        }

    # ── 增量事件（插件用游标消费，避免重复播报）──
    def events_since(self, since=0, limit=100):
        rows = list(self.conn.execute(
            "SELECT id, ts, event, payload FROM event_log "
            "WHERE id > ? ORDER BY id ASC LIMIT ?", (int(since), int(limit))))
        events = []
        for eid, ts, ev, payload in rows:
            try:
                data = json.loads(payload) if payload else {}
            except Exception:
                data = {"_raw": payload}
            events.append({"id": eid, "ts": ts, "event": ev, "data": data})
        last_id = events[-1]["id"] if events else int(since)
        return {"events": events, "last_id": last_id}

    def latest_event_id(self):
        row = self.conn.execute("SELECT MAX(id) FROM event_log").fetchone()
        return int(row[0] or 0)

    # ── 统计：切换频率 / 连续工作时长 / 今日分类时长 ──
    def stats(self, window=600):
        now = time.time()
        since = day_start(now)
        win_start = now - max(60, int(window))

        # 状态切换次数：只有 activity 真的变了才算（heartbeat 不算）
        switches = self._switch_count(win_start)

        focus = {k: float(v) for k, v in self._gap_totals(since).items() if k != "afk"}
        afk_today = self._afk_seconds(since)
        media_today, media_apps = self._media_totals(since)

        apps = [[k, float(v)] for k, v in sorted(
            self._gap_totals(since, "detail").items(), key=lambda kv: -kv[1])[:10]]

        # 连续工作时长：以最近一次 afk/back 事件为分界；
        # 没有离开事件时，以「今天第一条状态上报」为工作起点
        # （用 0 点当起点会把睡前的机器时间也算成工作）。
        work_streak = 0.0
        if self.is_online():
            row = self.conn.execute(
                "SELECT ts, event FROM event_log WHERE event IN ('afk','back') "
                "ORDER BY id DESC LIMIT 1").fetchone()
            if row and row[1] == "back":
                work_streak = max(0.0, now - float(row[0]))
            elif row and row[1] == "afk":
                work_streak = 0.0
            else:
                first = self.conn.execute(
                    "SELECT MIN(ts) FROM status_log WHERE ts >= ?", (since,)).fetchone()
                start = float(first[0]) if first and first[0] else now
                work_streak = max(0.0, now - start)

        with self.lock:
            cur = dict(self.current) if self.current else None
        return {
            "now": now,
            "online": self.is_online(),
            "last_seen": self.last_seen,
            "window": int(window),
            "switches": switches,
            "work_streak": work_streak,
            "focus_today": focus,
            "active_today": sum(focus.values()),
            "afk_today": afk_today,
            "media_today": media_today,
            "media_apps": [[k, v] for k, v in
                           sorted(media_apps.items(), key=lambda kv: -kv[1])],
            "top_apps": apps,
            "first_seen_today": self.first_seen_today(),
            "recent_states": self.recent_states(6),
            "current": cur,
        }

    def close(self):
        self.conn.close()


# ══════════════════════════ 待下发指令 ══════════════════════════

class CommandQueue:
    def __init__(self):
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.next_id = 1

    def push(self, msg):
        with self.lock:
            msg = dict(msg)
            msg["id"] = self.next_id
            self.next_id += 1
        self.q.put(msg)
        return msg["id"]

    def wait(self, timeout):
        try:
            return self.q.get(timeout=timeout)
        except queue.Empty:
            return None


# ══════════════════════════ HTTP ══════════════════════════

STORE = None
CMDS = None
TOKEN = ""
VERBOSE = True


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # ── 工具 ──
    def _auth(self):
        if not TOKEN:
            return True
        return self.headers.get("Authorization") == "Bearer " + TOKEN

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def _log(self, *parts):
        if VERBOSE:
            print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"),
                               " ".join(str(p) for p in parts)), flush=True)

    # ── POST ──
    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "/health":
            return self._send({"ok": True})
        if not self._auth():
            return self._send({"error": "unauthorized"}, 401)
        msg = self._read()
        if msg is None:
            return self._send({"error": "bad json"}, 400)

        if path == "/report":
            kind = msg.get("type") or msg.get("event") or "?"
            if kind in ("status", "heartbeat"):
                STORE.put_status(msg)
                self._log("status  ", msg.get("activity"), msg.get("label"),
                          "afk=%s" % msg.get("afk"))
            else:
                STORE.put_event(msg)
                self._log("event   ", msg.get("event"), msg.get("minutes", ""))
            return self._send({"ok": True})

        if path == "/push":
            cid = CMDS.push(msg)
            self._log("push    ", msg.get("type"), "->", cid)
            return self._send({"ok": True, "id": cid})

        return self._send({"error": "not found"}, 404)

    # ── GET ──
    def do_GET(self):
        u = urlparse(self.path)
        path = u.path.rstrip("/")

        if path == "/health":
            return self._send({"ok": True, "online": STORE.is_online()})
        if not self._auth():
            return self._send({"error": "unauthorized"}, 401)

        if path == "/poll":
            q = parse_qs(u.query)
            try:
                timeout = min(30, max(1, int(q.get("timeout", ["5"])[0])))
            except ValueError:
                timeout = 5
            m = CMDS.wait(timeout)
            if m:
                self._log("poll    ->", m.get("type"), m.get("id"))
            return self._send({"messages": [m] if m else []})

        if path == "/state":
            return self._send(STORE.snapshot())

        if path == "/stats":
            q = parse_qs(u.query)
            try:
                window = int(q.get("window", ["600"])[0])
            except ValueError:
                window = 600
            return self._send(STORE.stats(window))

        if path == "/events":
            q = parse_qs(u.query)
            try:
                since = int(q.get("since", ["0"])[0])
                limit = min(500, max(1, int(q.get("limit", ["100"])[0])))
            except ValueError:
                since, limit = 0, 100
            return self._send(STORE.events_since(since, limit))

        return self._send({"error": "not found"}, 404)


def main():
    global STORE, CMDS, TOKEN, VERBOSE
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="", help="Bearer token，留空则不校验")
    ap.add_argument("--db", default="state.db")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args()

    TOKEN = args.token
    VERBOSE = not args.quiet
    STORE = StateStore(args.db)
    CMDS = CommandQueue()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("状态服务已启动  http://%s:%d" % (args.host, args.port), flush=True)
    print("  token : %s" % (TOKEN or "(未设置，任何人可访问)"), flush=True)
    print("  db    : %s" % args.db, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n停止")
        STORE.close()


if __name__ == "__main__":
    main()
