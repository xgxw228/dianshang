"""模块一 选品调研 —— 工具层（FR-004 ~ FR-012、FR-016）。

统一约定：
- 每个公开方法返回统一信封（见 common.envelope），带 source / confidence / updated_at / is_demo；
- 每个工具先尝试真实抓取（online=True），失败或结果不足时自动回退到内置演示数据，并标记 is_demo=True、置信度 Low；
- 所有工具结果进 TTL 缓存（FR-016），命中时 cached=True 且不重复请求网络。
"""
from __future__ import annotations

import hashlib
import math
import re
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Optional
from urllib.parse import quote_plus

from core.settings import Settings, get_settings
from module1_research import demo_data
from module1_research.brand_cache import make_brand_cache
from module1_research.cache import TTLCache
from module1_research.common import (
    CONF_HIGH,
    CONF_LOW,
    CONF_MEDIUM,
    MARKETPLACES,
    TREND_LOW_SAMPLE_NONZERO_RATIO,
    clamp,
    envelope,
    now_iso,
)
from module1_research.crawlers import (
    AmazonCrawler,
    GoogleTrendsProvider,
    amazon_suggestions,
    trend_sample_stats,
)
from module1_research.profit import DEFAULT_TAX_RATE, compute_profit
from module1_research.result_cache import ResultCache, make_result_cache
from module1_research.scoring import compute_overall, listing_quality_score

DIRECTION_LABELS = {"up": "上升", "stable": "稳定", "down": "下行"}
NEW_PRODUCT_REVIEW_THRESHOLD = 100  # 评论数 < 100 视为新品（演示口径）
DEFAULT_COST_USD = 6.5  # 未录入真实采购成本时的默认成本估算（USD）；可在结果页按真实成本重算
SUPPLIER_CLUE_LIMIT = 6  # 供应商寻源默认查看前 N 个商品详情页（品牌 / 店铺线索）

ACCESSORY_FLAG = "疑似配件"
VARIANT_FLAG = "同款变体"
_ACCESSORY_RE = re.compile(
    r"\b(replacement|refill|refills|spare|accessor(?:y|ies)|parts?|cartridge|cartridges)\b", re.I)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9\u4e00-\u9fff]+")


def _norm_comp_title(title: Any) -> str:
    return _NON_ALNUM_RE.sub(" ", str(title or "").lower()).strip()


def annotate_competitor_flags(comps: list[dict[str, Any]]) -> dict[str, int]:
    """给竞品标「疑似配件 / 同款变体」——只加 flags 字段，不删除、不改变任何统计口径。

    - 疑似配件：标题含 replacement / refill / spare / accessory / parts / cartridge 等强信号词
      （单独的 filter 不标，避免把「饮水机带滤芯」主机误判为配件）；
    - 同款变体：同品牌（未知品牌不参与）+ 归一化标题相同 + 同价 + 同评分，至少 2 条。
    """
    for c in comps:
        c["flags"] = []
    for c in comps:
        if _ACCESSORY_RE.search(str(c.get("title") or "")):
            c["flags"].append(ACCESSORY_FLAG)
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for c in comps:
        brand = str(c.get("brand") or "").strip().lower()
        if not brand or brand in ("未知品牌", "unknown", "unknown brand"):
            continue
        norm = _norm_comp_title(c.get("title"))
        if not norm:
            continue
        key = (brand, norm, c.get("price"), c.get("rating"))
        groups.setdefault(key, []).append(c)
    for group in groups.values():
        if len(group) > 1:
            for c in group:
                if VARIANT_FLAG not in c["flags"]:
                    c["flags"].append(VARIANT_FLAG)
    return {
        "accessory_count": sum(1 for c in comps if ACCESSORY_FLAG in c["flags"]),
        "duplicate_variant_count": sum(1 for c in comps if VARIANT_FLAG in c["flags"]),
    }


def competitor_flag_note(summary: dict[str, int]) -> str:
    a = int(summary.get("accessory_count") or 0)
    d = int(summary.get("duplicate_variant_count") or 0)
    if not a and not d:
        return "标注：未发现疑似配件或同款变体重复。"
    parts = []
    if a:
        parts.append(f"疑似配件 {a} 条")
    if d:
        parts.append(f"同款变体 {d} 条（重复 listing）")
    return f"标注：{'、'.join(parts)}（仅标注，不删除、不改变竞品数量/价格区间/均价等统计）。"
DEMO_CACHE_TTL_SECONDS = 60.0  # 抓取失败回落演示数据的缓存时长（内存）：短线，让下次能立刻重试真抓
DEMO_DISK_TTL_SECONDS = 600.0  # 演示兜底结果落盘时长（跨进程 10 分钟）：避免重启后反复卡在同一失败源（如评论页 27s 超时）
BRAND_FETCH_WORKERS = 6  # 详情页补品牌并发数（实测 24 个商品 4 线程 20.6s → 6 线程 16.0s，24/24 成功、未触发验证页）
SUGGESTION_NEGATIVE_TTL_SECONDS = 600.0  # 搜索建议失败后的短期负缓存（秒）：出口受限时每次空等，10 分钟内同词不重试
REVIEW_NEGATIVE_TTL_SECONDS = 600.0  # 评论页抓取失败后的短期负缓存（秒）：多半是验证页拦截，10 分钟内同 ASIN 不重等
BRAND_NEGATIVE_TTL_SECONDS = 600.0  # 详情页品牌抓取失败后的短期负缓存（秒）：失败 ASIN 10 分钟内不重复等
_SUGGESTION_NEG_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_SUGGESTION_NEG_LOCK = threading.Lock()
_REVIEW_NEG_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_REVIEW_NEG_LOCK = threading.Lock()
_BRAND_NEG_CACHE: dict[tuple[str, str], tuple[float, str]] = {}
_BRAND_NEG_LOCK = threading.Lock()


def clear_brand_negative_cache() -> int:
    """清空详情页品牌抓取的失败负缓存（测试 / 手动刷新用）；返回清掉的条数。"""
    with _BRAND_NEG_LOCK:
        n = len(_BRAND_NEG_CACHE)
        _BRAND_NEG_CACHE.clear()
    return n


def clear_review_negative_cache() -> int:
    """清空评论抓取的失败负缓存（测试 / 手动刷新用）；返回清掉的条数。"""
    with _REVIEW_NEG_LOCK:
        n = len(_REVIEW_NEG_CACHE)
        _REVIEW_NEG_CACHE.clear()
    return n


def clear_suggestion_negative_cache() -> int:
    """清空搜索建议的失败负缓存（测试 / 手动刷新用）；返回清掉的条数。"""
    with _SUGGESTION_NEG_LOCK:
        n = len(_SUGGESTION_NEG_CACHE)
        _SUGGESTION_NEG_CACHE.clear()
    return n


def fetch_suggestions_throttled(keyword: str, marketplace: str = "US", refresh: bool = False) -> tuple[list[str], str]:
    """调用 amazon_suggestions，失败（空列表/异常）短期负缓存：同词同站点 10 分钟内不重复空等。

    成功结果不进负缓存（由 keyword_research 的结果 TTL 缓存负责）；refresh=True 时清掉负缓存强制重试。
    """
    key = ((keyword or "").strip().lower(), (marketplace or "US").upper())
    if refresh:
        with _SUGGESTION_NEG_LOCK:
            _SUGGESTION_NEG_CACHE.pop(key, None)
    else:
        with _SUGGESTION_NEG_LOCK:
            hit = _SUGGESTION_NEG_CACHE.get(key)
            if hit is not None:
                if hit[0] > time.time():
                    remain = max(1, int(math.ceil((hit[0] - time.time()) / 60.0)))
                    return [], f"{hit[1]}（约 {remain} 分钟内不重复重试，refresh 可强制重试）"
                _SUGGESTION_NEG_CACHE.pop(key, None)
    values, error = amazon_suggestions(keyword, marketplace)
    if not values:
        with _SUGGESTION_NEG_LOCK:
            _SUGGESTION_NEG_CACHE[key] = (time.time() + SUGGESTION_NEGATIVE_TTL_SECONDS, error or "搜索建议不可用")
    return values, error


