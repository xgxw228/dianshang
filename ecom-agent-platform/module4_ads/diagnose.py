"""模块四 广告与经营 —— 维度读取 / 异常下钻 / 诊断方向（FR-060~062）。"""
from __future__ import annotations

from typing import Any, Iterable, Optional

from module4_ads.metrics import funnel_metrics, metric_result

DIMENSION_FIELDS = {
    "keywords": "keyword_text",
    "search-terms": "search_term",
    "placement": "placement",
}

DIMENSION_LABELS = {
    "keywords": "关键词",
    "search-terms": "搜索词",
    "placement": "广告位",
}

DIMENSION_NOTES = {
    "keywords": "关键词是投放目标；自动投放行 keyword_text 为 null，不拿活动名填充",
    "search-terms": "搜索词是买家实际输入；为空即「无搜索词」，不拿活动名或关键词填充",
    "placement": "广告位是展示位置；未回传时保持 null，不归到某个默认位置",
}


def filter_facts(
    facts: Iterable[Any],
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    sku: Optional[str] = None,
    window_days: Optional[int] = None,
    currency: Optional[str] = None,
) -> list[Any]:
    """统一筛选条件（下钻与维度读取共用，保证「保持原筛选条件」）。"""
    out = []
    for f in facts:
        if date_from and f.business_date < date_from:
            continue
        if date_to and f.business_date > date_to:
            continue
        if store_id and f.store_id != store_id:
            continue
        if campaign_id and f.campaign_id != campaign_id:
            continue
        if sku and f.sku != sku:
            continue
        if window_days is not None and f.attribution_window_days != window_days:
            continue
        if currency and f.currency != currency:
            continue
        out.append(f)
    return out


def _sum_rows(rows: list[Any]) -> dict[str, int]:
    agg = {"impressions": 0, "clicks": 0, "attributed_orders": 0, "spend_cents": 0,
           "attributed_sales_cents": 0}
    for f in rows:
        for k in agg:
            agg[k] += int(getattr(f, k))
    return agg


def _group_key_label(dimension: str, value: Optional[str]) -> tuple[Any, str]:
    """维度值为空时保留 null，并给明确标签（绝不用活动名/关键词顶替）。"""
    if value is not None and str(value).strip() != "":
        return value, value
    if dimension == "keywords":
        return None, "自动投放（关键词为 null，不拿活动名填充）"
    if dimension == "search-terms":
        return None, "搜索词为空（不拿活动名/关键词填充）"
    return None, "广告位为 null（未回传，不归默认位置）"


def dimension_rows(
    facts: Iterable[Any],
    dimension: str,
    *,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    campaign_id: Optional[str] = None,
    sku: Optional[str] = None,
    window_days: Optional[int] = None,
    currency: Optional[str] = None,
) -> dict[str, Any]:
    """FR-060：按 keywords / search-terms / placement 读取日事实并按维度汇总指标。"""
    if dimension not in DIMENSION_FIELDS:
        raise ValueError(f"维度只支持 keywords / search-terms / placement，收到：{dimension}")
    field = DIMENSION_FIELDS[dimension]
    scoped = filter_facts(
        facts, date_from=date_from, date_to=date_to, store_id=store_id,
        campaign_id=campaign_id, sku=sku, window_days=window_days, currency=currency,
    )
    buckets: dict[tuple[Optional[str], str, int], list[Any]] = {}
    blocked: list[dict[str, Any]] = []
    for f in scoped:
        if not (f.currency or "").strip():
            blocked.append({"fact_id": f.fact_id, "reason": "币种缺失：阻断金额分析",
                            "observation_cutoff": f.observation_cutoff or "未记录"})
            continue
        if not f.attribution_window_days or f.attribution_window_days <= 0:
            blocked.append({"fact_id": f.fact_id, "reason": "归因窗口缺失：阻断金额分析",
                            "observation_cutoff": f.observation_cutoff or "未记录"})
            continue
        value = getattr(f, field)
        buckets.setdefault((value, f.currency, int(f.attribution_window_days)), []).append(f)

    rows: list[dict[str, Any]] = []
    for (value, ccy, win), group in buckets.items():
        sums = _sum_rows(group)
        funnel = funnel_metrics(sums["impressions"], sums["clicks"], sums["attributed_orders"],
                                sums["spend_cents"], sums["attributed_sales_cents"])
        key, label = _group_key_label(dimension, value)
        mr = metric_result(dimension, key, funnel=funnel, currency=ccy,
                           attribution_window_days=win, row_count=len(group),
                           facts_scope=f"{dimension} | {ccy} | {win}d")
        rows.append({
            "dimension": dimension,
            "dimension_label": DIMENSION_LABELS[dimension],
            "group_key": key,
            "group_label": label,
            "currency": ccy,
            "attribution_window_days": win,
            "fact_count": len(group),
            "fact_ids": [g.fact_id for g in group],
            "facts": [g.to_dict() for g in group],
            "funnel": funnel,
            "metrics": mr,
            "diagnosis": diagnose(funnel),
        })
    # 没有点击的排前面（异常优先），其次花费高的在前；空值键稳定排序
    rows.sort(key=lambda r: (r["funnel"]["clicks"] != 0, -(r["funnel"]["spend_cents"])))
    return {
        "dimension": dimension,
        "dimension_label": DIMENSION_LABELS[dimension],
        "note": DIMENSION_NOTES[dimension],
        "rows": rows,
        "blocked": blocked,
        "blocked_count": len(blocked),
        "scanned_facts": len(scoped),
        "filters": _filters_dict(date_from, date_to, store_id, campaign_id, sku, window_days, currency),
    }


