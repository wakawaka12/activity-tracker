# -*- coding: utf-8 -*-
"""状态服务客户端：调本地 ActivityTracker 的 state_server"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


class ActivityClient:
    def __init__(self, base_url: str, token: str = "", timeout: float = 10.0):
        self.base = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout

    def _request(self, path: str, data=None, timeout=None):
        url = self.base + path
        body = (json.dumps(data, ensure_ascii=False).encode("utf-8")
                if data is not None else None)
        req = urllib.request.Request(
            url, data=body, method="POST" if body else "GET")
        req.add_header("Content-Type", "application/json; charset=utf-8")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            raw = r.read()
        return json.loads(raw.decode("utf-8")) if raw else {}

    def get_state(self) -> dict:
        """当前状态 + 今日汇总"""
        return self._request("/state")

    def get_stats(self, window: int = 600) -> dict:
        """切换频率 / 连续工作时长 / 今日分类时长"""
        return self._request("/stats?window=%d" % int(window))

    def get_events(self, since: int = 0, limit: int = 100) -> dict:
        """增量事件（游标消费，避免重复播报）"""
        return self._request("/events?since=%d&limit=%d" % (int(since), int(limit)))

    def push(self, msg: dict) -> int:
        """往待下发队列塞一条指令，返回 id"""
        r = self._request("/push", msg)
        return int(r.get("id", 0))

    def healthy(self) -> bool:
        try:
            self._request("/health", timeout=3)
            return True
        except Exception:
            return False
