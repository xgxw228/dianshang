"""
Amazon 搜索爬虫可视化 Demo（尽量贴近原项目 BaseCrawler 版本）
安装依赖： python -m pip install streamlit httpx beautifulsoup4 pandas
运行方式： streamlit run amazon_crawler_app.py
程序整体执行流程：
    1. 读取配置，确定 HTTP 请求超时时间、最大重试次数和请求间隔。
    2. 创建 DemoBaseCrawler，负责发送 HTTP 请求、处理异常和执行重试。
    3. 创建 AmazonSearchCrawler，负责构造 Amazon 搜索 URL。
    4. 请求 Amazon 搜索结果页面，获取 HTML 文本。
    5. 使用 BeautifulSoup 解析 HTML，提取商品标题、价格、评分等信息。
    6. 将解析结果返回给上层 Streamlit 页面，供后续展示。
设计思路：
    DemoBaseCrawler 负责通用的网络请求功能；
    AmazonSearchCrawler 负责 Amazon 网站特有的业务解析逻辑。
    这种拆分方式可以避免每一种爬虫都重复编写 HTTP 请求代码。
说明：
    - 请求客户端、请求头、超时、重试和随机延迟尽量沿用原项目 BaseCrawler 的行为。
    - 如果项目中存在 utils.config.settings，会读取其中的 crawler_timeout、
      crawler_max_retries 和 crawler_delay；独立运行时使用下方默认值。
    - Amazon 可能返回 403、503 或验证码页；本示例不尝试绕过访问限制。
    - 注意：沿用原项目重试策略后，单击一次可能产生多次 HTTP 请求。
      实际请求次数不会超过 MAX_RETRIES。
"""

# __future__ 中的 annotations 用于延迟处理类型注解。
# 例如 httpx.Client | None 表示这个变量可以是 httpx.Client，也可以是 None。
# 延迟处理类型注解也有助于降低部分类型注解对定义顺序的限制。
from __future__ import annotations

# os：读取 HTTPS_PROXY / HTTP_PROXY，以及配合 winreg 读取 Windows 系统代理。
import os

# random：随机选择 User-Agent，并生成随机请求等待时间。
import random

# re：使用正则表达式清理 HTML 中提取出来的文本。
import re

# time：控制请求之间的等待时间，以及异常发生后的退避等待。
import time

# Any：用于类型注解，表示字典中的某些值可以是不同的数据类型。
from typing import Any

# quote_plus：将搜索关键词转换成适合 URL 查询参数使用的形式。
# 例如，包含空格的关键词会被编码，避免破坏 URL 结构。
from urllib.parse import quote_plus, unquote

# httpx：负责发送 HTTP 请求、接收服务器响应以及处理网络异常。
import httpx

# pandas：用于后续对爬取结果进行表格化处理。
# 当前代码片段尚未使用它，但保留原始导入，不做修改。
import pandas as pd

# streamlit：用于构建可交互的 Python 网页应用。
# session_state 可以保存本次会话中的状态，供不同页面执行阶段共享。
# 可以很快的实现前端，生成html 直接返回，实现比较快速，适合项目的验证
import streamlit as st

# BeautifulSoup：用于解析 HTML 文档，通过 CSS 选择器查找商品信息。
from bs4 import BeautifulSoup

# ============================================================
# 一、站点配置：国家代码与 Amazon 域名的对应关系
# ============================================================
# 不同国家和地区的 Amazon 站点使用不同的域名。
# 例如：
#   美国：amazon.com
#   英国：amazon.co.uk
#   日本：amazon.co.jp
# 后续只需要指定 US、UK、JP 等市场代码，就能选择相应的站点。
# 字典的键是市场代码，值是域名后缀。
MARKETPLACES = {
    "US": "com",  # 美国
    "UK": "co.uk",  # 英国
    "CA": "ca",  # 加拿大
    "DE": "de",  # 德国
    "FR": "fr",  # 法国
    "IT": "it",  # 意大利
    "ES": "es",  # 西班牙
    "JP": "co.jp",  # 日本
    "AU": "com.au",  # 澳大利亚
}
# 各站点默认币种；请求时用 cookie i18n-prefs 锁定，否则 Amazon 会按出口 IP 显示当地币种
# （实测同一 ASIN 经不同节点出现 TWD / SGD，把当地币种数字当 USD 用会全错）。
MARKET_CURRENCY = {
    "US": "USD", "UK": "GBP", "CA": "CAD", "DE": "EUR", "FR": "EUR",
    "IT": "EUR", "ES": "EUR", "JP": "JPY", "AU": "AUD",
}
# 价格文本前缀 → 币种（多字符在前，S$ 先于 $）
_SYMBOL_CURRENCY = [
    ("US$", "USD"), ("CA$", "CAD"), ("CDN$", "CAD"), ("C$", "CAD"), ("AU$", "AUD"), ("A$", "AUD"),
    ("S$", "SGD"), ("HK$", "HKD"), ("NT$", "TWD"), ("MX$", "MXN"), ("R$", "BRL"), ("$", "USD"),
    ("£", "GBP"), ("€", "EUR"), ("￥", "JPY"), ("¥", "JPY"), ("₹", "INR"),
]
_ISO_CURRENCIES = ("USD", "GBP", "EUR", "JPY", "CAD", "AUD", "SGD", "HKD", "TWD", "CNY", "INR", "BRL", "MXN")
_DOLLAR_DEFAULT = {"USD", "CAD", "AUD", "SGD", "HKD", "MXN"}


