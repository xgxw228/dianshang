"""模块一 联网抓取修复的离线回归测试（2026-12-26）。

覆盖 2026-12-26 实测发现的问题：
1. 币种：Amazon 按出口 IP 显示当地币种 → 搜索请求带 cookie i18n-prefs 锁定站点币种；解析按 .a-offscreen 文本识别币种
2. 评论数：'(5.3K)' 被截断成 5 → 优先读 aria-label '1,207 ratings'，并支持 K/M 后缀
3. 商品链接：h2 下已无 <a> → 从卡片内 /dp/ 链接提取，找不到用 ASIN 拼规范链接
4. 品牌：不再拿标题首词凑品牌（'2.2 Gallon...' → '2.2'）
5. 验证页识别：评论页 / 搜索页 200 验证页要明确写原因
6. 代理错误聚合：多候选失败时不能后一个覆盖前一个
7. 搜索建议走代理候选并说明空列表原因
8. 商品详情页解析店铺 / 卖家线索（Amazon 品牌 / 店铺线索，不再抓 1688）
"""
from __future__ import annotations

import unittest
from unittest import mock

import module1_research.crawlers as crawlers
from module1_research.crawlers import (
    AmazonCrawler,
    GoogleTrendsProvider,
    _parse_count,
    _parse_price,
    amazon_suggestions,
    currency_from_price_text,
    is_verification_html,
    normalize_product,
    parse_brand_from_detail,
    parse_store_from_detail,
)


class _StubCrawler:
    """绕过网络：request_text 依次返回给定 HTML。"""

    @staticmethod
    def make(cls, pages):
        class _Stub(cls):
            def __init__(self, items):
                super().__init__()
                self.items = list(items)
                self.calls = 0
                self.MAX_RETRIES = max(1, len(items))
                self.BASE_DELAY = 0

            def _delay(self):
                pass

            def request_text(self, url):
                self.calls += 1
                return self.items.pop(0) if self.items else None

        return _Stub


class CurrencyAndNumberParsingTest(unittest.TestCase):
    def test_currency_from_price_text(self):
        self.assertEqual(currency_from_price_text("SGD 36.44"), "SGD")
        self.assertEqual(currency_from_price_text("TWD 824.87"), "TWD")
        self.assertEqual(currency_from_price_text("$27.99"), "USD")
        self.assertEqual(currency_from_price_text("$36.44", default="CAD"), "CAD")
        self.assertEqual(currency_from_price_text("CDN$ 34.99"), "CAD")
        self.assertEqual(currency_from_price_text("£12.99"), "GBP")
        self.assertEqual(currency_from_price_text("€15,99"), "EUR")
        self.assertEqual(currency_from_price_text("￥1,980", default="JPY"), "JPY")
        self.assertEqual(currency_from_price_text("no digits", default="GBP"), "GBP")

    def test_parse_price_locales(self):
        self.assertEqual(_parse_price("$1,299.99"), 1299.99)
        self.assertEqual(_parse_price("SGD 36.44"), 36.44)
        self.assertEqual(_parse_price("15,99"), 15.99)          # 欧式小数逗号
        self.assertEqual(_parse_price("1.234,56"), 1234.56)     # 欧式千分位点
        self.assertEqual(_parse_price("824."), 824.0)           # whole 自带尾部 '.'
        self.assertIsNone(_parse_price(""))

    def test_parse_count_suffixes_and_commas(self):
        self.assertEqual(_parse_count("(5.3K)"), 5300)
        self.assertEqual(_parse_count("44.8K"), 44800)
        self.assertEqual(_parse_count("1,207 ratings"), 1207)
        self.assertEqual(_parse_count("2.1M"), 2100000)
        self.assertEqual(_parse_count(""), 0)

    def test_verification_html_detection(self):
        self.assertTrue(is_verification_html("<html>Verifying browser capabilities</html>"))
        self.assertTrue(is_verification_html("<html>bm-verify required</html>"))
        self.assertTrue(is_verification_html("<html>Enter the characters you see below</html>"))
        self.assertFalse(is_verification_html("<html><div data-hook='review'>good</div></html>"))


