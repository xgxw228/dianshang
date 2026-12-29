"""模块二（供应链计划）的 API 层：会话内保存 SupplyChainStore（内置金样数据 / ERP 只读复算 / 模块一衔接），
每个子页面返回结构化块；业务规则全部复用 module2_supply。"""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from core.settings import get_settings
from module1_research.handoff import build_store_from_handoff
from module2_supply import rbac
from module2_supply.control_plane import (
    AutonomyLevel,
    IllegalTransition,
    PolicyDenied,
    approve,
    reject,
)
from module2_supply.erp_mapping import DEFAULT_BUDGET_CNY, build_store_from_erp
from module2_supply.erp_read import ErpReadClient, ErpReadError
from module2_supply.explain import explain_replenishment, explain_run
from module2_supply.orchestrator import resume_run, run_supply_chain, run_to_dict
from module2_supply.purchase import (
    approval_to_dict,
    create_purchase_order,
    execute_purchase_order,
    po_to_dict,
)
from module2_supply.rbac import PermissionDenied, ROLE_LABELS
from module2_supply.replenishment import STOP_REASONS, run_replenishment
from module2_supply.seed import AS_OF, DEMO_KEY, SCENARIOS, SKU, build_demo_store
from module2_supply.suppliers import build_recommendation, rank_suppliers
from module2_supply.tracking import track_arrival

from . import blocks as B
from .util import auto_table

DEMO_SOURCE = "内置金样数据（默认）"
ERP_SOURCE = "ERP 只读快照（仅读取，不写回）"
ROLES = ["planner", "buyer", "viewer"]
SUBS = {
    "m2_replenish": "补货计算",
    "m2_supplier": "供应商选择",
    "m2_purchase": "采购单与审批",
    "m2_erp": "ERP 与到货",
    "m2_e2e": "端到端与恢复",
    "m2_ledger": "审计账本",
}


def _toast(kind: str, text: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"toast": {"kind": kind, "text": text}}
    out.update(extra)
    return out


def _init(state: dict) -> None:
    defaults = {
        "m2_store": None, "m2_sku": SKU, "m2_scenario": "main", "m2_role": "planner",
        "m2_autonomy": AutonomyLevel.SEMI_AUTO.value, "m2_last_rep": None,
        "m2_po_id": None, "m2_run_id": None, "m2_as_of": AS_OF, "m2_idem": DEMO_KEY,
        "m2_data_source": DEMO_SOURCE, "m2_erp_snapshot": None, "m2_erp_result": None,
        "m2_erp_sku": None, "m2_erp_verified": [], "m2_erp_built_key": None,
        "m2_handoff_active": False,
    }
    for k, v in defaults.items():
        state.setdefault(k, v)
    if state["m2_store"] is None and state.get("m2_data_source") == DEMO_SOURCE:
        state["m2_store"] = build_demo_store("main")


def _reset_m2_store(state: dict, scenario: str) -> None:
    state["m2_store"] = build_demo_store(scenario)
    state["m2_sku"] = SKU
    state["m2_last_rep"] = None
    state["m2_po_id"] = None
    state["m2_run_id"] = None
    state["m2_as_of"] = AS_OF
    state["m2_idem"] = DEMO_KEY
    state["m2_handoff_active"] = False
    state["m2_erp_result"] = None
    state["m2_handoff_built_msg"] = None


def _recommendation(store: Any, sku_key: str) -> dict[str, Any]:
    ranking = rank_suppliers(store.suppliers.get(sku_key, []))
    rec = build_recommendation(ranking["ranked"], ranking["excluded"])
    return {"ranking": ranking, "recommendation": rec}


# ----------------------------- ERP 只读面板 -----------------------------

