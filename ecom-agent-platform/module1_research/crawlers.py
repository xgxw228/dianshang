"""模块一 选品调研 —— 真实抓取器（复用工作区两个 demo 的请求策略）。

- AmazonCrawler：复用 amazon_crawler_app.py 的请求头 / 重试 / 退避 / 解析选择器，去掉 Streamlit 依赖；
  商品详情页同时解析品牌与店铺（卖家 / 品牌店）线索，供供应商寻源模块使用；
- GoogleTrendsProvider：复用 google_trends_demo.py 的趋势方向、变化率、峰值月份算法；取数改走 httpx 直调 Trends 接口（python 版 pytrends 走本地 HTTP 代理会 502 且缺浏览器头被 429）
- 所有方法失败时不抛异常，返回空结果 + 原因字符串，由 tools 层决定是否用演示数据兜底。
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote_plus, unquote, urljoin

import httpx
from bs4 import BeautifulSoup

from core.settings import Settings, get_settings
from module1_research.common import MARKETPLACES, MARKET_CURRENCY, TREND_LOW_SAMPLE_NONZERO_RATIO

_USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
]

# 价格文本前缀 → 币种。多字符符号必须排在单字符前面（S$ 先于 $）
_SYMBOL_CURRENCY = [
    ("US$", "USD"), ("CA$", "CAD"), ("CDN$", "CAD"), ("C$", "CAD"), ("AU$", "AUD"), ("A$", "AUD"),
    ("S$", "SGD"), ("HK$", "HKD"), ("NT$", "TWD"), ("MX$", "MXN"), ("R$", "BRL"), ("$", "USD"),
    ("£", "GBP"), ("€", "EUR"), ("￥", "JPY"), ("¥", "JPY"), ("₹", "INR"),
]
_ISO_CURRENCIES = ("USD", "GBP", "EUR", "JPY", "CAD", "AUD", "SGD", "HKD", "TWD", "CNY", "INR", "BRL", "MXN", "AED")
_DOLLAR_DEFAULT = {"USD", "CAD", "AUD", "SGD", "HKD", "MXN", "NZD"}

_VERIFY_MARKERS = (
    "captcha", "robot check", "bm-verify", "verifying your browser", "verifying browser",
    "verify you are human", "enter the characters you see below", "errors/validatecaptcha",
)


def is_verification_html(html: str) -> bool:
    """页面是否是验证码 / 浏览器能力验证页（HTTP 200 的拦截页也返回 True）。"""
    lowered = (html or "").lower()
    return any(marker in lowered for marker in _VERIFY_MARKERS)


def currency_from_price_text(text: str, default: str = "USD") -> str:
    """从价格文本前缀识别币种：'SGD 36.44'→SGD、'TWD 824.87'→TWD、'$27.99'→default（美元区站点）。

    识别不到时回退 default，不默认写死 USD。'$' 只用于美元区站点（US/CA/AU/SG/HK/MX），
    其它站点出现 '$' 按 USD 处理。
    """
    head = re.match(r"^\s*([^\d]+)", (text or "").replace("\u00a0", " ").strip())
    if not head:
        return default
    prefix = head.group(1).strip()
    upper = prefix.upper()
    for iso in _ISO_CURRENCIES:
        if iso in upper:
            return iso
    for sym, iso in _SYMBOL_CURRENCY:
        if prefix.startswith(sym) or prefix.endswith(sym):
            if sym == "$":
                return default if default in _DOLLAR_DEFAULT else "USD"
            if sym in ("¥", "￥"):
                return "JPY" if default == "JPY" else ("CNY" if "CN" in upper else "JPY")
            return iso
    return default


def _normalize_proxy(server: str) -> str:
    """把代理串归一成 URL：'127.0.0.1:7897' 或 'http=...;https=...' → 'http://...'；空串返回空。"""
    server = (server or "").strip()
    if not server:
        return ""
    if "=" in server:
        parts = dict(item.split("=", 1) for item in server.split(";") if "=" in item)
        server = (parts.get("https") or parts.get("http") or "").strip()
        if not server:
            return ""
    return server if "://" in server else f"http://{server}"


def windows_system_proxy() -> str:
    """读取 Windows「Internet 设置」里的系统代理（浏览器同款）；未开启或读不到返回空串。"""
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return ""
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except Exception:  # noqa: BLE001 - 非 Windows / 无权限 / 键不存在都按「没有系统代理」处理
        return ""
    return _normalize_proxy(str(server or ""))


def proxy_candidates(settings: Optional[Settings] = None) -> list[str]:
    """代理优先级：显式配置 CRAWLER_PROXY/TRENDS_PROXY > Windows 系统代理（浏览器同款）> 环境变量 HTTP(S)_PROXY。"""
    s = settings or get_settings()
    out: list[str] = []
    explicit = _normalize_proxy(s.crawler_proxy)
    if explicit:
        out.append(explicit)
    sys_proxy = windows_system_proxy()
    if sys_proxy and sys_proxy not in out:
        out.append(sys_proxy)
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = _normalize_proxy(os.environ.get(name, ""))
        if v and v not in out:
            out.append(v)
    return out


class BaseCrawler:
    """通用 HTTP 请求：与 demo 的 DemoBaseCrawler 相同的重试 / 退避策略。"""

    def __init__(self, settings: Optional[Settings] = None):
        s = settings or get_settings()
        self.TIMEOUT = float(s.crawler_timeout)
        self.MAX_RETRIES = max(1, int(s.crawler_max_retries))
        self.BASE_DELAY = max(0.0, float(s.crawler_delay))
        candidates = proxy_candidates(s)
        self.PROXY: Optional[str] = candidates[0] if candidates else None  # 代理优先级见 proxy_candidates
        self._client: Optional[httpx.Client] = None
        self._cookies: dict[str, str] = {}  # 请求前写入 client 的 cookie（如 i18n-prefs=USD）
        self.last_status: Optional[int] = None
        self.last_error: str = ""
        self.request_attempts = 0

    def _default_headers(self) -> dict[str, str]:
        return {
            "User-Agent": random.choice(_USER_AGENTS),
            "Accept": "text/html,application/json,*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        }

    def _delay(self) -> None:
        time.sleep(self.BASE_DELAY + random.uniform(0, 1.0))

    def _ensure_client(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(
                # 连接超时与读取超时分开：连不上 5s 就换下一次重试，不再等满 12s×4
                timeout=httpx.Timeout(connect=5.0, read=self.TIMEOUT, write=5.0, pool=5.0),
                proxy=self.PROXY,
                trust_env=self.PROXY is None,  # 已按优先级选到代理就显式用；没有才交给 httpx 读环境变量
                follow_redirects=True,
                headers=self._default_headers(),
            )
        for ck, cv in self._cookies.items():
            self._client.cookies.set(ck, cv)
        return self._client

    def _renew_client(self) -> None:
        """丢弃当前连接，下次请求重新建连（经代理重新选出口）。

        仅处理真实 httpx.Client；测试里的替身客户端保持不变（否则会被重建为真客户端）。
        """
        if isinstance(self._client, httpx.Client):
            self.close()

    def request_text(self, url: str, retries: Optional[int] = None,
                     retry_delay: Optional[float] = None) -> Optional[str]:
        """请求一个 URL。

        - 默认（搜索 / 主数据）：按 MAX_RETRIES（默认 4）重试，间隔 BASE_DELAY + 0–1s；超时退避 2^attempt 秒；
        - 传 retries / retry_delay 时按显式次数与固定间隔重试（详情页品牌、评论页等补充数据用短重试，
          避免一条 503 等 4 次 × 2–3s 拖慢整个品牌窗口）；
        - 遇到 5xx 响应后丢弃当前连接再重试：代理节点返回 503 时换一条连接（换出口）有机会恢复，
          否则同一连接上的 4 次重试会一起失败（2026-12-29 实测：同节点连续 503，新连接即 200）。
        """
        self.last_error = ""
        self.request_attempts = 0
        attempts = self.MAX_RETRIES if retries is None else max(1, int(retries))
        for attempt in range(attempts):
            client = self._ensure_client()
            try:
                self.request_attempts += 1
                resp = client.get(url)
                self.last_status = resp.status_code
                if resp.status_code == 200:
                    return resp.text
                hint = BeautifulSoup(resp.text[:8000], "html.parser").get_text(" ", strip=True)
                hint = re.sub(r"\s+", " ", hint)[:200]
                self.last_error = f"HTTP {resp.status_code}: {resp.reason_phrase}" + (f"；摘要：{hint}" if hint else "")
                if resp.status_code in (403, 404):
                    return None
                if resp.status_code >= 500 and attempt < attempts - 1:
                    self._renew_client()
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                if attempt == attempts - 1:
                    return None
                time.sleep(max(0.0, retry_delay if retry_delay is not None else 2 ** attempt))
                continue
            if retry_delay is not None:
                time.sleep(max(0.0, retry_delay))
            else:
                self._delay()
        return None

    def _request_short(self, url: str) -> Optional[str]:
        """补充数据（详情页品牌 / 评论页）抓取：最多 2 次尝试、间隔 0.5s，不按主数据 4 次 × 2–3s 重试。

        测试 / 自定义替身只覆盖 request_text(url) 一个参数时回退到单参数调用，保持兼容。
        """
        try:
            return self.request_text(url, retries=2, retry_delay=0.5)
        except TypeError:
            return self.request_text(url)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


def _parse_price(text: str) -> Optional[float]:
    """'$1,299.99' → 1299.99；'15,99'（欧式小数逗号）→ 15.99；解析不到返回 None。"""
    if not text:
        return None
    m = re.search(r"\d[\d.,]*\d|\d", str(text))
    if not m:
        return None
    raw = m.group(0)
    try:
        if "," in raw and "." in raw:
            # 1.234,56（欧式千分位点 + 小数逗号） vs 1,299.99（美式）
            raw = raw.replace(".", "").replace(",", ".") if raw.rfind(",") > raw.rfind(".") else raw.replace(",", "")
        elif "," in raw:
            head, _, tail = raw.rpartition(",")
            raw = f"{head}.{tail}" if (len(tail) == 2 and "," not in head) else raw.replace(",", "")
        return round(float(raw), 2)
    except ValueError:
        return None


def _parse_rating(text: str) -> Optional[float]:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*out of\s*5", text)
    if m:
        return float(m.group(1))
    m = re.search(r"([0-5](?:\.\d+)?)", text)
    return float(m.group(1)) if m else None


def _parse_count(text: str) -> int:
    """'(5.3K)' → 5300；'1,207 ratings' → 1207；'2.1M' → 2100000；解析不到返回 0。"""
    if not text:
        return 0
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([KkMm])?", str(text).replace("\u00a0", " "))
    if not m:
        return 0
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return 0
    suffix = (m.group(2) or "").upper()
    if suffix == "K":
        value *= 1_000
    elif suffix == "M":
        value *= 1_000_000
    return int(round(value))


def normalize_product(asin: str, title: str, price: Any, rating: Any, review_count: Any,
                      image_url: str = "", product_url: str = "", currency: str = "USD",
                      brand: str = "") -> Optional[dict[str, Any]]:
    if not asin or not title:
        return None
    return {
        "asin": asin.strip(),
        "title": title.strip(),
        "price": price if isinstance(price, (int, float)) else _parse_price(str(price)),
        "currency": (currency or "USD").upper(),
        "rating": rating if isinstance(rating, (int, float)) else _parse_rating(str(rating)),
        "review_count": int(review_count) if isinstance(review_count, (int, float)) else _parse_count(str(review_count)),
        "bsr": None,
        "brand": (brand or "").strip(),  # 卡片没给品牌就留空，不拿标题首词凑
        "image_url": image_url or "",
        "product_url": product_url or "",
        "bullets_count": None,
        "has_video": None,
        "has_aplus": None,
        "has_image": bool(image_url),
        "is_real": True,
    }


_BRAND_LABELS = {"brand name", "brand", "品牌", "品牌名"}
_GENERIC_BRAND_VALUES = {"store", "brand", "shop", "unknown", "n/a"}
_BYLINE_PREFIX = re.compile(r"^(?:visit\s+the\s+|brand\s*[:：]\s*|品牌\s*[:：]\s*)", re.I)
_BYLINE_SUFFIX = re.compile(r"\s+store$", re.I)


def _clean_brand(text: str) -> str:
    """清理品牌文本里的方向控制符 / 不换行空格 / 多余空白，最长留 80 字符。"""
    cleaned = str(text or "").replace("\u200e", " ").replace("\u200f", " ").replace("\u00a0", " ")
    cleaned = re.sub(r"[\u200b-\u200f]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" \"'")[:80]


def parse_brand_from_detail(html: str) -> str:
    """从 Amazon 商品详情页解析品牌：bylineInfo → 品牌 Logo alt → Brand Name 表 → Product details 列表。

    搜索卡片本身没有品牌字段（实测 0 处 brand）；详情页实测 12/12 能取到品牌。
    解析不到返回空串，不拿标题首词猜。
    """
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")

    # 1) byline：「Visit the Veken Store」/「Brand: Veken」/「Visit the Store」（无品牌时是空壳）
    byline = soup.select_one("#bylineInfo")
    if byline is not None:
        text = _clean_brand(byline.get_text(" ", strip=True))
        if text:
            text = _BYLINE_PREFIX.sub("", text).strip()
            text = _BYLINE_SUFFIX.sub("", text).strip()
            if text and text.lower() not in _GENERIC_BRAND_VALUES:
                return text

    # 2) 品牌 Logo 链接的 img alt（实测 PetSafe / PETLIBRO / SIBAYS）
    logo = soup.select_one("#brandLogoBylineLink img[alt], #brandLogoBylineLink img")
    if logo is not None:
        alt = _clean_brand(str(logo.get("alt") or ""))
        if alt and alt.lower() not in _GENERIC_BRAND_VALUES:
            return alt

    # 3) Product information / 技术规格表：<td>Brand Name</td><td>PetSafe</td>（实测 12/12 命中）
    for row in soup.select(
        "#productDetails_feature_div table tr, #productDetails_techSpec_section_1 tr, "
        "#productDetails_detailBullets_sections1 tr, #prodDetails table tr"
    ):
        cells = row.find_all(["th", "td"])
        if len(cells) < 2:
            continue
        label = _clean_brand(cells[0].get_text(" ", strip=True)).strip(":： ").lower()
        if label in _BRAND_LABELS:
            value = _clean_brand(cells[1].get_text(" ", strip=True))
            if value and value.lower() not in _GENERIC_BRAND_VALUES:
                return value

    # 4) Product details 折叠列表：「Brand ‏ : ‎ PETLIBRO」
    for li in soup.select("#detailBullets_feature_div li"):
        raw = _clean_brand(li.get_text(" ", strip=True))
        m = re.match(r"^(?:Brand Name|Brand|品牌名|品牌)\s*[:：]?\s*(.+)$", raw, re.I)
        if m:
            value = _clean_brand(m.group(1)).strip(":： ")
            if value and value.lower() not in _GENERIC_BRAND_VALUES:
                return value
    return ""


def parse_store_from_detail(html: str, base_url: str = "") -> dict[str, str]:
    """从 Amazon 商品详情页解析店铺线索：品牌、卖家名（Sold by）、店铺 / 卖家链接。

    解析不到就留空，不猜；品牌复用 parse_brand_from_detail。
    """
    out = {"brand": "", "store_name": "", "store_url": "", "kind": ""}
    if not html:
        return out
    brand = parse_brand_from_detail(html)
    out["brand"] = brand
    soup = BeautifulSoup(html, "html.parser")

    # 1) Buy Box 的「Sold by」卖家链接（#sellerProfileTriggerId）
    seller = soup.select_one("#sellerProfileTriggerId")
    if seller is not None:
        name = _clean_brand(seller.get_text(" ", strip=True))
        if name and name.lower() not in _GENERIC_BRAND_VALUES:
            out["store_name"] = name
            out["kind"] = "店铺"
            href = str(seller.get("href") or "")
            if href:
                out["store_url"] = urljoin(base_url, href) if base_url else href
    # 2) merchant-info 文本：「Sold by XXX」
    if not out["store_name"]:
        info = soup.select_one("#merchant-info")
        if info is not None:
            text = _clean_brand(info.get_text(" ", strip=True))
            m = re.search(r"Sold by\s+(.+?)(?:\.|,|\s+and\s+Fulfilled|\s+Fulfilled by|\s+ships from|$)", text, re.I)
            if m:
                name = _clean_brand(m.group(1))
                if name and name.lower() not in _GENERIC_BRAND_VALUES:
                    out["store_name"] = name
                    out["kind"] = "店铺"
    # 3) 品牌店 byline 链接（Visit the XXX Store）
    byline = soup.select_one("#bylineInfo")
    if byline is not None:
        href = str(byline.get("href") or "")
        if href and not out["store_url"]:
            out["store_url"] = urljoin(base_url, href) if base_url else href
        if not out["store_name"] and brand:
            out["store_name"] = brand
            out["kind"] = "品牌"
    if out["store_name"] and not out["kind"]:
        out["kind"] = "品牌" if out["store_name"] == brand else "店铺"
    return out


def _product_url_from_card(card: BeautifulSoup, asin: str, base_url: str) -> str:
    """商品详情页链接：优先 /dp/ASIN（含 ssps 链接里 url= 解出的 dp），否则用 ASIN 拼规范链接。"""
    for a in card.select('a[href*="/dp/"]'):
        href = str(a.get("href") or "")
        if "sspa/click" in href:
            continue
        m = re.search(r"/dp/([A-Z0-9]{10})", href)
        if m:
            return f"{base_url}/dp/{m.group(1)}"
    for a in card.select('a[href*="url="]'):
        m = re.search(r"[?&]url=([^&]+)", str(a.get("href") or ""))
        if m:
            m2 = re.search(r"/dp/([A-Z0-9]{10})", unquote(m.group(1)))
            if m2:
                return f"{base_url}/dp/{m2.group(1)}"
    return f"{base_url}/dp/{asin}" if asin else ""


class AmazonCrawler(BaseCrawler):
    """Amazon 搜索结果页抓取（与 amazon_crawler_app.py 同一套解析逻辑）。"""

    @staticmethod
    def _is_challenge_html(html: str) -> bool:
        """HTTP 200 但不是搜索结果页：bm-verify 中转页 / 验证码页 / 极小空壳页。"""
        lowered = html.lower()
        if "captcha" in lowered or "robot check" in lowered or "bm-verify" in lowered:
            return True
        return len(html) < 50_000 and "s-search-result" not in lowered

    def search(self, keyword: str, marketplace: str = "US", limit: int = 48) -> tuple[list[dict], str]:
        domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
        base_url = f"https://www.amazon.{domain}"
        url = f"{base_url}/s?k={quote_plus(keyword)}&ref=nb_sb_noss"
        # Amazon 会按出口 IP 显示当地币种（同代理实测出现过 SGD / TWD）。用 cookie 锁定本站币种，
        # 否则会把 SGD/TWD 的数字当 USD 用；下方解析仍按页面价格文本识别实际币种，不只信 cookie。
        default_currency = MARKET_CURRENCY.get(marketplace, "USD")
        self._cookies = {"i18n-prefs": default_currency}

        # 200 的验证中转页 / 空壳页当作可重试失败；若页面给出 bm-verify 中转地址则跟进一次
        html = ""
        followed_refresh = False
        for round_no in range(self.MAX_RETRIES):
            html = self.request_text(url)
            if not html:
                # request_text 内部已按 MAX_RETRIES 重试过网络 / 非 200 错误，这里不再叠加
                return [], self.last_error or "请求失败"
            lowered = html.lower()
            if "captcha" in lowered or "robot check" in lowered:
                return [], "页面疑似验证码 / Robot Check，未尝试绕过"
            if not self._is_challenge_html(html):
                break
            self.last_error = "HTTP 200 但返回验证中转页 / 空壳页（无商品结果），已按失败重试"
            refresh = re.search(r"URL='([^']+)'", html) or re.search(r'url=([^"\'>\s]+)', html, re.I)
            if refresh and not followed_refresh:
                nxt = refresh.group(1).replace("&amp;", "&")
                url = nxt if nxt.startswith("http") else base_url + nxt
                followed_refresh = True
                time.sleep(2.0)  # 中转页自带 meta refresh 5s，这里短等
            if round_no == self.MAX_RETRIES - 1:
                return [], "多次重试仍返回验证中转页 / 空壳页，未解析到商品卡片"
            self._renew_client()  # 换一条连接 / 出口再试，避免同一节点连续返回中转页
            self._delay()

        soup = BeautifulSoup(html, "html.parser")
        cards = soup.select('div[data-component-type="s-search-result"], div.s-result-item[data-asin]')
        results: list[dict] = []
        seen: set[str] = set()
        for card in cards:
            asin = (card.get("data-asin") or "").strip()
            if not asin or asin in seen:
                continue
            seen.add(asin)
            title_node = card.select_one("h2 a span") or card.select_one("h2 span")
            title = title_node.get_text(" ", strip=True) if title_node else ""
            if not title:
                continue

            # 价格与币种：优先 .a-offscreen（'$27.99' / 'SGD 36.44'），它带完整币种前缀；
            # 没有时再用 whole + fraction 拼（whole 自带尾部 '.'，需去掉避免 '824..87'）。
            price = None
            currency = default_currency
            offscreen = card.select_one(".a-price .a-offscreen")
            offscreen_text = offscreen.get_text(" ", strip=True) if offscreen else ""
            if offscreen_text:
                price = _parse_price(offscreen_text)
                currency = currency_from_price_text(offscreen_text, default_currency)
            else:
                whole = card.select_one(".a-price .a-price-whole")
                frac = card.select_one(".a-price .a-price-fraction")
                symbol_node = card.select_one(".a-price .a-price-symbol")
                if whole:
                    raw = whole.get_text(strip=True).replace(",", "").rstrip(".")
                    if frac:
                        raw += "." + frac.get_text(strip=True)
                    price = _parse_price(raw)
                if symbol_node:
                    currency = currency_from_price_text(symbol_node.get_text(strip=True), default_currency)

            image_node = card.select_one("img.s-image")
            image_url = ""
            if image_node:
                image_url = image_node.get("src") or image_node.get("data-src") or ""
                if image_url.startswith("{"):
                    image_url = ""

            rating_node = card.select_one("span.a-icon-alt")
            rating = rating_node.get_text(" ", strip=True) if rating_node else ""

            # 评论数：页面可见文本是 '(5.3K)' 这类缩写，a[aria-label] 里有完整的 '1,207 ratings'，优先读它
            reviews = ""
            review_aria = card.select_one('[aria-label*="ratings"], [aria-label*="reviews"]')
            if review_aria is not None:
                reviews = str(review_aria.get("aria-label") or "")
            if not reviews:
                review_node = card.select_one(
                    'a[href*="#customerReviews"] span, span[aria-label*="ratings"], a[aria-label*="ratings"]'
                )
                reviews = review_node.get_text(" ", strip=True) if review_node else ""

            href = _product_url_from_card(card, asin, base_url)

            item = normalize_product(asin, title, price, rating, reviews, image_url, href, currency=currency)
            if item:
                results.append(item)
            if len(results) >= limit:
                break
        if not results:
            return [], "页面已返回但未解析到商品卡片（结构变化或非结果页）"
        return results, ""

    def fetch_brand(self, asin: str, marketplace: str = "US") -> tuple[str, str]:
        """从商品详情页取品牌（搜索结果卡片不含品牌字段）。返回 (品牌, 错误原因)。

        详情页约 2MB、单条约 3s，调用方需控制数量与并发（见 ResearchTools._enrich_brands）。
        """
        asin = (asin or "").strip().upper()
        if not asin:
            return "", "缺少 ASIN"
        domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
        self._cookies = {"i18n-prefs": MARKET_CURRENCY.get(marketplace, "USD")}
        # 品牌是补充数据：短重试（2 次尝试、间隔 0.5s），单条 503 不再拖 4 次 × 2–3s
        html = self._request_short(f"https://www.amazon.{domain}/dp/{asin}")
        if not html:
            return "", self.last_error or "详情页请求失败"
        if is_verification_html(html):
            self.last_error = "详情页返回验证页（疑似验证码 / 浏览器能力验证），未尝试绕过"
            return "", self.last_error
        brand = parse_brand_from_detail(html)
        if not brand:
            self.last_error = "详情页未解析到品牌字段"
            return "", self.last_error
        return brand, ""

    def fetch_store_clue(self, asin: str, marketplace: str = "US") -> tuple[dict[str, str], str]:
        """从商品详情页取品牌 / 店铺线索。返回 (线索 dict, 错误原因)。

        字段：brand / store_name / store_url / kind。详情页约 2MB、单条约 3s，
        调用方需控制数量与并发（见 ResearchTools._fetch_supplier_clues）。
        """
        asin = (asin or "").strip().upper()
        if not asin:
            return {}, "缺少 ASIN"
        domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
        base_url = f"https://www.amazon.{domain}"
        self._cookies = {"i18n-prefs": MARKET_CURRENCY.get(marketplace, "USD")}
        html = self._request_short(f"{base_url}/dp/{asin}")
        if not html:
            return {}, self.last_error or "详情页请求失败"
        if is_verification_html(html):
            self.last_error = "详情页返回验证页（疑似验证码 / 浏览器能力验证），未尝试绕过"
            return {}, self.last_error
        clue = parse_store_from_detail(html, base_url=base_url)
        if not clue.get("store_name") and not clue.get("brand"):
            self.last_error = "详情页未解析到品牌或店铺字段"
            return {}, self.last_error
        return clue, ""

    def fetch_reviews(self, asin: str, marketplace: str = "US", limit: int = 20) -> tuple[list[dict], str]:
        """尝试抓取商品评论页；多数情况下会被登录 / 验证码拦截，失败返回空。"""
        domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
        url = f"https://www.amazon.{domain}/product-reviews/{asin}/?reviewerType=all_reviews"
        html = self._request_short(url)  # 评论页属补充数据：短重试，失败另有短期负缓存
        if not html:
            return [], self.last_error or "评论页请求失败"
        if is_verification_html(html):
            self.last_error = "评论页返回验证页（疑似验证码 / 浏览器能力验证），未尝试绕过"
            return [], self.last_error
        soup = BeautifulSoup(html, "html.parser")
        out: list[dict] = []
        for node in soup.select('div[data-hook="review"]'):
            star_node = node.select_one('i[data-hook="review-star-rating"] span, i[data-hook="cmps-review-star-rating"] span')
            body_node = node.select_one('span[data-hook="review-body"]')
            if not body_node:
                continue
            star = _parse_rating(star_node.get_text(" ", strip=True) if star_node else "")
            text = body_node.get_text(" ", strip=True)
            if text:
                out.append({"asin": asin, "rating": star, "text": text})
            if len(out) >= limit:
                break
        if not out:
            self.last_error = "评论页未解析到评论（可能需要登录、被验证拦截或页面结构变化）"
            return [], self.last_error
        return out, ""


# ---------------- Google Trends（复用 google_trends_demo.py 的算法） ----------------

_GEO_MAP = {"US": "", "UK": "GB", "DE": "DE", "JP": "JP", "CA": "CA"}
_SOURCE_LABEL = {
    "US": "Google Trends（美国）",
    "UK": "Google Trends（英国）",
    "DE": "Google Trends（德国）",
    "JP": "Google Trends（日本）",
    "CA": "Google Trends（加拿大）",
}
_TIMEFRAME_MAP = {"3m": "today 3-m", "6m": "today 6-m", "12m": "today 12-m", "5y": "today 5-y"}


def compute_direction(values: list[float]) -> str:
    """前后半段均值对比：>1.1 倍上升，<0.9 倍下降，否则稳定（与 demo 一致）。"""
    if len(values) < 4:
        return "stable"
    half = len(values) // 2
    earlier_vals, recent_vals = values[:half], values[half:]
    earlier = sum(earlier_vals) / len(earlier_vals) if earlier_vals else 0
    recent = sum(recent_vals) / len(recent_vals) if recent_vals else 0
    if earlier > 0 and recent > earlier * 1.1:
        return "up"
    if earlier > 0 and recent < earlier * 0.9:
        return "down"
    return "stable"


def compute_growth(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    half = len(values) // 2
    earlier, recent = values[:half], values[half:]
    avg_e = sum(earlier) / len(earlier)
    avg_r = sum(recent) / len(recent)
    if avg_e == 0:
        return 0.0
    return round((avg_r - avg_e) / avg_e * 100, 1)


def trend_sample_stats(values: list[float]) -> dict[str, Any]:
    """趋势序列的样本质量：非零月份数 / 占比，占比 < 阈值（默认 0.6）判为低样本。

    低样本的典型来源：小语种 / 小众关键词在 Google Trends 里大部分月份热度为 0，只零星几个点非零；
    此时前后半段均值对比（compute_direction）极易被单个非零点拉成 up/down，方向不稳定，
    因此只标注低样本、置信度 Low，方向仅作参考。
    """
    clean = [float(v) for v in values if v is not None]
    total = len(clean)
    nonzero = sum(1 for v in clean if v > 0)
    ratio = round(nonzero / total, 3) if total else 0.0
    return {
        "point_count": total,
        "nonzero_points": nonzero,
        "nonzero_ratio": ratio,
        "low_sample": total > 0 and ratio < TREND_LOW_SAMPLE_NONZERO_RATIO,
    }


def compute_peak_months(points: list[tuple[str, float]]) -> list[dict]:
    """points: [('2026-01', 55.0), ...] → 热度前三 [{rank, month, year, label, value}]。"""
    if len(points) < 3:
        return []
    peaks: list[dict] = []
    for label, value in sorted(points, key=lambda x: x[1], reverse=True)[:3]:
        try:
            year_s, month_s = label.split("-")[:2]
            peaks.append({"rank": len(peaks) + 1, "year": int(year_s), "month": int(month_s),
                          "label": label, "value": round(float(value), 1)})
        except (ValueError, IndexError):
            continue
    return peaks


class _TrendsRateLimited(RuntimeError):
    """Google Trends 热点接口瞬时 429 限流，可等待后重试。"""


def _parse_trends_json(text: str) -> Any:
    """Google Trends 的 JSON 响应带 ")]}',\\n" 前缀（部分接口无逗号），剥掉再解析。"""
    body = text.lstrip()
    if body.startswith(")]}'"):
        body = body[4:].lstrip()
        if body.startswith(","):
            body = body[1:].lstrip()
    return json.loads(body)


def _timeline_to_monthly(payload: dict[str, Any]) -> list[tuple[str, float]]:
    """widgetdata/multiline 响应 → 月度均值点 [('2026-01', 42.0), ...]（与原先 pytrends 分月口径一致）。"""
    timeline = (payload.get("default") or {}).get("timelineData") or []
    buckets: dict[str, list[float]] = {}
    for item in timeline:
        try:
            ts = int(item["time"])
            vals = item.get("value") or []
            if not vals:
                continue
            val = float(vals[0])
        except (KeyError, TypeError, ValueError):
            continue
        month = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m")
        buckets.setdefault(month, []).append(val)
    return [(m, round(sum(v) / len(v), 1)) for m, v in sorted(buckets.items())]


class GoogleTrendsProvider:
    """Google Trends 数据获取：httpx 直调 Trends 的 explore / widgetdata 接口（与其它爬虫同一套代理与超时）。

    原先用 pytrends：它内部走 requests，经本地 HTTP 代理时 CONNECT 隧道会 502（实测 3/3 失败），
    且不带浏览器头、首访没有 NID cookie，热点接口直接 429。改为同一接口用 httpx 自己取数，
    方向 / 增长率 / 峰值月 的算法仍复用 google_trends_demo.py。失败返回 None。
    """

    def __init__(self, settings: Optional[Settings] = None):
        self.settings = settings or get_settings()
        self.last_error: Optional[BaseException] = None
        self.used_proxy: Optional[str] = None
        self.attempts = 0

    def _fetch_with_proxy(self, proxy: Optional[str], keyword: str, marketplace: str, timeframe: str) -> Optional[dict[str, Any]]:
        geo = _GEO_MAP.get(marketplace, "")
        tf = _TIMEFRAME_MAP.get(timeframe, "today 12-m")
        hl = "en-US" if marketplace == "US" else f"{marketplace.lower()}-{marketplace}"
        json_headers = {"Accept": "application/json, text/plain, */*",
                        "Referer": "https://trends.google.com/trends/explore"}
        timeout = httpx.Timeout(connect=5.0, read=float(self.settings.crawler_timeout), write=5.0, pool=5.0)

        with httpx.Client(
            proxy=proxy,
            trust_env=proxy is None,
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": random.choice(_USER_AGENTS),
                     "Accept-Language": "en-US,en;q=0.9" if marketplace == "US" else hl},
        ) as client:
            # 1) 先访问 Trends 首页拿 NID cookie —— 缺它 explore 会直接 429（实测）
            client.get(f"https://trends.google.com/trends/?geo={geo or 'US'}")

            # 2) explore：拿 TIMESERIES 组件的 token
            req = {"comparisonItem": [{"keyword": keyword, "geo": geo, "time": tf}],
                   "category": 0, "property": ""}
            resp = client.get(
                "https://trends.google.com/trends/api/explore",
                params={"hl": hl, "tz": "360", "req": json.dumps(req, separators=(",", ":"))},
                headers=json_headers,
            )
            if resp.status_code == 429:
                raise _TrendsRateLimited("Google Trends 热点接口限流（HTTP 429）")
            if resp.status_code != 200:
                raise RuntimeError(f"Google Trends explore 返回 HTTP {resp.status_code}")
            widgets = (_parse_trends_json(resp.text) or {}).get("widgets") or []
            timeseries = next((w for w in widgets if w.get("id") == "TIMESERIES"), None)
            if not timeseries:
                raise RuntimeError("Google Trends 响应缺少 TIMESERIES 组件")

            # 3) widgetdata/multiline：真正的逐点热度
            resp2 = client.get(
                "https://trends.google.com/trends/api/widgetdata/multiline",
                params={"hl": hl, "tz": "360",
                        "req": json.dumps(timeseries["request"], separators=(",", ":")),
                        "token": timeseries["token"]},
                headers=json_headers,
            )
            if resp2.status_code == 429:
                raise _TrendsRateLimited("Google Trends 趋势数据限流（HTTP 429）")
            if resp2.status_code != 200:
                raise RuntimeError(f"Google Trends multiline 返回 HTTP {resp2.status_code}")
            points = _timeline_to_monthly(_parse_trends_json(resp2.text))

        values = [v for _, v in points]
        if not values:
            return None
        growth = compute_growth(values)
        direction = compute_direction(values)
        sample = trend_sample_stats(values)
        return {
            "direction": direction,
            "growth": growth,
            "yoy_growth": growth,
            "peak_months": compute_peak_months(points),
            "trend_data": [{"date": d, "value": v} for d, v in points],
            "source": _SOURCE_LABEL.get(marketplace, "Google Trends"),
            # 低样本（非零月份占比 < 0.6）降为 Low，其余 Medium；数值字段原样保留，是否采信由调用方决定
            "confidence": "Low" if sample["low_sample"] else "Medium",
            "low_sample": sample["low_sample"],
            "nonzero_points": sample["nonzero_points"],
            "point_count": sample["point_count"],
            "nonzero_ratio": sample["nonzero_ratio"],
            "keyword": keyword,
            "marketplace": marketplace,
            "timeframe": timeframe,
        }

    def _probe_candidate(self, proxy: Optional[str], keyword: str, marketplace: str,
                         timeframe: str) -> tuple[Optional[dict[str, Any]], list[str]]:
        """单个候选的完整尝试：429 限流等 2 秒重试一次（同候选）；其它异常直接返回原因。"""
        label = proxy or "直连"
        failures: list[str] = []
        for retry in range(2):
            self.attempts += 1
            try:
                result = self._fetch_with_proxy(proxy, keyword, marketplace, timeframe)
            except _TrendsRateLimited as exc:
                failures.append(f"{label}: {exc}")
                if retry == 0:
                    time.sleep(2.0)
                    continue
                return None, failures
            except Exception as exc:  # noqa: BLE001 - 网络/解析失败按候选换下一个
                failures.append(f"{label}: {type(exc).__name__}: {exc}")
                return None, failures
            if result:
                return result, failures
            failures.append(f"{label}: Google Trends 返回空数据")
            return None, failures
        return None, failures

    def fetch(self, keyword: str, marketplace: str = "US", timeframe: str = "12m") -> Optional[dict[str, Any]]:
        """按候选代理取数：显式配置 > Windows 系统代理 > 环境变量（全失败返回 None）。

        多候选时**并行探测**（每候选一条守护线程），按候选优先级取第一个成功结果：
        - 高优先级候选成功/失败后立即取用或顺延，不等待更低优先级候选；因此不会出现
          「首个候选 5s 超时 + 第二个候选 502 又等 10s」的串行叠加（2026-12-26 实测 15.9s → ~10.8s）；
        - 全部失败时按候选优先级顺序聚合错误（首个候选的真实错误排在最前，不被后面的 502 覆盖）；
        - 单候选时走同一条 `_probe_candidate` 路径（429 重试一次后放弃，不空等）。
        """
        self.last_error = None
        self.used_proxy = None
        self.attempts = 0
        candidates: list[Optional[str]] = list(proxy_candidates(self.settings) or [None])
        failures: list[str] = []

        if len(candidates) == 1:
            proxy = candidates[0]
            result, errs = self._probe_candidate(proxy, keyword, marketplace, timeframe)
            failures.extend(errs)
            if result:
                self.used_proxy = proxy
                return result
        else:
            slots: list[dict[str, Any]] = [
                {"done": threading.Event(), "result": None, "errors": []} for _ in candidates
            ]

            def _run(idx: int, proxy: Optional[str]) -> None:
                try:
                    res, errs = self._probe_candidate(proxy, keyword, marketplace, timeframe)
                except Exception as exc:  # noqa: BLE001 - 线程内异常不丢，记进该候选原因
                    res, errs = None, [f"{proxy or '直连'}: {type(exc).__name__}: {exc}"]
                slots[idx]["result"] = res
                slots[idx]["errors"] = errs
                slots[idx]["done"].set()

            for idx, proxy in enumerate(candidates):
                threading.Thread(target=_run, args=(idx, proxy), daemon=True,
                                 name=f"trends-probe-{idx}").start()
            # 按优先级逐个等待：高优先级结果未出前不采纳低优先级成功结果
            for idx, slot in enumerate(slots):
                slot["done"].wait()
                failures.extend(slot["errors"])
                if slot["result"]:
                    self.used_proxy = candidates[idx]
                    return slot["result"]
        if failures:
            self.last_error = RuntimeError("Google Trends 失败（按代理候选优先级）：" + "；".join(failures))
        return None

    def fetch_monthly(self, keyword: str, marketplace: str = "US", timeframe: str = "12m") -> Optional[dict]:
        return self.fetch(keyword, marketplace, timeframe)


_SUGGESTION_MID = {"US": "ATVPDKIKX0DER", "UK": "A1F83G8C2ARO7P", "DE": "A1PA6795UKMFR9",
                   "JP": "A1VC38T7YXB528", "CA": "A2EUQ1WTGCTBG2"}


SUGGESTION_CANDIDATE_TIMEOUT_CAP = 4.0  # 并行探测时单个候选的超时上限（秒）：避免某个挂起的出口拖住全部候选


def amazon_suggestions(keyword: str, marketplace: str = "US", timeout: float = 8.0) -> tuple[list[str], str]:
    """Amazon 搜索建议（Autocomplete）接口；不可用时返回空列表 + 原因。

    代理候选（proxy_candidates 优先级顺序 + 兜底直连、不读环境变量）**并行探测**，单候选超时封顶
    SUGGESTION_CANDIDATE_TIMEOUT_CAP：总耗时取决于最慢的候选而不是所有候选之和。取优先级最高的成功候选；
    全部失败时按候选优先级顺序拼接原因。该接口对出口地区敏感：非美国出口时实测返回 HTTP 200 但
    suggestions 为空列表，会如实写进原因，由调用方降级演示数据（失败结果另有短期负缓存，见 tools）。
    """
    mid = _SUGGESTION_MID.get(marketplace, "ATVPDKIKX0DER")
    cand_timeout = min(max(0.5, float(timeout)), SUGGESTION_CANDIDATE_TIMEOUT_CAP)

    def _try(proxy: Optional[str]) -> tuple[list[str], str]:
        label = proxy or "直连"
        try:
            kwargs: dict[str, Any] = dict(timeout=cand_timeout, follow_redirects=True, trust_env=False)
            if proxy:
                kwargs["proxy"] = proxy
            with httpx.Client(**kwargs) as client:
                resp = client.get(
                    "https://completion.amazon.com/api/2017/suggestions",
                    params={"mid": mid, "prefix": keyword, "suggestion-type": "WIDGET", "limit": 11,
                            "site-variant": "desktop", "client-info": "amazon-search-ui", "fb": 1},
                    headers={"User-Agent": random.choice(_USER_AGENTS), "Accept": "application/json",
                             "Accept-Language": "en-US,en;q=0.9"},
                )
            if resp.status_code != 200:
                return [], f"{label}: HTTP {resp.status_code}"
            payload = resp.json()
            values: list[str] = []
            for s in payload.get("suggestions", []):
                val = (s.get("value") or "").strip()
                if val and val.lower() not in [v.lower() for v in values]:
                    values.append(val)
            if values:
                return values, ""
            return [], f"{label}: 接口返回空列表（可能受出口地区限制）"
        except Exception as exc:  # noqa: BLE001
            return [], f"{label}: {type(exc).__name__}: {exc}"

    candidates: list[Optional[str]] = list(proxy_candidates()) + [None]
    if len(candidates) == 1:
        results = [_try(candidates[0])]
    else:
        with ThreadPoolExecutor(max_workers=min(len(candidates), 4)) as pool:
            results = list(pool.map(_try, candidates))  # map 保持候选优先级顺序
    errors = [err for _, err in results if err]
    for values, _ in results:
        if values:
            return values, ""
    return [], "；".join(errors) if errors else "搜索建议不可用"
