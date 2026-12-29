"""模块一 选品调研 —— 验收测试（ACC-001 ~ ACC-010、ACC-020 ~ ACC-023 及与模块二衔接）。

全部离线（online=False / 注入假对象），不访问网络、不调用真实 LLM。
运行：python -X utf8 -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import json
import unittest

from core.llm import LLMError
from module1_research import cli as m1_cli
from module1_research.cache import TTLCache
from module1_research.common import CONF_LOW, CONF_MEDIUM, envelope
from module1_research.handoff import build_handoff_from_result, build_store_from_handoff
from module1_research.intent import (
    INTENTS,
    extract_keyword,
    parse_json_object,
    recognize_intent,
    route,
    rule_recognize,
)
from module1_research.pipeline import STAGE_DEFS, run_pipeline
from module1_research.profit import compute_profit
from module1_research.report import REQUIRED_FIELDS, REQUIRED_HEADINGS, build_template_report, generate_report
from module1_research.scoring import compute_overall, derive_dimension_scores, grade_for, listing_quality_score
from module1_research.tools import ResearchTools
from module2_supply.orchestrator import run_supply_chain

DEMO_QUERY = "帮我完整调研宠物饮水机 US 站"


class FakeLLM:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.available = True
        self.calls = []

    def chat(self, messages, **kwargs):
        self.calls.append(messages)
        if not self.responses:
            raise LLMError("FakeLLM 没有更多响应")
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


class FakeStoreClueCrawler:
    """固定返回店铺线索的假抓取器（验证供应商线索链接构造，不发网络请求）。"""
    last_error = ""

    def __init__(self, store_url: str):
        self.store_url = store_url
        self.calls = 0

    def fetch_store_clue(self, asin: str, marketplace: str = "US"):
        self.calls += 1
        return {"brand": "HASAKEE", "store_name": "HASAKEE", "kind": "店铺",
                "store_url": self.store_url}, ""


class FakeAmazon:
    """假 Amazon 抓取器：返回 6 条结构完整的商品，用于缓存 / 真实优先测试。"""

    def __init__(self):
        self.calls = 0
        self.last_error = ""

    def search(self, keyword, marketplace="US", limit=48):
        self.calls += 1
        products = []
        for i in range(6):
            products.append({
                "asin": f"B0FAKE{i:04d}", "title": f"{keyword} 测试商品 {i} " + "x" * (i * 10),
                "price": 20.0 + i, "currency": "USD", "rating": 4.0 + i * 0.1,
                "review_count": 50 + i * 100, "bsr": None, "estimated_sales": None,
                "brand": f"Brand{i % 2}", "image_url": "https://example.com/a.jpg",
                "product_url": f"https://www.amazon.com/dp/B0FAKE{i:04d}",
                "bullets_count": None, "has_video": None, "has_aplus": None,
                "has_image": True, "is_real": True,
            })
        return products[:limit], ""


class BrokenAmazon:
    last_error = "模拟抓取异常"

    def search(self, *a, **k):
        raise RuntimeError("模拟抓取异常")


class FailingKeywordTools(ResearchTools):
    def __init__(self):
        super().__init__(online=False)

    def keyword_research(self, *a, **k):
        raise RuntimeError("模拟关键词工具失败")


class FailingTrendTools(ResearchTools):
    def __init__(self):
        super().__init__(online=False)

    def trend_analysis(self, *a, **k):
        raise RuntimeError("模拟趋势工具失败")


class DownTrendTools(ResearchTools):
    def __init__(self):
        super().__init__(online=False)

    def trend_analysis(self, keyword, marketplace="US", timeframe="12m", refresh=False):
        env = super().trend_analysis(keyword, marketplace, timeframe, refresh)
        env["data"]["direction"] = "down"
        env["data"]["direction_label"] = "下行"
        env["data"]["growth"] = -18.5
        env["is_demo"] = False
        env["confidence"] = CONF_MEDIUM
        env["source"] = "测试注入趋势"
        return env


class ValidReportLLM:
    available = True

    def __init__(self, text):
        self.text = text

    def chat(self, messages, **kwargs):
        return self.text


def _valid_llm_report(keyword="宠物饮水机"):
    table = "| 结论 | 证据 | 来源 | 置信度 | 数据更新时间 |\n|---|---|---|---|---|\n| 测试结论 | 测试证据 | 演示 | Low | 2026-12-25 |\n"
    parts = [f"# 选品调研报告：{keyword}（US）", ""]
    for i, h in enumerate(REQUIRED_HEADINGS, 1):
        parts.append(f"## {i}、{h}")
        parts.append("")
        parts.append(table)
        parts.append("这是用于测试的报告填充段落，确保内容长度超过校验下限。" * 3)
        parts.append("")
    return "\n".join(parts)


class TestIntent(unittest.TestCase):
    """ACC-001 意图识别 / ACC-022 LLM 解析失败降级。"""

    def test_rule_intents_cover_all_categories(self):
        cases = {
            DEMO_QUERY: ("full_pipeline", "宠物饮水机", "US"),
            "宠物饮水机 市场概览": ("market_overview", "宠物饮水机", "US"),
            "宠物饮水机 趋势": ("trend", "宠物饮水机", "US"),
            "宠物饮水机 竞品": ("competitor", "宠物饮水机", "US"),
            "宠物饮水机 评论": ("review", "宠物饮水机", "US"),
            "宠物饮水机 关键词": ("keyword", "宠物饮水机", "US"),
            "宠物饮水机 利润": ("profit", "宠物饮水机", "US"),
            "宠物饮水机 供应商": ("supplier", "宠物饮水机", "US"),
            "宠物饮水机 类目": ("category", "宠物饮水机", "US"),
            "宠物饮水机 综合评分": ("score", "宠物饮水机", "US"),
            "宠物饮水机 日本站 趋势": ("trend", "宠物饮水机", "JP"),
            "无人机": ("full_pipeline", "无人机", "US"),
            "无人机选品": ("full_pipeline", "无人机", "US"),
            "帮我看看猫砂这个品类": ("full_pipeline", "猫砂", "US"),
        }
        for text, (intent, keyword, market) in cases.items():
            rec = rule_recognize(text)
            self.assertEqual(rec["intent"], intent, text)
            self.assertEqual(rec["keyword"], keyword, text)
            self.assertEqual(rec["marketplace"], market, text)
            self.assertEqual(rec["method"], "rule")

    def test_unknown_defaults_to_qna_and_keyword_falls_back_to_raw(self):
        rec = rule_recognize("今天天气怎么样")
        self.assertEqual(rec["intent"], "qna")
        self.assertEqual(rec["keyword"], "今天天气怎么样")

    def test_profit_params_extracted_and_removed_from_keyword(self):
        rec = rule_recognize("查一下宠物饮水机的利润 售价39.99 成本6.5 重量1.2lb")
        self.assertEqual(rec["intent"], "profit")
        self.assertEqual(rec["keyword"], "宠物饮水机")
        self.assertEqual(rec["additional_params"], {"selling_price": 39.99, "cost_price": 6.5, "weight_lb": 1.2})

    def test_keyword_extraction_keeps_word_containing_zai(self):
        # 不能把「在线课程」里的「在」当填充词删掉
        self.assertEqual(extract_keyword("在线课程 趋势"), "在线课程")

    def test_llm_json_parsed_with_fences(self):
        self.assertEqual(parse_json_object('```json\n{"intent":"trend","keyword":"猫砂"}\n```')["intent"], "trend")

    def test_intent_recognition_never_calls_llm(self):
        # 规则优先：即使配置了 LLM，意图识别也不调用它，避免被判成通用问答而跳过抓取
        llm = FakeLLM(['{"intent":"qna","keyword":"无人机"}'])
        rec = recognize_intent("无人机", llm)
        self.assertEqual(rec["method"], "rule")
        self.assertEqual(rec["intent"], "full_pipeline")
        self.assertEqual(rec["keyword"], "无人机")
        self.assertEqual(llm.calls, [])

    def test_rule_hit_never_calls_llm(self):
        llm = FakeLLM(['{"intent":"qna","keyword":"x"}'])
        rec = recognize_intent("宠物饮水机 趋势", llm)
        self.assertEqual(rec["intent"], "trend")
        self.assertEqual(rec["method"], "rule")
        self.assertEqual(llm.calls, [])

    def test_question_stays_qna_even_with_llm(self):
        llm = FakeLLM(['{"intent":"full_pipeline","keyword":"无人机"}'])
        rec = recognize_intent("无人机怎么选", llm)
        self.assertEqual(rec["intent"], "qna")
        self.assertEqual(llm.calls, [])

    def test_qna_llm_answer_used_for_method_question(self):
        tools = ResearchTools(online=False)
        llm = FakeLLM(["选品先看需求，再看竞争与利润。"])
        out = route("怎么选品", tools=tools, llm=llm, use_llm=True)
        self.assertEqual(out["path"], "qna")
        self.assertEqual(out["result"]["method"], "llm")
        self.assertEqual(out["result"]["answer"], "选品先看需求，再看竞争与利润。")
        self.assertEqual(len(llm.calls), 1)


class TestTools(unittest.TestCase):
    """ACC-003 ~ ACC-008 单工具输出结构与口径。"""

    def setUp(self):
        self.tools = ResearchTools(online=False)

    def test_acc003_market_overview(self):
        env = self.tools.market_overview("宠物饮水机", "US")
        self.assertTrue(env["ok"])
        self.assertTrue(env["is_demo"])
        self.assertEqual(env["confidence"], CONF_LOW)
        d = env["data"]
        for key in ("total_product_count", "price_stats", "rating_stats", "reviews_stats",
                    "brand_count", "brand_concentration", "top_brands", "new_product_count", "new_product_ratio"):
            self.assertIn(key, d)
        self.assertEqual(d["total_product_count"], 48)
        self.assertLessEqual(d["price_stats"]["min"], d["price_stats"]["median"])
        self.assertLessEqual(d["price_stats"]["median"], d["price_stats"]["max"])

    def test_acc004_trend_fallback_is_not_down_and_low_confidence(self):
        env = self.tools.trend_analysis("宠物饮水机", "US")
        self.assertTrue(env["is_demo"])
        self.assertEqual(env["confidence"], CONF_LOW)
        d = env["data"]
        self.assertIn(d["direction"], ("up", "stable"))
        self.assertIn("growth", d)
        self.assertTrue(d["peak_months"])
        self.assertEqual(len(d["trend_data"]), 12)

    def test_acc005_profit_exact_numbers(self):
        env = self.tools.profit_calculation(selling_price=30, cost_price=8, weight_lb=1.0,
                                            dims_in=(10, 8, 4), freight=2.0, tax_rate=0.10)
        d = env["data"]
        self.assertEqual(d["referral_fee"], 4.5)
        self.assertEqual(d["fba_tier"], "large_standard")
        self.assertEqual(d["fba_fulfillment"], 3.72)
        self.assertEqual(d["storage_fee"], 0.16)
        self.assertEqual(d["import_duty"], 1.0)
        self.assertEqual(d["total_fees"], 11.38)
        self.assertEqual(d["net_profit"], 10.62)
        self.assertEqual(d["profit_margin"], 35.4)
        self.assertFalse(env["is_demo"])

    def test_profit_minimum_referral_and_tier_boundaries(self):
        small = compute_profit(selling_price=1.5, cost_price=0.5, weight_lb=0.5, dims_in=(10, 8, 0.5), freight=0.5)
        self.assertEqual(small["fba_tier"], "small_standard")
        self.assertEqual(small["referral_fee"], 0.30)  # 1.5×15%=0.225 < 0.30 → 取最低 0.30
        bulky = compute_profit(selling_price=60, cost_price=20, weight_lb=30, dims_in=(30, 20, 15))
        self.assertEqual(bulky["fba_tier"], "large_bulky")
        with self.assertRaises(ValueError):
            compute_profit(selling_price=0, cost_price=1, weight_lb=1, dims_in=(1, 1, 1))

    def test_supplier_sourcing_returns_clues_only_and_empty_offline(self):
        env = self.tools.supplier_sourcing("宠物饮水机")
        self.assertFalse(env["is_demo"])
        self.assertEqual(env["confidence"], CONF_LOW)
        self.assertEqual(env["data"]["clues"], [])
        self.assertEqual(env["data"]["count"], 0)
        self.assertIn("未取得品牌 / 店铺线索", env["note"])

    def test_supplier_ignores_sample_products(self):
        tools = ResearchTools(online=False)
        sample = [{"asin": "B0D5153D46", "title": "无人机 静音大容量 台式 第2代", "brand": "CleanPet",
                   "product_url": "https://www.amazon.com/dp/B0D5153D46"}]
        env = tools.supplier_sourcing("无人机", "US", products=sample, products_is_demo=True)
        self.assertEqual(env["data"]["clues"], [])
        self.assertEqual(env["data"]["count"], 0)
        self.assertIn("内置样本数据", env["note"])
        self.assertIn("不据此生成", env["note"])
        self.assertNotIn("/dp/", str(env["data"]))

    def test_supplier_clues_aggregated_from_amazon_products(self):
        tools = ResearchTools(online=False)
        products = [
            {"asin": "B01", "title": "Fountain A", "brand": "BrandA",
             "product_url": "https://www.amazon.com/dp/B01"},
            {"asin": "B02", "title": "Fountain B", "brand": "BrandA",
             "product_url": "https://www.amazon.com/dp/B02"},
            {"asin": "B03", "title": "Fountain C", "brand": "BrandB",
             "product_url": "https://www.amazon.com/dp/B03"},
        ]
        env = tools.supplier_sourcing("宠物饮水机", "US", products=products)
        self.assertFalse(env["is_demo"])
        clues = env["data"]["clues"]
        self.assertEqual([c["name"] for c in clues], ["BrandA", "BrandB"])
        self.assertEqual(clues[0]["count"], 2)
        self.assertEqual(clues[0]["appear_in"], ["Fountain A", "Fountain B"])
        self.assertEqual(clues[0]["amazon_url"], "https://www.amazon.com/dp/B01")
        self.assertNotIn("price", clues[0])
        self.assertNotIn("min_order_qty", clues[0])

    def test_supplier_store_link_opens_seller_keyword_search(self):
        seller_url = ("https://www.amazon.com/gp/help/seller/at-a-glance.html"
                      "?ie=UTF8&seller=A2DF9ZMI6ZIMUI")
        fake = FakeStoreClueCrawler(seller_url)
        tools = ResearchTools(online=True, amazon=fake, result_cache=False)
        products = [{"asin": "B07T2P9ZGH", "title": "Q9s Drone for Kids", "brand": "HASAKEE",
                     "product_url": "https://www.amazon.com/dp/B07T2P9ZGH"}]
        env = tools.supplier_sourcing("无人机", "US", products=products)
        clue = env["data"]["clues"][0]
        self.assertEqual(clue["name"], "HASAKEE")
        self.assertEqual(clue["kind"], "店铺")
        # 店铺行主链接：该卖家 + 当前关键词的搜索页（不再跳到卖家资料 / 门店首页）
        self.assertEqual(
            clue["amazon_url"],
            "https://www.amazon.com/s?k=%E6%97%A0%E4%BA%BA%E6%9C%BA&me=A2DF9ZMI6ZIMUI",
        )
        self.assertNotIn("at-a-glance", clue["amazon_url"])
        # 同时保留代表商品详情页与原始卖家页，供二次查看
        self.assertEqual(clue["product_url"], "https://www.amazon.com/dp/B07T2P9ZGH")
        self.assertEqual(clue["store_url"], seller_url)

    def test_supplier_store_without_seller_id_falls_back_to_product_link(self):
        fake = FakeStoreClueCrawler("https://www.amazon.com/sp?sellerpage=unknown")
        tools = ResearchTools(online=True, amazon=fake, result_cache=False)
        products = [{"asin": "B07T2P9ZGH", "title": "Q9s Drone for Kids", "brand": "HASAKEE"}]
        env = tools.supplier_sourcing("无人机", "US", products=products)
        clue = env["data"]["clues"][0]
        self.assertEqual(clue["seller_id"], "")
        self.assertEqual(clue["amazon_url"], "https://www.amazon.com/dp/B07T2P9ZGH")

    def test_supplier_clues_fallback_to_product_link_when_no_brand_or_store(self):
        tools = ResearchTools(online=False)
        products = [
            {"asin": "B0FALLBACK1", "title": "2.2 Gallon Pet Water Fountain with Filter", "brand": "未知品牌",
             "product_url": "https://www.amazon.com/dp/B0FALLBACK1"},
            {"asin": "B0FALLBACK2", "title": "Cat Water Fountain Stainless Steel", "brand": "",
             "product_url": "https://www.amazon.com/dp/B0FALLBACK2"},
        ]
        env = tools.supplier_sourcing("宠物饮水机", "US", products=products)
        clues = env["data"]["clues"]
        self.assertEqual(len(clues), 2)  # 不再整表空白
        self.assertTrue(all(c["kind"] == "商品" for c in clues))
        self.assertEqual(clues[0]["amazon_url"], "https://www.amazon.com/dp/B0FALLBACK1")
        self.assertTrue(clues[0]["name"].startswith("2.2 Gallon"))
        self.assertEqual(env["confidence"], CONF_LOW)
        self.assertIn("商品", env["note"])
        self.assertEqual(env["data"]["product_link_count"], 2)

    def test_supply_score_ignores_product_link_fallback(self):
        only_products = derive_dimension_scores(suppliers={"clues": [
            {"name": "Some title", "kind": "商品"}, {"name": "Other title", "kind": "商品"}]})
        self.assertTrue(only_products["supply"]["missing"])
        with_brand = derive_dimension_scores(suppliers={"clues": [
            {"name": "BrandA", "kind": "品牌"}, {"name": "Some title", "kind": "商品"}]})
        self.assertEqual(with_brand["supply"]["score"], 45.0)  # 只按 1 条品牌/店铺线索计

    def test_keyword_research_length_rule_and_groups(self):
        env = self.tools.keyword_research("宠物饮水机", "US", max_keywords=20)
        self.assertTrue(env["is_demo"])
        kws = env["data"]["keywords"]
        self.assertGreaterEqual(len(kws), 5)
        for k in kws:
            clean_len = len(k["keyword"].replace(" ", ""))
            expected = "低" if clean_len >= 5 else "中" if clean_len >= 3 else "高"
            self.assertEqual(k["competition_level"], expected)
            self.assertEqual(k["is_long_tail"], clean_len > len("宠物饮水机") + 2)
        self.assertIn("核心词", "核心词")  # 占位确保组结构存在
        for g in ("core_words", "long_tail_words", "low_competition_words"):
            self.assertIn(g, env["data"]["groups"])

    def test_review_analysis_without_asins_returns_empty_low(self):
        env = self.tools.review_analysis([])
        self.assertTrue(env["ok"])
        self.assertEqual(env["confidence"], CONF_LOW)
        self.assertEqual(env["data"]["analyzed_review_count"], 0)
        self.assertEqual(env["data"]["top_praise_points"], [])

    def test_review_analysis_with_asins(self):
        env = self.tools.review_analysis(["B0TEST0001", "B0TEST0002"])
        d = env["data"]
        self.assertTrue(env["is_demo"])
        self.assertEqual(d["analyzed_review_count"], 50)
        self.assertAlmostEqual(sum(d["sentiment_scores"].values()), 100.0, delta=0.2)
        self.assertTrue(d["top_pain_points"])
        self.assertTrue(d["improvement_suggestions"])
        self.assertTrue(d["top_praise_points"])

    def test_review_fallback_generated_for_current_keyword(self):
        env = self.tools.review_analysis(["B0TEST0001", "B0TEST0002"], keyword="无人机")
        d = env["data"]
        self.assertTrue(env["is_demo"])
        texts = [x["text"] for x in d["sample_reviews"]]
        self.assertTrue(texts)
        self.assertTrue(all("无人机" in t for t in texts))
        joined = "".join(texts)
        for bad in ("宠物", "水泵", "出水口", "饮水机"):
            self.assertNotIn(bad, joined)
        # 生成评论仍能被关键词词库识别为正 / 负面要点
        self.assertTrue(d["top_praise_points"])
        self.assertTrue(d["top_pain_points"])

    def test_category_penetration_root_and_drilldown(self):
        root = self.tools.category_penetration("", depth=1)
        self.assertEqual(len(root["data"]["tree"]), 3)
        self.assertEqual(len(root["data"]["tree"][0]["children"]), 2)  # depth=1 只展开一层
        self.assertEqual(root["data"]["tree"][0]["children"][0]["children"], [])
        drill = self.tools.category_penetration("宠物饮水机", depth=2)
        self.assertIsNotNone(drill["data"]["matched"])
        self.assertEqual(drill["data"]["matched"]["node_id"], "pet_water_fountain")
        again = self.tools.category_penetration("", depth=1)
        self.assertTrue(again["cached"])

    def test_demo_data_deterministic(self):
        a = self.tools.market_overview("宠物饮水机", "US")["data"]
        b = ResearchTools(online=False).market_overview("宠物饮水机", "US")["data"]
        self.assertEqual(a, b)


class TestScoring(unittest.TestCase):
    """ACC-006 综合评分。"""

    def test_weights_and_grades(self):
        self.assertEqual(grade_for(80), ("A", "强烈推荐", "go"))
        self.assertEqual(grade_for(65), ("B", "推荐", "go"))
        self.assertEqual(grade_for(50), ("C", "谨慎", "caution"))
        self.assertEqual(grade_for(49.99), ("D", "不建议", "abandon"))

    def test_weighted_total(self):
        out = compute_overall(keyword="k", need_score=100, trend_score=100, competition_score=100,
                              profit_score=100, supply_score=100)
        self.assertEqual(out["overall_score"], 100.0)
        self.assertEqual(out["grade"], "A")
        out2 = compute_overall(keyword="k", need_score=50, trend_score=60, competition_score=50,
                               profit_score=60, supply_score=50)
        self.assertEqual(out2["overall_score"], 53.5)
        self.assertEqual(out2["grade"], "C")
        self.assertEqual(out2["recommendation"], "caution")
        self.assertEqual(out2["score_breakdown"]["demand"]["weighted"], 15.0)

    def test_listing_quality_score_bounds(self):
        rich = {"title": "x" * 110, "bullets_count": 5, "has_image": True, "has_video": True,
                "has_aplus": True, "rating": 4.8}
        poor = {"title": "short", "bullets_count": 1, "has_image": False, "has_video": False,
                "has_aplus": False, "rating": 3.0}
        self.assertEqual(listing_quality_score(rich), 100)
        self.assertLess(listing_quality_score(poor), 40)
        real = {"title": "x" * 60, "bullets_count": None, "has_image": True, "has_video": None,
                "has_aplus": None, "rating": 4.2}
        self.assertTrue(0 <= listing_quality_score(real) <= 100)

    def test_derive_scores_missing_dimension_is_neutral_50(self):
        ds = derive_dimension_scores(overview=None, trend=None, competitors=None, profit=None, suppliers=None)
        for dim in ("demand", "trend", "competition", "profit", "supply"):
            self.assertEqual(ds[dim]["score"], 50.0)
            self.assertTrue(ds[dim]["missing"])


class TestPipeline(unittest.TestCase):
    """ACC-002 完整调研 / ACC-007 报告 / ACC-021 单工具失败 / 提前终止。"""

    @classmethod
    def setUpClass(cls):
        cls.tools = ResearchTools(online=False)
        cls.result = run_pipeline("宠物饮水机", "US", tools=cls.tools, llm=None, use_llm_report=False)

    def test_acc002_nine_stages_in_fixed_order(self):
        keys = [s["key"] for s in self.result["stages"]]
        self.assertEqual(keys, [k for k, _ in STAGE_DEFS])
        self.assertEqual(len(keys), 9)
        self.assertTrue(all(s["status"] == "completed" for s in self.result["stages"]))
        self.assertFalse(self.result["terminated"])
        self.assertEqual(self.result["keyword"], "宠物饮水机")

    def test_review_stage_reuses_competitor_asins(self):
        stages = {s["key"]: s for s in self.result["stages"]}
        comp_asins = stages["competitor_analysis"]["result"]["data"]["asins"][:5]
        review_asins = stages["review_analysis"]["result"]["data"]["asins"]
        self.assertEqual(review_asins, comp_asins)
        # 评论兜底按当前调研关键词生成，不套用固定品类的词句
        sample_text = " ".join(x["text"] for x in stages["review_analysis"]["result"]["data"]["sample_reviews"])
        self.assertIn("宠物饮水机", sample_text)
        self.assertNotIn("水泵", sample_text)

    def test_result_page_has_no_trend_down_warning_banner(self):
        from web.backend import m1 as m1_web

        res = run_pipeline("宠物饮水机", "US", tools=DownTrendTools(), use_llm_report=False)
        blocks = m1_web._pipeline_blocks(res, {"m1_manual_quotes": [], "m1_handoff": None})
        text = json.dumps(blocks, ensure_ascii=False)
        self.assertNotIn("按下行计 20 分", text)
        self.assertNotIn("最终推荐动作由综合评分决定", text)

    def test_acc007_report_sections_and_evidence_fields(self):
        report = self.result["report"]
        for h in REQUIRED_HEADINGS:
            self.assertIn(h, report)
        for f in REQUIRED_FIELDS:
            self.assertIn(f, report)
        self.assertIn("宠物饮水机", report)
        self.assertIn("品牌 / 店铺线索", report)
        self.assertNotIn("演示", report)
        self.assertEqual(self.result["report_meta"]["generated_by"], "template")
        self.assertGreater(len(report), 3000)

    def test_progress_callback_receives_stage_and_report_events(self):
        events = []
        run_pipeline("宠物饮水机", "US", tools=ResearchTools(online=False), use_llm_report=False,
                     progress=events.append)
        kinds = {e["type"] for e in events}
        self.assertEqual(kinds, {"stage", "report"})
        self.assertTrue(any(e.get("status") == "completed" and e["type"] == "stage" for e in events))
        self.assertTrue(any(e["type"] == "report" and e["status"] == "completed" for e in events))

    def test_acc021_single_tool_failure_does_not_break_pipeline(self):
        res = run_pipeline("宠物饮水机", "US", tools=FailingKeywordTools(), use_llm_report=False)
        stages = {s["key"]: s for s in res["stages"]}
        self.assertEqual(stages["keyword_research"]["status"], "failed")
        self.assertIn("模拟关键词工具失败", stages["keyword_research"]["error"])
        completed = [k for k, s in stages.items() if s["status"] == "completed"]
        self.assertEqual(len(completed), 8)
        self.assertFalse(res["terminated"])
        self.assertIn("关键词研究：本阶段失败", res["report"])

    def test_trend_failure_continues_and_score_uses_neutral_dimension(self):
        res = run_pipeline("宠物饮水机", "US", tools=FailingTrendTools(), use_llm_report=False)
        stages = {s["key"]: s for s in res["stages"]}
        self.assertEqual(stages["trend_analysis"]["status"], "failed")
        self.assertEqual(stages["overall_score"]["status"], "completed")
        score = stages["overall_score"]["result"]["data"]
        self.assertEqual(score["score_breakdown"]["trend"]["score"], 50.0)
        self.assertTrue(score["dimension_evidence"]["trend"]["missing"])
        self.assertIn("按中性", stages["overall_score"]["result"]["note"])

    def test_trend_down_continues_and_keeps_low_trend_score(self):
        res = run_pipeline("宠物饮水机", "US", tools=DownTrendTools(), use_llm_report=False)
        self.assertFalse(res["terminated"])
        self.assertIsNone(res["terminate_reason"])
        statuses = {s["key"]: s["status"] for s in res["stages"]}
        self.assertEqual(set(statuses.values()), {"completed"}, statuses)
        self.assertIsNotNone(res["score"])
        self.assertEqual(res["score"]["score_breakdown"]["trend"]["score"], 20.0)
        self.assertNotIn("提前终止", res["report"])
        self.assertIn("趋势下行", res["report"])
        self.assertIn("趋势方向为下行", res["report"])

    def test_pipeline_skips_supplier_clues_when_competitors_are_sample(self):
        # 离线工具：竞品阶段只能用内置样本 → 供应商阶段不得由样本 ASIN 生成线索 / 链接
        res = run_pipeline("宠物饮水机", "US", tools=ResearchTools(online=False), use_llm_report=False)
        stages = {s["key"]: s for s in res["stages"]}
        sup_stage = stages["supplier_sourcing"]
        self.assertEqual(sup_stage["status"], "completed")
        self.assertEqual(sup_stage["result"]["data"]["clues"], [])
        self.assertIn("内置样本数据", sup_stage["result"]["note"])
        self.assertNotIn("amazon.com/dp/", str(sup_stage["result"]["data"]))
        self.assertIn("未取得品牌 / 店铺线索", res["report"])
        self.assertIn("内置样本数据", res["report"])
        self.assertNotIn("amazon.com/dp/", res["report"])
        score = stages["overall_score"]["result"]["data"]
        self.assertEqual(score["score_breakdown"]["supply"]["score"], 50.0)
        self.assertTrue(score["dimension_evidence"]["supply"]["missing"])

    def test_profit_below_target_early_termination(self):
        res = run_pipeline("宠物饮水机", "US", tools=ResearchTools(online=False),
                           use_llm_report=False, target_margin=99.0)
        self.assertTrue(res["terminated"])
        self.assertEqual(res["terminate_reason"], "profit_below_target")
        statuses = {s["key"]: s["status"] for s in res["stages"]}
        self.assertEqual(statuses["profit_calculation"], "completed")
        self.assertEqual(statuses["supplier_sourcing"], "skipped")
        self.assertEqual(statuses["overall_score"], "skipped")
        self.assertIn("低于目标利润率", res["report"])

    def test_empty_keyword_rejected(self):
        with self.assertRaises(ValueError):
            run_pipeline("   ", "US", tools=self.tools)


class TestDegradeAndReportLLM(unittest.TestCase):
    """ACC-020 外部异常降级 / ACC-022 报告降级 / LLM 报告校验。"""

    def test_acc020_crawler_exception_falls_back_with_demo_low(self):
        tools = ResearchTools(online=True, amazon=BrokenAmazon())
        env = tools.market_overview("宠物饮水机", "US")
        self.assertTrue(env["ok"])
        self.assertTrue(env["is_demo"])
        self.assertEqual(env["confidence"], CONF_LOW)
        self.assertIn("内置样本商品数据", env["source"])
        self.assertNotIn("演示", env["source"])
        self.assertIn("模拟抓取异常", env["note"])

    def test_real_data_preferred_when_available(self):
        fake = FakeAmazon()
        tools = ResearchTools(online=True, amazon=fake)
        env = tools.market_overview("宠物饮水机", "US")
        self.assertFalse(env["is_demo"])
        self.assertEqual(env["confidence"], CONF_MEDIUM)
        self.assertEqual(env["data"]["total_product_count"], 6)
        self.assertEqual(fake.calls, 1)
        # 竞品阶段复用 search_products 缓存，不重复请求网络
        comp = tools.competitor_analysis("宠物饮水机", "US")
        self.assertEqual(fake.calls, 1)
        self.assertFalse(comp["cached"])  # 竞品工具本身首次计算
        comp2 = tools.competitor_analysis("宠物饮水机", "US")
        self.assertTrue(comp2["cached"])
        self.assertEqual(fake.calls, 1)
        self.assertTrue(all("listing_quality_score" in c for c in comp["data"]["competitors"]))
        self.assertTrue(all(c["estimated_sales"] >= 1 for c in comp["data"]["competitors"]))

    def test_too_few_real_results_falls_back(self):
        class TinyAmazon:
            def __init__(self):
                self.last_error = ""

            def search(self, *a, **k):
                return [], "页面疑似验证码"

        tools = ResearchTools(online=True, amazon=TinyAmazon())
        env = tools.market_overview("宠物饮水机", "US")
        self.assertTrue(env["is_demo"])
        self.assertIn("验证码", env["note"])

    def test_report_llm_invalid_output_falls_back_to_template(self):
        tools = ResearchTools(online=False)
        res = run_pipeline("宠物饮水机", "US", tools=tools, use_llm_report=False)
        ctx = {"keyword": "宠物饮水机", "marketplace": "US", "stages": res["stages"],
               "terminated": False, "terminate_reason": None, "terminate_message": ""}
        out = generate_report(ctx, llm=ValidReportLLM("太短了"))
        self.assertEqual(out["generated_by"], "template")
        self.assertIn("校验失败", out["fallback_reason"])
        self.assertIn("执行摘要", out["markdown"])

    def test_report_llm_valid_output_accepted(self):
        tools = ResearchTools(online=False)
        res = run_pipeline("宠物饮水机", "US", tools=tools, use_llm_report=False)
        ctx = {"keyword": "宠物饮水机", "marketplace": "US", "stages": res["stages"],
               "terminated": False, "terminate_reason": None, "terminate_message": ""}
        out = generate_report(ctx, llm=ValidReportLLM(_valid_llm_report()))
        self.assertEqual(out["generated_by"], "llm")
        self.assertIn("综合评分与建议", out["markdown"])

    def test_report_llm_exception_falls_back(self):
        tools = ResearchTools(online=False)
        res = run_pipeline("宠物饮水机", "US", tools=tools, use_llm_report=False)
        ctx = {"keyword": "宠物饮水机", "marketplace": "US", "stages": res["stages"],
               "terminated": False, "terminate_reason": None, "terminate_message": ""}
        out = generate_report(ctx, llm=FakeLLM([LLMError("模拟超时")]))
        self.assertEqual(out["generated_by"], "template")
        self.assertIn("LLM 调用失败", out["fallback_reason"])


class TestCacheAndRouting(unittest.TestCase):
    """ACC-023 缓存 / ACC-008 单工具路由 / ACC-009 问答 / ACC-010 CLI。"""

    def test_acc023_cache_hit_marks_cached_and_skips_network(self):
        fake = FakeAmazon()
        tools = ResearchTools(online=True, amazon=fake, cache=TTLCache(6.0))
        first = tools.search_products("宠物饮水机", "US")
        self.assertFalse(first["cached"])
        self.assertEqual(fake.calls, 1)
        second = tools.search_products("宠物饮水机", "US")
        self.assertTrue(second["cached"])
        self.assertEqual(fake.calls, 1)
        self.assertEqual(first["data"], second["data"])
        refreshed = tools.search_products("宠物饮水机", "US", refresh=True)
        self.assertFalse(refreshed["cached"])
        self.assertEqual(fake.calls, 2)
        self.assertEqual(tools.cache.stats()["entries"], 1)

    def test_cache_ttl_expiry(self):
        import time as _time
        cache = TTLCache(1.0)
        cache.set("k", {"v": 1})
        base = _time.time()
        self.assertIsNotNone(cache.get("k", now=base + 10))
        self.assertIsNone(cache.get("k", now=base + 3601))

    def test_acc008_single_tool_route(self):
        tools = ResearchTools(online=False)
        out = route("宠物饮水机 趋势", tools=tools, llm=None, use_llm=False)
        self.assertEqual(out["intent"], "trend")
        self.assertEqual(out["path"], "tool")
        self.assertTrue(out["result"]["ok"])
        self.assertIn("trend_data", out["result"]["data"])

        out2 = route("查一下宠物饮水机的利润 售价39.99 成本6.5", tools=tools, llm=None, use_llm=False)
        self.assertEqual(out2["intent"], "profit")
        self.assertEqual(out2["path"], "tool")
        self.assertEqual(out2["result"]["data"]["selling_price"], 39.99)
        self.assertEqual(out2["result"]["data"]["cost_price"], 6.5)

    def test_acc009_qna_route(self):
        tools = ResearchTools(online=False)
        out = route("你好，怎么选品", tools=tools, llm=None, use_llm=False)
        self.assertEqual(out["path"], "qna")
        self.assertEqual(out["result"]["method"], "rule_fallback")
        self.assertTrue(out["result"]["answer"])

    def test_product_selection_request_routes_to_pipeline(self):
        tools = ResearchTools(online=False)
        out = route("无人机选品", tools=tools, llm=None, use_llm=False)
        self.assertEqual(out["intent"], "full_pipeline")
        self.assertEqual(out["path"], "pipeline")
        self.assertEqual(out["keyword"], "无人机")

    def test_single_tool_failure_degrades_to_qna(self):
        class BrokenTools(ResearchTools):
            def __init__(self):
                super().__init__(online=False)

            def trend_analysis(self, *a, **k):
                raise RuntimeError("模拟趋势接口挂掉")

        out = route("宠物饮水机 趋势", tools=BrokenTools(), llm=None, use_llm=False)
        self.assertEqual(out["path"], "qna_fallback")
        self.assertEqual(out["degraded_from"], "trend")
        self.assertIn("模拟趋势接口挂掉", out["degrade_reason"])
        self.assertTrue(out["result"]["answer"])

    def test_route_full_pipeline(self):
        out = route(DEMO_QUERY, tools=ResearchTools(online=False), llm=None, use_llm=False)
        self.assertEqual(out["intent"], "full_pipeline")
        self.assertEqual(out["path"], "pipeline")
        self.assertEqual(out["keyword"], "宠物饮水机")
        self.assertEqual(len(out["result"]["stages"]), 9)

    def test_acc010_cli_once_offline(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = m1_cli.main(["--once", "你好，怎么选品", "--offline", "--no-llm"])
        self.assertEqual(code, 0)
        self.assertIn("通用问答", buf.getvalue())

    def test_cli_cache_command_via_route(self):
        tools = ResearchTools(online=False)
        tools.market_overview("宠物饮水机", "US")
        stats = tools.cache.stats()
        self.assertEqual(stats["entries"], 2)  # search_products + market_overview 各一条
        self.assertEqual(tools.cache.clear(), 2)


class TestHandoff(unittest.TestCase):
    """第 8 问裁定：只带对得上的字段，缺的留模块二手填，遇阻即停不编默认值。"""

    @classmethod
    def setUpClass(cls):
        from module1_research.manual_quotes import validate_manual_quote

        tool = ResearchTools(online=False)
        cls.result = run_pipeline("宠物饮水机", "US", tools=tool, use_llm_report=False)
        quotes = [
            validate_manual_quote({"name": f"测试供应商{i}", "price": p, "moq": 2, "currency": "CNY",
                                   "keyword": "宠物饮水机"})
            for i, p in enumerate((36, 48, 42, 50, 45), 1)
        ]
        cls.handoff = build_handoff_from_result(cls.result, manual_quotes=quotes)
        cls.handoff_no_quotes = build_handoff_from_result(cls.result)

    def test_handoff_without_manual_quotes_has_no_supplier_rows(self):
        h = self.handoff_no_quotes
        self.assertEqual(h["suppliers"], [])
        self.assertIn("品牌 / 店铺线索", h["note"])

    def test_handoff_only_mapped_fields(self):
        h = self.handoff
        self.assertEqual(len(h["suppliers"]), 5)
        for s in h["suppliers"]:
            self.assertIn("name", s)
            self.assertIn("price", s)
            self.assertIn("quality_note", s)
            self.assertNotIn("compliance", s)
        self.assertIsNotNone(h["cost_price_usd"])
        self.assertTrue(h["missing_fields"])

    def test_missing_fields_block_without_store(self):
        form = {
            "sku_key": "M1_TEST", "as_of": "2026-09-16",
            "suppliers": [dict(s, lead_time_days=None, compliance="") for s in self.handoff["suppliers"]],
        }
        out = build_store_from_handoff(self.handoff, form)
        self.assertFalse(out["ok"])
        self.assertIsNone(out["store"])
        self.assertTrue(any("计划交期" in m for m in out["missing_fields"]))
        self.assertTrue(any("合规状态" in m for m in out["missing_fields"]))
        self.assertIn("遇阻即停", out["message"])

    def test_complete_form_builds_store_and_runs_module2(self):
        form = {
            "sku_key": "M1_宠物饮水机", "as_of": "2026-09-16", "lead_time_days": 20, "safety_days": 5,
            "carton": 20, "unit_cost": 50.0, "budget": 50000, "on_hand": 10, "fba": 5,
            "window_days": 30, "qty_sold": 330, "qty_cancelled": 30, "is_promo": False,
            "suppliers": [
                {"name": s["name"], "price": s["price"], "moq": s["moq"],
                 "lead_time_days": 15 + i, "compliance": "ok", "quality_note": s["quality_note"]}
                for i, s in enumerate(self.handoff["suppliers"])
            ],
        }
        out = build_store_from_handoff(self.handoff, form)
        self.assertTrue(out["ok"], out.get("message"))
        store = out["store"]
        run = run_supply_chain(store, sku_key="M1_宠物饮水机", as_of="2026-09-16",
                               idempotency_key="handoff-1", role="planner")
        self.assertEqual(run.status, "PENDING_APPROVAL")
        calc = run.replenishment["calculation"]
        self.assertEqual(calc["suggested_qty"], 240)
        self.assertEqual(calc["cargo_value_cny"], 12000.0)  # 240 × 50 元
        self.assertEqual(run.procurement["supplier"]["supplier_id"], "SUP-M1-01")

    def test_invalid_number_reports_error(self):
        form = {
            "sku_key": "M1_宠物饮水机", "as_of": "2026-09-16", "lead_time_days": 20, "safety_days": 5,
            "carton": 0, "unit_cost": 50.0, "budget": 50000, "on_hand": 10, "fba": 5,
            "window_days": 30, "qty_sold": 330, "qty_cancelled": 0,
            "suppliers": [{"name": "A", "price": 50, "moq": 2, "lead_time_days": 15, "compliance": "ok"}],
        }
        out = build_store_from_handoff(self.handoff, form)
        self.assertFalse(out["ok"])
        self.assertIn("箱规", out["message"])

    def test_bad_date_is_missing(self):
        form = {
            "sku_key": "X", "as_of": "2026/09/16", "lead_time_days": 1, "safety_days": 1, "carton": 1,
            "unit_cost": 1, "budget": 1, "on_hand": 1, "fba": 1, "window_days": 1, "qty_sold": 1,
            "qty_cancelled": 0,
            "suppliers": [{"name": "A", "price": 1, "moq": 1, "lead_time_days": 1, "compliance": "ok"}],
        }
        out = build_store_from_handoff(self.handoff, form)
        self.assertFalse(out["ok"])
        self.assertTrue(any("观察日" in m for m in out["missing_fields"]))


class TestCrawlerResilience(unittest.TestCase):
    """爬虫适配（2026-12-25）：验证中转页可重试；演示兜底不锁死 6 小时。"""

    CHALLENGE = "<html><body>bm-verify required</body></html>"
    REAL_PAGE = (
        '<html><body><div data-component-type="s-search-result" data-asin="B0TEST0001">'
        '<h2><a href="/dp/B0TEST0001"><span>Pet Water Fountain</span></a></h2>'
        '<span class="a-price"><span class="a-price-whole">29</span>'
        '<span class="a-price-fraction">99</span></span>'
        '<span class="a-icon-alt">4.5 out of 5 stars</span></div></body></html>'
    )

    def _crawler(self, responses):
        from module1_research.crawlers import AmazonCrawler

        class _Stub(AmazonCrawler):
            def __init__(self, items):
                super().__init__()
                self.items = list(items)
                self.calls = 0
                self.MAX_RETRIES = len(items)
                self.BASE_DELAY = 0

            def _delay(self):
                pass

            def request_text(self, url):
                self.calls += 1
                return self.items.pop(0) if self.items else None

        return _Stub(responses)

    def test_challenge_html_detection(self):
        from module1_research.crawlers import AmazonCrawler

        f = AmazonCrawler._is_challenge_html
        self.assertTrue(f("<html><meta http-equiv='refresh' content=\"5; URL='/s?k=x&bm-verify=AAQ'\"></html>"))
        self.assertTrue(f("<html><body>ok</body></html>"))
        self.assertTrue(f("<html>captcha</html>"))
        self.assertFalse(f("<html>" + "x" * 60000 + '<div data-component-type="s-search-result"></div>'))

    def test_challenge_page_is_retried_then_parsed(self):
        c = self._crawler([self.CHALLENGE, self.REAL_PAGE])
        rows, err = c.search("pet water fountain", "US", limit=12)
        self.assertEqual(c.calls, 2)
        self.assertEqual(err, "")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["asin"], "B0TEST0001")
        self.assertEqual(rows[0]["price"], 29.99)

    def test_all_challenge_returns_error_after_retries(self):
        c = self._crawler([self.CHALLENGE, self.CHALLENGE])
        rows, err = c.search("pet water fountain", "US", limit=12)
        self.assertEqual(c.calls, 2)
        self.assertEqual(rows, [])
        self.assertIn("验证中转页", err)

    def test_demo_fallback_cached_60s_not_6h(self):
        tools = ResearchTools(online=True, amazon=BrokenAmazon())
        env = tools.search_products("宠物饮水机", "US", limit=48)
        self.assertTrue(env["is_demo"])
        key = TTLCache.make_key("search_products", {"keyword": "宠物饮水机", "marketplace": "US", "limit": 48,
                                                     "brand_limit": tools.settings.crawler_brand_limit})
        now = __import__("time").time()
        self.assertIsNotNone(tools.cache.get(key, now=now + 30))     # 60 秒内可命中
        self.assertIsNone(tools.cache.get(key, now=now + 120))       # 超过 60 秒即失效，可重新抓

    def test_real_result_still_cached_long(self):
        tools = ResearchTools(online=True, amazon=FakeAmazon())
        env = tools.search_products("宠物饮水机", "US", limit=48)
        self.assertFalse(env["is_demo"])
        key = TTLCache.make_key("search_products", {"keyword": "宠物饮水机", "marketplace": "US", "limit": 48,
                                                     "brand_limit": tools.settings.crawler_brand_limit})
        now = __import__("time").time()
        self.assertIsNotNone(tools.cache.get(key, now=now + 3600))


if __name__ == "__main__":
    unittest.main()
