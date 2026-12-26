"""模块一 选品调研 —— 工具结果信封的本地持久缓存（2026-12-26 加，跨进程复用，省重启后的整轮等待）。

- 真实抓取结果落盘 TTL 跟随 settings.cache_ttl_hours（默认 6 小时）；演示兜底结果（is_demo=True）
  也会落盘但只留 10 分钟（DEMO_DISK_TTL_SECONDS），避免新进程反复卡在同一个失败源；
- 键：hash(schema 版本 + 工具名 + 参数)；TTL 跟随 settings.cache_ttl_hours（默认 6 小时）；
- 存放位置：默认用户缓存目录（Windows: %LOCALAPPDATA%/ecom-agent-platform/result_cache.json），不写进项目目录；
- **数据有保质期**：改动抓取解析或指标口径时必须把 RESULT_CACHE_SCHEMA +1，旧版本缓存自动整体作废；
- 落盘用「同目录临时文件 + os.replace」原子替换；文件损坏 / 版本不符 / 读写失败一律静默降级；
- 容量上限 MAX_ENTRIES（按过期时间淘汰最旧的）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

RESULT_CACHE_SCHEMA = 4  # 改动抓取解析 / 指标口径时 +1，让旧数据整体作废（3: 抽样取每段中点 + 利润换算 fx 字段 + 详情页短重试；4: 趋势低样本字段 low_sample / nonzero_*）
MAX_ENTRIES = 30
_DISABLED_VALUES = {"off", "0", "false", "none", "no"}


def default_result_cache_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ecom-agent-platform" / "result_cache.json"


def make_result_cache(setting: str = "") -> Optional["ResultCache"]:
    """按配置创建：空=用户缓存目录默认路径；off/0/false=禁用（返回 None）；其它=当作文件路径。"""
    raw = (setting or "").strip()
    if raw.lower() in _DISABLED_VALUES:
        return None
    path = Path(raw).expanduser() if raw else default_result_cache_path()
    return ResultCache(path)


class ResultCache:
    def __init__(self, path: Optional[Path] = None, schema: int = RESULT_CACHE_SCHEMA,
                 max_entries: int = MAX_ENTRIES):
        self.path = Path(path) if path is not None else default_result_cache_path()
        self.schema = int(schema)
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self.load_error = ""
        self._load()

    @staticmethod
    def make_key(tool: str, params: dict[str, Any], schema: int = RESULT_CACHE_SCHEMA) -> str:
        raw = json.dumps({"v": schema, "tool": tool, "params": params}, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or int(raw.get("schema", -1)) != self.schema:
                self.load_error = f"schema mismatch: file={raw.get('schema') if isinstance(raw, dict) else '?'} expect={self.schema}"
                return
            entries = raw.get("entries", {})
            if isinstance(entries, dict):
                self._entries = {
                    str(k): v for k, v in entries.items()
                    if isinstance(v, dict) and isinstance(v.get("data"), dict)
                }
        except Exception as exc:  # noqa: BLE001  缓存损坏/无权限一律按空缓存处理
            self._entries = {}
            self.load_error = f"{type(exc).__name__}: {exc}"

    def get(self, key: str, now: Optional[float] = None) -> Optional[dict[str, Any]]:
        now = time.time() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
            if not entry:
                return None
            expires_at = entry.get("expires_at")
            if expires_at is not None and now >= float(expires_at):
                self._entries.pop(key, None)
                self._dirty = True
                return None
            return copy.deepcopy(entry["data"])

    def put(self, key: str, envelope: dict[str, Any], ttl_seconds: Optional[float] = None,
            now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        ttl = 6 * 3600.0 if ttl_seconds is None else max(0.0, float(ttl_seconds))
        with self._lock:
            self._entries[key] = {
                "data": copy.deepcopy(envelope),
                "created_at": now,
                "expires_at": None if ttl <= 0 else now + ttl,
            }
            if len(self._entries) > self.max_entries:
                ordered = sorted(self._entries.items(),
                                 key=lambda kv: float(kv[1].get("expires_at") or kv[1].get("created_at") or 0))
                for k, _ in ordered[: len(self._entries) - self.max_entries]:
                    self._entries.pop(k, None)
            self._dirty = True

    def save(self) -> bool:
        """原子写回磁盘；成功 True，失败 False（不抛异常）。"""
        with self._lock:
            if not self._dirty:
                return True
            payload = json.dumps({"schema": self.schema, "entries": self._entries},
                                 ensure_ascii=False, separators=(",", ":"))
            tmp_path = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, self.path)
                self._dirty = False
                return True
            except Exception:  # noqa: BLE001  磁盘不可写不影响本次结果
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
                return False

    def clear(self) -> int:
        """清空内存条目并删除磁盘文件；返回清掉的条目数（磁盘删不掉也会先把内存清空）。"""
        with self._lock:
            n = len(self._entries)
            self._entries.clear()
            self._dirty = False
            self.load_error = ""
            try:
                self.path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001  删不掉文件不影响内存已清空
                pass
            return n

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"path": str(self.path), "schema": self.schema, "entries": len(self._entries),
                    "dirty": self._dirty, "load_error": self.load_error}
