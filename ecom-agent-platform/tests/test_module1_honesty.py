"""模块一数据诚实性改进测试：可配置汇率、成本来源标注与成本价重算、竞品标注、手动报价。"""
from __future__ import annotations

import os
import unittest

from module1_research.common import FX_TO_USD_NOTE, fx_source_label, fx_table, to_usd
from module1_research.handoff import build_handoff_from_result
from module1_research.manual_quotes import (
    add_manual_quotes,
    clear_manual_quotes_for_keyword,
    load_manual_quotes,
    lowest_quote,
    manual_quote_cost_usd,
    parse_manual_quotes_csv,
    quotes_for_keyword,
    save_manual_quotes,
    validate_manual_quote,
)
from module1_research.pipeline import apply_cost_override, pipeline_stage_map, run_pipeline
from module1_research.tools import (
    ACCESSORY_FLAG,
    VARIANT_FLAG,
    ResearchTools,
    annotate_competitor_flags,
    competitor_flag_note,
)

ENV_KEYS = ("FX_RATES", "FX_RATES_DATE", "RESULT_CACHE_PATH", "CRAWLER_BRAND_CACHE")


class _PipelineFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._old_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["RESULT_CACHE_PATH"] = "off"
        os.environ["CRAWLER_BRAND_CACHE"] = "off"
        cls.res = run_pipeline("宠物饮水机", "US", tools=ResearchTools(online=False), use_llm_report=False)

    @classmethod
    def tearDownClass(cls) -> None:
        for k, v in cls._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class FxOverrideTest(unittest.TestCase):
    def tearDown(self) -> None:
        for k in ("FX_RATES", "FX_RATES_DATE"):
            os.environ.pop(k, None)

    def test_defaults_unchanged_without_env(self) -> None:
        self.assertEqual(fx_table()["GBP"], 0.79)
        self.assertEqual(to_usd(90, "GBP"), round(90 / 0.79, 2))
        self.assertEqual(fx_source_label("GBP"), FX_TO_USD_NOTE)

    def test_env_override_changes_rate_and_label(self) -> None:
        os.environ["FX_RATES"] = "GBP=0.9, EUR=0.95, BAD=x, NEG=-1"
        os.environ["FX_RATES_DATE"] = "2026-12-28"
        table = fx_table()
        self.assertEqual(table["GBP"], 0.9)
        self.assertEqual(table["EUR"], 0.95)
        self.assertNotIn("BAD", table)
        self.assertNotIn("NEG", table)
        self.assertEqual(to_usd(90, "GBP"), 100.0)
        self.assertEqual(to_usd(150, "JPY"), 1.0)  # 未覆盖币种仍用静态值
        self.assertIn("配置汇率 FX_RATES", fx_source_label("GBP"))
        self.assertIn("2026-12-28", fx_source_label("GBP"))
        self.assertEqual(fx_source_label("JPY"), FX_TO_USD_NOTE)

    def test_date_optional(self) -> None:
        os.environ["FX_RATES"] = "GBP=0.9"
        self.assertIn("未填写", fx_source_label("GBP"))


class PipelineCostTest(_PipelineFixture):
    def test_default_profit_marks_default_cost_estimate(self) -> None:
        env = pipeline_stage_map(self.res)["profit_calculation"]["result"]
        data = env["data"]
        self.assertEqual(data["cost_source"], "default_estimate")
        self.assertIn("默认成本估算", data["cost_basis"])
        self.assertIn("成本价为默认估算", env["note"])
        self.assertIn("默认成本估算", pipeline_stage_map(self.res)["profit_calculation"]["summary"])

    def test_apply_cost_override_recomputes_profit_score_and_report(self) -> None:
        old_env = pipeline_stage_map(self.res)["profit_calculation"]["result"]
        old_net = old_env["data"]["net_profit"]
        old_cost = old_env["data"]["cost_price"]
        old_score = self.res["score"]["overall_score"]
        new_res = apply_cost_override(self.res, 18.5, tools=ResearchTools(online=False))
        new_env = pipeline_stage_map(new_res)["profit_calculation"]["result"]
        self.assertEqual(new_env["data"]["cost_price"], 18.5)
        self.assertEqual(new_env["data"]["cost_source"], "user_input")
        self.assertIn("用户输入", new_env["data"]["cost_basis"])
        self.assertLess(new_env["data"]["net_profit"], old_net)
        self.assertLessEqual(new_res["score"]["overall_score"], old_score)
        self.assertIn("用户输入的采购成本", new_res["report"])
        self.assertIn(f"{new_env['data']['net_profit']:.2f}", new_res["report"])
        self.assertEqual(new_res["report_meta"]["generated_by"], "template")
        self.assertIn("成本价", new_res["report_meta"]["fallback_reason"])
        # 原结果不能被原地改掉
        self.assertEqual(pipeline_stage_map(self.res)["profit_calculation"]["result"]["data"]["cost_price"], old_cost)

    def test_apply_cost_override_rejects_invalid(self) -> None:
        for bad in (0, -1, "abc", None):
            with self.assertRaises(ValueError):
                apply_cost_override(self.res, bad, tools=ResearchTools(online=False))

    def test_apply_cost_override_raises_when_profit_stage_missing(self) -> None:
        with self.assertRaises(ValueError):
            apply_cost_override({"stages": []}, 10)


