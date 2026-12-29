"""模块一 选品调研 —— 调研报告生成（FR-013）。

- 模板路径（默认）：纯确定性拼装 Markdown，十个章节固定，每个结论都带
  「证据 / 来源 / 置信度 / 数据更新时间」四字段的表格；
- LLM 路径（可用且开启时）：把结构化数据交给模型撰写，校验通过（章节齐全、四字段齐全、
  含关键词且长度足够）才采用，否则回退模板并记录 fallback_reason。
"""
from __future__ import annotations

import json
from typing import Any, Optional

from core.llm import LLMClient, LLMError
from module1_research.common import FX_TO_USD_NOTE, MARKETPLACES, TREND_LOW_SAMPLE_NONZERO_RATIO, money, now_iso

REQUIRED_HEADINGS = [
    "执行摘要", "市场概览", "趋势分析", "竞品分析", "利润测算",
    "关键词策略", "评论洞察", "供应商信息", "综合评分与建议", "下一步行动建议",
]
REQUIRED_FIELDS = ["来源", "证据", "置信度", "数据更新时间"]

SECTION_KEYS = {
    "执行摘要": "executive",
    "市场概览": "market_overview",
    "趋势分析": "trend_analysis",
    "竞品分析": "competitor_analysis",
    "利润测算": "profit_calculation",
    "关键词策略": "keyword_research",
    "评论洞察": "review_analysis",
    "供应商信息": "supplier_sourcing",
    "综合评分与建议": "overall_score",
}


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _table(headers: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        lines.append("| " + " | ".join(_cell(c) for c in r) + " |")
    return "\n".join(lines)


def _stage_map(ctx: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["key"]: s for s in ctx.get("stages", [])}


def _env(ctx: dict[str, Any], key: str) -> Optional[dict[str, Any]]:
    st = _stage_map(ctx).get(key)
    if not st or st.get("status") != "completed" or not st.get("result"):
        return None
    return st["result"]


def _data(ctx: dict[str, Any], key: str) -> Optional[dict[str, Any]]:
    env = _env(ctx, key)
    return None if env is None else env.get("data")


def _evidence_row(ctx: dict[str, Any], key: str, conclusion: str, evidence: str) -> list[Any]:
    env = _env(ctx, key) or {}
    return [conclusion, evidence, env.get("source", "—"), env.get("confidence", "—"), env.get("updated_at", "—")]


def _missing_note(ctx: dict[str, Any], key: str, title: str) -> str:
    st = _stage_map(ctx).get(key)
    if not st:
        return f"> {title}：本阶段未执行。\n"
    status = st.get("status")
    if status == "skipped":
        return f"> {title}：本阶段已跳过（{st.get('summary') or '提前终止'}），未产生数据，不做推断。\n"
    if status == "failed":
        return f"> {title}：本阶段失败（{st.get('error') or '未知错误'}），未产生数据，不做推断。\n"
    return f"> {title}：暂无数据。\n"


def _demo_stages(ctx: dict[str, Any]) -> list[str]:
    out = []
    for s in ctx.get("stages", []):
        env = s.get("result")
        if s.get("status") == "completed" and env and env.get("is_demo"):
            out.append(s["label"])
    return out


def _site_label(marketplace: str) -> str:
    return MARKETPLACES.get(marketplace, {}).get("label", marketplace)


# ---------------- 模板报告 ----------------

def _sec_summary(ctx: dict[str, Any]) -> str:
    keyword, marketplace = ctx["keyword"], ctx["marketplace"]
    score = _data(ctx, "overall_score")
    ov = _data(ctx, "market_overview")
    trend = _data(ctx, "trend_analysis")
    profit = _data(ctx, "profit_calculation")
    suppliers = _data(ctx, "supplier_sourcing")

    lines = [f"# 选品调研报告：{keyword}（{marketplace}）", ""]
    lines.append(f"- 站点：{_site_label(marketplace)}")
    lines.append(f"- 关键词：{keyword}")
    lines.append(f"- 生成时间：{now_iso()}")
    lines.append("")
    lines.append("## 一、执行摘要")
    lines.append("")

    if ctx.get("terminated"):
        lines.append(f"- **结论：流程提前终止** —— {ctx.get('terminate_message')}")
    if score:
        lines.append(
            f"- **综合评分 {score['overall_score']} 分，等级 {score['grade']}（{score['grade_label']}），"
            f"推荐动作 `{score['recommendation']}`**。"
        )
        lines.append(f"- 决策建议：{score['decision_advice']}")
    else:
        lines.append("- 综合评分：未生成（流程提前终止或评分阶段失败）。")

    facts = []
    if ov and ov.get("price_stats") and ov["price_stats"].get("avg") is not None:
        ps = ov["price_stats"]
        facts.append(f"均价 {money(ps['avg'], ps.get('currency', 'USD'))}")
    if trend:
        low_tag = "（低样本，仅参考）" if trend.get("low_sample") else ""
        facts.append(f"趋势{trend['direction_label']}（{trend['growth']}%）{low_tag}")
    if profit:
        facts.append(f"利润率 {profit['profit_margin']}%")
    if suppliers and suppliers.get("clues"):
        clues = suppliers["clues"]
        facts.append(f"品牌 / 店铺线索 {suppliers.get('count', len(clues))} 条（{clues[0].get('name', '')} 等）")
    if facts:
        lines.append("- 关键数字：" + "；".join(facts) + "。")

    lines.append("")

    ev_rows = []
    if ov:
        _ps = ov.get("price_stats") or {}
        _ccy = _ps.get("currency", "USD")
        ev_rows.append(_evidence_row(ctx, "market_overview", f"均价 {money(_ps.get('avg'), _ccy)}，Top 样本 {ov['total_product_count']} 个",
                                     f"价格统计：中位 {money(_ps.get('median'), _ccy)}，区间 {money(_ps.get('min'), _ccy)}–{money(_ps.get('max'), _ccy)}（币种 {_ccy}）"))
    if trend:
        low_tag = "【低样本，仅参考】" if trend.get("low_sample") else ""
        ev_rows.append(_evidence_row(ctx, "trend_analysis", f"趋势方向 {trend['direction_label']}（{trend['direction']}）{low_tag}",
                                     f"前后半段平均热度变化 {trend['growth']}%"
                                     + (f"；非零月份 {trend.get('nonzero_points')}/{trend.get('point_count')}，方向仅作参考"
                                        if trend.get("low_sample") else "")))
    if profit:
        ev_rows.append(_evidence_row(ctx, "profit_calculation", f"净利润 ${profit['net_profit']}，利润率 {profit['profit_margin']}%",
                                     profit.get("formula", "")))
    if score:
        ev_rows.append(_evidence_row(ctx, "overall_score", f"综合得分 {score['overall_score']}，等级 {score['grade']}，动作 {score['recommendation']}",
                                     "五维加权：需求 30% / 趋势 15% / 竞争 25% / 利润 20% / 供应链 10%"))
    if ev_rows:
        lines.append(_table(["结论", "证据", "来源", "置信度", "数据更新时间"], ev_rows))
    lines.append("")
    return "\n".join(lines)


def _sec_market(ctx: dict[str, Any]) -> str:
    key = "market_overview"
    if _data(ctx, key) is None:
        return "## 二、市场概览\n\n" + _missing_note(ctx, key, "市场概览") + "\n"
    ov = _data(ctx, key)
    ps, rs, rev = ov["price_stats"], ov["rating_stats"], ov["reviews_stats"]
    rows = [
        _evidence_row(ctx, key, f"商品总数 {ov['total_product_count']} 个", "Amazon 搜索结果页前 N 个商品计数（仅反映样本，不代表全类目）"),
    ]
    if ps.get("avg") is not None:
        ccy = ps.get("currency", "USD")
        rows.append(_evidence_row(ctx, key, f"均价 {money(ps['avg'], ccy)}（中位 {money(ps['median'], ccy)}）",
                                  f"{ps['count']} 个有效价格（币种 {ccy}）：最小 {money(ps['min'], ccy)} / 最大 {money(ps['max'], ccy)} / 标准差 {money(ps['std'], ccy)}"))
    if rs.get("avg") is not None:
        rows.append(_evidence_row(ctx, key, f"平均评分 {rs['avg']}", f"评分分布 {rs['distribution']}"))
    rows.append(_evidence_row(ctx, key, f"平均评论数 {rev['avg']}（总评论数 {rev['total']}）",
                              f"评论数分布 {rev['distribution']}；新品定义：{ov['new_product_rule']}"))
    cr = ov.get("brand_concentration")
    cr_text = f"{cr * 100:.1f}%" if cr is not None else "不可用"
    top_brand_text = ", ".join(b['brand'] + ' ' + format(b['review_share'] * 100, '.1f') + '%' for b in ov.get("top_brands", []))
    rows.append(_evidence_row(ctx, key, f"品牌数 {ov['brand_count']}，Top5 品牌集中度 {cr_text}",
                              f"{ov['brand_concentration_note']}" + (f"；Top 品牌：{top_brand_text}" if top_brand_text else "")))
    rows.append(_evidence_row(ctx, key, f"新品占比 {ov['new_product_ratio'] * 100:.1f}%（{ov['new_product_count']} 个）",
                              f"评论数 < 100 计为新品：{ov['new_product_count']} / {ov['total_product_count']}"))
    return "## 二、市场概览\n\n" + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows) + "\n"


