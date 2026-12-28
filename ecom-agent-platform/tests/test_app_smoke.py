"""界面冒烟测试（Streamlit AppTest，离线、隔离缓存路径，不联网）。

覆盖两类「后端状态正确但页面反馈不对」的回归点：
1. 模块二写入 ERP：st.rerun() 后成功提示仍在（一次性，不重复显示），回执指标同时可见；
2. 模块四提交回执：文案标明「提交时状态」，审批/执行推进后快照不回写，审批单状态实时刷新；
3. 模块二端到端检查点横幅：标题随审批状态变化（PENDING 写等待审批，APPROVED 写等待恢复）；
4. CR5 估计口径与竞品品牌覆盖的页面文案（纯函数，不改变既有计算）。

运行：python -X utf8 -m unittest discover -s tests -q
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from streamlit.testing.v1 import AppTest

APP_PATH = str(Path(__file__).resolve().parents[1] / "app.py")
ENV_KEYS = ("RESULT_CACHE_PATH", "CRAWLER_BRAND_CACHE", "MANUAL_QUOTES_PATH")


def _btn(at: AppTest, *, key: str | None = None, label: str | None = None, prefix: str | None = None):
    """按 key / label / key 前缀找页面上的按钮，找不到直接失败（避免静默漏测）。"""
    for b in at.button:
        if key is not None and getattr(b, "key", None) == key:
            return b
        if label is not None and b.label == label:
            return b
        if prefix is not None and str(getattr(b, "key", "") or "").startswith(prefix):
            return b
    raise AssertionError(
        f"button not found: key={key!r} label={label!r} prefix={prefix!r}; "
        f"have={[(getattr(b, 'key', None), b.label) for b in at.button]}"
    )


class AppSmokeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._old_env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["RESULT_CACHE_PATH"] = os.path.join(self._tmp.name, "result_cache.json")
        os.environ["CRAWLER_BRAND_CACHE"] = os.path.join(self._tmp.name, "brand_cache.json")
        os.environ["MANUAL_QUOTES_PATH"] = os.path.join(self._tmp.name, "manual_quotes.json")

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _new_app(self) -> AppTest:
        at = AppTest.from_file(APP_PATH, default_timeout=30)
        at.run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        return at

    def test_erp_write_success_message_survives_rerun(self) -> None:
        """写入 ERP 后：success 提示在 rerun 之后仍然显示一次，回执指标可见。"""
        at = self._new_app()
        _btn(at, key="nav_m2_replenish").click().run()
        _btn(at, label="计算补货量").click().run()
        self.assertTrue(any("补货建议：240" in s.value for s in at.success))
        _btn(at, key="nav_m2_purchase").click().run()
        _btn(at, label="创建采购单并提交审批").click().run()
        _btn(at, prefix="m2_approve_").click().run()
        _btn(at, key="nav_m2_erp").click().run()
        _btn(at, prefix="m2_erp_write_").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("ERP 已受理" in s.value for s in at.success),
                        [s.value for s in at.success])
        self.assertTrue(any(m.label == "ERP 回执 PO 号" for m in at.metric))
        # 一次性提示：再运行一次不再重复显示
        at.run()
        self.assertFalse(any("ERP 已受理" in s.value for s in at.success),
                         [s.value for s in at.success])

    def test_m4_receipt_is_submit_time_snapshot_while_approval_advances(self) -> None:
        """模块四：回执标明提交时状态；批准/执行后审批单前进，回执快照不变。"""
        at = self._new_app()
        _btn(at, key="nav_m4_experiment").click().run()
        _btn(at, key="m4_submit_btn").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        receipts = [s.value for s in at.success if "提交回执" in s.value]
        self.assertEqual(len(receipts), 1, [s.value for s in at.success])
        self.assertIn("提交回执（提交时状态 PENDING）", receipts[0])
        self.assertEqual(len(at.get("download_button")), 2)

        _btn(at, prefix="m4_approve_").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("提交回执（提交时状态 PENDING）" in s.value for s in at.success),
                        [s.value for s in at.success])
        self.assertTrue(any(str(getattr(b, "key", "") or "").startswith("m4_confirm_")
                            for b in at.button))

        _btn(at, prefix="m4_confirm_").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("提交回执（提交时状态 PENDING）" in s.value for s in at.success))
        self.assertFalse(any(str(getattr(b, "key", "") or "").startswith("m4_confirm_")
                             for b in at.button))

    def test_e2e_checkpoint_banner_follows_approval_state(self) -> None:
        """端到端检查点横幅：PENDING 写等待审批，APPROVED 改说已通过等待恢复。"""
        at = self._new_app()
        _btn(at, key="nav_m2_replenish").click().run()
        _btn(at, label="计算补货量").click().run()
        _btn(at, key="nav_m2_e2e").click().run()
        _btn(at, key="m2_run_btn").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("检查点：等待审批" in w.value for w in at.warning),
                        [w.value for w in at.warning])
        _btn(at, prefix="m2_r_approve_").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("审批已通过，等待从检查点恢复" in i.value for i in at.info),
                        [i.value for i in at.info])
        self.assertFalse(any("审批未完成时" in w.value for w in at.warning),
                         [w.value for w in at.warning])

    def test_module1_cost_override_and_manual_quote_ui(self) -> None:
        """模块一：演示成本有标记；输入成本可重算利润/综合分；手动报价可保存并在页面展示。"""
        from module1_research.pipeline import pipeline_stage_map, run_pipeline
        from module1_research.tools import ResearchTools

        res = run_pipeline("宠物饮水机", "US", tools=ResearchTools(online=False), use_llm_report=False)
        out = {"path": "pipeline", "intent": "full_pipeline", "intent_label": "全流程调研",
               "keyword": "宠物饮水机", "marketplace": "US", "recognition": {"method": "rule"}, "result": res}
        at = self._new_app()
        at.session_state["m1_last"] = out
        at.run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("成本来源：演示货源估值" in w.value for w in at.warning),
                        [w.value for w in at.warning])
        self.assertTrue(any("用户录入的真实供应商报价" in m.value for m in at.markdown))

        cost_input = [x for x in at.number_input
                      if str(getattr(x, "key", "") or "").startswith("m1_cost_override_val::")][0]
        cost_input.set_value(18.5)
        _btn(at, label="按此成本重算利润与综合分").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("成本来源：用户输入" in s.value for s in at.success),
                        [s.value for s in at.success])
        new_res = at.session_state["m1_last"]["result"]
        prof = pipeline_stage_map(new_res)["profit_calculation"]["result"]["data"]
        self.assertEqual(prof["cost_price"], 18.5)
        self.assertEqual(prof["cost_source"], "user_input")

        for x in at.text_input:
            if getattr(x, "key", None) == "m1pipe_mq_name":
                x.set_value("测试报价厂")
        for x in at.number_input:
            if getattr(x, "key", None) == "m1pipe_mq_price":
                x.set_value(36.0)
        _btn(at, label="保存这条真实报价").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("已保存" in s.value for s in at.success), [s.value for s in at.success])
        quotes = at.session_state["m1_manual_quotes"]
        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0]["source"], "用户录入（非爬取）")
        self.assertEqual(quotes[0]["keyword"], "宠物饮水机")
        self.assertEqual(quotes[0]["currency"], "CNY")
        self.assertTrue(os.path.exists(os.environ["MANUAL_QUOTES_PATH"]), "手动报价应保存到本地文件")

    def _pipeline_out(self, keyword: str) -> dict:
        from module1_research.pipeline import run_pipeline
        from module1_research.tools import ResearchTools

        res = run_pipeline(keyword, "US", tools=ResearchTools(online=False), use_llm_report=False)
        return {"path": "pipeline", "intent": "full_pipeline", "intent_label": "全流程调研",
                "keyword": keyword, "marketplace": "US", "recognition": {"method": "rule"}, "result": res}

    def test_cost_input_resets_when_keyword_changes(self) -> None:
        """换关键词后成本输入框显示新产品的成本，不残留上一个产品填的值。"""
        from module1_research.pipeline import pipeline_stage_map

        at = self._new_app()
        at.session_state["m1_last"] = self._pipeline_out("宠物饮水机")
        at.run()
        cost_in = [x for x in at.number_input
                   if str(getattr(x, "key", "") or "").startswith("m1_cost_override_val::")][0]
        cost_in.set_value(18.5)
        _btn(at, label="按此成本重算利润与综合分").click().run()

        out_b = self._pipeline_out("硅胶折叠水瓶")
        cost_b = pipeline_stage_map(out_b["result"])["profit_calculation"]["result"]["data"]["cost_price"]
        at.session_state["m1_last"] = out_b
        at.run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        cost_in = [x for x in at.number_input
                   if str(getattr(x, "key", "") or "").startswith("m1_cost_override_val::")]
        self.assertTrue(cost_in, "应渲染成本输入框")
        self.assertAlmostEqual(float(cost_in[0].value), float(cost_b), places=2,
                               msg="换关键词后成本输入框不应残留上一个产品的输入值")

    def test_manual_quotes_scoped_to_keyword_and_persisted(self) -> None:
        """手动报价按关键词隔离：A 产品报价不串到 B；落盘后新会话能读回。"""
        at = self._new_app()
        at.session_state["m1_last"] = self._pipeline_out("宠物饮水机")
        at.run()
        for x in at.text_input:
            if getattr(x, "key", None) == "m1pipe_mq_name":
                x.set_value("宠物厂A")
        for x in at.number_input:
            if getattr(x, "key", None) == "m1pipe_mq_price":
                x.set_value(36.0)
            if getattr(x, "key", None) == "m1pipe_mq_lead":
                x.set_value(7)
        _btn(at, label="保存这条真实报价").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("已录入 1 条" in c.value for c in at.caption),
                        [c.value for c in at.caption])

        # 切到另一个产品：不显示 A 的报价，送入交接也不带 A 的供应商
        at.session_state["m1_last"] = self._pipeline_out("硅胶折叠水瓶")
        at.run()
        self.assertFalse(any("宠物厂A" in c.value for c in at.caption), [c.value for c in at.caption])
        self.assertFalse(any("已录入 1 条" in c.value for c in at.caption), [c.value for c in at.caption])
        _btn(at, label="📦 送入供应链计划（只带能对应上的字段）").click().run()
        handoff = at.session_state["m1_handoff"]
        self.assertEqual(handoff["keyword"], "硅胶折叠水瓶")
        self.assertTrue(all(s["name"] != "宠物厂A" for s in handoff["suppliers"]),
                        [s["name"] for s in handoff["suppliers"]])

        # 新会话（模拟刷新/重启）：从本地文件读回，A 的报价仍归 A，并带交期
        at2 = self._new_app()
        at2.session_state["m1_last"] = self._pipeline_out("宠物饮水机")
        at2.run()
        self.assertEqual(len(at2.exception), 0, [e.value for e in at2.exception])
        quotes = at2.session_state["m1_manual_quotes"]
        self.assertEqual(len(quotes), 1, quotes)
        self.assertEqual(quotes[0]["name"], "宠物厂A")
        self.assertEqual(quotes[0]["keyword"], "宠物饮水机")
        self.assertTrue(any("已录入 1 条" in c.value for c in at2.caption), [c.value for c in at2.caption])
        _btn(at2, label="📦 送入供应链计划（只带能对应上的字段）").click().run()
        handoff2 = at2.session_state["m1_handoff"]
        self.assertEqual([s["name"] for s in handoff2["suppliers"]], ["宠物厂A"])
        self.assertEqual(handoff2["suppliers"][0]["lead_time_days"], 7)
        self.assertEqual(handoff2["suppliers"][0]["price"], 36.0)

    def test_approval_and_e2e_flashes_survive_rerun(self) -> None:
        """审批批准 / 端到端运行完成后，提示在 rerun 之后仍然显示。"""
        at = self._new_app()
        _btn(at, key="nav_m2_replenish").click().run()
        _btn(at, label="计算补货量").click().run()
        _btn(at, key="nav_m2_purchase").click().run()
        _btn(at, label="创建采购单并提交审批").click().run()
        _btn(at, prefix="m2_approve_").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("已批准" in s.value and "APPROVED" in s.value for s in at.success),
                        [s.value for s in at.success])

        # 端到端：第一次运行停在检查点 PENDING_APPROVAL，完成提示（含状态）不应被 rerun 吞掉
        _btn(at, key="nav_m2_e2e").click().run()
        _btn(at, key="m2_run_btn").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("运行 RUN-" in s.value and "完成，状态：" in s.value for s in at.success),
                        [s.value for s in at.success])
        # 一次性：再运行一次不再重复显示
        at.run()
        self.assertFalse(any("完成，状态：" in s.value for s in at.success),
                         [s.value for s in at.success])

    def test_cr5_and_brand_coverage_texts(self) -> None:
        """口径文案：未知品牌时 CR5 标估计值；竞品表标出品牌覆盖 N/10。"""
        import app as app_module

        ov = {
            "total_product_count": 48,
            "brand_unknown_count": 24,
            "brand_concentration_note": "CR5：Top5 品牌评论数 ÷ 有品牌商品评论数；已取品牌 24/48 个商品；"
                                        "另有 24 个商品未提供品牌，未计入",
        }
        text = app_module._cr5_scope_text(ov)
        self.assertIn("估计值", text)
        self.assertIn("24/48", text)
        self.assertIn("未计入", text)
        full = app_module._cr5_scope_text(
            {"total_product_count": 48, "brand_unknown_count": 0, "brand_concentration_note": "CR5：示例"})
        self.assertEqual(full, "品牌集中度 CR5 口径：CR5：示例")

        comps = [{"brand": "Veken"}] * 8 + [{"brand": "未知品牌"}, {"brand": ""}]
        cover = app_module._brand_coverage_text(comps)
        self.assertIn("品牌覆盖 8/10", cover)
        self.assertIn("等间隔抽样", cover)
        self.assertIn("品牌覆盖 10/10",
                      app_module._brand_coverage_text([{"brand": "Veken"}] * 10))

    def test_manual_quote_clear_only_current_keyword(self) -> None:
        """清空按钮只清当前关键词的报价，其他关键词的报价保留且磁盘同步。"""
        from module1_research.manual_quotes import load_manual_quotes, validate_manual_quote

        q_a = validate_manual_quote({"name": "宠物厂A", "price": 36, "keyword": "宠物饮水机"})
        q_b = validate_manual_quote({"name": "水瓶厂B", "price": 12, "keyword": "硅胶折叠水瓶"})
        at = self._new_app()
        at.session_state["m1_manual_quotes"] = [q_a, q_b]
        at.session_state["m1_last"] = self._pipeline_out("宠物饮水机")
        at.run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        _btn(at, key="m1pipe_manual_clear").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("已清空关键词「宠物饮水机」" in s.value and "1 条" in s.value
                            for s in at.success), [s.value for s in at.success])
        left = at.session_state["m1_manual_quotes"]
        self.assertEqual([q["name"] for q in left], ["水瓶厂B"])
        self.assertEqual([q["name"] for q in load_manual_quotes(os.environ["MANUAL_QUOTES_PATH"])],
                         ["水瓶厂B"])

    def test_manual_quote_clear_warns_when_disk_write_fails(self) -> None:
        """清空时写盘失败：提示里明说未写入磁盘，而不是仍报「已清空」。"""
        from module1_research.manual_quotes import validate_manual_quote

        q_a = validate_manual_quote({"name": "宠物厂A", "price": 36, "keyword": "宠物饮水机"})
        at = self._new_app()
        at.session_state["m1_manual_quotes"] = [q_a]
        at.session_state["m1_last"] = self._pipeline_out("宠物饮水机")
        at.run()
        # 把保存路径改成一个已存在的目录 → 无法作为文件写入
        os.environ["MANUAL_QUOTES_PATH"] = self._tmp.name
        _btn(at, key="m1pipe_manual_clear").click().run()
        self.assertEqual(len(at.exception), 0, [e.value for e in at.exception])
        self.assertTrue(any("未写入磁盘" in s.value for s in at.success), [s.value for s in at.success])


if __name__ == "__main__":
    unittest.main()
