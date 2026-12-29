"""后端公共小工具：把模块数据转成可展示的表格块。"""
from __future__ import annotations

import json
from typing import Any, Iterable, Optional

from . import blocks as B

DEFAULT_LABELS = {
    "name": "名称", "price": "单价", "currency": "币种", "min_order_qty": "MOQ", "moq": "MOQ",
    "lead_time_days": "交期(天)", "lead_time": "交期(天)", "platform": "平台", "product_url": "链接",
    "store_rating": "店铺评分", "total_revenue": "90 天成交额", "quality_note": "质量备注",
    "keyword": "关键词", "source": "来源", "created_at": "时间", "asin": "ASIN", "title": "标题",
    "rating": "评分", "review_count": "评论数", "bsr": "BSR", "estimated_sales": "预估销量(月)",
    "brand": "品牌", "listing_quality_score": "Listing 质量分", "price_value": "价格",
}


def cell(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "是" if v else "否"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def auto_table(rows: Iterable[dict[str, Any]], *, columns: Optional[list[str]] = None,
               labels: Optional[dict[str, str]] = None, link_keys: Iterable[str] = ("product_url",),
               hide: Iterable[str] = (), empty: Optional[str] = None, max_height: Optional[int] = None) -> dict[str, Any]:
    rows = list(rows or [])
    label_map = dict(DEFAULT_LABELS)
    if labels:
        label_map.update(labels)
    hidden = set(hide)
    keys: list[str] = []
    if columns:
        keys = [k for k in columns if k not in hidden]
    else:
        for r in rows:
            for k in r.keys():
                if k not in hidden and k not in keys:
                    keys.append(k)
    links = set(link_keys)
    cols = []
    for k in keys:
        c: dict[str, Any] = {"key": k, "label": label_map.get(k, k)}
        if k in links:
            c["link"] = True
        cols.append(c)
    out_rows = [{k: cell(r.get(k)) for k in keys} for r in rows]
    return B.table(cols, out_rows, empty=empty, max_height=max_height)