def _sec_trend(ctx: dict[str, Any]) -> str:
    key = "trend_analysis"
    if _data(ctx, key) is None:
        return "## 三、趋势分析\n\n" + _missing_note(ctx, key, "趋势分析") + "\n"
    tr = _data(ctx, key)
    peaks = "、".join(f"{p['label']}（{p['value']}）" for p in tr.get("peak_months", [])[:3]) or "—"
    low = bool(tr.get("low_sample"))
    points = tr.get("trend_data") or []
    point_count = int(tr.get("point_count") or len(points))
    nonzero = tr.get("nonzero_points")
    if nonzero is None:
        nonzero = sum(1 for p in points if float(p.get("value") or 0) > 0)
    ratio = tr.get("nonzero_ratio")
    if ratio is None:
        ratio = round(nonzero / point_count, 3) if point_count else 0.0
    thresh = TREND_LOW_SAMPLE_NONZERO_RATIO * 100
    rows = [
        _evidence_row(ctx, key, f"趋势方向：{tr['direction_label']}（{tr['direction']}）" + ("【低样本，仅参考】" if low else ""),
                      f"前后半段均值比较：后半段均值 > 前半段 × 1.1 判上升，< × 0.9 判下降；本次变化率 {tr['growth']}%"
                      + ("；低样本方向仅作参考" if low else "")),
        _evidence_row(ctx, key, f"增长率 {tr['growth']}%（同比口径 {tr['yoy_growth']}%）",
                      "变化率 =（后半段平均热度 − 前半段平均热度）÷ 前半段平均热度 × 100%（并非严格同比）"),
        _evidence_row(ctx, key, f"峰值月份：{peaks}", f"时间范围 {tr['timeframe']}，共 {len(tr['trend_data'])} 个月度数据点"),
        _evidence_row(ctx, key, f"样本质量：{'低样本' if low else '正常'}（{nonzero}/{point_count} 个月度点非零，非零占比 {ratio * 100:.1f}%）",
                      (f"非零占比 {ratio * 100:.1f}% < {thresh:.0f}%：方向仅作参考、置信度 Low"
                       if low else f"非零占比 ≥ {thresh:.0f}%，方向可用于趋势判断")),
    ]
    note = "\n> 注：Google Trends 热度为相对指数（0–100），只反映相对热度变化，不等于搜索量或销量；只按数据描述，不做过度推断。"
    if low:
        note += (f" 本次序列为低样本（{nonzero}/{point_count} 个非零，占比 {ratio * 100:.1f}% < {thresh:.0f}%），"
                 "方向仅作参考、置信度 Low。")
    if tr.get("direction") == "down":
        note += " 趋势方向为下行：按 9.1.1 继续完成后续阶段，趋势维度在综合评分中计 20 分（满分 100）。"
    note += "\n"
    return "## 三、趋势分析\n\n" + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows) + "\n" + note