class CompetitorFlagTest(_PipelineFixture):
    def _comps(self) -> list[dict]:
        return [
            {"asin": "B1", "title": "PETLIBRO Replacement Filters for Water Fountain",
             "brand": "UnknownBrandX", "price": None, "rating": None},
            {"asin": "B2", "title": "Pet Water Fountain with Filter", "brand": "Veken",
             "price": 30.0, "rating": 4.5},
            {"asin": "B3", "title": "Veken Pet Fountain Stainless", "brand": "Veken",
             "price": 25.0, "rating": 4.4},
            {"asin": "B4", "title": "Veken Pet Fountain Stainless", "brand": "Veken",
             "price": 25.0, "rating": 4.4},
            {"asin": "B5", "title": "Veken Pet Fountain Stainless", "brand": "OtherBrand",
             "price": 25.0, "rating": 4.4},
        ]

    def test_flags_only_label_and_do_not_mutate_stats_fields(self) -> None:
        comps = self._comps()
        before = [(c["asin"], c["price"], c["rating"], c["brand"]) for c in comps]
        summary = annotate_competitor_flags(comps)
        self.assertEqual(summary, {"accessory_count": 1, "duplicate_variant_count": 2})
        by_asin = {c["asin"]: c["flags"] for c in comps}
        self.assertEqual(by_asin["B1"], [ACCESSORY_FLAG])
        self.assertEqual(by_asin["B2"], [])      # 主机带 filter 不误判为配件
        self.assertIn(VARIANT_FLAG, by_asin["B3"])
        self.assertIn(VARIANT_FLAG, by_asin["B4"])
        self.assertEqual(by_asin["B5"], [])      # 不同品牌不算同款变体
        after = [(c["asin"], c["price"], c["rating"], c["brand"]) for c in comps]
        self.assertEqual(before, after)
        note = competitor_flag_note(summary)
        self.assertIn("疑似配件 1 条", note)
        self.assertIn("同款变体 2 条", note)
        self.assertIn("不删除", note)

    def test_no_flag_note_when_clean(self) -> None:
        comps = [{"asin": "A", "title": "Water Fountain", "brand": "A", "price": 10.0, "rating": 4.0}]
        summary = annotate_competitor_flags(comps)
        self.assertEqual(summary, {"accessory_count": 0, "duplicate_variant_count": 0})
        self.assertIn("未发现", competitor_flag_note(summary))

    def test_pipeline_competitor_stage_has_flags_and_unchanged_stats(self) -> None:
        data = pipeline_stage_map(self.res)["competitor_analysis"]["result"]["data"]
        self.assertIn("flag_summary", data)
        self.assertIn("flag_note", data)
        self.assertTrue(all("flags" in c for c in data["competitors"]))
        # 统计仍覆盖全部 top 竞品，数量不被标注改变
        self.assertEqual(data["competitor_count"], len(data["competitors"]))