def summarize_market(products: list[dict[str, Any]]) -> dict[str, Any]:
    """由商品列表汇总市场概览指标（真实 / 演示数据通用）。"""
    total = len(products)
    # 币种取自商品自身（抓取时按页面价格文本解析），不写死 USD；多币种混合时只统计占比最高的币种，避免相加串币
    ccy_counts: dict[str, int] = {}
    for p in products:
        ccy = str(p.get("currency") or "USD").upper()
        ccy_counts[ccy] = ccy_counts.get(ccy, 0) + 1
    dominant_ccy = max(ccy_counts, key=lambda c: (ccy_counts[c], c == "USD")) if ccy_counts else "USD"
    prices = [
        float(p["price"]) for p in products
        if p.get("price") is not None and str(p.get("currency") or "USD").upper() == dominant_ccy
    ]
    ratings = [float(p["rating"]) for p in products if p.get("rating") is not None]
    reviews = [int(p.get("review_count") or 0) for p in products]

    if prices:
        price_stats = {
            "avg": round(statistics.fmean(prices), 2),
            "median": round(statistics.median(prices), 2),
            "min": round(min(prices), 2),
            "max": round(max(prices), 2),
            "std": round(statistics.pstdev(prices), 2),
            "currency": dominant_ccy,
            "count": len(prices),
        }
    else:
        price_stats = {"avg": None, "median": None, "min": None, "max": None, "std": None, "currency": dominant_ccy, "count": 0}
    if len(ccy_counts) > 1:
        price_stats["mixed_currencies"] = ccy_counts

    def _bucket_ratings() -> dict[str, int]:
        buckets = {"4.5-5.0": 0, "4.0-4.5": 0, "3.5-4.0": 0, "<3.5": 0}
        for r in ratings:
            if r >= 4.5:
                buckets["4.5-5.0"] += 1
            elif r >= 4.0:
                buckets["4.0-4.5"] += 1
            elif r >= 3.5:
                buckets["3.5-4.0"] += 1
            else:
                buckets["<3.5"] += 1
        return buckets

    rating_stats = {
        "avg": round(statistics.fmean(ratings), 2) if ratings else None,
        "min": round(min(ratings), 2) if ratings else None,
        "max": round(max(ratings), 2) if ratings else None,
        "distribution": _bucket_ratings(),
        "count": len(ratings),
    }

    review_distribution = {"0-50": 0, "51-200": 0, "201-1000": 0, "1000+": 0}
    for r in reviews:
        if r <= 50:
            review_distribution["0-50"] += 1
        elif r <= 200:
            review_distribution["51-200"] += 1
        elif r <= 1000:
            review_distribution["201-1000"] += 1
        else:
            review_distribution["1000+"] += 1

    reviews_stats = {
        "total": sum(reviews),
        "avg": round(statistics.fmean(reviews), 1) if reviews else 0,
        "median": round(statistics.median(reviews), 1) if reviews else 0,
        "max": max(reviews) if reviews else 0,
        "distribution": review_distribution,
    }

    # 品牌：只统计有品牌字段的商品。Amazon 搜索卡片本身不含品牌，真实数据的品牌由
    # ResearchTools._enrich_brands 从商品详情页补齐（byline / Brand Name 表）；仍未取得的商品留空、
    # 不拿标题首词凑（"2.2 Gallon..." 会造出 "2.2"），全部无品牌时品牌集中度记缺失（None），不按 0 计。
    brand_counts: dict[str, int] = {}
    brand_reviews: dict[str, int] = {}
    unknown_brand_count = 0
    for p in products:
        b = str(p.get("brand") or "").strip()
        if not b:
            unknown_brand_count += 1
            continue
        brand_counts[b] = brand_counts.get(b, 0) + 1
        brand_reviews[b] = brand_reviews.get(b, 0) + int(p.get("review_count") or 0)
    total_reviews = sum(brand_reviews.values())
    ranked_brands = sorted(brand_reviews.items(), key=lambda kv: (-kv[1], kv[0]))
    if brand_counts:
        top5_reviews = sum(v for _, v in ranked_brands[:5])
        brand_concentration = round(top5_reviews / total_reviews, 4) if total_reviews > 0 else 0.0
        top_brands = [
            {
                "brand": b,
                "product_count": brand_counts.get(b, 0),
                "review_count": rv,
                "review_share": round(rv / total_reviews, 4) if total_reviews > 0 else 0.0,
            }
            for b, rv in ranked_brands[:5]
        ]
        brand_concentration_note = (
            f"CR5：Top5 品牌评论数 ÷ 有品牌商品评论数（评论数份额口径；"
            f"已取品牌 {total - unknown_brand_count}/{total} 个商品）"
        )
        if unknown_brand_count:
            brand_concentration_note += f"；另有 {unknown_brand_count} 个商品未提供品牌，未计入"
    else:
        brand_concentration = None
        top_brands = []
        brand_concentration_note = "未取得商品品牌（搜索卡片不含品牌字段，详情页补齐也失败 / 未开启），品牌集中度不可用（不按 0 计）"

    new_count = sum(1 for r in reviews if r < NEW_PRODUCT_REVIEW_THRESHOLD)
    return {
        "total_product_count": total,
        "price_stats": price_stats,
        "rating_stats": rating_stats,
        "reviews_stats": reviews_stats,
        "brand_count": len(brand_counts),
        "brand_concentration": brand_concentration,
        "brand_concentration_note": brand_concentration_note,
        "brand_unknown_count": unknown_brand_count,
        "top_brands": top_brands,
        "new_product_count": new_count,
        "new_product_ratio": round(new_count / total, 4) if total else 0.0,
        "new_product_rule": f"评论数 < {NEW_PRODUCT_REVIEW_THRESHOLD} 视为新品",
    }


