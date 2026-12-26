"""模块二 供应链计划 —— 数据对象（对应 14.1.2）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass(frozen=True)
class SkuMaster:
    sku_key: str
    category: str
    carton: int
    moq: int


@dataclass(frozen=True)
class SalesWindow:
    window_days: int
    qty_sold: int
    qty_cancelled: int
    is_promo: bool = False

    @property
    def net_qty(self) -> int:
        return self.qty_sold - self.qty_cancelled


@dataclass(frozen=True)
class InventorySnapshot:
    on_hand: int
    fba: int
    reserved: int = 0
    unavailable: int = 0
    snapshot_at: str = ""


@dataclass(frozen=True)
class InTransitShipment:
    shipment_id: str
    qty: int
    eta_available: str  # ISO 日期，预计可售日
    confirmed: bool = True


@dataclass(frozen=True)
class ReplenishmentRule:
    lead_time_days: int
    safety_days: int
    moq: int
    carton: int
    unit_cost: float
    budget: float
    season_end: Optional[str] = None


@dataclass(frozen=True)
class Supplier:
    supplier_id: str
    name: str
    price: float
    lead_time_days: int
    moq: int
    compliance: str = "ok"
    quality_note: Optional[str] = None


@dataclass(frozen=True)
class ErpReceipt:
    po_no: str
    confirmed: bool
    message: str


@dataclass
class PurchaseOrder:
    po_id: str
    sku_key: str
    supplier_id: str
    qty: int
    unit_price: float
    total: float
    idempotency_key: str
    status: str = "pending_approval"  # pending_approval / confirmed / rejected / failed
    approval_id: Optional[str] = None
    erp_receipt: Optional[ErpReceipt] = None
    created_at: str = ""
    order_date: str = ""  # ERP 写入日（审批通过后的执行日）


@dataclass
class ApprovalRequest:
    approval_id: str
    intent_id: str
    object_ref: str
    required_approvers: list[str]
    state: str = "DRAFT"  # DRAFT / PENDING / APPROVED / REJECTED / EXECUTED
    approved_by: list[str] = field(default_factory=list)
    rejected_by: Optional[str] = None


@dataclass
class LedgerRecord:
    record_id: str
    action_type: str
    object_ref: str
    risk_level: str
    outcome: str
    approval_id: Optional[str]
    idempotency_key: Optional[str]
    policy_version: str
    created_at: str


@dataclass
class ArrivalInfo:
    eta: str
    status: str  # scheduled / arrived


@dataclass
class SupplyChainRun:
    run_id: str
    sku_key: str
    as_of: str
    status: str  # RUNNING / PENDING_APPROVAL / COMPLETED / STOPPED / FAILED
    replenishment: Optional[dict] = None
    procurement: Optional[dict] = None
    purchase_order: Optional[dict] = None
    approval: Optional[dict] = None
    arrival: Optional[dict] = None
    stop_reason: Optional[str] = None
    checkpoint: Optional[dict] = None
