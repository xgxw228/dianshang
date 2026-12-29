"""模块一（选品调研）的 API 层：把页面渲染逻辑改写为「结构化块」，业务逻辑复用 module1_research。"""
from __future__ import annotations

from typing import Any, Optional

from core.llm import LLMClient
from core.settings import get_settings
from module1_research.cache import TTLCache
from module1_research.common import fx_table, money
from module1_research.handoff import build_handoff_from_result
from module1_research.intent import INTENT_LABELS, route
from module1_research.manual_quotes import (
    add_manual_quotes,
    clear_manual_quotes_for_keyword,
    load_manual_quotes,
    lowest_quote,
    manual_quote_cost_usd,
    manual_quotes_path,
    parse_manual_quotes_csv,
    quotes_for_keyword,
    validate_manual_quote,
)
from module1_research.pipeline import apply_cost_override
from module1_research.tools import ResearchTools, annotate_competitor_flags, competitor_flag_note

from . import blocks as B
from .util import auto_table

DIRECTION_CN = {"up": "上升", "stable": "稳定", "down": "下行"}
MARKETS = ["自动识别", "US", "UK", "DE", "JP", "CA"]


def _init(state: dict) -> None:
    if "m1_cache" not in state:
        state["m1_cache"] = TTLCache(get_settings().cache_ttl_hours)
    state.setdefault("m1_last", None)
    state.setdefault("m1_handoff", None)
    if "m1_manual_quotes" not in state:
        state["m1_manual_quotes"] = load_manual_quotes()


def _source_banner(env: dict[str, Any]) -> dict[str, Any]:
    badge = "（缓存命中）" if env.get("cached") else ""
    if env.get("is_demo"):
        return B.alert("info", f"来源：{env.get('source')}｜更新时间：{env.get('updated_at')}{badge}")
    return B.alert("info", f"来源：{env.get('source')}｜置信度：{env.get('confidence')}｜"
                           f"更新时间：{env.get('updated_at')}{badge}　{env.get('note', '')}")


def _cr5_scope_text(ov: dict[str, Any]) -> str:
    note = str(ov.get("brand_concentration_note") or "").strip()
    total = int(ov.get("total_product_count") or 0)
    unknown = int(ov.get("brand_unknown_count") or 0)
    if unknown and total:
        return (f"品牌集中度 CR5 为估计值（基于有品牌的 {total - unknown}/{total} 个商品计算，"
                f"其余 {unknown} 个未计入）：{note}")
    return f"品牌集中度 CR5 口径：{note}" if note else ""


def _brand_coverage_text(comps: list[dict[str, Any]]) -> str:
    total = len(comps)
    unknown = sum(1 for c in comps if str(c.get("brand") or "").strip() in ("", "未知品牌"))
    return (f"品牌覆盖 {total - unknown}/{total}：未知品牌为搜索结果未提供、且不在品牌补抓样本内，未猜测填充；"
            "竞品按预估销量排序，品牌补抓按搜索排名等间隔抽样，两者排序口径不同。")


def _stage_data(result: dict[str, Any], key: str) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    for s in result["stages"]:
        if s["key"] == key and s["status"] == "completed" and s.get("result"):
            return s["result"], s["result"].get("data")
    return None, None


def _quote_save_note(saved: str) -> str:
    if saved:
        return ""
    if manual_quotes_path() is None:
        return "（持久化已关闭：MANUAL_QUOTES_PATH=off，仅本次会话有效）"
    return "（本地保存失败，刷新后会丢失）"


def _manual_quotes_blocks(state: dict, keyword: str) -> list[dict[str, Any]]:
    kw = (keyword or "").strip()
    quotes_all = state.setdefault("m1_manual_quotes", [])
    quotes = quotes_for_keyword(quotes_all, kw)
    out: list[dict[str, Any]] = [B.markdown("**用户录入的真实供应商报价（非爬取）**")]
    out.append(B.caption("本系统不抓取 1688 / Alibaba；询价得到的真实报价可在此用表单或 CSV 录入，"
                         f"标注「用户录入（非爬取）」，按当前关键词「{kw or '未指定'}」保存在本地。"))
    if quotes:
        out.append(auto_table(quotes, columns=["name", "platform", "price", "currency", "min_order_qty",
                                               "lead_time_days", "created_at", "product_url"],
                              labels={"created_at": "录入时间"}, hide=("source", "keyword")))
        low_q, low_usd = lowest_quote(quotes)
        low_txt = (f"最低单价 {money(low_q['price'], low_q.get('currency', 'CNY'))} ≈ ${low_usd:.2f}/件（按当前汇率）"
                   if low_q and low_usd is not None else "")
        out.append(B.caption(f"已录入 {len(quotes)} 条（当前关键词）；{low_txt}"))
        out.append(B.actions([B.button("清空当前关键词的报价", "m1_clear_quotes", {"keyword": kw}, kind="danger")]))
    choices = ["CNY"] + [c for c in sorted(fx_table()) if c != "CNY"]
    out.append(B.details("录入手动报价（表单）", [
        B.form("m1_quote_form", [
            B.field("keyword", "", "hidden", kw),
            B.field("name", "供应商名称", "text", "", placeholder="例如 义乌A厂"),
            B.field("price", "单价", "number", 50.0, min=0.01, step=1.0),
            B.field("currency", "币种", "select", "CNY", options=choices),
            B.field("min_order_qty", "MOQ（件）", "number", 10, min=1, step=1),
            B.field("lead_time_days", "交期（天，0=不填）", "number", 0, min=0, step=1),
            B.field("product_url", "产品链接（可选）", "text", "", span=2),
            B.field("platform", "平台 / 来源", "text", "手工询价"),
        ], [B.button("保存这条真实报价", "m1_add_quote")]),
    ], open=not quotes))
    out.append(B.details("上传报价 CSV（列：name,price,currency,moq,lead_time_days,url,platform；currency 默认 CNY）", [
        B.form("m1_quote_csv_form", [
            B.field("keyword", "", "hidden", kw),
            B.field("csv", "报价 CSV 文件", "file", None, accept=".csv,text/csv"),
        ], [B.button("导入 CSV 报价", "m1_import_quotes_csv")]),
    ]))
    return out


