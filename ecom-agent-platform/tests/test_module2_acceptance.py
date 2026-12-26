"""模块二验收测试（对齐 17.1 验收表 ACC-011 ~ ACC-019、ACC-024 ~ ACC-026）。

运行：python -X utf8 -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest

from module2_supply import rbac, replenishment, seed
from module2_supply import suppliers as supplier_mod
from module2_supply.control_plane import (
    ActionType,
    AutonomyLevel,
    IllegalTransition,
    PolicyDenied,
    approve,
    decide,
    mark_executed,
    reject,
    submit,
)
from module2_supply.models import ApprovalRequest
from module2_supply.orchestrator import resume_run, run_supply_chain
from module2_supply.purchase import ERPStub, create_purchase_order, execute_purchase_order
from module2_supply.tracking import track_arrival


class ReplenishmentGoldenTest(unittest.TestCase):
    """ACC-011 主场景：净缺口 230 → 建议 240；货值 4800；审批路由 approval。"""

    def test_golden_numbers(self):
        s = seed.build_demo_store()
        rep = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY)
        c, o = rep["calculation"], rep["outcome"]

        self.assertEqual(c["daily_avg_sales"], 10.0)
        self.assertEqual(c["window_used"]["window_days"], 30)   # 取最长自然窗口，活动窗口剔除
        self.assertEqual(c["target_stock"], 250.0)              # 10 × (20 + 5)
        self.assertEqual(c["effective_in_transit"], 5)          # 去重 + confirmed + 不晚于目标到仓日
        self.assertEqual(c["net_gap"], 230.0)                   # 250 − 10 − 5 − 5
        self.assertEqual(c["suggested_qty"], 240)               # ceil(230 / 20) × 20，MOQ 60 是下限不起作用
        self.assertEqual(c["cargo_value_cny"], 4800.0)          # 240 × 20
        self.assertEqual(c["target_arrival_date"], "2026-10-06")
        self.assertEqual(o["status"], "ok")
        self.assertEqual(o["approval_route"], "approval")
        # 何时补（第 7 问裁定）：净缺口 > 0 立即补；ETA 晚于断货日标风险
        self.assertEqual(c["suggested_order_date"], "2026-09-16")
        self.assertEqual(c["available_days"], 2.0)              # (10 + 5 + 5) / 10
        self.assertEqual(c["stockout_date"], "2026-09-18")
        self.assertTrue(c["stockout_risk"])

    def test_in_transit_rules(self):
        s = seed.build_demo_store()
        rep = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY)
        detail = rep["calculation"]["in_transit_detail"]
        counted = [d for d in detail if d["counted"]]
        self.assertEqual([d["shipment_id"] for d in counted], ["SH-001"])
        self.assertEqual(len(detail), 4)                        # 重复的 SH-001 出现在明细里但不计入
        notes = " ".join(d["note"] for d in detail)
        self.assertIn("去重", notes)
        self.assertIn("未确认", notes)
        self.assertIn("晚于目标到仓日", notes)

    def test_no_gap_pause(self):
        s = seed.build_demo_store("no_gap")
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        self.assertEqual(run.status, "COMPLETED")
        self.assertEqual(run.replenishment["calculation"]["suggested_qty"], 0)
        self.assertEqual(len(s.orders), 0)                      # 暂不补：不建采购单

    def test_draft_idempotent_repeat(self):
        s = seed.build_demo_store()
        first = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="K-1")
        second = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="K-1")
        self.assertFalse(first["outcome"]["duplicated"])
        self.assertTrue(second["outcome"]["duplicated"])
        self.assertEqual(first["outcome"]["draft"]["suggested_qty"], second["outcome"]["draft"]["suggested_qty"])
        self.assertEqual(len(s.drafts), 1)


class StopConditionsTest(unittest.TestCase):
    """ACC-012 停止条件：6 类金样，遇阻即停并给出原因。"""

    def test_exactly_six_reason_codes(self):
        self.assertEqual(set(replenishment.STOP_REASONS), {
            "missing_sales", "negative_inventory", "invalid_carton",
            "budget_conflict", "idempotency_conflict", "no_compliant_supplier",
        })

    def test_replenishment_stops(self):
        cases = {
            "missing_sales": "missing_sales",
            "negative_inventory": "negative_inventory",
            "invalid_carton": "invalid_carton",
            "budget_conflict": "budget_conflict",
            "idempotency_conflict": "idempotency_conflict",
        }
        for scenario, expected in cases.items():
            with self.subTest(scenario=scenario):
                s = seed.build_demo_store(scenario)
                rep = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY)
                self.assertEqual(rep["outcome"]["status"], "stopped")
                self.assertEqual(rep["outcome"]["stop_reason"], expected)
                self.assertEqual(len(s.orders), 0)              # 停就不建单

    def test_budget_stop_does_not_reduce_quantity(self):
        s = seed.build_demo_store("budget_conflict")
        rep = replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY)
        self.assertEqual(rep["outcome"]["stop_reason"], "budget_conflict")
        self.assertEqual(rep["calculation"]["attempted_suggested_qty"], 240)  # 报出原数量，不擅自减量

    def test_no_compliant_supplier_stops_run(self):
        s = seed.build_demo_store("no_compliant_supplier")
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        self.assertEqual(run.status, "STOPPED")
        self.assertEqual(run.stop_reason, "no_compliant_supplier")
        self.assertEqual(len(s.orders), 0)

    def test_missing_snapshot_is_data_error(self):
        s = seed.build_demo_store()
        s.inventory.pop(seed.SKU)
        with self.assertRaises(ValueError):
            replenishment.run_replenishment(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="K-1")


class SupplierRankingTest(unittest.TestCase):
    """ACC-013 供应商评分：价高但交期短 → 推荐 SUP-B。"""

    def test_rank_and_recommend(self):
        s = seed.build_demo_store()
        res = supplier_mod.rank_suppliers(s.suppliers[seed.SKU])
        ids = [r["supplier_id"] for r in res["ranked"]]
        self.assertEqual(ids, ["SUP-B", "SUP-A", "SUP-C"])       # SUP-D compliance=pending 被剔除
        self.assertEqual([e["supplier_id"] for e in res["excluded"]], ["SUP-D"])
        self.assertEqual(res["ranked"][0]["score"], 96.0)
        self.assertEqual(res["ranked"][1]["score"], 82.0)

        rec = supplier_mod.build_recommendation(res["ranked"], res["excluded"])
        self.assertEqual(rec["supplier"]["supplier_id"], "SUP-B")
        self.assertIn("降缺货风险", rec["reason"])
        self.assertIn("SUP-D", rec["reason"])

    def test_quality_note_lowers_quality_score(self):
        s = seed.build_demo_store()
        res = supplier_mod.rank_suppliers(s.suppliers[seed.SKU])
        sup_c = next(r for r in res["ranked"] if r["supplier_id"] == "SUP-C")
        self.assertEqual(sup_c["dimension_scores"]["quality"], 60.0)

    def test_all_non_compliant_returns_empty(self):
        s = seed.build_demo_store("no_compliant_supplier")
        res = supplier_mod.rank_suppliers(s.suppliers[seed.SKU])
        self.assertEqual(res["ranked"], [])
        self.assertEqual(len(res["excluded"]), 4)


class ApprovalFlowTest(unittest.TestCase):
    """ACC-014 / ACC-015 / ACC-016：建单 → 审批 → ERP → 到货；ACC-026 跳步抛异常。"""

    def test_full_flow(self):
        s = seed.build_demo_store()
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")

        self.assertEqual(run.status, "PENDING_APPROVAL")
        self.assertIsNotNone(run.checkpoint)
        po = s.orders[run.purchase_order["po_id"]]
        self.assertEqual((po.qty, po.unit_price, po.total), (240, 20.0, 4800.0))
        self.assertEqual(po.status, "pending_approval")

        req = s.approvals[po.approval_id]
        self.assertEqual(req.state, "PENDING")
        self.assertEqual(req.required_approvers, ["采购经理"])

        # 未批准不能写 ERP
        with self.assertRaises(IllegalTransition):
            execute_purchase_order(s, po, seed.AS_OF)

        # 审批未完成 → resume 保持 PENDING_APPROVAL（检查点恢复不越权）
        still = resume_run(s, run_id=run.run_id, as_of=seed.AS_OF, role="planner")
        self.assertEqual(still.status, "PENDING_APPROVAL")

        approve(req, "采购经理")
        self.assertEqual(req.state, "APPROVED")

        done = resume_run(s, run_id=run.run_id, as_of=seed.AS_OF, role="planner")
        self.assertEqual(done.status, "COMPLETED")
        self.assertEqual(po.status, "confirmed")
        self.assertEqual(po.erp_receipt.po_no, "PO-2026-0001")
        self.assertEqual(req.state, "EXECUTED")
        self.assertEqual(done.arrival, {"eta": "2026-09-28", "status": "scheduled"})

        # 账本留痕
        actions = [r.action_type for r in s.ledger]
        self.assertIn("replenishment.draft", actions)
        self.assertIn("purchase_order.create", actions)
        self.assertIn("erp.write", actions)
        self.assertTrue(all(r.policy_version for r in s.ledger))

    def test_rejected_approval_fails_run(self):
        s = seed.build_demo_store()
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        po = s.orders[run.purchase_order["po_id"]]
        reject(s.approvals[po.approval_id], "采购经理")
        after = resume_run(s, run_id=run.run_id, as_of=seed.AS_OF, role="planner")
        self.assertEqual(after.status, "FAILED")
        self.assertEqual(after.stop_reason, "approval_rejected")
        self.assertEqual(po.status, "rejected")
        self.assertIsNone(po.erp_receipt)

    def test_multi_approval_requires_all_three(self):
        s = seed.build_demo_store()
        po = create_purchase_order(s, sku_key=seed.SKU, supplier_id="SUP-B", qty=30_000,
                                   unit_price=20.0, idempotency_key="big-1")   # 60 万 → HIGH
        self.assertEqual(po.total, 600_000.0)
        req = s.approvals[po.approval_id]
        self.assertEqual(req.required_approvers, ["采购经理", "财务", "负责人"])

        approve(req, "采购经理")
        self.assertEqual(req.state, "PENDING")
        approve(req, "财务")
        self.assertEqual(req.state, "PENDING")
        approve(req, "负责人")
        self.assertEqual(req.state, "APPROVED")

    def test_illegal_transitions_raise(self):
        req = ApprovalRequest(approval_id="AP-X", intent_id="INT-X", object_ref="PO-X", required_approvers=["采购经理"])
        with self.assertRaises(IllegalTransition):
            approve(req, "采购经理")            # DRAFT 不能直接批准
        with self.assertRaises(IllegalTransition):
            mark_executed(req)                  # DRAFT 不能直接执行
        submit(req)
        with self.assertRaises(IllegalTransition):
            approve(req, "财务")                # 越权审批人
        approve(req, "采购经理")
        with self.assertRaises(IllegalTransition):
            approve(req, "采购经理")            # APPROVED 不能再批
        mark_executed(req)
        with self.assertRaises(IllegalTransition):
            reject(req, "采购经理")             # EXECUTED 不能再驳回

    def test_reject_then_approve_raises(self):
        req = ApprovalRequest(approval_id="AP-Y", intent_id="INT-Y", object_ref="PO-Y", required_approvers=["采购经理"])
        submit(req)
        reject(req, "采购经理")
        self.assertEqual(req.state, "REJECTED")
        with self.assertRaises(IllegalTransition):
            approve(req, "采购经理")


class ErpAndIdempotencyTest(unittest.TestCase):
    """ACC-015 / ACC-025 / ACC-024：ERP 权威校验 + 幂等。"""

    def test_erp_guards_and_idempotency(self):
        erp = ERPStub({"SUP-A", "SUP-B"})
        r1 = erp.create_purchase_order(sku_key="x", supplier_id="SUP-B", qty=10, unit_price=20, idempotency_key="k1")
        self.assertTrue(r1.confirmed)
        self.assertEqual(r1.po_no, "PO-2026-0001")
        r1_again = erp.create_purchase_order(sku_key="x", supplier_id="SUP-B", qty=10, unit_price=20, idempotency_key="k1")
        self.assertEqual(r1_again.po_no, "PO-2026-0001")         # 同键同一回执
        r2 = erp.create_purchase_order(sku_key="x", supplier_id="SUP-A", qty=10, unit_price=20, idempotency_key="k2")
        self.assertEqual(r2.po_no, "PO-2026-0002")
        bad_sup = erp.create_purchase_order(sku_key="x", supplier_id="SUP-X", qty=10, unit_price=20, idempotency_key="k3")
        self.assertFalse(bad_sup.confirmed)
        bad_qty = erp.create_purchase_order(sku_key="x", supplier_id="SUP-A", qty=0, unit_price=20, idempotency_key="k4")
        self.assertFalse(bad_qty.confirmed)

    def test_po_idempotent_same_key(self):
        s = seed.build_demo_store()
        po1 = create_purchase_order(s, sku_key=seed.SKU, supplier_id="SUP-B", qty=240, unit_price=20.0, idempotency_key="K-9")
        po2 = create_purchase_order(s, sku_key=seed.SKU, supplier_id="SUP-B", qty=240, unit_price=20.0, idempotency_key="K-9")
        self.assertEqual(po1.po_id, po2.po_id)
        self.assertEqual(len(s.orders), 1)
        with self.assertRaises(ValueError):
            create_purchase_order(s, sku_key=seed.SKU, supplier_id="SUP-B", qty=100, unit_price=20.0, idempotency_key="K-9")

    def test_erp_rejected_marks_failed(self):
        s = seed.build_demo_store()
        s.erp = ERPStub({"SUP-A"})                               # SUP-B 不在 ERP 主数据
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        po = s.orders[run.purchase_order["po_id"]]
        approve(s.approvals[po.approval_id], "采购经理")
        after = resume_run(s, run_id=run.run_id, as_of=seed.AS_OF, role="planner")
        self.assertEqual(after.status, "FAILED")
        self.assertEqual(po.status, "failed")
        self.assertFalse(po.erp_receipt.confirmed)


class PolicyAndRbacTest(unittest.TestCase):
    """ACC-017 权限；ACC-018 策略；采购单一律审批裁定。"""

    def test_rbac(self):
        s = seed.build_demo_store()
        with self.assertRaises(rbac.PermissionDenied):
            run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="k-v", role="viewer")
        with self.assertRaises(rbac.PermissionDenied):
            run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="k-x", role="boss")

        s2 = seed.build_demo_store()
        run = run_supply_chain(s2, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key="k-b", role="buyer")
        self.assertEqual(run.status, "PENDING_APPROVAL")
        with self.assertRaises(rbac.PermissionDenied):
            resume_run(s2, run_id=run.run_id, as_of=seed.AS_OF, role="buyer")  # 采购员不能恢复审批流程

    def test_policy_matrix(self):
        # 付款始终 deny；只读始终 auto
        for level in AutonomyLevel:
            self.assertEqual(decide(ActionType.PAYMENT, 100, level)["decision"], "deny")
            self.assertEqual(decide(ActionType.READ, 100, level)["decision"], "auto")
        # 辅助档：写操作 deny
        self.assertEqual(decide(ActionType.PURCHASE_ORDER, 4800, AutonomyLevel.ASSIST)["decision"], "deny")
        # 采购单一律审批：即使自治档 + LOW 也改判 approval（第 6 问裁定）
        verdict = decide(ActionType.PURCHASE_ORDER, 4800, AutonomyLevel.AUTONOMOUS)
        self.assertEqual(verdict["decision"], "approval")
        self.assertIn("一律走审批", verdict["reason"])
        # 高金额 → 三级会签
        self.assertEqual(decide(ActionType.PURCHASE_ORDER, 600_000)["approvers"], ["采购经理", "财务", "负责人"])
        # 4800 元（<1 万）仍走 approval，与 15.1.2 示例一致
        self.assertEqual(decide(ActionType.PURCHASE_ORDER, 4800)["decision"], "approval")

    def test_assist_level_denies_po_creation(self):
        s = seed.build_demo_store()
        s.autonomy = "辅助"
        with self.assertRaises(PolicyDenied):
            create_purchase_order(s, sku_key=seed.SKU, supplier_id="SUP-B", qty=240, unit_price=20.0, idempotency_key="k-d")

    def test_ledger_records_policy_version(self):
        s = seed.build_demo_store()
        run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        self.assertTrue(s.ledger)
        self.assertTrue(all(r.policy_version == s.policy_version for r in s.ledger))
        self.assertTrue(all(r.record_id.startswith("LED-") for r in s.ledger))


class ArrivalAndExplainTest(unittest.TestCase):
    def test_arrival_status(self):
        s = seed.build_demo_store()
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        po = s.orders[run.purchase_order["po_id"]]
        approve(s.approvals[po.approval_id], "采购经理")
        resume_run(s, run_id=run.run_id, as_of=seed.AS_OF, role="planner")
        sup_b = next(x for x in s.suppliers[seed.SKU] if x.supplier_id == "SUP-B")
        self.assertEqual(track_arrival(po, sup_b, "2026-09-27").status, "scheduled")
        self.assertEqual(track_arrival(po, sup_b, "2026-09-28").status, "arrived")
        self.assertEqual(track_arrival(po, sup_b, "2026-10-05").eta, "2026-09-28")

    def test_deterministic_explanation(self):
        from module2_supply.explain import explain_run

        s = seed.build_demo_store()
        run = run_supply_chain(s, sku_key=seed.SKU, as_of=seed.AS_OF, idempotency_key=seed.DEMO_KEY, role="planner")
        text = explain_run(run)
        self.assertIn("230", text)
        self.assertIn("240", text)
        self.assertIn("PENDING_APPROVAL", text)


if __name__ == "__main__":
    unittest.main()
