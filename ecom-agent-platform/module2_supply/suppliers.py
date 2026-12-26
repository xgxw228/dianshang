"""模块二 —— 供应商合规过滤与加权评分（FR-024 / FR-025 / FR-026，9.2.2）。

- 合规硬过滤：compliance ≠ "ok" 直接剔除，不进评分
- 权重：价格 40% / 交期 30% / 质量 20% / MOQ 10%
- 各维度归一化（最优者 100，其余按比例折算）；有质量备注 → 质量分 100 → 60
- 按综合得分降序
"""
from __future__ import annotations

from typing import Optional

from module2_supply.models import Supplier

WEIGHTS = {"price": 0.40, "lead_time": 0.30, "quality": 0.20, "moq": 0.10}


def filter_compliant(suppliers: list[Supplier]) -> tuple[list[Supplier], list[Supplier]]:
    kept = [s for s in suppliers if s.compliance == "ok"]
    excluded = [s for s in suppliers if s.compliance != "ok"]
    return kept, excluded


def rank_suppliers(suppliers: list[Supplier]) -> dict:
    kept, excluded = filter_compliant(suppliers)
    excluded_rows = [{"supplier_id": s.supplier_id, "name": s.name, "compliance": s.compliance} for s in excluded]
    if not kept:
        return {"ranked": [], "excluded": excluded_rows, "reason": "无合规供应商（compliance ≠ ok 全部剔除）"}

    min_price = min(s.price for s in kept)
    min_lead = min(s.lead_time_days for s in kept)
    min_moq = min(s.moq for s in kept)

    ranked = []
    for s in kept:
        dims = {
            "price": round(min_price / s.price * 100, 2) if s.price > 0 else 0.0,
            "lead_time": round(min_lead / s.lead_time_days * 100, 2) if s.lead_time_days > 0 else 0.0,
            "quality": 60.0 if s.quality_note else 100.0,
            "moq": round(min_moq / s.moq * 100, 2) if s.moq > 0 else 0.0,
        }
        total = round(
            WEIGHTS["price"] * dims["price"]
            + WEIGHTS["lead_time"] * dims["lead_time"]
            + WEIGHTS["quality"] * dims["quality"]
            + WEIGHTS["moq"] * dims["moq"],
            2,
        )
        ranked.append({
            "supplier_id": s.supplier_id,
            "name": s.name,
            "price": s.price,
            "lead_time_days": s.lead_time_days,
            "moq": s.moq,
            "compliance": s.compliance,
            "quality_note": s.quality_note,
            "dimension_scores": dims,
            "score": total,
        })

    ranked.sort(key=lambda r: (-r["score"], r["supplier_id"]))
    return {"ranked": ranked, "excluded": excluded_rows, "reason": ""}


def build_recommendation(ranked: list[dict], excluded: list[dict]) -> dict:
    """FR-026 推荐理由：胜者价高但交期短时，点明「降缺货风险」的取舍。"""
    if not ranked:
        return {"supplier": None, "reason": "无合规供应商，无法推荐"}

    best = ranked[0]
    cheapest = min(ranked, key=lambda r: r["price"])
    fastest = min(ranked, key=lambda r: r["lead_time_days"])
    parts = [f"推荐 {best['name']}（{best['supplier_id']}）：综合得分 {best['score']} 排第 1"]

    if best["price"] > cheapest["price"]:
        diff = round(best["price"] - cheapest["price"], 2)
        pct = diff / cheapest["price"] * 100 if cheapest["price"] else 0.0
        msg = (f"单价 ¥{best['price']:g} 不是最低（最低是 {cheapest['name']} ¥{cheapest['price']:g}，"
               f"高 ¥{diff:g}，约 {pct:.1f}%）")
        if best["lead_time_days"] == fastest["lead_time_days"]:
            faster_by = cheapest["lead_time_days"] - best["lead_time_days"]
            msg += (f"，但交期 {best['lead_time_days']} 天是最短的（比最低价那家快 {faster_by} 天）——"
                    f"属于「多花单价换更短交期、降缺货风险」的取舍")
        else:
            d = best["dimension_scores"]
            msg += (f"；交期 {best['lead_time_days']} 天也不是最短（最短是 {fastest['name']} {fastest['lead_time_days']} 天），"
                    f"胜在综合均衡：价格 {d['price']} / 交期 {d['lead_time']} / 质量 {d['quality']} / MOQ {d['moq']}，"
                    f"按 40/30/20/10 加权后总分仍最高")
        parts.append(msg)
    elif best["lead_time_days"] == fastest["lead_time_days"]:
        parts.append("价格与交期均为最优")

    if best.get("quality_note"):
        parts.append(f"质量备注：{best['quality_note']}")
    if len(ranked) > 1:
        second = ranked[1]
        parts.append(f"第 2 名 {second['name']} 得分 {second['score']}，落后 {round(best['score'] - second['score'], 2)} 分")
    if excluded:
        ids = "、".join(f"{e['supplier_id']}（compliance={e['compliance']}）" for e in excluded)
        parts.append(f"另有 {len(excluded)} 家被合规硬过滤：{ids}")

    return {"supplier": best, "reason": "；".join(parts) + "。"}
