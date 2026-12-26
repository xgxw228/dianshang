"""模块二 供应链计划 —— 内存仓储（不接真实数据库，按 6.2/18 约定打桩）。"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from module2_supply.models import (
    ApprovalRequest,
    InventorySnapshot,
    InTransitShipment,
    LedgerRecord,
    PurchaseOrder,
    ReplenishmentRule,
    SalesWindow,
    SkuMaster,
    Supplier,
    SupplyChainRun,
)


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


class SupplyChainStore:
    """一次运行用到的全部数据都在这里（内存），由 seed.build_demo_store 装配。"""

    def __init__(self) -> None:
        self.skus: dict[str, SkuMaster] = {}
        self.sales_windows: dict[str, list[SalesWindow]] = {}
        self.inventory: dict[str, InventorySnapshot] = {}
        self.in_transit: dict[str, list[InTransitShipment]] = {}
        self.rules: dict[str, ReplenishmentRule] = {}
        self.suppliers: dict[str, list[Supplier]] = {}

        self.drafts: dict[str, dict[str, Any]] = {}          # idempotency_key -> 补货草稿
        self.approvals: dict[str, ApprovalRequest] = {}
        self.orders: dict[str, PurchaseOrder] = {}
        self.orders_by_key: dict[str, str] = {}              # idempotency_key -> po_id
        self.ledger: list[LedgerRecord] = []
        self.runs: dict[str, SupplyChainRun] = {}
        self.counters: dict[str, int] = {}
        self.erp: Any = None                                 # ERPStub，由 seed 装配

        # 策略配置：默认「半自动」、当前策略版本（FR-038/039 先落字段，开关界面后补）
        self.autonomy: str = "半自动"
        self.policy_version: str = "policy-2026.12-v1"

    def next_seq(self, name: str) -> int:
        self.counters[name] = self.counters.get(name, 0) + 1
        return self.counters[name]

    def append_ledger(
        self,
        *,
        action_type: str,
        object_ref: str,
        risk_level: str,
        outcome: str,
        approval_id: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> LedgerRecord:
        rec = LedgerRecord(
            record_id=f"LED-{self.next_seq('ledger'):04d}",
            action_type=action_type,
            object_ref=object_ref,
            risk_level=risk_level,
            outcome=outcome,
            approval_id=approval_id,
            idempotency_key=idempotency_key,
            policy_version=self.policy_version,
            created_at=now_iso(),
        )
        self.ledger.append(rec)
        return rec