class SearchParsingTest(unittest.TestCase):
    CARD_WITH_LOCAL_CURRENCY = (
        '<html><body><div data-component-type="s-search-result" data-asin="B0TEST0001">'
        '<h2 aria-label="Sponsored Ad - 2.2 Gallon Pet Water Fountain"><span>2.2 Gallon Pet Water Fountain Large</span></h2>'
        '<span class="a-price"><span class="a-price-symbol">SGD</span>'
        '<span class="a-price-whole">36.</span><span class="a-price-fraction">44</span>'
        '<span class="a-offscreen">SGD 36.44</span></span>'
        '<span class="a-icon-alt">4.3 out of 5 stars</span>'
        '<a aria-label="1,207 ratings" href="/sspa/click?url=%2Fdp%2FB0TEST0001%2Fref%3Dx"><span>(1.2K)</span></a>'
        '<img class="s-image" src="https://img.example/a.jpg"/>'
        '</div></body></html>'
    )
    CARD_FALLBACK_PRICE = (
        '<html><body><div data-component-type="s-search-result" data-asin="B0TEST0002">'
        '<h2><a href="/dp/B0TEST0002"><span>Pet Water Fountain</span></a></h2>'
        '<span class="a-price"><span class="a-price-symbol">TWD</span>'
        '<span class="a-price-whole">824.</span><span class="a-price-fraction">87</span></span>'
        '</div></body></html>'
    )

    def test_currency_cookie_reviews_link_brand(self):
        cls = _StubCrawler.make(AmazonCrawler, [self.CARD_WITH_LOCAL_CURRENCY])
        c = cls([self.CARD_WITH_LOCAL_CURRENCY])
        rows, err = c.search("pet water fountain", "US", limit=10)
        self.assertEqual(err, "")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        # 解析按页面文本识别真实币种，不写死 USD
        self.assertEqual(row["currency"], "SGD")
        self.assertEqual(row["price"], 36.44)
        # 评论数取 aria-label 完整数字，不截断
        self.assertEqual(row["review_count"], 1207)
        # 商品链接不为空：sspa 链接里的 url 参数解出 dp
        self.assertEqual(row["product_url"], "https://www.amazon.com/dp/B0TEST0001")
        # 品牌不拿标题首词凑
        self.assertEqual(row["brand"], "")
        self.assertTrue(row["has_image"])
        # 请求前用 cookie 锁定美国站币种
        self.assertEqual(c._cookies, {"i18n-prefs": "USD"})

    def test_fallback_price_no_double_dot(self):
        cls = _StubCrawler.make(AmazonCrawler, [self.CARD_FALLBACK_PRICE])
        c = cls([self.CARD_FALLBACK_PRICE])
        rows, err = c.search("pet water fountain", "US", limit=10)
        self.assertEqual(err, "")
        self.assertEqual(rows[0]["price"], 824.87)   # 不是 824..87
        self.assertEqual(rows[0]["currency"], "TWD")  # 按 a-price-symbol 识别
        self.assertEqual(rows[0]["product_url"], "https://www.amazon.com/dp/B0TEST0002")

    def test_cookie_uses_marketplace_currency(self):
        cls = _StubCrawler.make(AmazonCrawler, [self.CARD_FALLBACK_PRICE, self.CARD_FALLBACK_PRICE])
        c = cls([self.CARD_FALLBACK_PRICE, self.CARD_FALLBACK_PRICE])
        c.search("pet water fountain", "UK", limit=10)
        self.assertEqual(c._cookies, {"i18n-prefs": "GBP"})

    def test_fetch_reviews_detects_verification_page(self):
        page = "<html><body><h4>Verifying browser capabilities</h4></body></html>"
        cls = _StubCrawler.make(AmazonCrawler, [page])
        c = cls([page])
        rows, err = c.fetch_reviews("B0TEST0001", "US", limit=10)
        self.assertEqual(rows, [])
        self.assertIn("验证", err)
        self.assertIn("验证", c.last_error)


class BrandAndMarketSummaryTest(unittest.TestCase):
    def test_normalize_product_does_not_guess_brand(self):
        item = normalize_product("B0X", "2.2 Gallon Large Pet Water Fountain", 29.99, "4.5 out of 5 stars", "1,207 ratings")
        self.assertEqual(item["brand"], "")
        self.assertEqual(item["review_count"], 1207)
        self.assertEqual(item["currency"], "USD")
        self.assertEqual(item["price"], 29.99)

    def test_summarize_market_without_brand_marks_missing(self):
        from module1_research.tools import summarize_market

        products = [
            {"price": 36.44, "currency": "SGD", "review_count": 1207, "brand": "", "rating": 4.3},
            {"price": 26.03, "currency": "SGD", "review_count": 100, "brand": "", "rating": 4.1},
        ]
        ov = summarize_market(products)
        self.assertEqual(ov["price_stats"]["currency"], "SGD")
        self.assertEqual(ov["brand_count"], 0)
        self.assertIsNone(ov["brand_concentration"])
        self.assertEqual(ov["top_brands"], [])
        self.assertEqual(ov["brand_unknown_count"], 2)
        self.assertIn("不可用", ov["brand_concentration_note"])

    def test_summarize_market_known_brands_still_ranked(self):
        from module1_research.tools import summarize_market

        products = [
            {"price": 20.0, "currency": "USD", "review_count": 300, "brand": "A", "rating": 4.5},
            {"price": 30.0, "currency": "USD", "review_count": 100, "brand": "B", "rating": 4.2},
        ]
        ov = summarize_market(products)
        self.assertEqual(ov["brand_count"], 2)
        self.assertEqual(ov["brand_concentration"], 1.0)
        self.assertEqual(ov["top_brands"][0]["brand"], "A")

    def test_summarize_market_mixed_currency_not_summed(self):
        from module1_research.tools import summarize_market

        products = [
            {"price": 27.99, "currency": "USD", "review_count": 10, "brand": "", "rating": 4.3},
            {"price": 27.99, "currency": "USD", "review_count": 10, "brand": "", "rating": 4.3},
            {"price": 824.87, "currency": "TWD", "review_count": 10, "brand": "", "rating": 4.3},
        ]
        ov = summarize_market(products)
        self.assertEqual(ov["price_stats"]["currency"], "USD")
        self.assertEqual(ov["price_stats"]["count"], 2)
        self.assertEqual(ov["price_stats"]["avg"], 27.99)
        self.assertEqual(ov["price_stats"]["mixed_currencies"], {"USD": 2, "TWD": 1})


