"""Google Trends 抓取（httpx 直调 explore / widgetdata 接口）离线测试。

不起网络：用 httpx.MockTransport 模拟 Trends 三个接口的返回，验证
- 响应前缀 ")]}',\\n" 剥离（带逗号 / 不带逗号两种）
- 周点 → 月度均值的分月口径
- 429 限流后重试同一代理能恢复
- 完整 fetch 返回 direction / growth / peak_months / trend_data，并记录 used_proxy
"""
from __future__ import annotations

import json
import unittest
from unittest import mock

import httpx

import module1_research.crawlers as crawlers
from module1_research.crawlers import (
    GoogleTrendsProvider,
    _parse_trends_json,
    _timeline_to_monthly,
)

WEEK = 7 * 24 * 3600
# 2025-01-06（周一）起的 40 个周点：每月 4~5 个值，方便核对月度均值
START_TS = 1736121600


def _timeline_payload() -> str:
    data = []
    for i in range(40):
        ts = START_TS + i * WEEK
        data.append({"time": str(ts), "value": [float((i % 10) * 10 + 10)], "hasData": [True]})
    return ")]}',\n" + json.dumps({"default": {"timelineData": data}})


class _FakeHttpx:
    """只替换 crawlers 里的 httpx 引用，用 MockTransport 接管请求。"""

    Timeout = httpx.Timeout

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[str] = []

    def Client(self, **kwargs):
        handler = self._handler

        def wrapped(request: httpx.Request) -> httpx.Response:
            self.requests.append(str(request.url))
            return handler(request)

        for key in ("proxy", "trust_env"):
            kwargs.pop(key, None)
        kwargs["transport"] = httpx.MockTransport(wrapped)
        return httpx.Client(**kwargs)


def _trends_handler(explore_429: int = 0):
    state = {"explore_calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/trends/") and path.rstrip("/") == "/trends":
            return httpx.Response(200, text="<html>home</html>", headers={"set-cookie": "NID=abc; Path=/"})
        if path == "/trends/api/explore":
            state["explore_calls"] += 1
            if state["explore_calls"] <= explore_429:
                return httpx.Response(429, text="<html>Error 429</html>")
            body = {"widgets": [
                {"id": "GEO_MAP", "request": {"time": "today 12-m"}, "token": "GEO"},
                {"id": "TIMESERIES", "request": {"time": "today 12-m", "resolution": "WEEK"}, "token": "TS-TOKEN"},
            ]}
            return httpx.Response(200, text=")]}',\n" + json.dumps(body),
                                  headers={"content-type": "application/json; charset=UTF-8"})
        if path == "/trends/api/widgetdata/multiline":
            assert "token=TS-TOKEN" in str(request.url) or "TS-TOKEN" in str(request.url)
            return httpx.Response(200, text=_timeline_payload(),
                                  headers={"content-type": "application/json; charset=UTF-8"})
        return httpx.Response(404, text="not found")

    return handler, state


class TestTrendsParsing(unittest.TestCase):
    def test_strip_prefix_with_and_without_comma(self):
        self.assertEqual(_parse_trends_json(')]}\',\n{"a": 1}'), {"a": 1})
        self.assertEqual(_parse_trends_json(")]}'\n{\"a\": 2}"), {"a": 2})
        self.assertEqual(_parse_trends_json('{"a": 3}'), {"a": 3})

    def test_timeline_monthly_average(self):
        points = _timeline_to_monthly(_parse_trends_json(_timeline_payload()))
        self.assertTrue(points)
        months = [m for m, _ in points]
        self.assertEqual(months, sorted(months))
        self.assertEqual(months[0], "2025-01")
        # 40 个周点 ≈ 10 个月；每个月的值应是该月各周点的均值，且在 10~100 之间
        for _, v in points:
            self.assertGreaterEqual(v, 10.0)
            self.assertLessEqual(v, 100.0)


class TestTrendsFetchWithProxy(unittest.TestCase):
    def _provider(self):
        from core.settings import get_settings

        return GoogleTrendsProvider(get_settings())

    def test_fetch_flow_and_values(self):
        handler, _ = _trends_handler()
        fake = _FakeHttpx(handler)
        provider = self._provider()
        with mock.patch.object(crawlers, "httpx", fake):
            result = provider._fetch_with_proxy("http://127.0.0.1:12450", "pet water fountain", "US", "12m")
        self.assertIsNotNone(result)
        self.assertEqual(result["source"], "Google Trends（美国）")
        self.assertEqual(result["confidence"], "Medium")
        self.assertEqual(len(result["peak_months"]), 3)
        self.assertEqual(len(result["trend_data"]), 10)
        # 方向 / 增长率必须由月度序列按既有算法算出，而不是写死的
        values = [x["value"] for x in result["trend_data"]]
        self.assertEqual(result["growth"], crawlers.compute_growth(values))
        self.assertEqual(result["direction"], crawlers.compute_direction(values))
        # 先打首页拿 cookie → explore → multiline，顺序固定
        self.assertIn("/trends/?geo=US", fake.requests[0])
        self.assertIn("/trends/api/explore", fake.requests[1])
        self.assertIn("/trends/api/widgetdata/multiline", fake.requests[2])

    def test_fetch_retries_once_on_429(self):
        handler, state = _trends_handler(explore_429=1)
        fake = _FakeHttpx(handler)
        provider = self._provider()
        with mock.patch.object(crawlers, "httpx", fake), \
             mock.patch.object(crawlers, "proxy_candidates", return_value=["http://127.0.0.1:12450"]), \
             mock.patch.object(crawlers.time, "sleep", return_value=None):
            result = provider.fetch("pet water fountain", "US", "12m")
        self.assertIsNotNone(result)
        self.assertEqual(provider.used_proxy, "http://127.0.0.1:12450")
        self.assertEqual(provider.attempts, 2)
        self.assertEqual(state["explore_calls"], 2)

    def test_fetch_returns_none_when_all_rate_limited(self):
        handler, _ = _trends_handler(explore_429=99)
        fake = _FakeHttpx(handler)
        provider = self._provider()
        with mock.patch.object(crawlers, "httpx", fake), \
             mock.patch.object(crawlers, "proxy_candidates", return_value=["http://127.0.0.1:12450"]), \
             mock.patch.object(crawlers.time, "sleep", return_value=None):
            result = provider.fetch("pet water fountain", "US", "12m")
        self.assertIsNone(result)
        self.assertEqual(provider.attempts, 2)   # 同代理重试一次后放弃，不换到别的候选空等


if __name__ == "__main__":
    unittest.main()
