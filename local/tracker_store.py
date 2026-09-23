# -*- coding: utf-8 -*-
"""
活动数据的本地持久化（SQLite 时段表）

用「开始-结束」区间而不是定时采样，数据量小且查询精确：
  focus_segments   焦点时段（互斥）
  online_segments  应用在线时段（可重叠）
  media_segments   媒体播放时段
  afk_segments     离开时段

写入策略：状态切换时才写一条；未闭合的 end_ts 为 NULL，
进程异常退出后下次启动会按启动时刻补齐。
"""

import sqlite3
import time
from datetime import datetime
from pathlib import Path

_SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS focus_segments (
    id       INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts   REAL,
    exe      TEXT,
    category TEXT,
    label    TEXT
);
CREATE INDEX IF NOT EXISTS idx_focus_start ON focus_segments(start_ts);

CREATE TABLE IF NOT EXISTS online_segments (
    id       INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts   REAL,
    exe      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_online_start ON online_segments(start_ts);

CREATE TABLE IF NOT EXISTS media_segments (
    id       INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts   REAL,
    app      TEXT,
    song     TEXT,
    artist   TEXT
);
CREATE INDEX IF NOT EXISTS idx_media_start ON media_segments(start_ts);

CREATE TABLE IF NOT EXISTS afk_segments (
    id       INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts   REAL
);
CREATE INDEX IF NOT EXISTS idx_afk_start ON afk_segments(start_ts);

CREATE TABLE IF NOT EXISTS side_segments (
    id       INTEGER PRIMARY KEY,
    start_ts REAL NOT NULL,
    end_ts   REAL,
    exe      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_side_start ON side_segments(start_ts);
"""

_ALL_TABLES = ("focus_segments", "online_segments",
               "media_segments", "afk_segments", "side_segments")


def day_start(ts=None):
    """某个时刻所属自然日的 00:00:00 时间戳"""
    d = datetime.fromtimestamp(ts if ts is not None else time.time())
    return datetime(d.year, d.month, d.day).timestamp()


class Store:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self.conn.executescript(_SCHEMA)
        self.conn.commit()
        self._close_dangling(time.time())

    # ── 内部 ──
    def _close_dangling(self, ts):
        """把上次异常退出留下的未闭合时段按 ts 补齐"""
        for t in _ALL_TABLES:
            self.conn.execute(
                f"UPDATE {t} SET end_ts=? WHERE end_ts IS NULL", (ts,))
        self.conn.commit()

    def close(self):
        self._close_dangling(time.time())
        self.conn.close()

    # ── 焦点 ──
    def focus_switch(self, ts, exe, category, label):
        self.conn.execute(
            "UPDATE focus_segments SET end_ts=? WHERE end_ts IS NULL", (ts,))
        self.conn.execute(
            "INSERT INTO focus_segments(start_ts, exe, category, label) "
            "VALUES (?,?,?,?)", (ts, exe, category, label))
        self.conn.commit()

    # ── 在线应用集合 / 并列可见集合 ──
    def _sync_set(self, table, ts, apps):
        rows = self.conn.execute(
            f"SELECT id, exe FROM {table} WHERE end_ts IS NULL").fetchall()
        opened = {exe: rid for rid, exe in rows}

        for exe, rid in opened.items():
            if exe not in apps:
                self.conn.execute(
                    f"UPDATE {table} SET end_ts=? WHERE id=?", (ts, rid))
        for exe in apps:
            if exe not in opened:
                self.conn.execute(
                    f"INSERT INTO {table}(start_ts, exe) VALUES (?,?)", (ts, exe))
        self.conn.commit()

    def online_sync(self, ts, apps):
        self._sync_set("online_segments", ts, apps)

    def side_sync(self, ts, apps):
        """并列可见：分屏/多显示器时，除键盘焦点外还真实可见的窗口"""
        self._sync_set("side_segments", ts, apps)

    # ── 媒体 ──
    def media_switch(self, ts, app, song, artist):
        cur = self.conn.execute(
            "SELECT app, song, artist FROM media_segments "
            "WHERE end_ts IS NULL").fetchone()
        if cur == (app, song, artist):
            return
        self.conn.execute(
            "UPDATE media_segments SET end_ts=? WHERE end_ts IS NULL", (ts,))
        if app:
            self.conn.execute(
                "INSERT INTO media_segments(start_ts, app, song, artist) "
                "VALUES (?,?,?,?)", (ts, app, song, artist))
        self.conn.commit()

    # ── 离开 ──
    def afk_set(self, ts, is_afk):
        cur = self.conn.execute(
            "SELECT id FROM afk_segments WHERE end_ts IS NULL").fetchone()
        if is_afk and not cur:
            self.conn.execute("INSERT INTO afk_segments(start_ts) VALUES (?)", (ts,))
            self.conn.commit()
        elif not is_afk and cur:
            self.conn.execute(
                "UPDATE afk_segments SET end_ts=? WHERE end_ts IS NULL", (ts,))
            self.conn.commit()

    # ── 今日聚合 ──
    def today_totals(self):
        since = day_start()
        now = time.time()
        out = {"focus": {}, "online": {}, "side": {}, "media": {}, "afk": 0.0}

        for cat, secs in self.conn.execute(
            "SELECT category, SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM focus_segments "
            "WHERE start_ts >= ? AND category NOT IN ('blocked','afk') "
            "GROUP BY category", (now, since)):
            if secs and secs > 0:
                out["focus"][cat] = secs

        for exe, secs in self.conn.execute(
            "SELECT exe, SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM online_segments WHERE start_ts >= ? GROUP BY exe",
            (now, since)):
            if secs and secs > 0:
                out["online"][exe] = secs

        for exe, secs in self.conn.execute(
            "SELECT exe, SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM side_segments WHERE start_ts >= ? GROUP BY exe",
            (now, since)):
            if secs and secs > 0:
                out["side"][exe] = secs

        for app, song, artist, secs in self.conn.execute(
            "SELECT app, song, artist, SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM media_segments WHERE start_ts >= ? "
            "GROUP BY app, song, artist", (now, since)):
            if secs and secs > 0:
                out["media"][(app or "", song or "", artist or "")] = secs

        row = self.conn.execute(
            "SELECT SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM afk_segments WHERE start_ts >= ?", (now, since)).fetchone()
        out["afk"] = (row[0] or 0.0) if row else 0.0
        return out

    # ── 今日应用明细（焦点） ──
    def today_app_totals(self):
        since = day_start()
        now = time.time()
        out = {}
        for exe, secs in self.conn.execute(
            "SELECT exe, SUM(COALESCE(end_ts, ?) - start_ts) "
            "FROM focus_segments "
            "WHERE start_ts >= ? AND category NOT IN ('blocked','afk') "
            "GROUP BY exe", (now, since)):
            if exe and secs and secs > 0:
                out[exe] = secs
        return out

    # ── 历史：最近 N 天的焦点总时长 ──
    def daily_focus(self, days=7):
        since = day_start() - days * 86400
        rows = self.conn.execute(
            "SELECT start_ts, COALESCE(end_ts, ?) - start_ts FROM focus_segments "
            "WHERE start_ts >= ? AND category NOT IN ('blocked','afk')",
            (time.time(), since)).fetchall()
        buckets = {}
        for start, dur in rows:
            if not dur or dur <= 0:
                continue
            key = datetime.fromtimestamp(start).strftime("%Y-%m-%d")
            buckets[key] = buckets.get(key, 0.0) + dur
        return buckets
