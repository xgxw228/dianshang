"""模块一 —— 用户手动录入的真实供应商报价（非爬取，不触碰 1688 反爬）。

1688 / Alibaba 有反爬，既定规则是不处理、不绕过、不换源；真实报价改由用户
通过表单或 CSV 录入，标注「用户录入（非爬取）」，送入供应链计划时优先于演示兜底。
"""
from __future__ import annotations

import csv
import io
from typing import Any, Optional

from module1_research.common import to_usd


def validate_manual_quote(raw: dict[str, Any]) -> dict[str, Any]:
    """校验单条手动报价并标准化；缺名称 / 非法价格等直接抛 ValueError（不编默认值）。"""
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("供应商名称不能为空")
    try:
        price = float(raw.get("price"))
    except (TypeError, ValueError) as exc:
        raise ValueError("单价必须是数字") from exc
    if price <= 0:
        raise ValueError("单价必须大于 0")
    moq_raw = raw.get("min_order_qty", raw.get("moq", 1))
    if moq_raw in (None, ""):
        moq_raw = 1
    try:
        moq = int(float(moq_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("MOQ 必须是整数") from exc
    if moq < 1:
        raise ValueError("MOQ 必须 >= 1")
    lead_raw = raw.get("lead_time_days", raw.get("lead_time", ""))
    lead: Optional[int] = None
    if lead_raw not in (None, "", 0, "0"):
        try:
            lead = int(float(lead_raw))
        except (TypeError, ValueError) as exc:
            raise ValueError("交期必须是整数天") from exc
        if lead <= 0:
            raise ValueError("交期必须 > 0（不填可留空）")
    url = str(raw.get("product_url") or raw.get("url") or "").strip()[:300]
    platform = str(raw.get("platform") or "1688").strip()[:30] or "1688"
    return {
        "name": name[:80],
        "platform": platform,
        "price": round(price, 2),
        "min_order_qty": moq,
        "lead_time_days": lead,
        "product_url": url,
        "source": "用户录入（非爬取）",
    }


def parse_manual_quotes_csv(text: str) -> list[dict[str, Any]]:
    """解析手动报价 CSV（表头至少含 name, price；可选 moq/min_order_qty、lead_time_days、url/product_url、platform）。"""
    if not text or not text.strip():
        raise ValueError("CSV 内容为空")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("CSV 缺少表头（至少需要 name,price）")
    headers = {h.strip().lower() for h in reader.fieldnames if h}
    if "name" not in headers or "price" not in headers:
        raise ValueError("CSV 表头至少需要 name 和 price 两列")
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(reader, start=2):
        clean = {(k or "").strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        if not any(str(v or "").strip() for v in clean.values()):
            continue
        try:
            out.append(validate_manual_quote(clean))
        except ValueError as exc:
            raise ValueError(f"第 {idx} 行：{exc}") from exc
    if not out:
        raise ValueError("CSV 没有有效数据行")
    return out


def manual_quote_cost_usd(quotes: list[dict[str, Any]]) -> Optional[float]:
    """手动报价中的最低单价（CNY）按当前汇率折 USD；无有效报价返回 None（不按 0）。"""
    prices = []
    for q in quotes or []:
        try:
            p = float(q.get("price"))
        except (TypeError, ValueError):
            continue
        if p > 0:
            prices.append(p)
    if not prices:
        return None
    return to_usd(min(prices), "CNY")
