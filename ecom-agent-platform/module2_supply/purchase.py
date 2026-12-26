"""模块二 —— 采购订单创建 / 审批流转 / ERP 写入打桩（FR-027 / FR-028 / FR-029）。

- 采购单不可撤销（reversibility=false），必然走审批（写操作更严，8.2.9）
- ERP 打桩（FR-028）：供应商须在 ERP 主数据中；数量 ≤ 0 拒绝；同幂等键只生成一次 PO 号
"""
from __future__ import annotations

from module2_supply import control_plane
from module2_supply.control_plane import (
    APPROVERS,
    ActionType,
    IllegalTransition,
    PolicyDenied,
    decide,
    mark_executed,
    risk_level_for_value,
    submit,
)
from module2_supply.models import ApprovalRequest, ErpReceipt, PurchaseOrder
from module2_supply.repositories import SupplyChainStore, now_iso


class ERPStub:
    """ERP 写入打桩：只在内存里发 PO 号，不接真实 ERP。"""

    def __init__(self, master_supplier_ids: set[str], po_prefix: str = "PO-2026-"):
        self.master_supplier_ids = set(master_supplier_ids)
        self.po_prefix = po_prefix
        self._seq = 0
        self._by_key: dict[str, ErpReceipt] = {}

    def create_purchase_order(
        self, *, sku_key: str, supplier_id: str, qty: int, unit_price: float, idempotency_key: str
    ) -> ErpReceipt:
        # 同幂等键：只生成一次 PO 号，重复调用返回同一回执
        if idempotency_key in self._by_key:
            return self._by_key[idempotency_key]
        if supplier_id not in self.master_supplier_ids:
            return ErpReceipt(po_no="", confirmed=False, message=f"供应商 {supplier_id} 不在 ERP 主数据中，拒绝")
        if qty <= 0:
            return ErpReceipt(po_no="", confirmed=False, message="采购数量非法（≤ 0），拒绝")
        self._seq += 1
        receipt = ErpReceipt(po_no=f"{self.po_prefix}{self._seq:04d}", confirmed=True, message="ERP 已受理")
        self._by_key[idempotency_key] = receipt
        return receipt


def _approval_to_dict(req: ApprovalRequest) -> dict:
    return {
        "approval_id": req.approval_id,
        "object_ref": req.object_ref,
        "required_approvers": list(req.required_approvers),
        "approved_by": list(req.approved_by),
        "rejected_by": req.rejected_by,
        "state": req.state,
    }


def po_to_dict(po: PurchaseOrder) -> dict:
    return {
        "po_id": po.po_id,
        "sku_key": po.sku_key,
        "supplier_id": po.supplier_id,
        "qty": po.qty,
        "unit_price": po.unit_price,
        "total": po.total,
        "idempotency_key": po.idempotency_key,
        "status": po.status,
        "approval_id": po.approval_id,
        "erp_receipt": None if po.erp_receipt is None else {
            "po_no": po.erp_receipt.po_no,
            "confirmed": po.erp_receipt.confirmed,
            "message": po.erp_receipt.message,
        },
        "created_at": po.created_at,
        "order_date": po.order_date,
    }


def create_purchase_order(
    store: SupplyChainStore, *, sku_key: str, supplier_id: str, qty: int,
    unit_price: float, idempotency_key: str,
) -> PurchaseOrder:
    """FR-027：建采购单 + 策略判定 + 生成审批单（PENDING）。同键重复调用返回同一张单。"""
    if not idempotency_key:
        raise ValueError("缺少幂等键（idempotency_key）")

    existing_id = store.orders_by_key.get(idempotency_key)
    if existing_id is not None:
        po = store.orders[existing_id]
        if (po.sku_key, po.supplier_id, po.qty, po.unit_price) == (sku_key, supplier_id, qty, unit_price):
            return po
        raise ValueError(f"幂等键 {idempotency_key} 已被另一张采购单 {existing_id} 使用（商品/供应商/数量/单价不一致）")

    total = round(qty * unit_price, 2)
    verdict = decide(ActionType.PURCHASE_ORDER, total, store.autonomy)
    if verdict["decision"] == "deny":
        raise PolicyDenied(f"策略判定 deny：{verdict['reason']}")

    approval_id = f"AP-{store.next_seq('approval'):04d}"
    po_id = f"PO-REQ-{store.next_seq('po_req'):04d}"
    req = ApprovalRequest(
        approval_id=approval_id,
        intent_id=f"INT-{store.next_seq('intent'):04d}",
        object_ref=po_id,
        required_approvers=list(APPROVERS.get(verdict["decision"], [])),
    )
    submit(req)  # DRAFT → PENDING
    store.approvals[approval_id] = req

    po = PurchaseOrder(
        po_id=po_id, sku_key=sku_key, supplier_id=supplier_id, qty=qty,
        unit_price=unit_price, total=total, idempotency_key=idempotency_key,
        status="pending_approval", approval_id=approval_id, created_at=now_iso(),
    )
    store.orders[po_id] = po
    store.orders_by_key[idempotency_key] = po_id

    store.append_ledger(
        action_type="purchase_order.create", object_ref=po_id,
        risk_level=verdict["risk"], outcome="pending_approval",
        approval_id=approval_id, idempotency_key=idempotency_key,
    )
    return po


def execute_purchase_order(store: SupplyChainStore, po: PurchaseOrder, as_of: str) -> ErpReceipt:
    """审批通过后写 ERP（FR-028/029）：未批准不允许写入（状态机拦截）。"""
    req = store.approvals[po.approval_id]
    if req.state != "APPROVED":
        raise IllegalTransition(f"审批单 {req.approval_id} 状态为 {req.state}，未批准不能写 ERP")

    receipt = store.erp.create_purchase_order(
        sku_key=po.sku_key, supplier_id=po.supplier_id, qty=po.qty,
        unit_price=po.unit_price, idempotency_key=po.idempotency_key,
    )
    po.erp_receipt = receipt
    if receipt.confirmed:
        po.status = "confirmed"
        po.order_date = as_of
        mark_executed(req)  # APPROVED → EXECUTED
        outcome = "confirmed"
    else:
        po.status = "failed"
        outcome = "erp_rejected"
    store.append_ledger(
        action_type="erp.write", object_ref=po.po_id,
        risk_level=risk_level_for_value(po.total), outcome=outcome,
        approval_id=req.approval_id, idempotency_key=po.idempotency_key,
    )
    return receipt


def mark_purchase_order_rejected(store: SupplyChainStore, po: PurchaseOrder) -> None:
    po.status = "rejected"
    store.append_ledger(
        action_type="purchase_order.reject", object_ref=po.po_id,
        risk_level=risk_level_for_value(po.total), outcome="rejected",
        approval_id=po.approval_id, idempotency_key=po.idempotency_key,
    )


def approval_to_dict(req: ApprovalRequest) -> dict:
    return _approval_to_dict(req)