def _normalize_proxy(server: str) -> str:
    """'127.0.0.1:7897' / 'http=...;https=...' → 'http://...'；空串返回空。"""
    server = (server or "").strip()
    if not server:
        return ""
    if "=" in server:
        parts = dict(item.split("=", 1) for item in server.split(";") if "=" in item)
        server = (parts.get("https") or parts.get("http") or "").strip()
        if not server:
            return ""
    return server if "://" in server else f"http://{server}"


def _detect_proxy() -> tuple[str | None, str]:
    """代理检测：环境变量 HTTPS_PROXY / HTTP_PROXY 优先，其次 Windows 系统代理（浏览器同款）。"""
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        value = _normalize_proxy(os.getenv(name, ""))
        if value:
            return value, f"环境变量 {name}"
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
        ) as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if enabled:
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                value = _normalize_proxy(str(server or ""))
                if value:
                    return value, "Windows 系统代理"
    except Exception:  # noqa: BLE001 - 非 Windows / 无注册表权限都按「没有系统代理」
        pass
    return None, "未检测到代理（直连）"


def _currency_from_price_text(text: str, default: str = "USD") -> str:
    """'SGD 36.44'→SGD、'TWD 824.87'→TWD、'$27.99'→default（美元区站点）。"""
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
            return iso
    return default


def _is_verification_html(html: str) -> bool:
    """HTTP 200 的验证码 / 验证中转页 / 浏览器能力验证页：都不是真实结果页。"""
    lowered = (html or "").lower()
    if any(m in lowered for m in ("captcha", "robot check", "bm-verify", "verifying your browser",
                                  "verifying browser", "verify you are human")):
        return True
    return len(html or "") < 50_000 and "s-search-result" not in lowered


def _product_url_from_card(card, asin: str, base_url: str) -> str:
    """商品详情页链接：优先 /dp/ASIN（含 ssps 链接 url= 解出的 dp），否则用 ASIN 拼规范链接。

    实测页面 h2 下已没有 <a>（h2 只带 aria-label），原写法导致所有商品链接为空。
    """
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
# ============================================================
# 二、读取爬虫配置
# ============================================================
# 优先使用原项目中的配置，保证 Demo 尽可能复用原项目的请求参数。
# 如果独立运行，或者原项目配置无法导入，则使用本文件中的默认值。
try:
    # 尝试导入原项目的 settings 配置对象。
    # 这里假设原项目存在 utils/config.py，并且其中定义了 settings。
    from utils.config import settings as project_settings

    # 单次 HTTP 请求的超时时间，单位为秒。
    # 如果请求在规定时间内没有完成，httpx 可能抛出超时异常。
    DEFAULT_TIMEOUT = float(project_settings.crawler_timeout)
    # 最大请求尝试次数。
    # max(1, ...) 保证配置值至少为 1，避免没有任何请求机会。
    DEFAULT_MAX_RETRIES = max(1, int(project_settings.crawler_max_retries))
    # 请求之间的基础等待时间，单位为秒。
    # max(0.0, ...) 防止配置出负数，导致等待时间不符合预期。
    DEFAULT_DELAY = max(0.0, float(project_settings.crawler_delay))
    # 保存配置来源，方便后续在界面中说明当前使用哪套配置。
    SETTINGS_SOURCE = "已读取 utils.config.settings"
except Exception:
    # 如果配置导入失败，或者配置字段读取、类型转换失败，
    # 就使用独立运行时的默认参数。
    #
    # 注意：这里捕获的是 Exception，因此配置阶段发生的多种普通异常
    # 都会进入默认配置分支。
    project_settings = None
    # 单次请求最多等待 30 秒。
    DEFAULT_TIMEOUT = 30.0
    # 每次搜索最多尝试请求 3 次。
    DEFAULT_MAX_RETRIES = 3
    # 基础请求延迟为 1 秒，实际延迟还会额外增加随机时间。
    DEFAULT_DELAY = 1.0  # 重新尝试的时候需要等待
    # 标记当前未能读取到原项目配置。
    SETTINGS_SOURCE = "独立运行默认配置（未读取到 utils.config.settings）"


