"""FR-075 退货根因切分 / FR-076 退货率与低样本保护 / FR-085 服装尺码案例。

- 数量退货率 = 退货数量 ÷ 同口径履约数量；分母缺失标「未知」，不补 0；
- 低样本（履约件数 < LOW_SAMPLE_MIN）与未成熟观察期只降置信度，不得输出「质量问题」结论；
- 原因标签只是线索，根因必须结合评论原文 + 检验记录；一个差评不能归因整个供应商质量；
- 「偏小」查尺码表 / 实测 / 同尺码样本；「破损」查包装 / 运输 / 检验 / 批次；「不能用」查型号 / 适配 / 情境。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Optional

from core.money import ratio_pct
from module5_service.models import IMMATURE_WINDOW_DAYS, LOW_SAMPLE_MIN

_DIRECTION_MAP = {
    "偏小": ["尺码表 / 实测尺寸 / 同尺码样本"],
    "尺码": ["尺码表 / 实测尺寸 / 同尺码样本"],
    "破损": ["包装 / 运输 / 检验 / 批次"],
    "不能用": ["型号 / 适配 / 使用情境"],
    "不兼容": ["型号 / 适配 / 使用情境"],
    "不喜欢": ["买家偏好，不归因质量"],
}


def direction_for_reason(label: str) -> list[str]:
    return list(_DIRECTION_MAP.get(label, ["补充原因原文与证据，再做核查"]))


def return_rate_row(row: dict[str, Any], *, low_min: int = LOW_SAMPLE_MIN,
                    immature_days: int = IMMATURE_WINDOW_DAYS) -> dict[str, Any]:
    returned = row.get("returned_qty")
    fulfilled = row.get("fulfilled_qty")
    observed_days = row.get("observed_days")
    base = {
        "sku": row.get("sku"), "style": row.get("style"), "size": row.get("size"),
        "batch": row.get("batch"), "site": row.get("site"), "window": row.get("window"),
        "returned_qty": returned, "fulfilled_qty": fulfilled, "observed_days": observed_days,
    }
    if fulfilled is None or int(fulfilled) <= 0:
        base.update({
            "rate_pct": None, "rate_display": "未知", "status": "unknown", "confidence": "unknown",
            "flags": ["分母缺失"], "quality_verdict_allowed": False,
            "note": "分母缺失：退货率标「未知」，不补 0，也不得据此判断质量问题（RET-001 / RET-002）。",
        })
        return base

    rate = ratio_pct(int(returned or 0), int(fulfilled))
    flags: list[str] = []
    low = int(fulfilled) < low_min
    immature = observed_days is not None and int(observed_days) < immature_days
    if low:
        flags.append("低样本")
    if immature:
        flags.append("观察期未成熟")
    if low:
        confidence = "low_sample"
        note = (f"履约 {fulfilled} 件 < {low_min} 件，属低样本：只记录退货率，"
                "不得把短期波动判为商品质量问题（RET-002）。")
    elif immature:
        confidence = "immature"
        note = f"观察期 {observed_days} 天 < {immature_days} 天，未成熟：只记录，不判质量问题。"
    else:
        confidence = "ok"
        note = "样本充足：可进入根因分析，仍不把主题标签直接升格为质量结论。"
    base.update({
        "rate_pct": rate, "rate_display": f"{rate}%" if rate is not None else "未知",
        "status": "ok", "confidence": confidence, "flags": flags,
        "quality_verdict_allowed": not low and not immature, "note": note,
    })
    return base


def classroom_cases() -> list[dict[str, Any]]:
    """FR-076 课堂示例：甲 10/200=5%、乙 10/20=50%、丙 10/未知=未知。"""
    rows = [
        {"label": "甲", "sku": "TEE-BK-L", "size": "L", "returned_qty": 10, "fulfilled_qty": 200,
         "observed_days": 30},
        {"label": "乙", "sku": "TEE-BK-M", "size": "M", "returned_qty": 10, "fulfilled_qty": 20,
         "observed_days": 30},
        {"label": "丙", "sku": "TEE-BK-M", "size": "M", "returned_qty": 10, "fulfilled_qty": None,
         "observed_days": 30},
    ]
    out = []
    for r in rows:
        v = return_rate_row(r)
        v["label"] = r["label"]
        v["fraction"] = ("10 / 未知 " if r["fulfilled_qty"] is None else f"10 / {r['fulfilled_qty']}")
        out.append(v)
    return out


def return_rate_view(data: dict[str, Any]) -> dict[str, Any]:
    rows = [return_rate_row(r) for r in (data.get("fulfillment") or [])]
    return {
        "rows": rows,
        "classroom": classroom_cases(),
        "low_sample_min": LOW_SAMPLE_MIN,
        "immature_window_days": IMMATURE_WINDOW_DAYS,
        "note": ("同为 10 件退货，甲 10/200=5%、乙 10/20=50%、丙 10/未知=未知：分母口径不同，"
                 "结论不同；分母缺失不补 0。"),
    }


def _match_reviews(data: dict[str, Any], style: str, size: str, batch: str, site: str) -> list[dict[str, Any]]:
    out = []
    for rv in data.get("reviews") or []:
        if rv.get("style") != style:
            continue
        same_size = rv.get("size") == size
        same_slice = rv.get("batch") == batch and rv.get("site") == site
        if same_size and same_slice:
            out.append(rv)
        elif same_size and not rv.get("batch"):
            out.append(rv)
    return out


def _match_inspections(data: dict[str, Any], style: str, size: str, batch: str, site: str) -> list[dict[str, Any]]:
    return [ins for ins in (data.get("inspections") or [])
            if ins.get("style") == style and ins.get("size") == size
            and ins.get("batch") == batch and ins.get("site") == site]


def _reason_counts(data: dict[str, Any], style: str, size: str, batch: str, site: str,
                   case: Optional[dict[str, Any]] = None) -> dict[str, int]:
    if case and case.get("reason_breakdown"):
        return dict(case["reason_breakdown"])
    matched = [a for a in (data.get("returns_applications") or [])
               if a.get("style") == style and a.get("size") == size
               and a.get("batch") == batch and a.get("site") == site]
    return dict(Counter(a.get("reason_label") or "其他" for a in matched))


def root_cause_view(data: dict[str, Any], style: str = "TEE-BK") -> dict[str, Any]:
    case = (data.get("size_cases") or {}).get(style)
    rows = [r for r in (data.get("fulfillment") or []) if r.get("style") == style]
    slices: list[dict[str, Any]] = []
    for r in rows:
        rate = return_rate_row(r)
        reviews = _match_reviews(data, style, str(r.get("size")), str(r.get("batch")), str(r.get("site")))
        inspections = _match_inspections(data, style, str(r.get("size")), str(r.get("batch")), str(r.get("site")))
        reasons = _reason_counts(data, style, str(r.get("size")), str(r.get("batch")), str(r.get("site")),
                                 case if r.get("batch") == (case or {}).get("batch") else None)
        top_reason = max(reasons, key=reasons.get) if reasons else "未分类"
        directions = []
        for label in reasons:
            for d in direction_for_reason(label):
                if d not in directions:
                    directions.append(d)
        chain: list[str] = []
        for rv in reviews:
            chain.append(f"评论 {rv['review_id']}（{rv.get('rating')} 星）：{rv.get('text')}")
        for ins in inspections:
            measured = ins.get("measured") or {}
            if measured:
                chain.append(f"检验 {ins['inspection_id']}：实测 {measured}，结论「{ins.get('result')}」；{ins.get('note')}")
            else:
                chain.append(f"检验 {ins['inspection_id']}：结论「{ins.get('result')}」；{ins.get('note')}")
        if rate["status"] == "unknown":
            conclusion = "分母缺失，退货率未知：先补齐同款同尺码同窗口履约数量，不做根因结论。"
        elif not rate["quality_verdict_allowed"]:
            conclusion = (f"退货率 {rate['rate_display']}，但 {rate['flags'][0]}（履约 {r['fulfilled_qty']} 件 / "
                          f"观察 {r.get('observed_days')} 天）：不判为质量缺陷；"
                          f"当前线索指向「{top_reason}」，按方向补证据：" + "；".join(directions))
        else:
            conclusion = (f"退货率 {rate['rate_display']}，样本可用；线索指向「{top_reason}」，"
                          f"按方向核查：" + "；".join(directions) + "。结论仍以证据链为准，不直接归因供应商质量。")
        slices.append({
            "slice": f"{r.get('style')} / {r.get('size')} 码 / 批次 {r.get('batch')} / {r.get('site')} / {r.get('window')}",
            "rate": rate, "reasons": reasons, "top_reason": top_reason,
            "directions": directions, "evidence_chain": chain, "conclusion": conclusion,
            "review_ids": [rv["review_id"] for rv in reviews],
            "inspection_ids": [ins["inspection_id"] for ins in inspections],
        })
    return {
        "style": style,
        "slices": slices,
        "guards": [
            "按款式 / 尺码 / 批次 / 站点切分，与同口径履约样本比较",
            "看评论原文与检验记录，不只依赖原因标签",
            "不能从一个差评直接归因整个供应商质量",
            "不把主题标签直接升格为质量结论",
        ],
        "note": "根因切分输出的是证据链与进一步核查方向，不是最终质量判决。",
    }


def _size_verdict(rate: dict[str, Any], chart: dict[str, Any], measured: dict[str, Any],
                  low_min: int) -> tuple[bool, dict[str, Any]]:
    chest = measured.get("chest_cm")
    length = measured.get("length_cm")
    tol = float(chart.get("tolerance_cm") or 0)
    cmin, cmax = float(chart["chest_cm_min"]), float(chart["chest_cm_max"])
    details = []
    out_of_tol = False
    if chest is not None:
        below = cmin - float(chest)
        within = (cmin - tol) <= float(chest) <= (cmax + tol)
        out_of_tol = out_of_tol or not within
        details.append({
            "item": "胸围", "chart": f"{cmin:g}–{cmax:g} cm（容差 ±{tol:g} cm）",
            "measured": f"{chest} cm",
            "deviation": f"低于下限 {below:g} cm" if below > 0 else ("高于上限" if float(chest) > cmax else "在范围内"),
            "within_tolerance": within,
        })
    if length is not None:
        tgt = float(chart["length_cm"])
        diff = float(length) - tgt
        within = abs(diff) <= tol
        out_of_tol = out_of_tol or not within
        details.append({
            "item": "衣长", "chart": f"{tgt:g} cm（容差 ±{tol:g} cm）",
            "measured": f"{length} cm",
            "deviation": f"偏差 {diff:+g} cm",
            "within_tolerance": within,
        })
    return out_of_tol, {"checks": details, "out_of_tolerance": out_of_tol, "tolerance_cm": tol}


def apparel_case_view(data: dict[str, Any], style: str = "TEE-BK") -> dict[str, Any]:
    case = (data.get("size_cases") or {}).get(style)
    if not case:
        raise KeyError(f"未知服装尺码案例：{style}")
    rate = return_rate_row({
        "sku": f"{style}-{case.get('size')}", "style": style, "size": case.get("size"),
        "batch": case.get("batch"), "site": case.get("site"), "window": case.get("window"),
        "returned_qty": case.get("returned_qty"), "fulfilled_qty": case.get("fulfilled_qty"),
        "observed_days": 30,
    })
    chart = case.get("chart") or {}
    measured = case.get("measured") or {}
    out_of_tol, size_check = _size_verdict(rate, chart, measured, LOW_SAMPLE_MIN)
    reasons = case.get("reason_breakdown") or {}
    top_reason = max(reasons, key=reasons.get) if reasons else "未分类"
    chart_version_ok = str(case.get("size_chart_version")) == str(chart.get("version"))
    desc_version_ok = str(case.get("description_version")) == f"desc-{case.get('size_chart_version')}"
    review_map = {rv["review_id"]: rv for rv in (data.get("reviews") or [])}
    reviews = [review_map[i] for i in case.get("reviews", []) if i in review_map]

    parts: list[str] = []
    if rate["status"] == "unknown":
        parts.append("分母缺失，退货率未知，先补同口径履约件数")
    else:
        parts.append(f"同款同尺码（{style} {case.get('size')} 码）履约 {case.get('fulfilled_qty')} 件、"
                     f"退货 {case.get('returned_qty')} 件，退货率 {rate['rate_display']}")
        if not rate["quality_verdict_allowed"]:
            parts.append(f"履约 {case.get('fulfilled_qty')} 件 < {LOW_SAMPLE_MIN} 件（低样本），不判为质量缺陷")
    if top_reason in ("偏小", "尺码"):
        if out_of_tol:
            parts.append(f"实测与尺码表 v2 不一致（{size_check['checks'][0]['deviation']}，超出 ±{size_check['tolerance_cm']:g} cm 容差），"
                         "疑似尺码表 / 实物偏差")
        else:
            parts.append("实测尺寸在尺码表容差范围内，暂不支持尺码表错误")
        if not desc_version_ok:
            parts.append("描述版本与尺码表版本不一致，需核对 Listing")
    elif top_reason == "破损":
        parts.append("原因标签以「破损」为主，评论原文出现包装破损描述，线索指向包装 / 运输 / 批次，不直接归因供应商质量")
    else:
        parts.append(f"主因标签「{top_reason}」，按对应方向补证据")

    verdict = "；".join(parts)
    evidence_card = {
        "required": list(case.get("evidence_card") or []),
        "not_required": list(case.get("not_required") or []),
        "note": "「纺织取证卡」只收集完成业务所需的最少信息，不索要身份证、私人住址等无关个人数据。",
    }
    return {
        "style": style,
        "name": case.get("name"),
        "size": case.get("size"),
        "batch": case.get("batch"),
        "window": case.get("window"),
        "rate": rate,
        "chart": chart,
        "measured": measured,
        "size_check": size_check,
        "version_check": {
            "size_chart_version": case.get("size_chart_version"),
            "chart_version": chart.get("version"),
            "chart_version_ok": chart_version_ok,
            "description_version": case.get("description_version"),
            "expected_description_version": f"desc-{case.get('size_chart_version')}",
            "description_version_ok": desc_version_ok,
        },
        "reason_breakdown": reasons,
        "top_reason": top_reason,
        "reviews": reviews,
        "verdict": verdict,
        "quality_defect_concluded": False,
        "low_sample": not rate["quality_verdict_allowed"] and rate["status"] == "ok",
        "evidence_card": evidence_card,
        "listing_change": {
            "auto_apply": False,
            "requires": "运营审批",
            "note": "修改尺码表或 Listing 描述需运营审批，不能自动批改整店商品。",
        },
        "note": "买家偏好（如「不喜欢」）不直接判为质量缺陷；结论以同口径样本 + 检验 + 尺码表版本为准。",
    }
