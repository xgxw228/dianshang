"""模块二 —— 端到端编排与检查点恢复（FR-034 / FR-035）。

Web 与测试都从 run_supply_chain / resume_run 进入，内部依次是：
补货决策 → 供应商选择 → 采购订单 + 审批 → （审批通过后 resume）ERP 写入 → 到货跟踪。
任一环节停止/失败则短路；审批未完成时落检查点、状态保持 PENDING_APPROVAL。
"""
from __future__ import annotations

from typing import Any

from module2_supply import rbac
from module2_supply import replenishment as replenishment_mod
from module2_supply import suppliers as suppliers_mod
from module2_supply.control_plane import AutonomyLevel
from module2_supply.models import SupplyChainRun
from module2_supply.purchase import (
    approval_to_dict,
    create_purchase_order,
    execute_purchase_order,
    mark_purchase_order_rejected,
    po_to_dict,
)
from module2_supply.repositories import SupplyChainStore, now_iso
from module2_supply.tracking import track_arrival


def run_to_dict(run: SupplyChainRun) -> dict:
    return {
        "run_id": run.run_id, "sku_key": run.sku_key, "as_of": run.as_of,
        "status": run.status, "replenishment": run.replenishment,
        "procurement": run.procurement, "purchase_order": run.purchase_order,
        "approval": run.approval, "arrival": run.arrival,
        "stop_reason": run.stop_reason, "checkpoint": run.checkpoint,
    }


def run_supply_chain(
    store: SupplyChainStore, *, sku_key: str, as_of: str, idempotency_key: str, role: str
) -> SupplyChainRun:
    rbac.require(role, "run")

    run = SupplyChainRun(run_id=f"RUN-{store.next_seq('run'):04d}", sku_key=sku_key, as_of=as_of, status="RUNNING")
    store.runs[run.run_id] = run

    # 1) 补货数量决策（含停止条件、在途抵扣、幂等）
    rep = replenishment_mod.run_replenishment(store, sku_key=sku_key, as_of=as_of, idempotency_key=idempotency_key)
    run.replenishment = rep
    if rep["outcome"]["status"] == "stopped":
        run.status = "STOPPED"
        run.stop_reason = rep["outcome"]["stop_reason"]
        store.append_ledger(action_type="supply_chain.run", object_ref=run.run_id, risk_level="LOW",
                            outcome=f"stopped:{run.stop_reason}", idempotency_key=idempotency_key)
        return run

    calc = rep["calculation"]
    if calc["suggested_qty"] <= 0:
        run.status = "COMPLETED"  # 净缺口为 0：暂不补，主链路正常结束
        store.append_ledger(action_type="supply_chain.run", object_ref=run.run_id, risk_level="LOW",
                            outcome="completed:no_gap", idempotency_key=idempotency_key)
        return run

    # 2) 供应商选择（合规过滤 + 加权评分 + 推荐理由）
    ranking = suppliers_mod.rank_suppliers(store.suppliers.get(sku_key, []))
    if not ranking["ranked"]:
        run.status = "STOPPED"
        run.stop_reason = "no_compliant_supplier"
        run.procurement = {"supplier": None, "reason": ranking["reason"], "ranked": [], "excluded": ranking["excluded"]}
        store.append_ledger(action_type="supply_chain.run", object_ref=run.run_id, risk_level="LOW",
                            outcome="stopped:no_compliant_supplier", idempotency_key=idempotency_key)
        return run

    rec = suppliers_mod.build_recommendation(ranking["ranked"], ranking["excluded"])
    run.procurement = {"supplier": rec["supplier"], "reason": rec["reason"],
                       "ranked": ranking["ranked"], "excluded": ranking["excluded"]}
    best: dict[str, Any] = rec["supplier"]

    # 3) 采购订单 + 审批（写操作：一律审批）
    po = create_purchase_order(
        store, sku_key=sku_key, supplier_id=best["supplier_id"], qty=calc["suggested_qty"],
        unit_price=best["price"], idempotency_key=idempotency_key,
    )
    req = store.approvals[po.approval_id]
    run.purchase_order = po_to_dict(po)
    run.approval = approval_to_dict(req)
    run.checkpoint = {"stage": "awaiting_approval", "po_id": po.po_id, "approval_id": req.approval_id,
                      "sku_key": sku_key, "saved_at": now_iso()}
    run.status = "PENDING_APPROVAL"
    return run


def resume_run(store: SupplyChainStore, *, run_id: str, as_of: str, role: str) -> SupplyChainRun:
    """FR-035：审批未完成保持 PENDING_APPROVAL；通过后写 ERP 并跟踪到货；驳回则 FAILED。"""
    rbac.require(role, "resume")
    run = store.runs.get(run_id)
    if run is None:
        raise ValueError(f"运行记录 {run_id} 不存在")
    if run.status != "PENDING_APPROVAL":
        return run

    po = store.orders[run.purchase_order["po_id"]]
    req = store.approvals[po.approval_id]

    if req.state in ("DRAFT", "PENDING"):
        return run  # 审批未完成：保持 PENDING_APPROVAL

    if req.state == "REJECTED":
        mark_purchase_order_rejected(store, po)
        run.purchase_order = po_to_dict(po)
        run.approval = approval_to_dict(req)
        run.status = "FAILED"
        run.stop_reason = "approval_rejected"
        return run

    if req.state == "APPROVED":
        receipt = execute_purchase_order(store, po, as_of)
        run.purchase_order = po_to_dict(po)
        run.approval = approval_to_dict(req)
        if receipt.confirmed:
            supplier = next(s for s in store.suppliers[po.sku_key] if s.supplier_id == po.supplier_id)
            arrival = track_arrival(po, supplier, as_of)
            run.arrival = {"eta": arrival.eta, "status": arrival.status}
            run.checkpoint = {"stage": "completed", "po_id": po.po_id, "sku_key": po.sku_key, "saved_at": now_iso()}
            run.status = "COMPLETED"
        else:
            run.status = "FAILED"
            run.stop_reason = receipt.message
        return run

    return run
