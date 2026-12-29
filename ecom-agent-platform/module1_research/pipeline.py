"""模块一 选品调研 —— 完整调研 Pipeline（FR-003）。

固定 9 阶段顺序：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 → 利润测算 → 供应商寻源 → 综合评分。
规则：
- 每个阶段独立 try/except：单阶段失败记录 failed 并继续，不中断整体（ACC-021）；
- 趋势方向为 down 且样本充足（非零月份占比 ≥ 60%）→ 建议放弃并跳过后续阶段（9.1.1）；
- 趋势低样本（非零月份占比 < 60%）→ 只标「低样本」、置信度 Low，方向仅作参考，不触发提前终止；
- 利润率 < 目标利润率（默认 25%）→ 建议调整定价或放弃并跳过后续阶段（9.1.2）；
- 评论分析复用竞品阶段提取的 ASIN 列表；
- 最后生成结构化报告（FR-013），提前终止时也输出已得部分并说明终止原因。
"""
from __future__ import annotations

import copy
import statistics
import time
from datetime import datetime
from typing import Any, Callable, Optional

from core.llm import LLMClient
from core.settings import get_settings
from module1_research import report as report_mod
from module1_research.common import (
    MARKETPLACES,
    fx_rate_overrides,
    fx_source_label,
    fx_table,
    money,
    now_iso,
    to_usd,
)
from module1_research.scoring import derive_dimension_scores
from module1_research.tools import ResearchTools

STAGE_DEFS: list[tuple[str, str]] = [
    ("market_overview", "市场概览"),
    ("trend_analysis", "趋势分析"),
    ("category_penetration", "类目穿透"),
    ("competitor_analysis", "竞品分析"),
    ("review_analysis", "评论分析"),
    ("keyword_research", "关键词研究"),
    ("profit_calculation", "利润测算"),
    ("supplier_sourcing", "供应商寻源"),
    ("overall_score", "综合评分"),
]
STAGE_KEYS = [k for k, _ in STAGE_DEFS]

DEFAULT_PROFIT_INPUTS = {
    "weight_lb": 1.2,
    "dims_in": [9.0, 7.0, 5.0],
    "default_selling_price": 39.99,
}


