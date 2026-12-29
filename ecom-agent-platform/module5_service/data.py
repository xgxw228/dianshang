"""模块五 数据加载：内置金样（golden_service.json + knowledge.json）。"""
from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).with_name("data")
GOLDEN_PATH = DATA_DIR / "golden_service.json"
KNOWLEDGE_PATH = DATA_DIR / "knowledge.json"


@lru_cache(maxsize=1)
def _golden_raw() -> dict[str, Any]:
    with GOLDEN_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


@lru_cache(maxsize=1)
def _knowledge_raw() -> dict[str, Any]:
    with KNOWLEDGE_PATH.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def load_golden() -> dict[str, Any]:
    """返回金样的深拷贝，避免调用方修改污染缓存。"""
    return copy.deepcopy(_golden_raw())


def load_knowledge() -> dict[str, Any]:
    return copy.deepcopy(_knowledge_raw())


def as_of_default(data: dict[str, Any]) -> str:
    return str((data.get("meta") or {}).get("as_of") or "2026-12-10")
