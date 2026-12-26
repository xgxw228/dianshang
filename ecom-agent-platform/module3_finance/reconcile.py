"""模块三 利润与对账 —— 对账匹配 / 差异表 / 差异排序 / 费用争议与费率版本（FR-048~051）。"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from module3_finance.models import (
    DifferenceItem,
    FeeRateVersion,
    OrderEconomics,
    SettlementLine,
)

INFLOW_TYPES = {"sale"}
OUTFLOW_TYPES = {"refund", "platform_fee", "fulfillment_fee", "ad_fee"}
FEE_LIKE_TYPES = {"platform_fee", "fulfillment_fee", "ad_fee"}
KNOWN_TYPES = INFLOW_TYPES | OUTFLOW_TYPES | {"adjustment"}
SIGN_SEMANTICS_OK = "收入为正/扣款为负"
TXN_LABELS = {
    "sale": "销售结算", "refund": "退款", "platform_fee": "平台费",
    "fulfillment_fee": "履约费", "ad_fee": "广告费", "adjustment": "调整项",
}


# ---------------------------------------------------------------- FR-048 对账匹配

def expected_entries(orders: Iterable[OrderEconomics]) -> dict[tuple[str, str, str, str], int]:
    """从订单经济字段生成「预期应结算/应扣」：键 = 订单号 + 交易类型 + 币种 + 周期。"""
    entries: dict[tuple[str, str, str, str], int] = {}
    for o in orders:
        for t in ("sale", "refund", "platform_fee", "fulfillment_fee", "ad_fee"):
            amt = o.expected_for(t)
            if amt is None or amt <= 0:
                continue
            entries[(o.order_no, t, o.currency, o.period)] = int(amt)
    return entries


def match_reconciliation(
    orders: Iterable[OrderEconomics],
    settlements: Iterable[SettlementLine],
) -> dict[str, Any]:
    """以「订单号 + 交易类型 + 币种 + 周期」为匹配键：先匹配明细，再比预期与实际。

    - 一单可多次结算/多次退款：同一键多行先聚合，标 row_expansion_flag，不做一对多直接相减；
    - 金额符号语义（收入为正/扣款为负）未确认的行不参与相减，记入 blocked；
    - 同单同类型但币种不一致：阻断，不能直接相减。
    """
    orders = list(orders)
    settlements = list(settlements)
    exp = expected_entries(orders)

    groups: dict[tuple[str, str, str, str], list[SettlementLine]] = defaultdict(list)
    blocked: list[dict[str, Any]] = []
    blocked_keys: set[tuple[str, str, str, str]] = set()
    for s in settlements:
        key = (s.order_no, s.transaction_type, s.currency, s.period)
        if s.sign_semantics != SIGN_SEMANTICS_OK:
            blocked_keys.add(key)
            blocked.append({
                "record_id": s.record_id, "order_no": s.order_no, "transaction_type": s.transaction_type,
                "currency": s.currency, "period": s.period, "amount_cents": s.amount_cents,
                "reason": f"未确认金额符号语义（sign_semantics={s.sign_semantics!r}）：先确认收/扣语义，不能相减",
            })
            continue
        groups[key].append(s)

    matched: list[dict[str, Any]] = []
    unmatched_expected: list[dict[str, Any]] = []
    unmatched_actual: list[dict[str, Any]] = []

    for key, expected in sorted(exp.items()):
        order_no, ttype, currency, period = key
        lines = groups.get(key, [])
        if not lines:
            # 同单同类型同周期但币种不同的结算行 → 标出币种阻断
            other_ccy = sorted({k[2] for k in groups if k[0] == order_no and k[1] == ttype and k[3] == period and k[2] != currency})
            reason = "应结未结：结算明细中没有该键记录（可能跨期 / 漏采）"
            if key in blocked_keys:
                reason += "；该键结算行被阻断（未确认金额符号语义），不能参与相减"
            if other_ccy:
                reason += f"；另有币种不一致的结算行（{','.join(other_ccy)} ≠ {currency}），已阻断不参与对比"
            unmatched_expected.append({
                "order_no": order_no, "transaction_type": ttype, "currency": currency, "period": period,
                "expected_cents": expected, "actual_cents": 0, "difference_cents": -expected,
                "reason": reason, "currency_mismatch": other_ccy,
            })
            continue

        signed_sum = sum(l.amount_cents for l in lines)
        actual = signed_sum if ttype in INFLOW_TYPES else -signed_sum
        sign_conflict = (ttype in INFLOW_TYPES and signed_sum < 0) or (ttype in OUTFLOW_TYPES and signed_sum > 0)
        rec = {
            "order_no": order_no, "transaction_type": ttype, "currency": currency, "period": period,
            "expected_cents": expected, "actual_cents": actual,
            "difference_cents": actual - expected,
            "row_count": len(lines), "row_expansion_flag": len(lines) > 1,
            "record_ids": [l.record_id for l in lines],
            "fee_rate_version": next((l.fee_rate_version for l in lines if l.fee_rate_version), None),
            "fee_type": next((l.fee_type for l in lines if l.fee_type), None),
            "region": next((l.region for l in lines if l.region), "US"),
            "product_spec": next((l.product_spec for l in lines if l.product_spec), ""),
            "attachment": next((l.attachment for l in lines if l.attachment), ""),
            "transaction_date": next((l.transaction_date for l in lines if l.transaction_date), ""),
            "sign_semantics": SIGN_SEMANTICS_OK, "sign_conflict": sign_conflict,
            "lines": lines,
        }
        matched.append(rec)

    for key, lines in sorted(groups.items()):
        if key in exp:
            continue
        order_no, ttype, currency, period = key
        signed_sum = sum(l.amount_cents for l in lines)
        actual = signed_sum if ttype in INFLOW_TYPES else -signed_sum
        other_ccy = sorted({k[2] for k in exp if k[0] == order_no and k[1] == ttype and k[3] == period and k[2] != currency})
        if other_ccy:
            blocked.append({
                "record_id": ",".join(l.record_id for l in lines), "order_no": order_no,
                "transaction_type": ttype, "currency": currency, "period": period,
                "amount_cents": actual,
                "reason": f"币种不一致（订单 {','.join(other_ccy)} vs 结算 {currency}）：阻断，不同币种不能直接相减",
            })
            continue
        unmatched_actual.append({
            "order_no": order_no, "transaction_type": ttype, "currency": currency, "period": period,
            "actual_cents": actual, "difference_cents": actual, "record_ids": [l.record_id for l in lines],
            "fee_rate_version": next((l.fee_rate_version for l in lines if l.fee_rate_version), None),
            "fee_type": next((l.fee_type for l in lines if l.fee_type), None),
            "reason": ("无订单依据的调整项（adjustment）：待核对" if ttype == "adjustment"
                       else "结算明细找不到对应订单预期：可能订单号补录 / 跨期 / 导入错误"),
            "region": next((l.region for l in lines if l.region), "US"),
            "product_spec": next((l.product_spec for l in lines if l.product_spec), ""),
            "attachment": next((l.attachment for l in lines if l.attachment), ""),
            "transaction_date": next((l.transaction_date for l in lines if l.transaction_date), ""),
        })

    return {
        "matched": matched,
        "unmatched_expected": unmatched_expected,
        "unmatched_actual": unmatched_actual,
        "row_expansion": [r for r in matched if r["row_expansion_flag"]],
        "blocked": blocked,
        "counts": {
            "orders_expected_keys": len(exp),
            "settlement_keys": len(groups),
            "matched": len(matched),
            "row_expansion": sum(1 for r in matched if r["row_expansion_flag"]),
            "unmatched_expected": len(unmatched_expected),
            "unmatched_actual": len(unmatched_actual),
            "blocked": len(blocked),
            "differences": sum(1 for r in matched if r["difference_cents"] != 0) + len(unmatched_expected) + len(unmatched_actual),
        },
    }


# ---------------------------------------------------------------- FR-049 差异表

def _hypothesis(ttype: str, *, has_version: bool, currency_mismatch: bool = False,
                sign_conflict: bool = False) -> tuple[str, str]:
    """返回 (hypothesis, next_evidence)：差异只给待验证假设与下一步取证，不认定平台错误。"""
    if sign_conflict:
        return ("金额符号与交易类型不一致（收/扣语义可疑）", "核对平台结算明细的符号语义（收入为正/扣款为负）与原记录")
    if currency_mismatch:
        return ("币种不一致：不能与订单预期直接相减（阻断）", "确认该笔结算的实际币种并换汇或从口径中剔除")
    if ttype in FEE_LIKE_TYPES:
        if not has_version:
            return (
                "缺适用费率版本：只标记差异，不认定平台收费错误；可能费率档（尺寸/重量）变化或费率更新",
                "补齐该期适用费率版本（region + fee_type + 生效期）后重新计算差额",
            )
        return (
            "费用与预期不符：可能费率档（尺寸/重量）变化、促销费率或跨期调整（待验证，非结论）",
            "调取该笔平台费用明细与适用费率版本，核对尺寸/重量档与计算基数",
        )
    if ttype == "sale":
        return ("销售结算与订单实收（标价 − 折扣）不一致：可能跨期调整、平台代扣项或币种换算（待验证）",
                "导出该单平台结算明细（交易 ID + 周期），核对实收金额与订单 paid 字段")
    if ttype == "refund":
        return ("退款金额与订单退款字段不一致：可能部分退款、重复扣回或跨期结算（待验证）",
                "核对退款单号、退款流水与订单退款字段，确认是否跨期")
    if ttype == "ad_fee":
        return ("广告费与预期不一致：可能归因口径 / 结算周期不同或费率调整（待验证）",
                "核对广告花费流水与结算周期、归因窗口")
    return ("差异原因待验证", "调取平台结算明细与原始业务记录核对")


def build_differences(match_result: dict[str, Any],
                      orders_by_no: Optional[dict[str, OrderEconomics]] = None) -> list[dict[str, Any]]:
    """把对账匹配结果转成可回溯的差异表（只输出有差异 / 未匹配 / 被阻断的项）。

    每条含：原单号、原记录 ID、预期、实际、差额、单位、费率版本、证据来源、
    已证实原因 / 待验证假设 / 下一步取证。
    """
    items: list[dict[str, Any]] = []

    def make(**kw: Any) -> dict[str, Any]:
        return kw

    for r in match_result.get("matched", []):
        diff = r["difference_cents"]
        if diff == 0:
            continue
        has_version = bool(r.get("fee_rate_version"))
        hyp, nxt = _hypothesis(r["transaction_type"], has_version=has_version, sign_conflict=r.get("sign_conflict", False))
        fee_missing = r["transaction_type"] in FEE_LIKE_TYPES and not has_version
        checks = [
            bool(r["record_ids"]),                         # 有结算原记录
            True,                                          # 有订单预期（来源订单经济字段）
            (has_version or r["transaction_type"] not in FEE_LIKE_TYPES),
            bool(r.get("region") and r.get("product_spec")),
        ]
        completeness = round(sum(checks) / len(checks), 2)
        actionability = "高" if completeness >= 0.75 else ("中" if completeness >= 0.5 else "低")
        item = DifferenceItem(
            source_order_no=r["order_no"], source_record_id=",".join(r["record_ids"]),
            transaction_type=r["transaction_type"], currency=r["currency"], period=r["period"],
            expected_cents=r["expected_cents"], actual_cents=r["actual_cents"],
            difference_cents=diff, unit=r["currency"], fee_rate_version=r.get("fee_rate_version"),
            fee_type=r.get("fee_type"), confirmed_cause=None, hypothesis=hyp, next_evidence=nxt,
            evidence_source=f"订单经济字段 + 平台结算明细({','.join(r['record_ids'])})",
            evidence_completeness=completeness, deadline="T+3" if abs(diff) >= 5000 else ("T+7" if abs(diff) >= 1000 else "T+14"),
            actionability=actionability, sign_semantics=r.get("sign_semantics", ""),
            row_expansion_flag=r["row_expansion_flag"], source_record_ids=list(r["record_ids"]),
            extra={"region": r.get("region", ""), "product_spec": r.get("product_spec", ""),
                   "attachment": r.get("attachment", ""), "transaction_date": r.get("transaction_date", ""),
                   "fee_missing_version": fee_missing},
        ).to_dict()
        items.append(item)

    for u in match_result.get("unmatched_expected", []):
        diff = u["difference_cents"]
        ccy_mismatch = bool(u.get("currency_mismatch"))
        hyp, nxt = (("应结未结：存在币种不一致的结算行（阻断），该键本期无同币种结算记录", "确认结算币种并补齐同币种结算明细；不同币种不能直接相减")
                    if ccy_mismatch else
                    ("应结未结：本期结算明细缺少该键记录（漏采或跨期结算）", "核对平台结算周期与导出覆盖范围，补拉该期结算明细"))
        item = DifferenceItem(
            source_order_no=u["order_no"], source_record_id="（无匹配结算记录）",
            transaction_type=u["transaction_type"], currency=u["currency"], period=u["period"],
            expected_cents=u["expected_cents"], actual_cents=0, difference_cents=diff,
            unit=u["currency"], fee_rate_version=None, fee_type=None, confirmed_cause=None,
            hypothesis=hyp, next_evidence=nxt,
            evidence_source="订单经济字段（无对应平台结算明细）",
            evidence_completeness=0.25, deadline="T+3" if abs(diff) >= 5000 else "T+7",
            actionability="中" if not ccy_mismatch else "低", sign_semantics="",
            row_expansion_flag=False, source_record_ids=[],
            extra={"region": "", "product_spec": "", "attachment": "", "fee_missing_version": False,
                   "currency_mismatch": ccy_mismatch},
        ).to_dict()
        items.append(item)

    for u in match_result.get("unmatched_actual", []):
        diff = u["difference_cents"]
        ccy_mismatch = bool(u.get("currency_mismatch"))
        if ccy_mismatch:
            hyp, nxt = ("币种不一致：结算行币种与订单币种不同，阻断对比（不认定差异为收费错误）",
                        "与平台核对结算币种与汇率，或换汇后按同币种重新对比")
        elif u["transaction_type"] == "adjustment":
            hyp, nxt = ("无订单依据的调整项（adjustment）：平台侧调整，原因待核对", "查平台调整通知 / 结算说明与交易 ID 原始记录")
        else:
            hyp, nxt = ("结算明细无对应订单预期：可能订单号补录 / 跨期 / 导入错误（待核对）",
                        "按原记录 ID 回查订单号；确认是否跨期或漏导入")
        item = DifferenceItem(
            source_order_no=u["order_no"], source_record_id=",".join(u["record_ids"]),
            transaction_type=u["transaction_type"], currency=u["currency"], period=u["period"],
            expected_cents=0, actual_cents=u["actual_cents"], difference_cents=diff,
            unit=u["currency"], fee_rate_version=u.get("fee_rate_version"), fee_type=u.get("fee_type"),
            confirmed_cause=None, hypothesis=hyp, next_evidence=nxt,
            evidence_source=f"平台结算明细({','.join(u['record_ids'])})（无对应订单预期）",
            evidence_completeness=0.5 if not ccy_mismatch else 0.25,
            deadline="T+3" if abs(diff) >= 5000 else "T+7",
            actionability="中" if not ccy_mismatch else "低", sign_semantics=SIGN_SEMANTICS_OK,
            row_expansion_flag=False, source_record_ids=list(u["record_ids"]),
            extra={"region": u.get("region", ""), "product_spec": u.get("product_spec", ""),
                   "attachment": u.get("attachment", ""), "transaction_date": u.get("transaction_date", ""),
                   "currency_mismatch": ccy_mismatch, "fee_missing_version": False},
        ).to_dict()
        items.append(item)

    return items


# ---------------------------------------------------------------- FR-050 差异排序

_ACTION_RANK = {"高": 3, "中": 2, "低": 1}
_DEADLINE_RANK = {"T+3": 3, "T+7": 2, "T+14": 1}


def sort_differences(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按金额影响降序，再看可行动性（证据完整度 / 期限）；不按模型置信度排序。

    每条分别保留 金额影响（impact_cents）、证据完整度（evidence_completeness）、
    解决期限（deadline），不合并成一个不可解释的分数。
    """
    out = []
    for i in items:
        d = dict(i)
        d["impact_cents"] = abs(int(d.get("difference_cents", 0)))
        out.append(d)
    out.sort(key=lambda d: (
        -d["impact_cents"],
        -_ACTION_RANK.get(d.get("actionability", "中"), 0),
        -_DEADLINE_RANK.get(d.get("deadline", "T+7"), 0),
        d.get("period", ""),
        d.get("source_order_no", ""),
    ))
    return out


