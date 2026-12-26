"""模块二 —— 自然语言解释（FR-041）：只解释、不演算；有 LLM 时润色，无 LLM 用确定性拼装。"""
from __future__ import annotations

from core.llm import LLMClient, LLMError
from module2_supply.orchestrator import run_to_dict


def explain_replenishment(rep: dict) -> str:
    outcome = rep.get("outcome", {})
    if outcome.get("status") == "stopped":
        return f"补货决策已停止：{outcome.get('message', '')}（原因代码 {outcome.get('stop_reason')}）。"
    calc = rep.get("calculation") or {}
    if not calc:
        return "没有可解释的补货结果。"
    text = (
        f"日均销量 {calc['daily_avg_sales']}（取 {calc['window_used']['window_days']} 天自然窗口净销 "
        f"{calc['window_used']['net_qty']}）；目标库存 {calc['target_stock']} = 日均 ×（交期 {calc['lead_time_days']} + 安全 {calc['safety_days']}）；"
        f"现有 {calc['on_hand']} + FBA {calc['fba']} + 有效在途 {calc['effective_in_transit']}；"
        f"净缺口 {calc['net_gap']} → 按箱规 {calc['carton']}、MOQ {calc['moq']} 取整后建议补 {calc['suggested_qty']} 件，"
        f"货值 ¥{calc['cargo_value_cny']:,.2f}。"
    )
    if calc["suggested_qty"] > 0:
        text += f"建议下单日 {calc['suggested_order_date']}，预计到仓 {calc['target_arrival_date']}"
        if calc.get("stockout_date"):
            text += f"，按当前可售 {calc['available_days']} 天推算预计断货日 {calc['stockout_date']}"
        text += "。" + ("按当前交期，新货到仓晚于断货日，存在断货风险。" if calc.get("stockout_risk") else "")
    else:
        text += "净缺口为 0，暂不补货。"
    return text


def explain_run(run, llm: LLMClient | None = None) -> str:
    """确定性拼装为主；LLM 可用时只做措辞润色，禁止改数字。"""
    data = run_to_dict(run)
    base = _deterministic_run_text(data)
    if llm is None or not llm.available:
        return base
    try:
        polished = llm.chat(
            [
                {"role": "system",
                 "content": "你是供应链计划助手。把给定的确定性结论改写成简洁中文解释。"
                            "禁止修改任何数字、日期、状态，禁止新增结论或建议；只做措辞重组。"},
                {"role": "user", "content": f"确定性结论：\n{base}\n\n请改写为通顺的解释（不超过 150 字）。"},
            ],
            max_tokens=400,
        )
        return polished or base
    except LLMError:
        return base


def _deterministic_run_text(data: dict) -> str:
    status = data["status"]
    if status == "STOPPED":
        return f"运行 {data['run_id']} 已停止：{data.get('stop_reason')}。未创建采购单，未写 ERP。"
    rep = data.get("replenishment") or {}
    calc = rep.get("calculation") or {}
    lines = [f"运行 {data['run_id']}（SKU {data['sku_key']}，观察日 {data['as_of']}）状态：{status}。"]
    if calc:
        lines.append(explain_replenishment(rep))
    proc = data.get("procurement") or {}
    if proc.get("reason"):
        lines.append("供应商选择：" + proc["reason"])
    po = data.get("purchase_order") or {}
    if po:
        lines.append(
            f"采购单 {po['po_id']}：{po['supplier_id']} × {po['qty']} 件 × ¥{po['unit_price']:g} = ¥{po['total']:,.2f}，状态 {po['status']}。"
        )
    ap = data.get("approval") or {}
    if ap:
        lines.append(f"审批单 {ap['approval_id']}：需 {('、'.join(ap['required_approvers']) or '无')}，当前 {ap['state']}。")
    arrival = data.get("arrival") or {}
    if arrival:
        lines.append(f"到货跟踪：预计到仓 {arrival['eta']}，状态 {arrival['status']}。")
    if po.get("erp_receipt"):
        lines.append(f"ERP 回执：{po['erp_receipt']['po_no']}（{po['erp_receipt']['message']}）。")
    if data.get("stop_reason"):
        lines.append(f"停止原因：{data['stop_reason']}。")
    return "\n".join(lines)
