"""模块一 选品调研 —— 内置演示数据（真实抓取不可用时的兜底，全部标记 is_demo / 置信度 Low）。

同一个 (关键词, 站点) 生成的数据完全可复现（MD5 派生随机种子），便于验收与复算。
这些数据是演示口径，不代表真实市场。
"""
from __future__ import annotations

import hashlib
import math
import random
from datetime import date, datetime
from typing import Any, Optional

from module1_research.common import MARKETPLACES

# ---------------- 类目树（节点、BSR 基准线与规模均为估计值） ----------------

CATEGORY_TREE: list[dict[str, Any]] = [
    {
        "node_id": "home_kitchen", "name": "家居厨房 (Home & Kitchen)", "level": 0,
        "bsr_benchmark": 45000, "estimated_category_size": 1200000,
        "children": [
            {
                "node_id": "hk_pet", "name": "宠物用品 (Pet Supplies)", "level": 1,
                "bsr_benchmark": 28000, "estimated_category_size": 320000,
                "children": [
                    {
                        "node_id": "pet_feeders", "name": "喂食与饮水器 (Feeders & Waterers)", "level": 2,
                        "bsr_benchmark": 12000, "estimated_category_size": 48000,
                        "children": [
                            {"node_id": "pet_water_fountain", "name": "宠物饮水机 (Pet Water Fountains)", "level": 3,
                             "bsr_benchmark": 6500, "estimated_category_size": 8500, "children": []},
                            {"node_id": "pet_water_bowl", "name": "宠物饮水碗 (Pet Water Bowls)", "level": 3,
                             "bsr_benchmark": 9000, "estimated_category_size": 14000, "children": []},
                        ],
                    },
                    {
                        "node_id": "pet_beds", "name": "宠物窝垫 (Pet Beds)", "level": 2,
                        "bsr_benchmark": 18000, "estimated_category_size": 60000, "children": [],
                    },
                ],
            },
            {
                "node_id": "hk_storage", "name": "收纳整理 (Storage & Organization)", "level": 1,
                "bsr_benchmark": 35000, "estimated_category_size": 260000, "children": [],
            },
        ],
    },
    {
        "node_id": "sports_outdoors", "name": "运动户外 (Sports & Outdoors)", "level": 0,
        "bsr_benchmark": 60000, "estimated_category_size": 980000,
        "children": [
            {"node_id": "so_fitness", "name": "健身器材 (Exercise & Fitness)", "level": 1,
             "bsr_benchmark": 24000, "estimated_category_size": 180000, "children": []},
            {"node_id": "so_camping", "name": "露营装备 (Camping & Hiking)", "level": 1,
             "bsr_benchmark": 30000, "estimated_category_size": 150000, "children": []},
        ],
    },
    {
        "node_id": "beauty", "name": "美妆个护 (Beauty & Personal Care)", "level": 0,
        "bsr_benchmark": 40000, "estimated_category_size": 1500000,
        "children": [
            {"node_id": "beauty_skin", "name": "护肤 (Skin Care)", "level": 1,
             "bsr_benchmark": 20000, "estimated_category_size": 420000, "children": []},
            {"node_id": "beauty_hair", "name": "美发 (Hair Care)", "level": 1,
             "bsr_benchmark": 25000, "estimated_category_size": 310000, "children": []},
        ],
    },
]

# ---------------- 示例评论词表（按当前品类关键词生成，不绑定具体品类） ----------------

PRAISE_TEMPLATES = [
    "{kw}用了两周，{p}，整体满意",
    "收到的{kw}，{p}",
    "对比了几家才买的{kw}，{p}",
    "{kw}用了一周，{p}，会回购",
    "这次买的{kw}，{p}",
]
PRAISE_PHRASES = [
    "质量好", "做工扎实", "用起来很顺手", "性价比高",
    "和描述一致", "整体很满意", "比之前买的好用", "包装很用心",
]
PAIN_TEMPLATES = [
    "{kw}用了几天，{p}，有点失望",
    "收到的{kw}，{p}，退货麻烦",
    "{kw}用了不到一个月，{p}，不太推荐",
    "整体一般，{kw}{p}",
    "这次买的{kw}，{p}，不会回购",
]
PAIN_PHRASES = [
    "有瑕疵", "容易坏", "噪音大", "有异味", "做工粗糙",
    "和描述不符", "用起来不顺手", "有划痕", "配件不齐",
]