# ---------------------------------------------------------------- FR-051 费用争议与费率版本

def find_fee_rate_version(versions: Iterable[FeeRateVersion], *, region: str, fee_type: str,
                          date: str, size_weight_tier: str = "standard") -> Optional[FeeRateVersion]:
    """按 地区 + 费用类型 + 生效期 + 规格档 查适用费率版本；查不到返回 None（只标差异、不认定平台错）。"""
    for v in versions:
        if v.region != region or v.fee_type != fee_type:
            continue
        if v.size_weight_tier != size_weight_tier:
            continue
        if v.effective_from <= date <= v.effective_to:
            return v
    return None


def fee_dispute_evidence(diff_item: dict[str, Any]) -> dict[str, Any]:
    """费用争议证据清单（FR-051）：缺费率版本时状态为「待核对」，不能认定平台多收费。"""
    extra = diff_item.get("extra") or {}
    version = diff_item.get("fee_rate_version")
    fee_type_label = TXN_LABELS.get(diff_item.get("transaction_type", ""), diff_item.get("transaction_type", ""))
    missing = []
    if not version:
        missing.append("适用费率版本")
    if not extra.get("product_spec"):
        missing.append("商品尺寸/重量档")
    if not extra.get("attachment"):
        missing.append("附件（平台费用明细/结算截图）")
    checklist = {
        "交易 ID": diff_item.get("source_record_id") or "（无）",
        "费用类型": f"{fee_type_label}（{diff_item.get('fee_type') or '—'}）",
        "日期与金额": f"{diff_item.get('period', '')} / 差额 {diff_item.get('difference_cents', 0)} 分（{diff_item.get('currency', '')}）",
        "适用地区": extra.get("region") or "—",
        "商品规格": extra.get("product_spec") or "—",
        "费率版本": version or "缺失",
        "计算差额": f"{diff_item.get('expected_cents', 0)} → {diff_item.get('actual_cents', 0)}（差 {diff_item.get('difference_cents', 0)}）",
        "附件": extra.get("attachment") or "待补",
        "责任人": "财务（finance）",
    }
    return {
        "checklist": checklist,
        "missing_items": missing,
        "status": "待核对（缺适用费率版本，只标差异，不认定平台多收费）" if not version
                  else ("待核对（证据未齐）" if missing else "证据清单齐全：交财务确认后可提交争议"),
        "note": "费用多了不等于平台收费错误：尺寸/重量档变化、跨期退款/仓储/调整都可能造成差异",
        "next_evidence": diff_item.get("next_evidence", ""),
    }