def _kw_rng(word: str, marketplace: str, salt: str = "") -> float:
    """关键词相关的稳定伪随机数 [0, 1)。"""
    digest = hashlib.md5(f"{word}|{marketplace}|{salt}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) / 0xFFFFFFFF


def _estimate_keyword_metrics(word: str, seed_keyword: str, marketplace: str) -> dict[str, Any]:
    clean_len = len(word.replace(" ", ""))
    if clean_len >= 5:
        competition = "低"
    elif clean_len >= 3:
        competition = "中"
    else:
        competition = "高"
    rnd = _kw_rng(word, marketplace, "volume")
    volume = int(300 + (rnd ** 2) * 9000)
    factor = 1.6 if competition == "高" else 1.0 if competition == "中" else 0.65
    cpc = round(0.25 + volume / 10000.0 * factor, 2)
    seed_len = len(seed_keyword.replace(" ", ""))
    is_long_tail = clean_len > seed_len + 2
    is_core = (word.lower() == seed_keyword.lower()) or (
        seed_keyword.lower() in word.lower() and not is_long_tail
    )
    return {
        "keyword": word,
        "search_volume": volume,
        "competition_level": competition,
        "suggested_cpc": cpc,
        "is_long_tail": is_long_tail,
        "is_core": is_core,
    }


class ResearchTools:
    """模块一工具集合：真实抓取优先 + 演示兜底 + TTL 缓存。"""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        *,
        online: bool = True,
        cache: Optional[TTLCache] = None,
        amazon: Any = None,
        trends: Any = None,
        brand_cache: Any = None,
        result_cache: Any = None,
    ):
        self.settings = settings or get_settings()
        self.online = online
        self.cache = cache if cache is not None else TTLCache(self.settings.cache_ttl_hours)
        self._amazon = amazon
        self._amazon_injected = amazon is not None  # 注入的替身/自定义源：品牌补齐只走它自己实现的 fetch_brand
        self._trends = trends
        self._trends_injected = trends is not None
        # 品牌持久缓存：None=首次用到时按配置懒加载；传入实例=直接用；False=禁用
        self._brand_cache = brand_cache
        # 结果信封持久缓存：None=首次用到时按配置懒加载；传入实例=直接用；False=禁用
        self._result_cache = result_cache

    def cache_overview(self) -> dict[str, Any]:
        """内存缓存 + 磁盘缓存（结果信封 / 品牌）的状态摘要，供 CLI 查看与排查用。"""
        rc = self._get_result_cache()
        bc = self._get_brand_cache()
        return {
            "memory": self.cache.stats(),
            "result_cache": rc.stats() if rc is not None else {"enabled": False},
            "brand_cache": bc.stats() if bc is not None else {"enabled": False},
        }

    def clear_caches(self, include_disk: bool = True) -> dict[str, int]:
        """清空内存 TTL 缓存与失败负缓存；include_disk=True 时一并清空并删除磁盘上的结果/品牌缓存文件。

        失败负缓存（搜索建议 / 评论 / 品牌详情页，10 分钟 TTL）始终一并清空——
        否则「清空本地缓存」后马上再点调研，仍会命中失败负缓存拿演示数据兜底。
        返回各类清掉的条数；磁盘缓存被关闭（off）时对应项为 0。
        """
        out = {
            "memory": self.cache.clear(),
            "result_cache": 0,
            "brand_cache": 0,
            "negative_cache": clear_suggestion_negative_cache()
            + clear_review_negative_cache()
            + clear_brand_negative_cache(),
        }
        if not include_disk:
            return out
        rc = self._get_result_cache()
        if rc is not None:
            out["result_cache"] = rc.clear()
        bc = self._get_brand_cache()
        if bc is not None:
            out["brand_cache"] = bc.clear()
        return out

    # ---------- 内部工具 ----------

    def _cached(self, tool: str, params: dict[str, Any], compute, refresh: bool = False,
                persist: bool = True) -> dict[str, Any]:
        """内存 TTL 缓存 + 结果信封的落盘缓存（跨进程复用）。

        - 真实结果（is_demo=False）：落盘 TTL 跟随 settings.cache_ttl_hours（默认 6 小时）；
        - 演示兜底结果（is_demo=True）：内存 60 秒，落盘 10 分钟（短线，避免新进程反复重等同一失败源）；
        - 键含 schema 版本（result_cache.RESULT_CACHE_SCHEMA），解析/口径改动后旧盘缓存自动作废；
        - persist=False 的工具（确定性公式计算，如利润 / 综合评分）只走内存缓存；
        - 注入了抓取器替身的实例不读写盘缓存，保持测试可重复。
        """
        key = TTLCache.make_key(tool, params)
        disk = None
        if persist and self.online and not (self._amazon_injected or self._trends_injected):
            disk = self._get_result_cache()
        disk_key = ResultCache.make_key(tool, params)
        if not refresh:
            hit = self.cache.get(key)
            if hit is not None:
                hit["cached"] = True
                return hit
            if disk is not None:
                disk_hit = disk.get(disk_key)
                if disk_hit is not None:
                    disk_hit["cached"] = True
                    ttl = DEMO_CACHE_TTL_SECONDS if disk_hit.get("is_demo") else None
                    self.cache.set(key, disk_hit, ttl_seconds=ttl)
                    return disk_hit
        result = compute()
        result["cached"] = False
        short = bool(result.pop("_short_cache", False))
        # 真实结果缓存 6 小时；演示兜底 / 空结果只留 60 秒（内存），避免一次失败把同一关键词锁死
        ttl = DEMO_CACHE_TTL_SECONDS if (result.get("is_demo") or short) else None
        self.cache.set(key, result, ttl_seconds=ttl)
        if disk is not None:
            disk_ttl = DEMO_DISK_TTL_SECONDS if (result.get("is_demo") or short) else float(self.settings.cache_ttl_hours) * 3600.0
            disk.put(disk_key, result, ttl_seconds=disk_ttl)
            disk.save()
        return result

    def _get_amazon(self):
        if self._amazon is None:
            self._amazon = AmazonCrawler(self.settings)
        return self._amazon

    def _get_trends(self):
        if self._trends is None:
            self._trends = GoogleTrendsProvider()
        return self._trends

    def _get_brand_cache(self):
        """品牌本地持久缓存；配置为 off 时返回 None（不读不写磁盘）。"""
        if self._brand_cache is False:
            return None
        if self._brand_cache is None:
            cache = make_brand_cache(self.settings.crawler_brand_cache)
            self._brand_cache = cache if cache is not None else False
            return cache
        return self._brand_cache

    def _get_result_cache(self):
        """工具结果信封的本地持久缓存；配置为 off 时返回 None（不读不写磁盘）。"""
        if self._result_cache is False:
            return None
        if self._result_cache is None:
            cache = make_result_cache(self.settings.result_cache_path)
            self._result_cache = cache if cache is not None else False
            return cache
        return self._result_cache

    # ---------- 品牌补齐（搜索卡片不含品牌 → 抓商品详情页） ----------

    def _brand_limit(self) -> int:
        """当前配置的品牌补抓上限（并入搜索 / 市场概览 / 竞品的结果缓存键，改配置即换键）。"""
        return max(0, int(getattr(self.settings, "crawler_brand_limit", 0) or 0))

    @staticmethod
    def _sample_evenly(items: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
        """从缺品牌商品里按排名等间隔取至多 limit 个（每段取中点，覆盖首尾位置；避免只取前 N 个把 CR5 估高）。

        例：n=48、limit=24 → 索引 1,3,5,…,47（含尾部最后一位）；n<=limit 时全取。
        """
        if limit <= 0:
            return []
        n = len(items)
        if n <= limit:
            return list(items)
        return [items[int((i + 0.5) * n / limit)] for i in range(limit)]

    def _enrich_brands(self, products: list[dict[str, Any]], marketplace: str = "US",
                       refresh: bool = False) -> dict[str, Any]:
        """为缺少品牌的商品补品牌，原地写入 product["brand"]。返回统计信息。

        - 先查本地品牌持久缓存（ASIN→品牌，默认 30 天；命中的不重新请求详情页）；
        - 样本窗口为「缺品牌商品里按排名**等间隔**取前 crawler_brand_limit 个」（默认 24，即 48 个搜索结果的
          半数），不再只取排名最前的 24 个（头部集中会把 CR5 估高）；窗口内的缓存命中直接填、未命中的抓详情页；
        - 真实抓取时用 6 个线程、每线程一个独立 AmazonCrawler（独立 httpx.Client / last_error，互不干扰），
          新取得的品牌在主线程写回缓存并原子落盘一次（落盘失败不影响本次结果）；
        - 详情页失败的 ASIN 进 10 分钟负缓存：窗口内不重复等待（refresh=True 清对应记录强制重试）；
        - 注入的抓取器（测试替身或自定义数据源）只有实现了 fetch_brand 才调用，否则跳过、不额外联网；
          注入替身路径不读写本地持久缓存与负缓存，保持测试可重复；
        - 失败留空不猜，绝不拿标题首词充数。
        """
        limit = self._brand_limit()
        missing = [p for p in products if not str(p.get("brand") or "").strip()]
        info: dict[str, Any] = {"requested": 0, "filled": 0, "cache_hits": 0, "failed": 0,
                                "skipped": 0, "neg_skipped": 0, "errors": [], "cache_saved": None}

        def _apply(product: dict[str, Any], brand: str, err: str, source: str = "detail") -> None:
            if brand:
                product["brand"] = brand
                product["brand_source"] = source
                info["filled"] += 1
            else:
                info["failed"] += 1
                if err and err not in info["errors"]:
                    info["errors"].append(err)

        if not missing:
            return info

        window = self._sample_evenly(missing, limit)  # 样本范围按排名等间隔固定，缓存命中与否不改变覆盖
        if self._amazon_injected:
            targets = window
            if not hasattr(self._amazon, "fetch_brand"):
                info["skipped"] = len(targets)
                return info
            info["requested"] = len(targets)
            for p in targets:
                try:
                    brand, err = self._amazon.fetch_brand(p["asin"], marketplace)
                except Exception as exc:  # noqa: BLE001
                    brand, err = "", f"{type(exc).__name__}: {exc}"
                _apply(p, brand, err)
            return info

        cache = self._get_brand_cache()
        remaining = window
        if cache is not None:
            remaining = []
            for p in window:
                cached = cache.get(p.get("asin", ""), marketplace)
                if cached:
                    p["brand"] = cached
                    p["brand_source"] = "cache"
                    info["cache_hits"] += 1
                else:
                    remaining.append(p)
        # 短期负缓存：窗口内详情页刚失败过的 ASIN 不再重复等待（refresh 清掉后重试）
        targets: list[dict[str, Any]] = []
        now = time.time()
        for p in remaining:
            neg_key = ((marketplace or "US").upper(), str(p.get("asin") or "").upper())
            if refresh:
                with _BRAND_NEG_LOCK:
                    _BRAND_NEG_CACHE.pop(neg_key, None)
            else:
                with _BRAND_NEG_LOCK:
                    hit = _BRAND_NEG_CACHE.get(neg_key)
                    if hit is not None:
                        if hit[0] > now:
                            info["neg_skipped"] += 1
                            continue
                        _BRAND_NEG_CACHE.pop(neg_key, None)
            targets.append(p)
        if not targets:
            return info
        info["requested"] = len(targets)

        def _work(product: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
            crawler = AmazonCrawler(self.settings)
            try:
                brand, err = crawler.fetch_brand(product.get("asin", ""), marketplace)
            except Exception as exc:  # noqa: BLE001
                brand, err = "", f"{type(exc).__name__}: {exc}"
            finally:
                crawler.close()
            return product, brand, err

        with ThreadPoolExecutor(max_workers=min(BRAND_FETCH_WORKERS, len(targets))) as pool:
            results = list(pool.map(_work, targets))
        for product, brand, err in results:
            _apply(product, brand, err)
            neg_key = ((marketplace or "US").upper(), str(product.get("asin") or "").upper())
            if brand:
                with _BRAND_NEG_LOCK:
                    _BRAND_NEG_CACHE.pop(neg_key, None)
                if cache is not None:
                    cache.put(product.get("asin", ""), brand, marketplace)
            else:
                with _BRAND_NEG_LOCK:
                    _BRAND_NEG_CACHE[neg_key] = (time.time() + BRAND_NEGATIVE_TTL_SECONDS,
                                                 err or "详情页品牌抓取失败")
        if cache is not None and info["filled"]:
            info["cache_saved"] = cache.save()
        return info

    @staticmethod
    def _brand_note(info: dict[str, Any], products: list[dict[str, Any]]) -> str:
        """把品牌来源与覆盖情况写进 note，避免把「部分补齐」当成全部商品的品牌数据。"""
        requested = int(info.get("requested") or 0)
        filled = int(info.get("filled") or 0)
        failed = int(info.get("failed") or 0)
        cache_hits = int(info.get("cache_hits") or 0)
        neg_skipped = int(info.get("neg_skipped") or 0)
        missing = sum(1 for p in products if not str(p.get("brand") or "").strip())
        parts = ["品牌字段：搜索卡片不含品牌，商品品牌取自详情页（byline / Brand Name 表）"]
        if requested:
            text = f"已补抓 {requested} 个、成功 {filled} 个"
            if failed:
                errs = "；".join((info.get("errors") or [])[:1])
                text += f"、失败 {failed} 个" + (f"（{errs}）" if errs else "")
            if cache_hits:
                text += f"；另有 {cache_hits} 个命中本地品牌缓存、未重新请求详情页"
            parts.append(text)
        elif cache_hits:
            parts.append(f"命中本地品牌缓存 {cache_hits} 个（未重新请求详情页）")
        if neg_skipped:
            minutes = max(1, int(round(BRAND_NEGATIVE_TTL_SECONDS / 60.0)))
            parts.append(f"另有 {neg_skipped} 个此前抓取失败、约 {minutes} 分钟内不重复抓取（refresh 可强制重试）")
        if not requested and not cache_hits and not neg_skipped and missing:
            parts.append("本次未补抓详情页品牌")
        if cache_hits and info.get("cache_saved") is False:
            parts.append("品牌缓存写盘失败，仅本次生效")
        if missing:
            parts.append(f"仍有 {missing} 个商品未取得品牌，留空不猜、不计入品牌集中度")
        return "；".join(parts) + "。"

    # ---------- 商品搜索（市场概览 / 竞品的共同数据源） ----------

    def search_products(self, keyword: str, marketplace: str = "US", limit: int = 48, refresh: bool = False) -> dict[str, Any]:
        # brand_limit 并入缓存键：调大/调小 CRAWLER_BRAND_LIMIT 后不会命中旧样本（品牌覆盖数不同）的缓存
        params = {"keyword": keyword, "marketplace": marketplace, "limit": limit, "brand_limit": self._brand_limit()}

        def compute() -> dict[str, Any]:
            error = ""
            products: list[dict[str, Any]] = []
            if self.online:
                try:
                    raw, error = self._get_amazon().search(keyword, marketplace, limit)
                    products = [p for p in (raw or []) if p.get("asin") and p.get("title")]
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
                    products = []
            else:
                error = "离线模式（未尝试真实抓取）"

            if products and len(products) >= 3:
                products = products[:limit]
                brand_info = self._enrich_brands(products, marketplace, refresh=refresh)
                for p in products:
                    p["listing_quality_score"] = listing_quality_score(p)
                return envelope(
                    {"keyword": keyword, "marketplace": marketplace, "products": products, "count": len(products)},
                    source="Amazon 搜索结果页（前 N 个结果）+ 商品详情页（品牌）",
                    confidence=CONF_MEDIUM,
                    is_demo=False,
                    note="仅反映搜索前 N 个产品，可能不完整；预估销量按评论数 × 2.5 估算（代理指标）；"
                         + self._brand_note(brand_info, products),
                )

            demo = demo_data.demo_products(keyword, marketplace, limit)
            for p in demo:
                p["listing_quality_score"] = listing_quality_score(p)
            reason = error or "真实抓取返回结果不足 3 条"
            return envelope(
                {"keyword": keyword, "marketplace": marketplace, "products": demo[:limit], "count": len(demo[:limit])},
                source="内置样本商品数据",
                confidence=CONF_LOW,
                is_demo=True,
                note=f"实时列表暂不可用（{reason}）；当前展示内置样本商品数据。",
            )

        return self._cached("search_products", params, compute, refresh)

    # ---------- FR-004 市场概览 ----------

    def market_overview(self, keyword: str, marketplace: str = "US", limit: int = 48, refresh: bool = False) -> dict[str, Any]:
        params = {"keyword": keyword, "marketplace": marketplace, "limit": limit, "brand_limit": self._brand_limit()}

        def compute() -> dict[str, Any]:
            base = self.search_products(keyword, marketplace, limit, refresh=refresh)
            products = base["data"]["products"]
            summary = summarize_market(products)
            data = {
                "keyword": keyword,
                "marketplace": MARKETPLACES.get(marketplace, MARKETPLACES["US"])["label"],
                **summary,
            }
            return envelope(
                data,
                source=base["source"],
                confidence=base["confidence"],
                is_demo=base["is_demo"],
                note=base["note"],
            )

        return self._cached("market_overview", params, compute, refresh)

    # ---------- FR-005 趋势分析 ----------

    def trend_analysis(self, keyword: str, marketplace: str = "US", timeframe: str = "12m", refresh: bool = False) -> dict[str, Any]:
        params = {"keyword": keyword, "marketplace": marketplace, "timeframe": timeframe}

        def compute() -> dict[str, Any]:
            error = ""
            result: Optional[dict[str, Any]] = None
            if self.online:
                try:
                    provider = self._get_trends()
                    result = provider.fetch(keyword, marketplace, timeframe)
                    if result is None:
                        error = str(getattr(provider, "last_error", "") or "Google Trends 未返回数据")
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
            else:
                error = "离线模式（未尝试真实抓取）"

            if result and result.get("trend_data"):
                # 低样本按 trend_data 现算（不依赖上游是否带上标记）：非零月份占比 < 60% 时
                # 方向仅作参考、置信度 Low
                sample = trend_sample_stats([float(p.get("value") or 0) for p in result["trend_data"]])
                low = sample["low_sample"]
                data = {
                    "keyword": keyword,
                    "marketplace": marketplace,
                    "timeframe": timeframe,
                    "direction": result["direction"],
                    "direction_label": DIRECTION_LABELS.get(result["direction"], result["direction"]),
                    "growth": result["growth"],
                    "yoy_growth": result.get("yoy_growth", result["growth"]),
                    "peak_months": result.get("peak_months", []),
                    "trend_data": result["trend_data"],
                    "low_sample": low,
                    "nonzero_points": sample["nonzero_points"],
                    "point_count": sample["point_count"],
                    "nonzero_ratio": sample["nonzero_ratio"],
                }
                note = "增长率为前后半段平均热度变化率（非严格同比）；热度指数为相对值，不代表实际搜索量。"
                if low:
                    note += (
                        f" 低样本：{sample['point_count']} 个月度点中仅 {sample['nonzero_points']} 个非零"
                        f"（占比 {sample['nonzero_ratio'] * 100:.1f}% < {TREND_LOW_SAMPLE_NONZERO_RATIO * 100:.0f}%），"
                        "方向仅作参考、置信度 Low。"
                    )
                return envelope(
                    data,
                    source=result.get("source", "Google Trends"),
                    confidence=CONF_LOW if low else result.get("confidence", CONF_MEDIUM),
                    is_demo=False,
                    note=note,
                )

            demo = demo_data.demo_trend(keyword, marketplace, timeframe)
            demo["direction_label"] = DIRECTION_LABELS.get(demo["direction"], demo["direction"])
            demo_sample = trend_sample_stats([float(p.get("value") or 0) for p in demo.get("trend_data", [])])
            demo.update(demo_sample)
            return envelope(
                demo,
                source=demo["source"],
                confidence=CONF_LOW,
                is_demo=True,
                note=f"Google Trends 暂不可用（{error or '无数据'}）；当前使用内置月度趋势序列。",
            )

        return self._cached("trend_analysis", params, compute, refresh)

    # ---------- FR-006 类目穿透 ----------

    def category_penetration(self, node: str = "", depth: int = 2, refresh: bool = False) -> dict[str, Any]:
        params = {"node": node or "", "depth": depth}

        def compute() -> dict[str, Any]:
            tree = demo_data.CATEGORY_TREE
            matched: Optional[dict[str, Any]] = None
            if node:
                matched = self._find_node(tree, node)
            roots = [matched] if matched else ([] if node else tree)
            pruned = [self._prune(n, max(0, depth)) for n in roots]
            data = {
                "node": node or "ROOT",
                "matched": None if matched is None else {"node_id": matched["node_id"], "name": matched["name"], "level": matched["level"]},
                "depth": depth,
                "tree": pruned,
                "node_count": self._count_nodes(pruned),
            }
            note = "BSR 基准线与类目规模为估计值；类目树为内置结构，不接真实类目接口。"
            if node and matched is None:
                note = f"未找到类目节点「{node}」，返回空树。{note}"
            return envelope(data, source="内置类目树（估计值）", confidence=CONF_LOW, is_demo=True, note=note)

        return self._cached("category_penetration", params, compute, refresh)

    @staticmethod
    def _find_node(nodes: list[dict], query: str) -> Optional[dict]:
        q = query.strip().lower()
        for n in nodes:
            nid = str(n.get("node_id", "")).lower()
            name = str(n.get("name", "")).lower()
            if q == nid or q in name or (name and name in q):
                return n
            found = ResearchTools._find_node(n.get("children", []), query)
            if found:
                return found
        return None

    @classmethod
    def _prune(cls, node: dict, remaining: int) -> dict:
        children = node.get("children", [])
        return {
            **{k: v for k, v in node.items() if k != "children"},
            "children": [cls._prune(c, remaining - 1) for c in children] if remaining > 0 else [],
        }

    @staticmethod
    def _count_nodes(nodes: list[dict]) -> int:
        return sum(1 + ResearchTools._count_nodes(n.get("children", [])) for n in nodes)

    # ---------- FR-007 竞品分析 ----------

    def competitor_analysis(
        self, keyword: str, marketplace: str = "US", asins: Optional[list[str]] = None,
        top_n: int = 10, refresh: bool = False,
    ) -> dict[str, Any]:
        asins_key = sorted(asins) if asins else []
        params = {"keyword": keyword, "marketplace": marketplace, "asins": asins_key, "top_n": top_n,
                  "brand_limit": self._brand_limit()}

        def compute() -> dict[str, Any]:
            limit = max(48, top_n * 3)
            base = self.search_products(keyword, marketplace, limit, refresh=refresh)
            products = list(base["data"]["products"])
            if asins:
                wanted = {a.strip().upper() for a in asins}
                products = [p for p in products if p["asin"].upper() in wanted]

            comps: list[dict[str, Any]] = []
            for p in products:
                reviews = int(p.get("review_count") or 0)
                est = p.get("estimated_sales")
                if est is None:
                    est = max(1, int(round(reviews * 2.5)))
                comps.append({
                    "asin": p["asin"],
                    "title": p["title"],
                    "price": p.get("price"),
                    "currency": p.get("currency") or "USD",
                    "rating": p.get("rating"),
                    "review_count": reviews,
                    "bsr": p.get("bsr"),
                    "estimated_sales": int(est),
                    "brand": p.get("brand") or "未知品牌",
                    "listing_quality_score": p.get("listing_quality_score") or listing_quality_score(p),
                    "product_url": p.get("product_url", ""),
                    "is_real": bool(p.get("is_real", False)),
                })
            comps.sort(key=lambda c: (-c["estimated_sales"], c["asin"]))
            top = comps[:top_n]

            ccy_counts: dict[str, int] = {}
            for c in top:
                ccy = str(c.get("currency") or "USD").upper()
                ccy_counts[ccy] = ccy_counts.get(ccy, 0) + 1
            comp_ccy = max(ccy_counts, key=lambda x: (ccy_counts[x], x == "USD")) if ccy_counts else "USD"
            valid_prices = [c["price"] for c in top if c["price"] is not None and str(c.get("currency") or "USD").upper() == comp_ccy]
            valid_ratings = [c["rating"] for c in top if c["rating"] is not None]
            flag_summary = annotate_competitor_flags(top)
            data = {
                "keyword": keyword,
                "marketplace": marketplace,
                "competitors": top,
                "competitor_count": len(top),
                "asins": [c["asin"] for c in top],
                "currency": comp_ccy,
                "price_range": [round(min(valid_prices), 2), round(max(valid_prices), 2)] if valid_prices else None,
                "avg_rating": round(statistics.fmean(valid_ratings), 2) if valid_ratings else None,
                "total_matched": len(comps),
                "flag_summary": flag_summary,
                "flag_note": competitor_flag_note(flag_summary),
            }
            note = base["note"] + " 竞品按预估销量降序取前 N；Listing 质量分满分 100（标题/五点/媒体/评分加权）。"
            if asins and not top:
                note = f"指定 ASIN 在已抓取商品中未找到（{asins}）。" + note
            return envelope(data, source=base["source"], confidence=base["confidence"], is_demo=base["is_demo"], note=note)

        return self._cached("competitor_analysis", params, compute, refresh)

    # ---------- FR-008 评论分析 ----------

    def review_analysis(
        self, asins: list[str] | str, marketplace: str = "US", max_reviews: int = 50, refresh: bool = False,
        keyword: str = "",
    ) -> dict[str, Any]:
        if isinstance(asins, str):
            asins = [asins]
        asins = [a.strip() for a in (asins or []) if a and a.strip()]
        params = {"asins": asins, "marketplace": marketplace, "max_reviews": max_reviews, "keyword": keyword}

        def compute() -> dict[str, Any]:
            if not asins:
                return envelope(
                    {"asins": [], "analyzed_review_count": 0, "avg_rating": None, "rating_distribution": {},
                     "sentiment_scores": {"positive": 0.0, "neutral": 0.0, "negative": 0.0},
                     "top_praise_points": [], "top_pain_points": [], "improvement_suggestions": [],
                     "sample_reviews": []},
                    source="Amazon 商品评论页",
                    confidence=CONF_LOW,
                    is_demo=False,
                    note="无 ASIN，无法获取评论数据；返回空结构与 Low 置信度。",
                )

            reviews: list[dict[str, Any]] = []
            error = ""
            is_demo = False
            source = ""
            confidence = CONF_LOW
            note = ""
            if self.online:
                neg_key = ((marketplace or "US").upper(), asins[0].upper())
                cached_error: Optional[str] = None
                if refresh:
                    with _REVIEW_NEG_LOCK:
                        _REVIEW_NEG_CACHE.pop(neg_key, None)
                else:
                    with _REVIEW_NEG_LOCK:
                        hit = _REVIEW_NEG_CACHE.get(neg_key)
                        if hit is not None:
                            if hit[0] > time.time():
                                remain = max(1, int(math.ceil((hit[0] - time.time()) / 60.0)))
                                cached_error = f"{hit[1]}（约 {remain} 分钟内不重复重试，refresh 可强制重试）"
                            else:
                                _REVIEW_NEG_CACHE.pop(neg_key, None)
                if cached_error is not None:
                    error = cached_error
                    reviews = []
                else:
                    try:
                        raw, error = self._get_amazon().fetch_reviews(asins[0], marketplace, min(max_reviews, 20))
                        reviews = raw or []
                    except Exception as exc:  # noqa: BLE001
                        error = f"{type(exc).__name__}: {exc}"
                        reviews = []
                    if len(reviews) < 5:  # 评论不足 5 条也会走演示兜底 → 同样记为失败，短期不重复等待
                        with _REVIEW_NEG_LOCK:
                            _REVIEW_NEG_CACHE[neg_key] = (
                                time.time() + REVIEW_NEGATIVE_TTL_SECONDS, error or "真实评论不足 5 条")
            else:
                error = "离线模式（未尝试真实抓取）"

            if reviews and len(reviews) >= 5:
                source = "Amazon 商品评论页（真实抓取）"
                confidence = CONF_MEDIUM
                note = "仅抓取首个 ASIN 的评论页，样本有限。"
            else:
                # 拿不到真实评论时按当前品类关键词生成示例评论（不再套固定品类的词句）
                reviews = demo_data.demo_reviews(asins, max_reviews, keyword=keyword)
                is_demo = True
                source = "内置样本评论数据"
                confidence = CONF_LOW
                kw_text = f"按「{keyword}」生成" if keyword else "按品类生成"
                note = f"商品评论暂不可用（{error or '真实评论不足 5 条'}）；当前使用{kw_text}的示例评论。"

            data = self._analyze_reviews(asins, reviews)
            return envelope(data, source=source, confidence=confidence, is_demo=is_demo, note=note)

        return self._cached("review_analysis", params, compute, refresh)

    @staticmethod
    def _analyze_reviews(asins: list[str], reviews: list[dict[str, Any]]) -> dict[str, Any]:
        if not reviews:
            return {
                "asins": asins, "analyzed_review_count": 0, "avg_rating": None, "rating_distribution": {},
                "sentiment_scores": {"positive": 0.0, "neutral": 0.0, "negative": 0.0},
                "top_praise_points": [], "top_pain_points": [], "improvement_suggestions": [],
                "sample_reviews": [],
            }

        stars = [float(r["rating"]) for r in reviews if r.get("rating") is not None]
        distribution = {str(s): 0 for s in range(1, 6)}
        for s in stars:
            key = str(int(round(s)))
            if key in distribution:
                distribution[key] += 1

        total = len(reviews)
        pos = sum(1 for r in reviews if r.get("rating") is not None and r["rating"] >= 4)
        neg = sum(1 for r in reviews if r.get("rating") is not None and r["rating"] <= 2)
        neutral = total - pos - neg  # 含 3 星与无评分
        sentiment_scores = {
            "positive": round(pos / total * 100, 1) if total else 0.0,
            "neutral": round(neutral / total * 100, 1) if total else 0.0,
            "negative": round(neg / total * 100, 1) if total else 0.0,
        }

        praise_counts: dict[str, int] = {}
        pain_counts: dict[str, int] = {}
        for r in reviews:
            text = str(r.get("text") or "").lower()
            rating = r.get("rating")
            if rating is not None and rating >= 4:
                hits = {label for kw, label in demo_data.PRAISE_KEYWORDS.items() if kw.lower() in text}
                for label in hits:
                    praise_counts[label] = praise_counts.get(label, 0) + 1
            if rating is not None and rating <= 3:
                hits = {label for kw, label in demo_data.PAIN_KEYWORDS.items() if kw.lower() in text}
                for label in hits:
                    pain_counts[label] = pain_counts.get(label, 0) + 1

        def _top(counts: dict[str, int], n: int = 5) -> list[dict[str, Any]]:
            return [
                {"keyword": k, "mention_count": v}
                for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]
            ]

        top_praise = _top(praise_counts)
        top_pain = _top(pain_counts)
        suggestions: list[str] = []
        for item in top_pain:
            advice = demo_data.PAIN_ADVICE.get(item["keyword"])
            if advice and advice not in suggestions:
                suggestions.append(advice)
        if not suggestions:
            suggestions = ["暂无集中负面反馈，维持现状并持续监控新增差评关键词"]

        return {
            "asins": asins,
            "analyzed_review_count": total,
            "avg_rating": round(statistics.fmean(stars), 2) if stars else None,
            "rating_distribution": distribution,
            "sentiment_scores": sentiment_scores,
            "top_praise_points": top_praise,
            "top_pain_points": top_pain,
            "improvement_suggestions": suggestions[:4],
            "sample_reviews": [
                {"asin": r.get("asin"), "rating": r.get("rating"), "text": r.get("text")}
                for r in reviews[:3]
            ],
        }

    # ---------- FR-009 关键词研究 ----------

    def keyword_research(self, seed_keyword: str, marketplace: str = "US", max_keywords: int = 20, refresh: bool = False) -> dict[str, Any]:
        params = {"seed_keyword": seed_keyword, "marketplace": marketplace, "max_keywords": max_keywords}

        def compute() -> dict[str, Any]:
            words: list[str] = []
            error = ""
            is_demo = False
            if self.online:
                suggestions, error = fetch_suggestions_throttled(seed_keyword, marketplace, refresh=refresh)
                if len(suggestions) >= 3:
                    words = [seed_keyword] + [w for w in suggestions if w.lower() != seed_keyword.lower()]
                else:
                    is_demo = True
            else:
                error = "离线模式（未尝试真实抓取）"
                is_demo = True

            if is_demo or len(words) < 3:
                words = demo_data.demo_keyword_expansions(seed_keyword, max_keywords)
                is_demo = True
                source = "内置扩展词库"
                confidence = CONF_LOW
                note = f"搜索建议暂不可用（{error or '建议不足 3 条'}）；当前使用内置扩展词，搜索量 / CPC 均为估算。"
            else:
                source = "Amazon 搜索建议（Autocomplete）"
                confidence = CONF_MEDIUM
                note = "扩展词来自 Amazon 搜索建议；搜索量、竞争度、CPC 为估算口径。"

            items = [_estimate_keyword_metrics(w, seed_keyword, marketplace) for w in words[:max_keywords]]
            items.sort(key=lambda x: (-x["search_volume"], x["keyword"]))
            groups = {
                "core_words": [x["keyword"] for x in items if x["is_core"]],
                "long_tail_words": [x["keyword"] for x in items if x["is_long_tail"]],
                "low_competition_words": [x["keyword"] for x in items if x["competition_level"] == "低"],
            }
            data = {
                "seed_keyword": seed_keyword,
                "marketplace": marketplace,
                "keywords": items,
                "groups": groups,
                "competition_rule": "词长（去空格字符数）>=5 低竞争；>=3 中等；否则高竞争（FR-009）。",
            }
            return envelope(data, source=source, confidence=confidence, is_demo=is_demo, note=note)

        return self._cached("keyword_research", params, compute, refresh)

    # ---------- FR-010 利润测算 ----------

    def profit_calculation(
        self,
        *,
        selling_price: float = 39.99,
        cost_price: float = 6.5,
        weight_lb: float = 1.2,
        dims_in: tuple[float, float, float] | list[float] = (9.0, 7.0, 5.0),
        category: str = "宠物用品",
        marketplace: str = "US",
        freight: Optional[float] = None,
        tax_rate: float = DEFAULT_TAX_RATE,
        storage_months: float = 1.0,
        refresh: bool = False,
    ) -> dict[str, Any]:
        params = {
            "selling_price": selling_price, "cost_price": cost_price, "weight_lb": weight_lb,
            "dims_in": list(dims_in), "category": category, "marketplace": marketplace,
            "freight": freight, "tax_rate": tax_rate, "storage_months": storage_months,
        }

        def compute() -> dict[str, Any]:
            data = compute_profit(
                selling_price=selling_price, cost_price=cost_price, weight_lb=weight_lb,
                dims_in=dims_in, category=category, marketplace=marketplace,
                freight=freight, tax_rate=tax_rate, storage_months=storage_months,
            )
            return envelope(
                data,
                source="确定性公式计算（佣金/FBA/仓储/头程/税率表为教学口径估算）",
                confidence=CONF_MEDIUM,
                is_demo=False,
                note="费率表为估算口径，非 Amazon 实时费率；真实报价请以平台费用计算器为准。",
            )

        def safe_compute() -> dict[str, Any]:
            try:
                return compute()
            except Exception as exc:  # noqa: BLE001
                return envelope(None, source="确定性公式计算", confidence=CONF_LOW, error=f"{type(exc).__name__}: {exc}")

        return self._cached("profit_calculation", params, safe_compute, refresh, persist=False)

    # ---------- FR-011 供应商寻源（Amazon 商品详情页：品牌 / 店铺线索） ----------

    def _fetch_supplier_clues(self, products: list[dict[str, Any]], marketplace: str,
                              limit: int, keyword: str = "") -> tuple[list[dict[str, Any]], dict[str, int]]:
        """从商品列表提取品牌 / 店铺线索：按店铺或品牌聚合，每条含名称、Amazon 链接、出现在哪些商品。

        - 商品已带品牌时先记下；同时读详情页拿店铺名 / 卖家名 / 店铺链接（并发、短重试）；
        - 详情页取不到时退回商品自带品牌；
        - 店铺线索的 amazon_url 优先给「该卖家 + 当前关键词」的 Amazon 搜索页（直接看到本品类商品，
          避免落到默认展示其他品类的卖家门店首页）；另给 product_url（代表商品详情页）兜底；
        - 不产出报价、MOQ、联系方式（Amazon 不提供这些字段，不编造）。
        """
        domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
        base_url = f"https://www.amazon.{domain}"
        kw_q = quote_plus(str(keyword or "").strip())
        items = [p for p in (products or []) if p.get("asin")][:limit]
        if not items:
            return [], {"checked": 0, "detail_ok": 0, "detail_failed": 0}
        crawler = self._get_amazon() if self.online else None
        can_detail = self.online and crawler is not None and hasattr(crawler, "fetch_store_clue")
        detail: dict[str, dict[str, str]] = {}

        def _work(p: dict[str, Any]) -> tuple[str, dict[str, str]]:
            asin = str(p.get("asin") or "").upper()
            try:
                clue, _err = crawler.fetch_store_clue(asin, marketplace)
            except Exception:  # noqa: BLE001 - 单条详情页失败不阻断其余线索
                clue = {}
            return asin, clue or {}

        if can_detail:
            with ThreadPoolExecutor(max_workers=min(3, len(items))) as pool:
                for asin, clue in pool.map(_work, items):
                    detail[asin] = clue

        groups: dict[str, dict[str, Any]] = {}
        ok_cnt = failed = fallback = 0
        for p in items:
            asin = str(p.get("asin") or "").upper()
            clue = detail.get(asin) or {}
            if clue.get("store_name"):
                ok_cnt += 1
            elif can_detail:
                failed += 1
            brand = str(clue.get("brand") or p.get("brand") or "").strip()
            brand = "" if brand in ("未知品牌", "未知") else brand
            title = str(p.get("title") or asin)
            product_url = str(p.get("product_url") or f"{base_url}/dp/{asin}")
            name = str(clue.get("store_name") or brand).strip()
            seller_id = ""
            store_url = ""
            seller_search = ""
            if name:
                kind = str(clue.get("kind") or ("品牌" if name == brand else "店铺"))
                store_url = str(clue.get("store_url") or "").strip()
                # 优先取查询参数里的 seller=ID；兼容 /seller/<ID> 路径形式（避免误匹配 /seller/at-a-glance 这类路径）
                m_seller = (re.search(r"[?&]seller=([A-Za-z0-9]+)", store_url)
                            or re.search(r"/seller/([A-Za-z0-9]{8,})", store_url))
                seller_id = m_seller.group(1) if m_seller else ""
                if kind != "品牌" and seller_id and kw_q:
                    seller_search = f"{base_url}/s?k={kw_q}&me={seller_id}"
                # 店铺行：优先该卖家 + 当前关键词的搜索页；取不到卖家 ID 时退回代表商品页，
                # 不直接跳卖家门店首页（门店默认品类可能与本品类无关，如卖家同时卖服饰）
                if kind != "品牌":
                    url = seller_search or product_url
                else:
                    url = store_url or product_url
            else:
                # 既没有店铺名也没有品牌：不丢行、不编供应商名，给「商品」级线索（标题 + 商品链接），
                # 点开 Amazon 商品页可在卖家信息里看到真实卖家，避免整张表空白。
                fallback += 1
                name = title[:60]
                kind = "商品"
                url = product_url
            key = name.casefold()
            g = groups.get(key)
            if g is None:
                groups[key] = {"name": name, "kind": kind, "amazon_url": url,
                               "product_url": product_url, "store_url": store_url,
                               "seller_id": seller_id, "seller_search_url": seller_search,
                               "appear_in": [title], "asins": [asin], "count": 1}
            else:
                g["count"] += 1
                g["asins"].append(asin)
                if title not in g["appear_in"] and len(g["appear_in"]) < 5:
                    g["appear_in"].append(title)
        rows = list(groups.values())
        rows.sort(key=lambda r: (r["kind"] == "商品", -r["count"], r["name"].casefold()))
        return rows[:max(1, limit)], {"checked": len(items), "detail_ok": ok_cnt,
                                      "detail_failed": failed, "fallback": fallback}

    def supplier_sourcing(
        self, product_name: str, marketplace: str = "US", limit: int = SUPPLIER_CLUE_LIMIT,
        refresh: bool = False, products: Optional[list[dict[str, Any]]] = None,
        products_is_demo: bool = False,
    ) -> dict[str, Any]:
        """FR-011 供应商寻源：只从 Amazon 商品详情页提取品牌 / 店铺线索。

        - 可传入竞品列表（products）复用已抓到的商品；否则用 Amazon 搜索前 N 个商品；
        - 上游商品来自内置样本（products_is_demo=True）时不生成任何线索 / 链接：样本 ASIN 不是真实商品号，拼出的链接必然 404；
        - 输出线索表：名称、类型（品牌 / 店铺）、Amazon 链接、出现在哪些商品、出现次数；
        - 不含报价、MOQ、联系方式；抓不到就返回空线索并说明原因，不编造。
        """
        demo_input = bool(products) and bool(products_is_demo)
        params = {
            "product_name": product_name, "marketplace": marketplace, "limit": limit,
            # 输入来源进缓存键：样本输入的空结果不能复用到真实输入，反之亦然
            "products_source": "provided_demo" if demo_input else ("provided" if products else "search"),
            # 链接口径变了（店铺行改为卖家 + 关键词搜索页，并新增 product_url）：旧盘缓存自动作废
            "clue_schema": 2,
        }

        def compute() -> dict[str, Any]:
            error = ""
            items: list[dict[str, Any]] = []
            if demo_input:
                error = "上游竞品来自内置样本数据（Amazon 实时抓取未成功），不据此生成供应商线索"
            elif products:
                items = [dict(p) for p in products]
            elif self.online:
                try:
                    base = self.search_products(product_name, marketplace, limit=24, refresh=refresh)
                    if base.get("is_demo"):
                        reason_match = re.search(r"暂不可用（(.+?)）", base.get("note") or "")
                        error = f"Amazon 商品列表暂不可用（{reason_match.group(1) if reason_match else '未取得真实商品列表'}）"
                    else:
                        items = list((base.get("data") or {}).get("products") or [])
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
            else:
                error = "离线模式（未抓取 Amazon 商品页）"

            rows, info = self._fetch_supplier_clues(items, marketplace, limit, keyword=product_name)
            data = {
                "product_name": product_name,
                "marketplace": marketplace,
                "clues": rows,
                "count": len(rows),
                "checked_products": info.get("checked", 0),
                "product_link_count": info.get("fallback", 0),
            }
            if rows:
                real = [c for c in rows if c.get("kind") != "商品"]
                note = (f"线索来自 Amazon 商品详情页（查看前 {info['checked']} 个商品）；仅含品牌 / 店铺名、链接与"
                        "出现在哪些商品，不含报价、MOQ 与联系方式，采购前请人工核实。")
                if info.get("detail_failed"):
                    note += f" 其中 {info['detail_failed']} 个商品详情页未取到店铺名，已用商品品牌或商品链接代替。"
                if info.get("fallback"):
                    note += (f" 另有 {info['fallback']} 个商品既未取到店铺名也未取到品牌，"
                             "以商品标题 + 商品链接列出（类型「商品」），点开后在卖家信息里查看真实卖家。")
                return envelope(data, source="Amazon 商品详情页（品牌 / 店铺线索）",
                                confidence=CONF_MEDIUM if real else CONF_LOW, is_demo=False, note=note)
            if demo_input:
                env = envelope(
                    data, source="Amazon 商品详情页（品牌 / 店铺线索）", confidence=CONF_LOW, is_demo=False,
                    note=("未生成品牌 / 店铺线索：本次竞品来自内置样本数据（Amazon 实时抓取未成功），"
                          "不据此生成品牌、店铺或商品链接；请恢复 Amazon 抓取后重试，或在下方手动录入真实报价。"),
                )
                env["_short_cache"] = True
                return env
            if not error:
                error = "商品详情页未解析到品牌 / 店铺线索"
            env = envelope(data, source="Amazon 商品详情页（品牌 / 店铺线索）", confidence=CONF_LOW,
                           is_demo=False, note=f"未取得品牌 / 店铺线索：{error}。可改用手动录入真实报价。")
            env["_short_cache"] = True
            return env

        return self._cached("supplier_sourcing", params, compute, refresh)

    # ---------- FR-012 综合评分 ----------

    def overall_score(
        self, *, keyword: str, need_score: float, trend_score: float, competition_score: float,
        profit_score: float, supply_score: float, refresh: bool = False,
    ) -> dict[str, Any]:
        params = {
            "keyword": keyword, "need_score": need_score, "trend_score": trend_score,
            "competition_score": competition_score, "profit_score": profit_score, "supply_score": supply_score,
        }

        def compute() -> dict[str, Any]:
            data = compute_overall(
                keyword=keyword, need_score=need_score, trend_score=trend_score,
                competition_score=competition_score, profit_score=profit_score, supply_score=supply_score,
            )
            return envelope(
                data,
                source="五维加权评分模型（需求 30% / 趋势 15% / 竞争 25% / 利润 20% / 供应链 10%）",
                confidence=CONF_MEDIUM,
                is_demo=False,
                note="维度得分为启发式估算（0–100），不是市场实测；权重与等级阈值见 FR-012。",
            )

        return self._cached("overall_score", params, compute, refresh, persist=False)

    # ---------- 辅助：默认成本价（未录入真实采购成本时的成本估算） ----------

    def default_cost_usd(self, keyword: str) -> float:
        """默认成本估算（USD）；不代表真实报价，可在结果页输入真实采购成本重算利润与综合分。"""
        return DEFAULT_COST_USD