# 评论关键词兜底词库（中英文），用于摘要
PRAISE_KEYWORDS = {
    "静音": "静音", "quiet": "静音", "silent": "静音",
    "好清洗": "易清洗", "easy to clean": "易清洗", " dishwasher": "可机洗",
    "不漏水": "不漏水", "no leak": "不漏水", "leak-proof": "不漏水",
    "质量好": "质量好", "quality": "质量好", "durable": "耐用",
    "安装简单": "安装简单", "easy to set up": "安装简单", "easy to assemble": "安装简单",
    "宠物喜欢": "宠物喜欢", "cats love": "宠物喜欢", "dogs love": "宠物喜欢",
    "容量大": "容量大", "large capacity": "容量大",
    "省电": "省电", "energy": "省电",
    "好看": "外观好看", "cute": "外观好看",
    "出水顺畅": "出水顺畅", "smooth": "出水顺畅",
    # 通用词（各品类都适用）
    "做工": "做工扎实", "扎实": "做工扎实",
    "顺手": "使用顺手",
    "性价比": "性价比高",
    "描述一致": "与描述一致", "描述相符": "与描述一致",
    "满意": "整体满意",
    "比之前买的好用": "比之前好用",
    "包装很用心": "包装用心",
}
PAIN_KEYWORDS = {
    "漏水": "漏水", "leak": "漏水", "leaking": "漏水",
    "噪音": "噪音大", "noisy": "噪音大", "loud": "噪音大",
    "难清洗": "难清洗", "hard to clean": "难清洗", "difficult to clean": "难清洗",
    "容易坏": "容易坏", "broke": "容易坏", "stopped working": "水泵不工作",
    "水泵": "水泵不工作", "pump": "水泵不工作",
    "水量小": "水量小", "low flow": "水量小",
    "异味": "有异味", "smell": "有异味",
    "滤芯": "滤芯贵", "filter": "滤芯贵",
    "电源线": "电源线太短", "short cord": "电源线太短",
    "堵塞": "出水口堵塞", "clog": "出水口堵塞",
    # 通用词（各品类都适用）
    "瑕疵": "有瑕疵",
    "做工粗糙": "做工粗糙",
    "不符": "与描述不符",
    "不顺手": "使用不顺手",
    "划痕": "有划痕",
    "配件不齐": "配件不齐",
}
PAIN_ADVICE = {
    "漏水": "加强密封与防水检验，明确适用场景与质保条款",
    "噪音大": "定位噪声来源并优化结构，详情页标注实测噪音水平",
    "难清洗": "改为快拆结构并附清洗工具，减少清洁死角",
    "容易坏": "提高关键部件寿命抽检标准，明确质保条款",
    "水泵不工作": "核查水泵供应商批次一致性与老化测试",
    "水量小": "优化出水口口径与水泵扬程匹配",
    "有异味": "排查原材料与包装气味来源并增加除味工艺",
    "滤芯贵": "设计可换通用滤材，降低后期耗材成本",
    "电源线太短": "加长电源线或提供更长线材可选",
    "出水口堵塞": "增加可拆洗过滤网与防堵结构",
    # 通用词
    "有瑕疵": "加强出货前外观全检与包装防护，降低瑕疵率",
    "做工粗糙": "明确装配与外观工艺标准，加强来料及成品检验",
    "与描述不符": "按详情页描述逐项核对实物，避免图文不一致",
    "使用不顺手": "优化使用说明与结构设计，收集小批试用反馈",
    "有划痕": "改进包装与运输防护，出厂前增加外观检查",
    "配件不齐": "出货前按包装清单逐项核对配件，补齐缺件",
}


def _seed_rng(*parts: Any) -> random.Random:
    raw = "|".join(str(p) for p in parts)
    digest = hashlib.md5(raw.encode("utf-8")).hexdigest()
    return random.Random(int(digest[:12], 16))


