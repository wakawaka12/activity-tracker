# -*- coding: utf-8 -*-
"""插件本地持久化：订阅群、播报节流状态、事件游标。

只用一个 JSON 文件（原子写：先写临时文件再 replace），
避免高频写盘和半截文件。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading


class PluginStore:
    def __init__(self, data_dir: str, filename: str = "state.json"):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, filename)
        self.lock = threading.Lock()
        self.data = {
            "groups": {},          # {group_id: unified_msg_origin}
            "last_event_id": 0,
            "engine": {},          # BroadcastEngine 的节流状态
        }
        try:
            os.makedirs(self.data_dir, exist_ok=True)
        except Exception:
            pass
        self.load()

    # ── 读写 ──
    def load(self) -> dict:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                self.data.update(raw)
        except FileNotFoundError:
            pass
        except Exception:
            # 文件损坏时不阻塞插件启动，从空状态重新开始
            pass
        return self.data

    def save(self) -> None:
        with self.lock:
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
        tmp_dir = self.data_dir or "."
        try:
            fd, tmp = tempfile.mkstemp(dir=tmp_dir, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, self.path)
        except Exception:
            try:
                with open(self.path, "w", encoding="utf-8") as f:
                    f.write(payload)
            except Exception:
                pass

    # ── 便捷访问 ──
    @property
    def groups(self) -> dict:
        return self.data.setdefault("groups", {})

    def add_group(self, group_id, umo: str) -> bool:
        """登记播报目标群，返回是否新增"""
        gid = str(group_id)
        if self.groups.get(gid) == umo:
            return False
        self.groups[gid] = umo
        self.save()
        return True

    def remove_group(self, group_id) -> bool:
        gid = str(group_id)
        if gid in self.groups:
            self.groups.pop(gid, None)
            self.save()
            return True
        return False

    def set_engine_state(self, state: dict) -> None:
        self.data["engine"] = dict(state or {})
        self.save()
