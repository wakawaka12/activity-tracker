# -*- coding: utf-8 -*-
"""Offline unit tests and syntax checks for ActivityTracker."""

import importlib.util
import py_compile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str):
    path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestSyntax(unittest.TestCase):
    def test_all_python_files_compile(self):
        py_files = [
            p for p in ROOT.rglob("*.py")
            if ".git" not in p.parts and "__pycache__" not in p.parts
        ]
        self.assertGreaterEqual(len(py_files), 4)
        for p in py_files:
            with self.subTest(file=str(p.relative_to(ROOT))):
                py_compile.compile(str(p), doraise=True)


class TestTrackerStore(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module("tracker_store_mod", "local/tracker_store.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "activity.db"
        self.store = self.mod.Store(self.db_path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_day_start_midnight(self):
        ts = time.time()
        ds = self.mod.day_start(ts)
        self.assertLessEqual(ds, ts)
        self.assertLess(ts - ds, 86400)

    def test_focus_sets_media_afk_and_dangling_close(self):
        now = time.time()
        self.store.focus_switch(now - 120, "code.exe", "coding", "写代码")
        self.store.focus_switch(now - 60, "chrome.exe", "browser", "浏览网页")
        self.store.online_sync(now - 120, {"code.exe", "music.exe"})
        self.store.online_sync(now - 60, {"code.exe"})
        self.store.side_sync(now - 60, {"chrome.exe"})
        self.store.media_switch(now - 90, "网易云音乐", "晴天", "周杰伦")
        self.store.media_switch(now - 30, None, None, None)
        self.store.afk_set(now - 40, True)
        self.store.afk_set(now - 10, False)

        totals = self.store.today_totals()
        self.assertIn("coding", totals["focus"])
        self.assertIn("browser", totals["focus"])
        self.assertIn("code.exe", totals["online"])
        self.assertIn("music.exe", totals["online"])
        self.assertIn("chrome.exe", totals["side"])
        self.assertGreater(sum(totals["media"].values()), 0)
        self.assertGreaterEqual(totals["afk"], 25)

        apps = self.store.today_app_totals()
        self.assertIn("code.exe", apps)
        self.assertGreater(sum(self.store.daily_focus(7).values()), 0)

        # Simulate restart closing dangling rows
        self.store.close()
        reopened = self.mod.Store(self.db_path)
        try:
            dangling = reopened.conn.execute(
                "SELECT COUNT(*) FROM focus_segments WHERE end_ts IS NULL"
            ).fetchone()[0]
            self.assertEqual(dangling, 0)
        finally:
            self.store = reopened


class TestStateServerCore(unittest.TestCase):
    def setUp(self):
        self.mod = _load_module("state_server_mod", "server/state_server.py")
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.db"
        self.store = self.mod.StateStore(str(self.db_path))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_status_events_cursor_and_stats(self):
        now = time.time()
        self.store.put_status({
            "ts": now - 90,
            "activity": "coding",
            "label": "写代码",
            "detail": "code.exe",
            "title": "main.py",
            "duration": 30,
            "afk": False,
            "media": ["网易云音乐", "晴天"],
            "side": [],
            "online_count": 3,
        })
        self.store.put_status({
            "ts": now - 30,
            "activity": "browser",
            "label": "浏览网页",
            "detail": "msedge.exe",
            "title": "Docs",
            "duration": 30,
            "afk": False,
            "media": None,
            "side": ["code.exe"],
            "online_count": 3,
        })
        self.store.put_event({"ts": now - 60, "event": "afk"})
        self.store.put_event({"ts": now - 40, "event": "back"})

        snap = self.store.snapshot()
        self.assertTrue(snap["online"])
        self.assertEqual(snap["current"]["activity"], "browser")
        self.assertGreater(snap["today_active"], 0)
        self.assertGreaterEqual(snap["afk_today"], 15)

        ev1 = self.store.events_since(0)
        self.assertEqual(len(ev1["events"]), 2)
        ev2 = self.store.events_since(ev1["last_id"])
        self.assertEqual(ev2["events"], [])
        self.assertEqual(self.store.latest_event_id(), ev1["last_id"])

        st = self.store.stats(window=600)
        self.assertEqual(st["switches"], 1)
        self.assertGreater(st["media_today"], 0)
        self.assertIn("coding", st["focus_today"])

    def test_command_queue(self):
        q = self.mod.CommandQueue()
        id1 = q.push({"cmd": "cheer", "text": "加油"})
        id2 = q.push({"cmd": "ping"})
        self.assertEqual((id1, id2), (1, 2))
        self.assertEqual(q.wait(0.1)["id"], 1)
        self.assertEqual(q.wait(0.1)["id"], 2)
        self.assertIsNone(q.wait(0.05))


if __name__ == "__main__":
    unittest.main()