def _sec_competitor(ctx: dict[str, Any]) -> str:
    key = "competitor_analysis"
    if _data(ctx, key) is None:
        return "## 四、竞品分析\n\n" + _missing_note(ctx, key, "竞品分析") + "\n"
    env = _env(ctx, key)
    comp = _data(ctx, key)
    comp_ccy = comp.get("currency", "USD")
    rows = []
    if comp.get("price_range"):
        rows.append(_evidence_row(ctx, key, f"竞品价格区间 {money(comp['price_range'][0], comp_ccy)}–{money(comp['price_range'][1], comp_ccy)}",
                                  f"{comp['competitor_count']} 个竞品的价格最小/最大值（币种 {comp_ccy}）"))
    if comp.get("avg_rating") is not None:
        rows.append(_evidence_row(ctx, key, f"竞品平均评分 {comp['avg_rating']}", f"{comp['competitor_count']} 个竞品的评分均值"))
    rows.append(_evidence_row(ctx, key, f"竞品数量 {comp['competitor_count']} 个（按预估销量降序前 N）",
                              "预估月销按评论数 × 2.5 估算（代理指标）"))
    detail = _table(
        ["ASIN", "标题", f"价格({comp_ccy})", "评分", "评论数", "BSR", "预估月销", "Listing 质量分"],
        [[c["asin"], c["title"][:60], c.get("price"), c.get("rating"), c["review_count"],
          c.get("bsr") if c.get("bsr") is not None else "—", c["estimated_sales"], c["listing_quality_score"]]
         for c in comp["competitors"][:5]],
    )
    return ("## 四、竞品分析\n\n"
            + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows)
            + f"\n\n**Top 5 竞品明细**（来源：{env.get('source')}；置信度：{env.get('confidence')}；更新时间：{env.get('updated_at')}）\n\n"
            + detail + "\n")


