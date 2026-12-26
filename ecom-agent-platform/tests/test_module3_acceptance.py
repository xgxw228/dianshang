"""模块三 利润与对账 验收测试（对齐 17.1 ACC-027~032、17.2 ACC-040~041 及 FR-042~053）。

运行：python -X utf8 -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest

from core.money import cny_to_usd_cents, fmt_cents, ratio_pct, to_cents, yuan
from module3_finance.bridge import (
    aggregate_bridges,
    compute_bridge,
    four_calibers,
    online_caliber_penetration,
    sensitivity_analysis,
)
from module3_finance.data import load_golden, parse_orders_csv, parse_settlements_csv
from module3_finance.models import FeeRateVersion, OrderEconomics, RefundRecord, SettlementLine
from module3_finance.reconcile import (
    build_differences,
    fee_dispute_evidence,
    find_fee_rate_version,
    match_reconciliation,
    sort_differences,
)
from module3_finance.refunds import refund_cost_handling
from module3_finance.service import bridge_view, reconcile_view


def classroom_order(**over) -> OrderEconomics:
    """课堂基准：1000 − 50 − 100 = 850；850 − 200 − 120 − 80 − 150 = 300；贡献率 35.29%。"""
    base = dict(
        order_no="CLS-001", sku="DEMO", order_date="2026-08-01", period="2026-08",
        gross_sales_cents=100_000, discount_cents=5_000, refund_cents=10_000,
        cogs_cny_cents=140_000, fx_rate="7", fx_source="课堂固定汇率", fx_date="2026-08-01",
        platform_fee_cents=12_000, fulfillment_fee_cents=8_000, ad_fee_cents=15_000,
    )
    base.update(over)
    return OrderEconomics(**base)


class CaliberAndBridgeTest(unittest.TestCase):
    """ACC-027 四类口径与扣费范围表 / ACC-028 利润桥。"""

    def test_four_calibers_have_charge_scope(self):
        fc = four_calibers()
        names = [c["name"] for c in fc["calibers"]]
        self.assertEqual(names, ["订单额", "净实收", "贡献利润", "结算"])
        for c in fc["calibers"]:
            self.assertTrue(c["charge_scope"], c["name"])
            statuses = {r["status"] for r in c["charge_scope"]}
            self.assertTrue(statuses <= {"已扣", "未扣", "未知"})
        # 未知项不按 0：贡献利润口径里头程物流是「未知」
        contrib = next(c for c in fc["calibers"] if c["name"] == "贡献利润")
        self.assertIn("头程物流", contrib["unknown_items"])
        self.assertEqual(next(r for r in contrib["charge_scope"] if r["item"] == "头程物流")["status"], "未知")
        # 广告费在贡献利润里已扣，在结算里未扣
        self.assertEqual(next(r for r in contrib["charge_scope"] if r["item"] == "广告费")["status"], "已扣")
        settle = next(c for c in fc["calibers"] if c["name"] == "结算")
        self.assertEqual(next(r for r in settle["charge_scope"] if r["item"] == "广告费")["status"], "未扣")

    def test_classroom_profit_bridge(self):
        b = compute_bridge(classroom_order())
        self.assertEqual(b.status, "ok")
        self.assertEqual(b.net_sales_cents, 85_000)        # 850.00
        self.assertEqual(b.cogs_usd_cents, 20_000)         # 1400 CNY ÷ 7 = 200 USD
        self.assertEqual(b.contribution_cents, 30_000)     # 300.00
        self.assertEqual(b.contribution_rate, 35.29)
        self.assertEqual(b.fx_used["rate"], "7")
        self.assertEqual(b.fx_used["direction"], "1 USD = rate CNY")
        self.assertIn("fx_source", b.fx_used)

    def test_bridge_rows_show_waterfall(self):
        from module3_finance.bridge import bridge_lines
        rows = bridge_lines(compute_bridge(classroom_order()))
        labels = [r["项目"] for r in rows]
        self.assertEqual(labels[0], "标价销售")
        self.assertEqual(labels[-1], "= 贡献利润")
        self.assertIn("= 净销售", labels)

    def test_net_sales_not_positive_gives_no_rate(self):
        b = compute_bridge(classroom_order(refund_cents=95_000))   # 1000−50−950 = 0
        self.assertEqual(b.net_sales_cents, 0)
        self.assertEqual(b.status, "no_rate")
        self.assertIsNone(b.contribution_rate)
        self.assertIn("净销售 ≤ 0", b.stop_reason)


class FxAndMoneyTest(unittest.TestCase):
    """ACC-029 / ACC-040 汇率；FR-045 金额精度。"""

    def test_missing_fx_source_or_date_stops(self):
        for field in ("fx_source", "fx_date", "fx_rate"):
            b = compute_bridge(classroom_order(**{field: None}))
            self.assertEqual(b.status, "stopped", field)
            self.assertIn(field, b.stop_reason)
            self.assertIsNone(b.contribution_cents)
            self.assertIsNone(b.contribution_rate)

    def test_missing_fx_never_defaults_to_one(self):
        b = compute_bridge(classroom_order(fx_rate=None, fx_source=None, fx_date=None))
        self.assertEqual(b.status, "stopped")
        self.assertIsNone(b.cogs_usd_cents)
        self.assertIsNone(b.contribution_cents)
        self.assertIn("不使用今天汇率", b.stop_reason)
        self.assertIn("默认按 1", b.stop_reason)

    def test_fx_rate_change_7_to_6_5(self):
        base = compute_bridge(classroom_order())
        moved = compute_bridge(classroom_order(fx_rate="6.5"))
        self.assertEqual(moved.cogs_usd_cents, 21_538)                 # 215.38 USD
        self.assertEqual(base.contribution_cents - moved.contribution_cents, 1_538)  # 少 15.38 USD

    def test_cny_to_usd(self):
        self.assertEqual(cny_to_usd_cents(140_000, 7), 20_000)
        self.assertEqual(cny_to_usd_cents(140_000, "6.5"), 21_538)
        with self.assertRaises(ValueError):
            cny_to_usd_cents(100, 0)

    def test_money_precision_no_float_error(self):
        self.assertEqual(to_cents("0.1") + to_cents("0.2"), 30)
        self.assertEqual(to_cents("0.1") + to_cents("0.2"), to_cents("0.3"))
        self.assertEqual(fmt_cents(123_456, "$"), "$1,234.56")
        self.assertEqual(str(yuan(30)), "0.30")
        self.assertIsNone(ratio_pct(100, 0))
        self.assertIsNone(ratio_pct(100, -5))


class AggregateTest(unittest.TestCase):
    """ACC-030 多 SKU 合计：先汇总金额再算比率，不得行均值。"""

    def test_two_skus_weighted_not_average(self):
        a = {"status": "ok", "net_sales_cents": 10_000, "contribution_cents": 1_000, "contribution_rate": 10.0}    # 100 / 10
        b = {"status": "ok", "net_sales_cents": 100_000, "contribution_cents": 90_000, "contribution_rate": 90.0}  # 1000 / 900
        agg = aggregate_bridges([a, b])
        self.assertEqual(agg["contribution_cents"], 91_000)
        self.assertEqual(agg["net_sales_cents"], 110_000)
        self.assertEqual(agg["contribution_rate"], 82.73)     # 910 ÷ 1100
        self.assertNotEqual(agg["contribution_rate"], 50.0)   # 不是行均值
        self.assertEqual(agg["naive_avg_rate"], 50.0)         # 反面示例

    def test_excluded_rows_and_no_rate(self):
        good = {"status": "ok", "net_sales_cents": 10_000, "contribution_cents": 2_000, "contribution_rate": 20.0}
        stopped = {"status": "stopped", "net_sales_cents": 5_000, "contribution_cents": None, "contribution_rate": None,
                   "order_no": "X-1"}
        agg = aggregate_bridges([good, stopped])
        self.assertEqual(agg["included_count"], 1)
        self.assertEqual(agg["excluded_count"], 1)
        self.assertEqual(agg["contribution_rate"], 20.0)
        self.assertIn("已排除 1 条", agg["note"])
        empty = aggregate_bridges([stopped])
        self.assertIsNone(empty["contribution_rate"])
        self.assertIn("不输出贡献率", empty["note"])

    def test_net_sales_non_positive_aggregate_is_none(self):
        rows = [{"status": "ok", "net_sales_cents": 0, "contribution_cents": -500, "contribution_rate": None}]
        agg = aggregate_bridges(rows)
        self.assertIsNone(agg["contribution_rate"])


class PenetrationTest(unittest.TestCase):
    """FR-047 报表口径穿透与缺明细解释。"""

    def test_online_vs_classroom_not_comparable(self):
        p = online_caliber_penetration(
            online_net_settlement_cents=76_000, online_cogs_usd_cents=20_000,
            missing_detail_count=3, missing_order_nos=["SO-1", "SO-2", "SO-3"],
        )
        self.assertEqual(p["online_profit_cents"], 56_000)
        self.assertFalse(p["comparable"])
        self.assertIn("广告费", p["not_covered_items"])
        self.assertEqual(p["missing_detail_count"], 3)
        self.assertEqual(p["orders_to_complete"], ["SO-1", "SO-2", "SO-3"])
        self.assertIn("不是完整利润", p["warning"])


class SensitivityTest(unittest.TestCase):
    """ACC-032 敏感性：退款 / 广告 / 成本 +50 均使利润 300 → 250，责任动作不同。"""

    def test_three_factors_same_profit_different_actions(self):
        base = compute_bridge(classroom_order())
        s = sensitivity_analysis(base, delta_cents=5_000)
        rows = {r["factor"]: r for r in s["rows"]}
        self.assertEqual(set(rows), {"refund", "ads", "cost"})
        for key, row in rows.items():
            self.assertEqual(row["resulting_profit_cents"], 25_000, key)   # 300 → 250
        # 责任动作互不相同
        actions = {rows[k]["responsible_action"] for k in rows}
        self.assertEqual(len(actions), 3)
        self.assertIn("售后", rows["refund"]["responsible_action"])
        self.assertIn("投放", rows["ads"]["responsible_action"])
        self.assertIn("采购", rows["cost"]["responsible_action"])
        # 退款改变净销售（850→800），广告/成本不改变净销售
        self.assertEqual(rows["refund"]["resulting_net_sales_cents"], 80_000)
        self.assertEqual(rows["refund"]["resulting_contribution_rate"], 31.25)
        self.assertEqual(rows["ads"]["resulting_net_sales_cents"], 85_000)
        self.assertEqual(rows["ads"]["resulting_contribution_rate"], 29.41)
        self.assertIn("不自动冲回商品成本", rows["refund"]["note"])


class ReconcileTest(unittest.TestCase):
    """ACC-031 对账与差异表 / ACC-041 缺费率只标差异；FR-048~051。"""

    def _order(self, **over) -> OrderEconomics:
        base = dict(
            order_no="SO-A", sku="TEE-BK-M", order_date="2026-08-03", period="2026-08",
            gross_sales_cents=10_000, discount_cents=500, refund_cents=0,
            cogs_cny_cents=2_000, fx_rate="7", fx_source="s", fx_date="2026-08-01",
            platform_fee_cents=1_000, fulfillment_fee_cents=800, ad_fee_cents=500,
        )
        base.update(over)
        return OrderEconomics(**base)

    def _line(self, rid: str, ttype: str, amount: int, **over) -> SettlementLine:
        base = dict(record_id=rid, order_no="SO-A", transaction_type=ttype, currency="USD",
                    period="2026-08", amount_cents=amount, sign_semantics="收入为正/扣款为负",
                    fee_type="referral" if "fee" in ttype else None,
                    fee_rate_version="US-REF-2026-V1" if ttype == "platform_fee" else None,
                    transaction_date="2026-08-03", region="US", product_spec="M", attachment="fee.pdf")
        base.update(over)
        return SettlementLine(**base)

    def test_match_and_difference_traceable(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 9_500),
            self._line("R2", "platform_fee", -1_100),     # 多扣 100
            self._line("R3", "fulfillment_fee", -800),
            self._line("R4", "ad_fee", -500),
        ]
        m = match_reconciliation([o], lines)
        self.assertEqual(m["counts"]["matched"], 4)
        diffs = build_differences(m)
        self.assertEqual(len(diffs), 1)
        d = diffs[0]
        self.assertEqual(d["source_order_no"], "SO-A")
        self.assertEqual(d["source_record_id"], "R2")
        self.assertEqual((d["expected_cents"], d["actual_cents"], d["difference_cents"]), (1_000, 1_100, 100))
        self.assertEqual(d["unit"], "USD")
        self.assertEqual(d["fee_rate_version"], "US-REF-2026-V1")
        self.assertIsNone(d["confirmed_cause"])
        self.assertTrue(d["hypothesis"])
        self.assertTrue(d["next_evidence"])
        self.assertTrue(d["evidence_source"])

    def test_missing_fee_rate_version_only_marks_difference(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 9_500),
            self._line("R2", "platform_fee", -1_100, fee_rate_version=None),
            self._line("R3", "fulfillment_fee", -800),
            self._line("R4", "ad_fee", -500),
        ]
        m = match_reconciliation([o], lines)
        d = build_differences(m)[0]
        self.assertIsNone(d["fee_rate_version"])
        self.assertIn("缺适用费率版本", d["hypothesis"])
        self.assertIn("不认定平台收费错误", d["hypothesis"])
        ev = fee_dispute_evidence(d)
        self.assertIn("待核对", ev["status"])
        self.assertIn("适用费率版本", ev["missing_items"])
        for key in ("交易 ID", "费用类型", "日期与金额", "适用地区", "商品规格", "费率版本", "计算差额", "附件", "责任人"):
            self.assertIn(key, ev["checklist"])

    def test_row_expansion_aggregates_before_compare(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 4_000),
            self._line("R1b", "sale", 5_500),      # 两行合计 9500 = 预期（不能逐行相减）
            self._line("R2", "platform_fee", -1_000),
            self._line("R3", "fulfillment_fee", -800),
            self._line("R4", "ad_fee", -500),
        ]
        m = match_reconciliation([o], lines)
        self.assertEqual(m["counts"]["matched"], 4)
        self.assertEqual(m["counts"]["row_expansion"], 1)
        self.assertEqual(m["counts"]["differences"], 0)
        rec = m["row_expansion"][0]
        self.assertTrue(rec["row_expansion_flag"])
        self.assertEqual(rec["row_count"], 2)
        self.assertEqual(rec["record_ids"], ["R1", "R1b"])
        self.assertEqual(build_differences(m), [])

    def test_unmatched_and_currency_mismatch_blocked(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 9_500),
            # platform_fee 换成 CNY 行 → 币种不一致阻断
            self._line("R2", "platform_fee", -1_500, currency="CNY"),
            self._line("R3", "fulfillment_fee", -800),
            # ad_fee 缺失 → 应结未结
        ]
        m = match_reconciliation([o], lines)
        self.assertEqual(m["counts"]["blocked"], 1)
        self.assertIn("币种不一致", m["blocked"][0]["reason"])
        self.assertEqual(len(m["unmatched_expected"]), 2)   # platform_fee(USD) + ad_fee
        diffs = build_differences(m)
        types = {(d["transaction_type"]) for d in diffs}
        self.assertIn("ad_fee", types)
        self.assertIn("platform_fee", types)
        self.assertTrue(all(d["source_order_no"] == "SO-A" for d in diffs))

    def test_sign_semantics_missing_blocks_line(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 9_500),
            self._line("R2", "platform_fee", -1_000, sign_semantics=""),
            self._line("R3", "fulfillment_fee", -800),
            self._line("R4", "ad_fee", -500),
        ]
        m = match_reconciliation([o], lines)
        self.assertEqual(m["counts"]["blocked"], 1)
        self.assertIn("符号语义", m["blocked"][0]["reason"])
        self.assertIn("被阻断", m["unmatched_expected"][0]["reason"])

    def test_unmatched_actual_adjustment(self):
        o = self._order()
        lines = [
            self._line("R1", "sale", 9_500),
            self._line("R2", "platform_fee", -1_000),
            self._line("R3", "fulfillment_fee", -800),
            self._line("R4", "ad_fee", -500),
            self._line("R9", "adjustment", -1_500, order_no="SO-ADJ", fee_type="adjustment"),
        ]
        m = match_reconciliation([o], lines)
        self.assertEqual(m["counts"]["unmatched_actual"], 1)
        diffs = build_differences(m)
        self.assertEqual(diffs[0]["source_order_no"], "SO-ADJ")
        self.assertIn("调整", diffs[0]["hypothesis"])

    def test_sort_by_amount_impact_then_actionability(self):
        rows = [
            {"source_order_no": "A", "difference_cents": 100, "actionability": "高", "evidence_completeness": 0.9, "deadline": "T+14"},
            {"source_order_no": "B", "difference_cents": -100, "actionability": "中", "evidence_completeness": 0.5, "deadline": "T+7"},
            {"source_order_no": "C", "difference_cents": 50, "actionability": "高", "evidence_completeness": 0.9, "deadline": "T+3"},
            {"source_order_no": "D", "difference_cents": 2_500, "actionability": "低", "evidence_completeness": 0.2, "deadline": "T+7"},
        ]
        out = sort_differences(rows)
        self.assertEqual([r["source_order_no"] for r in out], ["D", "A", "B", "C"])
        self.assertEqual([r["impact_cents"] for r in out], [2_500, 100, 100, 50])

    def test_find_fee_rate_version_window(self):
        versions = [
            FeeRateVersion("US", "fba_fulfillment", "2026-01-01", "2026-11-30", "US-FBA-2026-V1", "standard"),
        ]
        self.assertIsNotNone(find_fee_rate_version(versions, region="US", fee_type="fba_fulfillment", date="2026-10-01"))
        self.assertIsNone(find_fee_rate_version(versions, region="US", fee_type="fba_fulfillment", date="2026-12-01"))
        self.assertIsNone(find_fee_rate_version(versions, region="US", fee_type="fba_fulfillment", date="2026-10-01",
                                                size_weight_tier="oversize"))


class RefundCostTest(unittest.TestCase):
    """FR-052 退款成本回转：三类退款处理不同，缺依据 → 待补证据。"""

    def test_three_types(self):
        good = refund_cost_handling(RefundRecord("RF-1", "SO-1", "退回可售", 1000, inspection_record="检验合格"))
        self.assertIn("成本回转", good["cost_action"])
        self.assertFalse(good["auto_reverse_cost"])
        self.assertEqual(good["status"], "可回转（有检验依据）")

        scrap_missing = refund_cost_handling(RefundRecord("RF-2", "SO-1", "残次", 1000, inspection_record="判残次"))
        self.assertEqual(scrap_missing["status"], "待补证据")
        self.assertIn("处置记录", "".join(scrap_missing["evidence_required"]))

        no_return = refund_cost_handling(RefundRecord("RF-3", "SO-1", "仅退款不退货", 1000))
        self.assertEqual(no_return["cost_action"], "成本不回转")
        self.assertFalse(no_return["auto_reverse_cost"])

    def test_missing_inspection_is_pending(self):
        r = refund_cost_handling(RefundRecord("RF-4", "SO-1", "退回可售", 1000))
        self.assertEqual(r["status"], "待补证据")
        self.assertIn("检验记录", "".join(r["evidence_required"]))

    def test_with_evidence_reverses(self):
        r = refund_cost_handling(RefundRecord("RF-5", "SO-1", "仅退款不退货", 1000, cost_return_evidence="平台赔付单"))
        self.assertIn("按成本冲回证据", r["cost_action"])


class GoldenDatasetTest(unittest.TestCase):
    """金样数据端到端冒烟（页面用数据）。"""

    def setUp(self):
        self.ds = load_golden()

    def test_golden_skus_and_bridge(self):
        self.assertEqual(self.ds.skus(), ["TEE-BK-M", "TEE-WH-L", "HOOD-BK-M"])
        view = bridge_view(self.ds, "TEE-BK-M", "2026-08-01", "2026-12-25")
        self.assertEqual(len(view["bridges"]), 11)
        self.assertEqual(view["aggregate"]["included_count"], 11)
        self.assertEqual(view["aggregate"]["contribution_rate"], 42.21)

        whl = bridge_view(self.ds, "TEE-WH-L", None, None)
        statuses = {b.order_no: b.status for b in whl["bridges"]}
        self.assertEqual(statuses["SO-202611-0075"], "stopped")   # 缺汇率
        self.assertEqual(statuses["SO-202611-0076"], "no_rate")   # 净销售 ≤ 0
        hood = bridge_view(self.ds, "HOOD-BK-M", None, None)
        self.assertEqual({b.order_no: b.status for b in hood["bridges"]}["SO-202611-0055"], "stopped")  # 缺成本

    def test_golden_reconciliation(self):
        rec = reconcile_view(self.ds, None)
        c = rec["counts"]
        self.assertEqual(c["row_expansion"], 1)
        self.assertEqual(c["blocked"], 2)
        orders = {d["source_order_no"] for d in rec["differences"]}
        self.assertIn("SO-202611-0016", orders)   # 应结未结 $25.00
        self.assertIn("SO-202610-9911", orders)   # 无订单依据调整项
        self.assertIn("SO-202609-0088", orders)   # 退款跨期
        self.assertIn("SO-202608-0092", orders)   # 多扣 $1.20（有费率版本）
        self.assertIn("SO-202610-0034", orders)   # 多扣 $0.45 缺费率版本
        # 排序第一条是金额影响最大的
        self.assertEqual(rec["differences"][0]["source_order_no"], "SO-202611-0016")
        self.assertGreaterEqual(rec["differences"][0]["impact_cents"], rec["differences"][-1]["impact_cents"])

        # 缺费率版本的那条：只标差异
        miss = next(d for d in rec["differences"] if d["source_order_no"] == "SO-202610-0034")
        self.assertIsNone(miss["fee_rate_version"])
        self.assertIn("不认定平台收费错误", miss["hypothesis"])
        self.assertIn("待核对", miss["dispute"]["status"])

        # 2026-08 周期的对账（页面默认周期）
        r8 = reconcile_view(self.ds, "2026-08")
        self.assertEqual(r8["counts"]["matched"], 16)
        self.assertEqual(len(r8["differences"]), 2)

    def test_csv_roundtrip(self):
        from module3_finance.data import ORDERS_CSV_TEMPLATE, SETTLEMENTS_CSV_TEMPLATE
        orders = parse_orders_csv(ORDERS_CSV_TEMPLATE)
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0].order_no, "SO-DEMO-0001")
        self.assertEqual(orders[0].cogs_cny_cents, 3800)
        lines = parse_settlements_csv(SETTLEMENTS_CSV_TEMPLATE)
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[1].amount_cents, -371)
        self.assertEqual(lines[1].fee_rate_version, "US-REF-2026-V1")

    def test_upload_import_roundtrip(self):
        from module3_finance.data import (
            GOLDEN_PATH, ORDERS_CSV_TEMPLATE, SETTLEMENTS_CSV_TEMPLATE, load_uploaded,
        )

        orders_ds = load_uploaded("orders.csv", ORDERS_CSV_TEMPLATE.encode("utf-8"))
        self.assertEqual([o.order_no for o in orders_ds.orders], ["SO-DEMO-0001"])
        self.assertEqual(orders_ds.settlements, [])

        set_ds = load_uploaded("settlements.csv", SETTLEMENTS_CSV_TEMPLATE.encode("utf-8"))
        self.assertEqual(len(set_ds.orders), 21)          # 订单沿用金样
        self.assertEqual(len(set_ds.settlements), 2)      # 结算明细来自上传文件
        self.assertIn("导入结算明细", set_ds.source)

        json_ds = load_uploaded("golden.json", GOLDEN_PATH.read_bytes())
        self.assertEqual(len(json_ds.orders), 21)
        self.assertEqual(len(json_ds.settlements), 87)
        self.assertIn("golden.json", json_ds.source)

        with self.assertRaises(ValueError):
            load_uploaded("bad.csv", "foo,bar\n1,2\n".encode("utf-8"))
        with self.assertRaises(ValueError):
            load_uploaded("x.txt", b"hi")
        with self.assertRaises(Exception):
            load_uploaded("bad.json", b"{oops")


if __name__ == "__main__":
    unittest.main()
