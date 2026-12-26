"""模块四 广告与经营 —— 服务层（供 Streamlit / CLI / 测试共用）。"""
from __future__ import annotations

from typing import Any, Optional

from module2_supply.repositories import SupplyChainStore
from module4_ads.boundary import AdsActionCenter, approval_view, boundary_demo
from module4_ads.data import AdsDataset
from module4_ads.diagnose import dimension_rows, drill_down
from module4_ads.experiment import all_modes, demo_experiment, design_experiment, mode_decision
from module4_ads.metrics import funnel_metrics, group_facts, weighted_across_rows


def _filters(date_from=None, date_to=None, store_id=None, campaign_id=None,
             sku=None, window_days=None, currency=None) -> dict[str, Any]:
    return {"date_from": date_from, "date_to": date_to, "store_id": store_id,
            "campaign_id": campaign_id, "sku": sku, "window_days": window_days,
            "currency": currency}


def summary_view(
    dataset: AdsDataset,
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    sku: Optional[str] = None,
) -> dict[str, Any]:
    """按 币种 + 归因窗口 分组的合计指标 + 被阻断记录（窗口/币种缺失）。"""
    facts = dataset.filtered(date_from=date_from, date_to=date_to, store_id=store_id,
                             campaign_id=campaign_id, sku=sku)
    grouped = group_facts(facts)
    return {
        "groups": grouped["groups"],
        "blocked": grouped["blocked"],
        "blocked_count": grouped["blocked_count"],
        "scope_facts": len(facts),
        "note": grouped["note"],
        "dataset": dataset.source,
    }


def dimension_view(
    dataset: AdsDataset,
    dimension: str,
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    sku: Optional[str] = None,
    window_days: Optional[int] = None,
    currency: Optional[str] = None,
) -> dict[str, Any]:
    return dimension_rows(
        dataset.facts, dimension, date_from=date_from, date_to=date_to, store_id=store_id,
        campaign_id=campaign_id, sku=sku, window_days=window_days, currency=currency,
    )


def drill_view(
    dataset: AdsDataset,
    campaign_id: str,
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    sku: Optional[str] = None,
    window_days: Optional[int] = None,
    currency: Optional[str] = None,
) -> dict[str, Any]:
    """异常活动下钻：保持原筛选条件，逐级 keywords → search-terms → placement。"""
    return drill_down(
        dataset.facts, campaign_id=campaign_id, date_from=date_from, date_to=date_to,
        store_id=store_id, sku=sku, window_days=window_days, currency=currency,
    )


def classroom_view() -> dict[str, Any]:
    """FR-057 / FR-058 课堂数字：漏斗指标 + 两行加权合计 vs 行均值。"""
    funnel = funnel_metrics(10000, 200, 20, 10000, 80000)
    rows = [
        {"label": "行 A", "currency": "USD", "attribution_window_days": 7,
         "spend_cents": 10000, "attributed_sales_cents": 80000},
        {"label": "行 B", "currency": "USD", "attribution_window_days": 7,
         "spend_cents": 2500, "attributed_sales_cents": 5000},
    ]
    weighted = weighted_across_rows(rows)
    return {"funnel": funnel, "weighted": weighted, "rows": rows}


def experiment_view(mode: str = "精品", payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    if payload is not None:
        return design_experiment(payload)
    return demo_experiment(mode)


def modes_view() -> list[dict[str, Any]]:
    return all_modes()


def mode_view(mode: str) -> dict[str, Any]:
    return mode_decision(mode)


def boundary_view() -> dict[str, Any]:
    return {
        "cases": boundary_demo(),
        "boundary_rules": [
            "拒绝归因窗口或币种缺失的合计",
            "样本不足时拒绝断言搜索词无效，改给继续观察 + 预算上限（风险约束，非统计结论）",
            "拒绝未经批准修改竞价、预算或否定词（ADS-003）",
            "Agent 只产出建议单与审批记录，不执行外部广告修改",
        ],
    }


def new_action_center() -> tuple[SupplyChainStore, AdsActionCenter]:
    """独立内存仓储 + 广告动作中心（复用模块二控制面；与模块二页面可共享同一 store）。"""
    store = SupplyChainStore()
    return store, AdsActionCenter(store)


__all__ = [
    "summary_view", "dimension_view", "drill_view", "classroom_view", "experiment_view",
    "modes_view", "mode_view", "boundary_view", "approval_view", "new_action_center",
    "_filters",
]
