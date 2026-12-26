"""模块一：非 US 站利润换算（FR-010 口径）与等间隔抽样（每段中点）测试。

全部离线：不访问网络、不调用 LLM。
"""
from __future__ import annotations

import unittest

from module1_research.common import envelope, to_usd
from module1_research.tools import ResearchTools


class FxConversionTest(unittest.TestCase):
    def test_to_usd_known_currencies(self):
        self.assertEqual(to_usd(150.0, "JPY"), 1.0)
        self.assertEqual(to_usd(5195, "JPY"), 34.63)
        self.assertEqual(to_usd(100, "USD"), 100.0)
        self.assertEqual(to_usd(7.2, "CNY"), 1.0)
        self.assertEqual(to_usd(92, "EUR"), 100.0)

    def test_to_usd_unknown_currency_returns_none(self):
        self.assertIsNone(to_usd(100, "XYZ"))
        self.assertIsNone(to_usd(None, "JPY"))
        self.assertIsNone(to_usd("not-a-number", "USD"))


class _BaseJpTools(ResearchTools):
    """离线工具：只覆盖竞品阶段，返回指定币种的竞品价格，其余阶段走演示数据。"""

    comp_currency = "JPY"
    comp_prices = [(3000.0, "JPY"), (5000.0, "JPY"), (25.0, "USD")]

    def __init__(self):
        super().__init__(online=False)

    def competitor_analysis(self, keyword, marketplace="US", asins=None, top_n=10, refresh=False):
        comps = [{
            "asin": f"B0JP{i:06d}", "title": f"竞品 {i}", "price": price, "currency": ccy,
            "rating": 4.2, "review_count": 100, "bsr": None, "estimated_sales": 200,
            "brand": "Brand", "listing_quality_score": 80, "product_url": "", "is_real": True,
        } for i, (price, ccy) in enumerate(self.comp_prices)]
        data = {
            "competitors": comps, "asins": [c["asin"] for c in comps][:5],
            "competitor_count": len(comps), "currency": self.comp_currency,
            "price_range": [min(p for p, _ in self.comp_prices), max(p for p, _ in self.comp_prices)],
            "avg_rating": 4.2,
        }
        return envelope(data, source="测试注入竞品", confidence="Medium", is_demo=False, note="")


class JpProfitConversionTest(unittest.TestCase):
    def _run(self, tools):
        from module1_research.pipeline import run_pipeline

        return run_pipeline("宠物饮水机", "JP", tools=tools, use_llm_report=False)

    def test_jpy_median_converted_to_usd_before_profit(self):
        res = self._run(_BaseJpTools())
        prof = next(s for s in res["stages"] if s["key"] == "profit_calculation")
        d = prof["result"]["data"]
        # JPY 中位价 (3000+5000)/2=4000 ÷ 150 = 26.67 USD；混合币种里的 25 USD 不参与中位价
        self.assertEqual(d["fx"]["source_currency"], "JPY")
        self.assertEqual(d["fx"]["source_median"], 4000.0)
        self.assertEqual(d["fx"]["rate"], 150.0)
        self.assertEqual(d["fx"]["selling_price_usd"], 26.67)
        self.assertEqual(d["selling_price"], 26.67)
        # 不是把 4000 JPY 当 4000 USD 代入（那会得到九成以上利润率）
        self.assertLess(d["profit_margin"], 60)
        self.assertIn("JPY", prof["summary"])
        self.assertIn("4000", prof["summary"])
        self.assertIn("1 USD = 150 JPY", prof["result"]["note"])
        self.assertIn("1 USD = 150 JPY", res["report"])

    def test_unknown_currency_falls_back_to_default_not_guessed(self):
        class _UnknownCcyTools(_BaseJpTools):
            comp_currency = "XYZ"
            comp_prices = [(1000.0, "XYZ"), (2000.0, "XYZ")]

        res = self._run(_UnknownCcyTools())
        prof = next(s for s in res["stages"] if s["key"] == "profit_calculation")
        d = prof["result"]["data"]
        self.assertIsNone(d["fx"]["selling_price_usd"])
        self.assertIsNone(d["fx"]["rate"])
        self.assertEqual(d["selling_price"], 39.99)
        self.assertIn("不在静态汇率表里", prof["result"]["note"])
        self.assertIn("无静态汇率", res["report"])

    def test_us_site_unchanged(self):
        class _UsTools(_BaseJpTools):
            comp_currency = "USD"
            comp_prices = [(30.0, "USD"), (40.0, "USD")]

        res = self._run(_UsTools())
        prof = next(s for s in res["stages"] if s["key"] == "profit_calculation")
        d = prof["result"]["data"]
        self.assertEqual(d["selling_price"], 35.0)
        self.assertEqual(d["fx"]["selling_price_usd"], 35.0)
        self.assertEqual(d["fx"]["note"], "")
        self.assertNotIn("换算", prof["summary"])


class SampleEvenlyMidpointTest(unittest.TestCase):
    def test_midpoint_covers_head_to_tail(self):
        from module1_research.tools import ResearchTools

        items = [{"i": i} for i in range(48)]
        picked = ResearchTools._sample_evenly(items, 24)
        self.assertEqual([x["i"] for x in picked], list(range(1, 48, 2)))  # 1,3,…,47（含尾部 47）
        self.assertEqual(len(picked), 24)

    def test_small_n_returns_all_and_zero_limit_empty(self):
        from module1_research.tools import ResearchTools

        items = [{"i": i} for i in range(4)]
        self.assertEqual([x["i"] for x in ResearchTools._sample_evenly(items, 2)], [1, 3])
        self.assertEqual(ResearchTools._sample_evenly(items, 10), items)
        self.assertEqual(ResearchTools._sample_evenly(items, 0), [])


if __name__ == "__main__":
    unittest.main()
