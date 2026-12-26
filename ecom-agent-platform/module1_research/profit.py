"""模块一 选品调研 —— 利润测算（FR-010，纯确定性公式）。

口径说明（全部为教学口径估算，不接 Amazon 实时费率）：
- 佣金（referral_fee） = max(0.30, 售价 × 15%)
- FBA 配送费 = 尺寸重量分档查表：基础费 + 超出基础重量部分 × 每磅费率
- 仓储费 = 体积(立方英尺) × 0.87 美元/立方英尺/月 × 月数
- 头程运费 freight：未指定时按 0.8 + 0.55 × 重量(lb) 估算
- 关税 = (成本价 + 头程运费) × 税率（默认 7.5%）
- 总费用 = 佣金 + FBA 配送费 + 仓储费 + 头程运费 + 关税
- 净利润 = 售价 − 成本价 − 总费用；利润率 = 净利润 ÷ 售价 × 100%
"""
from __future__ import annotations

from typing import Optional

FBA_TIERS: dict[str, dict] = {
    "small_standard": {"label": "小号标准件", "base_fee": 3.06, "base_lb": 0.25, "per_lb": 0.16},
    "large_standard": {"label": "大号标准件", "base_fee": 3.68, "base_lb": 0.75, "per_lb": 0.16},
    "large_bulky": {"label": "大件超尺寸", "base_fee": 9.61, "base_lb": 1.00, "per_lb": 0.38},
}
REFERRAL_RATE = 0.15
REFERRAL_MIN = 0.30
STORAGE_RATE_PER_CUFT = 0.87
DEFAULT_TAX_RATE = 0.075


def pick_fba_tier(weight_lb: float, dims_in: tuple[float, float, float]) -> str:
    l, w, h = sorted((float(d) for d in dims_in), reverse=True)
    if l <= 15 and w <= 12 and h <= 0.75 and weight_lb <= 0.75:
        return "small_standard"
    if l <= 18 and w <= 14 and h <= 8 and weight_lb <= 20:
        return "large_standard"
    return "large_bulky"


def compute_profit(
    *,
    selling_price: float,
    cost_price: float,
    weight_lb: float,
    dims_in: tuple[float, float, float] | list[float],
    category: str = "",
    marketplace: str = "US",
    freight: Optional[float] = None,
    tax_rate: float = DEFAULT_TAX_RATE,
    storage_months: float = 1.0,
) -> dict:
    if selling_price is None or selling_price <= 0:
        raise ValueError("售价必须大于 0")
    if cost_price is None or cost_price < 0:
        raise ValueError("成本价不能为负")
    if weight_lb is None or weight_lb <= 0:
        raise ValueError("重量必须大于 0")
    if len(dims_in) != 3 or any(float(d) <= 0 for d in dims_in):
        raise ValueError("尺寸必须是 3 个大于 0 的数值（英寸）")

    weight = float(weight_lb)
    dims = tuple(float(d) for d in dims_in)

    tier = pick_fba_tier(weight, dims)
    spec = FBA_TIERS[tier]
    fba_fee = spec["base_fee"] + max(0.0, weight - spec["base_lb"]) * spec["per_lb"]

    referral_fee = max(REFERRAL_MIN, selling_price * REFERRAL_RATE)
    l, w, h = sorted(dims, reverse=True)
    volume_cuft = l * w * h / 1728.0
    storage_fee = volume_cuft * STORAGE_RATE_PER_CUFT * float(storage_months)
    freight_fee = float(freight) if freight is not None else 0.8 + 0.55 * weight
    import_duty = (cost_price + freight_fee) * float(tax_rate)

    referral_fee = round(referral_fee, 2)
    fba_fee = round(fba_fee, 2)
    storage_fee = round(storage_fee, 2)
    freight_fee = round(freight_fee, 2)
    import_duty = round(import_duty, 2)
    total_fees = round(referral_fee + fba_fee + storage_fee + freight_fee + import_duty, 2)
    net_profit = round(selling_price - cost_price - total_fees, 2)
    profit_margin = round(net_profit / selling_price * 100, 2)

    return {
        "selling_price": round(float(selling_price), 2),
        "cost_price": round(float(cost_price), 2),
        "referral_fee": referral_fee,
        "fba_fulfillment": fba_fee,
        "fba_tier": tier,
        "fba_tier_label": spec["label"],
        "storage_fee": storage_fee,
        "storage_months": float(storage_months),
        "freight": freight_fee,
        "import_duty": import_duty,
        "total_fees": total_fees,
        "net_profit": net_profit,
        "profit_margin": profit_margin,
        "currency": "USD",
        "inputs": {
            "weight_lb": weight,
            "dims_in": list(dims),
            "volume_cuft": round(volume_cuft, 4),
            "category": category,
            "marketplace": marketplace,
            "tax_rate": float(tax_rate),
            "referral_rate": REFERRAL_RATE,
            "freight_mode": "manual" if freight is not None else "estimated(0.8+0.55*weight_lb)",
        },
        "formula": (
            f"净利润 = 售价 {round(float(selling_price), 2)} − 成本 {round(float(cost_price), 2)} − "
            f"总费用 {total_fees}（佣金 {referral_fee} + FBA {fba_fee} + 仓储 {storage_fee} + "
            f"头程 {freight_fee} + 关税 {import_duty}）= {net_profit}；利润率 = {net_profit} ÷ "
            f"{round(float(selling_price), 2)} × 100% = {profit_margin}%"
        ),
    }
