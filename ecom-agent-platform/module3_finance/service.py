"""模块三 利润与对账 —— 服务层（供 Streamlit / CLI / 测试共用）。"""
from __future__ import annotations

from typing import Any, Optional

from module3_finance.bridge import (
    aggregate_bridges,
    compute_bridge,
    four_calibers,
    online_caliber_penetration,
    sensitivity_analysis,
)
from module3_finance.data import FinanceDataset
from module3_finance.reconcile import (
    build_differences,
    fee_dispute_evidence,
    match_reconciliation,
    sort_differences,
)
from module3_finance.refunds import refund_cost_handling


def bridge_view(dataset: FinanceDataset, sku: str, date_from: Optional[str] = None,
                date_to: Optional[str] = None) -> dict[str, Any]:
    """某 SKU + 日期区间的利润桥：逐单 + 合计。"""
    orders = dataset.orders_for(sku, date_from, date_to)
    bridges = [compute_bridge(o) for o in orders]
    agg = aggregate_bridges(bridges)
    return {"orders": orders, "bridges": bridges, "aggregate": agg}


def reconcile_view(dataset: FinanceDataset, period: Optional[str] = None) -> dict[str, Any]:
    """结算对账：匹配 → 差异表 → 排序 → 费用争议证据清单。"""
    orders = [o for o in dataset.orders if period is None or o.period == period]
    settlements = [s for s in dataset.settlements if period is None or s.period == period]
    match = match_reconciliation(orders, settlements)
    diffs = sort_differences(build_differences(match, dataset.orders_by_no()))
    for d in diffs:
        if d.get("transaction_type") in ("platform_fee", "fulfillment_fee", "ad_fee"):
            d["dispute"] = fee_dispute_evidence(d)
    return {"match": match, "differences": diffs,
            "counts": match["counts"]}


def sensitivity_view(bridge: Any, delta_cents: int = 5000) -> dict[str, Any]:
    return sensitivity_analysis(bridge, delta_cents=delta_cents)


def penetration_example() -> dict[str, Any]:
    """FR-047 示例：线上报表口径与管理口径的差异说明（数字为教学示例）。"""
    return online_caliber_penetration(
        online_net_settlement_cents=76000, online_cogs_usd_cents=20000,
        missing_detail_count=3, missing_order_nos=["SO-202611-0016", "SO-202611-0142", "SO-202612-0009"],
    )


def refund_view(dataset: FinanceDataset) -> list[dict[str, Any]]:
    return [refund_cost_handling(r) for r in dataset.refunds]


__all__ = [
    "bridge_view", "reconcile_view", "sensitivity_view", "penetration_example",
    "refund_view", "four_calibers",
]