def _erp_blocks(state: dict) -> list[dict[str, Any]]:
    settings = get_settings()
    out: list[dict[str, Any]] = []
    if not settings.erp_configured:
        out.append(B.alert("error", "ERP 未配置：请在 .env 填写 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET"))
        return out
    out.append(B.actions([B.button("重新拉取 ERP 只读快照（仅 GET）", "m2_erp_refresh", kind="default")]))
    snap = state.get("m2_erp_snapshot")
    if snap is None:
        out.append(B.alert("info", "尚未拉取快照：点上方按钮通过只读接口拉取 ERP 快照（仅登录换令牌 + GET，不写业务数据）。"))
        return out
    counts = "、".join(f"{k} {v} 条" for k, v in snap.raw_counts.items())
    out.append(B.alert("success", f"ERP 只读快照：拉取于 {snap.fetched_at}｜{snap.base_url}｜{counts}"))
    out.append(B.caption("只读约束：除登录换令牌外只发 GET；本地计算、采购单、审批、账本都在本机内存，绝不写回该 ERP。"))
    try:
        with ErpReadClient.from_settings(settings) as client:
            rows = client.candidates(snap, limit=40)
    except ErpReadError as exc:
        out.append(B.alert("error", f"读取 ERP 失败：{exc}"))
        return out
    if not rows:
        out.append(B.alert("warning", "快照里没有『有补货建议行且有生效报价』的 SKU，无法复算。"))
        return out
    by_sku = {str(r.get("sku")): r for r in rows}
    cand_skus = list(by_sku.keys())
    sku = state.get("m2_erp_sku") if state.get("m2_erp_sku") in cand_skus else (
        "Sony-WH-1000" if "Sony-WH-1000" in cand_skus else cand_skus[0])
    state["m2_erp_sku"] = sku
    state.setdefault("m2_erp_as_of", date.today().isoformat())
    state.setdefault("m2_erp_budget", float(DEFAULT_BUDGET_CNY))
    verified = list(state.get("m2_erp_verified") or [])
    fields = [
        B.field("erp_sku", "选择 ERP SKU（有补货建议且有生效报价）", "select", sku,
                options=[(s, f"{s}｜ERP 建议 {by_sku[s].get('suggested_qty')} 件｜生效报价 {by_sku[s].get('effective_quotes')} 家｜{by_sku[s].get('store_name') or ''}")
                         for s in cand_skus], live=True, span=2),
        B.field("erp_as_of", "观察日（YYYY-MM-DD）", "text", str(state.get("m2_erp_as_of"))),
        B.field("erp_budget", "采购预算（元，本地参数）", "number", float(state.get("m2_erp_budget")), min=0, step=100000),
    ]
    try:
        with ErpReadClient.from_settings(settings) as client:
            bundle = client.bundle(snap, sku)
    except ErpReadError as exc:
        out.append(B.alert("error", f"读取 ERP 失败：{exc}"))
        return out
    if bundle.product is None:
        out.append(B.alert("error", f"ERP 中没有 SKU {sku} 的 products 主数据。"))
        return out
    try:
        as_of = str(state.get("m2_erp_as_of") or "").strip()
        date.fromisoformat(as_of)
        preview = build_store_from_erp(bundle, as_of=as_of, verified_suppliers=verified,
                                       budget=float(state.get("m2_erp_budget") or 0))
    except ValueError:
        out.append(B.alert("error", "观察日格式应为 YYYY-MM-DD"))
        return out
    out.append(B.markdown("**供应商合规核实（方案 A：逐家人工勾选；未勾选的按 compliance=pending 被硬过滤剔除）**"))
    if not preview.supplier_options:
        out.append(B.alert("warning", "该 SKU 没有 status=effective 且 enabled 的报价 → 将无合规供应商可推荐。"))
    for o in preview.supplier_options:
        if not o["included"]:
            out.append(B.caption(f"○ {o['supplier_id']} {o['name']}：报价 {o['price']} {o['currency']}，已排除（不支持币种或报价无效）"))
            continue
        fields.append(B.field(
            f"verify_{o['supplier_id']}",
            f"我已核实合规：{o['supplier_id']} {o['name']}｜单价 ¥{o['price']}｜交期 {o['lead_time_days']} 天｜MOQ {o['moq']}｜报价单 {o['quote_no']}",
            "checkbox", o["supplier_id"] in verified))
    out.append(B.form("m2_erp_form", fields,
                      [B.button("应用并构建本地 store", "m2_erp_apply")], live=True,
                      auto_action="m2_erp_apply"))
    if not verified:
        out.append(B.alert("warning", "尚未勾选任何『已核实合规』的供应商：按 FR-024 会被硬过滤全部剔除，补货流程将以 no_compliant_supplier 遇阻停止。"))
    result = state.get("m2_erp_result")
    if result is not None:
        for w in result.warnings:
            out.append(B.alert("warning", w))
        if result.missing:
            out.append(B.alert("warning", "缺失字段（会触发对应停止条件或需补值）：" + "、".join(result.missing)))
        prov_rows = [{"field": x.get("field"), "value": x.get("value"), "source": x.get("source"), "note": x.get("note")}
                     for x in result.provenance]
        out.append(B.details("数据来源与口径假设（ERP 只读快照 → 本地复算）", [
            B.table([{"key": "field", "label": "字段"}, {"key": "value", "label": "取值"},
                     {"key": "source", "label": "来源"}, {"key": "note", "label": "口径/假设"}], prov_rows),
            B.caption("本地复算按 9.2.1：销量窗口由 daily_sales×30 折算；合规需人工核实；预算为本地参数；ERP 的 suggested_qty 只对照、不进公式。"),
        ]))
        ref = result.erp_reference
        out.append(B.details("ERP 自己的补货建议（仅对照，不进入本地公式）", [
            B.table([{"key": k, "label": lbl} for k, lbl in [
                ("no", "建议单号"), ("store", "店铺"), ("status", "状态"), ("generated", "生成时间"),
                ("daily", "日均销量"), ("fba", "FBA"), ("local", "本地可用"), ("inbound", "在途"),
                ("lead", "交期"), ("safety", "安全天数"), ("moq", "MOQ"), ("qty", "ERP 建议补货量"),
                ("order", "ERP 建议下单日"), ("stockout", "ERP 断货日")]],
                [{"no": ref.get("recommendation_no"), "store": ref.get("store_name"), "status": ref.get("status_text"),
                  "generated": ref.get("generated_at"), "daily": ref.get("daily_sales"), "fba": ref.get("fba_available"),
                  "local": ref.get("local_available"), "inbound": ref.get("inbound"), "lead": ref.get("lead_days"),
                  "safety": ref.get("safety_days"), "moq": ref.get("moq"), "qty": ref.get("suggested_qty"),
                  "order": ref.get("suggested_purchase_date"), "stockout": ref.get("stockout_date")}]),
            B.caption(ref.get("note", "")),
        ]))
    return out


# ----------------------------- 衔接表单 -----------------------------

def _handoff_blocks(state: dict) -> list[dict[str, Any]]:
    handoff = state.get("m1_handoff")
    if not handoff:
        return []
    out: list[dict[str, Any]] = [B.markdown("### 模块一 → 供应链计划 衔接：补齐缺失字段")]
    out.append(B.alert("info", "模块一只带入能对应上的字段（供应商名称、报价与币种、MOQ、交期〔手报价录入过则预填〕、质量参考）；"
                               "外币报价按当前汇率折成人民币带入，原始币种与金额写入供应商的质量备注。"
                               "模块一没有的字段标 * 必填，需手动填写；缺任一必填项按 9.2.3 遇阻即停，不自动补默认值。"))
    suppliers = handoff.get("suppliers", [])
    kw = handoff.get("keyword", "")
    g1 = "① 基本信息与补货规则"
    fields = [
        B.field("sku_key", "SKU 标识 *", "text", f"M1_{kw}", group=g1),
        B.field("as_of", "观察日（YYYY-MM-DD）*", "text", "", group=g1, placeholder="例如 2026-09-16"),
        B.field("lead_time_days", "计划交期（天）*", "text", "", group=g1, placeholder="例如 20"),
        B.field("safety_days", "安全天数 *", "text", "", group=g1, placeholder="例如 5"),
        B.field("carton", "箱规（件/箱）*", "text", "", group=g1, placeholder="例如 20"),
        B.field("unit_cost", "单位成本（元）*", "text", str(suppliers[0]["price"]) if suppliers else "", group=g1),
        B.field("budget", "采购预算（元）*", "text", "", group=g1, placeholder="例如 50000"),
        B.field("on_hand", "现存库存（件）*", "text", "", group=g1),
        B.field("fba", "FBA 可售库存（件）*", "text", "", group=g1),
        B.field("window_days", "销售窗口天数 *", "text", "30", group=g1),
        B.field("qty_sold", "窗口销量 *", "text", "", group=g1),
        B.field("qty_cancelled", "窗口取消数", "text", "0", group=g1),
        B.field("is_promo", "该窗口是活动窗口（活动窗口不算自然销量窗口）", "checkbox", False, group=g1),
    ]
    for i, s in enumerate(suppliers):
        g = f"② 供应商 {i + 1}：{s.get('name', '')}（平台 {s.get('platform')}｜{s.get('quality_note', '')}｜链接 {s.get('product_url', '') or '无'}）"
        lead_prefill = "" if s.get("lead_time_days") in (None, "") else str(s.get("lead_time_days"))
        fields.extend([
            B.field(f"sup_{i}_name", "", "hidden", s.get("name", ""), group=g),
            B.field(f"sup_{i}_price", "报价(¥)*", "text", str(s.get("price", "")), group=g),
            B.field(f"sup_{i}_moq", "MOQ*", "text", str(s.get("moq", "")), group=g),
            B.field(f"sup_{i}_lead_time_days", "交期(天)*", "text", lead_prefill, group=g),
            B.field(f"sup_{i}_compliance", "合规*", "select", "待填",
                    options=["待填", "ok", "pending", "rejected"], group=g),
            B.field(f"sup_{i}_quality_note", "质量备注", "text", s.get("quality_note", ""), group=g, span=2),
        ])
    out.append(B.form("m2_handoff_form", fields,
                      [B.button("按手填字段构建模块二数据", "m2_handoff_submit")]))
    msg = state.pop("m2_handoff_built_msg", None)
    if msg:
        out.append(B.alert("success", msg))
    return out


