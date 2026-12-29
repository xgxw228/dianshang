"""FR-073 RMA 流程管理 / FR-074 售后四数字区分。

- RMA 阶段固定顺序：申请 → 授权 → 收货 → 检验 → 处置；不允许跳步或回退；
- 退款动作与库存回补动作是两类独立记录，分别写入、分别统计；
- 原订单、退货单、检验记录必须可关联（关联缺失时显式报出，不猜测）；
- 售后四数字各自计算并附「来源事实」与「不代表什么」，不混用也不相加。
"""
from __future__ import annotations

import copy
from typing import Any, Optional

from core.money import fmt_cents
from module5_service.models import RMA_FINAL_STAGE, RMA_STAGES, IllegalTransitionError


class RMAWorkflow:
    def __init__(self, records: Optional[list[dict[str, Any]]] = None) -> None:
        self.records: dict[str, dict[str, Any]] = {}
        for rec in records or []:
            r = copy.deepcopy(rec)
            if r.get("stage") not in RMA_STAGES:
                raise IllegalTransitionError(f"RMA {r.get('rma_id')} 阶段非法：{r.get('stage')}")
            self.records[str(r["rma_id"])] = r

    def list_records(self) -> list[dict[str, Any]]:
        return [self.records[k] for k in sorted(self.records)]

    def get(self, rma_id: str) -> dict[str, Any]:
        if rma_id not in self.records:
            raise KeyError(f"未知 RMA：{rma_id}")
        return self.records[rma_id]

    def advance(self, rma_id: str, to_stage: Optional[str] = None, at: str = "演示推进") -> dict[str, Any]:
        rec = self.get(rma_id)
        cur = rec["stage"]
        if cur == RMA_FINAL_STAGE:
            raise IllegalTransitionError(f"{rma_id} 已到终态「{RMA_FINAL_STAGE}」，不能继续推进")
        nxt = RMA_STAGES[RMA_STAGES.index(cur) + 1]
        target = to_stage or nxt
        if target != nxt:
            raise IllegalTransitionError(
                f"{rma_id} 不允许从「{cur}」跳到「{target}」：下一阶段只能是「{nxt}」"
            )
        rec["stage"] = nxt
        rec.setdefault("stage_history", []).append({"stage": nxt, "at": at})
        return rec

    def record_refund(self, rma_id: str, amount_cents: int, currency: str, refund_id: str,
                      at: str = "演示确认") -> dict[str, Any]:
        """独立记录退款动作：不改变库存回补状态。"""
        rec = self.get(rma_id)
        if rec["stage"] not in ("检验", "处置"):
            raise IllegalTransitionError(f"{rma_id} 当前「{rec['stage']}」，未收货检验前不得记录退款")
        if amount_cents is None or int(amount_cents) <= 0:
            raise ValueError("退款金额必须大于 0")
        rec["refund_action"] = {"status": "refunded", "refund_id": refund_id,
                                "amount_cents": int(amount_cents), "currency": currency, "at": at}
        return rec

    def record_restock(self, rma_id: str, qty: int, restockable: bool, reason: str = "",
                       at: str = "演示确认") -> dict[str, Any]:
        """独立记录库存回补动作：不改变退款状态。"""
        rec = self.get(rma_id)
        if rec["stage"] not in ("检验", "处置"):
            raise IllegalTransitionError(f"{rma_id} 当前「{rec['stage']}」，检验前不得记录库存回补")
        rec["restock_action"] = {"status": "restocked" if restockable else "not_restocked",
                                 "qty": int(qty) if restockable else 0, "reason": reason, "at": at}
        return rec

    def relations(self, rma_id: str, orders: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        rec = self.get(rma_id)
        order_nos = {o["order_no"] for o in (orders or [])}
        insp = rec.get("inspection_record") or {}
        issues: list[str] = []
        if orders is not None and rec.get("order_no") not in order_nos:
            issues.append(f"原订单 {rec.get('order_no')} 不在订单表中")
        if not rec.get("return_no"):
            issues.append("缺少退货单号")
        if rec["stage"] in ("检验", "处置") and not insp.get("inspection_id"):
            issues.append("已到检验阶段但缺少检验记录")
        return {
            "rma_id": rec["rma_id"],
            "order_no": rec.get("order_no"),
            "return_no": rec.get("return_no"),
            "inspection_id": insp.get("inspection_id"),
            "refund_ref": (rec.get("refund_action") or {}).get("refund_id"),
            "restock_separate": True,
            "issues": issues,
            "linked": not issues,
        }


def four_numbers_view(data: dict[str, Any]) -> dict[str, Any]:
    """FR-074：四类数字分别来自申请 / 收货 / 资金 / 工单，附来源事实与「不代表什么」。"""
    apps = data.get("returns_applications") or []
    receipts = data.get("warehouse_receipts") or []
    refunds = data.get("refunds") or []
    tickets = data.get("tickets") or []

    request_count = len(apps)
    request_qty = sum(int(a.get("quantity") or 0) for a in apps)
    received_units = sum(int(r.get("received_qty") or 0) for r in receipts)
    closed_tickets = sum(1 for t in tickets if t.get("status") == "closed")

    by_currency: dict[str, int] = {}
    for rf in refunds:
        ccy = str(rf.get("currency") or "")
        by_currency[ccy] = by_currency.get(ccy, 0) + int(rf.get("amount_cents") or 0)

    numbers = [
        {
            "key": "return_requests", "label": "退货申请数",
            "value": request_count, "unit": "单", "extra": f"共 {request_qty} 件",
            "source_fact": "客户退货申请记录（returns_applications）",
            "not_what": "不代表已退回件数，也不代表仓库已收货",
        },
        {
            "key": "received_returns", "label": "实收退货件数",
            "value": received_units, "unit": "件", "extra": "",
            "source_fact": "仓库收货记录（warehouse_receipts）",
            "not_what": "不代表全部可再次销售；检验后可能不可再售",
        },
        {
            "key": "refund_amount", "label": "退款金额",
            "value_cents_by_currency": by_currency,
            "display": "、".join(fmt_cents(v, "$" if k == "USD" else "") + ("" if k == "USD" else f" {k}")
                                  for k, v in sorted(by_currency.items())) or fmt_cents(0, "$"),
            "unit": "", "extra": "",
            "source_fact": "资金退款记录（refunds）",
            "not_what": "不代表退货件数，也不代表款项已到账买家账户",
        },
        {
            "key": "closed_tickets", "label": "关闭工单数",
            "value": closed_tickets, "unit": "个", "extra": f"共 {len(tickets)} 个工单",
            "source_fact": "客服工单状态（tickets）",
            "not_what": "不代表客户必然满意",
        },
    ]
    return {
        "numbers": numbers,
        "note": "四个数字分别来自申请 / 收货 / 资金 / 工单四个事实源，不允许互相替代或以其中一个推算另一个。",
        "facts": {
            "applications": apps, "receipts": receipts, "refunds": refunds, "tickets": tickets,
        },
    }


def rma_records_view(workflow: RMAWorkflow, orders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for rec in workflow.list_records():
        ref = rec.get("refund_action") or {}
        rest = rec.get("restock_action") or {}
        insp = rec.get("inspection_record") or {}
        order = next((o for o in orders if o.get("order_no") == rec.get("order_no")), None)
        rows.append({
            "rma_id": rec["rma_id"],
            "order_no": rec.get("order_no"),
            "return_no": rec.get("return_no"),
            "sku": rec.get("sku"),
            "order_title": (order or {}).get("title", ""),
            "stage": rec.get("stage"),
            "stage_history": rec.get("stage_history") or [],
            "inspection_id": insp.get("inspection_id") or "—",
            "inspection_result": insp.get("result") or "—",
            "refund_status": _refund_label(ref),
            "restock_status": _restock_label(rest),
            "refund_action": ref,
            "restock_action": rest,
            "inspection_record": insp,
            "relations": workflow.relations(rec["rma_id"], orders),
        })
    return rows


def _refund_label(ref: dict[str, Any]) -> str:
    status = ref.get("status")
    if status == "refunded":
        return f"已退款 {fmt_cents(ref.get('amount_cents'), '$' if ref.get('currency') == 'USD' else '')}（{ref.get('refund_id')}）"
    return "待退款（未发起）"


def _restock_label(rest: dict[str, Any]) -> str:
    status = rest.get("status")
    if status == "restocked":
        return f"已回补 {rest.get('qty')} 件"
    if status == "not_restocked":
        return f"不回补：{rest.get('reason') or '未说明'}"
    return "待处置"