class TrendsAndSuggestionsTest(unittest.TestCase):
    def test_trends_keeps_first_candidate_error_and_lists_all(self):
        provider = GoogleTrendsProvider()

        def _boom(proxy, *a, **k):
            raise RuntimeError("first boom" if proxy == "http://p1" else "second 502")

        with mock.patch.object(crawlers, "proxy_candidates", return_value=["http://p1", "http://p2"]), \
             mock.patch.object(provider, "_fetch_with_proxy", side_effect=_boom):
            result = provider.fetch("pet water fountain", "US", "12m")
        self.assertIsNone(result)
        msg = str(provider.last_error)
        self.assertIn("first boom", msg)
        self.assertIn("second 502", msg)
        # 首个候选（优先级更高）的错误排在前面，不被后一个候选覆盖
        self.assertLess(msg.index("first boom"), msg.index("second 502"))

    def test_suggestions_tries_proxy_then_direct(self):
        calls = []

        class _FakeResp:
            def __init__(self, status, payload):
                self.status_code = status
                self._payload = payload

            def json(self):
                return self._payload

        class _FakeClient:
            """并行探测：按本次 client 的 proxy 参数决定响应（不再依赖调用先后顺序）。"""

            def __init__(self, **kwargs):
                calls.append(kwargs)
                self._proxy = kwargs.get("proxy")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kwargs):
                if self._proxy == "http://p1":
                    return _FakeResp(502, {})
                return _FakeResp(200, {"suggestions": [{"value": "pet water fountain"}]})

        class _FakeHttpx:
            Client = _FakeClient

        with mock.patch.object(crawlers, "proxy_candidates", return_value=["http://p1"]), \
             mock.patch.object(crawlers, "httpx", _FakeHttpx):
            values, err = amazon_suggestions("pet water", "US")
        self.assertEqual(err, "")
        self.assertEqual(values, ["pet water fountain"])
        proxies = {c.get("proxy") for c in calls}
        self.assertEqual(proxies, {"http://p1", None})  # 代理与兜底直连都尝试
        self.assertTrue(all(c["trust_env"] is False for c in calls))
        self.assertTrue(all(c["timeout"] <= crawlers.SUGGESTION_CANDIDATE_TIMEOUT_CAP for c in calls))

    def test_suggestions_empty_list_explains_reason(self):
        calls = []

        class _FakeResp:
            status_code = 200

            def json(self):
                return {"suggestions": []}

        class _FakeClient:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, **kwargs):
                return _FakeResp()

        class _FakeHttpx:
            Client = _FakeClient

        with mock.patch.object(crawlers, "proxy_candidates", return_value=["http://p1"]), \
             mock.patch.object(crawlers, "httpx", _FakeHttpx):
            values, err = amazon_suggestions("pet water", "US")
        self.assertEqual(values, [])
        self.assertIn("空列表", err)
        self.assertIn("http://p1", err)
        self.assertIn("直连", err)


class StoreClueParseTest(unittest.TestCase):
    """供应商寻源改为 Amazon 品牌 / 店铺线索：详情页解析卖家名与店铺链接。"""

    def test_parse_seller_from_seller_profile_trigger(self):
        html = ('<div id="bylineInfo">Visit the Veken Store</div>'
                '<a id="sellerProfileTriggerId" href="/sp?seller=A1X">Veken Official</a>')
        clue = parse_store_from_detail(html, base_url="https://www.amazon.com")
        self.assertEqual(clue["brand"], "Veken")
        self.assertEqual(clue["store_name"], "Veken Official")
        self.assertEqual(clue["kind"], "店铺")
        self.assertEqual(clue["store_url"], "https://www.amazon.com/sp?seller=A1X")

    def test_parse_store_falls_back_to_brand_store(self):
        html = '<a id="bylineInfo" href="/stores/Veken/page/1">Visit the Veken Store</a>'
        clue = parse_store_from_detail(html, base_url="https://www.amazon.com")
        self.assertEqual(clue["store_name"], "Veken")
        self.assertEqual(clue["kind"], "品牌")
        self.assertIn("/stores/Veken", clue["store_url"])

    def test_parse_merchant_info_sold_by(self):
        html = ('<div id="merchant-info">Sold by PETLIBRO Direct and Fulfilled by Amazon.</div>'
                '<div id="productDetails_feature_div"><table><tr><td>Brand Name</td><td>PETLIBRO</td></tr></table></div>')
        clue = parse_store_from_detail(html)
        self.assertEqual(clue["store_name"], "PETLIBRO Direct")
        self.assertEqual(clue["brand"], "PETLIBRO")

    def test_no_clue_when_fields_missing(self):
        clue = parse_store_from_detail("<html><body>nothing</body></html>")
        self.assertEqual(clue["store_name"], "")
        self.assertEqual(clue["brand"], "")


