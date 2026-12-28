"""模块一 → 模块二 衔接（第 8 问裁定：只带对得上的字段，缺的留给模块二手填，不编默认值）。

能对上的字段（依据 14.1.1 / 14.1.2 字段表）：
- 供应商 name / 报价 price（CNY）/ 起订量 min_order_qty / 店铺评分+成交额 → quality_note 文本
- 利润测算的 cost_price（USD，仅作参考展示，不直接当模块二 unit_cost——模块二 unit_cost 是人民币采购单价）
对不上、必须由用户在模块二补齐的字段：交期 lead_time_days（规则与每家供应商）、合规 compliance、
箱规 carton、安全天数 safety_days、库存 on_hand / fba、销售窗口、预算 budget、观察日 as_of、SKU、unit_cost。
build_store_from_handoff 在缺任一必填字段时返回 ok=False + missing_fields（遇阻即停，绝不硬凑，9.2.3）。
"""
from __future__ import annotations

from datetime import date
from typing import Any, Optional

from module2_supply.models import (
    InventorySnapshot,
    ReplenishmentRule,
    SalesWindow,
    SkuMaster,
    Supplier,
)
from module2_supply.purchase import ERPStub
from module1_research.common import FX_CNY_PER_USD, fx_table, to_usd
from module1_research.manual_quotes import manual_quote_cost_usd
from module2_supply.repositories import SupplyChainStore

MISSING_FIELDS = [
    {"field": "lead_time_days", "label": "计划交期（天，用于目标库存）"},
    {"field": "safety_days", "label": "安全天数"},
    {"field": "carton", "label": "箱规（件/箱）"},
    {"field": "unit_cost", "label": "单位成本（元，用于货值）"},
    {"field": "budget", "label": "采购预算（元）"},
    {"field": "on_hand", "label": "现存库存（件）"},
    {"field": "fba", "label": "FBA 可售库存（件）"},
    {"field": "window", "label": "自然销售窗口（天数 / 销量 / 取消数）"},
    {"field": "as_of", "label": "观察日（YYYY-MM-DD）"},
    {"field": "sku_key", "label": "SKU 标识"},
    {"field": "supplier_fields", "label": "每家供应商的交期（天）与合规状态（compliance）"},
]