def _sec_profit(ctx: dict[str, Any]) -> str:
    key = "profit_calculation"
    if _data(ctx, key) is None:
        return "## 五、利润测算\n\n" + _missing_note(ctx, key, "利润测算") + "\n"
    p = _data(ctx, key)
    fx = p.get("fx") or {}
    src = str(fx.get("source_currency") or "USD").upper()
    selling_desc = "输入（USD 口径）"
    if src != "USD":
        if fx.get("selling_price_usd") is not None:
            rate_note = fx.get("rate_note") or FX_TO_USD_NOTE
            selling_desc = (f"由竞品中位价 {money(fx.get('source_median'), src)} 按 "
                            f"1 USD = {fx.get('rate'):g} {src} 近似换算（{rate_note}）")
        else:
            selling_desc = f"{src} 无静态汇率/配置汇率，未换算，回退默认售价（USD 口径）"
    cost_basis = p.get("cost_basis") or "默认成本估算（未录入真实采购报价，可在结果页输入真实成本重算）"
    items = [
        ["售价", p["selling_price"], selling_desc],
        ["成本价", p["cost_price"], cost_basis],
        ["佣金", p["referral_fee"], "max(0.30, 售价 × 15%)"],
        ["FBA 配送费", p["fba_fulfillment"], f"{p['fba_tier_label']}（{p['fba_tier']}）"],
        ["仓储费", p["storage_fee"], f"体积 {p['inputs']['volume_cuft']} 立方英尺 × 0.87 × {p['storage_months']:g} 月"],
        ["头程运费", p["freight"], f"计费方式：{p['inputs']['freight_mode']}"],
        ["关税", p["import_duty"], f"(成本 + 头程) × {p['inputs']['tax_rate'] * 100:g}%"],
        ["总费用", p["total_fees"], "佣金 + FBA + 仓储 + 头程 + 关税"],
        ["净利润", p["net_profit"], "售价 − 成本 − 总费用"],
        ["利润率", f"{p['profit_margin']}%", "净利润 ÷ 售价 × 100%"],
    ]
    table = _table(["项目", "金额 / 数值", "说明"], items)
    ev = _table(
        ["结论", "证据", "来源", "置信度", "数据更新时间"],
        [_evidence_row(ctx, key, f"净利润 ${p['net_profit']}，利润率 {p['profit_margin']}%", p.get("formula", ""))],
    )
    return ("## 五、利润测算\n\n" + table + "\n\n" + ev
            + "\n> 注：费率表为教学口径估算，非 Amazon 实时费率；非 USD 站点售价按该结果使用的汇率口径"
              "（静态近似或 FX_RATES 配置，均非实时）换算成 USD 后代入。成本价为默认估算时不代表真实采购价。"
              "真实利润请按平台费用计算器复算。\n")