# ============================================================
# 三、基础爬虫类：DemoBaseCrawler
# ============================================================
class DemoBaseCrawler:
    """
    基础爬虫类，负责通用 HTTP 请求能力。
    这个类不关心 Amazon 商品标题、价格等业务字段，
    主要负责解决所有爬虫都会遇到的网络请求问题，例如：
    1. 创建和复用 HTTP 客户端。
    2. 设置请求头和超时时间。
    3. 执行请求与重试。
    4. 处理 HTTP 状态码和网络异常。
    5. 记录最近一次请求的状态信息。
    6. 关闭 HTTP 客户端，释放网络资源。
    后续的 AmazonSearchCrawler 继承此类，
    就可以直接使用这些通用请求能力，而不必重新实现一遍。
    """

    # 类属性：统一保存爬虫的默认请求参数。
    # 实例可以通过 self.TIMEOUT 等方式读取这些参数。
    TIMEOUT = DEFAULT_TIMEOUT
    MAX_RETRIES = DEFAULT_MAX_RETRIES
    BASE_DELAY = DEFAULT_DELAY

    def __init__(self) -> None:
        """
        初始化爬虫实例。
        每创建一个爬虫对象，就会有一组独立的请求状态记录。
        HTTP 客户端先设置为 None，等第一次真正发送请求时再创建，
        这种方式叫作延迟初始化。
        """
        # HTTP 客户端尚未创建。
        # httpx.Client 可以复用连接，避免每次请求都重新建立客户端。
        self._client: httpx.Client | None = None
        # 按环境变量 / Windows 系统代理自动选择代理，不再只认环境变量
        self.PROXY, self.PROXY_SOURCE = _detect_proxy()
        # 最近一次 HTTP 响应的状态码，例如 200、403、404、503。
        # 如果请求尚未获得响应，或者发生了网络异常，则可能为 None
        # 或保留上一次已经记录的值。
        self.last_status: int | None = None
        # 最近一次 HTTP 响应正文的字节数。
        # 这里统计的是 response.content 的长度，而不是字符数量。
        self.last_response_bytes = 0
        # 最近一次 HTTP 响应最终对应的 URL。
        # 如果发生了重定向，这里通常记录重定向后的地址。
        self.last_final_url = ""
        # 最近一次记录的错误信息。
        # 例如 HTTP 403、超时异常或者验证码页面提示。
        self.last_error = ""
        # 当前一次 request_text 调用中，实际发起 HTTP 请求的次数。
        # 它不是整个爬虫生命周期的累计请求次数。
        self.request_attempts = 0

    def _get_client(self) -> httpx.Client:
        """
        获取 HTTP 客户端。
        核心思想：客户端只在第一次需要时创建，之后重复使用。
        好处：
            - 可以复用 HTTP 连接。
            - 统一管理超时、请求头和重定向行为。
            - 避免每次请求都重复创建客户端。
        """
        # 如果客户端不存在，就创建一个新的客户端。
        if self._client is None:
            self._client = httpx.Client(
                # 设置请求超时。
                # 这里使用类属性 TIMEOUT，其值来自项目配置或默认配置。
                timeout=self.TIMEOUT,
                # 自动跟随 HTTP 重定向。
                # 例如服务器返回 301 或 302 时，客户端会继续访问目标地址。
                follow_redirects=True,
                # 使用统一的默认请求头。
                headers=self._default_headers(),
                # 检测到代理就显式使用（不读环境变量）；没有代理才交给 httpx 读环境变量
                proxy=self.PROXY,
                trust_env=self.PROXY is None,
            )
        # 如果客户端已经创建，就直接返回现有对象。
        return self._client

    def _default_headers(self) -> dict[str, str]:
        """
        构造 HTTP 请求头。
        请求头用于向服务器说明客户端的请求信息，
        例如客户端标识、期望的响应内容类型以及语言偏好等。
        注意：
            User-Agent 的随机选择只是普通的请求头设置示例，
            不保证服务器会接受请求，也不能保证请求成功。
        """
        return {
            # User-Agent：描述发起请求的客户端。
            # 当前代码会从预设列表中随机选择一个字符串。
            "User-Agent": self._random_ua(),
            # Accept：声明客户端可以接收的响应内容类型。
            "Accept": "text/html,application/json,*/*",
            # Accept-Language：声明优先接受的语言。
            # 这里优先选择美式英语。
            "Accept-Language": "en-US,en;q=0.9",
            # Accept-Encoding：声明客户端愿意接收的压缩格式。
            # gzip 和 deflate 可以减少部分响应内容的传输体积。
            # httpx 会根据其支持的解码机制处理相应响应。
            "Accept-Encoding": "gzip, deflate",
        }

    def _random_ua(self) -> str:
        """
        从预先定义的 User-Agent 列表中随机选择一个值。
        User-Agent 是 HTTP 请求头中的一个字段。
        服务器可以利用它了解客户端所声明的浏览器和操作系统信息。
        这里仅展示如何构造请求头，不代表随机 User-Agent
        就能解决网站的访问限制或验证码问题。
        """
        # 预先准备几个示例 User-Agent 字符串。
        uas = [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        ]
        # random.choice 从列表中随机返回一个元素。
        return random.choice(uas)

    def _delay(self) -> None:
        """
        执行基础随机延迟。
        实际等待时间为：
            BASE_DELAY + [0, 1.0) 秒之间的随机值。
        例如 BASE_DELAY 为 1 秒时，每次调用会等待约 1～2 秒。
        这个延迟用于控制请求节奏，但不代表请求一定符合目标网站的规则。
        """
        time.sleep(self.BASE_DELAY + random.uniform(0, 1.0))

    def request_text(self, url: str) -> str | None:
        """
        请求指定 URL，并在成功时返回响应 HTML 文本。
        参数： url：需要访问的完整 URL。
        返回：
            str：HTTP 状态码为 200 时返回的响应文本。
            None：请求失败，或者遇到本方法定义的停止条件时返回 None。
        核心流程：
            1. 获取可复用的 HTTP 客户端。
            2. 清空本次调用的错误信息和请求次数。
            3. 在 MAX_RETRIES 限制内循环请求。
            4. 如果得到 200，直接返回响应文本。
            5. 如果得到 403 或 404，立即停止重试。
            6. 其他非 200 状态码会记录错误，并在延迟后继续尝试。
            7. 网络异常会先执行指数退避；如果还有机会，再执行基础随机延迟。
            8. 达到最大尝试次数后返回 None。
        注意：
            MAX_RETRIES 在这份代码中表示最多尝试次数，
            而不是“首次请求之外额外重试的次数”。
        """
        # 获取 HTTP 客户端。
        # 如果这是第一次请求，会在 _get_client() 中创建客户端。
        client = self._get_client()
        # 清空上一次调用遗留的错误信息。
        self.last_error = ""
        # 本次调用的请求次数从 0 开始统计。
        self.request_attempts = 0
        # range(MAX_RETRIES) 会依次生成 0 到 MAX_RETRIES - 1。
        # 每一轮最多发起一次 HTTP 请求。
        for attempt in range(self.MAX_RETRIES):
            try:
                # 每真正发起一次 HTTP 请求，就将计数加 1。
                self.request_attempts += 1
                # 向目标 URL 发送 GET 请求。
                # 客户端会使用初始化时配置好的超时、请求头和重定向设置。
                response = client.get(url)  # 发送请求爬取数据
                # 保存服务器返回的 HTTP 状态码。
                self.last_status = response.status_code
                # 保存响应正文的字节长度。
                # response.content 是字节数据，适合用 len() 统计字节数。
                self.last_response_bytes = len(response.content)
                # 保存最终响应 URL。
                # 当请求发生重定向时，最终 URL 可能与最初请求的 URL 不同。
                self.last_final_url = str(response.url)
                # HTTP 200 表示服务器成功返回了请求对应的内容。
                # 注意，200 只表示 HTTP 请求成功，不代表内容一定是商品结果页。
                if response.status_code == 200:
                    return response.text
                # 对非 200 响应，提取一小段正文作为错误诊断信息。
                # response.text[:12000]：
                #     最多先取前 12000 个字符，避免解析整个响应正文。
                # BeautifulSoup(..., "html.parser")：
                #     将 HTML 转换为可查询的文档结构。
                # get_text(" ", strip=True)：
                #     提取页面文本，用空格分隔相邻文本，并去除首尾空白。
                body_hint = BeautifulSoup(
                    response.text[:12000], "html.parser"
                ).get_text(" ", strip=True)
                # 正则表达式 r"\s+" 匹配一个或多个空白字符。
                # 将连续空格、换行和制表符统一压缩为一个普通空格。
                # 最后只保留 220 个字符，控制错误信息的长度。
                body_hint = re.sub(r"\s+", " ", body_hint)[:220]
                # 组合 HTTP 状态码、原因短语和可选的响应正文摘要。
                # 例如可能得到：
                # HTTP 503: Service Unavailable；响应摘要：...
                self.last_error = (
                    f"HTTP {response.status_code}: {response.reason_phrase}"
                    + (f"；响应摘要：{body_hint}" if body_hint else "")
                )
                # 403 通常表示服务器拒绝请求。
                # 404 表示服务器未找到请求的资源。
                # 本示例对这两个状态码直接停止，不再重试。
                if response.status_code in (403, 404):
                    return None
                # 其他非 200 状态码不会在这里直接返回。
                # 程序会继续执行本轮末尾的 _delay()，
                # 然后进入下一轮请求（如果还有剩余尝试次数）。
            except (httpx.TimeoutException, httpx.RequestError) as exc:
                # TimeoutException 表示请求超时。
                # RequestError 表示 HTTP 请求过程中发生的其他请求异常。
                # 这里保存异常类型和异常内容，便于后续在界面上展示。
                self.last_error = f"{type(exc).__name__}: {exc}"
                # 如果当前已经是最后一次尝试，就不再等待和重试。
                if attempt == self.MAX_RETRIES - 1:
                    return None
                # 指数退避：随着失败次数增加，等待时间逐步增加。
                # attempt = 0 时等待 1 秒；
                # attempt = 1 时等待 2 秒；
                # attempt = 2 时等待 4 秒。
                # 这段等待只针对捕获到的网络异常执行。
                time.sleep(2**attempt)
            # 对非 200 状态码，以及仍有后续尝试机会的网络异常，
            # 在进入下一轮前执行基础随机延迟。
            # 因此，网络异常时可能先等待指数退避时间，
            # 再等待一次基础随机延迟。
            #
            # 如果非 200 状态码是最后一次尝试，循环体仍会执行这里的延迟，
            # 随后循环结束并返回 None。
            self._delay()
        # 所有尝试均未返回成功结果时，返回 None。
        return None

    def close(self) -> None:
        """
        关闭 HTTP 客户端并释放相关网络资源。
        httpx.Client 可能持有连接池等资源。
        不再需要客户端时，应该调用 close() 进行清理。
        将 self._client 重置为 None 后，如果对象后续再次请求，
        _get_client() 可以重新创建客户端。
        """
        # 只有已经创建过客户端时，才需要关闭它。
        if self._client is not None:
            self._client.close()
            # 清空引用，标记客户端已经关闭且当前不存在可复用客户端。
            self._client = None


