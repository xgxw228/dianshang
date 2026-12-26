"""模块一 选品调研 —— 内存 TTL 缓存（FR-016）。

- 缓存键 = 工具名 + 参数 的 SHA-256；
- 默认 TTL 6 小时（core.settings.cache_ttl_hours），过期自动失效；
- 命中返回深拷贝并标记 cached=True，同时累加 hit_count。
"""
from __future__ import annotations

import copy
import hashlib
import json
import time
from datetime import datetime
from typing import Any, Optional


class TTLCache:
    def __init__(self, ttl_hours: float = 6.0):
        self.ttl_seconds = max(0.0, float(ttl_hours)) * 3600.0
        self._entries: dict[str, dict[str, Any]] = {}

    @staticmethod
    def make_key(tool: str, params: dict[str, Any]) -> str:
        raw = json.dumps({"tool": tool, "params": params}, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def get(self, key: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        entry = self._entries.get(key)
        if entry is None:
            return None
        now = time.time() if now is None else now
        if entry["expires_at"] is not None and now >= entry["expires_at"]:
            del self._entries[key]
            return None
        entry["hit_count"] += 1
        return copy.deepcopy(entry["data"])

    def set(self, key: str, data: dict[str, Any], ttl_seconds: Optional[float] = None) -> None:
        """ttl_seconds 缺省用全局 TTL；传入则本条目单独生效（<=0 表示不过期）。"""
        ttl = self.ttl_seconds if ttl_seconds is None else max(0.0, float(ttl_seconds))
        now = time.time()
        self._entries[key] = {
            "data": copy.deepcopy(data),
            "created_at": now,
            "ttl_hours": round(ttl / 3600.0, 4),
            "expires_at": None if ttl <= 0 else now + ttl,
            "hit_count": 0,
        }

    def clear(self) -> int:
        n = len(self._entries)
        self._entries.clear()
        return n

    def stats(self) -> dict[str, Any]:
        return {
            "entries": len(self._entries),
            "ttl_hours": round(self.ttl_seconds / 3600.0, 2),
            "entries_detail": [
                {
                    "key": k,
                    "hit_count": v["hit_count"],
                    "created_at": datetime.fromtimestamp(v["created_at"]).isoformat(timespec="seconds"),
                }
                for k, v in self._entries.items()
            ],
        }
