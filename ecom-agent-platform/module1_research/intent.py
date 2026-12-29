"""模块一 选品调研 —— 意图识别（FR-001）、意图路由（FR-002）与统一问答入口。

- 意图集合：full_pipeline / market_overview / trend / competitor / profit / keyword / review /
  supplier / category / score / qna（11 类，qna 为兜底）；
- 意图识别只走关键词规则（规则优先）：单维度词 → 对应单工具；「产品名 / 产品名+选品/调研」→ 完整调研；
  只有问句 / 方法问题才归 qna，由 LLM 回答（LLM 不参与意图分类，避免被判成通用问答而跳过抓取）；
- 路由：完整调研 → Pipeline；单工具 → 对应工具；qna → 通用问答；
  单工具失败或无对应工具时降级为通用问答（degraded_from / degrade_reason）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from core.llm import LLMClient
from core.settings import Settings, get_settings
from module1_research import qna as qna_mod
from module1_research.common import MARKETPLACES
from module1_research.pipeline import run_pipeline
from module1_research.scoring import derive_dimension_scores
from module1_research.tools import ResearchTools

INTENTS = [
    "full_pipeline", "market_overview", "trend", "competitor", "profit", "keyword",
    "review", "supplier", "category", "score", "qna",
]
INTENT_LABELS = {
    "full_pipeline": "完整选品调研",
    "market_overview": "市场概览",
    "trend": "趋势分析",
    "competitor": "竞品分析",
    "profit": "利润测算",
    "keyword": "关键词研究",
    "review": "评论分析",
    "supplier": "供应商寻源",
    "category": "类目穿透",
    "score": "综合评分",
    "qna": "通用问答",
}

# 关键词规则（按顺序匹配，先匹配到的生效）；qna 为兜底
_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("full_pipeline", ("完整调研", "完整选品", "完整分析", "全面调研", "全面分析", "全流程", "选品调研",
                       "选品报告", "选品分析", "pipeline", "调研一下", "做调研", "调研报告")),
    ("market_overview", ("市场概览", "市场容量", "市场规模", "价格带", "市场情况", "概览")),
    ("trend", ("趋势分析", "趋势", "走势", "trend")),
    ("competitor", ("竞品分析", "竞品", "竞争对手", "对标")),
    ("review", ("评论分析", "评论", "评价", "差评", "痛点", "口碑")),
    ("keyword", ("关键词研究", "关键词", "搜索词", "长尾词")),
    ("profit", ("利润测算", "利润", "利润率", "佣金", "费用测算", "赚不赚钱", "fba费用")),
    ("supplier", ("供应商寻源", "供应商", "货源", "找厂", "1688", "阿里巴巴", "采购渠道")),
    ("category", ("类目穿透", "类目", "分类", "类目节点", "bsr")),
    ("score", ("综合评分", "评分", "打分", "得分")),
]

_MARKET_WORDS = {
    "美国": "US", "英国": "UK", "德国": "DE", "日本": "JP", "加拿大": "CA",
    "美国站": "US", "英国站": "UK", "德国站": "DE", "日本站": "JP", "加拿大站": "CA",
}
_MARKET_RE = re.compile(r"(?<![A-Za-z])(US|UK|DE|JP|CA)(?![A-Za-z])")

# 关键词清洗：多字填充词（不含单字，避免破坏「在线」这类关键词）
_FILLERS = sorted({
    "帮我", "帮忙", "给我", "我想", "我要", "请", "你好", "您好", "请问", "麻烦",
    "一下", "一个", "一次", "做一次", "查一下", "看一下", "看看", "这个", "那个", "这款", "那款",
    "完整调研", "完整选品", "完整分析", "全面调研", "全面分析", "全流程", "选品调研", "选品报告", "选品分析",
    "调研报告", "调研一下", "调研", "完整", "全面", "选品", "分析", "报告", "生成",
    "市场概览", "市场容量", "市场规模", "价格带", "市场情况", "概览", "市场",
    "趋势分析", "趋势", "走势",
    "类目穿透", "类目节点", "类目", "分类", "节点",
    "竞品分析", "竞品", "竞争对手", "对标",
    "评论分析", "评论", "评价", "差评", "痛点", "口碑",
    "关键词研究", "关键词", "搜索词", "长尾词",
    "利润测算", "利润", "利润率", "佣金", "费用测算", "赚不赚钱", "测算",
    "供应商寻源", "供应商", "货源", "找厂", "1688", "阿里巴巴", "采购渠道",
    "综合评分", "评分", "打分", "得分", "查询", "怎么样", "如何", "是否值得做", "值得做", "能不能做",
    "品类", "产品", "商品",
}, key=len, reverse=True)

# 问句 / 方法问题标记：命中就走通用问答（由 LLM 回答或内置 FAQ），不触发“先搜 Amazon / Google”。
_QUESTION_RE = re.compile(
    r"(怎么|如何|怎样|为什么|为何|什么|啥|哪个|哪些|哪种|哪家|吗|是否|能不能|可不可以|值不值|好不好|行不行|要不要|有没有|"
    r"区别|方法|技巧|步骤|流程|介绍|讲讲|说说|聊聊|注意|[?？])"
)


def parse_json_object(raw: str) -> dict[str, Any]:
    """从 LLM 文本中解析第一个 JSON 对象（容忍 ```json 代码块和前后说明文字）。"""
    if not raw or not isinstance(raw, str):
        raise ValueError("LLM 返回为空")
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("响应中未找到 JSON 对象")
    obj = json.loads(text[start:end + 1])
    if not isinstance(obj, dict):
        raise ValueError("JSON 顶层不是对象")
    return obj


def _detect_marketplace(text: str) -> str:
    for word, code in _MARKET_WORDS.items():
        if word in text:
            return code
    m = _MARKET_RE.search(text)
    return m.group(1) if m else ""


def _clean_keyword(text: str) -> str:
    """清洗出关键词；全是填充词 / 站点词时返回空串。"""
    s = re.sub(r"在\s*(?:US|UK|DE|JP|CA|美国|英国|德国|日本|加拿大)\s*站?", " ", text)
    s = _MARKET_RE.sub(" ", s)
    for word in _MARKET_WORDS:
        s = s.replace(word, " ")
    # 先去掉带数字的参数短语（在标点切分之前，避免 39.99 被拆成 39 和 99）
    s = re.sub(r"(?:售价|价格|成本|重量)\s*[:：]?\s*\$?\d+(?:\.\d+)?\s*(?:lb|磅)?", " ", s, flags=re.IGNORECASE)
    s = re.sub(r"[，。,.!?！？、；;：:\n\r\t\"“”'‘’()（）\[\]【】]", " ", s)
    for filler in _FILLERS:
        s = re.sub(re.escape(filler), " ", s, flags=re.IGNORECASE)
    stop_tokens = {"的", "在", "站", "做", "查", "看", "问", "给", "来", "吗", "呢", "吧", "了"}
    tokens = [
        t for t in s.split()
        if t and not re.fullmatch(r"[\d.$]+", t) and t not in stop_tokens
    ]
    cleaned: list[str] = []
    for t in tokens:
        if len(t) > 1 and t.endswith("的"):
            t = t.rstrip("的")
        if t:
            cleaned.append(t)
    return " ".join(cleaned)


def extract_keyword(text: str) -> str:
    return _clean_keyword(text) or text.strip()


def _extract_params(text: str) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for field, patterns in {
        "selling_price": (r"售价\s*[:：]?\s*\$?(\d+(?:\.\d+)?)", r"价格\s*[:：]?\s*\$?(\d+(?:\.\d+)?)"),
        "cost_price": (r"成本\s*[:：]?\s*\$?(\d+(?:\.\d+)?)",),
        "weight_lb": (r"重量\s*[:：]?\s*(\d+(?:\.\d+)?)\s*(?:lb|磅)",),
    }.items():
        for pat in patterns:
            m = re.search(pat, text, flags=re.IGNORECASE)
            if m:
                params[field] = float(m.group(1))
                break
    return params


def rule_recognize(text: str, settings: Optional[Settings] = None) -> dict[str, Any]:
    settings = settings or get_settings()
    raw = (text or "").strip()
    lowered = raw.lower()
    intent = "qna"
    for name, keys in _RULES:
        if any(k.lower() in lowered for k in keys):
            intent = name
            break
    # 规则优先：没有命中单维度/完整调研关键词、也不是问句 / 方法问题时，
    # 按「纯产品名 / 产品请求」（如「无人机」「无人机选品」「帮我看看猫砂这个品类」）走完整调研。
    # 问句 / 方法问题（怎么 / 如何 / 为什么 / 什么 / 吗 / ？…）仍归通用问答。
    if intent == "qna" and not _QUESTION_RE.search(raw):
        cleaned = _clean_keyword(raw)
        if cleaned:
            intent = "full_pipeline"
    marketplace = _detect_marketplace(raw) or settings.default_marketplace or "US"
    keyword = _clean_keyword(raw) if intent == "full_pipeline" else (extract_keyword(raw) if intent != "qna" else raw)
    return {
        "intent": intent,
        "keyword": keyword,
        "marketplace": marketplace,
        "marketplace_explicit": bool(_detect_marketplace(raw)),
        "additional_params": _extract_params(raw),
        "method": "rule",
        "llm_error": None,
        "raw_input": raw,
    }


def recognize_intent(
    text: str, llm: Optional[LLMClient] = None, settings: Optional[Settings] = None
) -> dict[str, Any]:
    """意图识别只走关键词规则（2026-12-29 起）。

    LLM 不再参与意图分类：避免「判成通用问答就不搜 Amazon / Google，直接由大模型泛答」。
    规则明确命中单维度或产品请求后直接路由去抓数据；只有问句 / 方法问题（qna）才由 LLM 回答。
    llm 参数保留仅为兼容既有调用签名。
    """
    return rule_recognize(text, settings)


# ---------------- FR-002 意图路由 ----------------

def _single_tool(intent: str, keyword: str, marketplace: str, params: dict[str, Any],
                 tools: ResearchTools, refresh: bool) -> dict[str, Any]:
    if intent == "market_overview":
        return tools.market_overview(keyword, marketplace, refresh=refresh)
    if intent == "trend":
        return tools.trend_analysis(keyword, marketplace, timeframe=str(params.get("timeframe", "12m")), refresh=refresh)
    if intent == "competitor":
        return tools.competitor_analysis(keyword, marketplace, refresh=refresh)
    if intent == "review":
        comp = tools.competitor_analysis(keyword, marketplace, refresh=refresh)
        asins = comp["data"].get("asins", [])[:5]
        if not asins:
            raise RuntimeError("竞品阶段未产生 ASIN，无法分析评论")
        return tools.review_analysis(asins, marketplace, refresh=refresh, keyword=keyword)
    if intent == "keyword":
        return tools.keyword_research(keyword, marketplace, refresh=refresh)
    if intent == "profit":
        return tools.profit_calculation(
            selling_price=float(params.get("selling_price", 39.99)),
            cost_price=float(params.get("cost_price", tools.default_cost_usd(keyword))),
            weight_lb=float(params.get("weight_lb", 1.2)),
            dims_in=params.get("dims_in", [9.0, 7.0, 5.0]),
            category=keyword,
            marketplace=marketplace,
            freight=params.get("freight"),
            refresh=refresh,
        )
    if intent == "supplier":
        return tools.supplier_sourcing(keyword, marketplace=marketplace, refresh=refresh)
    if intent == "category":
        return tools.category_penetration(node=str(params.get("node") or keyword), depth=int(params.get("depth", 2)), refresh=refresh)
    if intent == "score":
        ov = tools.market_overview(keyword, marketplace, refresh=refresh)
        tr = tools.trend_analysis(keyword, marketplace, refresh=refresh)
        comp = tools.competitor_analysis(keyword, marketplace, refresh=refresh)
        sup = tools.supplier_sourcing(keyword, marketplace=marketplace, refresh=refresh)
        pf = tools.profit_calculation(
            selling_price=float(params.get("selling_price", 39.99)),
            cost_price=float(params.get("cost_price", tools.default_cost_usd(keyword))),
            category=keyword, marketplace=marketplace, refresh=refresh,
        )
        ds = derive_dimension_scores(
            overview=ov.get("data"), trend=tr.get("data"), competitors=comp.get("data"),
            profit=pf.get("data"), suppliers=sup.get("data"),
            target_margin=tools.settings.target_profit_margin,
        )
        env = tools.overall_score(
            keyword=keyword, need_score=ds["demand"]["score"], trend_score=ds["trend"]["score"],
            competition_score=ds["competition"]["score"], profit_score=ds["profit"]["score"],
            supply_score=ds["supply"]["score"], refresh=refresh,
        )
        env["data"]["dimension_evidence"] = {d: {"evidence": v["evidence"], "missing": v["missing"]} for d, v in ds.items()}
        return env
    raise KeyError(f"无对应工具: {intent}")


def route(
    text: str,
    *,
    tools: Optional[ResearchTools] = None,
    llm: Optional[LLMClient] = None,
    use_llm: bool = True,
    marketplace_override: Optional[str] = None,
    refresh: bool = False,
    progress: Any = None,
) -> dict[str, Any]:
    """统一入口：识别意图并路由到 Pipeline / 单工具 / 通用问答。"""
    tools = tools or ResearchTools()
    active_llm = llm if use_llm else None
    rec = recognize_intent(text, active_llm, tools.settings)
    intent = rec["intent"]
    keyword = rec["keyword"]
    marketplace = (marketplace_override or rec["marketplace"] or "US").upper()
    if marketplace not in MARKETPLACES:
        marketplace = "US"

    base = {"input": text, "intent": intent, "intent_label": INTENT_LABELS[intent], "recognition": rec,
            "keyword": keyword, "marketplace": marketplace, "degraded_from": None, "degrade_reason": None}

    if intent == "full_pipeline":
        result = run_pipeline(keyword, marketplace, tools=tools, llm=active_llm, refresh=refresh,
                              use_llm_report=use_llm, progress=progress)
        return {**base, "path": "pipeline", "result": result}

    if intent == "qna":
        ans = qna_mod.answer_question(text, active_llm)
        return {**base, "path": "qna", "result": ans}

    try:
        env = _single_tool(intent, keyword, marketplace, rec.get("additional_params") or {}, tools, refresh)
        if not env.get("ok"):
            raise RuntimeError(env.get("error") or "工具返回失败")
        return {**base, "path": "tool", "tool": intent, "result": env}
    except Exception as exc:  # noqa: BLE001 - 单工具失败降级为通用问答（FR-002）
        ans = qna_mod.answer_question(text, active_llm)
        return {**base, "path": "qna_fallback", "degraded_from": intent,
                "degrade_reason": f"{type(exc).__name__}: {exc}", "result": ans}