def _stable_int(text: str, lo: int, hi: int) -> int:
    digest = hashlib.md5(text.encode("utf-8")).hexdigest()
    return lo + int(digest[:10], 16) % max(1, hi - lo + 1)


# ---------------- 商品（演示） ----------------

_BRANDS = ["PawHome", "PetFlow", "AquaTail", "乐宠", "萌宠优选", "CleanPet", "HydroPet", "小爪", "FurEver", "喵汪"]
_TITLE_MID = ["智能循环", "静音大容量", "无线自动", "不锈钢", "宠物专用", "便携折叠", "恒温过滤", "升级款"]
_TITLE_TAIL = ["家用", "猫咪狗狗通用", "台式", "落地式", "USB 供电", "可拆洗"]


def demo_products(keyword: str, marketplace: str = "US", count: int = 48) -> list[dict[str, Any]]:
    rng = _seed_rng("products", keyword, marketplace)
    domain = MARKETPLACES.get(marketplace, MARKETPLACES["US"])["domain"]
    brand_weights = [rng.uniform(0.4, 2.0) for _ in _BRANDS]
    base_price = 18.0 + rng.random() * 24.0  # 18–42 USD

    products: list[dict[str, Any]] = []
    for i in range(count):
        price = round(max(6.0, rng.gauss(base_price, base_price * 0.28)), 2)
        rating = round(min(5.0, max(3.4, rng.gauss(4.35, 0.28))), 1)
        review_count = int(min(9000, max(5, rng.lognormvariate(4.5, 1.0))))
        bsr = int(max(80, min(150000, 150000 / (review_count ** 0.5 + 1) * rng.uniform(0.6, 1.4))))
        estimated_sales = max(3, round(30000 / (bsr ** 0.5)))
        brand = rng.choices(_BRANDS, weights=brand_weights, k=1)[0]
        title = f"{keyword} {rng.choice(_TITLE_MID)} {rng.choice(_TITLE_TAIL)} {('第%d代' % (i % 4 + 1))}"
        asin = "B0" + hashlib.md5(f"{keyword}|{marketplace}|{i}".encode("utf-8")).hexdigest().upper()[:8]
        products.append({
            "asin": asin,
            "title": title,
            "price": price,
            "currency": "USD",
            "rating": rating,
            "review_count": review_count,
            "bsr": bsr,
            "estimated_sales": estimated_sales,
            "brand": brand,
            "image_url": "",
            "product_url": f"https://www.amazon.{domain}/dp/{asin}",
            "bullets_count": rng.randint(2, 5),
            "has_video": rng.random() < 0.40,
            "has_aplus": rng.random() < 0.35,
            "has_image": True,
            "is_real": False,
        })
    return products


# ---------------- 趋势（演示） ----------------

