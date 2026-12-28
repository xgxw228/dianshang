"""模块一 —— 用户手动录入的真实供应商报价（非爬取，不触碰 1688 反爬）。

1688 / Alibaba 有反爬，既定规则是不处理、不绕过、不换源；真实报价改由用户
通过表单或 CSV 录入，标注「用户录入（非爬取）」，送入供应链计划时优先于演示兜底。

- 每条报价带 `keyword`（所属调研关键词，避免 A 产品的报价串到 B 产品）与 `currency`（默认 CNY）；
- 成本参考 = 各条报价按当前汇率折 USD 后的最小值（不同币种不直接比数字）；
- 默认保存到用户缓存目录下的 manual_quotes.json（Windows: %LOCALAPPDATA%/ecom-agent-platform/），
  不写入项目目录；环境变量 MANUAL_QUOTES_PATH 可指定路径，设为 off / 0 / false 关闭持久化；
- 落盘用「同目录临时文件 + os.replace」原子替换；读写失败静默降级为仅会话内保存。
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
from pathlib import Path
from typing import Any, Optional

from module1_research.common import fx_table, now_iso, to_usd

_DISABLED_VALUES = {"off", "0", "false", "none", "no"}


def default_manual_quotes_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "ecom-agent-platform" / "manual_quotes.json"


def manual_quotes_path(path: Optional[str | Path] = None) -> Optional[Path]:
    """解析报价保存路径：显式 path > MANUAL_QUOTES_PATH；off 等返回 None（禁用持久化）；留空用默认用户目录。"""
    raw = str(path if path is not None else os.environ.get("MANUAL_QUOTES_PATH", "")).strip()
    if raw.lower() in _DISABLED_VALUES:
        return None
    return Path(raw).expanduser() if raw else default_manual_quotes_path()


def validate_manual_quote(raw: dict[str, Any]) -> dict[str, Any]:
    """校验单条手动报价并标准化；缺名称 / 非法价格 / 未知币种等直接抛 ValueError（不编默认值）。"""
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("供应商名称不能为空")
    try:
        price = float(raw.get("price"))
    except (TypeError, ValueError) as exc:
        raise ValueError("单价必须是数字") from exc
    if price <= 0:
        raise ValueError("单价必须大于 0")
    moq_raw = raw.get("min_order_qty", raw.get("moq", 1))
    if moq_raw in (None, ""):
        moq_raw = 1
    try:
        moq = int(float(moq_raw))
    except (TypeError, ValueError) as exc:
        raise ValueError("MOQ 必须是整数") from exc
    if moq < 1:
        raise ValueError("MOQ 必须 >= 1")
    lead_raw = raw.get("lead_time_days", raw.get("lead_time", ""))
    lead: Optional[int] = None
    if lead_raw not in (None, "", 0, "0"):
        try:
            lead = int(float(lead_raw))
        except (TypeError, ValueError) as exc:
            raise ValueError("交期必须是整数天") from exc
        if lead <= 0:
            raise ValueError("交期必须 > 0（不填可留空）")
    currency = str(raw.get("currency") or "CNY").strip().upper() or "CNY"
    if currency not in fx_table():
        raise ValueError(f"不支持的币种：{currency}（可在 FX_RATES 配置该币种汇率）")
    url = str(raw.get("product_url") or raw.get("url") or "").strip()[:300]
    platform = str(raw.get("platform") or "1688").strip()[:30] or "1688"
    keyword = str(raw.get("keyword") or "").strip()[:80]
    created_at = str(raw.get("created_at") or "").strip()[:40] or now_iso()
    return {
        "name": name[:80],
        "platform": platform,
        "price": round(price, 2),
        "currency": currency,
        "min_order_qty": moq,
        "lead_time_days": lead,
        "product_url": url,
        "keyword": keyword,
        "created_at": created_at,
        "source": "用户录入（非爬取）",
    }


def parse_manual_quotes_csv(text: str) -> list[dict[str, Any]]:
    """解析手动报价 CSV（表头至少含 name, price；可选 currency、moq/min_order_qty、lead_time_days、url/product_url、platform）。"""
    if not text or not text.strip():
        raise ValueError("CSV 内容为空")
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    if not reader.fieldnames:
        raise ValueError("CSV 缺少表头（至少需要 name,price）")
    headers = {h.strip().lower() for h in reader.fieldnames if h}
    if "name" not in headers or "price" not in headers:
        raise ValueError("CSV 表头至少需要 name 和 price 两列")
    out: list[dict[str, Any]] = []
    for idx, row in enumerate(reader, start=2):
        clean = {(k or "").strip().lower(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
        if not any(str(v or "").strip() for v in clean.values()):
            continue
        try:
            out.append(validate_manual_quote(clean))
        except ValueError as exc:
            raise ValueError(f"第 {idx} 行：{exc}") from exc
    if not out:
        raise ValueError("CSV 没有有效数据行")
    return out


def lowest_quote(quotes: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], Optional[float]]:
    """按当前汇率折算 USD 后最低的那条报价及其 USD 值；无有效报价返回 (None, None)。"""
    best: Optional[dict[str, Any]] = None
    best_usd: Optional[float] = None
    for q in quotes or []:
        try:
            price = float(q.get("price"))
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        usd = to_usd(price, str(q.get("currency") or "CNY").upper())
        if usd is None:
            continue
        if best_usd is None or usd < best_usd:
            best, best_usd = q, usd
    return best, best_usd


def manual_quote_cost_usd(quotes: list[dict[str, Any]]) -> Optional[float]:
    """手动报价按各自币种折 USD 后的最低成本；无有效报价返回 None（不按 0）。"""
    return lowest_quote(quotes)[1]


def quotes_for_keyword(quotes: list[dict[str, Any]], keyword: str) -> list[dict[str, Any]]:
    """只取属于该调研关键词的报价（避免 A 产品的报价串到 B 产品）。"""
    kw = (keyword or "").strip()
    return [q for q in (quotes or []) if str(q.get("keyword") or "").strip() == kw]


def load_manual_quotes(path: Optional[str | Path] = None) -> list[dict[str, Any]]:
    """读取本地保存的手动报价；文件不存在 / 损坏 / 禁用时返回空列表（不抛异常）。"""
    p = manual_quotes_path(path)
    if p is None or not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("items") if isinstance(data, dict) else data
    out: list[dict[str, Any]] = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        try:
            out.append(validate_manual_quote(it))
        except ValueError:
            continue
    return out


def save_manual_quotes(quotes: list[dict[str, Any]], path: Optional[str | Path] = None) -> str:
    """把手动报价保存到本地 JSON（原子替换）；返回写入路径，禁用或失败返回 ""（不抛异常）。"""
    p = manual_quotes_path(path)
    if p is None:
        return ""
    tmp: Optional[Path] = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "saved_at": now_iso(), "items": list(quotes or [])}
        # 临时名带 pid + 线程号，避免并发写互相踩同一个 .tmp（与 result_cache 一致）
        tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return str(p)
    except OSError:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return ""


def _quote_key(q: dict[str, Any]) -> tuple[str, str, str]:
    """报价去重键：供应商名称 + 关键词 + 创建时间（跨会话合并用）。"""
    return (str(q.get("name") or "").strip(),
            str(q.get("keyword") or "").strip(),
            str(q.get("created_at") or "").strip())


def _merged_base(current: Optional[list[dict[str, Any]]],
                 path: Optional[str | Path]) -> list[dict[str, Any]]:
    """「磁盘最新内容 ∪ 会话内独有报价」：写入前重读磁盘，防止多标签页互相整表覆盖。

    - 持久化被禁用（MANUAL_QUOTES_PATH=off）时退化为只用会话列表；
    - 同键以磁盘为准，会话里磁盘没有的（例如之前写盘失败的条目）保留。
    """
    if manual_quotes_path(path) is None:
        return list(current or [])
    disk = load_manual_quotes(path)
    seen = {_quote_key(q) for q in disk}
    out = list(disk)
    for q in current or []:
        k = _quote_key(q)
        if k not in seen:
            seen.add(k)
            out.append(q)
    return out


def add_manual_quotes(new_items: list[dict[str, Any]],
                      current: Optional[list[dict[str, Any]]] = None,
                      path: Optional[str | Path] = None) -> tuple[list[dict[str, Any]], str]:
    """追加报价：先重读磁盘最新内容并合并（按 name/keyword/created_at 去重），再原子保存。

    返回 (合并后的全量列表, 写入路径)。写入路径为空串表示未写入（持久化关闭或写盘失败）。
    """
    base = _merged_base(current, path)
    seen = {_quote_key(q) for q in base}
    for q in new_items or []:
        k = _quote_key(q)
        if k not in seen:
            seen.add(k)
            base.append(q)
    saved = save_manual_quotes(base, path)
    return base, saved


def clear_manual_quotes_for_keyword(keyword: str,
                                    current: Optional[list[dict[str, Any]]] = None,
                                    path: Optional[str | Path] = None) -> tuple[list[dict[str, Any]], int, str]:
    """清空某关键词的全部报价（其他关键词保留）；保存前先重读磁盘，保留别的会话新增的报价。

    返回 (剩余列表, 本次删除条数, 写入路径)。写入路径为空串表示未写入磁盘。
    """
    kw = (keyword or "").strip()
    base = _merged_base(current, path)
    rest = [q for q in base if str(q.get("keyword") or "").strip() != kw]
    removed = len(base) - len(rest)
    saved = save_manual_quotes(rest, path)
    return rest, removed, saved
