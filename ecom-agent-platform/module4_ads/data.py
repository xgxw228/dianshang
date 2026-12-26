"""模块四 广告与经营 —— 数据加载：内置金样 + 本地 CSV / JSON 导入。"""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Optional

from module4_ads.diagnose import filter_facts
from module4_ads.models import AdFact

GOLDEN_PATH = Path(__file__).with_name("data") / "golden_ads.json"

ADS_CSV_COLUMNS = [
    "fact_id", "business_date", "campaign_id", "store_id", "sku",
    "keyword_text", "match_type", "search_term", "placement", "currency",
    "attribution_window_days", "impressions", "clicks", "attributed_orders",
    "spend_cents", "attributed_sales_cents", "observation_cutoff",
]

_CSV_REQUIRED = ["fact_id", "business_date", "campaign_id", "store_id", "sku", "spend_cents",
                 "attributed_sales_cents"]

ADS_CSV_TEMPLATE = (
    ",".join(ADS_CSV_COLUMNS) + "\n"
    "F-ADS-101,2026-12-01,C-ADS-DEMO,US-01,TEE-BK-M,kw-tee-mens-cotton,exact,"
    "men cotton tshirt,search-top,USD,7,10000,200,20,10000,80000,2026-12-10\n"
)

_INT_FIELDS = ["impressions", "clicks", "attributed_orders", "spend_cents", "attributed_sales_cents"]
_OPT_TEXT = ["keyword_text", "match_type", "search_term", "placement"]


def _blank_to_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s if s != "" else None


def _int_or_zero(value: Any) -> int:
    if value is None or str(value).strip() == "":
        return 0
    return int(str(value).strip()) if not isinstance(value, int) else value


def fact_from_dict(d: dict[str, Any]) -> AdFact:
    """dict → AdFact；文本空串转 None（自动投放 keyword/search_term 保持 null）。"""
    window = d.get("attribution_window_days")
    if window is None or str(window).strip() == "":
        window_val = None
    else:
        window_val = int(window)
    return AdFact(
        fact_id=str(d["fact_id"]),
        business_date=str(d["business_date"]),
        campaign_id=str(d["campaign_id"]),
        store_id=str(d.get("store_id") or ""),
        sku=str(d.get("sku") or ""),
        currency=str(d.get("currency") or "").strip(),
        attribution_window_days=window_val,
        keyword_text=_blank_to_none(d.get("keyword_text")),
        match_type=_blank_to_none(d.get("match_type")),
        search_term=_blank_to_none(d.get("search_term")),
        placement=_blank_to_none(d.get("placement")),
        impressions=_int_or_zero(d.get("impressions")),
        clicks=_int_or_zero(d.get("clicks")),
        attributed_orders=_int_or_zero(d.get("attributed_orders")),
        spend_cents=_int_or_zero(d.get("spend_cents")),
        attributed_sales_cents=_int_or_zero(d.get("attributed_sales_cents")),
        observation_cutoff=str(d.get("observation_cutoff") or "").strip(),
    )


class AdsDataset:
    """广告事实集合 + 元信息；筛选委托 diagnose.filter_facts，保证口径一致。"""

    def __init__(self, facts: list[AdFact], meta: Optional[dict[str, Any]] = None,
                 source: str = "外部导入") -> None:
        self.facts = facts
        self.meta = meta or {}
        self.source = source

    def campaigns(self) -> list[str]:
        return sorted({f.campaign_id for f in self.facts})

    def skus(self) -> list[str]:
        return sorted({f.sku for f in self.facts})

    def stores(self) -> list[str]:
        return sorted({f.store_id for f in self.facts})

    def currencies(self) -> list[str]:
        return sorted({f.currency for f in self.facts if f.currency})

    def windows(self) -> list[int]:
        return sorted({f.attribution_window_days for f in self.facts if f.attribution_window_days})

    def date_range(self) -> tuple[str, str]:
        dates = sorted(f.business_date for f in self.facts)
        return (dates[0], dates[-1]) if dates else ("", "")

    def filtered(self, **kwargs: Any) -> list[AdFact]:
        return filter_facts(self.facts, **kwargs)

    def by_id(self, fact_id: str) -> Optional[AdFact]:
        return next((f for f in self.facts if f.fact_id == fact_id), None)


def dataset_from_dict(raw: dict[str, Any], source: str = "JSON导入") -> AdsDataset:
    if not isinstance(raw, dict) or "facts" not in raw:
        raise ValueError("JSON 数据必须是包含 facts 数组的对象")
    facts = [fact_from_dict(x) for x in raw["facts"]]
    if not facts:
        raise ValueError("facts 为空：没有可分析的广告事实")
    return AdsDataset(facts, dict(raw.get("meta") or {}), source=source)


def load_golden() -> AdsDataset:
    raw = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    return dataset_from_dict(raw, source=f"内置金样 · {raw.get('meta', {}).get('dataset_name', '广告金样')}")


def parse_ads_csv(text: str) -> list[AdFact]:
    """解析广告事实 CSV（表头必须含必需列；缺失的归因窗口/币种保留为空，不补默认值）。"""
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if reader.fieldnames is None:
        raise ValueError("CSV 为空：缺少表头")
    fields = [f.strip() for f in reader.fieldnames]
    missing = [c for c in _CSV_REQUIRED if c not in fields]
    if missing:
        raise ValueError(f"广告 CSV 缺少必需列：{missing}")
    facts: list[AdFact] = []
    for i, row in enumerate(reader, start=2):
        row = {(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        if not any(row.values()):
            continue
        try:
            facts.append(fact_from_dict(row))
        except (KeyError, ValueError) as exc:
            raise ValueError(f"广告 CSV 第 {i} 行解析失败：{exc}") from exc
    if not facts:
        raise ValueError("广告 CSV 没有数据行")
    return facts


def load_uploaded(name: str, content: str | bytes) -> AdsDataset:
    """按文件名后缀导入：.json（含 facts 的结构）或 .csv（广告事实表）。"""
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig")
    lower = name.lower()
    if lower.endswith(".json"):
        raw = json.loads(content)
        return dataset_from_dict(raw, source=f"本地 JSON · {name}")
    if lower.endswith(".csv"):
        facts = parse_ads_csv(content)
        return AdsDataset(facts, {"dataset_name": name}, source=f"本地 CSV · {name}")
    raise ValueError("只支持 .json 或 .csv 文件（广告事实表模板见 ADS_CSV_TEMPLATE）")
