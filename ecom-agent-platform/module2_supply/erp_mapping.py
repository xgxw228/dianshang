"""模块二 —— ERP 只读快照 → 本地 SupplyChainStore 映射（只进不出，绝不写回 ERP）。

口径（与 9.2.1 / 14.1.2 对齐，改了什么、哪里是假设都在 provenance / warnings 里写明）：
- 销量窗口：ERP 只给日均销量 daily_sales，这里折算成 30 天自然窗口（窗口销量 = round(daily_sales × 30)）
- 库存：现存 = stock/balances 中非 FBA/平台仓的 available 合计；FBA = FBA/平台仓 available 合计
  （若该 SKU 没有 FBA/平台仓库存行，则退回用 replenishment.fba_available）
- 在途：replenishment.inbound 只有数量没有到仓日 → 假设预计到仓日 = 观察日 + 交期（confirmed=True）
- 补货规则：交期 lead_days、安全天数 safety_days、MOQ 取 replenishment 行，缺了回退 products / 参数
- 箱规 = products.default_carton_qty；单价 = products.cost（缺失回退到最低报价）
- 预算：ERP 没有预算字段 → 本地参数（默认 ¥10,000,000，页面上标「本地参数」）
- 供应商：取 supplier-quotes 中 status=effective 且 enabled=true 的报价，同一供应商多条报价取最低价；
  合规采用「方案 A」：必须由用户在界面上逐家勾选「已核实合规」，未勾选的 compliance=pending 会被硬过滤
- 非 CNY 报价不自动换汇，直接排除并写进 warnings
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Optional

from module2_supply.erp_read import FBA_WAREHOUSE_TYPES, ErpSkuBundle
from module2_supply.models import (
    InventorySnapshot,
    InTransitShipment,
    ReplenishmentRule,
    SalesWindow,
    SkuMaster,
    Supplier,
)
from module2_supply.purchase import ERPStub
from module2_supply.repositories import SupplyChainStore

DEFAULT_WINDOW_DAYS = 30
DEFAULT_BUDGET_CNY = 10_000_000.0
SUPPORTED_CURRENCY = "CNY"


@dataclass
class ErpMappingResult:
    store: SupplyChainStore
    sku_key: str
    as_of: str
    provenance: list[dict] = field(default_factory=list)      # 字段 / 取值 / 来源 / 口径或假设
    erp_reference: dict = field(default_factory=dict)         # ERP 自己的建议值（只对照，不进公式）
    supplier_options: list[dict] = field(default_factory=list)  # 全部生效报价（供界面勾选合规）
    missing: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    fetched_at: str = ""
    erp_base_url: str = ""


def _to_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value: Any) -> Optional[int]:
    num = _to_float(value)
    return int(num) if num is not None else None


def _pick_replenishment(rows: list[dict]) -> Optional[dict]:
    """同 SKU 多条补货建议：取 generated_at 最新的一条（其次 id 最大）。"""
    if not rows:
        return None
    return max(rows, key=lambda r: (str(r.get("generated_at") or ""), r.get("id") or 0))


def _split_stock(stock_rows: list[dict]) -> tuple[int, int, bool]:
    """返回 (现存非FBA合计, FBA/平台仓合计, 是否有FBA/平台仓行)。"""
    on_hand = 0
    fba = 0
    has_fba_rows = False
    for row in stock_rows:
        available = _to_int(row.get("available")) or 0
        if str(row.get("_warehouse_type") or "") in FBA_WAREHOUSE_TYPES:
            has_fba_rows = True
            fba += available
        else:
            on_hand += available
    return on_hand, fba, has_fba_rows


def _normalize_quotes(
    quotes: list[dict], *, verified: set[str], fallback_lead: int
) -> tuple[list[Supplier], list[dict], list[str]]:
    warnings: list[str] = []
    effective = [q for q in quotes if q.get("status") == "effective" and q.get("enabled")]
    by_supplier: dict[str, dict] = {}
    for q in effective:
        sid = str(q.get("supplier_id") if q.get("supplier_id") is not None else q.get("supplier_code"))
        if sid not in by_supplier:
            by_supplier[sid] = q
            continue
        prev = _to_float(by_supplier[sid].get("unit_price")) or float("inf")
        cur = _to_float(q.get("unit_price")) or float("inf")
        if cur < prev:
            by_supplier[sid] = q

    suppliers: list[Supplier] = []
    options: list[dict] = []
    for sid, q in by_supplier.items():
        supplier_id = f"ERP-{sid}"
        price = _to_float(q.get("unit_price"))
        lead = _to_int(q.get("lead_days")) or fallback_lead
        moq = _to_int(q.get("minimum_quantity")) or 1
        currency = str(q.get("currency") or SUPPORTED_CURRENCY).upper()
        is_verified = supplier_id in verified or sid in verified
        included = currency == SUPPORTED_CURRENCY and price is not None and price > 0
        option = {
            "supplier_id": supplier_id,
            "erp_supplier_id": q.get("supplier_id"),
            "erp_supplier_code": q.get("supplier_code"),
            "name": str(q.get("supplier_name") or supplier_id),
            "price": price,
            "lead_time_days": lead,
            "moq": moq,
            "currency": currency,
            "quote_no": q.get("quote_no"),
            "verified": is_verified,
            "compliance": "ok" if is_verified else "pending",
            "included": included,
        }
        if not included:
            if currency != SUPPORTED_CURRENCY:
                warnings.append(
                    f"供应商 {option['name']} 的报价币种是 {currency}，未自动换汇，已排除"
                )
            else:
                warnings.append(f"供应商 {option['name']} 的报价无效（unit_price={q.get('unit_price')}），已排除")
        options.append(option)
        if not included:
            continue
        suppliers.append(
            Supplier(
                supplier_id=supplier_id,
                name=option["name"],
                price=float(price),
                lead_time_days=int(lead),
                moq=int(moq),
                compliance="ok" if is_verified else "pending",
                quality_note=None,
            )
        )
    options.sort(key=lambda o: (not o["included"], o["price"] if o["price"] is not None else float("inf"), o["supplier_id"]))
    return suppliers, options, warnings


def build_store_from_erp(
    bundle: ErpSkuBundle,
    *,
    as_of: str,
    verified_suppliers: Iterable[str] = (),
    budget: float = DEFAULT_BUDGET_CNY,
    window_days: int = DEFAULT_WINDOW_DAYS,
    safety_days_override: Optional[int] = None,
    lead_time_override: Optional[int] = None,
) -> ErpMappingResult:
    """把只读快照里一个 SKU 装配成本地 store（不调用任何 ERP 写接口）。"""
    product = bundle.product
    if product is None:
        raise ValueError(f"ERP 中没有 SKU {bundle.sku} 的 products 主数据，无法建立本地 store")

    sku = bundle.sku
    as_of_date = date.fromisoformat(as_of)
    repl = _pick_replenishment(bundle.replenishment_rows) or {}
    provenance: list[dict] = []
    missing: list[str] = []
    warnings: list[str] = []

    # ---- 主数据 ----
    category = str(product.get("category") or "")
    carton = _to_int(product.get("default_carton_qty"))
    if carton is None or carton <= 0:
        carton = 0
        missing.append("default_carton_qty")
    base_moq = _to_int(repl.get("moq")) or _to_int(product.get("moq")) or 1
    provenance.append({"field": "商品主数据", "value": f"{product.get('name')} / {category}",
                       "source": "ERP products", "note": f"SKU={sku}，ERP 商品 id={product.get('id')}"})

    # ---- 销量窗口（折算）----
    daily_sales = _to_float(repl.get("daily_sales"))
    if daily_sales is not None and daily_sales > 0:
        window_qty = int(round(daily_sales * window_days))
        provenance.append({
            "field": "销量窗口", "value": f"{window_days} 天净销 {window_qty} 件",
            "source": "ERP replenishment.daily_sales 折算",
            "note": f"ERP 只给日均 {daily_sales:g}，折算窗口销量 = round(日均 × {window_days})，非真实窗口流水",
        })
    else:
        window_qty = 0
        missing.append("daily_sales")
        warnings.append("ERP 补货建议行没有可用的 daily_sales → 将触发 missing_sales 停止条件")

    # ---- 库存 ----
    on_hand, fba_from_stock, has_fba_rows = _split_stock(bundle.stock_rows)
    repl_fba = _to_int(repl.get("fba_available"))
    if has_fba_rows:
        fba = fba_from_stock
        fba_source = "ERP stock/balances（FBA仓/平台仓 available 合计）"
    else:
        fba = repl_fba or 0
        fba_source = "ERP replenishment.fba_available（该 SKU 无 FBA/平台仓库存行）"
    if repl_fba is not None and fba != repl_fba:
        warnings.append(f"库存口径不一致：库存批次算出 FBA={fba}，补货建议行 fba_available={repl_fba}；本计算以库存批次为准")
    repl_local = _to_int(repl.get("local_available"))
    if repl_local is not None and on_hand != repl_local:
        warnings.append(f"库存口径不一致：库存批次算出非 FBA 可用={on_hand}，补货建议行 local_available={repl_local}；本计算以库存批次为准")
    provenance.append({"field": "现存库存", "value": on_hand, "source": "ERP stock/balances（非 FBA/平台仓 available 合计）",
                       "note": f"共 {len(bundle.stock_rows)} 个批次"})
    provenance.append({"field": "FBA 可售", "value": fba, "source": fba_source, "note": ""})

    # ---- 交期 / 安全天数 / MOQ / 箱规 / 单价 ----
    lead = (
        lead_time_override
        if lead_time_override is not None
        else (_to_int(repl.get("lead_days")) or _to_int(product.get("procurement_lead_days")))
    )
    if lead is None:
        lead = 0
        missing.append("lead_days")
    safety = (
        safety_days_override
        if safety_days_override is not None
        else _to_int(repl.get("safety_days"))
    )
    if safety is None:
        safety = 0
        missing.append("safety_days")
    provenance.append({"field": "交期 / 安全天数 / MOQ", "value": f"{lead} / {safety} / {base_moq}",
                       "source": "ERP replenishment（缺失回退 products）",
                       "note": "交期覆盖参数" if lead_time_override is not None else ("安全天数覆盖参数" if safety_days_override is not None else "")})
    provenance.append({"field": "箱规", "value": carton, "source": "ERP products.default_carton_qty", "note": ""})
    if carton <= 0:
        warnings.append("箱规为 0 → 将触发 invalid_carton 停止条件")

    # ---- 在途（只有数量，没有到仓日）----
    inbound = _to_int(repl.get("inbound")) or 0
    transit: list[InTransitShipment] = []
    if inbound > 0:
        eta = (as_of_date + timedelta(days=lead)).isoformat()
        transit.append(InTransitShipment(shipment_id=f"ERP-INBOUND-{sku}", qty=inbound, eta_available=eta, confirmed=True))
        provenance.append({"field": "有效在途", "value": inbound, "source": "ERP replenishment.inbound",
                           "note": f"ERP 只给数量无到仓日 → 假设预计到仓日 = 观察日 + 交期 = {eta}"})
    else:
        provenance.append({"field": "有效在途", "value": 0, "source": "ERP replenishment.inbound", "note": "无在途"})

    # ---- 供应商 ----
    verified = {str(v) for v in verified_suppliers}
    suppliers, supplier_options, sup_warnings = _normalize_quotes(
        bundle.quotes, verified=verified, fallback_lead=lead or 1
    )
    warnings.extend(sup_warnings)
    verified_count = sum(1 for o in supplier_options if o["included"] and o["verified"])
    provenance.append({
        "field": "供应商报价", "value": f"生效报价 {sum(1 for o in supplier_options if o['included'])} 家，已核实合规 {verified_count} 家",
        "source": "ERP supplier-quotes（status=effective 且 enabled）",
        "note": "合规状态需人工核实（方案 A）；未勾选的按 pending 硬过滤；同供应商多条报价取最低价",
    })

    # ---- 单价与预算 ----
    unit_cost = _to_float(product.get("cost"))
    cost_source = "ERP products.cost"
    if unit_cost is None or unit_cost <= 0:
        included_prices = [o["price"] for o in supplier_options if o["included"] and o["price"]]
        if included_prices:
            unit_cost = float(min(included_prices))
            cost_source = "ERP 供应商报价最低价（products.cost 缺失）"
            warnings.append("products.cost 缺失，货值改用供应商最低报价计算")
        else:
            unit_cost = 0.0
            cost_source = "缺失"
            missing.append("unit_cost")
    provenance.append({"field": "单价（货值口径）", "value": unit_cost, "source": cost_source, "note": ""})
    provenance.append({"field": "采购预算", "value": budget, "source": "本地参数",
                       "note": "ERP 无预算字段，预算为本地设定，用于 budget_conflict 停止条件"})

    # ---- 装配 store ----
    store = SupplyChainStore()
    store.skus[sku] = SkuMaster(sku_key=sku, category=category, carton=int(carton), moq=int(base_moq))
    if daily_sales is not None and daily_sales > 0:
        store.sales_windows[sku] = [
            SalesWindow(window_days=window_days, qty_sold=window_qty, qty_cancelled=0, is_promo=False)
        ]
    store.inventory[sku] = InventorySnapshot(on_hand=on_hand, fba=fba, reserved=0, unavailable=0, snapshot_at=bundle.fetched_at or as_of)
    store.in_transit[sku] = transit
    store.rules[sku] = ReplenishmentRule(
        lead_time_days=int(lead), safety_days=int(safety), moq=int(base_moq), carton=int(carton),
        unit_cost=float(unit_cost), budget=float(budget),
    )
    store.suppliers[sku] = suppliers
    store.erp = ERPStub({s.supplier_id for s in suppliers})

    erp_reference = {
        "recommendation_no": repl.get("recommendation_no"),
        "store_name": repl.get("store_name"),
        "status_text": repl.get("status_text"),
        "generated_at": repl.get("generated_at"),
        "daily_sales": repl.get("daily_sales"),
        "fba_available": repl.get("fba_available"),
        "local_available": repl.get("local_available"),
        "inbound": repl.get("inbound"),
        "lead_days": repl.get("lead_days"),
        "safety_days": repl.get("safety_days"),
        "moq": repl.get("moq"),
        "suggested_qty": repl.get("suggested_qty"),
        "suggested_purchase_date": repl.get("suggested_purchase_date"),
        "stockout_date": repl.get("stockout_date"),
        "note": "ERP 的建议值只用于对照，不进入本地公式（本地按 9.2.1 自行复算）",
    }
    return ErpMappingResult(
        store=store, sku_key=sku, as_of=as_of, provenance=provenance, erp_reference=erp_reference,
        supplier_options=supplier_options, missing=missing, warnings=warnings,
        fetched_at=bundle.fetched_at, erp_base_url=bundle.base_url,
    )
