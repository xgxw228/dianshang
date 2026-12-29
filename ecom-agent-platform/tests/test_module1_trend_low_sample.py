"""趋势低样本回归测试（2026-12-26；2026-12-29 起趋势下行不再提前终止）。

背景：小语种 / 小众关键词的 Google Trends 月度序列大量月份为 0（实测 13 个月度点只有 7 个非零，
非零占比 53.8%），前后半段均值对比会把单个非零点放大成「down / up」。
口径：非零月份占比 < 60%（TREND_LOW_SAMPLE_NONZERO_RATIO）判为低样本：
- 标记 low_sample / nonzero_points / point_count / nonzero_ratio，置信度降为 Low；
- 方向仍照算但仅作参考（报告 / 界面标「低样本，仅参考」）；
- 趋势下行（无论样本是否充足）都不提前终止整条调研：9 个阶段全部执行，趋势维度按 20 分计入综合评分。
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

import module1_research.crawlers as crawlers
from module1_research import report as report_mod
from module1_research.common import CONF_LOW, CONF_MEDIUM, TREND_LOW_SAMPLE_NONZERO_RATIO
from module1_research.crawlers import GoogleTrendsProvider, trend_sample_stats
from module1_research.pipeline import run_pipeline
from module1_research.tools import ResearchTools


class TrendSampleStatsTest(unittest.TestCase):
    def test_all_nonzero_not_low_sample(self):
        s = trend_sample_stats([10, 20, 30, 40, 50, 60, 70, 80])
        self.assertFalse(s["low_sample"])
        self.assertEqual(s["point_count"], 8)
        self.assertEqual(s["nonzero_points"], 8)
        self.assertEqual(s["nonzero_ratio"], 1.0)

    def test_threshold_boundary_is_strict_less_than(self):
        # 6/10 = 0.60 恰好等于阈值 → 不算低样本；5/10 = 0.50 → 低样本
        at = trend_sample_stats([10, 10, 10, 10, 10, 10, 0, 0, 0, 0])
        self.assertFalse(at["low_sample"])
        below = trend_sample_stats([10, 10, 10, 10, 10, 0, 0, 0, 0, 0])
        self.assertTrue(below["low_sample"])
        self.assertEqual(TREND_LOW_SAMPLE_NONZERO_RATIO, 0.6)

    def test_observed_sparse_series_flagged(self):
        # 实测形态：13 个月度点里 7 个非零（53.8% < 60%）
        values = [0, 25, 0, 30, 10, 0, 0, 12, 0, 0, 11, 9, 3]
        s = trend_sample_stats(values)
        self.assertEqual(s["point_count"], 13)
        self.assertEqual(s["nonzero_points"], 7)
        self.assertEqual(s["nonzero_ratio"], 0.538)
        self.assertTrue(s["low_sample"])

    def test_empty_series_not_low_sample(self):
        s = trend_sample_stats([])
        self.assertFalse(s["low_sample"])
        self.assertEqual(s["nonzero_ratio"], 0.0)


def _sparse_timeline_payload() -> str:
    """13 个月度点，仅第 3 个非零（前半段均值 5.0，后半段 0 → down；非零占比 7.7%）。"""
    from datetime import datetime, timezone

    values = [0, 0, 30, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    data = []
    for i, v in enumerate(values):
        ts = int(datetime(2025 + i // 12, i % 12 + 1, 1, tzinfo=timezone.utc).timestamp())
        data.append({"time": str(ts), "value": [float(v)], "hasData": [v > 0]})
    return ")]}',\n" + json.dumps({"default": {"timelineData": data}})


class _FakeHttpx:
    Timeout = httpx.Timeout

    def __init__(self, handler):
        self._handler = handler

    def Client(self, **kwargs):
        def wrapped(request: httpx.Request) -> httpx.Response:
            return self._handler(request)

        for key in ("proxy", "trust_env"):
            kwargs.pop(key, None)
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return httpx.Client(**kwargs)


def _sparse_handler():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/trends/") and path.rstrip("/") == "/trends":
            return httpx.Response(200, text="<html>home</html>")
        if path == "/trends/api/explore":
            body = {"widgets": [
                {"id": "GEO_MAP", "request": {}, "token": "GEO"},
                {"id": "TIMESERIES", "request": {"time": "today 12-m"}, "token": "TS-TOKEN"},
            ]}
            return httpx.Response(200, text=")]}',\n" + json.dumps(body))
        if path == "/trends/api/widgetdata/multiline":
            return httpx.Response(200, text=_sparse_timeline_payload())
        return httpx.Response(404, text="not found")

    return handler


class ProviderLowSampleTest(unittest.TestCase):
    def test_sparse_series_marks_low_sample_and_low_confidence(self):
        from core.settings import get_settings

        provider = GoogleTrendsProvider(get_settings())
        with mock.patch.object(crawlers, "httpx", _FakeHttpx(_sparse_handler())):
            result = provider._fetch_with_proxy("http://127.0.0.1:12450", "宠物饮水机", "US", "12m")
        self.assertIsNotNone(result)
        self.assertEqual(result["direction"], "down")
        self.assertTrue(result["low_sample"])
        self.assertEqual(result["confidence"], CONF_LOW)
        self.assertEqual(result["point_count"], 13)
        self.assertEqual(result["nonzero_points"], 1)
        self.assertEqual(len(result["trend_data"]), 13)


class _StubTrends:
    def __init__(self, payload):
        self._payload = payload
        self.last_error = ""

    def fetch(self, keyword, marketplace="US", timeframe="12m"):
        return self._payload


def _payload(values, direction=None):
    data = [{"date": f"2026-{i + 1:02d}", "value": v} for i, v in enumerate(values)]
    vals = [float(v) for v in values]
    direction = direction or crawlers.compute_direction(vals)
    return {
        "direction": direction,
        "growth": crawlers.compute_growth(vals),
        "peak_months": [],
        "trend_data": data,
        "source": "测试趋势源",
        "confidence": CONF_MEDIUM,
        "keyword": "k", "marketplace": "US", "timeframe": "12m",
    }


class ToolsLowSampleTest(unittest.TestCase):
    def _tools(self, payload):
        return ResearchTools(online=True, trends=_StubTrends(payload), result_cache=False)

    def test_sparse_down_marks_low_sample_and_low_confidence(self):
        # 13 点 7 非零（53.8%）：前半段 [0,25,0,30,10,0] 均值 10.83，后半段均值 5.0 → down
        sparse = [0, 25, 0, 30, 10, 0, 0, 12, 0, 0, 11, 9, 3]
        self.assertEqual(crawlers.compute_direction(sparse), "down")
        env = self._tools(_payload(sparse)).trend_analysis("宠物饮水机", "US")
        d = env["data"]
        self.assertEqual(d["direction"], "down")
        self.assertTrue(d["low_sample"])
        self.assertEqual(env["confidence"], CONF_LOW)
        self.assertEqual(d["nonzero_points"], 7)
        self.assertEqual(d["point_count"], 13)
        self.assertEqual(d["nonzero_ratio"], 0.538)
        self.assertIn("低样本", env["note"])
        self.assertIn("方向仅作参考", env["note"])

    def test_dense_down_stays_medium_and_not_low_sample(self):
        dense = [60, 58, 55, 52, 50, 48, 45, 40, 35, 30, 25, 20]
        env = self._tools(_payload(dense, direction="down")).trend_analysis("k", "US")
        self.assertFalse(env["data"]["low_sample"])
        self.assertEqual(env["confidence"], CONF_MEDIUM)
        self.assertNotIn("低样本", env["note"])


class _SparseDownTrendTools(ResearchTools):
    """离线演示链路 + 注入稀疏下行趋势（13 点 7 非零，low_sample=True）。"""

    def __init__(self):
        super().__init__(online=False)

    def trend_analysis(self, keyword, marketplace="US", timeframe="12m", refresh=False):
        env = super().trend_analysis(keyword, marketplace, timeframe, refresh)
        env["data"].update({
            "direction": "down", "direction_label": "下行", "growth": -20.3,
            "low_sample": True, "nonzero_points": 7, "point_count": 13, "nonzero_ratio": 0.538,
        })
        env["is_demo"] = False
        env["confidence"] = CONF_LOW
        env["source"] = "测试注入低样本趋势"
        env["note"] = "低样本：方向仅作参考、置信度 Low。"
        return env


class _DenseDownTrendTools(ResearchTools):
    """同链路但样本充足的下行趋势（13 点全非零），用于确认同样不提前终止。"""

    def __init__(self):
        super().__init__(online=False)

    def trend_analysis(self, keyword, marketplace="US", timeframe="12m", refresh=False):
        env = super().trend_analysis(keyword, marketplace, timeframe, refresh)
        env["data"].update({
            "direction": "down", "direction_label": "下行", "growth": -20.3,
            "low_sample": False, "nonzero_points": 13, "point_count": 13, "nonzero_ratio": 1.0,
        })
        env["is_demo"] = False
        env["confidence"] = CONF_MEDIUM
        env["source"] = "测试注入充足样本趋势"
        return env


class PipelineLowSampleTest(unittest.TestCase):
    def test_sparse_down_does_not_terminate(self):
        res = run_pipeline("宠物饮水机", "US", tools=_SparseDownTrendTools(), use_llm_report=False)
        self.assertFalse(res["terminated"])
        self.assertIsNone(res["terminate_reason"])
        statuses = {s["key"]: s["status"] for s in res["stages"]}
        self.assertEqual(set(statuses.values()), {"completed"}, statuses)
        trend_stage = {s["key"]: s for s in res["stages"]}["trend_analysis"]
        self.assertIn("低样本", trend_stage["summary"])
        self.assertIn("方向仅参考", trend_stage["summary"])
        self.assertIn("低样本", res["report"])
        self.assertIn("【低样本，仅参考】", res["report"])
        self.assertIn("方向仅作参考", res["report"])
        self.assertNotIn("提前终止", res["report"])
        # 方向本身仍如实保留，不篡改为 stable
        self.assertEqual(trend_stage["result"]["data"]["direction"], "down")

    def test_dense_down_does_not_terminate(self):
        res = run_pipeline("宠物饮水机", "US", tools=_DenseDownTrendTools(), use_llm_report=False)
        self.assertFalse(res["terminated"])
        self.assertIsNone(res["terminate_reason"])
        statuses = {s["key"]: s["status"] for s in res["stages"]}
        self.assertEqual(set(statuses.values()), {"completed"}, statuses)
        self.assertEqual(res["score"]["score_breakdown"]["trend"]["score"], 20.0)
        self.assertIn("趋势方向为下行", res["report"])

    def test_report_trend_section_shows_sample_quality(self):
        tools = _SparseDownTrendTools()
        env = tools.trend_analysis("宠物饮水机", "US")
        ctx = {
            "keyword": "宠物饮水机", "marketplace": "US", "terminated": False,
            "terminate_reason": None, "terminate_message": "", "target_profit_margin": 25.0,
            "started_at": "",
            "stages": [{"key": "trend_analysis", "label": "趋势分析", "status": "completed",
                        "summary": "", "error": None, "duration_ms": 0, "result": env}],
        }
        md = report_mod._sec_trend(ctx)
        self.assertIn("样本质量：低样本", md)
        self.assertIn("7/13 个月度点非零", md)
        self.assertIn("53.8%", md)
        self.assertIn("方向仅作参考", md)
        self.assertNotIn("提前终止", md)


if __name__ == "__main__":
    unittest.main()
