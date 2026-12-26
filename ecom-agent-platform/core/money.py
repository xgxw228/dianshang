"""金额精度工具 —— 分币整数 + Decimal 定点计算（FR-045 / 9.3.3）。

约定：
- 金额在内存里一律用「分币整数」(int, cents) 保存与传递，不做浮点中间计算；
- 需要乘除（汇率折算、比率）时转 Decimal 计算；
- 输出展示统一 ROUND_HALF_UP 保留 2 位；阈值比较直接用分币整数，不先舍入再判断。
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional, Union

Number = Union[int, float, str, Decimal]


def _dec(value: Number) -> Decimal:
    """转 Decimal；float 先转 str，避免 0.1 + 0.2 这类二进制误差。"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(str(value))
    return Decimal(value)


def to_cents(value: Number) -> int:
    """元 → 分币整数（四舍五入到分）。"""
    d = _dec(value) * 100
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def yuan(cents: int) -> Decimal:
    """分币整数 → 元（Decimal，保留 2 位）。"""
    return (Decimal(int(cents)) / Decimal(100)).quantize(Decimal("0.01"))


def fmt_cents(cents: Optional[int], symbol: str = "") -> str:
    """分币整数 → 展示字符串（如 $1,234.50）；None → —。"""
    if cents is None:
        return "—"
    return f"{symbol}{yuan(cents):,.2f}"


def ratio_pct(numerator: int, denominator: int, digits: str = "0.01") -> Optional[float]:
    """百分比（比率 × 100，保留 2 位）；分母 ≤ 0 返回 None（不输出 0% / 无穷大）。"""
    if not denominator or denominator <= 0:
        return None
    q = Decimal(int(numerator)) * Decimal(100) / Decimal(int(denominator))
    return float(q.quantize(Decimal(digits), rounding=ROUND_HALF_UP))


def ratio(numerator: Number, denominator: Number, digits: str = "0.0001") -> Optional[float]:
    """普通比率（ROAS 等）；分母 ≤ 0 返回 None。"""
    num = _dec(numerator)
    den = _dec(denominator)
    if den <= 0:
        return None
    return float((num / den).quantize(Decimal(digits), rounding=ROUND_HALF_UP))


def cny_to_usd_cents(cny_cents: int, rate: Number) -> int:
    """人民币分 → 美元分：1 USD = rate CNY；CNY 分 ÷ rate = USD 分（HALF_UP）。"""
    r = _dec(rate)
    if r <= 0:
        raise ValueError("汇率必须大于 0（方向固定 1 USD = rate CNY）")
    d = Decimal(int(cny_cents)) / r
    return int(d.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