# ============================================================
# 四、Amazon 搜索爬虫：AmazonSearchCrawler
# ============================================================
class AmazonSearchCrawler(DemoBaseCrawler):
    """
    Amazon 搜索结果解析类。
    继承 DemoBaseCrawler 后，本类可以直接使用：
        self.request_text()
        self.last_status
        self.last_error
        self.request_attempts
        self.close()
    因此，本类只需要关注 Amazon 特有的逻辑：
        1. 根据关键词生成搜索 URL。
        2. 获取搜索结果页面。
        3. 判断页面是否疑似验证码页。
        4. 从 HTML 中提取商品卡片。
        5. 将商品整理成统一的字典结构。
    这种继承方式将“怎么请求网页”和“怎么解析商品”分开，
    使基础请求代码可以被其他爬虫复用。
    """

    def _parse_search_html(self, html: str, marketplace: str) -> list[dict[str, Any]]:
        """
        解析 Amazon 搜索结果 HTML。
        参数：
            html：服务器返回的 HTML 文本。
            marketplace：市场代码，例如 US、UK、JP。
        返回：
            一个列表，列表中的每个元素都是一个商品字典。
        预期商品字典包含：
            ASIN、商品标题、商品图片、价格、评分、评论数、商品链接。
        关键技术：
            - BeautifulSoup：将 HTML 转换为可查询的结构。
            - CSS 选择器：定位商品卡片和卡片内部的具体字段。
            - set：去重，避免同一个 ASIN 被重复添加。
            - 字典：将一件商品的多个字段组织到一起。
        注意：
            Amazon 的页面结构可能变化，部分字段也可能缺失。
            解析结果取决于实际返回的 HTML 结构。
        """
        # 将 HTML 文本解析成 BeautifulSoup 文档对象。
        # 后续可以通过 select()、select_one() 查询 HTML 节点。
        soup = BeautifulSoup(html, "html.parser")
        # 查找可能代表商品结果的 HTML 元素。
        #
        # div[data-component-type="s-search-result"]：
        #     查找 data-component-type 属性等于 s-search-result 的 div。
        #
        # div.s-result-item[data-asin]：
        #     查找 class 包含 s-result-item 且具有 data-asin 属性的 div。
        #
        # 逗号表示两个 CSS 选择器的并集。
        # select() 返回所有匹配的节点组成的列表。
        cards = soup.select(
            'div[data-component-type="s-search-result"], div.s-result-item[data-asin]'
        )
        # results 用于保存解析成功的商品。
        # 每个元素都是一个字典。
        results: list[dict[str, Any]] = []
        # seen 用于记录已经处理过的 ASIN。
        # set 的特点是成员唯一，适合快速判断某个值是否出现过。
        seen: set[str] = set()
        # 根据市场代码取得 Amazon 域名后缀。
        # 如果没有找到对应市场，就默认使用美国站的 com。
        domain = MARKETPLACES.get(marketplace, "com")
        # 拼接站点基础地址。
        # 后续商品链接如果是以 / 开头的相对路径，
        # 就可以与这个基础地址拼接成完整 URL。
        base_url = f"https://www.amazon.{domain}"
        # 逐个遍历页面中找到的商品卡片。
        for card in cards:
            # data-asin 是商品卡片上用于标识商品的属性。
            # get() 在属性不存在时返回 None；or "" 将其转换为空字符串。
            # strip() 清理 ASIN 两端的空白字符。
            asin = (card.get("data-asin") or "").strip()
            # 如果没有 ASIN，就无法使用当前逻辑可靠地识别商品。
            # 如果 ASIN 已经处理过，也跳过当前卡片。
            if not asin or asin in seen:
                continue
            # 将 ASIN 加入去重集合。
            # 后续再遇到同一个 ASIN 时，就会被上面的判断跳过。
            seen.add(asin)
            # ----------------------------
            # 1. 提取商品标题节点
            # ----------------------------
            # 优先查找 h2 下的 a 标签中的 span；如果没有找到，再尝试查找 h2 下的 span。
            # 注意：实测搜索结果卡片 h2 下已没有 <a>（h2 只带 aria-label），
            # 商品链接改由下方 _product_url_from_card() 从 a[href*="/dp/"] 提取。
            title_node = card.select_one("h2 a span") or card.select_one("h2 span")
            # 如果标题节点存在，就提取其文本。
            # get_text(" ", strip=True) 会清理多余空白并合并文本。
            # 如果节点不存在，则标题设为空字符串。
            title = title_node.get_text(" ", strip=True) if title_node else ""
            # ----------------------------
            # 2. 提取商品价格与币种
            # ----------------------------
            # 优先读 .a-offscreen：它带完整币种前缀，如 "$27.99" / "SGD 36.44"。
            # 原写法用 whole + "." + fraction 拼接：whole 文本自带尾部 "."（如 "824."），
            # 会拼出 "TWD824..87" 这种双点价格；且不读币种，把页面按出口 IP 显示当地币种
            # 的数字（实测 TWD / SGD）一律当 USD。
            default_currency = MARKET_CURRENCY.get(marketplace, "USD")
            currency = default_currency
            offscreen = card.select_one(".a-price .a-offscreen")
            price = offscreen.get_text(" ", strip=True) if offscreen else ""
            if price:
                currency = _currency_from_price_text(price, default_currency)
            else:
                price_whole = card.select_one(".a-price .a-price-whole")
                price_fraction = card.select_one(".a-price .a-price-fraction")
                price_symbol = card.select_one(".a-price .a-price-symbol")
                price = ""
                if price_whole:
                    # 去掉千位分隔符逗号和尾部多余的 "."（"824." → "824"）
                    price = price_whole.get_text(strip=True).replace(",", "").rstrip(".")
                    if price_fraction:
                        price += "." + price_fraction.get_text(strip=True)
                    if price_symbol:
                        symbol_text = price_symbol.get_text(strip=True)
                        price = symbol_text + price
                        currency = _currency_from_price_text(symbol_text, default_currency)
            # ----------------------------
            # 3. 提取商品主图地址
            # ----------------------------
            # 通过 class 为 s-image 的 img 节点查找商品图片。
            image_node = card.select_one("img.s-image")
            # 默认图片地址为空字符串。
            image_url = ""
            if image_node:
                # 优先读取 src，其次读取 data-src，
                # 最后尝试读取 data-a-dynamic-image。
                #
                # 这里使用 or 连接，表示依次选取第一个非空值。
                image_url = (
                    image_node.get("src")
                    or image_node.get("data-src")
                    or image_node.get("data-a-dynamic-image")
                    or ""
                )
                # data-a-dynamic-image 在部分页面中可能保存的是 JSON 字符串，
                # 内容描述多个图片尺寸及其相关信息，而不是一个单独的图片 URL。
                #
                # 如果拿到的是以 { 开头的字符串，就将图片地址清空，
                # 避免把整段 JSON 当成图片链接使用。
                #
                # 注意：此处仅做简单判断，没有解析该 JSON，
                # 因此即使存在有效图片，也可能在这里留空。
                if image_url.startswith("{"):
                    image_url = ""
            # ----------------------------
            # 4. 提取评分
            # ----------------------------
            # 查找 class 包含 a-icon-alt 的 span。
            # Amazon 页面中，这类节点有时包含可读的评分描述，
            # 例如 "4.5 out of 5 stars"。
            rating_node = card.select_one("span.a-icon-alt")
            # 如果节点存在，就提取评分文本；否则保留空字符串。
            rating = rating_node.get_text(" ", strip=True) if rating_node else ""
            # ----------------------------
            # 5. 提取评论数相关文本
            # ----------------------------
            # 可见文本是 "(5.3K)" 这类缩写，a[aria-label] 里有完整的 "1,207 ratings"，
            # 优先读 aria-label，避免只拿到缩写的近似值。
            review_aria = card.select_one('[aria-label*="ratings"], [aria-label*="reviews"]')
            reviews = str(review_aria.get("aria-label") or "") if review_aria is not None else ""
            if not reviews:
                review_node = card.select_one(
                    'a[href*="#customerReviews"] span, span[aria-label*="ratings"], a[aria-label*="ratings"]'
                )
                reviews = review_node.get_text(" ", strip=True) if review_node else ""
            # ----------------------------
            # 6. 提取商品详情页链接
            # ----------------------------
            # 原写法只找 h2 a，实测恒为空；改为从卡片内的 /dp/ 链接提取，找不到再用 ASIN 拼规范链接
            href = _product_url_from_card(card, asin, base_url)
            # ----------------------------
            # 7. 检查标题并组织商品数据
            # ----------------------------
            # 如果标题为空，就跳过该商品卡片。
            # 这样可以避免把无法识别的卡片添加到结果列表中。
            if not title:
                continue
            results.append(
                {
                    "ASIN": asin,
                    "商品标题": title,
                    "商品图片": image_url,
                    "价格": price,
                    "币种": currency,
                    "评分": rating,
                    "评论数": reviews,
                    "商品链接": href,
                }
            )
        # 返回所有解析成功且通过标题检查的商品。
        return results

    def search(
        self, keyword: str, marketplace: str = "US", limit: int = 10
    ) -> list[dict[str, Any]]:
        """
        执行一次 Amazon 商品搜索。
        参数：
            keyword：搜索关键词。
            marketplace：站点代码，默认 US。
            limit：最多返回多少条商品记录，默认 10 条。
        返回：
            商品字典组成的列表；如果请求失败或疑似遇到验证码，
            则返回空列表。
        主要步骤：
            1. 确定 Amazon 域名。
            2. 对搜索关键词进行 URL 编码。
            3. 构造搜索 URL 并保存到 Streamlit 会话状态。
            4. 调用父类 request_text() 获取页面 HTML。
            5. 如果没有得到 HTML，则返回空列表。
            6. 检查 HTML 是否疑似验证码页。
            7. 调用 _parse_search_html() 解析商品。
            8. 使用切片限制最终返回的商品数量。
        """
        # 根据市场代码选择域名。
        # 如果传入的代码不在 MARKETPLACES 中，则默认使用美国站。
        domain = MARKETPLACES.get(marketplace, "com")
        # quote_plus() 对搜索关键词进行 URL 查询参数编码。
        # 例如：   wireless mouse
        # 经过编码后，空格会被转换成 +。
        # 将关键词放在 k 参数中，构造 Amazon 搜索结果 URL。
        url = f"https://www.amazon.{domain}/s?k={quote_plus(keyword)}&ref=nb_sb_noss"
        # 将本次搜索 URL 保存到 Streamlit 的会话状态中。
        # session_state 允许后续界面代码在同一会话中读取这个地址。
        st.session_state["last_search_url"] = url
        # 用 cookie i18n-prefs 锁定本站币种（US=USD / UK=GBP / JP=JPY…），
        # 否则 Amazon 按出口 IP 显示当地币种（实测同一 ASIN 出现 TWD / SGD）。
        client = self._get_client()
        client.cookies.set("i18n-prefs", MARKET_CURRENCY.get(marketplace, "USD"))
        # HTTP 200 也可能是 bm-verify 验证中转页（约 2KB，带 meta refresh 5 秒跳转）。
        # 按失败重试：若页面给出中转地址就跟进一次（与主项目 module1 的 AmazonCrawler 相同策略）。
        html = ""
        followed_refresh = False
        for round_no in range(self.MAX_RETRIES):
            html = self.request_text(url)
            if not html:
                return []
            if "captcha" in html.lower() or "robot check" in html.lower():
                self.last_error = "页面疑似验证码/Robot Check，未尝试绕过。"
                return []
            if not _is_verification_html(html):
                break
            self.last_error = "HTTP 200 但页面是验证码 / 验证中转页（无商品卡片），已按失败重试。"
            refresh = re.search(r"URL='([^']+)'", html) or re.search(r'url=([^"\'>\s]+)', html, re.I)
            if refresh and not followed_refresh:
                nxt = refresh.group(1).replace("&amp;", "&")
                url = nxt if nxt.startswith("http") else f"https://www.amazon.{domain}" + nxt
                followed_refresh = True
                time.sleep(2.0)  # 中转页自带 meta refresh 5 秒，这里短等
            if round_no == self.MAX_RETRIES - 1:
                return []
            self._delay()
        self.last_error = ""  # 重试后拿到正常结果页：清掉上一轮的验证页提示
        # 将 HTML 交给解析函数，提取商品字段；最后通过切片 [:limit] 仅保留前 limit 条结果。
        parsed = self._parse_search_html(html, marketplace)
        if not parsed:
            self.last_error = "页面已返回但未解析到商品卡片（结构变化或非结果页）。"
        return parsed[:limit]