def _summary(stage_key: str, env: dict[str, Any]) -> str:
    d = env["data"]
    prefix = ""
    if stage_key == "market_overview":
        ps = d.get("price_stats", {})
        ccy = ps.get("currency", "USD")
        cr = d.get("brand_concentration")
        cr_text = f"{cr * 100:.1f}%" if cr is not None else "—（未取得品牌，见说明）"
        unknown_brand = int(d.get("brand_unknown_count") or 0)
        if cr is not None and unknown_brand:
            cr_text += f"（仅 {d['total_product_count'] - unknown_brand}/{d['total_product_count']} 个商品有品牌）"
        return (f"{prefix}{d['total_product_count']} 个商品，均价 {money(ps.get('avg'), ccy)}，中位 {money(ps.get('median'), ccy)}，"
                f"品牌 {d['brand_count']} 个，CR5 {cr_text}，新品占比 {d['new_product_ratio'] * 100:.1f}%")
    if stage_key == "trend_analysis":
        low = ""
        if d.get("low_sample"):
            low = (f"；低样本（仅 {d.get('nonzero_points')}/{d.get('point_count')} 个月度点非零），"
                   "方向仅参考、不触发提前终止")
        return f"{prefix}趋势{d['direction_label']}（{d['direction']}），前后半段均值变化 {d['growth']}%{low}"
    if stage_key == "category_penetration":
        return f"{prefix}返回 {len(d.get('tree', []))} 个根类目，共 {d.get('node_count', 0)} 个节点（深度 {d['depth']}）"
    if stage_key == "competitor_analysis":
        pr = d.get("price_range")
        ccy = d.get("currency", "USD")
        price_txt = f"价格区间 {money(pr[0], ccy)}–{money(pr[1], ccy)}" if pr else "无有效价格"
        return f"{prefix}{d['competitor_count']} 个竞品，{price_txt}，平均评分 {d.get('avg_rating')}"
    if stage_key == "review_analysis":
        if not d.get("analyzed_review_count"):
            return "无评论数据（空结构）"
        pain = "、".join(x["keyword"] for x in d.get("top_pain_points", [])[:3]) or "无"
        s = d["sentiment_scores"]
        return (f"{prefix}分析 {d['analyzed_review_count']} 条评论，均分 {d.get('avg_rating')}，"
                f"正面 {s['positive']}% / 负面 {s['negative']}%，主要痛点：{pain}")
    if stage_key == "keyword_research":
        g = d["groups"]
        return (f"{prefix}{len(d['keywords'])} 个关键词：核心 {len(g['core_words'])} / "
                f"长尾 {len(g['long_tail_words'])} / 低竞争 {len(g['low_competition_words'])}")
    if stage_key == "profit_calculation":
        fx = d.get("fx") or {}
        src = str(fx.get("source_currency") or "USD").upper()
        extra = ""
        if src != "USD" and fx.get("selling_price_usd") is not None:
            extra = (f"（售价由 {src} 中位 {fx.get('source_median')} 按 1 USD={fx.get('rate'):g} {src} "
                     f"换算，{fx.get('rate_note') or fx_source_label(src)}）")
        elif src != "USD":
            extra = f"（{src} 不在汇率表，未换算，售价回退默认值）"
        cost_tag = "（用户输入成本）" if d.get("cost_source") == "user_input" else "（默认成本估算）"
        return (f"{prefix}售价 ${d['selling_price']}，成本 ${d['cost_price']}{cost_tag}，净利润 ${d['net_profit']}，"
                f"利润率 {d['profit_margin']}%{extra}")
    if stage_key == "supplier_sourcing":
        clues = d.get("clues") or []
        if not clues:
            return f"{prefix}未取得品牌 / 店铺线索"
        real = [c for c in clues if c.get("kind") != "商品"]
        fb = len(clues) - len(real)
        text = f"{len(real)} 条品牌 / 店铺线索"
        if fb:
            text += f"、{fb} 条商品链接（详情页未取到店铺/品牌，点开可在卖家信息查看）"
        if real:
            text += "（按出现商品数降序，仅名称、链接与出现商品）"
        return prefix + text
    if stage_key == "overall_score":
        return (f"综合 {d['overall_score']} 分，等级 {d['grade']}（{d['grade_label']}），"
                f"建议动作 {d['recommendation']}")
    return ""


def _skipped_reason(terminate_reason: Optional[str]) -> str:
    if terminate_reason == "trend_down":
        return "提前终止：趋势下行，建议放弃（9.1.1）"
    if terminate_reason == "profit_below_target":
        return "提前终止：利润率低于目标利润率，建议调价或放弃（9.1.2）"
    return "提前终止"


