"""模块一 选品调研 —— 综合评分（FR-012）与维度得分推导。

五维权重：市场需求 30%、趋势 15%、竞争 25%、利润 20%、供应链 10%。
等级：>=80 A（强烈推荐）｜>=65 B（推荐）｜>=50 C（谨慎）｜<50 D（不建议）。
推荐动作：A/B → go，C → caution，D → abandon。
维度得分为启发式估算（0–100），证据随得分返回。
"""
from __future__ import annotations

import math
from typing import Any, Optional

from module1_research.common import clamp

WEIGHTS: dict[str, float] = {
    "demand": 0.30,
    "trend": 0.15,
    "competition": 0.25,
    "profit": 0.20,
    "supply": 0.10,
}
DIMENSION_LABELS: dict[str, str] = {
    "demand": "市场需求",
    "trend": "趋势",
    "competition": "竞争",
    "profit": "利润",
    "supply": "供应链",
}
NEUTRAL_SCORE = 50.0


def grade_for(score: float) -> tuple[str, str, str]:
    """返回 (等级, 等级说明, 推荐动作)。"""
    if score >= 80:
        return "A", "强烈推荐", "go"
    if score >= 65:
        return "B", "推荐", "go"
    if score >= 50:
        return "C", "谨慎", "caution"
    return "D", "不建议", "abandon"


def listing_quality_score(product: dict[str, Any]) -> int:
    """Listing 质量分（满分 100）：按可得维度加权 —— 标题长度、五点数量、图片/视频/A+、评分。

    搜索页抓不到五点/视频/A+ 时，这些维度不参与加权（不凭空扣分），只按可得维度折算。
    """
    components: list[tuple[float, float]] = []

    title = str(product.get("title") or "")
    t_len = len(title)
    title_score = 100.0 if t_len >= 100 else 75.0 if t_len >= 60 else 50.0 if t_len >= 30 else 25.0
    components.append((title_score, 0.30))

    bullets = product.get("bullets_count")
    if bullets is not None:
        components.append((min(100.0, float(bullets) * 20.0), 0.25))

    has_video = product.get("has_video")
    has_aplus = product.get("has_aplus")
    if has_video is not None or has_aplus is not None:
        media = (40.0 if product.get("has_image") else 0.0) + (30.0 if has_video else 0.0) + (30.0 if has_aplus else 0.0)
        components.append((media, 0.20))
    else:
        components.append((100.0 if product.get("has_image") else 0.0, 0.10))

    rating = product.get("rating")
    if rating is not None:
        r = float(rating)
        rating_score = 100.0 if r >= 4.5 else 85.0 if r >= 4.3 else 70.0 if r >= 4.0 else 50.0 if r >= 3.5 else 30.0
        components.append((rating_score, 0.25))

    total_weight = sum(w for _, w in components)
    score = sum(s * w for s, w in components) / total_weight if total_weight else 0.0
    return int(round(clamp(score)))


def compute_overall(
    *,
    keyword: str,
    need_score: float,
    trend_score: float,
    competition_score: float,
    profit_score: float,
    supply_score: float,
) -> dict[str, Any]:
    raw = {
        "demand": float(need_score),
        "trend": float(trend_score),
        "competition": float(competition_score),
        "profit": float(profit_score),
        "supply": float(supply_score),
    }
    breakdown: dict[str, dict[str, Any]] = {}
    total = 0.0
    for dim, weight in WEIGHTS.items():
        score = round(clamp(raw[dim]), 2)
        weighted = round(score * weight, 2)
        total += score * weight
        breakdown[dim] = {"label": DIMENSION_LABELS[dim], "score": score, "weight": weight, "weighted": weighted}
    overall = round(total, 2)
    grade, grade_label, recommendation = grade_for(overall)

    weakest = min(breakdown, key=lambda d: breakdown[d]["score"])
    strongest = max(breakdown, key=lambda d: breakdown[d]["score"])
    action_text = {
        "go": "可进入打样 / 供应商核验阶段，先小批量试单验证转化与评论。",
        "caution": "谨慎推进：先补齐最弱维度的信息（报价 / 评论 / 利润复算）再决定是否打样。",
        "abandon": "建议放弃或换品：当前数据下投入产出不划算。",
    }[recommendation]
    advice = (
        f"{grade_label}（{grade} 级，{overall} 分），建议动作 {recommendation}。"
        f"最强维度：{DIMENSION_LABELS[strongest]}（{breakdown[strongest]['score']}）；"
        f"最弱维度：{DIMENSION_LABELS[weakest]}（{breakdown[weakest]['score']}）。{action_text}"
    )
    return {
        "keyword": keyword,
        "overall_score": overall,
        "score_breakdown": breakdown,
        "grade": grade,
        "grade_label": grade_label,
        "recommendation": recommendation,
        "decision_advice": advice,
    }


