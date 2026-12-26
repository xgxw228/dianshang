"""模块四 广告与经营 验收测试（对齐 17.1 ACC-033~036、ACC-042~043 及 FR-057~062、065、066、071、072）。

运行：python -X utf8 -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest

from module2_supply import control_plane
from module2_supply.control_plane import AutonomyLevel, IllegalTransition
from module2_supply.rbac import PermissionDenied
from module4_ads.boundary import (
    AdsActionCenter,
    assess_aggregate_request,
    assess_search_term_claim,
    check_external_action,
)
from module4_ads.data import (
    ADS_CSV_COLUMNS,
    ADS_CSV_TEMPLATE,
    AdsDataset,
    load_golden,
    load_uploaded,
    parse_ads_csv,
)
from module4_ads.diagnose import diagnose, dimension_rows, drill_down
from module4_ads.experiment import demo_experiment, design_experiment, mode_decision, validate_experiment
from module4_ads.metrics import funnel_metrics, group_facts, weighted_across_rows
from module4_ads.models import AdFact
from module4_ads.service import (
    boundary_view,
    classroom_view,
    dimension_view,
    drill_view,
    experiment_view,
    modes_view,
    new_action_center,
    summary_view,
)


def fact(fact_id="F1", **over) -> AdFact:
    base = dict(
        fact_id=fact_id, business_date="2026-12-01", campaign_id="C1", store_id="US-01",
        sku="TEE-BK-M", currency="USD", attribution_window_days=7,
        keyword_text="kw1", match_type="exact", search_term="term1", placement="search-top",
        impressions=10000, clicks=200, attributed_orders=20,
        spend_cents=10000, attributed_sales_cents=80000, observation_cutoff="2026-12-10",
    )
    base.update(over)
    return AdFact(**base)


class FunnelMetricsTest(unittest.TestCase):
    def test_classroom_funnel_ACC_033(self):
        m = funnel_metrics(10000, 200, 20, 10000, 80000)
        self.assertEqual(m["ctr"], 2.0)        # 200 / 10000
        self.assertEqual(m["cpc"], 0.5)        # $100 / 200
        self.assertEqual(m["cvr"], 10.0)       # 20 / 200
        self.assertEqual(m["acos"], 12.5)      # $100 / $800
        self.assertEqual(m["roas"], 8.0)       # $800 / $100 = 1 / ACOS
        self.assertEqual(m["null_flags"], [])
        self.assertAlmostEqual(m["roas"], 100 / m["acos"], places=4)

    def test_zero_denominator_returns_null_ACC_042(self):
        m = funnel_metrics(0, 0, 0, 0, 0)
        for key in ("ctr", "cpc", "cvr", "acos", "roas"):
            self.assertIsNone(m[key], f"{key} 分母为 0 必须是 null 而不是 0%/无穷大")
        self.assertEqual(set(m["null_flags"]), {"ctr", "cpc", "cvr", "acos", "roas"})
        self.assertIn("返回 null", m["null_note"])
        # 有曝光无点击：CTR 是真实 0%，其余除法的分母为 0 → null
        m2 = funnel_metrics(8000, 0, 0, 0, 0)
        self.assertEqual(m2["ctr"], 0.0)
        self.assertIsNone(m2["cpc"])
        self.assertIsNone(m2["cvr"])
        self.assertIsNone(m2["acos"])
        self.assertIsNone(m2["roas"])
        # 有点击无转化：CVR=0%，ACOS 分母（销售）=0 → null
        m3 = funnel_metrics(4000, 40, 0, 3000, 0)
        self.assertEqual(m3["cvr"], 0.0)
        self.assertEqual(m3["ctr"], 1.0)
        self.assertIsNone(m3["acos"])          # 分母归因销售=0 → null
        self.assertEqual(m3["roas"], 0.0)      # 分母花费 3000>0：0 销售对应 ROAS 0 是真实值


class WeightedAggregateTest(unittest.TestCase):
    def test_weighted_acos_vs_row_average_ACC_034(self):
        rows = [
            {"currency": "USD", "attribution_window_days": 7, "spend_cents": 10000, "attributed_sales_cents": 80000},
            {"currency": "USD", "attribution_window_days": 7, "spend_cents": 2500, "attributed_sales_cents": 5000},
        ]
        res = weighted_across_rows(rows)
        self.assertEqual(res["aggregate"]["acos"], 14.71)      # 125 / 850
        self.assertEqual(res["naive_row_avg_acos"], 31.25)     # (12.5 + 50) / 2，错误示例
        self.assertIsNone(res["blocked_reason"])

    def test_no_common_currency_or_window_blocks_aggregate(self):
        mixed_ccy = [
            {"currency": "USD", "attribution_window_days": 7, "spend_cents": 10000, "attributed_sales_cents": 80000},
            {"currency": "CNY", "attribution_window_days": 7, "spend_cents": 2500, "attributed_sales_cents": 5000},
        ]
        r1 = weighted_across_rows(mixed_ccy)
        self.assertIsNone(r1["aggregate"])
        self.assertIn("多个币种", r1["blocked_reason"])
        mixed_win = [
            {"currency": "USD", "attribution_window_days": 7, "spend_cents": 10000, "attributed_sales_cents": 80000},
            {"currency": "USD", "attribution_window_days": 14, "spend_cents": 2500, "attributed_sales_cents": 5000},
        ]
        r2 = weighted_across_rows(mixed_win)
        self.assertIsNone(r2["aggregate"])
        self.assertIn("多个归因窗口", r2["blocked_reason"])
        missing = [{"currency": "", "attribution_window_days": 7, "spend_cents": 1, "attributed_sales_cents": 1}]
        r3 = weighted_across_rows(missing)
        self.assertIsNone(r3["aggregate"])
        self.assertIn("币种缺失", r3["blocked_reason"])

    def test_service_classroom_view(self):
        cv = classroom_view()
        self.assertEqual(cv["funnel"]["acos"], 12.5)
        self.assertEqual(cv["weighted"]["aggregate"]["acos"], 14.71)
        self.assertEqual(cv["weighted"]["naive_row_avg_acos"], 31.25)


class GroupingTest(unittest.TestCase):
    def test_groups_split_currency_and_window_ACC_035(self):
        ds = load_golden()
        s = summary_view(ds, date_from="2026-12-01", date_to="2026-12-31")
        keys = {(g["currency"], g["attribution_window_days"]) for g in s["groups"]}
        self.assertEqual(keys, {("USD", 7), ("CNY", 7), ("USD", 14)})
        self.assertEqual(s["blocked_count"], 2)
        reasons = " ".join(b["reason"] for b in s["blocked"])
        self.assertIn("币种缺失", reasons)
        self.assertIn("归因窗口缺失", reasons)
        for b in s["blocked"]:
            self.assertIn("observation_cutoff", b)
            self.assertNotIn("未记录", b["observation_cutoff"])

    def test_14d_immature_window_flagged(self):
        ds = load_golden()
        groups = summary_view(ds, date_from="2026-12-01", date_to="2026-12-31")["groups"]
        g14 = next(g for g in groups if g["attribution_window_days"] == 14)
        self.assertEqual(g14["maturity"], "未成熟")
        self.assertIn("不急下结论", g14["maturity_note"])
        self.assertEqual(g14["weighted_acos"], 25.0)
        g7 = next(g for g in groups if g["currency"] == "USD" and g["attribution_window_days"] == 7)
        self.assertEqual(g7["maturity"], "已成熟")
        # 同组多行先汇总金额再算：USD 7d 合计 vs 行均值
        self.assertEqual(g7["weighted_acos"], 18.03)
        self.assertEqual(g7["naive_row_avg_acos"], 26.39)
        self.assertNotEqual(g7["weighted_acos"], g7["naive_row_avg_acos"])

    def test_missing_window_blocks_whole_fact(self):
        f = fact(attribution_window_days=None, observation_cutoff="2026-12-10")
        res = group_facts([f])
        self.assertEqual(res["groups"], [])
        self.assertEqual(res["blocked_count"], 1)
        self.assertIn("归因窗口缺失", res["blocked"][0]["reason"])
        self.assertEqual(res["blocked"][0]["observation_cutoff"], "2026-12-10")


class DimensionAndDrillTest(unittest.TestCase):
    def test_keywords_auto_target_not_filled_with_campaign_name(self):
        ds = load_golden()
        dv = dimension_view(ds, "keywords", campaign_id="C-ADS-HOOD-AUTO", window_days=7, currency="USD")
        self.assertEqual(len(dv["rows"]), 1)
        row = dv["rows"][0]
        self.assertIsNone(row["group_key"])
        self.assertNotIn("C-ADS-HOOD-AUTO", row["group_label"])
        self.assertIn("不拿活动名填充", row["group_label"])
        self.assertTrue(all(f["keyword_text"] is None for f in row["facts"]))

    def test_three_dimensions_and_search_terms(self):
        ds = load_golden()
        for dim in ("keywords", "search-terms", "placement"):
            dv = dimension_view(ds, dim, campaign_id="C-ADS-TEE-KW", window_days=7, currency="USD")
            self.assertEqual(dv["dimension"], dim)
            self.assertEqual(len(dv["rows"]), 2)
            self.assertTrue(all(r["attribution_window_days"] == 7 for r in dv["rows"]))
        st = dimension_view(ds, "search-terms", campaign_id="C-ADS-TEE-CVR", window_days=7, currency="USD")
        labels = {r["group_label"]: r for r in st["rows"]}
        self.assertIn("free tshirt", labels)
        self.assertEqual(labels["free tshirt"]["funnel"]["clicks"], 3)
        with self.assertRaises(ValueError):
            dimension_rows(ds.facts, "campaigns")

    def test_dimension_blocks_missing_window_or_currency(self):
        ds = load_golden()
        dv = dimension_rows(ds.facts, "keywords", campaign_id="C-ADS-TEE-KW")
        self.assertEqual(dv["blocked_count"], 1)   # F-ADS-005 缺窗口
        dv2 = dimension_rows(ds.facts, "keywords", campaign_id="C-ADS-HOOD-AUTO")
        self.assertEqual(dv2["blocked_count"], 1)  # F-ADS-006 缺币种

    def test_drill_down_preserves_filters_and_does_not_double_count(self):
        ds = load_golden()
        dr = drill_view(ds, "C-ADS-TEE-KW", date_from="2026-12-01", date_to="2026-12-31",
                        store_id="US-01", sku="TEE-BK-M", window_days=7, currency="USD")
        self.assertEqual(dr["scope_summary"]["fact_count"], 2)
        self.assertEqual(dr["scope_summary"]["metrics"]["clicks"], 250)   # 200 + 50，仅同一批明细
        self.assertEqual(dr["excluded_facts_outside_filters"], 4)         # 14d / CNY / 缺窗口 / US-02
        self.assertIn("不能解释原汇总", dr["excluded_note"])
        for lv in ("keywords", "search-terms", "placement"):
            self.assertIn(lv, dr["levels"])
            total_clicks = sum(r["funnel"]["clicks"] for r in dr["levels"][lv]["rows"])
            self.assertEqual(total_clicks, 250, f"{lv} 层不应与上层汇总重复累计")
        self.assertEqual(dr["filters"]["window_days"], 7)
        self.assertEqual(dr["filters"]["store_id"], "US-01")


class DiagnosisTest(unittest.TestCase):
    def test_stage_directions(self):
        d0 = diagnose(funnel_metrics(0, 0, 0, 0, 0))
        self.assertEqual(d0["stage"], "无曝光")
        self.assertTrue(any("资格" in x for x in d0["directions"]))
        d1 = diagnose(funnel_metrics(8000, 0, 0, 0, 0))
        self.assertEqual(d1["stage"], "有曝光无点击")
        self.assertTrue(any("相关" in x or "创意" in x for x in d1["directions"]))
        d2 = diagnose(funnel_metrics(4000, 40, 0, 3000, 0))
        self.assertEqual(d2["stage"], "有点击无转化")
        joined = " ".join(d2["directions"])
        for kw in ("页面", "价格", "库存", "适配"):
            self.assertIn(kw, joined)
        d3 = diagnose(funnel_metrics(10000, 200, 20, 10000, 80000))
        self.assertEqual(d3["stage"], "各环节均有量")
        for d in (d0, d1, d2, d3):
            self.assertIn("不是因果结论", d["caveat"])
            self.assertTrue(d["next_data"])

    def test_low_click_note_is_risk_constraint_not_significance(self):
        d = diagnose(funnel_metrics(300, 3, 0, 150, 0))
        notes = " ".join(d["notes"])
        self.assertIn("不能声称已证实无效", notes)
        self.assertIn("预算上限", notes)


class ModeAndExperimentTest(unittest.TestCase):
    def test_three_modes_are_frameworks_not_renamed_thresholds(self):
        modes = modes_view()
        self.assertEqual([m["mode"] for m in modes], ["铺货", "精品", "品牌"])
        goals = {m["goal"] for m in modes}
        self.assertEqual(len(goals), 3)
        self.assertIn("铺货", modes[0]["diff_from_others"])
        self.assertIn("品牌词", modes[2]["goal"])
        for m in modes:
            self.assertIn("不是统一阈值", m["note"])
        with self.assertRaises(ValueError):
            mode_decision("全托管")

    def test_experiment_single_variable_with_stop_line_and_rollback_ACC_036(self):
        exp = demo_experiment()
        self.assertEqual(exp["status"], "draft")
        for key in ("object_type", "object_ref", "current_state", "sole_change", "date_window",
                    "population", "primary_metric", "guardrail_metric", "budget_cap_cents",
                    "stop_line", "owner", "rollback_action"):
            self.assertTrue(exp.get(key), f"实验单缺少 {key}")
        self.assertTrue(exp["stop_line"])
        self.assertTrue(exp["rollback_action"])
        self.assertFalse(exp["executable"])
        self.assertTrue(exp["approval_required"])
        self.assertIn("不执行外部广告修改", exp["boundary_note"])
        for q in ("为什么改", "改什么", "观察多久", "什么证据说明该停止或回退"):
            self.assertIn(q, exp["answers_four_questions"])
        self.assertTrue(any("大促" in n for n in exp["interference_notes"]))
        self.assertTrue(any("断货" in n for n in exp["interference_notes"]))
        self.assertIn("ADS-003", exp["boundary_note"])

    def test_experiment_validation_rejects_missing_or_multi_change(self):
        payload = {
            "object_type": "keyword", "object_ref": "kw1", "current_state": "ACOS 12.5%",
            "sole_change": "改竞价", "date_window": "2026-12-01~12-07", "population": "US 精准",
            "primary_metric": "ACOS", "guardrail_metric": "CTR", "budget_cap_cents": 15000,
            "stop_line": "花费达上限", "owner": "广告运营", "rollback_action": "恢复竞价",
        }
        self.assertEqual(validate_experiment(payload), [])
        bad = dict(payload, stop_line="")
        r = design_experiment(bad)
        self.assertEqual(r["status"], "rejected")
        self.assertTrue(any("stop_line" in x for x in r["reasons"]))
        multi = dict(payload, changes=["改竞价", "改预算"])
        r2 = design_experiment(multi)
        self.assertEqual(r2["status"], "rejected")
        self.assertTrue(any("只改变一个主因素" in x for x in r2["reasons"]))
        same_metric = dict(payload, guardrail_metric="ACOS")
        self.assertTrue(validate_experiment(same_metric))
        zero_budget = dict(payload, budget_cap_cents=0)
        self.assertTrue(any("budget_cap_cents" in x for x in validate_experiment(zero_budget)))
        self.assertEqual(experiment_view(payload=bad)["status"], "rejected")


class BoundaryTest(unittest.TestCase):
    def test_aggregate_rejected_when_currency_or_window_missing(self):
        r1 = assess_aggregate_request("USD", None)
        self.assertFalse(r1["allowed"])
        self.assertIn("归因窗口", r1["reason"])
        r2 = assess_aggregate_request("", 7)
        self.assertFalse(r2["allowed"])
        self.assertIn("币种", r2["reason"])
        ok = assess_aggregate_request("USD", 7)
        self.assertTrue(ok["allowed"])

    def test_low_sample_claim_rejected_with_budget_alternative(self):
        low = assess_search_term_claim("free tshirt", clicks=3, attributed_orders=0)
        self.assertFalse(low["claim_allowed"])
        self.assertIn("拒绝断言", low["reason"])
        self.assertEqual(low["alternative"]["action"], "继续观察 + 设预算上限")
        self.assertGreater(low["alternative"]["budget_cap_cents"], 0)
        self.assertIn("风险约束", low["alternative"]["rationale"])
        self.assertIn("不能声称已证实无效", low["boundary_note"])
        enough = assess_search_term_claim("men cotton tshirt", clicks=120, attributed_orders=8)
        self.assertTrue(enough["claim_allowed"])
        self.assertIn("不是因果结论", enough["reason"])

    def test_unapproved_external_action_rejected_ACC_043(self):
        for action in ("bid_change", "budget_change", "negative_keyword"):
            r = check_external_action(action, approved=False)
            self.assertEqual(r["decision"], "rejected")
            self.assertFalse(r["executable"])
            self.assertIn("ADS-003", r["reason"])
            self.assertIn("未经批准", r["reason"])
        blocked = check_external_action("budget_change", approved=True, attribution_ok=False)
        self.assertEqual(blocked["decision"], "blocked")
        self.assertIn("归因缺失", blocked["reason"])
        approved = check_external_action("bid_change", approved=True)
        self.assertEqual(approved["decision"], "approved_for_manual_execution")
        self.assertFalse(approved["executable"])       # 批准也不由系统执行外部修改
        with self.assertRaises(ValueError):
            check_external_action("change_listing_price", approved=True)

    def test_boundary_view_contains_all_cases(self):
        bv = boundary_view()
        self.assertGreaterEqual(len(bv["cases"]), 6)
        joined = " ".join(c["decision"] for c in bv["cases"])
        self.assertIn("rejected", joined)
        self.assertIn("blocked", joined)
        self.assertIn("approved_for_manual_execution", joined)


class ApprovalFlowTest(unittest.TestCase):
    def _setup(self):
        store, center = new_action_center()
        exp = demo_experiment()
        return store, center, exp

    def test_submit_enters_module2_state_machine_and_ledger(self):
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner", autonomy=AutonomyLevel.AUTONOMOUS)
        self.assertEqual(sub["state"], "PENDING")
        self.assertEqual(sub["route"], "approval")      # 自治档也不得 auto（ADS-003）
        self.assertIn("ADS-003", sub["reason"])
        self.assertFalse(sub["executable"])
        req = store.approvals[sub["approval_id"]]
        self.assertEqual(req.state, "PENDING")
        self.assertEqual(req.required_approvers, ["运营负责人"])
        self.assertEqual(len(store.ledger), 1)
        rec = store.ledger[0]
        self.assertEqual(rec.action_type, "ads_write_proposal")
        self.assertEqual(rec.outcome, "pending_approval")
        self.assertEqual(rec.idempotency_key, f"ads:{exp['experiment_id']}")
        # 幂等：同一建议单再次提交不新增审批单
        again = center.submit(exp, role="planner")
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(again["approval_id"], sub["approval_id"])
        self.assertEqual(len(store.approvals), 1)
        self.assertEqual(len(store.ledger), 1)

    def test_rbac_and_approver_guards(self):
        store, center, exp = self._setup()
        with self.assertRaises(PermissionDenied):
            center.submit(exp, role="viewer")
        sub = center.submit(exp, role="buyer")
        with self.assertRaises(PermissionDenied):
            center.approve(sub["approval_id"], "运营负责人", role="buyer")
        with self.assertRaises(PermissionDenied):
            center.approve(sub["approval_id"], "运营负责人", role="viewer")
        with self.assertRaises(IllegalTransition):
            center.approve(sub["approval_id"], "路人甲", role="planner")
        self.assertEqual(store.approvals[sub["approval_id"]].state, "PENDING")

    def test_approve_then_manual_confirmation_only(self):
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner")
        appr = center.approve(sub["approval_id"], "运营负责人", role="planner")
        self.assertEqual(appr["state"], "APPROVED")
        self.assertFalse(appr["executable"])
        self.assertIn("不执行外部广告修改", appr["boundary_note"])
        self.assertEqual(store.ledger[-1].outcome, "approved_pending_manual_execution")
        with self.assertRaises(IllegalTransition):
            center.approve(sub["approval_id"], "运营负责人", role="planner")   # 不可重复批准
        done = center.confirm_manual_executed(sub["approval_id"], role="planner")
        self.assertEqual(done["state"], "EXECUTED")
        self.assertFalse(done["system_executed_external_change"])
        self.assertEqual(store.ledger[-1].action_type, "ads_manual_confirmation")

    def test_reject_and_illegal_transitions(self):
        store, center, exp = self._setup()
        sub = center.submit(exp, role="planner")
        rej = center.reject(sub["approval_id"], "运营负责人", role="planner")
        self.assertEqual(rej["state"], "REJECTED")
        with self.assertRaises(IllegalTransition):
            center.confirm_manual_executed(sub["approval_id"], role="planner")

    def test_high_budget_requires_multi_approval(self):
        store, center, exp = self._setup()
        big = dict(exp, experiment_id="EXP-ADS-BIG", budget_cap_cents=60_000_000)  # 60 万元 → HIGH
        sub = center.submit(big, role="planner", autonomy=AutonomyLevel.SEMI_AUTO)
        self.assertEqual(sub["route"], "multi_approval")
        self.assertEqual(sub["required_approvers"], ["运营负责人", "财务", "负责人"])
        center.approve(sub["approval_id"], "运营负责人", role="planner")
        self.assertEqual(store.approvals[sub["approval_id"]].state, "PENDING")
        center.approve(sub["approval_id"], "财务", role="planner")
        self.assertEqual(store.approvals[sub["approval_id"]].state, "PENDING")
        last = center.approve(sub["approval_id"], "负责人", role="planner")
        self.assertEqual(last["state"], "APPROVED")

    def test_policy_deny_raises(self):
        store, center, exp = self._setup()
        store.autonomy = "辅助"      # 辅助档：写动作 deny
        with self.assertRaises(control_plane.PolicyDenied):
            center.submit(exp, role="planner")


class DataLoadingTest(unittest.TestCase):
    def test_golden_dataset_shape(self):
        ds = load_golden()
        self.assertEqual(len(ds.facts), 11)
        self.assertIn("C-ADS-TEE-KW", ds.campaigns())
        self.assertEqual(ds.currencies(), ["CNY", "USD"])
        self.assertEqual(ds.windows(), [7, 14])
        auto = ds.by_id("F-ADS-007")
        self.assertIsNone(auto.keyword_text)
        self.assertIsNone(auto.search_term)
        self.assertEqual(ds.by_id("F-ADS-005").attribution_window_days, None)
        self.assertEqual(ds.by_id("F-ADS-006").currency, "")

    def test_csv_template_roundtrip_and_errors(self):
        self.assertTrue(ADS_CSV_TEMPLATE.startswith(",".join(ADS_CSV_COLUMNS)))
        facts = parse_ads_csv(ADS_CSV_TEMPLATE)
        self.assertEqual(len(facts), 1)
        self.assertEqual(facts[0].spend_cents, 10000)
        self.assertEqual(facts[0].attribution_window_days, 7)
        blank_auto = ADS_CSV_TEMPLATE.replace("kw-tee-mens-cotton", "").replace("men cotton tshirt", "")
        f2 = parse_ads_csv(blank_auto)[0]
        self.assertIsNone(f2.keyword_text)
        self.assertIsNone(f2.search_term)
        with self.assertRaises(ValueError):
            parse_ads_csv("fact_id,business_date\nF1,2026-12-01\n")
        with self.assertRaises(ValueError):
            parse_ads_csv(",".join(ADS_CSV_COLUMNS) + "\n")   # 无数据行

    def test_upload_csv_and_json(self):
        ds_csv = load_uploaded("ads.csv", ADS_CSV_TEMPLATE)
        self.assertEqual(len(ds_csv.facts), 1)
        raw_json = '{"meta": {"dataset_name": "x"}, "facts": [{"fact_id": "J1", "business_date": "2026-12-01", "campaign_id": "C", "store_id": "US-01", "sku": "S", "currency": "USD", "attribution_window_days": 7, "impressions": 100, "clicks": 10, "attributed_orders": 1, "spend_cents": 500, "attributed_sales_cents": 2000}]}'
        ds_json = load_uploaded("ads.json", raw_json.encode("utf-8"))
        self.assertEqual(ds_json.facts[0].fact_id, "J1")
        with self.assertRaises(ValueError):
            load_uploaded("ads.txt", "x")
        with self.assertRaises(ValueError):
            load_uploaded("ads.json", '{"facts": []}')


if __name__ == "__main__":
    unittest.main()
