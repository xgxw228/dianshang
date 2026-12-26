"""爬虫代理优先级测试（2026-12-25）：显式配置 > Windows 系统代理（浏览器同款）> 环境变量；全部离线。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from core.settings import get_settings
from module1_research.crawlers import AmazonCrawler, _normalize_proxy, proxy_candidates


class TestProxyChain(unittest.TestCase):
    def test_normalize_proxy_forms(self):
        self.assertEqual(_normalize_proxy("127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(_normalize_proxy("http://127.0.0.1:7897"), "http://127.0.0.1:7897")
        self.assertEqual(_normalize_proxy("http=127.0.0.1:7890;https=127.0.0.1:7891"), "http://127.0.0.1:7891")
        self.assertEqual(_normalize_proxy(""), "")

    def test_priority_explicit_then_system_then_env(self):
        env = {
            "CRAWLER_PROXY": "127.0.0.1:7897", "TRENDS_PROXY": "",
            "HTTPS_PROXY": "http://127.0.0.1:1111", "https_proxy": "http://127.0.0.1:1111",
            "HTTP_PROXY": "http://127.0.0.1:2222", "http_proxy": "http://127.0.0.1:2222",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("module1_research.crawlers.windows_system_proxy", return_value="http://127.0.0.1:7899"):
            got = proxy_candidates(get_settings())
        self.assertEqual(got, ["http://127.0.0.1:7897", "http://127.0.0.1:7899", "http://127.0.0.1:1111", "http://127.0.0.1:2222"])

    def test_trends_proxy_alias_and_dedup(self):
        env = {
            "CRAWLER_PROXY": "", "TRENDS_PROXY": "http://127.0.0.1:7897",
            "HTTPS_PROXY": "http://127.0.0.1:7897", "https_proxy": "http://127.0.0.1:7897",
            "HTTP_PROXY": "", "http_proxy": "",
        }
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("module1_research.crawlers.windows_system_proxy", return_value=""):
            got = proxy_candidates(get_settings())
        self.assertEqual(got, ["http://127.0.0.1:7897"])

    def test_base_crawler_picks_first_candidate(self):
        env = {"CRAWLER_PROXY": "", "TRENDS_PROXY": "", "HTTPS_PROXY": "http://127.0.0.1:1111", "https_proxy": "http://127.0.0.1:1111"}
        with mock.patch.dict(os.environ, env, clear=False), \
             mock.patch("module1_research.crawlers.windows_system_proxy", return_value="http://127.0.0.1:7899"):
            c = AmazonCrawler(get_settings())
        self.assertEqual(c.PROXY, "http://127.0.0.1:7899")


if __name__ == "__main__":
    unittest.main()
