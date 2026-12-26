"""模块二 供应链计划 —— CLI 金样演示（15.3：python -m module2_supply.cli）。

默认跑主场景：补货计算（净缺口 230 → 建议 240，货值 4800）→ 推荐 SUP-B → 建采购单（待审批）
→ 模拟采购经理批准 → resume 写 ERP（PO-2026-0001）→ 到货跟踪。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from module2_supply.control_plane import approve
from module2_supply.explain import explain_run
from module2_supply.orchestrator import resume_run, run_supply_chain, run_to_dict
from module2_supply.seed import AS_OF, DEMO_KEY, SCENARIOS, SKU, build_demo_store


def run_cli(scenario: str = "main", *, auto_approve: bool = True, role: str = "planner") -> dict:
    store = build_demo_store(scenario)
    store.autonomy = "半自动"
    run = run_supply_chain(store, sku_key=SKU, as_of=AS_OF, idempotency_key=DEMO_KEY, role=role)

    print(f"=== 场景：{SCENARIOS.get(scenario, scenario)} ===")
    print(f"运行 {run.run_id} 状态：{run.status}" + (f"（停止原因：{run.stop_reason}）" if run.stop_reason else ""))
    rep = run.replenishment or {}
    calc = rep.get("calculation") or {}
    if rep.get("outcome", {}).get("status") == "stopped":
        print("补货停止：" + rep["outcome"].get("message", ""))
    elif calc:
        print(f"补货：日均 {calc['daily_avg_sales']}，目标库存 {calc['target_stock']}，净缺口 {calc['net_gap']} "
              f"→ 建议 {calc['suggested_qty']} 件，货值 ¥{calc['cargo_value_cny']:,.2f}")
    if run.procurement:
        print("供应商：" + (run.procurement.get("reason") or ""))

    if run.status == "PENDING_APPROVAL" and auto_approve:
        po = store.orders[run.purchase_order["po_id"]]
        req = store.approvals[po.approval_id]
        for approver in req.required_approvers:
            approve(req, approver)
        print(f"审批单 {req.approval_id} 已由 {('、'.join(req.approved_by))} 批准 → {req.state}")
        run = resume_run(store, run_id=run.run_id, as_of=AS_OF, role=role)

    print(f"最终状态：{run.status}" + (f"（停止原因：{run.stop_reason}）" if run.stop_reason else ""))
    po_dict = run.purchase_order or {}
    if po_dict.get("erp_receipt"):
        print(f"ERP 回执：{po_dict['erp_receipt']['po_no']}（{po_dict['erp_receipt']['message']}）")
    if run.arrival:
        print(f"到货跟踪：ETA {run.arrival['eta']}，状态 {run.arrival['status']}")
    print("\n== 运行记录 JSON ==")
    print(json.dumps(run_to_dict(run), ensure_ascii=False, indent=2))
    print("\n== 自然语言解释 ==")
    print(explain_run(run))
    return run_to_dict(run)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="供应链计划 Agent CLI（金样场景）")
    parser.add_argument("--scenario", default="main", choices=list(SCENARIOS.keys()))
    parser.add_argument("--no-approve", action="store_true", help="不自动批准，停在待审批检查点")
    parser.add_argument("--role", default="planner", choices=["planner", "buyer", "viewer"])
    args = parser.parse_args(argv)
    try:
        run_cli(scenario=args.scenario, auto_approve=not args.no_approve, role=args.role)
    except Exception as exc:  # noqa: BLE001
        print(f"执行失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
