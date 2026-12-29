"""模块三（利润与对账）的 API 层：金样数据集 / 上传数据集 + 四类口径、利润桥、敏感性、对账、退款。"""
from __future__ import annotations

from typing import Any

from core.money import fmt_cents, to_cents
from module3_finance import data as m3_data, service as m3_service
from module3_finance.bridge import bridge_lines

from . import blocks as B
from .util import auto_table

SUBS = {
    "m3_caliber": "口径与利润桥",
    "m3_sensitivity": "敏感性与穿透",
    "m3_reconcile": "结算对账差异",
    "m3_refund": "退款成本回转",
}
MODE_GOLDEN = "内置金样数据"
MODE_UPLOAD = "上传本地 CSV / JSON"


def _init(state: dict) -> None:
    if state.get("m3_dataset") is None:
        state["m3_dataset"] = m3_data.load_golden()
    state.setdefault("m3_mode", MODE_GOLDEN)
    state.setdefault("m3_upload_sig", "")


def _pct(value: Any, suffix: str = "%") -> str:
    return "—" if value is None else f"{value}{suffix}"


def _source_blocks(state: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    out.append(B.form("m3_source_form", [
        B.field("mode", "数据源", "select", state.get("m3_mode", MODE_GOLDEN),
                options=[MODE_GOLDEN, MODE_UPLOAD], live=True, span=2),
    ], [], live=True, auto_action="m3_set_source", layout="inline"))
    if state.get("m3_mode") == MODE_UPLOAD:
        out.append(B.form("m3_upload_form", [
            B.field("m3_file", "上传利润/结算 CSV 或 JSON（订单 CSV、结算明细 CSV、完整 JSON）", "file",
                    None, accept=".csv,.json,text/csv,application/json", span=2),
        ], [B.button("导入文件", "m3_upload")]))
        out.append(B.details("CSV 模板（订单经济 / 结算明细）", [
            B.caption("订单经济 CSV 模板："), B.code(m3_data.ORDERS_CSV_TEMPLATE, "csv"),
            B.caption("结算明细 CSV 模板："), B.code(m3_data.SETTLEMENTS_CSV_TEMPLATE, "csv"),
        ]))
    ds = state["m3_dataset"]
    out.append(B.caption(f"当前数据源：{ds.source}｜订单 {len(ds.orders)} 条｜结算明细 {len(ds.settlements)} 条｜"
                         f"退款记录 {len(ds.refunds)} 条｜费率版本 {len(ds.fee_rate_versions)} 个"))
    return out


def build_page(state: dict, sub: str = "m3_caliber") -> dict[str, Any]:
    _init(state)
    out: list[dict[str, Any]] = [B.hero(
        "MODULE 03 · PROFIT & RECONCILIATION", "利润与对账 Agent",
        "四类口径与扣费范围 → 利润桥（历史汇率折算、缺汇率/缺成本即停）→ 敏感性 → 结算对账差异表与排序 → 退款成本回转；"
        "金额用分币整数 + Decimal 定点，未知项不按 0。",
        SUBS.get(sub, sub),
    )]
    ds = state["m3_dataset"]
    out.extend(_source_blocks(state))
    skus = ds.skus()

    if sub == "m3_caliber":
        four = m3_service.four_calibers()
        out.append(B.markdown("### 四类口径定义（任何「利润」都要说明是哪一类）"))
        out.append(B.table([{"key": "name", "label": "口径"}, {"key": "definition", "label": "定义"},
                            {"key": "evidence", "label": "证据来源"}, {"key": "unknown", "label": "未知项（不按 0）"}],
                           [{"name": c["name"], "definition": c["definition"], "evidence": c["evidence"],
                             "unknown": "、".join(c["unknown_items"]) or "无"} for c in four["calibers"]]))
        out.append(B.caption(four["note"]))
        out.append(B.markdown("### 每类口径的扣费范围表"))
        for c in four["calibers"]:
            inner = [B.caption(f"证据来源：{c['evidence']}" + (f"｜未知项：{'、'.join(c['unknown_items'])}" if c["unknown_items"] else ""))]
            inner.append(B.table([{"key": "item", "label": "项目"},
                                  {"key": "status", "label": "状态（已扣/未扣/未知）"},
                                  {"key": "note", "label": "说明"}], c["charge_scope"]))
            out.append(B.details(f"{c['name']}：{c['definition']}", inner))
        out.append(B.markdown("### 利润桥（FR-043~047）"))
        if not skus:
            out.append(B.alert("warning", "当前数据集没有订单，无法计算利润桥。"))
            return B.page(SUBS[sub], out)
        sku = state.get("m3_sku") if state.get("m3_sku") in skus else skus[0]
        state["m3_sku"] = sku
        date_from = state.get("m3_from", "2026-08-01")
        date_to = state.get("m3_to", "2026-12-31")
        out.append(B.form("m3_bridge_filter", [
            B.field("bridge_sku", "SKU", "select", sku, options=skus, live=True),
            B.field("from", "开始日期（YYYY-MM-DD）", "text", date_from, live=True),
            B.field("to", "结束日期（YYYY-MM-DD）", "text", date_to, live=True),
        ], [], live=True, auto_action="m3_set_filters", layout="inline"))
        view = m3_service.bridge_view(ds, sku, (date_from or "").strip() or None, (date_to or "").strip() or None)
        agg = view["aggregate"]
        out.append(B.metrics([
            ("净销售合计（USD）", fmt_cents(agg["net_sales_cents"], "$")),
            ("贡献利润合计（USD）", fmt_cents(agg["contribution_cents"], "$")),
            ("贡献率（先汇总再算）", _pct(agg["contribution_rate"])),
            ("行均值（错误示例）", _pct(agg["naive_avg_rate"])),
        ]))
        out.append(B.caption(f"订单 {len(view['bridges'])} 条 / 计入合计 {agg['included_count']} 条"))
        if agg["note"]:
            out.append(B.alert("warning", agg["note"]))
        out.append(B.caption("多行合计先汇总金额再算比率；「行均值」只是反面示例，不能用来代表合计。缺汇率 / 缺成本 / 净销售 ≤ 0 的单被排除在合计之外。"))
        stopped = [b for b in view["bridges"] if b.status != "ok"]
        if stopped:
            out.append(B.alert("warning", "异常单（不输出正常贡献率）：" + "；".join(
                f"{b.order_no}（{b.status}）{b.stop_reason}" for b in stopped)))
        ok_bridges = [b for b in view["bridges"] if b.status == "ok"]
        if ok_bridges:
            order_nos = [b.order_no for b in ok_bridges]
            order_no = state.get("m3_order") if state.get("m3_order") in order_nos else order_nos[0]
            state["m3_order"] = order_no
            out.append(B.form("m3_order_filter", [
                B.field("order", "查看单订单利润桥", "select", order_no, options=order_nos, live=True, span=2),
            ], [], live=True, auto_action="m3_set_filters", layout="inline"))
            bridge = next(b for b in ok_bridges if b.order_no == order_no)
            if bridge.fx_used:
                out.append(B.caption(f"该单历史汇率：{bridge.fx_used}"))
            out.append(auto_table(bridge_lines(bridge)))
            out.append(B.details("该单扣费范围（贡献利润口径）", [
                B.table([{"key": "item", "label": "项目"}, {"key": "status", "label": "状态"},
                         {"key": "note", "label": "说明"}], bridge.charge_scope)]))

    elif sub == "m3_sensitivity":
        out.append(B.markdown("### 单因素敏感性（每次只动一个因素，其余不变）"))
        if not skus:
            out.append(B.alert("warning", "当前数据集没有订单。"))
            return B.page(SUBS[sub], out)
        sku2 = state.get("m3_sens_sku") if state.get("m3_sens_sku") in skus else skus[0]
        state["m3_sens_sku"] = sku2
        delta_yuan = state.get("m3_delta_yuan", 50.0)
        out.append(B.form("m3_sens_filter", [
            B.field("sens_sku", "SKU（敏感性）", "select", sku2, options=skus, live=True),
            B.field("delta_yuan", "单因素增加金额（USD 元）", "number", float(delta_yuan), min=1.0, step=10.0, live=True),
        ], [], live=True, auto_action="m3_set_filters", layout="inline"))
        view2 = m3_service.bridge_view(ds, sku2, "2026-08-01", "2026-12-31")
        base = next((b for b in view2["bridges"] if b.status == "ok"), None)
        if base is None:
            out.append(B.alert("warning", "该 SKU 没有可用的正常利润桥（缺汇率/缺成本），无法做敏感性分析。"))
        else:
            sens = m3_service.sensitivity_view(base, delta_cents=to_cents(float(delta_yuan)))
            out.append(B.caption(f"基准单：{base.order_no}｜贡献利润 {fmt_cents(base.contribution_cents, '$')}｜贡献率 {_pct(base.contribution_rate)}｜"
                                 f"单因素 +{fmt_cents(to_cents(float(delta_yuan)), '$')}"))
            out.append(B.table([
                {"key": "factor", "label": "因素"}, {"key": "profit", "label": "结果利润"},
                {"key": "net", "label": "结果净销售"}, {"key": "rate", "label": "结果贡献率"},
                {"key": "action", "label": "责任动作"}, {"key": "evidence", "label": "需补证据"},
                {"key": "note", "label": "备注"},
            ], [{"factor": r["factor_label"], "profit": fmt_cents(r["resulting_profit_cents"], "$"),
                 "net": fmt_cents(r["resulting_net_sales_cents"], "$"),
                 "rate": _pct(r["resulting_contribution_rate"]), "action": r["responsible_action"],
                 "evidence": r["evidence_required"], "note": r["note"]} for r in sens["rows"]]))
            out.append(B.caption(sens["note"]))
        out.append(B.markdown("### 口径穿透：线上报表口径 vs 管理口径（FR-047）"))
        pen = m3_service.penetration_example()
        out.append(B.metrics([
            ("线上口径利润示例（净结算 − 折算售出成本）", fmt_cents(pen["online_profit_cents"], "$")),
            ("与课堂口径可比？", "否（口径不同）" if not pen["comparable"] else "是"),
        ]))
        out.append(B.caption(f"线上定义：{pen['online_definition']}；管理口径：{pen['classroom_definition']}"))
        out.append(B.alert("warning", f"未覆盖项：{'、'.join(pen['not_covered_items'])}。{pen['not_covered_note']}"))
        if pen["missing_detail_count"]:
            out.append(B.alert("info", f"缺明细 {pen['missing_detail_count']} 单（{'、'.join(pen['missing_order_nos'])}）：{pen['warning']}；"
                                       f"需补齐订单范围：{'、'.join(pen['orders_to_complete'])}"))

    elif sub == "m3_reconcile":
        out.append(B.markdown("### 结算对账（匹配键 = 订单号 + 交易类型 + 币种 + 周期）"))
        periods = ["全部"] + ds.periods()
        period_sel = state.get("m3_period") if state.get("m3_period") in periods else "全部"
        state["m3_period"] = period_sel
        out.append(B.form("m3_period_filter", [
            B.field("period", "对账周期", "select", period_sel, options=periods, live=True),
        ], [], live=True, auto_action="m3_set_filters", layout="inline"))
        rec = m3_service.reconcile_view(ds, None if period_sel == "全部" else period_sel)
        counts = rec["counts"]
        out.append(B.metrics([
            ("预期键", counts["orders_expected_keys"]), ("完全匹配", counts["matched"]),
            ("行膨胀（先聚合）", counts["row_expansion"]), ("差异项", counts["differences"]),
            ("应结未结", counts["unmatched_expected"]), ("被阻断", counts["blocked"]),
        ]))
        out.append(B.caption("一单多结算/多退款先聚合再比（行膨胀）；符号语义未确认、币种不一致 → 阻断不生成差异；"
                             "差异排序先按金额影响，再看可行动性（证据完整度 / 期限），不按模型置信度。"))

        def _money(cents: int, ccy: str) -> str:
            return fmt_cents(cents, "$" if ccy == "USD" else ("¥" if ccy == "CNY" else ""))

        diffs = rec["differences"]
        if diffs:
            out.append(B.markdown("**差异表（按金额影响降序）**"))
            out.append(B.table([
                {"key": "impact", "label": "金额影响(分)"}, {"key": "order", "label": "原单号"},
                {"key": "rid", "label": "原记录ID"}, {"key": "type", "label": "交易类型"},
                {"key": "ccy", "label": "币种"}, {"key": "period", "label": "周期"},
                {"key": "expected", "label": "预期"}, {"key": "actual", "label": "实际"},
                {"key": "diff", "label": "差额"}, {"key": "fee", "label": "费率版本"},
                {"key": "evid", "label": "证据完整度"}, {"key": "deadline", "label": "期限"},
                {"key": "action", "label": "可行动性"}, {"key": "cause", "label": "已证实原因"},
                {"key": "hypo", "label": "待验证假设"}, {"key": "next", "label": "下一步取证"},
                {"key": "src", "label": "证据来源"}, {"key": "expand", "label": "行膨胀"},
            ], [{
                "impact": abs(d["difference_cents"]), "order": d["source_order_no"], "rid": d["source_record_id"],
                "type": d["transaction_type"], "ccy": d["currency"], "period": d["period"],
                "expected": _money(d["expected_cents"], d["currency"]), "actual": _money(d["actual_cents"], d["currency"]),
                "diff": _money(d["difference_cents"], d["currency"]), "fee": d["fee_rate_version"] or "缺失",
                "evid": d["evidence_completeness"], "deadline": d["deadline"], "action": d["actionability"],
                "cause": d["confirmed_cause"] or "待核对", "hypo": d["hypothesis"], "next": d["next_evidence"],
                "src": d["evidence_source"], "expand": "是" if d["row_expansion_flag"] else "否",
            } for d in diffs]))
            fee_diffs = [d for d in diffs if d.get("transaction_type") in ("platform_fee", "fulfillment_fee", "ad_fee")]
            for d in fee_diffs:
                ev = d.get("dispute") or {}
                inner = [B.caption(ev.get("note", "")), B.table(
                    [{"key": "k", "label": "检查项"}, {"key": "v", "label": "内容"}],
                    [{"k": k, "v": v} for k, v in (ev.get("checklist") or {}).items()])]
                if ev.get("missing_items"):
                    inner.append(B.alert("warning", f"缺失项：{'、'.join(ev['missing_items'])}"))
                out.append(B.details(f"费用争议证据清单：{d['source_order_no']} · {d['transaction_type']} · {ev.get('status', '')}", inner))
        else:
            out.append(B.alert("success", "本期没有差异项。"))
        blocked = rec["match"]["blocked"]
        if blocked:
            out.append(B.details(f"被阻断记录 {len(blocked)} 条（不生成差异项）", [B.table(
                [{"key": "rid", "label": "记录ID"}, {"key": "order", "label": "订单号"},
                 {"key": "type", "label": "类型"}, {"key": "ccy", "label": "币种"},
                 {"key": "period", "label": "周期"}, {"key": "amount", "label": "金额(分)"},
                 {"key": "reason", "label": "原因"}],
                [{"rid": b["record_id"], "order": b["order_no"], "type": b["transaction_type"],
                  "ccy": b["currency"], "period": b["period"], "amount": b["amount_cents"],
                  "reason": b["reason"]} for b in blocked])]))

    elif sub == "m3_refund":
        out.append(B.markdown("### 退款成本回转（FR-052）"))
        out.append(B.caption("退款不自动冲回已核定净成本（auto_reverse_cost=False）；退回可售需检验记录、残次需检验 + 处置记录，缺依据 → 待补证据。"))
        rv = m3_service.refund_view(ds)
        if rv:
            out.append(B.table([
                {"key": "refund_id", "label": "退款单"}, {"key": "order_no", "label": "原单号"},
                {"key": "type", "label": "退款类型"}, {"key": "amount", "label": "退款金额"},
                {"key": "status", "label": "状态"}, {"key": "cost", "label": "成本动作"},
                {"key": "restock", "label": "库存动作"}, {"key": "evidence", "label": "需补证据"},
                {"key": "note", "label": "说明"},
            ], [{"refund_id": r["refund_id"], "order_no": r["order_no"], "type": r["refund_type"],
                 "amount": fmt_cents(r["refund_cents"], "$"), "status": r["status"], "cost": r["cost_action"],
                 "restock": r["restock_action"], "evidence": "、".join(r["evidence_required"]),
                 "note": r["note"]} for r in rv]))
        else:
            out.append(B.alert("info", "当前数据集没有退款记录。"))
    return B.page(SUBS.get(sub, sub), out)


# ----------------------------- 动作 -----------------------------

def _toast(kind: str, text: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"toast": {"kind": kind, "text": text}}
    out.update(extra)
    return out


def act_set_source(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    mode = p.get("mode") or MODE_GOLDEN
    state["m3_mode"] = mode
    if mode == MODE_GOLDEN and state.get("m3_upload_sig"):
        state["m3_dataset"] = m3_data.load_golden()
        state["m3_upload_sig"] = ""
    return {}


def act_upload(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    file = p.get("m3_file") or {}
    if not isinstance(file, dict) or not file.get("content"):
        return _toast("warning", "请先选择要上传的 CSV / JSON 文件。")
    name = str(file.get("filename") or "upload")
    try:
        state["m3_dataset"] = m3_data.load_uploaded(name, str(file.get("content")).encode("utf-8"))
        state["m3_upload_sig"] = name
        state["m3_mode"] = MODE_UPLOAD
        return _toast("success", f"已导入：{name}")
    except Exception as exc:  # noqa: BLE001 - 导入失败明确告诉用户
        return _toast("error", f"导入失败：{exc}")


def act_set_filters(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    if p.get("bridge_sku") is not None:
        state["m3_sku"] = p["bridge_sku"]
    if "from" in p:
        state["m3_from"] = p.get("from")
    if "to" in p:
        state["m3_to"] = p.get("to")
    if p.get("order") is not None:
        state["m3_order"] = p["order"]
    if p.get("sens_sku") is not None:
        state["m3_sens_sku"] = p["sens_sku"]
    if p.get("delta_yuan") not in (None, ""):
        try:
            state["m3_delta_yuan"] = float(p["delta_yuan"])
        except (TypeError, ValueError):
            pass
    if p.get("period") is not None:
        state["m3_period"] = p["period"]
    return {}


ACTIONS = {
    "m3_set_source": act_set_source,
    "m3_upload": act_upload,
    "m3_set_filters": act_set_filters,
}