class BrandDetailEnrichmentTest(unittest.TestCase):
    """真实数据品牌补齐（2026-12-26 第二轮）：搜索卡片无品牌 → 详情页品牌字段。"""

    def test_parse_brand_from_byline(self):
        self.assertEqual(parse_brand_from_detail('<div id="bylineInfo">Visit the Veken Store</div>'), "Veken")
        self.assertEqual(parse_brand_from_detail('<div id="bylineInfo">Brand: PETLIBRO</div>'), "PETLIBRO")

    def test_parse_brand_from_logo_alt(self):
        html = '<a id="brandLogoBylineLink"><img alt="PetSafe" src="x.jpg"></a>'
        self.assertEqual(parse_brand_from_detail(html), "PetSafe")

    def test_parse_brand_from_product_details_table(self):
        html = ('<div id="productDetails_feature_div"><table class="prodDetTable">'
                '<tr><td class="a-text-bold">Brand Name</td><td class="prodDetAttrValue"> PetSafe </td></tr>'
                '<tr><td class="a-text-bold">Manufacturer</td><td>Radio Systems</td></tr>'
                '</table></div>')
        self.assertEqual(parse_brand_from_detail(html), "PetSafe")

    def test_parse_brand_from_detail_bullets(self):
        html = ('<div id="detailBullets_feature_div"><ul><li>'
                '<span>Brand \u200f : \u200e </span><span>PETLIBRO</span></li>'
                '<li><span>Manufacturer \u200f : \u200e </span><span>Radio Systems</span></li></ul></div>')
        self.assertEqual(parse_brand_from_detail(html), "PETLIBRO")

    def test_parse_brand_rejects_generic_and_manufacturer_only(self):
        self.assertEqual(parse_brand_from_detail('<div id="bylineInfo">Visit the Store</div>'), "")
        self.assertEqual(parse_brand_from_detail(
            '<div id="detailBullets_feature_div"><ul><li>'
            '<span>Manufacturer \u200f : \u200e </span><span>Radio Systems Corporation</span></li></ul></div>'), "")

    def test_fetch_brand_reports_verification_page(self):
        page = "<html><body><h4>Verifying browser capabilities</h4></body></html>"
        cls = _StubCrawler.make(AmazonCrawler, [page])
        c = cls([page])
        brand, err = c.fetch_brand("B0TEST0001", "US")
        self.assertEqual(brand, "")
        self.assertIn("验证", err)
        self.assertIn("验证", c.last_error)

    def test_fetch_brand_parses_detail_page(self):
        page = ('<html><body><div id="bylineInfo">Visit the Veken Store</div>'
                '<div id="productDetails_feature_div"><table><tr><td>Brand Name</td><td>Veken</td></tr></table></div>'
                '</body></html>')
        cls = _StubCrawler.make(AmazonCrawler, [page])
        c = cls([page])
        brand, err = c.fetch_brand("B0TEST0001", "US")
        self.assertEqual((brand, err), ("Veken", ""))
        self.assertEqual(c._cookies, {"i18n-prefs": "USD"})