def build_handoff_from_result(result: dict[str, Any], manual_quotes: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """从 Pipeline 结果提取可衔接字段。缺模块一结果时返回带空列表的骨架。

    传入 manual_quotes（用户手动录入的真实报价）时优先于阶段结果（含演示兜底）：
    供应商行与成本参考都取手动报价，标注「用户录入（非爬取）」。
    """
    stages = {s["key"]: s for s in result.get("stages", [])}

    def _data(key: str) -> Optional[dict[str, Any]]:
        st = stages.get(key)
        if st and st.get("status") == "completed" and st.get("result"):
            return st["result"].get("data")
        return None

    sup_env = (stages.get("supplier_sourcing") or {}).get("result") or {}
    sup_data = _data("supplier_sourcing") or {}
    profit_data = _data("profit_calculation") or {}

    rows: list[dict[str, Any]] = []
    for s in sup_data.get("suppliers", []):
        rating = s.get("store_rating")
        revenue = s.get("total_revenue")
        if rating is not None and rating < 4.6:
            quality_note = f"模块一店铺评分 {rating}（偏低）"
        elif rating is not None:
            quality_note = f"模块一店铺评分 {rating}，近 90 天成交额约 ¥{revenue:,.0f}" if revenue else f"模块一店铺评分 {rating}"
        else:
            quality_note = "模块一未提供质量参考"
        rows.append({
            "name": s.get("name", ""),
            "platform": s.get("platform", "1688"),
            "price": s.get("price"),
            "moq": s.get("min_order_qty"),
            "store_rating": rating,
            "total_revenue": revenue,
            "product_url": s.get("product_url", ""),
            "quality_note": quality_note,
        })

    manual_used = bool(manual_quotes)
    if manual_used:
        # 模块二供应商报价是人民币口径：手报价若是外币，按当前汇率折成 CNY 再带入（原币与折算值写进质量备注）
        cny_rate = fx_table().get("CNY") or FX_CNY_PER_USD
        manual_rows: list[dict[str, Any]] = []
        for q in (manual_quotes or []):
            ccy = str(q.get("currency") or "CNY").upper()
            raw_price = float(q.get("price") or 0)
            if ccy == "CNY":
                cny_price: Optional[float] = round(raw_price, 2)
                note = "用户录入报价（非爬取，采购前需人工核实）"
            else:
                usd = to_usd(raw_price, ccy)
                cny_price = round(usd * cny_rate, 2) if usd is not None else None
                note = (f"用户录入报价（原币 {ccy} {raw_price:g}，按当前汇率约折 ¥{cny_price:g}；非爬取，采购前需人工核实）"
                        if cny_price is not None else
                        f"用户录入报价（原币 {ccy} {raw_price:g}，无可用汇率未折算；非爬取，采购前需人工核实）")
            manual_rows.append({
                "name": q.get("name", ""),
                "platform": q.get("platform", "1688"),
                "price": cny_price,
                "currency": "CNY",
                "original_currency": ccy,
                "original_price": raw_price,
                "moq": q.get("min_order_qty"),
                "store_rating": None,
                "total_revenue": None,
                "product_url": q.get("product_url", ""),
                "quality_note": note,
                "lead_time_days": q.get("lead_time_days"),
            })
        rows = manual_rows
    manual_cost = manual_quote_cost_usd(manual_quotes or []) if manual_used else None
    supplier_source = (
        {"source": "用户录入（非爬取）", "confidence": "Medium", "is_demo": False,
         "updated_at": sup_env.get("updated_at")}
        if manual_used else
        {"source": sup_env.get("source"), "confidence": sup_env.get("confidence"),
         "is_demo": sup_env.get("is_demo"), "updated_at": sup_env.get("updated_at")}
    )
    note = (
        "只带入能对应上的字段（供应商名称/报价/MOQ/质量参考）；交期、合规、箱规、安全天数、"
        "库存、销量窗口、预算、观察日、SKU、单位成本在模块一不存在，须在模块二手动填写；"
        "缺任一必填字段将按 9.2.3 遇阻即停，不自动补默认值。"
    )
    if manual_used:
        note += " 本次优先使用用户手动录入的真实报价（非爬取）；成本参考取手动最低报价按当前 CNY 汇率折 USD。"

    return {
        "keyword": result.get("keyword", ""),
        "marketplace": result.get("marketplace", "US"),
        "suppliers": rows,
        "cost_price_usd": manual_cost if manual_cost is not None else profit_data.get("cost_price"),
        "selling_price_usd": profit_data.get("selling_price"),
        "supplier_source": supplier_source,
        "missing_fields": MISSING_FIELDS,
        "note": note,
    }


def _is_missing(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _to_int(value: Any, label: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是整数") from exc


def _to_float(value: Any, label: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} 必须是数字") from exc


def build_store_from_handoff(handoff: dict[str, Any], form: dict[str, Any]) -> dict[str, Any]:
    """按模块二表单把交接字段 + 用户手填字段组装成 SupplyChainStore。

    缺字段 → {"ok": False, "missing_fields": [label...], "message": "遇阻即停：..."}，不构造 store。
    """
    missing: list[str] = []

    sku_key = str(form.get("sku_key") or "").strip()
    if not sku_key:
        missing.append("SKU 标识")
    as_of_raw = str(form.get("as_of") or "").strip()
    if not as_of_raw:
        missing.append("观察日")
    else:
        try:
            date.fromisoformat(as_of_raw)
        except ValueError:
            missing.append("观察日（格式须为 YYYY-MM-DD）")

    def need(field: str, label: str) -> Any:
        val = form.get(field)
        if _is_missing(val):
            missing.append(label)
        return val

    lead = need("lead_time_days", "计划交期（天）")
    safety = need("safety_days", "安全天数")
    carton = need("carton", "箱规（件/箱）")
    unit_cost = need("unit_cost", "单位成本（元）")
    budget = need("budget", "采购预算（元）")
    on_hand = need("on_hand", "现存库存（件）")
    fba = need("fba", "FBA 可售库存（件）")
    window_days = need("window_days", "销售窗口天数")
    qty_sold = need("qty_sold", "窗口销量")
    qty_cancelled = form.get("qty_cancelled", 0)
    if _is_missing(qty_cancelled):
        qty_cancelled = 0
    is_promo = bool(form.get("is_promo", False))

    raw_suppliers = form.get("suppliers") or handoff.get("suppliers") or []
    if not raw_suppliers:
        missing.append("供应商（至少一家）")

    supplier_specs: list[dict[str, Any]] = []
    for idx, s in enumerate(raw_suppliers, 1):
        name = str(s.get("name") or "").strip()
        row_missing: list[str] = []
        if not name:
            row_missing.append("名称")
        price = s.get("price")
        if _is_missing(price):
            row_missing.append("报价")
        moq = s.get("moq")
        if _is_missing(moq):
            row_missing.append("MOQ")
        st_lead = s.get("lead_time_days")
        if _is_missing(st_lead):
            row_missing.append("交期（天）")
        compliance = str(s.get("compliance") or "").strip()
        if not compliance:
            row_missing.append("合规状态")
        if row_missing:
            missing.append(f"供应商「{name or ('第 ' + str(idx) + ' 家')}」：" + "、".join(row_missing))
        supplier_specs.append({
            "supplier_id": f"SUP-M1-{idx:02d}", "name": name, "price": price, "moq": moq,
            "lead_time_days": st_lead, "compliance": compliance, "quality_note": s.get("quality_note") or None,
        })

    if missing:
        return {
            "ok": False, "store": None, "missing_fields": missing,
            "message": "遇阻即停：以下字段在模块一中不存在或未填写，请补齐后再运行 —— " + "；".join(missing),
        }

    try:
        rule_lead = _to_int(lead, "计划交期")
        rule_safety = _to_int(safety, "安全天数")
        rule_carton = _to_int(carton, "箱规")
        rule_cost = _to_float(unit_cost, "单位成本")
        rule_budget = _to_float(budget, "预算")
        inv_on_hand = _to_int(on_hand, "现存库存")
        inv_fba = _to_int(fba, "FBA 库存")
        w_days = _to_int(window_days, "销售窗口天数")
        w_sold = _to_int(qty_sold, "窗口销量")
        w_cancel = _to_int(qty_cancelled, "窗口取消数")
        if rule_carton <= 0:
            raise ValueError("箱规必须大于 0")
        if w_days <= 0:
            raise ValueError("销售窗口天数必须大于 0")
        if w_sold < 0:
            raise ValueError("窗口销量不能为负")

        suppliers: list[Supplier] = []
        for sp in supplier_specs:
            sp_price = _to_float(sp["price"], f"供应商 {sp['name']} 报价")
            sp_moq = _to_int(sp["moq"], f"供应商 {sp['name']} MOQ")
            sp_lead = _to_int(sp["lead_time_days"], f"供应商 {sp['name']} 交期")
            if sp_price <= 0:
                raise ValueError(f"供应商 {sp['name']} 报价必须大于 0")
            if sp_lead < 0:
                raise ValueError(f"供应商 {sp['name']} 交期不能为负")
            suppliers.append(Supplier(
                supplier_id=sp["supplier_id"], name=sp["name"], price=sp_price,
                lead_time_days=sp_lead, moq=sp_moq, compliance=sp["compliance"],
                quality_note=sp["quality_note"],
            ))
    except ValueError as exc:
        return {"ok": False, "store": None, "missing_fields": [str(exc)],
                "message": f"遇阻即停：{exc}"}

    rule_moq = min(s.moq for s in suppliers)
    store = SupplyChainStore()
    store.skus[sku_key] = SkuMaster(sku_key=sku_key, category=handoff.get("keyword") or "", carton=rule_carton, moq=rule_moq)
    store.sales_windows[sku_key] = [SalesWindow(window_days=w_days, qty_sold=w_sold,
                                                qty_cancelled=w_cancel, is_promo=is_promo)]
    store.inventory[sku_key] = InventorySnapshot(on_hand=inv_on_hand, fba=inv_fba, reserved=0,
                                                 unavailable=0, snapshot_at=as_of_raw)
    store.in_transit[sku_key] = []
    store.rules[sku_key] = ReplenishmentRule(
        lead_time_days=rule_lead, safety_days=rule_safety, moq=rule_moq, carton=rule_carton,
        unit_cost=rule_cost, budget=rule_budget,
    )
    store.suppliers[sku_key] = suppliers
    store.erp = ERPStub({s.supplier_id for s in suppliers})
    return {
        "ok": True, "store": store, "missing_fields": [],
        "message": f"已按手填字段构建模块二数据（SKU {sku_key}，{len(suppliers)} 家供应商）；规则 MOQ 取供应商最小起订量 {rule_moq}。",
        "sku_key": sku_key,
        "derived": {"rule_moq": rule_moq, "supplier_ids": [s.supplier_id for s in suppliers]},
    }