def _sec_keyword(ctx: dict[str, Any]) -> str:
    key = "keyword_research"
    if _data(ctx, key) is None:
        return "## 六、关键词策略\n\n" + _missing_note(ctx, key, "关键词研究") + "\n"
    env = _env(ctx, key)
    kw = _data(ctx, key)
    g = kw["groups"]
    rows = [
        _evidence_row(ctx, key, f"关键词 {len(kw['keywords'])} 个：核心词 {len(g['core_words'])} / 长尾词 {len(g['long_tail_words'])} / 低竞争词 {len(g['low_competition_words'])}",
                      f"竞争度规则：{kw['competition_rule']}"),
        _evidence_row(ctx, key, f"低竞争词示例：{('、'.join(g['low_competition_words'][:5]) or '无')}",
                      "按词长估算竞争度（>=5 低竞争）"),
    ]
    detail = _table(
        ["关键词", "搜索量（估算）", "竞争度", "建议 CPC (USD)", "是否长尾"],
        [[k["keyword"], k["search_volume"], k["competition_level"], k["suggested_cpc"], "是" if k["is_long_tail"] else "否"]
         for k in kw["keywords"][:8]],
    )
    return ("## 六、关键词策略\n\n"
            + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows)
            + f"\n\n**关键词明细（前 8）**（来源：{env.get('source')}；搜索量 / CPC 为估算）\n\n" + detail + "\n")


def _sec_review(ctx: dict[str, Any]) -> str:
    key = "review_analysis"
    if _data(ctx, key) is None:
        return "## 七、评论洞察\n\n" + _missing_note(ctx, key, "评论分析") + "\n"
    rv = _data(ctx, key)
    s = rv["sentiment_scores"]
    praise = "、".join(f"{x['keyword']}（{x['mention_count']}）" for x in rv["top_praise_points"]) or "无"
    pain = "、".join(f"{x['keyword']}（{x['mention_count']}）" for x in rv["top_pain_points"]) or "无"
    rows = [
        _evidence_row(ctx, key, f"分析评论 {rv['analyzed_review_count']} 条，平均评分 {rv['avg_rating']}",
                      f"评分分布 {rv['rating_distribution']}"),
        _evidence_row(ctx, key, f"情感占比：正面 {s['positive']}% / 中性 {s['neutral']}% / 负面 {s['negative']}%",
                      "按星级划分：4–5 星正面、3 星中性、1–2 星负面"),
        _evidence_row(ctx, key, f"用户称赞点：{praise}", "好评文本关键词匹配计数"),
        _evidence_row(ctx, key, f"用户抱怨点：{pain}", "差评文本关键词匹配计数"),
        _evidence_row(ctx, key, f"改进建议：{'；'.join(rv['improvement_suggestions'])}", "由差评关键词映射生成"),
    ]
    samples = ""
    if rv.get("sample_reviews"):
        samples = "\n**评论样本**：\n" + "\n".join(
            f"- [{x.get('rating')} 星] {x.get('text')}" for x in rv["sample_reviews"]
        ) + "\n"
    return "## 七、评论洞察\n\n" + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows) + "\n" + samples