class ManualQuoteTest(_PipelineFixture):
    def test_validate_manual_quote(self) -> None:
        q = validate_manual_quote({"name": " 义乌测试厂 ", "price": "36", "moq": "10",
                                   "lead_time_days": "7", "url": "https://detail.1688.com/offer/1.html"})
        self.assertEqual(q["name"], "义乌测试厂")
        self.assertEqual(q["price"], 36.0)
        self.assertEqual(q["min_order_qty"], 10)
        self.assertEqual(q["lead_time_days"], 7)
        self.assertEqual(q["source"], "用户录入（非爬取）")
        for bad in ({"name": "", "price": 10}, {"name": "x", "price": 0}, {"name": "x", "price": "a"},
                    {"name": "x", "price": 10, "moq": 0}, {"name": "x", "price": 10, "lead_time_days": -3}):
            with self.assertRaises(ValueError):
                validate_manual_quote(bad)

    def test_parse_csv(self) -> None:
        text = "\ufeffname,price,moq,lead_time_days,url\n甲厂,36,10,7,https://a\n\n乙厂,48,,,\n"
        rows = parse_manual_quotes_csv(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["price"], 36.0)
        self.assertEqual(rows[1]["min_order_qty"], 1)
        self.assertIsNone(rows[1]["lead_time_days"])
        with self.assertRaises(ValueError) as ctx:
            parse_manual_quotes_csv("name,price\n甲厂,0\n")
        self.assertIn("第 2 行", str(ctx.exception))
        with self.assertRaises(ValueError):
            parse_manual_quotes_csv("foo,bar\n1,2\n")
        with self.assertRaises(ValueError):
            parse_manual_quotes_csv("")

    def test_cost_usd_and_handoff_prefers_manual(self) -> None:
        quotes = [validate_manual_quote({"name": "甲", "price": 36}),
                  validate_manual_quote({"name": "乙", "price": 48})]
        self.assertEqual(manual_quote_cost_usd(quotes), 5.0)
        self.assertIsNone(manual_quote_cost_usd([]))
        h = build_handoff_from_result(self.res, manual_quotes=quotes)
        self.assertEqual(h["supplier_source"]["source"], "用户录入（非爬取）")
        self.assertFalse(h["supplier_source"]["is_demo"])
        self.assertEqual(len(h["suppliers"]), 2)
        self.assertEqual(h["suppliers"][0]["name"], "甲")
        self.assertIn("用户录入报价", h["suppliers"][0]["quality_note"])
        self.assertEqual(h["cost_price_usd"], 5.0)
        self.assertIn("优先使用用户手动录入", h["note"])

    def test_handoff_without_manual_keeps_stage_data(self) -> None:
        h = build_handoff_from_result(self.res)
        sup_data = pipeline_stage_map(self.res)["supplier_sourcing"]["result"]["data"]
        self.assertEqual(len(h["suppliers"]), len(sup_data.get("suppliers", [])))
        self.assertEqual(h["suppliers"], [])
        self.assertFalse(h["supplier_source"]["is_demo"])
        self.assertNotIn("优先使用用户手动录入", h["note"])
        self.assertIn("品牌 / 店铺线索不含报价", h["note"])

    def test_currency_and_mixed_cost(self) -> None:
        cny = validate_manual_quote({"name": "甲", "price": 72, "currency": "CNY"})
        usd = validate_manual_quote({"name": "乙", "price": 8, "currency": "usd", "keyword": "宠物饮水机"})
        self.assertEqual(cny["currency"], "CNY")
        self.assertEqual(usd["currency"], "USD")
        self.assertEqual(usd["keyword"], "宠物饮水机")
        # 72 CNY 折 10 USD；8 USD 更低 → 成本取 8.0
        self.assertEqual(manual_quote_cost_usd([cny, usd]), 8.0)
        self.assertEqual(lowest_quote([cny, usd])[0]["name"], "乙")
        with self.assertRaises(ValueError):
            validate_manual_quote({"name": "丙", "price": 10, "currency": "XYZ"})
        # CSV 支持 currency 列；未填默认 CNY
        rows = parse_manual_quotes_csv("name,price,currency\n乙厂,8,USD\n甲厂,72,\n")
        self.assertEqual(rows[0]["currency"], "USD")
        self.assertEqual(rows[1]["currency"], "CNY")

    def test_quotes_scoped_by_keyword(self) -> None:
        a = validate_manual_quote({"name": "甲", "price": 36, "keyword": "宠物饮水机"})
        b = validate_manual_quote({"name": "乙", "price": 12, "keyword": "硅胶折叠水瓶"})
        self.assertEqual([q["name"] for q in quotes_for_keyword([a, b], "宠物饮水机")], ["甲"])
        self.assertEqual([q["name"] for q in quotes_for_keyword([a, b], "硅胶折叠水瓶")], ["乙"])
        self.assertEqual(quotes_for_keyword([a, b], "其他"), [])
        self.assertEqual(quotes_for_keyword([a, b], ""), [])

    def test_save_load_roundtrip_and_disable(self) -> None:
        import tempfile
        from pathlib import Path

        q = validate_manual_quote({"name": "甲", "price": 36, "currency": "CNY", "lead_time_days": 7,
                                   "keyword": "宠物饮水机", "moq": 10})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "sub" / "manual_quotes.json"
            self.assertEqual(save_manual_quotes([q], p), str(p))
            self.assertTrue(p.exists())
            loaded = load_manual_quotes(p)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["name"], "甲")
            self.assertEqual(loaded[0]["keyword"], "宠物饮水机")
            self.assertEqual(loaded[0]["lead_time_days"], 7)
            self.assertEqual(loaded[0]["created_at"], q["created_at"])
            # 损坏文件 → 空列表，不抛异常
            p.write_text("{not json", encoding="utf-8")
            self.assertEqual(load_manual_quotes(p), [])
        # 关闭持久化 / 文件不存在
        self.assertEqual(save_manual_quotes([q], "off"), "")
        self.assertEqual(load_manual_quotes("off"), [])
        self.assertEqual(load_manual_quotes("/nonexistent/dir/manual_quotes.json"), [])

    def test_handoff_manual_currency_convert_and_lead_time(self) -> None:
        quotes = [validate_manual_quote({"name": "美厂", "price": 10, "currency": "USD",
                                         "lead_time_days": 7, "keyword": "宠物饮水机"})]
        h = build_handoff_from_result(self.res, manual_quotes=quotes)
        row = h["suppliers"][0]
        self.assertEqual(row["price"], 72.0)  # 10 USD × 7.2 → 人民币口径
        self.assertEqual(row["currency"], "CNY")
        self.assertEqual(row["original_currency"], "USD")
        self.assertEqual(row["lead_time_days"], 7)
        self.assertIn("原币 USD", row["quality_note"])
        self.assertIn("折 ¥72", row["quality_note"])
        self.assertEqual(h["cost_price_usd"], 10.0)

    def test_add_merges_disk_changes_from_other_session(self) -> None:
        """跨会话追加：后保存的会话不抹掉另一个会话已写入磁盘的报价。"""
        import tempfile
        from pathlib import Path

        a1 = validate_manual_quote({"name": "甲", "price": 36, "keyword": "宠物饮水机"})
        a2 = validate_manual_quote({"name": "乙", "price": 12, "keyword": "硅胶折叠水瓶"})
        a3 = validate_manual_quote({"name": "丙", "price": 20, "keyword": "宠物饮水机"})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "manual_quotes.json"
            all_a, saved = add_manual_quotes([a1], current=[], path=p)
            self.assertEqual(saved, str(p))
            # 会话 B 持有更早的空快照，保存乙 → 甲不能被抹掉
            all_b, _ = add_manual_quotes([a2], current=[], path=p)
            self.assertEqual([q["name"] for q in all_b], ["甲", "乙"])
            # 会话 A 仍拿着旧快照 [甲] 再保存丙 → 乙不能被抹掉
            all_a2, saved2 = add_manual_quotes([a3], current=[a1], path=p)
            self.assertTrue(saved2)
            self.assertEqual([q["name"] for q in all_a2], ["甲", "乙", "丙"])
            self.assertEqual([q["name"] for q in load_manual_quotes(p)], ["甲", "乙", "丙"])
            # 重复添加同一条不重复入库
            again, _ = add_manual_quotes([a1], current=all_a2, path=p)
            self.assertEqual(len(again), 3)
        # 写盘失败：内存合并结果照常返回，写入路径为空串
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "manual_quotes.json"
            blocked.mkdir()
            merged, saved3 = add_manual_quotes([a1], current=[], path=blocked)
            self.assertEqual(saved3, "")
            self.assertEqual([q["name"] for q in merged], ["甲"])

    def test_clear_only_current_keyword_and_keeps_other_sessions(self) -> None:
        """清空只删当前关键词；保存前重读磁盘，保留别的会话新增的其他关键词报价。"""
        import tempfile
        from pathlib import Path

        q_a = validate_manual_quote({"name": "甲", "price": 36, "keyword": "宠物饮水机"})
        q_b = validate_manual_quote({"name": "乙", "price": 12, "keyword": "硅胶折叠水瓶"})
        q_c = validate_manual_quote({"name": "丙", "price": 9, "keyword": "猫抓板"})
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "manual_quotes.json"
            add_manual_quotes([q_a, q_b], current=[], path=p)
            # 另一个会话新增了其他关键词的丙（磁盘最新），但当前会话快照里没有丙
            add_manual_quotes([q_c], current=[q_a, q_b], path=p)
            rest, removed, saved = clear_manual_quotes_for_keyword("宠物饮水机", current=[q_a], path=p)
            self.assertEqual(removed, 1)
            self.assertEqual(saved, str(p))
            self.assertEqual([q["name"] for q in rest], ["乙", "丙"])
            self.assertEqual([q["name"] for q in load_manual_quotes(p)], ["乙", "丙"])
        # 写盘失败：返回空串，由调用方决定提示；内存仍按意图清掉当前关键词
        with tempfile.TemporaryDirectory() as tmp:
            blocked = Path(tmp) / "manual_quotes.json"
            blocked.mkdir()
            rest2, removed2, saved2 = clear_manual_quotes_for_keyword("宠物饮水机", current=[q_a], path=blocked)
            self.assertEqual(removed2, 1)
            self.assertEqual(rest2, [])
            self.assertEqual(saved2, "")


if __name__ == "__main__":
    unittest.main()