def demo_trend(keyword: str, marketplace: str = "US", timeframe: str = "12m") -> dict[str, Any]:
    rng = _seed_rng("trend", keyword, marketplace, timeframe)
    n = {"3m": 3, "6m": 6, "12m": 12, "5y": 24}.get(timeframe, 12)

    # 先按月初生成，再按月倒推月份标签
    today = date.today()
    labels: list[str] = []
    y, m = today.year, today.month
    for _ in range(n):
        labels.append(f"{y:04d}-{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    labels.reverse()

    def build(drift: float) -> list[float]:
        base = 48.0 + rng.random() * 8.0
        values = []
        for i in range(n):
            seasonal = 4.0 * math.sin((i % 12) / 12 * 2 * math.pi)
            noise = rng.uniform(-3.5, 3.5)
            values.append(round(max(5.0, min(100.0, base + drift * i + seasonal + noise)), 1))
        return values

    values = build(drift=rng.uniform(0.4, 1.3))
    # 内置月度序列只作链路样本：固定给温和上升 / 稳定走势，避免随机种子带出单向下行（真实抓取仍按原值判方向）
    from module1_research.crawlers import compute_direction, compute_growth, compute_peak_months

    if compute_direction(values) == "down":
        values = build(drift=abs(rng.uniform(0.5, 1.2)))
        if compute_direction(values) == "down":
            values = [round(v + i * 1.2, 1) for i, v in enumerate(values)]

    growth = compute_growth(values)
    direction = compute_direction(values)
    points = [(labels[i], values[i]) for i in range(n)]
    return {
        "direction": direction,
        "growth": growth,
        "yoy_growth": growth,
        "peak_months": compute_peak_months(points),
        "trend_data": [{"date": d, "value": v} for d, v in points],
        "source": "内置月度趋势序列",
        "confidence": "Low",
        "keyword": keyword,
        "marketplace": marketplace,
        "timeframe": timeframe,
    }


# ---------------- 评论（示例：按当前品类关键词生成） ----------------

def _kw_subject(keyword: str) -> str:
    """把品类关键词放进句子里；英文词后补一个空格，中文直接相接，空关键词用「这款」。"""
    kw = (keyword or "").strip() or "这款"
    return kw + (" " if all(ord(c) < 128 for c in kw) else "")


def demo_reviews(asins: list[str], max_reviews: int = 50, keyword: str = "") -> list[dict[str, Any]]:
    if not asins:
        return []
    rng = _seed_rng("reviews", keyword, *asins)
    kw = _kw_subject(keyword)
    out: list[dict[str, Any]] = []
    for i in range(max_reviews):
        star = rng.choices([1, 2, 3, 4, 5], weights=[8, 10, 12, 25, 45], k=1)[0]
        asin = rng.choice(asins)
        if star >= 4:
            text = rng.choice(PRAISE_TEMPLATES).format(kw=kw, p=rng.choice(PRAISE_PHRASES))
            if rng.random() < 0.5:
                extra = rng.choice(PRAISE_PHRASES)
                if extra not in text:
                    text += "，" + extra
        elif star == 3:
            text = rng.choice([
                "整体一般，{kw}{p}，但{p2}".format(kw=kw, p=rng.choice(PAIN_PHRASES), p2=rng.choice(PRAISE_PHRASES)),
                "凑合用，{kw}{p}，价格还算便宜".format(kw=kw, p=rng.choice(PAIN_PHRASES)),
                "{kw}中规中矩，{p}".format(kw=kw, p=rng.choice(PRAISE_PHRASES)),
            ])
        else:
            text = rng.choice(PAIN_TEMPLATES).format(kw=kw, p=rng.choice(PAIN_PHRASES))
            if rng.random() < 0.4:
                extra = rng.choice(PAIN_PHRASES)
                if extra not in text:
                    text += "，" + extra
        text = text.replace(" ，", "，")
        out.append({
            "asin": asin,
            "rating": float(star),
            "text": text,
            "date": f"2026-{rng.randint(1, 11):02d}-{rng.randint(1, 28):02d}",
        })
    return out


# ---------------- 关键词扩展（演示） ----------------

_ZH_SUFFIX = ["家用", "静音", "自动循环", "大容量", "无线", "不锈钢", "可拆洗", "智能", "宠物专用", "便携", "恒温", "过滤", "小型", "猫狗通用"]
_EN_SUFFIX = ["for cats", "for dogs", "quiet", "stainless steel", "large capacity", "automatic", "portable", "with filter", "wireless", "easy to clean"]


def demo_keyword_expansions(seed_keyword: str, max_keywords: int = 20) -> list[str]:
    is_ascii = all(ord(c) < 128 for c in seed_keyword)
    words = [seed_keyword]
    if is_ascii:
        for suffix in _EN_SUFFIX:
            words.append(f"{seed_keyword} {suffix}")
            if len(words) >= max_keywords:
                break
        words.append(f"best {seed_keyword}")
    else:
        for suffix in _ZH_SUFFIX:
            words.append(f"{seed_keyword}{suffix}")
            if len(words) >= max_keywords:
                break
        words.append(f"{seed_keyword} 推荐")
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for w in words:
        key = w.lower()
        if key not in seen:
            seen.add(key)
            out.append(w)
    return out[:max_keywords]