def _sec_supplier(ctx: dict[str, Any]) -> str:
    key = "supplier_sourcing"
    if _data(ctx, key) is None:
        return "## 八、供应商信息\n\n" + _missing_note(ctx, key, "供应商寻源") + "\n"
    sp = _data(ctx, key)
    sp_env = _env(ctx, key) or {}
    clues = sp.get("clues") or []
    if clues:
        rows = [_evidence_row(
            ctx, key, f"品牌 / 店铺线索 {sp.get('count', len(clues))} 条（按出现商品数降序）",
            f"来自 Amazon 商品详情页（查看前 {sp.get('checked_products', 0)} 个商品）；仅含品牌 / 店铺名、链接与出现在哪些商品，不含报价、MOQ 与联系方式",
        )]
        detail = _table(
            ["品牌 / 店铺", "类型", "Amazon 链接", "代表商品", "出现商品数", "出现在哪些商品（前 3 个）"],
            [[c.get("name", ""), c.get("kind", ""), c.get("amazon_url", ""), c.get("product_url", ""),
              c.get("count", 0), "；".join((c.get("appear_in") or [])[:3])] for c in clues[:5]],
        )
    else:
        rows = [_evidence_row(ctx, key, "未取得品牌 / 店铺线索",
                              sp_env.get("note") or "Amazon 商品详情页未解析到品牌 / 店铺字段，或商品列表不可用")]
        detail = "（暂无品牌 / 店铺线索）"
    return ("## 八、供应商信息\n\n"
            + _table(["结论", "证据", "来源", "置信度", "数据更新时间"], rows)
            + "\n\n**品牌 / 店铺线索（前 5，按出现商品数降序）**\n\n" + detail
            + "\n\n> 报价、MOQ、交期与联系方式不在 Amazon 商品页中：请询价后在「手动报价」录入真实报价，或在供应链计划中填写。\n")


def _sec_score(ctx: dict[str, Any]) -> str:
    key = "overall_score"
    if _data(ctx, key) is None:
        return "## 九、综合评分与建议\n\n" + _missing_note(ctx, key, "综合评分") + "\n"
    sc = _data(ctx, key)
    ev = _env(ctx, key) or {}
    rows = []
    for dim, item in sc["score_breakdown"].items():
        rows.append([item["label"], item["score"], f"{item['weight'] * 100:g}%", item["weighted"], "见各阶段证据"])
    detail = _table(["维度", "得分(0–100)", "权重", "加权得分", "证据"], rows)
    summary = _table(
        ["结论", "证据", "来源", "置信度", "数据更新时间"],
        [_evidence_row(ctx, key, f"综合 {sc['overall_score']} 分，等级 {sc['grade']}（{sc['grade_label']}），动作 {sc['recommendation']}",
                        sc["decision_advice"])],
    )
    return ("## 九、综合评分与建议\n\n" + detail + "\n\n" + summary + "\n")