def _filters_dict(date_from, date_to, store_id, campaign_id, sku, window_days, currency) -> dict:
    return {
        "date_from": date_from, "date_to": date_to, "store_id": store_id,
        "campaign_id": campaign_id, "sku": sku, "window_days": window_days, "currency": currency,
    }


def drill_down(
    facts: list[Any],
    *,
    campaign_id: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    store_id: Optional[str] = None,
    sku: Optional[str] = None,
    window_days: Optional[int] = None,
    currency: Optional[str] = None,
    levels: tuple[str, ...] = ("keywords", "search-terms", "placement"),
) -> dict[str, Any]:
    """FR-061：从异常活动逐级下钻到关键词/搜索词/广告位，全程保持原筛选条件。

    - 下钻只用同一批日事实明细重新分组，不把上一层汇总与明细相加（不重复累计）；
    - 跳出口径范围（如全店历史）的事实单独计数，不能用来解释原汇总。
    """
    scoped = filter_facts(
        facts, date_from=date_from, date_to=date_to, store_id=store_id,
        campaign_id=campaign_id, sku=sku, window_days=window_days, currency=currency,
    )
    same_campaign = [f for f in facts if (campaign_id is None or f.campaign_id == campaign_id)]
    scoped_ids = {id(f) for f in scoped}
    outside = [f for f in same_campaign if id(f) not in scoped_ids]
    sums = _sum_rows(scoped)
    scope_funnel = funnel_metrics(sums["impressions"], sums["clicks"], sums["attributed_orders"],
                                  sums["spend_cents"], sums["attributed_sales_cents"])
    level_views: dict[str, Any] = {}
    for lv in levels:
        level_views[lv] = dimension_rows(
            scoped, lv, date_from=None, date_to=None, store_id=None, campaign_id=None,
            sku=None, window_days=None, currency=None,
        )
    return {
        "filters": _filters_dict(date_from, date_to, store_id, campaign_id, sku, window_days, currency),
        "preserved_note": "下钻保持原日期、店铺、活动、SKU、币种与归因窗口；每层只用同一批明细重新分组，不与上层汇总重复累计",
        "scope_summary": {
            "fact_count": len(scoped),
            "metrics": scope_funnel,
            "diagnosis": diagnose(scope_funnel),
        },
        "levels": level_views,
        "excluded_facts_outside_filters": len(outside),
        "excluded_note": (
            f"有 {len(outside)} 条同活动事实不在原筛选条件内（如其他日期/店铺/SKU/窗口）："
            "若把它们并进来会变成更大范围明细，不能解释原汇总"
            if outside else "无超出原筛选条件的事实"
        ),
    }


def diagnose(funnel: dict[str, Any]) -> dict[str, Any]:
    """FR-062：按漏斗环节给「调查方向 + 下一步取数清单」，不是因果结论。"""
    impressions = funnel.get("impressions", 0)
    clicks = funnel.get("clicks", 0)
    orders = funnel.get("attributed_orders", 0)
    if impressions <= 0:
        stage = "无曝光"
        directions = ["查资格（listing 状态、广告审核、投放资格）", "查出价", "查预算与投放时段", "查需求（搜索量、季节）"]
        next_data = ["listing 状态与广告审核结果", "当前出价与建议出价", "日预算与投放时段设置", "关键词/类目搜索量"]
    elif clicks <= 0:
        stage = "有曝光无点击"
        directions = ["查相关性（关键词与商品匹配）", "查创意（主图、标题、价格展示）", "查位置（广告位与竞价排名）"]
        next_data = ["关键词与商品标题/属性匹配度", "主图与标题 A/B 素材", "广告位与平均排名", "同曝光量级同行 CTR 参考"]
    elif orders <= 0:
        stage = "有点击无转化"
        directions = ["查页面（详情页信息、评价）", "查价格（定价、运费、促销）", "查库存（可售/断货）", "查适配（规格、型号、人群）"]
        next_data = ["详情页与评论原文", "竞品价格与运费", "可售库存与断货日期", "搜索词与商品适配度"]
    else:
        stage = "各环节均有量"
        directions = ["看效率指标（ACOS/ROAS/CPC）并回到利润口径", "核对归因窗口是否成熟与样本量是否足够"]
        next_data = ["贡献利润口径的广告前贡献率", "归因窗口观察截点", "同窗口同行样本量"]

    notes = ["诊断是「调查方向」，不是因果结论；现有样本不足以武断定因。"]
    if clicks < 20 or orders <= 0:
        notes.append("少点击/零订单：可因预算上限暂停以控制风险，但不能声称已证实无效（ADS-002）")
    return {
        "stage": stage,
        "directions": directions,
        "next_data": next_data,
        "caveat": notes[0],
        "notes": notes,
    }