class BrandEnrichmentToolsTest(unittest.TestCase):
    """search_products 对缺品牌商品抓详情页补齐（不联网：注入带 fetch_brand 的替身）。"""

    class _BrandFake:
        def __init__(self, fail_asins=()):
            self.last_error = ""
            self.fetch_calls: list[str] = []
            self.fail_asins = set(fail_asins)

        def search(self, keyword, marketplace="US", limit=48):
            products = []
            for i in range(5):
                products.append({
                    "asin": f"B0BRAND{i:03d}", "title": f"{keyword} 商品 {i}", "price": 20.0 + i,
                    "currency": "USD", "rating": 4.3, "review_count": 100 * (i + 1), "bsr": None,
                    "estimated_sales": None, "brand": "Known" if i == 0 else "",
                    "image_url": "https://example.com/a.jpg",
                    "product_url": f"https://www.amazon.com/dp/B0BRAND{i:03d}",
                    "bullets_count": None, "has_video": None, "has_aplus": None,
                    "has_image": True, "is_real": True,
                })
            return products[:limit], ""

        def fetch_brand(self, asin, marketplace="US"):
            self.fetch_calls.append(asin)
            if asin in self.fail_asins:
                return "", "详情页返回验证页"
            return f"品牌{asin[-1]}", ""

    def test_enrich_brands_fills_from_detail_and_reports_coverage(self):
        from module1_research.tools import ResearchTools

        fake = self._BrandFake(fail_asins={"B0BRAND003"})
        env = ResearchTools(online=True, amazon=fake).search_products("猫饮水机", "US")
        brands = {p["asin"]: p["brand"] for p in env["data"]["products"]}
        self.assertEqual(brands["B0BRAND000"], "Known")       # 已有品牌不请求详情页
        self.assertEqual(brands["B0BRAND001"], "品牌1")
        self.assertEqual(brands["B0BRAND002"], "品牌2")
        self.assertEqual(brands["B0BRAND003"], "")             # 失败留空，不猜
        self.assertEqual(brands["B0BRAND004"], "品牌4")
        self.assertEqual(fake.fetch_calls, ["B0BRAND001", "B0BRAND002", "B0BRAND003", "B0BRAND004"])
        self.assertIn("已补抓 4 个、成功 3 个、失败 1 个", env["note"])
        self.assertIn("仍有 1 个商品未取得品牌", env["note"])
        self.assertEqual(env["data"]["products"][1]["brand_source"], "detail")

        ov = ResearchTools(online=True, amazon=self._BrandFake()).market_overview("猫饮水机", "US")["data"]
        self.assertEqual(ov["brand_count"], 5)
        self.assertEqual(ov["brand_unknown_count"], 0)
        self.assertIsNotNone(ov["brand_concentration"])
        self.assertIn("已取品牌 5/5 个商品", ov["brand_concentration_note"])

    def test_enrich_brands_respects_limit(self):
        from dataclasses import replace

        from core.settings import get_settings
        from module1_research.tools import ResearchTools

        fake = self._BrandFake()
        settings = replace(get_settings(), crawler_brand_limit=2)
        env = ResearchTools(settings=settings, online=True, amazon=fake).search_products("猫饮水机", "US")
        # 缺品牌 4 个（B0BRAND001..004），等间隔取 2 个 → 每段中点索引 1、3（覆盖头尾，不是只取头部 001、002）
        self.assertEqual(fake.fetch_calls, ["B0BRAND002", "B0BRAND004"])
        self.assertIn("已补抓 2 个、成功 2 个", env["note"])
        self.assertIn("仍有 2 个商品未取得品牌", env["note"])

    def test_enrich_brands_skips_stub_without_fetch_brand(self):
        from module1_research.tools import ResearchTools

        class _NoBrandApi:
            last_error = ""

            def search(self, keyword, marketplace="US", limit=48):
                return ([{"asin": f"B0STUB{i:03d}", "title": f"{keyword} {i}", "price": 10.0,
                          "currency": "USD", "rating": 4.0, "review_count": 10, "brand": "",
                          "product_url": "", "is_real": True} for i in range(4)], "")

        env = ResearchTools(online=True, amazon=_NoBrandApi()).search_products("猫饮水机", "US")
        self.assertFalse(env["is_demo"])
        self.assertIn("本次未补抓详情页品牌", env["note"])
        self.assertIn("仍有 4 个商品未取得品牌", env["note"])


class BrandCacheTest(unittest.TestCase):
    """品牌本地持久缓存：读写、TTL、损坏降级、默认路径不落项目目录。"""

    def test_make_brand_cache_off_and_path(self):
        from module1_research.brand_cache import make_brand_cache

        self.assertIsNone(make_brand_cache("off"))
        self.assertIsNone(make_brand_cache("0"))
        custom = make_brand_cache("/tmp/some/brand.json")
        self.assertEqual(str(custom.path).replace("\\", "/"), "/tmp/some/brand.json")

    def test_default_path_not_in_project_dir(self):
        from pathlib import Path

        from module1_research.brand_cache import default_brand_cache_path

        project_root = Path(__file__).resolve().parent.parent
        p = default_brand_cache_path().resolve()
        self.assertNotIn(str(project_root), str(p))
        self.assertTrue(str(p).endswith("brand_cache.json"))

    def test_put_save_reload_and_ttl(self):
        import tempfile
        from pathlib import Path

        from module1_research.brand_cache import BrandCache

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sub" / "brand.json"
            c = BrandCache(path, ttl_seconds=100)
            self.assertIsNone(c.get("B0A", "US"))
            c.put("b0a", "Veken", "US", now=1000.0)
            c.put("B0B", "PETLIBRO", "UK", now=1000.0)
            self.assertEqual(c.get("B0A", "US", now=1050.0), "Veken")
            self.assertTrue(c.save())
            self.assertFalse(c.stats()["dirty"])

            c2 = BrandCache(path, ttl_seconds=100)
            self.assertEqual(c2.get("B0A", "us", now=1050.0), "Veken")   # 站点键大小写归一
            self.assertEqual(c2.get("B0B", "UK", now=1050.0), "PETLIBRO")
            self.assertIsNone(c2.get("B0B", "US", now=1050.0))            # 不同站点不串键
            self.assertIsNone(c2.get("B0A", "US", now=1200.0))            # 超过 TTL 视为未命中
            self.assertEqual(c2.load_error, "")

    def test_corrupt_file_degrades_silently(self):
        import tempfile
        from pathlib import Path

        from module1_research.brand_cache import BrandCache

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "brand.json"
            path.write_text("{not valid json", encoding="utf-8")
            c = BrandCache(path)
            self.assertIsNone(c.get("B0A", "US"))
            self.assertIn("JSONDecodeError", c.load_error)
            c.put("B0A", "Veken", "US")
            self.assertTrue(c.save())
            self.assertEqual(BrandCache(path).get("B0A", "US"), "Veken")

    def test_save_to_unwritable_target_returns_false(self):
        import tempfile
        from pathlib import Path

        from module1_research.brand_cache import BrandCache

        with tempfile.TemporaryDirectory() as td:
            blocked = Path(td) / "brand.json"
            blocked.mkdir()  # 目标路径被目录占用
            c = BrandCache(blocked)
            c.put("B0A", "Veken", "US")
            self.assertFalse(c.save())