def _missing(dim: str) -> dict[str, Any]:
    return {"score": NEUTRAL_SCORE, "evidence": f"缺少{DIMENSION_LABELS[dim]}阶段数据，按中性 {NEUTRAL_SCORE:g} 分计入（非实测结论）", "missing": True}


def derive_dimension_scores(
    *,
    overview: Optional[dict[str, Any]] = None,
    trend: Optional[dict[str, Any]] = None,
    competitors: Optional[dict[str, Any]] = None,
    profit: Optional[dict[str, Any]] = None,
    suppliers: Optional[dict[str, Any]] = None,
    target_margin: float = 25.0,
) -> dict[str, dict[str, Any]]:
    """由各阶段结果推导五维得分（0–100），每个得分附证据。"""
    out: dict[str, dict[str, Any]] = {}

    # 市场需求：Top 商品平均评论数的对数刻度（评论越多说明需求越旺）
    if overview and overview.get("reviews_stats"):
        avg_reviews = float(overview["reviews_stats"].get("avg", 0) or 0)
        score = clamp(20.0 + 20.0 * math.log10(1.0 + avg_reviews))
        out["demand"] = {
            "score": round(score, 2),
            "evidence": f"Top {overview.get('total_product_count', 0)} 商品平均评论数 {avg_reviews:.0f} → 20 + 20×log10(1+{avg_reviews:.0f}) = {round(score, 2)}",
            "missing": False,
        }
    else:
        out["demand"] = _missing("demand")

    # 趋势：上升 80–100，稳定 60，下行 20
    if trend and trend.get("direction"):
        direction = trend["direction"]
        growth = float(trend.get("growth", 0) or 0)
        if direction == "up":
            score = clamp(80.0 + min(20.0, max(0.0, growth * 0.8)))
            rule = f"方向 up：80 + min(20, 0.8×{growth}) = {round(score, 2)}"
        elif direction == "down":
            score = 20.0
            rule = "方向 down：基准 20 分"
        else:
            score = 60.0
            rule = "方向 stable：基准 60 分"
        out["trend"] = {"score": round(score, 2), "evidence": f"{rule}（前后半段均值变化 {growth}%）", "missing": False}
    else:
        out["trend"] = _missing("trend")

    # 竞争：CR5 品牌集中度越低越好；头部竞品均分越高越难打
    comp_list = (competitors or {}).get("competitors") or []
    if overview and overview.get("brand_concentration") is not None:
        cr = float(overview.get("brand_concentration", 0) or 0)
        top5 = comp_list[:5]
        ratings = [c["rating"] for c in top5 if c.get("rating") is not None]
        avg_top_rating = sum(ratings) / len(ratings) if ratings else 4.0
        score = clamp(100.0 - cr * 100.0 * 0.5 - max(0.0, avg_top_rating - 4.0) * 30.0, 10.0, 100.0)
        out["competition"] = {
            "score": round(score, 2),
            "evidence": (
                f"品牌集中度 CR5 {cr * 100:.1f}% → 扣 {cr * 100 * 0.5:.1f}；"
                f"Top5 竞品均分 {avg_top_rating:.2f} → 扣 {max(0.0, avg_top_rating - 4.0) * 30:.1f}；"
                f"得分 = 100 − 两项扣分 = {round(score, 2)}"
            ),
            "missing": False,
        }
    else:
        out["competition"] = _missing("competition")

    # 利润：利润率 ÷ 目标利润率 × 70，封顶 100
    if profit and profit.get("profit_margin") is not None:
        margin = float(profit["profit_margin"])
        target = float(target_margin) if target_margin else 25.0
        score = clamp(round(max(0.0, margin) / target * 70.0, 2))
        out["profit"] = {
            "score": score,
            "evidence": f"利润率 {margin}% ÷ 目标 {target}% × 70 = {score}（封顶 100）",
            "missing": False,
        }
    else:
        out["profit"] = _missing("profit")

    # 供应链：供应商数量 + 店铺评分
    sup_list = (suppliers or {}).get("suppliers") or []
    if sup_list:
        n = len(sup_list)
        ratings = [s["store_rating"] for s in sup_list if s.get("store_rating") is not None]
        avg_rating = sum(ratings) / len(ratings) if ratings else 4.0
        score = clamp(30.0 + 15.0 * n + 8.0 * avg_rating)
        out["supply"] = {
            "score": round(score, 2),
            "evidence": f"供应商 {n} 家 → 30 + 15×{n}；平均店铺评分 {avg_rating:.2f} → 8×{avg_rating:.2f}；合计 {round(score, 2)}（封顶 100）",
            "missing": False,
        }
    else:
        out["supply"] = _missing("supply")

    return out