def _profit_tab(result: dict[str, Any], pf_env: Optional[dict[str, Any]], pf: Optional[dict[str, Any]],
                state: dict) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    if not (pf_env and pf):
        return [B.alert("info", "利润测算阶段未完成（可能已提前终止）。")]
    blocks.append(_source_banner(pf_env))
    cost_source = pf.get("cost_source") or "default_estimate"
    if cost_source == "user_input":
        blocks.append(B.alert("success", f"成本来源：用户输入（USD {pf['cost_price']:.2f}）；利润与综合分已按该成本重算。"))
    else:
        blocks.append(B.alert("info", f"成本来源：默认成本估算（USD {pf['cost_price']:.2f}）。可在下方输入真实采购成本，重算利润与综合分。"))
    cost_desc = ("用户输入的采购成本（USD）" if cost_source == "user_input"
                 else "默认成本估算（未录入真实采购报价）")
    items = [
        ("售价", f"{pf['selling_price']:.2f}", "取 Top 竞品价格中位数"),
        ("成本价", f"{pf['cost_price']:.2f}", cost_desc),
        ("佣金", f"{pf['referral_fee']:.2f}", "max(0.30, 售价×15%)"),
        ("FBA 配送费", f"{pf['fba_fulfillment']:.2f}", pf["fba_tier_label"]),
        ("仓储费", f"{pf['storage_fee']:.2f}", "体积×0.87/立方英尺·月"),
        ("头程运费", f"{pf['freight']:.2f}", pf["inputs"]["freight_mode"]),
        ("关税", f"{pf['import_duty']:.2f}", f"(成本+头程)×{pf['inputs']['tax_rate'] * 100:g}%"),
        ("总费用", f"{pf['total_fees']:.2f}", "佣金+FBA+仓储+头程+关税"),
        ("净利润", f"{pf['net_profit']:.2f}", "售价−成本−总费用"),
        ("利润率", f"{pf['profit_margin']}%", "净利润÷售价×100%"),
    ]
    blocks.append(B.table([{"key": "item", "label": "项目"}, {"key": "amount", "label": "金额(USD)"},
                           {"key": "note", "label": "说明"}],
                          [{"item": a, "amount": b, "note": c} for a, b, c in items]))
    blocks.append(B.code(pf["formula"]))
    blocks.append(B.form("m1_cost_form", [
        B.field("cost", "成本价（USD，输入真实采购成本）", "number", round(float(pf["cost_price"]), 2),
                min=0.01, step=0.5, span=2),
    ], [B.button("按此成本重算利润与综合分", "m1_cost_override")], title="按真实成本重算"))
    manual_here = quotes_for_keyword(state.get("m1_manual_quotes") or [], str(result.get("keyword") or ""))
    if manual_here:
        mc = manual_quote_cost_usd(manual_here)
        if mc:
            blocks.append(B.caption(f"提示：当前关键词已录入手动报价，最低约 ${mc:.2f}/件（按当前汇率）；可填入上方成本价后点「按此成本重算利润与综合分」。"))
    return blocks


