"""模块三 利润与对账 —— 退款成本回转（FR-052 / 9.3.7）。"""
from __future__ import annotations

from typing import Any, Optional

from module3_finance.models import RefundRecord

REFUND_TYPES = ("退回可售", "残次", "仅退款不退货")


def refund_cost_handling(record: RefundRecord) -> dict[str, Any]:
    """按退款类型 + 检验/处置记录判断成本回转；无依据 → 待补证据；退款不自动冲回净成本。"""
    rtype = (record.refund_type or "").strip()
    inspection = (record.inspection_record or "").strip()
    disposal = (record.disposal_record or "").strip()
    evidence = (record.cost_return_evidence or "").strip()

    base: dict[str, Any] = {
        "refund_id": record.refund_id,
        "order_no": record.order_no,
        "refund_type": rtype,
        "refund_cents": record.refund_cents,
        "inspection_record": inspection or None,
        "disposal_record": disposal or None,
        "cost_return_evidence": evidence or None,
        "auto_reverse_cost": False,   # 退款不自动冲回已核定净成本
    }

    if rtype == "退回可售":
        if not inspection:
            return {**base, "status": "待补证据", "cost_action": "待补证据（不回转）",
                    "restock_action": "待补证据（未检验前不得回可售库存）",
                    "evidence_required": ["检验记录（合格/不合格结论）"],
                    "note": "退回可售：成本回转与回库存必须以检验记录为依据；缺记录不回转、不回库存"}
        return {**base, "status": "可回转（有检验依据）", "cost_action": "成本回转（按检验记录）",
                "restock_action": "检验合格 → 回可售库存；检验不合格 → 转残次/处置流程",
                "evidence_required": ["检验记录", "库存处置记录（如转残次）"],
                "note": "有检验记录才回转；退款本身不自动冲回已核定净成本"}

    if rtype == "残次":
        if not (inspection and disposal):
            missing = []
            if not inspection:
                missing.append("检验记录（残次判定）")
            if not disposal:
                missing.append("库存处置记录（报废/折价/退回供应商）")
            return {**base, "status": "待补证据", "cost_action": "待补证据（不回转）",
                    "restock_action": "不得回可售库存",
                    "evidence_required": missing,
                    "note": "残次：成本处理按处置结果，须有检验记录 + 处置记录；缺依据只挂待补证据"}
        return {**base, "status": "按处置记录处理", "cost_action": "按处置记录（报废/折价/退回供应商）",
                "restock_action": "不回可售",
                "evidence_required": ["检验记录", "库存处置记录"],
                "note": "成本是否回转依处置记录；没有处置依据不得自行回转"}

    if rtype == "仅退款不退货":
        if evidence:
            return {**base, "status": "按证据处理（需财务确认）", "cost_action": "按成本冲回证据处理（须财务确认）",
                    "restock_action": "货物未退回，不回库存",
                    "evidence_required": ["成本冲回证据"],
                    "note": "仅退款不退货：货物未回，默认不回转成本；另有证据才按证据处理"}
        return {**base, "status": "成本不回转（默认）", "cost_action": "成本不回转",
                "restock_action": "货物未退回，不回库存",
                "evidence_required": ["成本冲回证据（如平台赔付/保险/供应商补偿）"],
                "note": "仅退款不退货：货物仍在买家，成本不回转；不按退货冲回成本"}

    return {**base, "status": "待确认退款类型", "cost_action": "待确认（不回转）",
            "restock_action": "待确认", "evidence_required": ["退款类型与处理记录"],
            "note": f"未知退款类型 {rtype!r}：不自动做成本处理，转人工确认"}


def refund_records_from_dicts(rows: Optional[list[dict[str, Any]]]) -> list[RefundRecord]:
    return [RefundRecord(**r) for r in (rows or [])]