class BrandPersistentCacheIntegrationTest(unittest.TestCase):
    """search_products 真实路径：先查品牌缓存，命中的不抓详情页；新抓到的写回并落盘。"""

    class _FakeProductsCrawler:
        searches = 0
        fetch_calls: list[str] = []

        def __init__(self, settings=None):
            self.last_error = ""

        def search(self, keyword, marketplace="US", limit=48):
            type(self).searches += 1
            return ([{
                "asin": f"B0CACHE{i:02d}", "title": f"{keyword} 商品 {i}", "price": 20.0 + i,
                "currency": "USD", "rating": 4.3, "review_count": 100 * (i + 1), "bsr": None,
                "estimated_sales": None, "brand": "", "image_url": "https://example.com/a.jpg",
                "product_url": f"https://www.amazon.com/dp/B0CACHE{i:02d}", "bullets_count": None,
                "has_video": None, "has_aplus": None, "has_image": True, "is_real": True,
            } for i in range(5)], "")

        def fetch_brand(self, asin, marketplace="US"):
            type(self).fetch_calls.append(asin)
            return f"Detail-{asin[-2:]}", ""

        def close(self):
            pass

    def test_cache_hits_skip_fetch_and_new_brands_persist(self):
        import tempfile
        from dataclasses import replace
        from pathlib import Path

        from core.settings import get_settings
        import module1_research.tools as tools_mod
        from module1_research.brand_cache import BrandCache
        from module1_research.tools import ResearchTools

        self._FakeProductsCrawler.searches = 0
        self._FakeProductsCrawler.fetch_calls = []

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "brand_cache.json"
            cache = BrandCache(path, ttl_seconds=3600)
            cache.put("B0CACHE00", "Cached0", "US", now=__import__("time").time())
            cache.put("B0CACHE01", "Cached1", "US", now=__import__("time").time())
            cache.save()

            settings = replace(get_settings(), crawler_brand_cache=str(path), crawler_brand_limit=24)
            with mock.patch.object(tools_mod, "AmazonCrawler", self._FakeProductsCrawler):
                env = ResearchTools(settings=settings, online=True, result_cache=False).search_products("猫饮水机", "US")
            products = {p["asin"]: p for p in env["data"]["products"]}
            self.assertEqual(products["B0CACHE00"]["brand"], "Cached0")
            self.assertEqual(products["B0CACHE00"]["brand_source"], "cache")
            self.assertEqual(products["B0CACHE01"]["brand"], "Cached1")
            # 只有缓存未命中的 3 个抓了详情页（并发完成顺序不定，按集合比）
            self.assertEqual(sorted(self._FakeProductsCrawler.fetch_calls), ["B0CACHE02", "B0CACHE03", "B0CACHE04"])
            self.assertEqual(products["B0CACHE02"]["brand"], "Detail-02")
            self.assertEqual(products["B0CACHE02"]["brand_source"], "detail")
            self.assertIn("已补抓 3 个、成功 3 个", env["note"])
            self.assertIn("另有 2 个命中本地品牌缓存、未重新请求详情页", env["note"])

            # 新抓到的 3 个已写回磁盘；新实例再跑全部命中缓存、不碰网络详情页
            reloaded = BrandCache(path, ttl_seconds=3600)
            self.assertEqual(reloaded.get("B0CACHE02", "US"), "Detail-02")
            self._FakeProductsCrawler.fetch_calls = []
            with mock.patch.object(tools_mod, "AmazonCrawler", self._FakeProductsCrawler):
                env2 = ResearchTools(settings=settings, online=True, result_cache=False).search_products("猫饮水机", "US")
            self.assertEqual(self._FakeProductsCrawler.fetch_calls, [])
            self.assertIn("命中本地品牌缓存 5 个（未重新请求详情页）", env2["note"])
            self.assertEqual(env2["data"]["products"][0]["brand_source"], "cache")

    def test_cache_disabled_by_setting_off(self):
        import tempfile
        from dataclasses import replace
        from pathlib import Path

        from core.settings import get_settings
        import module1_research.tools as tools_mod
        from module1_research.tools import ResearchTools

        self._FakeProductsCrawler.fetch_calls = []
        settings = replace(get_settings(), crawler_brand_cache="off", crawler_brand_limit=24)
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(tools_mod, "AmazonCrawler", self._FakeProductsCrawler):
                env = ResearchTools(settings=settings, online=True, result_cache=False).search_products("猫饮水机", "US")
        self.assertEqual(len(self._FakeProductsCrawler.fetch_calls), 5)
        self.assertNotIn("缓存", env["note"])
        self.assertTrue(all(p["brand_source"] == "detail" for p in env["data"]["products"]))


