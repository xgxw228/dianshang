"""模块四 广告与经营 —— 漏斗指标 / 加权合计 / 归因窗口与币种分组（FR-057~059，ADS-001/002）。"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterable, Optional

from core.money import ratio, ratio_pct

# 零分母时必须返回 None 的指标及其分母说明（不输出 0% / 无穷大）
DENOMINATOR_LABELS = {
    "ctr": "曝光",
    "cpc": "点击",
    "cvr": "点击",
    "acos": "归因销售",
    "roas": "花费",
}


def funnel_metrics(
    impressions: int,
    clicks: int,
    attributed_orders: int,
    spend_cents: int,
    attributed_sales_cents: int,
) -> dict[str, Any]:
    """FR-057 流量漏斗：CTR=Σ点击÷Σ曝光；CVR=Σ订单÷Σ点击；CPC=Σ花费÷Σ点击；
    ACOS=Σ花费÷Σ归因销售；ROAS=Σ归因销售÷Σ花费。分母 ≤ 0 → None。"""
    ctr = ratio_pct(clicks, impressions)
    cpc = ratio(spend_cents, clicks * 100, digits="0.01") if clicks > 0 else None
    cvr = ratio_pct(attributed_orders, clicks)
    acos = ratio_pct(spend_cents, attributed_sales_cents)
    roas = ratio(attributed_sales_cents, spend_cents, digits="0.01") if spend_cents > 0 else None
    values = {"ctr": ctr, "cpc": cpc, "cvr": cvr, "acos": acos, "roas": roas}
    null_flags = [k for k, v in values.items() if v is None]
    return {
        "impressions": impressions,
        "clicks": clicks,
        "attributed_orders": attributed_orders,
        "spend_cents": spend_cents,
        "attributed_sales_cents": attributed_sales_cents,
        "ctr": ctr,
        "cpc": cpc,
        "cvr": cvr,
        "acos": acos,
        "roas": roas,
        "null_flags": null_flags,
        "null_note": (
            "分母为 0 → " + "、".join(k.upper() for k in null_flags) + " 返回 null（不写 0% 或无穷大）"
            if null_flags else ""
        ),
    }


def _sum_facts(facts: Iterable[Any]) -> dict[str, int]:
    agg = {"impressions": 0, "clicks": 0, "attributed_orders": 0, "spend_cents": 0,
           "attributed_sales_cents": 0}
    for f in facts:
        for k in agg:
            agg[k] += int(getattr(f, k))
    return agg


def _window_maturity(latest_business_date: str, window_days: int, cutoff: str) -> tuple[str, str]:
    """观察截点是否已覆盖完整归因窗口；返回 (状态, 说明)。"""
    if not cutoff:
        return "未知", "未记录观察截点：不判断窗口是否成熟，不据此下结论"
    try:
        d = date.fromisoformat(latest_business_date)
        c = date.fromisoformat(cutoff)
    except ValueError:
        return "未知", f"日期格式无法解析（业务日 {latest_business_date}，截点 {cutoff}）"
    mature_on = d + timedelta(days=window_days)
    if c >= mature_on:
        return "已成熟", f"观察截点 {cutoff} ≥ 最晚业务日 {latest_business_date} + {window_days} 天（{mature_on.isoformat()}）"
    return ("未成熟", f"观察截点 {cutoff} 未满 {window_days} 天窗口（需到 {mature_on.isoformat()}）："
                    "不急下结论，记录观察截点")


def group_facts(facts: list[Any]) -> dict[str, Any]:
    """FR-059 按「币种 + 归因窗口」分组；缺失币种/窗口的事实进入 blocked，并记录观察截点。

    同组内先汇总金额再算指标（FR-058）。
    """
    buckets: dict[tuple[str, int], list[Any]] = {}
    blocked: list[dict[str, Any]] = []
    for f in facts:
        currency = (getattr(f, "currency", "") or "").strip()
        window = getattr(f, "attribution_window_days", None)
        cutoff = getattr(f, "observation_cutoff", "") or ""
        if not currency:
            blocked.append({"fact_id": f.fact_id, "reason": "币种缺失：阻断金额分析（USD 与 CNY 等不同币种不相加）",
                            "observation_cutoff": cutoff or "未记录"})
            continue
        if not window or int(window) <= 0:
            blocked.append({"fact_id": f.fact_id, "reason": "归因窗口缺失：阻断金额分析（7 天与 14 天归因分开，未满窗口不急下结论）",
                            "observation_cutoff": cutoff or "未记录"})
            continue
        buckets.setdefault((currency, int(window)), []).append(f)

    groups: list[dict[str, Any]] = []
    for (currency, window), rows in sorted(buckets.items()):
        sums = _sum_facts(rows)
        metrics = funnel_metrics(
            sums["impressions"], sums["clicks"], sums["attributed_orders"],
            sums["spend_cents"], sums["attributed_sales_cents"],
        )
        latest = max((r.business_date for r in rows), default="")
        cutoff = max((r.observation_cutoff for r in rows if r.observation_cutoff), default="")
        maturity, maturity_note = _window_maturity(latest, window, cutoff)
        row_acoses = [
            ratio_pct(r.spend_cents, r.attributed_sales_cents) if r.attributed_sales_cents > 0 else None
            for r in rows
        ]
        valid = [a for a in row_acoses if a is not None]
        naive_avg = round(sum(valid) / len(valid), 2) if valid else None
        groups.append({
            "currency": currency,
            "attribution_window_days": window,
            "fact_count": len(rows),
            "fact_ids": [r.fact_id for r in rows],
            "totals": sums,
            "metrics": metrics,
            "weighted_acos": metrics["acos"],
            "naive_row_avg_acos": naive_avg,
            "row_acoses": row_acoses,
            "weighted_note": ("先加金额再相除（权重来自归因销售），不是各行 ACOS 的算术平均"
                              if len([a for a in row_acoses if a is not None]) > 1 else ""),
            "latest_business_date": latest,
            "observation_cutoff": cutoff or "未记录",
            "maturity": maturity,
            "maturity_note": maturity_note,
        })
    return {
        "groups": groups,
        "blocked": blocked,
        "blocked_count": len(blocked),
        "note": "分组键 = 币种 + 归因窗口；不同币种/不同窗口分别看，不合并成一个 ACOS",
    }


def weighted_across_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """FR-058 两行/多行合计：先加金额再相除，同时给出「行均值（错误示例）」作对比。

    没有共同币种与归因窗口时 aggregate 返回 None，不给单一 ACOS。
    """
    currencies = {(r.get("currency") or "").strip() for r in rows}
    windows = {r.get("attribution_window_days") for r in rows}
    if not rows:
        return {"aggregate": None, "naive_row_avg_acos": None, "blocked_reason": "无数据行"}
    if "" in currencies:
        return {"aggregate": None, "naive_row_avg_acos": None,
                "blocked_reason": "存在币种缺失的行：阻断合计（记录观察截点）"}
    if None in windows or 0 in windows or any((w or 0) <= 0 for w in windows):
        return {"aggregate": None, "naive_row_avg_acos": None,
                "blocked_reason": "存在归因窗口缺失的行：阻断合计（记录观察截点）"}
    if len(currencies) > 1:
        return {"aggregate": None, "naive_row_avg_acos": None,
                "blocked_reason": f"存在多个币种 {sorted(currencies)}：不能聚合成一个 ACOS"}
    if len(windows) > 1:
        return {"aggregate": None, "naive_row_avg_acos": None,
                "blocked_reason": f"存在多个归因窗口 {sorted(windows)} 天：7 天与 14 天归因分开，不能聚合成一个 ACOS"}

    total_spend = sum(int(r.get("spend_cents", 0)) for r in rows)
    total_sales = sum(int(r.get("attributed_sales_cents", 0)) for r in rows)
    aggregate_acos = ratio_pct(total_spend, total_sales)
    row_acoses = [
        ratio_pct(r.get("spend_cents", 0), r.get("attributed_sales_cents", 0))
        if r.get("attributed_sales_cents", 0) > 0 else None
        for r in rows
    ]
    valid = [a for a in row_acoses if a is not None]
    naive_avg = round(sum(valid) / len(valid), 2) if valid else None
    return {
        "aggregate": {
            "currency": next(iter(currencies)),
            "attribution_window_days": next(iter(windows)),
            "spend_cents": total_spend,
            "attributed_sales_cents": total_sales,
            "acos": aggregate_acos,
        },
        "naive_row_avg_acos": naive_avg,
        "row_acoses": row_acoses,
        "blocked_reason": None,
        "note": "正确合计 = Σ花费 ÷ Σ归因销售；行均值 = 各行 ACOS 算术平均，本示例用于说明为什么不能用行均值",
    }


def metric_result(
    dimension: str,
    group_key: Any,
    *,
    funnel: dict[str, Any],
    currency: str = "",
    attribution_window_days: Optional[int] = None,
    row_count: int = 0,
    facts_scope: str = "",
) -> dict[str, Any]:
    """把漏斗结果整理成 14.1.4「广告指标结果」对象。"""
    return {
        "dimension": dimension,
        "group_key": group_key,
        "currency": currency,
        "attribution_window_days": attribution_window_days,
        "ctr": funnel["ctr"],
        "cpc": funnel["cpc"],
        "cvr": funnel["cvr"],
        "acos": funnel["acos"],
        "roas": funnel["roas"],
        "null_flag": bool(funnel["null_flags"]),
        "null_flags": funnel["null_flags"],
        "row_count": row_count,
        "facts_scope": facts_scope,
    }
