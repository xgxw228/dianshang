"""模块一 选品调研 —— 商品品牌本地持久缓存（2026-12-26 加，省重复抓详情页的耗时）。

- 键：marketplace + ASIN → 品牌字符串（只存纯品牌名，不存价格/评论等会变的字段）；
- 存放位置：默认用户缓存目录（Windows: %LOCALAPPDATA%/ecom-agent-platform/brand_cache.json；
  其它系统: ~/.cache/ecom-agent-platform/brand_cache.json），**不写进项目目录**；
- 环境变量 CRAWLER_BRAND_CACHE 可指定路径；设为 off / 0 / false 关闭持久缓存；
- TTL 默认 30 天（品牌不常变），过期视为未命中；
- 落盘用「同目录临时文件 + os.replace」原子替换；文件损坏、读写失败全部静默降级为内存缓存，
  绝不让缓存问题影响抓取主流程。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

BRAND_CACHE_TTL_SECONDS = 30 * 24 * 3600  # 30 天
MAX_ENTRIES = 5000  # 超出时按最近写入保留最新的这些条
_DISABLED_VALUES = {"off", "0", "false", "none", "no"}


def default_brand_cache_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ecom-agent-platform" / "brand_cache.json"


def make_brand_cache(setting: str = "") -> Optional["BrandCache"]:
    """按配置创建缓存：空=用户缓存目录默认路径；off/0/false=禁用（返回 None）；其它=当作文件路径。"""
    raw = (setting or "").strip()
    if raw.lower() in _DISABLED_VALUES:
        return None
    path = Path(raw).expanduser() if raw else default_brand_cache_path()
    return BrandCache(path)


class BrandCache:
    def __init__(self, path: Optional[Path] = None, ttl_seconds: float = BRAND_CACHE_TTL_SECONDS):
        self.path = Path(path) if path is not None else default_brand_cache_path()
        self.ttl_seconds = max(0.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}
        self._dirty = False
        self.load_error = ""
        self._load()

    @staticmethod
    def make_key(asin: str, marketplace: str = "US") -> str:
        return f"{(marketplace or 'US').upper()}:{(asin or '').strip().upper()}"

    def _load(self) -> None:
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("items", {}) if isinstance(raw, dict) else {}
            if isinstance(items, dict):
                self._items = {
                    str(k): v for k, v in items.items()
                    if isinstance(v, dict) and str(v.get("brand") or "").strip()
                }
        except Exception as exc:  # noqa: BLE001  缓存损坏/无权限一律按空缓存处理
            self._items = {}
            self.load_error = f"{type(exc).__name__}: {exc}"

    def get(self, asin: str, marketplace: str = "US", now: Optional[float] = None) -> Optional[str]:
        if not (asin or "").strip():
            return None
        key = self.make_key(asin, marketplace)
        now = time.time() if now is None else now
        with self._lock:
            entry = self._items.get(key)
            if not entry:
                return None
            fetched_at = float(entry.get("fetched_at") or 0)
            if self.ttl_seconds > 0 and now - fetched_at > self.ttl_seconds:
                self._items.pop(key, None)
                self._dirty = True
                return None
            brand = str(entry.get("brand") or "").strip()
            return brand or None

    def put(self, asin: str, brand: str, marketplace: str = "US", now: Optional[float] = None) -> None:
        asin = (asin or "").strip().upper()
        brand = str(brand or "").strip()[:120]
        if not asin or not brand:
            return
        key = self.make_key(asin, marketplace)
        with self._lock:
            self._items[key] = {"brand": brand, "marketplace": (marketplace or "US").upper(),
                                "fetched_at": time.time() if now is None else now}
            self._dirty = True

    def save(self) -> bool:
        """把内存里的缓存原子写回磁盘；成功返回 True，失败 False（不抛异常）。"""
        with self._lock:
            if not self._dirty:
                return True
            if len(self._items) > MAX_ENTRIES:
                newest = sorted(self._items.items(), key=lambda kv: float(kv[1].get("fetched_at") or 0), reverse=True)
                self._items = dict(newest[:MAX_ENTRIES])
            payload = json.dumps({"version": 1, "items": self._items}, ensure_ascii=False, separators=(",", ":"))
            tmp_path = self.path.with_name(f"{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp_path.write_text(payload, encoding="utf-8")
                os.replace(tmp_path, self.path)
                self._dirty = False
                return True
            except Exception:  # noqa: BLE001  磁盘不可写不影响本次抓取结果
                try:
                    tmp_path.unlink(missing_ok=True)
                except Exception:  # noqa: BLE001
                    pass
                return False

    def clear(self) -> int:
        """清空内存条目并删除磁盘文件；返回清掉的条目数（磁盘删不掉也会先把内存清空）。"""
        with self._lock:
            n = len(self._items)
            self._items.clear()
            self._dirty = False
            self.load_error = ""
            try:
                self.path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001  删不掉文件不影响内存已清空
                pass
            return n

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {"path": str(self.path), "entries": len(self._items), "dirty": self._dirty,
                    "load_error": self.load_error, "ttl_seconds": self.ttl_seconds}