# ============================================================
# 五、Streamlit 会话状态初始化
# ============================================================
def init_state() -> None:
    """
    初始化 Streamlit 的会话状态。
    Streamlit 在用户与网页交互时，可能重新执行整个 Python 脚本。
    如果需要在多次执行之间保留部分数据，可以使用 st.session_state。
    本函数的主要作用是为后续界面提供统一的初始值，
    避免后续代码首次访问某个键时发生 KeyError。
    使用方式：
        如果某个状态键还不存在，就写入默认值；
        如果已经存在，就保留原值，不覆盖之前的搜索结果。
    需要注意：
        本函数只负责初始化状态，并不负责执行搜索、
        发送 HTTP 请求或展示界面。
    """
    # 定义需要初始化的状态键及其默认值。
    defaults = {
        # 最近一次请求的 HTTP 状态码。
        # None 表示目前还没有可记录的状态码。
        "last_http_status": None,
        # 最近一次请求或解析过程中记录的错误信息。
        "last_request_error": "",
        # 最近一次搜索所使用的 URL。
        "last_search_url": "",
        # 最近一次搜索得到的商品列表。
        "last_results": [],
        # 最近一次使用的搜索关键词。
        "last_keyword": "",
        # 最近一次搜索花费的时间。
        # 初始为 None，表示尚未记录耗时。
        "last_duration": None,
        # 最近一次执行时间的字符串表示。
        "last_run_time": "",
        # 最近一次响应正文的字节数。
        "last_response_bytes": 0,
        # 最近一次响应最终对应的 URL。
        "last_final_url": "",
        # 最近一次搜索过程中的 HTTP 请求尝试次数。
        "last_attempts": 0,
    }
    # 遍历默认状态字典。
    # key 是状态名称，value 是需要写入的默认值。
    for key, value in defaults.items():
        # 只有当该键尚不存在时，才进行初始化。
        #
        # 不能无条件赋值的原因：
        # Streamlit 重新执行脚本时，如果每次都将这些键重置，
        # 用户之前的搜索结果和状态信息就可能被清空。
        if key not in st.session_state:
            st.session_state[key] = value