def run_pipeline(
    keyword: str,
    marketplace: str = "US",
    *,
    tools: Optional[ResearchTools] = None,
    llm: Optional[LLMClient] = None,
    refresh: bool = False,
    use_llm_report: bool = True,
    progress: Optional[Callable[[dict[str, Any]], None]] = None,
    target_margin: Optional[float] = None,
) -> dict[str, Any]:
    if not keyword or not keyword.strip():
        raise ValueError("关键词不能为空")
    keyword = keyword.strip()
    marketplace = (marketplace or "US").upper()
    if marketplace not in MARKETPLACES:
        marketplace = "US"

    tools = tools or ResearchTools()
    target_margin = float(target_margin if target_margin is not None else tools.settings.target_profit_margin)

    def emit(event: dict[str, Any]) -> None:
        if progress is not None:
            try:
                progress(event)
            except Exception:  # noqa: BLE001 - 回调异常不影响业务
                pass

    started_at = now_iso()
    stages: list[dict[str, Any]] = [
        {"index": i, "key": key, "label": label, "status": "pending", "summary": "",
         "error": None, "duration_ms": 0, "result": None}
        for i, (key, label) in enumerate(STAGE_DEFS)
    ]
    state: dict[str, Any] = {}
    terminated = False
    terminate_reason: Optional[str] = None
    terminate_message = ""

    def run_stage(i: int, fn: Callable[[], dict[str, Any]]) -> Optional[dict[str, Any]]:
        stage = stages[i]
        stage["status"] = "running"
        emit({"type": "stage", "index": i, "key": stage["key"], "label": stage["label"], "status": "running"})
        t0 = time.perf_counter()
        try:
            env = fn()
            if not env.get("ok") and env.get("error"):
                raise RuntimeError(env["error"])
            stage["result"] = env
            stage["status"] = "completed"
            stage["summary"] = _summary(stage["key"], env)
            state[stage["key"]] = env["data"]
        except Exception as exc:  # noqa: BLE001 - 单阶段失败不中断整体
            stage["status"] = "failed"
            stage["error"] = f"{type(exc).__name__}: {exc}"
            stage["summary"] = "失败：" + stage["error"]
        stage["duration_ms"] = int(round((time.perf_counter() - t0) * 1000))
        emit({"type": "stage", "index": i, "key": stage["key"], "label": stage["label"],
              "status": stage["status"], "summary": stage["summary"], "is_demo": bool((stage["result"] or {}).get("is_demo"))})
        return stage

    def skip_remaining(from_index: int) -> None:
        for j in range(from_index, len(stages)):
            st = stages[j]
            if st["status"] == "pending":
                st["status"] = "skipped"
                st["summary"] = _skipped_reason(terminate_reason)
                emit({"type": "stage", "index": j, "key": st["key"], "label": st["label"],
                      "status": "skipped", "summary": st["summary"]})

    # 1) 市场概览
    run_stage(0, lambda: tools.market_overview(keyword, marketplace, refresh=refresh))

    # 2) 趋势分析 + 趋势下行终止（低样本不终止：稀疏序列的方向不稳定）
    st = run_stage(1, lambda: tools.trend_analysis(keyword, marketplace, refresh=refresh))
    if st and st["status"] == "completed":
        tr_data = st["result"]["data"]
        if tr_data.get("direction") == "down" and not tr_data.get("low_sample"):
            terminated = True
            terminate_reason = "trend_down"
            terminate_message = "趋势下行（down）：建议放弃该品类并提前终止后续调研（9.1.1）。"
            skip_remaining(2)

    # 3) 类目穿透
    if not terminated:
        run_stage(2, lambda: tools.category_penetration(node="", depth=2, refresh=refresh))

    # 4) 竞品分析（并提取 ASIN 供评论阶段复用）
    if not terminated:
        st = run_stage(3, lambda: tools.competitor_analysis(keyword, marketplace, top_n=10, refresh=refresh))
        if st and st["status"] == "completed":
            state["asins"] = list(st["result"]["data"].get("asins", [])[:5])

    # 5) 评论分析（复用竞品 ASIN）
    if not terminated:
        def _review() -> dict[str, Any]:
            asins = state.get("asins") or []
            if not asins:
                raise RuntimeError("竞品阶段未产生 ASIN，无法分析评论")
            return tools.review_analysis(asins, marketplace, refresh=refresh)
        run_stage(4, _review)

    # 6) 关键词研究
    if not terminated:
        run_stage(5, lambda: tools.keyword_research(keyword, marketplace, refresh=refresh))

    # 7) 利润测算 + 利润不达标终止
    if not terminated:
        def _profit() -> dict[str, Any]:
            # state 的键是阶段名 competitor_analysis（此前误写 state["competitors"]，永远是空 → 一直用默认售价 39.99）
            comp_data = state.get("competitor_analysis") or {}
            comps = comp_data.get("competitors") or []
            comp_ccy = str(comp_data.get("currency") or "USD").upper()
            # 只取与竞品主导币种一致的价格（混合币种不混算）；费率表是 USD 口径，
            # 非 USD 站点按汇率表（内置静态 + FX_RATES 覆盖）换算后再代入，不把站点币种数字当 USD 用。
            rates = fx_table()
            overrides, rates_date = fx_rate_overrides()
            prices = [float(c["price"]) for c in comps
                      if c.get("price") is not None and str(c.get("currency") or "USD").upper() == comp_ccy]
            local_median = round(statistics.median(prices), 2) if prices else None
            selling_usd = to_usd(local_median, comp_ccy, table=rates) if local_median is not None else None
            fx_note = ""
            if selling_usd is None:
                selling_price = DEFAULT_PROFIT_INPUTS["default_selling_price"]
                if local_median is not None:
                    fx_note = (f"竞品中位价 {money(local_median, comp_ccy)} 的币种 {comp_ccy} 不在静态汇率表里"
                               f"（FX_RATES 也未配置），未换算，售价回退默认 ${selling_price}（USD 口径）。")
            else:
                selling_price = selling_usd
                if comp_ccy != "USD":
                    fx_note = (f"竞品中位价 {money(local_median, comp_ccy)} 按 1 USD = {rates[comp_ccy]:g} {comp_ccy} "
                               f"换算为 ${selling_usd} 后代入利润测算（{fx_source_label(comp_ccy)}）。")
            cost_price = tools.default_cost_usd(keyword)
            env = tools.profit_calculation(
                selling_price=selling_price,
                cost_price=cost_price,
                weight_lb=DEFAULT_PROFIT_INPUTS["weight_lb"],
                dims_in=DEFAULT_PROFIT_INPUTS["dims_in"],
                category=keyword,
                marketplace=marketplace,
                refresh=refresh,
            )
            env["data"]["fx"] = {
                "source_currency": comp_ccy,
                "source_median": local_median,
                "rate": rates.get(comp_ccy),
                "rate_source": "override" if comp_ccy in overrides else "static",
                "rate_note": fx_source_label(comp_ccy),
                "rates_date": rates_date,
                "selling_price_usd": selling_usd,
                "note": fx_note,
            }
            env["data"]["cost_source"] = "default_estimate"
            env["data"]["cost_basis"] = "默认成本估算（未录入真实采购报价，可在结果页输入真实成本重算）"
            extra_note = "成本价为默认估算（非真实报价）；可在结果页输入真实采购成本重算利润与综合分。"
            env["note"] = ((env.get("note") or "") + " " + extra_note + (" " + fx_note if fx_note else "")).strip()
            return env
        st = run_stage(6, _profit)
        if st and st["status"] == "completed":
            margin = float(st["result"]["data"]["profit_margin"])
            if margin < target_margin:
                terminated = True
                terminate_reason = "profit_below_target"
                terminate_message = (
                    f"利润率 {margin}% 低于目标利润率 {target_margin}%：建议调整定价或放弃并提前终止后续调研（9.1.2）。"
                )
                skip_remaining(7)

    # 8) 供应商寻源（Amazon 商品详情页：品牌 / 店铺线索）
    if not terminated:
        def _supplier() -> dict[str, Any]:
            comps = (state.get("competitor_analysis") or {}).get("competitors") or []
            return tools.supplier_sourcing(keyword, marketplace=marketplace, refresh=refresh, products=comps or None)
        run_stage(7, _supplier)

    # 9) 综合评分
    if not terminated:
        def _score() -> dict[str, Any]:
            ds = derive_dimension_scores(
                overview=state.get("market_overview"),
                trend=state.get("trend_analysis"),
                competitors=state.get("competitor_analysis"),
                profit=state.get("profit_calculation"),
                suppliers=state.get("supplier_sourcing"),
                target_margin=target_margin,
            )
            env = tools.overall_score(
                keyword=keyword,
                need_score=ds["demand"]["score"],
                trend_score=ds["trend"]["score"],
                competition_score=ds["competition"]["score"],
                profit_score=ds["profit"]["score"],
                supply_score=ds["supply"]["score"],
                refresh=refresh,
            )
            env["data"]["dimension_evidence"] = {dim: {"evidence": v["evidence"], "missing": v["missing"]}
                                                 for dim, v in ds.items()}
            missing = [k for k, v in ds.items() if v["missing"]]
            if missing:
                env["note"] += f" 以下维度缺少数据，按中性 {50} 分计入：{missing}。"
            return env
        run_stage(8, _score)

    # 汇总上下文 → 生成报告
    ctx: dict[str, Any] = {
        "keyword": keyword,
        "marketplace": marketplace,
        "stages": stages,
        "terminated": terminated,
        "terminate_reason": terminate_reason,
        "terminate_message": terminate_message,
        "target_profit_margin": target_margin,
        "started_at": started_at,
    }
    emit({"type": "report", "status": "running"})
    report = report_mod.generate_report(ctx, llm=llm if use_llm_report else None)
    emit({"type": "report", "status": "completed", "generated_by": report["generated_by"]})

    return {
        "run_type": "pipeline",
        "keyword": keyword,
        "marketplace": marketplace,
        "started_at": started_at,
        "finished_at": now_iso(),
        "target_profit_margin": target_margin,
        "stages": stages,
        "terminated": terminated,
        "terminate_reason": terminate_reason,
        "terminate_message": terminate_message,
        "score": state.get("overall_score"),
        "report": report["markdown"],
        "report_meta": {
            "generated_by": report["generated_by"],
            "fallback_reason": report["fallback_reason"],
            "generated_at": report["generated_at"],
        },
    }