def _sec_next_steps(ctx: dict[str, Any]) -> str:
    steps: list[str] = []
    score = _data(ctx, "overall_score")
    suppliers = _data(ctx, "supplier_sourcing")
    profit = _data(ctx, "profit_calculation")
    if ctx.get("terminated"):
        steps.append(f"**已提前终止**：{ctx.get('terminate_message')} 建议放弃该关键词，或调整定价 / 更换关键词后重新调研。")
    if score:
        rec = score["recommendation"]
        if rec == "go":
            if suppliers and suppliers.get("clues"):
                steps.append("进入打样：向推荐供应商索取样品，核验交期、合规与质量；先小批量试单验证转化与评论。")
            else:
                steps.append("进入打样：先确认供应商（如从 Amazon 品牌 / 店铺线索或线下询价）再索取样品，核验交期、合规与质量；先小批量试单验证转化与评论。")
        elif rec == "caution":
            weak = min(score["score_breakdown"], key=lambda d: score["score_breakdown"][d]["score"])
            steps.append(f"谨慎推进：先补齐最弱维度「{score['score_breakdown'][weak]['label']}」的真实信息，再决定是否打样。")
        else:
            steps.append("暂缓投入：当前综合得分处于「不建议」区间，建议换品或重新评估。")
    if suppliers and suppliers.get("clues"):
        first_name = suppliers["clues"][0].get("name", "")
        steps.append(f"按 Amazon 品牌 / 店铺线索（如 {first_name}）核对货源：点线索链接查看店铺或品牌店，询价后手动录入真实报价与交期。")
    if profit:
        steps.append(f"打样后按真实成本复算利润：当前估算利润率 {profit['profit_margin']}%（目标 25%），重点核对头程、关税与 FBA 费用档位。")
    steps.append("确认供应商与成本后，用「送入供应链计划」把可对应字段带入模块二，补齐交期 / 合规 / 库存 / 销量后再生成采购单。")
    return "## 十、下一步行动建议\n\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1)) + "\n"


def _appendix_category(ctx: dict[str, Any]) -> str:
    cat = _data(ctx, "category_penetration")
    if not cat or not cat.get("tree"):
        return ""
    lines = ["## 附录：类目穿透（估计值）", ""]
    for root in cat["tree"][:2]:
        lines.append(f"- **{root['name']}**（BSR 基准 {root.get('bsr_benchmark')}，规模估计 {root.get('estimated_category_size'):,}）")
        for child in root.get("children", [])[:4]:
            lines.append(f"  - {child['name']}（BSR 基准 {child.get('bsr_benchmark')}，规模估计 {child.get('estimated_category_size'):,}）")
    lines.append("")
    lines.append("> 注：BSR 基准线与类目规模为估计值。")
    lines.append("")
    return "\n".join(lines)


def build_template_report(ctx: dict[str, Any]) -> str:
    parts = [
        _sec_summary(ctx), _sec_market(ctx), _sec_trend(ctx), _sec_competitor(ctx),
        _sec_profit(ctx), _sec_keyword(ctx), _sec_review(ctx), _sec_supplier(ctx),
        _sec_score(ctx), _sec_next_steps(ctx), _appendix_category(ctx),
    ]
    return "\n".join(p for p in parts if p).strip() + "\n"


# ---------------- LLM 报告 ----------------

def build_llm_payload(ctx: dict[str, Any]) -> dict[str, Any]:
    """给 LLM 的紧凑数据包：只放关键结论与证据，不放 48 条原始商品。"""
    payload: dict[str, Any] = {
        "keyword": ctx["keyword"],
        "marketplace": ctx["marketplace"],
        "terminated": ctx.get("terminated", False),
        "terminate_message": ctx.get("terminate_message", ""),
        "stages": [],
    }
    for s in ctx.get("stages", []):
        entry: dict[str, Any] = {
            "key": s["key"], "label": s["label"], "status": s["status"], "summary": s.get("summary", ""),
        }
        env = s.get("result")
        if s.get("status") == "completed" and env:
            entry.update({
                "source": env.get("source"), "confidence": env.get("confidence"),
                "updated_at": env.get("updated_at"), "is_demo": env.get("is_demo"),
                "note": env.get("note", ""),
            })
            data = dict(env.get("data") or {})
            if s["key"] == "competitor_analysis":
                data["competitors"] = data.get("competitors", [])[:5]
            if s["key"] == "review_analysis":
                data.pop("sample_reviews", None)
            if s["key"] == "market_overview":
                data.pop("top_brands", None)
            entry["data"] = data
        elif s.get("error"):
            entry["error"] = s["error"]
        payload["stages"].append(entry)
    return payload