def main() -> None:
    st.set_page_config(page_title="Amazon 搜索爬虫 Demo", page_icon="🛍️", layout="wide")
    init_state()
    st.title("🛍️ Amazon 搜索爬虫")
    st.caption(
        "尽量沿用原项目 BaseCrawler 的请求配置、请求头和重试策略，并提取商品主图"
    )
    st.info(
        "Amazon 可能返回验证码、403 或 503。此示例不会绕过访问限制。"
        "返回 0 条商品不一定代表没有商品。"
    )
    with st.sidebar:
        st.header("采集配置")
        _proxy, _proxy_source = _detect_proxy()
        st.caption(f"网络代理：{_proxy_source}" + (f"（{_proxy}）" if _proxy else ""))
        keyword = st.text_input(
            # "搜索关键词", value="microduck", placeholder="例如：wireless headphones"
            "搜索关键词",
            value="wireless headphones",
            placeholder="例如：wireless headphones",
        )
        marketplace = st.selectbox(
            "站点",
            options=list(MARKETPLACES.keys()),
            format_func=lambda x: {
                "US": "美国 Amazon.com",
                "UK": "英国 Amazon.co.uk",
                "CA": "加拿大 Amazon.ca",
                "DE": "德国 Amazon.de",
                "FR": "法国 Amazon.fr",
                "IT": "意大利 Amazon.it",
                "ES": "西班牙 Amazon.es",
                "JP": "日本 Amazon.co.jp",
                "AU": "澳大利亚 Amazon.com.au",
            }[x],
        )
        limit = st.slider("最多展示商品数", min_value=1, max_value=50, value=10)
        run_button = st.button("🚀 开始爬取", type="primary", use_container_width=True)
        st.caption(f"配置来源：{SETTINGS_SOURCE}")
        st.caption(
            f"超时 {DEFAULT_TIMEOUT:g} 秒；最多尝试 {DEFAULT_MAX_RETRIES} 次；"
            f"基础延迟 {DEFAULT_DELAY:g} 秒。"
        )
        st.caption(
            "与原项目一致：503 等非 200 状态码可能触发有限重试；403/404 直接停止。"
        )
    left, right = st.columns([1.3, 1])
    with left:
        st.subheader("执行流程")
        st.markdown("""
            1. **构造 URL**：将关键词编码后拼入 Amazon 搜索地址
            2. **发送请求**：使用复用的 `httpx.Client`
            3. **处理响应**：按原项目策略识别状态码、异常与重试
            4. **解析商品**：使用 BeautifulSoup 提取商品字段
            5. **展示结果**：表格查看并导出 CSV
            """)
    with right:
        st.subheader("最近一次运行")
        status = st.session_state["last_http_status"]
        st.metric(
            "最后一次 HTTP 状态码", str(status) if status is not None else "尚未请求"
        )
        st.metric("解析商品数", len(st.session_state["last_results"]))
        st.metric("本次 HTTP 尝试次数", st.session_state["last_attempts"])
        if st.session_state["last_response_bytes"]:
            st.metric(
                "最后响应大小", f'{st.session_state["last_response_bytes"]:,} 字节'
            )
        if st.session_state["last_duration"] is not None:
            st.metric("本次总耗时", f'{st.session_state["last_duration"]:.2f} 秒')
    if run_button:
        if not keyword.strip():
            st.warning("请先输入搜索关键词。")
        else:
            for key, value in {
                "last_http_status": None,
                "last_request_error": "",
                "last_search_url": "",
                "last_response_bytes": 0,
                "last_final_url": "",
                "last_results": [],
                "last_attempts": 0,
            }.items():
                st.session_state[key] = value
            st.session_state["last_keyword"] = keyword.strip()
            crawler = AmazonSearchCrawler()
            started = time.perf_counter()
            with st.status("正在执行爬虫……", expanded=True) as status_box:
                domain = MARKETPLACES.get(marketplace, "com")
                url = f"https://www.amazon.{domain}/s?k={quote_plus(keyword.strip())}&ref=nb_sb_noss"
                st.write("① 正在构造搜索 URL")
                st.code(url, language="text")
                st.write("② 按原项目 BaseCrawler 的策略发送请求")
                st.write("③ 检查响应并解析商品信息")
                try:
                    results = crawler.search(keyword.strip(), marketplace, limit)
                    st.session_state["last_results"] = results
                    if results:
                        status_box.update(
                            label="爬取完成", state="complete", expanded=False
                        )
                    else:
                        status_box.update(
                            label="请求结束，但没有解析到商品",
                            state="error",
                            expanded=True,
                        )
                except Exception as exc:
                    crawler.last_error = f"{type(exc).__name__}: {exc}"
                    status_box.update(
                        label="爬取过程中出现异常", state="error", expanded=True
                    )
                finally:
                    st.session_state["last_http_status"] = crawler.last_status
                    st.session_state["last_request_error"] = crawler.last_error
                    st.session_state["last_response_bytes"] = (
                        crawler.last_response_bytes
                    )
                    st.session_state["last_final_url"] = crawler.last_final_url
                    st.session_state["last_attempts"] = crawler.request_attempts
                    st.session_state["last_duration"] = time.perf_counter() - started
                    st.session_state["last_run_time"] = time.strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                    crawler.close()
    st.divider()
    st.subheader("商品数据")
    results = st.session_state["last_results"]
    if results:
        st.success(
            f'关键词「{st.session_state["last_keyword"]}」共解析到 {len(results)} 条商品。'
        )
        df = pd.DataFrame(results)
        st.dataframe(
            df,
            use_container_width=True,
            hide_index=True,
            column_config={
                "商品链接": st.column_config.LinkColumn("商品链接"),
                "商品图片": st.column_config.ImageColumn(
                    "商品图片", help="Amazon 搜索结果页中的商品主图"
                ),
            },
        )
        st.download_button(
            "⬇️ 下载 CSV",
            data=df.to_csv(index=False).encode("utf-8-sig"),
            file_name="amazon_search_results.csv",
            mime="text/csv",
        )
        with st.expander("查看原始解析结果（JSON）"):
            st.json(results)
    else:
        st.write("暂无商品数据。")
        error = st.session_state["last_request_error"]
        if error:
            st.error(f"请求/解析提示：{error}")
        status = st.session_state["last_http_status"]
        if status is not None:
            st.write(f"最后一次 HTTP 状态码：`{status}`")
        st.write(f"本次 HTTP 尝试次数：`{st.session_state['last_attempts']}`")
        final_url = st.session_state["last_final_url"]
        if final_url and final_url != st.session_state["last_search_url"]:
            st.write("服务器最终响应地址：")
            st.code(final_url, language="text")
        url = st.session_state["last_search_url"]
        if url:
            st.write("本次请求 URL：")
            st.code(url, language="text")
    if st.session_state["last_run_time"]:
        st.caption(f'最近运行时间：{st.session_state["last_run_time"]}')


if __name__ == "__main__":
    main()