def apply_cost_override(
    result: dict[str, Any], cost_price: Any, *, tools: Optional[ResearchTools] = None,
) -> dict[str, Any]:
    """结果页按用户输入的成本价重算利润与综合分（确定性公式、不联网、不调 LLM）。

    - 只覆盖利润阶段的成本价；保留原售价与汇率口径；
    - 综合评分阶段已完成时同步重算（利润维度得分变化）；
    - 报告用确定性模板重写，避免报告仍显示旧成本（meta 里注明重算原因）；
    - 原流程若在利润阶段提前终止（后续阶段被跳过），只更新利润，不补跑供应商/评分。
    """
    try:
        cost = float(cost_price)
    except (TypeError, ValueError) as exc:
        raise ValueError("成本价必须是数字") from exc
    if cost <= 0:
        raise ValueError("成本价必须大于 0")
    stages = pipeline_stage_map(result)
    p_stage = stages.get("profit_calculation")
    if not p_stage or p_stage.get("status") != "completed" or not (p_stage.get("result") or {}).get("data"):
        raise ValueError("利润测算未完成，无法按成本价重算")
    tools = tools or ResearchTools(settings=get_settings(), online=False)
    res = copy.deepcopy(result)
    stages = pipeline_stage_map(res)
    p_stage = stages["profit_calculation"]
    old_data = p_stage["result"]["data"]
    env = tools.profit_calculation(
        selling_price=float(old_data["selling_price"]), cost_price=cost,
        weight_lb=DEFAULT_PROFIT_INPUTS["weight_lb"], dims_in=DEFAULT_PROFIT_INPUTS["dims_in"],
        category=res.get("keyword", ""), marketplace=res.get("marketplace", "US"), refresh=False,
    )
    env["data"]["fx"] = copy.deepcopy(old_data.get("fx") or {})
    env["data"]["cost_source"] = "user_input"
    env["data"]["cost_basis"] = "用户输入的采购成本（USD）"
    env["note"] = ((env.get("note") or "")
                   + " 成本价为用户输入覆盖，利润与综合分已按该成本重算（确定性公式，未调用 LLM）。").strip()
    p_stage["result"] = env
    p_stage["summary"] = _summary("profit_calculation", env)

    state = {k: ((s.get("result") or {}).get("data") if s.get("status") == "completed" else None)
             for k, s in stages.items()}
    state["profit_calculation"] = env["data"]
    score_stage = stages.get("overall_score")
    if score_stage and score_stage.get("status") == "completed" and (score_stage.get("result") or {}).get("data"):
        ds = derive_dimension_scores(
            overview=state.get("market_overview"), trend=state.get("trend_analysis"),
            competitors=state.get("competitor_analysis"), profit=state.get("profit_calculation"),
            suppliers=state.get("supplier_sourcing"),
            target_margin=float(res.get("target_profit_margin", 25.0)),
        )
        s_env = tools.overall_score(
            keyword=res.get("keyword", ""), need_score=ds["demand"]["score"],
            trend_score=ds["trend"]["score"], competition_score=ds["competition"]["score"],
            profit_score=ds["profit"]["score"], supply_score=ds["supply"]["score"], refresh=False,
        )
        s_env["data"]["dimension_evidence"] = {
            dim: {"evidence": v["evidence"], "missing": v["missing"]} for dim, v in ds.items()
        }
        missing = [k for k, v in ds.items() if v["missing"]]
        if missing:
            s_env["note"] = (s_env.get("note") or "") + f" 以下维度缺少数据，按中性 50 分计入：{missing}。"
        score_stage["result"] = s_env
        score_stage["summary"] = _summary("overall_score", s_env)
        res["score"] = s_env["data"]

    ctx = {k: res.get(k) for k in ("keyword", "marketplace", "stages", "terminated",
                                    "terminate_reason", "terminate_message", "started_at")}
    ctx["target_profit_margin"] = float(res.get("target_profit_margin", 25.0))
    res["report"] = report_mod.build_template_report(ctx)
    res["report_meta"] = {"generated_by": "template", "fallback_reason": "成本价被用户输入覆盖后按模板重算",
                          "generated_at": now_iso()}
    return res


def pipeline_stage_map(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in result.get("stages", [])}
