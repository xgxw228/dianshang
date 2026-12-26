"""2026-12-26 优化项回归测试：结果信封落盘缓存、搜索建议并行探测、评论失败负缓存。

对应本轮的三项改动（3 → 2 → 1 顺序落地）：
1. 评论抓取失败负缓存（同 ASIN 10 分钟内不重复空等，refresh 强制重试）
2. 搜索建议候选并行探测（单候选超时封顶，取优先级最高的成功候选，错误按优先级顺序聚合）
3. 工具结果信封本地持久缓存（只存真实结果、schema 版本隔离、跨进程复用、演示结果不落盘）
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock


class ResultCacheTest(unittest.TestCase):
    def test_factory_off_and_default_path(self):
        from module1_research.result_cache import default_result_cache_path, make_result_cache

        self.assertIsNone(make_result_cache("off"))
        self.assertIsNone(make_result_cache("0"))
        custom = make_result_cache("/tmp/x/result.json")
        self.assertEqual(str(custom.path).replace("\\", "/"), "/tmp/x/result.json")
        project_root = Path(__file__).resolve().parent.parent
        self.assertNotIn(str(project_root), str(default_result_cache_path().resolve()))
        self.assertTrue(str(default_result_cache_path()).endswith("result_cache.json"))

    def test_put_save_reload_and_ttl(self):
        from module1_research.result_cache import ResultCache

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "result.json"
            rc = ResultCache(path)
            self.assertIsNone(rc.get("k1"))
            env = {"ok": True, "data": {"v": 1}, "is_demo": False, "cached": False}
            rc.put("k1", env, ttl_seconds=100, now=1000.0)
            self.assertEqual(rc.get("k1", now=1050.0)["data"], {"v": 1})
            self.assertTrue(rc.save())
            self.assertFalse(rc.stats()["dirty"])
            rc2 = ResultCache(path)
            self.assertEqual(rc2.get("k1", now=1050.0)["data"], {"v": 1})
            self.assertIsNone(rc2.get("k1", now=1200.0))  # 过期
            self.assertEqual(rc2.load_error, "")

    def test_schema_mismatch_invalidates_file(self):
        from module1_research.result_cache import ResultCache

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "result.json"
            rc = ResultCache(path, schema=1)
            rc.put("k1", {"ok": True, "data": {"v": 1}}, ttl_seconds=3600)
            rc.save()
            newer = ResultCache(path, schema=2)
            self.assertIsNone(newer.get("k1"))
            self.assertIn("schema mismatch", newer.load_error)

    def test_corrupt_file_degrades_silently(self):
        from module1_research.result_cache import ResultCache

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "result.json"
            path.write_text("{bad", encoding="utf-8")
            rc = ResultCache(path)
            self.assertIsNone(rc.get("k1"))
            self.assertIn("JSONDecodeError", rc.load_error)
            rc.put("k1", {"ok": True, "data": {"v": 2}})
            self.assertTrue(rc.save())
            self.assertEqual(ResultCache(path).get("k1")["data"], {"v": 2})

    def test_unwritable_target_returns_false(self):
        from module1_research.result_cache import ResultCache

        with tempfile.TemporaryDirectory() as td:
            blocked = Path(td) / "result.json"
            blocked.mkdir()
            rc = ResultCache(blocked)
            rc.put("k1", {"ok": True, "data": {}})
            self.assertFalse(rc.save())

    def test_max_entries_evicts_oldest(self):
        from module1_research.result_cache import ResultCache

        with tempfile.TemporaryDirectory() as td:
            rc = ResultCache(Path(td) / "result.json", max_entries=2)
            rc.put("a", {"ok": True, "data": {"i": 1}}, ttl_seconds=100, now=1000.0)
            rc.put("b", {"ok": True, "data": {"i": 2}}, ttl_seconds=100, now=1001.0)
            rc.put("c", {"ok": True, "data": {"i": 3}}, ttl_seconds=100, now=1002.0)
            self.assertEqual(rc.stats()["entries"], 2)
            self.assertIsNone(rc.get("a", now=1003.0))
            self.assertIsNotNone(rc.get("b", now=1003.0))
            self.assertIsNotNone(rc.get("c", now=1003.0))


class _StubProductsCrawler:
    """绕过网络：search 计数并返回固定商品（自带品牌，避免触发详情页补齐）。"""

    searches = 0
    fail = False

    def __init__(self, settings=None):
        self.last_error = ""

    def search(self, keyword, marketplace="US", limit=48):
        type(self).searches += 1
        if type(self).fail:
            return [], "模拟搜索失败"
        return ([{
            "asin": f"B0RC{i:04d}", "title": f"{keyword} 商品 {i}", "price": 20.0 + i,
            "currency": "USD", "rating": 4.3, "review_count": 100 * (i + 1), "bsr": None,
            "estimated_sales": None, "brand": "KnownBrand", "image_url": "https://example.com/a.jpg",
            "product_url": f"https://www.amazon.com/dp/B0RC{i:04d}", "bullets_count": None,
            "has_video": None, "has_aplus": None, "has_image": True, "is_real": True,
        } for i in range(5)], "")

    def close(self):
        pass


class ResultCacheToolsIntegrationTest(unittest.TestCase):
    """search_products 真实路径：真实结果落盘、跨实例命中不再联网；演示结果/禁用时不落盘。"""

    def setUp(self):
        _StubProductsCrawler.searches = 0
        _StubProductsCrawler.fail = False

    def _settings(self, **kw):
        from core.settings import get_settings

        return replace(get_settings(), crawler_brand_cache="off", crawler_brand_limit=0, **kw)

    def test_real_result_persists_and_second_instance_hits_disk(self):
        import module1_research.tools as tools_mod
        from module1_research.result_cache import ResultCache
        from module1_research.tools import ResearchTools

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            settings = self._settings(result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                env1 = ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
            self.assertFalse(env1["is_demo"])
            self.assertFalse(env1["cached"])
            self.assertEqual(_StubProductsCrawler.searches, 1)
            self.assertTrue(path.exists())
            disk_rc = ResultCache(path)
            self.assertGreaterEqual(disk_rc.stats()["entries"], 1)
            self.assertEqual(disk_rc.load_error, "")

            # 新实例（新的内存 TTLCache、新读取磁盘缓存）同参数查询：不触发搜索，直接返回落盘结果
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                env2 = ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
            self.assertEqual(_StubProductsCrawler.searches, 1)
            self.assertTrue(env2["cached"])
            self.assertEqual(env2["data"], env1["data"])
            self.assertFalse(env2["is_demo"])
            self.assertEqual(env2["note"], env1["note"])

    def test_refresh_bypasses_disk_and_overwrites(self):
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            settings = self._settings(result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
                env = ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US", refresh=True)
            self.assertEqual(_StubProductsCrawler.searches, 2)
            self.assertFalse(env["cached"])

    def test_demo_result_persisted_briefly_and_reused(self):
        import module1_research.tools as tools_mod
        from module1_research.result_cache import ResultCache
        from module1_research.tools import ResearchTools

        _StubProductsCrawler.fail = True
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            settings = self._settings(result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                env = ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
            self.assertTrue(env["is_demo"])
            first_calls = _StubProductsCrawler.searches
            self.assertGreaterEqual(first_calls, 1)
            self.assertTrue(path.exists())
            raw = json.loads(path.read_text(encoding="utf-8"))["entries"]
            self.assertEqual(len(raw), 1)
            entry = next(iter(raw.values()))
            self.assertAlmostEqual(entry["expires_at"] - entry["created_at"],
                                   tools_mod.DEMO_DISK_TTL_SECONDS, delta=1.0)
            self.assertTrue(entry["data"]["is_demo"])

            # 新实例同参数：直接读盘拿到演示兜底结果（仍标记 is_demo），不再重复等失败抓取
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                env2 = ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
            self.assertTrue(env2["is_demo"])
            self.assertTrue(env2["cached"])
            self.assertEqual(_StubProductsCrawler.searches, first_calls)

    def test_offline_and_disabled_do_not_write_disk(self):
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            settings = self._settings(result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                ResearchTools(settings=settings, online=False).search_products("猫饮水机", "US")
                ResearchTools(settings=settings, online=True, result_cache=False).search_products("猫饮水机", "US")
            self.assertFalse(path.exists())

    def test_profit_not_persisted(self):
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            settings = self._settings(result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                ResearchTools(settings=settings, online=True).search_products("猫饮水机", "US")
            before = json.loads(path.read_text(encoding="utf-8"))["entries"].keys()
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                ResearchTools(settings=settings, online=True).profit_calculation(selling_price=39.99, cost_price=6.5)
            after = json.loads(path.read_text(encoding="utf-8"))["entries"].keys()
            self.assertEqual(set(before), set(after))  # 确定性公式计算（利润）不落盘


class _FakeResp:
    def __init__(self, status, payload=None, delay=0.0, barrier=None):
        self.status_code = status
        self._payload = payload or {}
        self._delay = delay
        self._barrier = barrier

    def json(self):
        return self._payload


class SuggestionParallelProbeTest(unittest.TestCase):
    """搜索建议候选并行探测：屏障证明并发；取最高优先级成功；错误按优先级顺序聚合；超时封顶。"""

    def test_candidates_probed_in_parallel(self):
        barrier = threading.Barrier(2, timeout=2.0)
        seen = []

        class _Client:
            def __init__(self, **kwargs):
                seen.append(kwargs)
                self._proxy = kwargs.get("proxy")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kwargs):
                barrier.wait()  # 串行实现会让这里超时抛 BrokenBarrierError
                return _FakeResp(200, {"suggestions": []})

        class _Httpx:
            Client = _Client

        with mock.patch.object(crawlers_mod, "proxy_candidates", return_value=["http://p1"]), \
             mock.patch.object(crawlers_mod, "httpx", _Httpx):
            values, err = crawlers_mod.amazon_suggestions("pet water", "US")
        self.assertEqual(values, [])
        self.assertEqual({c.get("proxy") for c in seen}, {"http://p1", None})
        self.assertIn("空列表", err)
        self.assertTrue(all(c["timeout"] <= crawlers_mod.SUGGESTION_CANDIDATE_TIMEOUT_CAP for c in seen))

    def test_highest_priority_success_wins_and_errors_ordered(self):
        class _Client:
            def __init__(self, **kwargs):
                self._proxy = kwargs.get("proxy")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kwargs):
                if self._proxy == "http://p1":
                    return _FakeResp(502)
                if self._proxy == "http://p2":
                    return _FakeResp(200, {"suggestions": [{"value": "from-p2"}]})
                return _FakeResp(200, {"suggestions": [{"value": "from-direct"}]})

        class _Httpx:
            Client = _Client

        with mock.patch.object(crawlers_mod, "proxy_candidates", return_value=["http://p1", "http://p2"]), \
             mock.patch.object(crawlers_mod, "httpx", _Httpx):
            values, err = crawlers_mod.amazon_suggestions("pet water", "US")
        self.assertEqual(values, ["from-p2"])  # 优先级 p2 > 直连
        self.assertEqual(err, "")

        class _FailClient(_Client):
            def get(self, url, **kwargs):
                if self._proxy == "http://p1":
                    return _FakeResp(502)
                if self._proxy == "http://p2":
                    return _FakeResp(503)
                return _FakeResp(200, {"suggestions": []})

        class _FailHttpx:
            Client = _FailClient

        with mock.patch.object(crawlers_mod, "proxy_candidates", return_value=["http://p1", "http://p2"]), \
             mock.patch.object(crawlers_mod, "httpx", _FailHttpx):
            values, err = crawlers_mod.amazon_suggestions("pet water", "US")
        self.assertEqual(values, [])
        self.assertLess(err.index("http://p1"), err.index("http://p2"))
        self.assertLess(err.index("http://p2"), err.index("直连"))


class ReviewNegativeCacheTest(unittest.TestCase):
    """评论失败负缓存：失败后同 ASIN 不重复重试，refresh 强制重试；成功不缓存。"""

    class _ReviewFake:
        def __init__(self, reviews=None, error="评论页返回验证页（疑似验证码 / 浏览器能力验证），未尝试绕过"):
            self.calls: list[tuple[str, str, int]] = []
            self._reviews = reviews
            self._error = error

        def fetch_reviews(self, asin, marketplace="US", limit=20):
            self.calls.append((asin, marketplace, limit))
            if self._reviews is None:
                return [], self._error
            return list(self._reviews), ""

    def setUp(self):
        import module1_research.tools as tools_mod

        self.tools_mod = tools_mod
        tools_mod.clear_review_negative_cache()

    def tearDown(self):
        self.tools_mod.clear_review_negative_cache()

    def test_failed_review_not_retried_until_refresh(self):
        from module1_research.tools import ResearchTools

        fake = self._ReviewFake()
        env1 = ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0A001", "B0A002"], "US")
        self.assertTrue(env1["is_demo"])
        self.assertIn("验证页", env1["note"])
        self.assertEqual(len(fake.calls), 1)

        # 新实例（新内存缓存）同 ASIN：命中负缓存，不再调用 fetch_reviews
        env2 = ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0A001"], "US")
        self.assertTrue(env2["is_demo"])
        self.assertEqual(len(fake.calls), 1)
        self.assertIn("不重复重试", env2["note"])
        self.assertIn("验证页", env2["note"])

        # refresh=True 清掉负缓存强制重试
        ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0A001"], "US", refresh=True)
        self.assertEqual(len(fake.calls), 2)

        # 不同 ASIN 不受影响
        ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0OTHER"], "US")
        self.assertEqual(len(fake.calls), 3)

    def test_success_is_not_negatively_cached(self):
        from module1_research.tools import ResearchTools

        reviews = [{"asin": "B0A001", "rating": 4.0 + (i % 2), "text": f"good review {i}"} for i in range(6)]
        fake = self._ReviewFake(reviews=reviews)
        env1 = ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0A001"], "US")
        self.assertFalse(env1["is_demo"])
        env2 = ResearchTools(online=True, amazon=fake, result_cache=False).review_analysis(["B0A001"], "US")
        self.assertFalse(env2["is_demo"])
        self.assertEqual(len(fake.calls), 2)  # 成功不进负缓存


class TrendsParallelProbeTest(unittest.TestCase):
    """Trends 候选并行探测（2026-12-26 补）：并发探测、取高优先级成功、早返回不等低优先级候选。"""

    def test_candidates_probed_in_parallel_and_priority_winner(self):
        from module1_research.crawlers import GoogleTrendsProvider

        barrier = threading.Barrier(2, timeout=2.0)
        provider = GoogleTrendsProvider()
        seen: list = []

        def fake(proxy, keyword, marketplace, timeframe):
            seen.append(proxy)
            barrier.wait()  # 串行实现会让这里抛 BrokenBarrierError
            if proxy == "http://p1":
                return None, ["http://p1: boom"]
            return {"direction": "up", "growth": 1.0, "trend_data": [{"date": "2026-01", "value": 10}]}, []

        with mock.patch.object(crawlers_mod, "proxy_candidates", return_value=["http://p1", "http://p2"]), \
             mock.patch.object(provider, "_probe_candidate", side_effect=fake):
            result = provider.fetch("pet water", "US", "12m")
        self.assertIsNotNone(result)
        self.assertEqual(provider.used_proxy, "http://p2")
        self.assertEqual(set(seen), {"http://p1", "http://p2"})

    def test_fast_high_priority_winner_does_not_wait_for_slow_candidate(self):
        from module1_research.crawlers import GoogleTrendsProvider

        release = threading.Event()
        provider = GoogleTrendsProvider()

        def fake(proxy, keyword, marketplace, timeframe):
            if proxy == "http://p1":
                return {"direction": "stable", "growth": 0.0, "trend_data": [{"date": "2026-01", "value": 5}]}, []
            release.wait(2.0)  # 低优先级候选挂起
            return None, ["http://p2: slow"]

        try:
            with mock.patch.object(crawlers_mod, "proxy_candidates", return_value=["http://p1", "http://p2"]), \
                 mock.patch.object(provider, "_probe_candidate", side_effect=fake):
                t0 = time.time()
                result = provider.fetch("pet water", "US", "12m")
                elapsed = time.time() - t0
        finally:
            release.set()
        self.assertIsNotNone(result)
        self.assertEqual(provider.used_proxy, "http://p1")
        self.assertLess(elapsed, 1.0)


class CacheManagementTest(unittest.TestCase):
    """缓存管理（2026-12-26 补）：查看内存+磁盘状态、一键清空并删除磁盘文件。"""

    def test_overview_and_clear_memory_and_disk(self):
        from core.settings import get_settings
        import module1_research.tools as tools_mod
        from module1_research.brand_cache import BrandCache
        from module1_research.result_cache import ResultCache
        from module1_research.tools import ResearchTools

        _StubProductsCrawler.searches = 0
        _StubProductsCrawler.fail = False
        with tempfile.TemporaryDirectory() as td:
            rc_path = Path(td) / "result.json"
            bc_path = Path(td) / "brand.json"
            seed_rc = ResultCache(rc_path)
            seed_rc.put("seed", {"ok": True, "data": {"v": 1}})
            self.assertTrue(seed_rc.save())
            seed_bc = BrandCache(bc_path)
            seed_bc.put("B0SEED", "Veken", "US")
            self.assertTrue(seed_bc.save())

            settings = replace(get_settings(), result_cache_path=str(rc_path),
                               crawler_brand_cache=str(bc_path), crawler_brand_limit=0)
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                tools = ResearchTools(settings=settings, online=True)
                tools.search_products("猫饮水机", "US")
            self.assertTrue(rc_path.exists())
            self.assertTrue(bc_path.exists())

            overview = tools.cache_overview()
            self.assertGreaterEqual(overview["memory"]["entries"], 1)
            self.assertGreaterEqual(overview["result_cache"]["entries"], 1)
            self.assertEqual(overview["brand_cache"]["entries"], 1)
            self.assertIn("path", overview["result_cache"])

            cleared = tools.clear_caches(include_disk=True)
            self.assertGreaterEqual(cleared["memory"], 1)
            self.assertGreaterEqual(cleared["result_cache"], 1)
            self.assertEqual(cleared["brand_cache"], 1)
            self.assertFalse(rc_path.exists())
            self.assertFalse(bc_path.exists())
            self.assertEqual(tools.cache_overview()["result_cache"]["entries"], 0)

    def test_clear_caches_also_clears_failed_negative_caches(self):
        """清空本地缓存同时清掉搜索建议/评论/品牌三个失败负缓存（否则立刻重跑仍拿演示兜底）。"""
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        tools_mod._SUGGESTION_NEG_CACHE.clear()
        tools_mod._REVIEW_NEG_CACHE.clear()
        tools_mod._BRAND_NEG_CACHE.clear()
        future = time.time() + 600
        tools_mod._SUGGESTION_NEG_CACHE[("猫砂", "US")] = (future, "建议抓取失败")
        tools_mod._REVIEW_NEG_CACHE[("US", "B0NEG00001")] = (future, "评论抓取失败")
        tools_mod._BRAND_NEG_CACHE[("US", "B0NEG00002")] = (future, "品牌抓取失败")

        tools = ResearchTools(online=False, result_cache=False, brand_cache=False)
        cleared = tools.clear_caches(include_disk=False)
        self.assertEqual(cleared["negative_cache"], 3)
        self.assertEqual(len(tools_mod._SUGGESTION_NEG_CACHE), 0)
        self.assertEqual(len(tools_mod._REVIEW_NEG_CACHE), 0)
        self.assertEqual(len(tools_mod._BRAND_NEG_CACHE), 0)


class BrandLimitCacheKeyTest(unittest.TestCase):
    """结果缓存键含 crawler_brand_limit（2026-12-26 补）：改配置不命中旧样本缓存。"""

    def test_changing_brand_limit_recomputes(self):
        from core.settings import get_settings
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        _StubProductsCrawler.searches = 0
        _StubProductsCrawler.fail = False
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tool_cache.json"
            base = replace(get_settings(), crawler_brand_cache="off", result_cache_path=str(path))
            with mock.patch.object(tools_mod, "AmazonCrawler", _StubProductsCrawler):
                env1 = ResearchTools(settings=replace(base, crawler_brand_limit=0), online=True).search_products("猫饮水机", "US")
                env2 = ResearchTools(settings=replace(base, crawler_brand_limit=0), online=True).search_products("猫饮水机", "US")
                env3 = ResearchTools(settings=replace(base, crawler_brand_limit=12), online=True).search_products("猫饮水机", "US")
        self.assertFalse(env1["cached"])
        self.assertTrue(env2["cached"])   # 同配置命中盘缓存
        self.assertFalse(env3["cached"])  # 改配置后换键重算
        self.assertEqual(_StubProductsCrawler.searches, 2)


import module1_research.crawlers as crawlers_mod  # noqa: E402

if __name__ == "__main__":
    unittest.main()