def _pipeline_blocks(result: dict[str, Any], state: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if result.get("terminated"):
        out.append(B.alert("warning", f"流程提前终止：{result.get('terminate_message')}"))
    # 执行步骤卡片
    step_blocks: list[dict[str, Any]] = []
    for s in result["stages"]:
        env = s.get("result") or {}
        tags = []
        if s["status"] == "completed" and env.get("cached"):
            tags.append("缓存")
        icon = {"completed": "✅", "failed": "⚠️", "skipped": "⏭️", "pending": "⬜", "running": "⏳"}.get(s["status"], "•")
        line = f"{icon} {s['index'] + 1}. {s['label']}" + (f"（{'/'.join(tags)}）" if tags else "")
        step_blocks.append({"step": line, "summary": s.get("summary") or "待执行",
                            "duration": f"耗时 {s['duration_ms']} ms" if s.get("duration_ms") else ""})
    out.append(B.markdown("#### 执行步骤"))
    out.append(B.table([{"key": "step", "label": "阶段"}, {"key": "summary", "label": "摘要"},
                        {"key": "duration", "label": "耗时"}], step_blocks))
    cached_count = sum(1 for s in result["stages"] if (s.get("result") or {}).get("cached"))
    if cached_count:
        out.append(B.caption(f"{cached_count}/{len(result['stages'])} 个阶段来自缓存（结果缓存 6 小时内；勾选「忽略缓存重新抓取」可强制重抓）"))

    score, score_data = _stage_data(result, "overall_score")
    ov_env, ov = _stage_data(result, "market_overview")
    tr_env, tr = _stage_data(result, "trend_analysis")
    pf_env, pf = _stage_data(result, "profit_calculation")
    sp_env, sp = _stage_data(result, "supplier_sourcing")

    out.append(B.markdown("#### 关键结果"))
    if score_data:
        m_items = [("综合评分", f"{score_data['overall_score']} 分（{score_data['grade']}）"),
                   ("推荐动作", score_data["recommendation"], score_data.get("grade_label"))]
    else:
        m_items = [("综合评分", "未评分"), ("推荐动作", "—")]
    ps = (ov or {}).get("price_stats") or {}
    m_items.append(("均价", money(ps.get("avg"), ps.get("currency", "USD"))))
    m_items.append(("趋势方向", DIRECTION_CN.get(tr["direction"], tr["direction"]) if tr else "—",
                    (f"{tr['growth']}%" + ("（低样本，仅参考）" if tr.get("low_sample") else "")) if tr else None))
    m_items.append(("利润率", f"{pf['profit_margin']}%" if pf else "—",
                    f"净利润 ${pf['net_profit']}" if pf else None))
    out.append(B.metrics(m_items))

    # Tab 1 图表
    charts: list[dict[str, Any]] = []
    if tr and tr.get("trend_data"):
        charts.append(B.chart("line", f"月度热度趋势（{tr['direction_label']} {tr['growth']}%"
                                      + ("，低样本仅参考" if tr.get("low_sample") else "") + "）",
                              labels=[d["date"] for d in tr["trend_data"]],
                              values=[d["value"] for d in tr["trend_data"]], y_min=0, y_max=100,
                              x_label="月份", y_label="热度指数"))
    else:
        charts.append(B.alert("info", "趋势数据缺失"))
    _, comp = _stage_data(result, "competitor_analysis")
    prices = [c["price"] for c in (comp or {}).get("competitors", []) if c.get("price") is not None]
    if prices:
        comp_ccy = (comp or {}).get("currency", "USD")
        charts.append(B.chart("histogram", f"Top 10 竞品价格分布（{comp_ccy}）", values=prices, bins=10,
                              x_label=f"价格（{comp_ccy}）"))
    else:
        charts.append(B.alert("info", "竞品价格数据缺失"))
    _, rv = _stage_data(result, "review_analysis")
    if rv and rv.get("analyzed_review_count"):
        s = rv["sentiment_scores"]
        charts.append(B.chart("bar", "评论情感占比（%）", labels=["正面", "中性", "负面"],
                              values=[s["positive"], s["neutral"], s["negative"]], y_label="占比 %"))
    else:
        charts.append(B.alert("info", "评论数据缺失"))
    if score_data:
        bd = score_data["score_breakdown"]
        vals = list(bd.values())
        charts.append(B.chart("hbar", f"五维得分（综合 {score_data['overall_score']} 分 · {score_data['grade']} 级）",
                              labels=[v["label"] for v in vals], values=[v["score"] for v in vals],
                              x_max=100, y_label="得分"))
    else:
        charts.append(B.alert("info", "综合评分未生成"))
    tab_charts = B.grid(charts, columns=2)

    # Tab 2 市场与竞品
    t2: list[dict[str, Any]] = []
    if ov_env and ov:
        t2.append(_source_banner(ov_env))
        ps = ov["price_stats"]
        ccy = ps.get("currency", "USD")
        cr = ov.get("brand_concentration")
        t2.append(B.metrics([
            ("商品总数", ov["total_product_count"]),
            ("均价", money(ps.get("avg"), ccy)),
            ("中位数", money(ps.get("median"), ccy)),
            ("品牌数", ov["brand_count"]),
            ("品牌集中度 CR5", f"{cr * 100:.1f}%" if cr is not None else "不可用"),
            ("新品占比", f"{ov['new_product_ratio'] * 100:.1f}%"),
        ]))
        t2.append(B.caption(f"价格区间 {money(ps.get('min'), ccy)}–{money(ps.get('max'), ccy)}（标准差 {money(ps.get('std'), ccy)}，币种 {ccy}）｜"
                            f"平均评分 {ov['rating_stats'].get('avg')}｜平均评论数 {ov['reviews_stats'].get('avg')}"))
        if ov.get("top_brands"):
            t2.append(auto_table(ov["top_brands"]))
        scope = _cr5_scope_text(ov) or ov.get("brand_concentration_note", "品牌字段不可用，未生成 Top 品牌")
        t2.append(B.alert("info", scope) if ov.get("brand_unknown_count") else B.caption(scope))
    else:
        t2.append(B.alert("info", "市场概览阶段未完成。"))
    comp_env, comp = _stage_data(result, "competitor_analysis")
    if comp_env and comp:
        t2.append(B.markdown("##### 竞品明细（按预估销量降序）"))
        t2.append(_source_banner(comp_env))
        comp_rows = comp["competitors"]
        if comp_rows and "flags" not in comp_rows[0]:
            annotate_competitor_flags(comp_rows)
        show_cols = [c for c in ["asin", "title", "price", "rating", "review_count", "bsr",
                                 "estimated_sales", "brand", "listing_quality_score"] if comp_rows and c in comp_rows[0]]
        t2.append(_comp_table(comp_rows, show_cols))
        t2.append(B.caption(_brand_coverage_text(comp_rows)))
        flag_note = comp.get("flag_note") or competitor_flag_note({
            "accessory_count": sum(1 for c in comp_rows if "疑似配件" in (c.get("flags") or [])),
            "duplicate_variant_count": sum(1 for c in comp_rows if "同款变体" in (c.get("flags") or [])),
        })
        t2.append(B.caption(flag_note))
    else:
        t2.append(B.alert("info", "竞品分析阶段未完成。"))

    # Tab 3 评论与关键词
    t3: list[dict[str, Any]] = []
    rv_env, rv = _stage_data(result, "review_analysis")
    if rv_env and rv:
        t3.append(_source_banner(rv_env))
        if rv.get("analyzed_review_count"):
            s = rv["sentiment_scores"]
            t3.append(B.metrics([("分析评论数", rv["analyzed_review_count"]), ("平均评分", rv.get("avg_rating")),
                                 ("正面占比", f"{s['positive']}%"), ("负面占比", f"{s['negative']}%")]))
            t3.append(B.grid([
                B.table([{"key": "star", "label": "星级"}, {"key": "count", "label": "数量"}],
                        [{"star": k, "count": v} for k, v in rv["rating_distribution"].items()]),
                auto_table(rv["top_praise_points"], labels={"point": "称赞点", "count": "次数", "mentions": "提及次数"}),
                auto_table(rv["top_pain_points"], labels={"point": "抱怨点", "count": "次数", "mentions": "提及次数"}),
                B.list_items(rv["improvement_suggestions"]),
            ], columns=2))
    else:
        t3.append(B.alert("info", "评论分析阶段未完成。"))
    kw_env, kw = _stage_data(result, "keyword_research")
    if kw_env and kw:
        t3.append(B.markdown("##### 关键词研究"))
        t3.append(_source_banner(kw_env))
        t3.append(auto_table(kw["keywords"]))
        g = kw["groups"]
        t3.append(B.caption(f"核心词 {len(g['core_words'])} 个｜长尾词 {len(g['long_tail_words'])} 个｜低竞争词 {len(g['low_competition_words'])} 个 · {kw['competition_rule']}"))
    else:
        t3.append(B.alert("info", "关键词研究阶段未完成。"))

    # Tab 4 利润与供应商
    t4 = _profit_tab(result, pf_env, pf, state)
    if sp_env and sp:
        t4.append(B.markdown("##### 供应商寻源（Amazon 品牌 / 店铺线索）"))
        t4.append(_source_banner(sp_env))
        clues = sp.get("clues") or []
        if clues:
            t4.append(B.table(
                [{"key": "name", "label": "品牌 / 店铺"}, {"key": "kind", "label": "类型"},
                 {"key": "amazon_url", "label": "Amazon 链接", "link": True, "link_text": "查看商品"},
                 {"key": "product_url", "label": "代表商品", "link": True, "link_text": "商品详情"},
                 {"key": "count", "label": "出现商品数"}, {"key": "appear_text", "label": "出现在哪些商品"}],
                [{"name": c.get("name", ""), "kind": c.get("kind", ""), "amazon_url": c.get("amazon_url", ""),
                  "product_url": c.get("product_url", ""), "count": c.get("count", 0),
                  "appear_text": "；".join((c.get("appear_in") or [])[:3])}
                 for c in clues],
            ))
            t4.append(B.caption("线索来自 Amazon 商品详情页，仅含品牌 / 店铺名、链接与出现商品；"
                                "「查看商品」对店铺为「该卖家 + 当前关键词」的 Amazon 搜索结果页（直接看到本品类商品，"
                                "不会落到可能默认展示其他品类的卖家门店首页），对品牌为品牌页 / 代表商品页；"
                                "「商品详情」直接打开代表商品详情页。类型「商品」= 未能取到店铺名或品牌，只给商品链接；"
                                "不含报价、MOQ 与联系方式。"))
        else:
            t4.append(B.alert("info", sp_env.get("note") or "未取得品牌 / 店铺线索。"))
    else:
        t4.append(B.alert("info", "供应商寻源阶段未完成。"))
    t4.extend(_manual_quotes_blocks(state, str(result.get("keyword") or "")))

    # Tab 5 报告
    t5: list[dict[str, Any]] = []
    meta = result.get("report_meta", {})
    by = meta.get("generated_by")
    t5.append(B.caption(f"报告生成方式：{'LLM' if by == 'llm' else '确定性模板'}（{by}）"
                        + (f"｜回退原因：{meta.get('fallback_reason')}" if meta.get("fallback_reason") else "")))
    t5.append(B.actions([B.button("下载 Markdown 报告", "m1_download_report", kind="default")]))
    t5.append(B.markdown(result.get("report", "")))
    t5.append(B.details("查看原始结构化结果（JSON）", [
        B.json_block({s["key"]: (s.get("result") or {}).get("data") for s in result["stages"] if s.get("result")})
    ]))

    out.append(B.tabs([
        ("📈 图表", [tab_charts]),
        ("🏪 市场与竞品", t2),
        ("💬 评论与关键词", t3),
        ("💰 利润与供应商", t4),
        ("📄 调研报告", t5),
    ]))
    out.append(B.divider())
    manual_now = quotes_for_keyword(state.get("m1_manual_quotes") or [], str(result.get("keyword") or ""))
    if manual_now or (sp_env and sp):
        out.append(B.actions([B.button("📦 送入供应链计划（只带能对应上的字段）", "m1_handoff")]))
    return out


def _comp_table(rows: list[dict[str, Any]], show_cols: list[str]) -> dict[str, Any]:
    cols = [{"key": c, "label": {
        "asin": "ASIN", "title": "标题", "price": "价格", "rating": "评分", "review_count": "评论数",
        "bsr": "BSR", "estimated_sales": "预估销量", "brand": "品牌",
        "listing_quality_score": "Listing 质量分"}.get(c, c)}
        for c in show_cols]
    cols.append({"key": "flag_text", "label": "标注"})
    out_rows = []
    for c in rows:
        r = {k: "" if c.get(k) is None else str(c.get(k)) for k in show_cols}
        r["flag_text"] = "；".join(c.get("flags") or [])
        out_rows.append(r)
    return B.table(cols, out_rows)


def _tool_blocks(intent: str, env: dict[str, Any], state: dict) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [_source_banner(env)]
    d = env.get("data") or {}
    if intent == "market_overview":
        ps = d["price_stats"]
        ccy = ps.get("currency", "USD")
        cr = d.get("brand_concentration")
        out.append(B.metrics([
            ("商品总数", d["total_product_count"]),
            ("均价", money(ps.get("avg"), ccy), f"中位 {money(ps.get('median'), ccy)}"),
            ("品牌数", d["brand_count"], f"CR5 {cr * 100:.1f}%" if cr is not None else "CR5 不可用"),
            ("新品占比", f"{d['new_product_ratio'] * 100:.1f}%"),
        ]))
        if d.get("top_brands"):
            out.append(auto_table(d["top_brands"]))
        scope = _cr5_scope_text(d) or d.get("brand_concentration_note", "品牌字段不可用，未生成 Top 品牌")
        out.append(B.alert("info", scope) if d.get("brand_unknown_count") else B.caption(scope))
    elif intent == "trend_analysis":
        out.append(B.metrics([
            ("趋势方向", d["direction_label"], "低样本，仅参考" if d.get("low_sample") else d["direction"]),
            ("变化率", f"{d['growth']}%"),
            ("峰值月份", d["peak_months"][0]["label"] if d.get("peak_months") else "—"),
        ]))
        if d.get("trend_data"):
            out.append(B.chart("line", "月度热度指数" + ("（低样本，方向仅参考）" if d.get("low_sample") else ""),
                               labels=[x["date"] for x in d["trend_data"]], values=[x["value"] for x in d["trend_data"]],
                               y_min=0, y_max=100))
        if d.get("peak_months"):
            out.append(auto_table(d["peak_months"]))
    elif intent == "category_penetration":
        def flatten(nodes: list[dict], depth: int = 0, acc: Optional[list[dict]] = None) -> list[dict]:
            acc = acc if acc is not None else []
            for n in nodes:
                acc.append({"node": "　" * depth + f"{n['name']}（{n['node_id']}）",
                            "bsr": str(n.get("bsr_benchmark")),
                            "size": f"{n.get('estimated_category_size'):,}" if isinstance(n.get("estimated_category_size"), (int, float)) else str(n.get("estimated_category_size"))})
                flatten(n.get("children", []), depth + 1, acc)
            return acc

        if d.get("tree"):
            out.append(B.table([{"key": "node", "label": "类目节点"}, {"key": "bsr", "label": "BSR 基准"},
                                {"key": "size", "label": "规模估计"}], flatten(d["tree"])))
        else:
            out.append(B.alert("info", "未匹配到类目节点。"))
    elif intent == "competitor_analysis":
        comps = d.get("competitors", [])
        if comps:
            ccy = d.get("currency", "USD")
            out.append(B.metrics([
                ("竞品数量", d["competitor_count"]),
                ("价格区间", f"{money(d['price_range'][0], ccy)}–{money(d['price_range'][1], ccy)}" if d.get("price_range") else "—"),
                ("平均评分", d.get("avg_rating")),
            ]))
            if "flags" not in comps[0]:
                annotate_competitor_flags(comps)
            show = [c for c in ["asin", "title", "price", "rating", "review_count", "brand", "product_url"] if c in comps[0]]
            out.append(auto_table(comps, columns=show))
            out.append(B.caption(_brand_coverage_text(comps)))
            flag_summary = {
                "accessory_count": sum(1 for c in comps if "疑似配件" in (c.get("flags") or [])),
                "duplicate_variant_count": sum(1 for c in comps if "同款变体" in (c.get("flags") or [])),
            }
            out.append(B.caption(d.get("flag_note") or competitor_flag_note(flag_summary)))
            prices = [x["price"] for x in comps if x.get("price") is not None]
            if prices:
                out.append(B.chart("histogram", "竞品价格分布", values=prices, bins=8, x_label=f"价格({ccy})"))
        else:
            out.append(B.alert("info", "未找到竞品。"))
    elif intent == "review_analysis":
        if d.get("analyzed_review_count"):
            s = d["sentiment_scores"]
            out.append(B.metrics([("分析评论数", d["analyzed_review_count"]), ("平均评分", d.get("avg_rating")),
                                  ("正面占比", f"{s['positive']}%"), ("负面占比", f"{s['negative']}%")]))
            out.append(B.chart("bar", "评分分布", labels=[str(k) for k in d["rating_distribution"].keys()],
                               values=list(d["rating_distribution"].values())))
            out.append(B.grid([
                auto_table(d["top_praise_points"], labels={"point": "称赞点", "count": "次数"}),
                auto_table(d["top_pain_points"], labels={"point": "抱怨点", "count": "次数"}),
            ], columns=2))
            out.append(B.markdown("**改进建议**：" + "；".join(d["improvement_suggestions"])))
        else:
            out.append(B.alert("info", "暂无评论数据。"))
    elif intent == "keyword_research":
        out.append(auto_table(d["keywords"]))
        g = d["groups"]
        out.append(B.caption(f"核心词：{', '.join(g['core_words'][:8]) or '无'}｜长尾词：{len(g['long_tail_words'])} 个｜低竞争词：{len(g['low_competition_words'])} 个"))
    elif intent == "profit_calculation":
        out.append(B.metrics([("售价", f"${d['selling_price']}"), ("净利润", f"${d['net_profit']}"),
                              ("利润率", f"{d['profit_margin']}%"), ("总费用", f"${d['total_fees']}")]))
        rows = [("成本价", d["cost_price"]), ("佣金", d["referral_fee"]), ("FBA 配送费", d["fba_fulfillment"]),
                ("仓储费", d["storage_fee"]), ("头程运费", d["freight"]), ("关税", d["import_duty"])]
        out.append(B.table([{"key": "item", "label": "费用项"}, {"key": "amount", "label": "金额(USD)"}],
                           [{"item": k, "amount": v} for k, v in rows]))
        out.append(B.code(d["formula"]))
        if d.get("cost_source") or d.get("cost_basis"):
            out.append(B.caption(f"成本来源：{d.get('cost_basis') or d.get('cost_source')}"))
    elif intent == "supplier_sourcing":
        clues = d.get("clues") or []
        if clues:
            out.append(B.table(
                [{"key": "name", "label": "品牌 / 店铺"}, {"key": "kind", "label": "类型"},
                 {"key": "amazon_url", "label": "Amazon 链接", "link": True},
                 {"key": "count", "label": "出现商品数"}, {"key": "appear_text", "label": "出现在哪些商品"}],
                [{"name": c.get("name", ""), "kind": c.get("kind", ""), "amazon_url": c.get("amazon_url", ""),
                  "count": c.get("count", 0), "appear_text": "；".join((c.get("appear_in") or [])[:3])}
                 for c in clues],
            ))
            out.append(B.caption(f"共 {d.get('count', len(clues))} 条线索（来自 Amazon 商品详情页，按出现商品数降序）；"
                                 "类型「商品」= 未取到店铺名或品牌，给商品链接供点开看卖家；不含报价、MOQ 与联系方式。"))
        else:
            out.append(B.alert("info", env.get("note") or "未取得品牌 / 店铺线索。"))
        out.extend(_manual_quotes_blocks(state, str(d.get("product_name") or "")))
    elif intent == "overall_score":
        out.append(B.metrics([("综合得分", d["overall_score"]), ("等级", f"{d['grade']}（{d['grade_label']}）"),
                              ("推荐动作", d["recommendation"])]))
        out.append(B.alert("success", d["decision_advice"]))
        ev = d.get("dimension_evidence") or {}
        rows = []
        for k, v in d["score_breakdown"].items():
            rows.append({"dim": v["label"], "score": v["score"], "weight": f"{v['weight'] * 100:g}%",
                         "weighted": v["weighted"],
                         "evidence": (ev.get(k) or {}).get("evidence", "")})
        out.append(B.table([{"key": "dim", "label": "维度"}, {"key": "score", "label": "得分"},
                            {"key": "weight", "label": "权重"}, {"key": "weighted", "label": "加权得分"},
                            {"key": "evidence", "label": "证据"}], rows))
    else:
        out.append(B.json_block(d))
    return out


def build_page(state: dict) -> dict[str, Any]:
    _init(state)
    out: list[dict[str, Any]] = [B.hero(
        "MODULE 01 · RESEARCH", "选品调研 Agent",
        "固定 9 步：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 → 利润测算 → 供应商寻源 → 综合评分。"
        "先请求 Amazon / Google Trends / 搜索建议的真实数据，暂不可用时使用内置样本数据。",
        "调研工作台",
    )]
    form_state = state.get("m1_form") or {}
    out.append(B.form("m1_form", [
        B.field("query", "输入需求或关键词", "text",
                form_state.get("query", "帮我完整调研宠物饮水机 US 站"), span=3,
                placeholder="例如：帮我完整调研宠物饮水机 US 站 / 宠物饮水机 趋势 / 宠物饮水机 利润 售价39.99 成本6.5"),
        B.field("market", "站点（可覆盖识别结果）", "select", form_state.get("market", "自动识别"),
                options=MARKETS),
        B.field("online", "优先真实抓取", "checkbox", form_state.get("online", True),
                help="勾选：优先请求 Amazon / Trends / 搜索建议；取消：不联网，直接使用内置样本数据"),
        B.field("use_llm", "启用 LLM", "checkbox", form_state.get("use_llm", True),
                help="用于报告生成与通用问答；取消则走模板 / 内置 FAQ。意图识别始终按关键词规则：先抓取数据，LLM 不参与判定"),
        B.field("force_refresh", "忽略缓存重新抓取", "checkbox", form_state.get("force_refresh", False),
                help="勾选后跳过 6 小时结果缓存、短期缓存与失败负缓存，强制重新请求"),
    ], [B.button("开始调研", "m1_run", kind="primary", full=True)], layout="grid"))

    last = state.get("m1_last")
    if not last:
        out.append(B.alert("info", "输入需求后点击「开始调研」。也可以直接在输入框输入具体维度，如「宠物饮水机 供应商」。"))
        return B.page("调研工作台", out)

    rec = last.get("recognition") or {}
    out.append(B.metrics([
        ("识别意图", f"{last['intent_label']}（{last['intent']}）"),
        ("识别方式", "LLM" if rec.get("method") == "llm" else "关键词规则"),
        ("关键词", last["keyword"]),
        ("站点", last["marketplace"]),
    ]))
    if rec.get("llm_error"):
        out.append(B.caption(f"LLM 意图识别失败，已降级为关键词规则：{rec['llm_error']}"))
    path = last["path"]
    if path == "pipeline":
        out.extend(_pipeline_blocks(last["result"], state))
    elif path == "tool":
        out.append(B.markdown(f"##### {last['intent_label']}：{last['keyword']}（{last['marketplace']}）"))
        out.extend(_tool_blocks(last["intent"], last["result"], state))
    else:
        if path == "qna_fallback":
            label = INTENT_LABELS.get(last.get("degraded_from"), last.get("degraded_from"))
            out.append(B.alert("warning", f"单工具「{label}」执行失败，已降级为通用问答：{last.get('degrade_reason')}"))
        ans = last["result"]
        out.append(B.markdown(ans["answer"]))
        out.append(B.caption(f"回答方式：{ans.get('method')}｜来源：{ans.get('source')}"
                             + (f"｜回退原因：{ans.get('fallback_reason')}" if ans.get("fallback_reason") else "")))
    return B.page("调研工作台", out)


# ----------------------------- 动作 -----------------------------

def _toast(kind: str, text: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"toast": {"kind": kind, "text": text}}
    out.update(extra)
    return out


def act_run(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    query = str(p.get("query") or "").strip()
    if not query:
        return _toast("warning", "请先输入关键词或需求。")
    form_state = {
        "query": query, "market": p.get("market") or "自动识别",
        "online": bool(p.get("online", True)), "use_llm": bool(p.get("use_llm", True)),
        "force_refresh": bool(p.get("force_refresh", False)),
    }
    state["m1_form"] = form_state
    settings = get_settings()
    tools = ResearchTools(settings=settings, online=form_state["online"], cache=state.get("m1_cache"))
    llm = LLMClient(settings) if form_state["use_llm"] else None
    market_override = None if form_state["market"] == "自动识别" else form_state["market"]
    out = route(query, tools=tools, llm=llm, use_llm=form_state["use_llm"],
                marketplace_override=market_override, refresh=form_state["force_refresh"])
    state["m1_last"] = out
    return _toast("success", f"调研完成：{out['intent_label']}（{out['path']}）")


def act_cost_override(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    out = state.get("m1_last")
    if not isinstance(out, dict) or out.get("path") != "pipeline":
        return _toast("warning", "当前没有完整的调研结果，无法重算利润。")
    try:
        cost = float(p.get("cost"))
    except (TypeError, ValueError):
        return _toast("error", "成本价必须是数字。")
    tools = ResearchTools(settings=get_settings(), online=False, cache=state.get("m1_cache"))
    new_result = apply_cost_override(out["result"], cost, tools=tools)
    out["result"] = new_result
    state["m1_last"] = out
    return _toast("success", f"已按成本 ${cost:.2f} 重算利润与综合分。")


def act_add_quote(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    kw = str(p.get("keyword") or "").strip()
    try:
        q = validate_manual_quote({"name": p.get("name"), "price": p.get("price"), "currency": p.get("currency"),
                                   "min_order_qty": p.get("min_order_qty"), "lead_time_days": p.get("lead_time_days"),
                                   "product_url": p.get("product_url"), "platform": p.get("platform"), "keyword": kw})
    except ValueError as exc:
        return _toast("error", f"保存失败：{exc}")
    new_all, saved = add_manual_quotes([q], current=state.get("m1_manual_quotes") or [])
    state["m1_manual_quotes"] = new_all
    return _toast("success", f"已保存：{q['name']}（{money(q['price'], q['currency'])}/件，用户录入）。" + _quote_save_note(saved))


def act_import_quotes_csv(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    kw = str(p.get("keyword") or "").strip()
    file = p.get("csv") or {}
    if not isinstance(file, dict) or not file.get("content"):
        return _toast("warning", "请先选择报价 CSV 文件。")
    try:
        rows = parse_manual_quotes_csv(str(file.get("content")))
    except ValueError as exc:
        return _toast("error", f"CSV 导入失败：{exc}")
    for r in rows:
        r["keyword"] = kw
    new_all, saved = add_manual_quotes(rows, current=state.get("m1_manual_quotes") or [])
    state["m1_manual_quotes"] = new_all
    return _toast("success", f"已从 CSV 导入 {len(rows)} 条手动报价（用户录入，非爬取）。" + _quote_save_note(saved))


def act_clear_quotes(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    kw = str(p.get("keyword") or "").strip()
    rest, removed, saved = clear_manual_quotes_for_keyword(kw, current=state.get("m1_manual_quotes") or [])
    state["m1_manual_quotes"] = rest
    msg = f"已清空关键词「{kw or '未指定'}」的 {removed} 条手动报价（其他关键词的报价不受影响）。"
    if not saved:
        msg += ("（未写入磁盘：持久化已关闭，刷新后恢复）" if manual_quotes_path() is None
                else "（未写入磁盘：本地保存失败，刷新后可能恢复）")
    return _toast("success" if saved or manual_quotes_path() is None else "warning", msg)


def act_handoff(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    _init(state)
    out = state.get("m1_last")
    if not isinstance(out, dict) or out.get("path") != "pipeline":
        return _toast("warning", "当前没有完整的调研结果，无法送入供应链计划。")
    result = out["result"]
    manual_now = quotes_for_keyword(state.get("m1_manual_quotes") or [], str(result.get("keyword") or ""))
    state["m1_handoff"] = build_handoff_from_result(result, manual_quotes=manual_now or None)
    if manual_now:
        msg = ("已把用户录入的 " + str(len(manual_now)) + " 条真实报价与成本参考送到「供应链计划」。"
               "请进入「供应链计划」补齐交期、合规、箱规、安全天数、库存、销量、预算、观察日、SKU 等字段。")
    else:
        msg = ("已送入「供应链计划」：模块一未录入真实报价，供应商行需要在模块二手动填写，"
               "并补齐交期、合规、箱规、安全天数、库存、销量、预算、观察日、SKU 等字段。")
    return _toast("success", msg, navigate="m2_replenish")


def act_clear_cache(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    old_cache = state.get("m1_cache")
    memory_cleared = old_cache.clear() if old_cache is not None else 0
    state["m1_cache"] = TTLCache(get_settings().cache_ttl_hours)
    dropped = False
    for key in ("m1_last", "m1_handoff"):
        if key in state:
            del state[key]
            dropped = True
    cleared = ResearchTools(online=False).clear_caches()
    msg = (f"已清空：内存 {memory_cleared} 条 / 结果缓存 {cleared['result_cache']} 条 / "
           f"品牌缓存 {cleared['brand_cache']} 条 / 失败负缓存 {cleared['negative_cache']} 条"
           + ("；页面旧结果与交接数据已清除" if dropped else ""))
    return _toast("success", msg)


def act_download_report(state: dict, p: dict[str, Any]) -> dict[str, Any]:
    out = state.get("m1_last")
    if not isinstance(out, dict) or out.get("path") != "pipeline":
        return _toast("warning", "当前没有可下载的调研报告。")
    result = out["result"]
    return {"download": {"filename": f"选品调研报告_{result['keyword']}.md", "mime": "text/markdown",
                         "content": result.get("report") or ""}}


ACTIONS = {
    "m1_run": act_run,
    "m1_cost_override": act_cost_override,
    "m1_add_quote": act_add_quote,
    "m1_import_quotes_csv": act_import_quotes_csv,
    "m1_clear_quotes": act_clear_quotes,
    "m1_handoff": act_handoff,
    "m1_clear_cache": act_clear_cache,
    "m1_download_report": act_download_report,
}
