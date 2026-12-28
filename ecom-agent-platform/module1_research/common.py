"""模块一 选品调研 —— 公共常量与统一信封。

每个工具返回统一结构（对应 FR-004 ~ FR-012 的「数据来源 / 置信度 / 数据更新时间」）：
    ok / data / source / confidence / updated_at / is_demo / cached / note / error
- is_demo=True 表示真实抓取不可用、使用了内置演示数据兜底（置信度 Low）；
- confidence 是程序设定的标签（High/Medium/Low），不是统计置信水平。
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any, Optional

CONF_HIGH = "High"
CONF_MEDIUM = "Medium"
CONF_LOW = "Low"

MARKETPLACES = {
    "US": {"domain": "com", "label": "美国站 (Amazon.com)"},
    "UK": {"domain": "co.uk", "label": "英国站 (Amazon.co.uk)"},
    "DE": {"domain": "de", "label": "德国站 (Amazon.de)"},
    "JP": {"domain": "co.jp", "label": "日本站 (Amazon.co.jp)"},
    "CA": {"domain": "ca", "label": "加拿大站 (Amazon.ca)"},
}

FX_CNY_PER_USD = 7.2  # 模块一内部换算用的固定汇率（演示口径）

# 站点 / 商品币种 → USD 的静态近似汇率（1 USD = N 单位该币种）。教学口径、写死的近似值、非实时汇率；
# 只用于把非 US 站的竞品中位价换算成 USD 后再代入利润测算（费率表本身是 USD 口径）。
# 未知币种不在表里：调用方不猜、回退默认售价并在说明里写明。
FX_TO_USD: dict[str, float] = {
    "USD": 1.0, "CNY": FX_CNY_PER_USD, "GBP": 0.79, "EUR": 0.92, "JPY": 150.0,
    "CAD": 1.36, "AUD": 1.50, "SGD": 1.34, "HKD": 7.80, "TWD": 32.0, "INR": 83.0,
}
FX_TO_USD_NOTE = "静态近似汇率（教学口径，非实时汇率）"


def fx_rate_overrides() -> tuple[dict[str, float], str]:
    """读取环境变量 FX_RATES（如 "GBP=0.81,EUR=0.95"）与 FX_RATES_DATE；非法项忽略。"""
    raw = (os.environ.get("FX_RATES") or "").strip()
    date_str = (os.environ.get("FX_RATES_DATE") or "").strip()
    overrides: dict[str, float] = {}
    for part in raw.replace(";", ",").split(","):
        if "=" not in part:
            continue
        cur, val = part.split("=", 1)
        cur = cur.strip().upper()
        try:
            rate = float(val.strip())
        except ValueError:
            continue
        if cur and rate > 0:
            overrides[cur] = rate
    return overrides, date_str


def fx_table() -> dict[str, float]:
    """当前生效的汇率表：内置静态表 + FX_RATES 覆盖项（只覆盖给出的币种）。"""
    table = dict(FX_TO_USD)
    table.update(fx_rate_overrides()[0])
    return table


def fx_source_label(currency: str = "USD") -> str:
    """某币种当前汇率口径说明：配置汇率带生效日期，否则静态近似。"""
    cur = (currency or "USD").upper()
    overrides, date_str = fx_rate_overrides()
    if cur in overrides:
        return f"配置汇率 FX_RATES（生效日期 {date_str or '未填写'}）"
    return FX_TO_USD_NOTE


def to_usd(amount: Any, currency: str = "USD", table: Optional[dict[str, float]] = None) -> Optional[float]:
    """把某币种金额按当前汇率表换成 USD；amount 为 None 或币种不在表里返回 None（不猜）。"""
    if amount is None:
        return None
    rates = fx_table() if table is None else table
    rate = rates.get((currency or "USD").upper())
    if not rate:
        return None
    try:
        return round(float(amount) / rate, 2)
    except (TypeError, ValueError):
        return None


DEMO_TAG = "【演示数据】"

# 各站点默认币种（Amazon 当地币种）；页面实际显示的币种以价格文本解析结果为准
MARKET_CURRENCY = {"US": "USD", "UK": "GBP", "DE": "EUR", "JP": "JPY", "CA": "CAD"}
CURRENCY_SYMBOLS = {"USD": "$", "CNY": "¥", "GBP": "£", "EUR": "€", "JPY": "¥", "CAD": "CA$", "AUD": "A$"}

# 趋势低样本阈值：月度点中「非零月份」占比低于此值判为低样本（例：13 个点只有 7 个非零 = 53.8%）。
# 低样本时方向仅作参考、置信度 Low，且不触发「趋势下行」提前终止（阈值取值与口径见 2026-12-26 记录）。
TREND_LOW_SAMPLE_NONZERO_RATIO = 0.6


def money(amount: Any, currency: str = "USD") -> str:
    """金额展示：按币种加符号（未知币种显示 'SGD 36.44' 形式）；None 显示 '—'。"""
    if amount is None:
        return "—"
    cur = (currency or "USD").upper()
    sym = CURRENCY_SYMBOLS.get(cur, f"{cur} ")
    return f"{sym}{amount}"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def envelope(
    data: Any,
    *,
    source: str,
    confidence: str = CONF_MEDIUM,
    is_demo: bool = False,
    note: str = "",
    error: Optional[str] = None,
) -> dict[str, Any]:
    return {
        "ok": error is None,
        "data": data,
        "source": source,
        "confidence": confidence,
        "updated_at": now_iso(),
        "is_demo": is_demo,
        "cached": False,
        "note": note,
        "error": error,
    }


def demo_prefix(is_demo: bool) -> str:
    return DEMO_TAG + " " if is_demo else ""


def clamp(value: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, value))