def _validate_llm_report(md: str, ctx: dict[str, Any]) -> Optional[str]:
    """校验 LLM 输出：章节齐全、四字段齐全、含关键词、长度足够。返回失败原因或 None。"""
    if not md or len(md.strip()) < 600:
        return "LLM 报告过短"
    for h in REQUIRED_HEADINGS:
        if h not in md:
            return f"缺少章节「{h}」"
    for f in REQUIRED_FIELDS:
        if f not in md:
            return f"缺少字段「{f}」"
    if ctx["keyword"] not in md:
        return "报告未包含关键词"
    return None


def generate_report(ctx: dict[str, Any], llm: Optional[LLMClient] = None) -> dict[str, Any]:
    """返回 {markdown, generated_by, fallback_reason, generated_at}。"""
    template = build_template_report(ctx)
    if llm is None or not getattr(llm, "available", False):
        return {"markdown": template, "generated_by": "template", "fallback_reason": "LLM 未启用，使用确定性模板", "generated_at": now_iso()}

    system = (
        "你是跨境电商选品分析报告撰写助手。只允许使用用户提供的 JSON 数据，禁止编造数字或结论；"
        "所有数字必须逐字来自 JSON 的 data / summary / note 字段，禁止自行估算、换算、外推或补充 JSON 里没有的数字，"
        "JSON 没有的数字写「未提供」；数据缺失或阶段 skipped/failed 时明确写「未产生数据，不做推断」。"
        "必须按以下十个二级标题输出 Markdown（标题文字保持一致）：\n"
        "## 一、执行摘要\n## 二、市场概览\n## 三、趋势分析\n## 四、竞品分析\n## 五、利润测算\n"
        "## 六、关键词策略\n## 七、评论洞察\n## 八、供应商信息\n## 九、综合评分与建议\n## 十、下一步行动建议\n"
        "要求：每个结论用表格呈现，表格列必须包含：结论 | 证据 | 来源 | 置信度 | 数据更新时间；"
        "来源与置信度按 JSON 如实填写，不编造数字；供应商信息章节只写品牌 / 店铺线索，没有报价、MOQ、联系方式时不编造；"
        "趋势只按数据描述，禁止过度推断。"
        "每个章节务必精炼（表格为主，全文控制在 2500 个汉字左右），必须把十个章节全部写完，不得省略或合并章节。"
    )
    try:
        payload = build_llm_payload(ctx)
        raw = llm.chat(
            [{"role": "system", "content": system},
             {"role": "user", "content": "结构化调研数据（JSON）：\n" + json.dumps(payload, ensure_ascii=False)}],
            temperature=0.2, max_tokens=5000,
        )
        md = (raw or "").strip()
        if md.startswith("```"):
            md = md.strip("`")
            if md.lower().startswith("markdown"):
                md = md[8:]
            md = md.strip()
        reason = _validate_llm_report(md, ctx)
        if reason is None:
            return {"markdown": md + "\n", "generated_by": "llm", "fallback_reason": "", "generated_at": now_iso()}
        return {"markdown": template, "generated_by": "template", "fallback_reason": f"LLM 报告校验失败：{reason}", "generated_at": now_iso()}
    except LLMError as exc:
        return {"markdown": template, "generated_by": "template", "fallback_reason": f"LLM 调用失败：{exc}", "generated_at": now_iso()}
    except Exception as exc:  # noqa: BLE001
        return {"markdown": template, "generated_by": "template", "fallback_reason": f"LLM 报告异常：{type(exc).__name__}: {exc}", "generated_at": now_iso()}