class SuggestionNegativeCacheTest(unittest.TestCase):
    """搜索建议失败负缓存：同词 10 分钟内不重复空等；refresh 强制重试。"""

    def setUp(self):
        import module1_research.tools as tools_mod

        self.tools_mod = tools_mod
        tools_mod.clear_suggestion_negative_cache()

    def tearDown(self):
        self.tools_mod.clear_suggestion_negative_cache()

    def test_failed_suggestion_cached_and_refresh_retries(self):
        calls = []

        def fake(keyword, marketplace="US"):
            calls.append((keyword, marketplace))
            return [], "p1: 接口返回空列表（可能受出口地区限制）"

        with mock.patch.object(self.tools_mod, "amazon_suggestions", side_effect=fake):
            v1, e1 = self.tools_mod.fetch_suggestions_throttled("pet water", "US")
            v2, e2 = self.tools_mod.fetch_suggestions_throttled("pet water", "US")
            v3, _ = self.tools_mod.fetch_suggestions_throttled("pet water", "US", refresh=True)
        self.assertEqual(v1, [])
        self.assertIn("空列表", e1)
        self.assertEqual(v2, [])
        self.assertIn("不重复重试", e2)
        self.assertEqual(len(calls), 2)  # 第二次命中负缓存不调底层；refresh 才强制重试
        self.assertEqual(v3, [])

    def test_success_not_negatively_cached(self):
        calls = []

        def fake(keyword, marketplace="US"):
            calls.append(keyword)
            return (["pet water fountain", "pet water bowl"], "") if len(calls) == 1 else (["a", "b", "c"], "")

        with mock.patch.object(self.tools_mod, "amazon_suggestions", side_effect=fake):
            v1, e1 = self.tools_mod.fetch_suggestions_throttled("pet water", "US")
            v2, e2 = self.tools_mod.fetch_suggestions_throttled("pet water", "US")
        self.assertEqual(len(calls), 2)
        self.assertEqual(v1[0], "pet water fountain")
        self.assertEqual(e1, "")
        self.assertEqual(e2, "")

    def test_keyword_research_reuses_negative_cache_across_instances(self):
        from module1_research.cache import TTLCache
        from module1_research.tools import ResearchTools

        calls = []

        def fake(keyword, marketplace="US"):
            calls.append(keyword)
            return [], "出口受限空列表"

        with mock.patch.object(self.tools_mod, "amazon_suggestions", side_effect=fake):
            t1 = ResearchTools(online=True, cache=TTLCache(1.0), result_cache=False)
            env1 = t1.keyword_research("宠物饮水机", "US")
            t2 = ResearchTools(online=True, cache=TTLCache(1.0), result_cache=False)
            env2 = t2.keyword_research("宠物饮水机", "US")
            env3 = t2.keyword_research("宠物饮水机", "US", refresh=True)
        # 第二次因负缓存不再调底层（仅第一次与 refresh 各调一次）
        self.assertEqual(len(calls), 2)
        self.assertTrue(env1["is_demo"] and env2["is_demo"])
        self.assertIn("不重复重试", env2["note"])


