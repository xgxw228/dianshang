"""模块二 —— 金样种子数据（数字对齐 15.1.2 示例与 17.1 验收表）。

主场景 store-A_T恤_白_M，观察日 2026-09-16：
- 自然窗口最长 30 天，净销 330−30=300 → 日均 10
- 交期 20 + 安全 5 → 目标库存 250；现存 10 + FBA 5 + 有效在途 5(SH-001) = 20 → 净缺口 230
- 箱规 20（MOQ 60 是下限）→ ceil(230/20)*20 = 240 件；单价 20 → 货值 4800 元，审批路由 approval
- 供应商 SUP-B 单价高但交期最短 → 综合分第 1（ACC-013）；SUP-D 合规 pending 被硬过滤
- ERP 第一张单 PO-2026-0001（ACC-015）
"""
from __future__ import annotations

from dataclasses import replace

from module2_supply.models import (
    InventorySnapshot,
    InTransitShipment,
    ReplenishmentRule,
    SalesWindow,
    SkuMaster,
    Supplier,
)
from module2_supply.purchase import ERPStub
from module2_supply.repositories import SupplyChainStore

SKU = "store-A_T恤_白_M"
AS_OF = "2026-09-16"
DEMO_KEY = "demo-1"

SUPPLIERS: list[Supplier] = [
    Supplier("SUP-A", "义乌甲公司（低价·长交期）", 18.0, 30, 60, "ok", None),
    Supplier("SUP-B", "深圳乙公司（价高·短交期）", 20.0, 12, 60, "ok", None),
    Supplier("SUP-C", "广州丙公司（有质量备注）", 19.0, 25, 100, "ok", "近期批次质量波动"),
    Supplier("SUP-D", "宁波丁公司（合规待审）", 15.0, 20, 60, "pending", None),
]

ERP_MASTER = {"SUP-A", "SUP-B", "SUP-C"}

SCENARIOS: dict[str, str] = {
    "main": "主场景（金样：净缺口 230 → 建议 240，货值 4800，推荐 SUP-B）",
    "missing_sales": "停止条件：销量缺失（只剩活动窗口）",
    "negative_inventory": "停止条件：库存为负",
    "invalid_carton": "停止条件：箱规为 0",
    "budget_conflict": "停止条件：货值超预算",
    "idempotency_conflict": "停止条件：同幂等键换数量",
    "no_compliant_supplier": "停止条件：无合规供应商",
    "no_gap": "净缺口为 0：暂不补",
}


def _base_store() -> SupplyChainStore:
    store = SupplyChainStore()
    store.skus[SKU] = SkuMaster(sku_key=SKU, category="服装/T恤", carton=20, moq=60)
    store.sales_windows[SKU] = [
        SalesWindow(window_days=30, qty_sold=330, qty_cancelled=30, is_promo=False),  # 净 300 → 日均 10（被选中）
        SalesWindow(window_days=14, qty_sold=145, qty_cancelled=5, is_promo=False),   # 净 140 → 日均 10
        SalesWindow(window_days=7, qty_sold=120, qty_cancelled=0, is_promo=True),     # 活动峰值 → 剔除
    ]
    store.inventory[SKU] = InventorySnapshot(on_hand=10, fba=5, reserved=0, unavailable=0, snapshot_at=AS_OF)
    store.in_transit[SKU] = [
        InTransitShipment("SH-001", 5, "2026-09-25", True),   # 有效在途：confirmed 且早于目标到仓日 2026-10-06
        InTransitShipment("SH-001", 5, "2026-09-25", True),   # 货件号重复 → 去重
        InTransitShipment("SH-002", 8, "2026-10-20", True),   # 晚于目标到仓日 → 不抵扣
        InTransitShipment("SH-004", 7, "2026-09-20", False),  # 未确认 → 不抵扣
    ]
    store.rules[SKU] = ReplenishmentRule(
        lead_time_days=20, safety_days=5, moq=60, carton=20, unit_cost=20.0, budget=50_000.0,
    )
    store.suppliers[SKU] = list(SUPPLIERS)
    store.erp = ERPStub(ERP_MASTER)
    return store


def build_demo_store(scenario: str = "main") -> SupplyChainStore:
    if scenario not in SCENARIOS:
        raise ValueError(f"未知场景: {scenario}")
    store = _base_store()

    if scenario == "missing_sales":
        store.sales_windows[SKU] = [SalesWindow(window_days=7, qty_sold=120, qty_cancelled=0, is_promo=True)]
    elif scenario == "negative_inventory":
        store.inventory[SKU] = replace(store.inventory[SKU], on_hand=-5)
    elif scenario == "invalid_carton":
        store.rules[SKU] = replace(store.rules[SKU], carton=0)
    elif scenario == "budget_conflict":
        store.rules[SKU] = replace(store.rules[SKU], budget=1_000.0)
    elif scenario == "idempotency_conflict":
        store.drafts[DEMO_KEY] = {
            "idempotency_key": DEMO_KEY, "sku_key": SKU, "as_of": AS_OF,
            "suggested_qty": 999, "cargo_value_cny": 19980.0,
            "approval_route": "approval", "created_at": "2026-09-15T10:00:00",
        }
    elif scenario == "no_compliant_supplier":
        store.suppliers[SKU] = [replace(s, compliance="pending") for s in store.suppliers[SKU]]
    elif scenario == "no_gap":
        # 库存充足：现存 300 件 → 目标 250 → 净缺口 0
        store.inventory[SKU] = replace(store.inventory[SKU], on_hand=300)
    return store