# ----------------------------- 子页面 -----------------------------

def _tab1(state: dict, store: Any, sku_key: str, role: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-019 ~ FR-023 补货数量计算（确定性公式，不调用模型）")]
    out.append(B.form("m2_replenish_form", [
        B.field("as_of", "观察日（YYYY-MM-DD）", "text", state.get("m2_as_of", AS_OF)),
        B.field("idem", "幂等键（idempotency_key）", "text", state.get("m2_idem", DEMO_KEY)),
    ], [B.button("计算补货量", "m2_run_replenish")], layout="inline"))
    rep = state.get("m2_last_rep")
    if not rep:
        out.append(B.caption("点击「计算补货量」。主场景金样：净缺口 230 → 建议 240 件，货值 ¥4,800，审批路由 approval。"))
        return out
    outcome = rep["outcome"]
    if outcome.get("status") == "stopped":
        out.append(B.alert("error", f"遇阻即停：{outcome.get('stop_reason')} —— {outcome.get('message')}"))
        out.append(B.caption("停止原因代码说明：" + "；".join(f"{k} {v}" for k, v in STOP_REASONS.items())))
    calc = rep.get("calculation")
    if not calc:
        return out
    if outcome.get("status") == "ok" and outcome.get("approval_route") is None and calc.get("suggested_qty", 0) <= 0:
        out.append(B.alert("info", "净缺口为 0：暂不补货。"))
    elif outcome.get("status") == "ok":
        out.append(B.alert("success", f"补货建议：{calc['suggested_qty']} 件，货值 ¥{calc['cargo_value_cny']:,.2f}｜审批路由：{outcome.get('approval_route')}"
                                     + ("（幂等命中：同一幂等键重复提交，返回原草稿）" if outcome.get("duplicated") else "")))
    out.append(B.metrics([
        ("日均销量", calc["daily_avg_sales"]), ("目标库存", calc["target_stock"]),
        ("有效在途", calc["effective_in_transit"]), ("净缺口", calc["net_gap"]),
        ("建议补货量", calc["suggested_qty"]), ("货值(¥)", f"{calc['cargo_value_cny']:,.2f}"),
    ]))
    out.append(B.markdown("**何时补 / 何时到 / 是否会断货**"))
    out.append(B.metrics([
        ("建议下单日", calc.get("suggested_order_date") or "暂不补"),
        ("预计到仓 ETA", calc["target_arrival_date"]),
        ("当前可售天数", calc.get("available_days") if calc.get("available_days") is not None else "—"),
        ("预计断货日", calc.get("stockout_date") or "—"),
    ]))
    if calc.get("stockout_risk"):
        out.append(B.alert("warning", "断货风险：新货预计到仓日晚于预计断货日。可接受断货期，或寻找交期更短的供应商。"))
    elif calc.get("suggested_qty", 0) > 0:
        out.append(B.alert("success", "按当前交期，新货到仓早于预计断货日，不断货。"))
    out.append(B.alert("info", explain_replenishment(rep)))
    erp_res = state.get("m2_erp_result")
    if erp_res:
        ref = erp_res.erp_reference
        erp_qty = ref.get("suggested_qty")
        out.append(B.markdown("**与 ERP 建议值对照（ERP 数值只对照，不进入本地公式）**"))
        cmp_items = [("本地复算建议补货量", calc["suggested_qty"]), ("ERP 建议补货量", erp_qty if erp_qty is not None else "—")]
        if erp_qty is not None:
            cmp_items.append(("差异（本地 − ERP）", f"{calc['suggested_qty'] - int(erp_qty):+d} 件"))
        cmp_items.append(("ERP 建议下单日 / 断货日", f"{ref.get('suggested_purchase_date') or '—'} / {ref.get('stockout_date') or '—'}"))
        out.append(B.metrics(cmp_items))
        out.append(B.caption("两侧口径可能不同：本地按 9.2.1 扣减现存/FBA/有效在途后按箱规上取整；差异如实并排显示，不做对齐、不覆盖本地结果。"))
    formula = (
        f"- 自然销售窗口：{calc['window_used']['window_days']} 天，售出 {calc['window_used']['qty_sold']} − 取消 "
        f"{calc['window_used']['qty_cancelled']} = 净销 {calc['window_used']['net_qty']} → 日均 {calc['daily_avg_sales']}\n"
        f"- 目标库存 = 日均 {calc['daily_avg_sales']} ×（交期 {calc['lead_time_days']} + 安全 {calc['safety_days']}） = {calc['target_stock']}\n"
        f"- 净缺口 = max(0, 目标库存 − 现存 {calc['on_hand']} − FBA {calc['fba']} − 有效在途 {calc['effective_in_transit']}) = {calc['net_gap']}\n"
        f"- 建议补货量 = ceil(max(净缺口, MOQ {calc['moq']}) ÷ 箱规 {calc['carton']}) × 箱规 = {calc['suggested_qty']}\n"
        f"- 货值 = {calc['suggested_qty']} × 单位成本 ¥{calc['unit_cost']} = ¥{calc['cargo_value_cny']:,.2f}（预算 ¥{calc['budget']:,.2f}）"
    )
    out.append(B.details("查看公式与在途抵扣明细", [B.markdown(formula), auto_table(calc["in_transit_detail"])]))
    return out


def _tab2(store: Any, sku_key: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-024 ~ FR-026 供应商合规过滤 + 加权评分 + 推荐理由")]
    out.append(B.caption("合规硬过滤：compliance ≠ ok 直接剔除；权重：价格 40% / 交期 30% / 质量 20% / MOQ 10%。"))
    bundle = _recommendation(store, sku_key)
    ranking, rec = bundle["ranking"], bundle["recommendation"]
    out.append(B.alert("success", "推荐：" + rec["reason"]) if rec["supplier"] else B.alert("warning", rec["reason"]))
    if ranking["ranked"]:
        rows = []
        for i, r in enumerate(ranking["ranked"], 1):
            dims = r["dimension_scores"]
            rows.append({"rank": i, "id": r["supplier_id"], "name": r["name"], "price": r["price"],
                         "lead": r["lead_time_days"], "moq": r["moq"], "note": r["quality_note"] or "—",
                         "p": dims["price"], "l": dims["lead_time"], "q": dims["quality"], "m": dims["moq"],
                         "score": r["score"]})
        out.append(B.table([
            {"key": "rank", "label": "排名"}, {"key": "id", "label": "ID"}, {"key": "name", "label": "名称"},
            {"key": "price", "label": "单价(¥)"}, {"key": "lead", "label": "交期(天)"}, {"key": "moq", "label": "MOQ"},
            {"key": "note", "label": "质量备注"}, {"key": "p", "label": "价格分"}, {"key": "l", "label": "交期分"},
            {"key": "q", "label": "质量分"}, {"key": "m", "label": "MOQ分"}, {"key": "score", "label": "综合得分"},
        ], rows))
    if ranking["excluded"]:
        out.append(B.alert("warning", "被合规硬过滤剔除：" + "、".join(
            f"{e['supplier_id']}（compliance={e['compliance']}）" for e in ranking["excluded"])))
    return out


def _tab3(state: dict, store: Any, sku_key: str, role: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-027 / FR-029 采购订单创建与审批流转")]
    out.append(B.caption("规则（已确认）：采购单一律走审批（写操作更严）；货值 ≤ 50 万 → 采购经理一级审批，> 50 万 → 采购经理 + 财务 + 负责人会签。"))
    rec = _recommendation(store, sku_key)
    rep = state.get("m2_last_rep")
    calc = (rep or {}).get("calculation") or {}
    best = rec["recommendation"].get("supplier")
    if not rep or not calc or calc.get("suggested_qty", 0) <= 0:
        out.append(B.alert("info", "请先在左侧「补货计算」得到有效的建议补货量。"))
    elif not best:
        out.append(B.alert("info", "当前无合规供应商可推荐，无法创建采购单。"))
    else:
        out.append(B.metrics([
            ("建议补货量", calc["suggested_qty"]),
            ("推荐供应商", f"{best['supplier_id']} {best['name']}"),
            ("单价(¥)", best["price"]),
            ("预计总价(¥)", f"{round(calc['suggested_qty'] * best['price'], 2):,.2f}"),
        ]))
        out.append(B.actions([B.button("创建采购单并提交审批", "m2_create_po")]))

    if not store.orders:
        return out
    po_ids = list(store.orders.keys())
    current = state.get("m2_po_id")
    po_id = current if current in po_ids else po_ids[-1]
    state["m2_po_id"] = po_id
    out.append(B.form("m2_po_pick_form", [
        B.field("po_id", "选择采购单", "select", po_id, options=po_ids, live=True),
    ], [], live=True, auto_action="m2_select_po", layout="inline"))
    po = store.orders[po_id]
    info = po_to_dict(po)
    out.append(B.metrics([
        ("采购单", po.po_id, po.status),
        ("数量 × 单价", f"{po.qty} × ¥{po.unit_price}"),
        ("总价(¥)", f"{po.total:,.2f}"),
        ("幂等键", po.idempotency_key),
    ]))
    out.append(B.caption(f"供应商 {po.supplier_id}｜SKU {po.sku_key}｜创建时间 {po.created_at}"
                         + (f"｜ERP 回执 {info['erp_receipt']['po_no']}" if info.get("erp_receipt") else "")))
    req = store.approvals.get(po.approval_id) if po.approval_id else None
    if req is None:
        return out
    out.append(B.markdown("**审批单**"))
    out.append(B.metrics([("审批单", req.approval_id), ("状态", req.state),
                          ("需要审批", "、".join(req.required_approvers) or "—"),
                          ("已批准", "、".join(req.approved_by) or "—")]))
    if req.state == "PENDING":
        pending = [x for x in req.required_approvers if x not in req.approved_by]
        out.append(B.form(f"m2_approval_form_{req.approval_id}", [
            B.field("approver", "审批人", "select", pending[0], options=pending),
            B.field("po_id", "", "hidden", po_id),
        ], [
            B.button("批准", "m2_approve"),
            B.button("驳回", "m2_reject", kind="danger"),
        ], layout="inline"))
    elif req.state == "APPROVED":
        out.append(B.alert("success", "审批已通过 → 可到左侧「ERP 与到货」写入 ERP。"))
    elif req.state == "REJECTED":
        out.append(B.alert("error", f"审批已被 {req.rejected_by} 驳回 → 该采购单不会写入 ERP。"))
    elif req.state == "EXECUTED":
        out.append(B.alert("success", "审批已执行（ERP 已写入）。"))
    out.append(B.details("查看采购单 / 审批单 JSON", [
        B.json_block({"purchase_order": info, "approval": approval_to_dict(req)})]))
    return out


def _tab4(state: dict, store: Any, role: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-028 客户 ERP 写入（打桩）与 FR-037 到货跟踪")]
    out.append(B.caption("ERP 写入前置：审批单必须为 APPROVED（状态机拦截未审批写入）；同一幂等键重复写入只返回同一个 PO 号。"))
    if state.get("m2_erp_result"):
        out.append(B.alert("info", "当前数据源是 ERP 只读快照：这里的『写入 ERP』只写本地 ERP 打桩（内存），不会写回那个只读 ERP，也不会在其库里留下任何单据。"))
    if not store.orders:
        out.append(B.alert("info", "暂无采购单，请先在左侧「采购单与审批」创建。"))
        return out
    po_ids = list(store.orders.keys())
    current = state.get("m2_po_id")
    po_id = current if current in po_ids else po_ids[-1]
    state["m2_po_id"] = po_id
    out.append(B.form("m2_erp_po_form", [
        B.field("po_id", "选择采购单（ERP）", "select", po_id, options=po_ids, live=True),
    ], [], live=True, auto_action="m2_select_po", layout="inline"))
    po = store.orders[po_id]
    req = store.approvals.get(po.approval_id) if po.approval_id else None
    out.append(B.metrics([("采购单", po.po_id, po.status), ("审批状态", req.state if req else "—"),
                          ("凭证", f"{po.qty} × ¥{po.unit_price}"), ("总价(¥)", f"{po.total:,.2f}")]))
    out.append(B.form("m2_erp_write_form", [B.field("po_id", "", "hidden", po_id)],
                      [B.button("写入 ERP（仅审批通过后允许）", "m2_erp_write")]))
    if po.erp_receipt:
        r = po.erp_receipt
        out.append(B.metrics([("ERP 回执 PO 号", r.po_no or "—"), ("是否受理", "是" if r.confirmed else "否"),
                              ("信息", r.message)]))
        if r.confirmed:
            supplier = next((s for s in store.suppliers.get(po.sku_key, []) if s.supplier_id == po.supplier_id), None)
            if supplier:
                arrival = track_arrival(po, supplier, state.get("m2_as_of", AS_OF))
                out.append(B.metrics([("预计到货 ETA", arrival.eta), ("到货状态", arrival.status),
                                      ("供应商交期", f"{supplier.lead_time_days} 天")]))
                out.append(B.caption(f"观察日 {state.get('m2_as_of', AS_OF)}：观察日 ≥ ETA 则 arrived，否则 scheduled。"))
    out.append(B.markdown("**全部采购单**"))
    out.append(auto_table([po_to_dict(p) for p in store.orders.values()]))
    return out


def _tab5(state: dict, store: Any, sku_key: str, role: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-034 / FR-035 / FR-041 端到端编排、检查点恢复、自然语言解释")]
    out.append(B.form("m2_e2e_form", [
        B.field("as_of", "端到端观察日", "text", state.get("m2_as_of", AS_OF)),
        B.field("idem", "端到端幂等键", "text", "e2e-1"),
    ], [B.button("一键运行端到端主链路", "m2_run_e2e")], layout="inline"))
    if not store.runs:
        out.append(B.caption("还没有端到端运行记录。"))
        return out
    run_ids = list(store.runs.keys())
    current = state.get("m2_run_id")
    run_id = current if current in run_ids else run_ids[-1]
    state["m2_run_id"] = run_id
    out.append(B.form("m2_run_pick_form", [
        B.field("run_id", "选择运行记录", "select", run_id, options=run_ids, live=True),
    ], [], live=True, auto_action="m2_select_run", layout="inline"))
    run = store.runs[run_id]
    out.append(B.metrics([
        ("运行", run.run_id, run.status),
        ("SKU / 观察日", f"{run.sku_key}", run.as_of),
        ("停止原因", run.stop_reason or "—"),
        ("检查点阶段", (run.checkpoint or {}).get("stage", "—")),
    ]))
    if run.status == "PENDING_APPROVAL":
        po = store.orders[run.purchase_order["po_id"]]
        req = store.approvals[po.approval_id]
        if req.state == "APPROVED":
            out.append(B.alert("info", f"检查点：审批已通过，等待从检查点恢复（审批单 {req.approval_id}，状态 {req.state}）。"
                                       "点击下方「从检查点恢复」后会写入 ERP 并继续到货跟踪。"))
        elif req.state == "PENDING":
            out.append(B.alert("warning", f"检查点：等待审批（审批单 {req.approval_id}，状态 {req.state}，需要 {'、'.join(req.required_approvers)}）。"
                                         "审批未完成时恢复运行会保持 PENDING_APPROVAL，不会写 ERP。"))
        else:
            out.append(B.alert("error", f"检查点：审批状态 {req.state}（审批单 {req.approval_id}），恢复运行不会写入 ERP。"))
        pending = [x for x in req.required_approvers if x not in req.approved_by]
        if req.state == "PENDING" and pending:
            out.append(B.actions([B.button(f"批准（{a}）", "m2_e2e_approve",
                                           {"run_id": run_id, "approver": a}, kind="default") for a in pending]))
        out.append(B.actions([B.button("从检查点恢复（resume）", "m2_resume", {"run_id": run_id})]))
    elif run.status == "COMPLETED" and run.arrival:
        out.append(B.alert("success", f"闭环完成：ERP 回执 {(run.purchase_order or {}).get('erp_receipt', {}).get('po_no', '—')}，"
                                     f"预计到货 {run.arrival['eta']}（{run.arrival['status']}）。"))
    elif run.status == "STOPPED":
        out.append(B.alert("error", f"已停止：{run.stop_reason} —— {STOP_REASONS.get(run.stop_reason, '')}"))
    out.append(B.markdown("**运行解释（确定性拼装，只解释不演算）**"))
    out.append(B.alert("info", explain_run(run)))
    out.append(B.details("查看运行记录 JSON", [B.json_block(run_to_dict(run))]))
    out.append(B.markdown("**全部运行记录**"))
    out.append(B.table([{"key": "run_id", "label": "run_id"}, {"key": "sku_key", "label": "sku_key"},
                        {"key": "as_of", "label": "as_of"}, {"key": "status", "label": "status"},
                        {"key": "stop_reason", "label": "stop_reason"}, {"key": "checkpoint", "label": "checkpoint"}],
                       [{"run_id": r.run_id, "sku_key": r.sku_key, "as_of": r.as_of, "status": r.status,
                         "stop_reason": r.stop_reason or "—", "checkpoint": (r.checkpoint or {}).get("stage", "—")}
                        for r in store.runs.values()]))
    return out


def _tab6(state: dict, store: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [B.markdown("##### FR-033 / FR-040 动作账本审计")]
    if not store.ledger:
        out.append(B.alert("info", "账本为空：先执行补货 / 建单 / 审批 / ERP 等动作。"))
        return out
    rows = [{"record_id": r.record_id, "action_type": r.action_type, "object_ref": r.object_ref,
             "risk_level": r.risk_level, "outcome": r.outcome, "approval_id": r.approval_id or "—",
             "idempotency_key": r.idempotency_key or "—", "policy_version": r.policy_version,
             "created_at": r.created_at} for r in store.ledger]
    out.append(B.metrics([("总记录", len(rows))] + [
        (f"{lvl} 风险", sum(1 for r in rows if r["risk_level"] == lvl)) for lvl in ("LOW", "MEDIUM", "HIGH")]))
    flt = state.get("m2_ledger_filter") or {}
    action_types = sorted({r["action_type"] for r in rows})
    a_sel = flt.get("action_type") or "全部"
    r_sel = flt.get("risk") or "全部"
    kw = flt.get("kw") or ""
    out.append(B.form("m2_ledger_filter", [
        B.field("action_type", "动作类型", "select", a_sel, options=["全部"] + action_types, live=True),
        B.field("risk", "风险等级", "select", r_sel, options=["全部", "LOW", "MEDIUM", "HIGH"], live=True),
        B.field("kw", "object_ref / outcome 包含", "text", kw),
    ], [], live=True, auto_action="m2_ledger_filter", layout="inline"))
    view = rows
    if a_sel != "全部":
        view = [r for r in view if r["action_type"] == a_sel]
    if r_sel != "全部":
        view = [r for r in view if r["risk_level"] == r_sel]
    if kw.strip():
        k = kw.strip().lower()
        view = [r for r in view if k in str(r["object_ref"]).lower() or k in str(r["outcome"]).lower()]
    out.append(B.table([{"key": c, "label": c} for c in ["record_id", "action_type", "object_ref", "risk_level",
                                                          "outcome", "approval_id", "idempotency_key",
                                                          "policy_version", "created_at"]], view))
    out.append(B.caption(f"筛选后 {len(view)} / {len(rows)} 条｜当前策略版本 {store.policy_version}｜自治档 {store.autonomy}"))
    return out


def build_page(state: dict, sub: str = "m2_replenish") -> dict[str, Any]:
    _init(state)
    out: list[dict[str, Any]] = [B.hero(
        "MODULE 02 · SUPPLY CHAIN", "供应链计划 Agent",
        "亚马逊 FBA 自动补货：补货数量计算 → 供应商选择 → 采购订单 → 审批 → ERP 写入（本地打桩）→ 到货跟踪；"
        "全程可复算、可审计、可人工把关（权限 + 审批 + 账本）。",
        SUBS.get(sub, sub),
    )]
    cur_source = state.get("m2_data_source", DEMO_SOURCE)
    if cur_source == ERP_SOURCE:
        out.append(B.form("m2_ctx_form", [
            B.field("source", "数据源", "select", cur_source, options=[DEMO_SOURCE, ERP_SOURCE], live=True, span=2),
            B.field("role", "当前角色（RBAC）", "select", state.get("m2_role", "planner"),
                    options=[(r, ROLE_LABELS[r]) for r in ROLES], live=True),
            B.field("autonomy", "自治档位", "select", state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value),
                    options=[x.value for x in AutonomyLevel], live=True),
        ], [], live=True, auto_action="m2_set_ctx", layout="inline"))
        out.extend(_erp_blocks(state))
        store = state.get("m2_store")
        if store is None:
            return B.page(SUBS.get(sub, sub), out)
        store.autonomy = state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value)
        sku_key = state.get("m2_sku", "")
        role = state.get("m2_role", "planner")
        erp_res = state.get("m2_erp_result")
        ref = erp_res.erp_reference if erp_res else {}
        out.append(B.caption(
            f"数据源：ERP 只读快照（拉取于 {erp_res.fetched_at if erp_res else '—'}，只读不写回）｜角色：{ROLE_LABELS.get(role, role)}｜"
            f"自治档：{store.autonomy}｜策略版本：{store.policy_version}"
            + (f"｜ERP 建议补货量（对照）：{ref.get('suggested_qty')}" if ref else "")))
    else:
        store = state.get("m2_store")
        if store is None:
            store = build_demo_store(state.get("m2_scenario") or "main")
            state["m2_store"] = store
        store.autonomy = state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value)
        if not store.skus:
            out.append(B.alert("warning", "当前 store 没有 SKU 数据，请重置为默认数据或通过衔接表单构建。"))
            return B.page(SUBS.get(sub, sub), out)
        sku_options = list(store.skus.keys())
        cur = state.get("m2_sku")
        sku_key = cur if cur in sku_options else sku_options[0]
        state["m2_sku"] = sku_key
        scenario = state.get("m2_scenario", "main")
        ctx_fields = [
            B.field("source", "数据源", "select", DEMO_SOURCE, options=[DEMO_SOURCE, ERP_SOURCE], live=True, span=2),
            B.field("scenario", "金样场景", "select", scenario, live=True,
                    options=[(k, SCENARIOS[k]) for k in SCENARIOS]),
            B.field("role", "当前角色（RBAC）", "select", state.get("m2_role", "planner"),
                    options=[(r, ROLE_LABELS[r]) for r in ROLES], live=True),
            B.field("autonomy", "自治档位", "select", state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value),
                    options=[x.value for x in AutonomyLevel], live=True),
            B.field("sku", "当前 SKU", "select", sku_key, options=sku_options, live=True),
        ]
        out.append(B.form("m2_ctx_form", ctx_fields,
                          [B.button("重置为默认数据", "m2_reset_demo", kind="default")],
                          live=True, auto_action="m2_set_ctx", layout="inline"))
        if state.get("m2_handoff_active"):
            out.append(B.caption("当前数据：模块一衔接手填构建（非内置金样）。"))
        out.extend(_handoff_blocks(state))
        store = state.get("m2_store")
        sku_key = state.get("m2_sku", sku_key)
        role = state.get("m2_role", "planner")
        out.append(B.caption(f"当前场景：{SCENARIOS.get(scenario, scenario)}｜角色：{ROLE_LABELS.get(role, role)}｜"
                             f"自治档：{store.autonomy}｜策略版本：{store.policy_version}"))

    if sub == "m2_replenish":
        out.extend(_tab1(state, store, sku_key, role))
    elif sub == "m2_supplier":
        out.extend(_tab2(store, sku_key))
    elif sub == "m2_purchase":
        out.extend(_tab3(state, store, sku_key, role))
    elif sub == "m2_erp":
        out.extend(_tab4(state, store, role))
    elif sub == "m2_e2e":
        out.extend(_tab5(state, store, sku_key, role))
    elif sub == "m2_ledger":
        out.extend(_tab6(state, store))
    return B.page(SUBS.get(sub, sub), out)


# ----------------------------- 动作 -----------------------------

def act_set_ctx(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    cur_source = state.get("m2_data_source", DEMO_SOURCE)
    src = p.get("source", cur_source)
    if src != cur_source:
        state["m2_data_source"] = src
        state["m2_handoff_active"] = False
        if src == DEMO_SOURCE:
            _reset_m2_store(state, p.get("scenario") or state.get("m2_scenario") or "main")
        else:
            state["m2_store"] = None
            state["m2_erp_result"] = None
            state["m2_erp_sku"] = None
            state["m2_erp_verified"] = []
            state["m2_erp_built_key"] = None
            state["m2_last_rep"] = None
            state["m2_po_id"] = None
            state["m2_run_id"] = None
    if "scenario" in p and p.get("scenario"):
        state["m2_scenario"] = p["scenario"]
    if "role" in p and p.get("role"):
        state["m2_role"] = p["role"]
    if "autonomy" in p and p.get("autonomy"):
        state["m2_autonomy"] = p["autonomy"]
    if state.get("m2_store") is not None:
        state["m2_store"].autonomy = state.get("m2_autonomy", AutonomyLevel.SEMI_AUTO.value)
    if p.get("sku") and state.get("m2_store") is not None and p["sku"] in state["m2_store"].skus:
        state["m2_sku"] = p["sku"]
    return {}


def act_reset_demo(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    scenario = p.get("scenario") or state.get("m2_scenario") or "main"
    state["m2_scenario"] = scenario
    state["m2_data_source"] = DEMO_SOURCE
    _reset_m2_store(state, scenario)
    return _toast("success", f"已重置数据：{SCENARIOS.get(scenario, scenario)}")


def act_select_po(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    if p.get("po_id"):
        state["m2_po_id"] = str(p["po_id"])
    return {}


def act_select_run(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    if p.get("run_id"):
        state["m2_run_id"] = str(p["run_id"])
    return {}


def act_run_replenish(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    role = state.get("m2_role", "planner")
    as_of = str(p.get("as_of") or "").strip()
    idem = str(p.get("idem") or "").strip()
    rbac.require(role, "run")
    rep = run_replenishment(store, sku_key=state.get("m2_sku", SKU), as_of=as_of, idempotency_key=idem)
    state["m2_last_rep"] = rep
    state["m2_as_of"] = as_of
    state["m2_idem"] = idem
    outcome = rep["outcome"]
    if outcome.get("status") == "stopped":
        return _toast("error", f"遇阻即停：{outcome.get('stop_reason')} —— {outcome.get('message')}")
    return {}


def act_create_po(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    role = state.get("m2_role", "planner")
    sku_key = state.get("m2_sku", SKU)
    calc = (state.get("m2_last_rep") or {}).get("calculation") or {}
    best = _recommendation(store, sku_key)["recommendation"].get("supplier")
    if not calc or calc.get("suggested_qty", 0) <= 0 or not best:
        return _toast("warning", "当前没有可用的建议补货量或合规供应商，无法创建采购单。")
    rbac.require(role, "run")
    po = create_purchase_order(store, sku_key=sku_key, supplier_id=best["supplier_id"],
                               qty=calc["suggested_qty"], unit_price=best["price"],
                               idempotency_key=state.get("m2_idem", DEMO_KEY))
    state["m2_po_id"] = po.po_id
    return _toast("success", f"已创建采购单 {po.po_id}（状态 {po.status}），并生成审批单 {po.approval_id}。")


def act_approve(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    po = store.orders.get(p.get("po_id") or state.get("m2_po_id"))
    req = store.approvals.get(po.approval_id) if po and po.approval_id else None
    if req is None:
        return _toast("error", "审批单不存在。")
    approver = str(p.get("approver") or "").strip()
    approve(req, approver)
    return _toast("success", f"{approver} 已批准，当前状态 {req.state}")


def act_reject(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    po = store.orders.get(p.get("po_id") or state.get("m2_po_id"))
    req = store.approvals.get(po.approval_id) if po and po.approval_id else None
    if req is None:
        return _toast("error", "审批单不存在。")
    approver = str(p.get("approver") or "").strip()
    reject(req, approver)
    return _toast("warning", f"{approver} 已驳回，当前状态 {req.state}")


def act_erp_write(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    role = state.get("m2_role", "planner")
    po_id = p.get("po_id") or state.get("m2_po_id")
    po = store.orders.get(po_id)
    if po is None:
        return _toast("error", "采购单不存在。")
    rbac.require(role, "resume")
    receipt = execute_purchase_order(store, po, state.get("m2_as_of", AS_OF))
    if receipt.confirmed:
        return _toast("success", f"ERP 已受理：PO 号 {receipt.po_no}（{receipt.message}）")
    return _toast("error", f"ERP 拒绝：{receipt.message}")


def act_run_e2e(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    role = state.get("m2_role", "planner")
    as_of = str(p.get("as_of") or "").strip()
    idem = str(p.get("idem") or "").strip()
    rbac.require(role, "run")
    run = run_supply_chain(store, sku_key=state.get("m2_sku", SKU), as_of=as_of,
                           idempotency_key=idem, role=role)
    state["m2_run_id"] = run.run_id
    state["m2_as_of"] = as_of
    state["m2_po_id"] = (run.purchase_order or {}).get("po_id") or state.get("m2_po_id")
    return _toast("success", f"运行 {run.run_id} 完成，状态：{run.status}")


def act_e2e_approve(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    run = store.runs.get(p.get("run_id") or state.get("m2_run_id"))
    if run is None or not run.purchase_order:
        return _toast("error", "运行记录不存在。")
    po = store.orders[run.purchase_order["po_id"]]
    req = store.approvals[po.approval_id]
    approver = str(p.get("approver") or "").strip()
    approve(req, approver)
    return _toast("success", f"{approver} 已批准，当前状态 {req.state}")


def act_resume(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    store = state.get("m2_store")
    role = state.get("m2_role", "planner")
    resume_run(store, run_id=p.get("run_id") or state.get("m2_run_id"),
               as_of=state.get("m2_as_of", AS_OF), role=role)
    return {}


def act_ledger_filter(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    state["m2_ledger_filter"] = {
        "action_type": p.get("action_type") or "全部",
        "risk": p.get("risk") or "全部",
        "kw": p.get("kw") or "",
    }
    return {}


def act_handoff_submit(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    handoff = state.get("m1_handoff")
    if not handoff:
        return _toast("warning", "当前没有模块一送来的交接数据。")
    supplier_fields: dict[int, dict[str, Any]] = {}
    for k, v in p.items():
        if isinstance(k, str) and k.startswith("sup_"):
            rest = k[4:]
            idx_str, _, fname = rest.partition("_")
            if idx_str.isdigit():
                supplier_fields.setdefault(int(idx_str), {})[fname] = v
    supplier_rows = []
    for idx in sorted(supplier_fields):
        row = supplier_fields[idx]
        comp = str(row.get("compliance") or "").strip()
        supplier_rows.append({
            "name": row.get("name"), "price": row.get("price"), "moq": row.get("moq"),
            "lead_time_days": row.get("lead_time_days"),
            "compliance": "" if comp == "待填" else comp,
            "quality_note": row.get("quality_note"),
        })
    form = {
        "sku_key": p.get("sku_key"), "as_of": p.get("as_of"), "lead_time_days": p.get("lead_time_days"),
        "safety_days": p.get("safety_days"), "carton": p.get("carton"), "unit_cost": p.get("unit_cost"),
        "budget": p.get("budget"), "on_hand": p.get("on_hand"), "fba": p.get("fba"),
        "window_days": p.get("window_days"), "qty_sold": p.get("qty_sold"),
        "qty_cancelled": p.get("qty_cancelled", 0), "is_promo": bool(p.get("is_promo", False)),
        "suppliers": supplier_rows,
    }
    out = build_store_from_handoff(handoff, form)
    if out["ok"]:
        state["m2_store"] = out["store"]
        state["m2_sku"] = out["sku_key"]
        state["m2_last_rep"] = None
        state["m2_po_id"] = None
        state["m2_run_id"] = None
        state["m2_as_of"] = str(form["as_of"]).strip()
        state["m2_handoff_active"] = True
        state["m2_erp_result"] = None
        state["m2_data_source"] = DEMO_SOURCE
        state["m2_handoff_built_msg"] = out["message"]
        return _toast("success", out["message"])
    msg = out["message"]
    return _toast("error", msg)


def act_erp_refresh(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    try:
        settings = get_settings()
        with ErpReadClient.from_settings(settings) as client:
            snap = client.snapshot(force=True)
    except ErpReadError as exc:
        return _toast("error", f"读取 ERP 失败：{exc}")
    state["m2_erp_snapshot"] = snap
    state["m2_erp_result"] = None
    state["m2_erp_sku"] = None
    state["m2_erp_verified"] = []
    state["m2_erp_built_key"] = None
    state["m2_store"] = None
    return _toast("success", "已拉取 ERP 只读快照（仅 GET）。")


def act_erp_apply(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    settings = get_settings()
    snap = state.get("m2_erp_snapshot")
    if snap is None:
        return _toast("warning", "请先拉取 ERP 只读快照。")
    sku = str(p.get("erp_sku") or state.get("m2_erp_sku") or "")
    as_of = str(p.get("erp_as_of") or state.get("m2_erp_as_of") or "").strip()
    try:
        date.fromisoformat(as_of)
        budget = float(p.get("erp_budget", state.get("m2_erp_budget") or DEFAULT_BUDGET_CNY))
    except (TypeError, ValueError):
        return _toast("error", "观察日格式应为 YYYY-MM-DD / 预算必须是数字。")
    verified = [k[len("verify_"):] for k, v in p.items() if str(k).startswith("verify_") and v]
    state["m2_erp_sku"] = sku
    state["m2_erp_as_of"] = as_of
    state["m2_erp_budget"] = budget
    state["m2_erp_verified"] = verified
    try:
        with ErpReadClient.from_settings(settings) as client:
            bundle = client.bundle(snap, sku)
    except ErpReadError as exc:
        return _toast("error", f"读取 ERP 失败：{exc}")
    if bundle.product is None:
        return _toast("error", f"ERP 中没有 SKU {sku} 的 products 主数据。")
    result = build_store_from_erp(bundle, as_of=as_of, verified_suppliers=verified, budget=budget)
    built_key = (snap.fetched_at, sku, as_of, tuple(sorted(verified)), round(float(budget), 2))
    state["m2_store"] = result.store
    state["m2_erp_result"] = result
    state["m2_erp_built_key"] = built_key
    state["m2_sku"] = sku
    state["m2_as_of"] = as_of
    state["m2_last_rep"] = None
    state["m2_po_id"] = None
    state["m2_run_id"] = None
    state["m2_handoff_active"] = False
    return {}


def act_set_erp_verified(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    return act_erp_apply(state, p)


ACTIONS = {
    "m2_set_ctx": act_set_ctx,
    "m2_reset_demo": act_reset_demo,
    "m2_select_po": act_select_po,
    "m2_select_run": act_select_run,
    "m2_run_replenish": act_run_replenish,
    "m2_create_po": act_create_po,
    "m2_approve": act_approve,
    "m2_reject": act_reject,
    "m2_erp_write": act_erp_write,
    "m2_run_e2e": act_run_e2e,
    "m2_e2e_approve": act_e2e_approve,
    "m2_resume": act_resume,
    "m2_ledger_filter": act_ledger_filter,
    "m2_handoff_submit": act_handoff_submit,
    "m2_erp_refresh": act_erp_refresh,
    "m2_erp_apply": act_erp_apply,
    "m2_set_erp_verified": act_set_erp_verified,
}