class DetailShortRetryTest(unittest.TestCase):
    """详情页品牌 / 评论页属补充数据：短重试（2 次尝试、≤0.5s 间隔），主数据请求仍按 MAX_RETRIES。"""

    class _FakeCookies:
        def __init__(self):
            self.items = {}

        def set(self, k, v):
            self.items[k] = v

    class _FakeClient:
        def __init__(self, status=503):
            self.calls = []
            self.status = status
            self.cookies = DetailShortRetryTest._FakeCookies()

        def get(self, url):
            self.calls.append(url)

            class _Resp:
                status_code = 503
                text = "<html>503 Service Unavailable</html>"
                reason_phrase = "Service Unavailable"

            r = _Resp()
            r.status_code = self.status
            return r

        def close(self):
            pass

    def _crawler(self, status=503):
        c = AmazonCrawler()
        c._client = self._FakeClient(status)
        c.MAX_RETRIES = 4
        return c

    def test_fetch_brand_retries_at_most_twice_with_short_delay(self):
        c = self._crawler(503)
        with mock.patch.object(crawlers.time, "sleep") as sleeper:
            brand, err = c.fetch_brand("B0TEST01", "US")
        self.assertEqual(brand, "")
        self.assertIn("503", err)
        self.assertEqual(c.request_attempts, 2)          # 不再按 4 次重试
        self.assertEqual(len(c._client.calls), 2)
        sleeps = [call.args[0] for call in sleeper.call_args_list]
        self.assertTrue(all(s <= 0.5 for s in sleeps), sleeps)  # 固定 0.5s，不再 2–3s / 2^attempt

    def test_fetch_reviews_also_short_retry(self):
        c = self._crawler(503)
        with mock.patch.object(crawlers.time, "sleep"):
            rows, err = c.fetch_reviews("B0TEST01", "US", 20)
        self.assertEqual(rows, [])
        self.assertIn("503", err)
        self.assertEqual(c.request_attempts, 2)

    def test_main_request_text_still_uses_max_retries(self):
        c = self._crawler(503)
        with mock.patch.object(crawlers.time, "sleep"):
            out = c.request_text("https://www.amazon.com/s?k=test")
        self.assertIsNone(out)
        self.assertEqual(c.request_attempts, 4)          # 主数据（搜索等）重试次数不变


class BrandNegativeCacheTest(unittest.TestCase):
    """详情页品牌失败负缓存：失败 ASIN 10 分钟内不重复等；refresh 强制重试；成功后清负缓存。"""

    class _NegCrawler:
        fetch_calls: list[str] = []
        fail = True

        def __init__(self, settings=None):
            self.last_error = ""

        def search(self, keyword, marketplace="US", limit=48):
            return ([{
                "asin": f"B0NEG{i:04d}", "title": f"{keyword} 商品 {i}", "price": 20.0 + i,
                "currency": "USD", "rating": 4.3, "review_count": 100 * (i + 1), "bsr": None,
                "estimated_sales": None, "brand": "", "image_url": "https://example.com/a.jpg",
                "product_url": f"https://www.amazon.com/dp/B0NEG{i:04d}", "bullets_count": None,
                "has_video": None, "has_aplus": None, "has_image": True, "is_real": True,
            } for i in range(4)], "")

        def fetch_brand(self, asin, marketplace="US"):
            type(self).fetch_calls.append(asin)
            if type(self).fail:
                return "", "HTTP 503: Service Unavailable"
            return f"Brand-{asin[-1]}", ""

        def close(self):
            pass

    def setUp(self):
        import module1_research.tools as tools_mod

        self.tools_mod = tools_mod
        tools_mod.clear_brand_negative_cache()
        self._NegCrawler.fetch_calls = []
        self._NegCrawler.fail = True

    def tearDown(self):
        self.tools_mod.clear_brand_negative_cache()

    def _search(self, settings, refresh=False):
        from module1_research.tools import ResearchTools

        with mock.patch.object(self.tools_mod, "AmazonCrawler", self._NegCrawler):
            return ResearchTools(settings=settings, online=True, result_cache=False).search_products(
                "猫饮水机", "US", refresh=refresh)

    def test_failed_asin_not_retried_until_refresh(self):
        from dataclasses import replace

        from core.settings import get_settings

        settings = replace(get_settings(), crawler_brand_cache="off", crawler_brand_limit=24)
        env1 = self._search(settings)
        self.assertEqual(len(self._NegCrawler.fetch_calls), 4)
        self.assertIn("已补抓 4 个、成功 0 个、失败 4 个", env1["note"])

        # 新实例（新内存缓存）同关键词：命中负缓存，不再抓详情页
        env2 = self._search(settings)
        self.assertEqual(len(self._NegCrawler.fetch_calls), 4)
        self.assertIn("另有 4 个此前抓取失败", env2["note"])
        self.assertIn("不重复抓取", env2["note"])
        self.assertFalse(any(p.get("brand") for p in env2["data"]["products"]))

        # refresh=True 清掉负缓存强制重试
        self._search(settings, refresh=True)
        self.assertEqual(len(self._NegCrawler.fetch_calls), 8)

    def test_success_clears_negative_cache_and_not_cached_as_failure(self):
        from dataclasses import replace

        from core.settings import get_settings

        settings = replace(get_settings(), crawler_brand_cache="off", crawler_brand_limit=24)
        self._search(settings)                     # 4 次失败 → 负缓存
        self._NegCrawler.fail = False
        env = self._search(settings, refresh=True)  # refresh 重试成功
        self.assertEqual(len(self._NegCrawler.fetch_calls), 8)
        self.assertTrue(all(p.get("brand") for p in env["data"]["products"]))
        self.assertIn("已补抓 4 个、成功 4 个", env["note"])
        self.assertNotIn("此前抓取失败", env["note"])
        # 成功不进负缓存：再来一次仍会按正常窗口补抓（成功清掉了失败记录）
        self._search(settings)
        self.assertEqual(len(self._NegCrawler.fetch_calls), 12)


if __name__ == "__main__":
    unittest.main()
