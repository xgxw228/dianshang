"""模块二 —— 到货跟踪（FR-037）：ETA = 下单日 + 供应商交期；观察日 ≥ ETA 则 arrived。"""
from __future__ import annotations

from datetime import date, timedelta

from module2_supply.models import ArrivalInfo, PurchaseOrder, Supplier


def track_arrival(po: PurchaseOrder, supplier: Supplier, as_of: str) -> ArrivalInfo:
    order_date = date.fromisoformat(po.order_date or po.created_at[:10])
    eta = order_date + timedelta(days=supplier.lead_time_days)
    status = "arrived" if date.fromisoformat(as_of) >= eta else "scheduled"
    return ArrivalInfo(eta=eta.isoformat(), status=status)
