"""模块四：广告人工执行单导出 / 执行回填（执行人、时间、备注）与账本记录测试。"""
from __future__ import annotations

import unittest

from module2_supply.control_plane import AutonomyLevel
from module4_ads import service as m4_service
from module4_ads.boundary import approval_view, execution_sheet_rows
from module4_ads.experiment import demo_experiment


class ExecutionSheetTest(unittest.TestCase):
    def _setup(self):
        store, center = m4_service.new_action_center()
        exp = demo_experiment()
        return store, center, exp

    def test_export_rows_contain_draft_and_approval_fields(self) -> None:
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner", autonomy=AutonomyLevel.SEMI_AUTO.value)
        rows = execution_sheet_rows(store, center)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["审批单"], sub["approval_id"])
        self.assertEqual(r["状态"], "PENDING")
        self.assertEqual(r["对象类型"], exp["object_type"])
        self.assertEqual(r["对象"], exp["object_ref"])
        self.assertEqual(r["唯一主改动"], exp["sole_change"])
        self.assertEqual(r["主指标"], exp["primary_metric"])
        self.assertEqual(r["守护指标"], exp["guardrail_metric"])
        self.assertEqual(r["预算上限(元)"], round(exp["budget_cap_cents"] / 100.0, 2))
        self.assertEqual(r["停止线"], exp["stop_line"])
        self.assertEqual(r["回退动作"], exp["rollback_action"])
        self.assertIn("人工在广告后台执行", r["可执行方式"])
        self.assertEqual(r["执行人"], "")
        self.assertEqual(r["执行时间"], "")

    def test_confirm_records_operator_time_note_and_ledger(self) -> None:
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner")
        center.approve(sub["approval_id"], "运营负责人", role="planner")
        done = center.confirm_manual_executed(
            sub["approval_id"], role="planner", operator="张三", note="后台已把竞价从 $0.55 调到 $0.50")
        self.assertEqual(done["state"], "EXECUTED")
        self.assertEqual(done["operator"], "张三")
        self.assertTrue(done["confirmed_at"])
        self.assertIn("$0.50", done["note"])
        self.assertEqual(store.ledger[-1].action_type, "ads_manual_confirmation")
        ap = approval_view(store, center)
        ex = ap["approvals"][0]["execution"]
        self.assertEqual(ex["operator"], "张三")
        self.assertTrue(ex["confirmed_at"])
        self.assertIn("$0.50", ex["note"])
        rows = execution_sheet_rows(store, center)
        self.assertEqual(rows[0]["状态"], "EXECUTED")
        self.assertEqual(rows[0]["执行人"], "张三")
        self.assertTrue(rows[0]["执行时间"])
        self.assertIn("$0.50", rows[0]["执行备注"])

    def test_confirm_defaults_note_and_operator_when_blank(self) -> None:
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner")
        center.approve(sub["approval_id"], "运营负责人", role="planner")
        done = center.confirm_manual_executed(sub["approval_id"], role="planner")
        self.assertEqual(done["operator"], "未填写")
        self.assertEqual(done["note"], "人工确认已在广告后台执行")

    def test_log_execution_sheet_export_appends_ledger(self) -> None:
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner")
        before = len(store.ledger)
        rec = center.log_execution_sheet_export([sub["approval_id"]], format="csv")
        self.assertEqual(len(store.ledger), before + 1)
        last = store.ledger[-1]
        self.assertEqual(last.action_type, "ads_execution_sheet_exported")
        self.assertEqual(last.object_ref, sub["approval_id"])
        self.assertEqual(last.outcome, "exported_1_rows_csv")
        self.assertEqual(rec["exported_count"], 1)
        rec2 = center.log_execution_sheet_export([], format="json")
        self.assertEqual(rec2["exported_count"], 0)
        self.assertEqual(store.ledger[-1].outcome, "exported_0_rows_json")
        # 审批单仍为非外部执行状态，导出不改变审批流
        self.assertEqual(store.approvals[sub["approval_id"]].state, "PENDING")

    def test_export_does_not_include_module2_approvals(self) -> None:
        store, center, exp = self._setup()
        center.submit(exp, role="planner")
        self.assertEqual(len(execution_sheet_rows(store, center)), 1)


if __name__ == "__main__":
    unittest.main()
