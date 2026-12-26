"""模块一 选品调研 —— 通用问答（FR-014）。

有 LLM 时直接调用，回复语言跟随用户；无 LLM 或调用失败时用内置 FAQ 规则兜底（method=rule_fallback）。
"""
from __future__ import annotations

from typing import Any, Optional

from core.llm import LLMClient, LLMError

_SYSTEM = (
    "你是跨境电商选品调研助手。用与用户相同的语言，简洁、具体地回答选品相关问题；"
    "涉及数据时说明这是估算或演示口径，不要编造具体数字；超出选品范围的问题礼貌说明你能帮什么。"
)

_FAQ: list[tuple[tuple[str, ...], str]] = [
    (("你好", "hello", "hi", "在吗"),
     "你好，我是选品调研助手。输入品类关键词（如「宠物饮水机」）可做 9 步完整调研；也可以单独问「市场概览」「趋势」「竞品」「评论」「关键词」「利润」「供应商」「类目」「综合评分」。"),
    (("利润", "佣金", "fba", "赚不赚钱", "利润率"),
     "利润测算按确定性公式算：净利润 = 售价 − 成本 − 总费用；总费用 = 佣金 max($0.30, 售价×15%) + FBA 配送费（按尺寸重量分档）+ 仓储费（体积×0.87/立方英尺·月）+ 头程运费 + 关税（(成本+头程)×税率，默认 7.5%）；利润率 = 净利润 ÷ 售价 × 100%。费率表为教学口径估算，真实费用请以 Amazon 费用计算器为准。"),
    (("供应商", "1688", "货源", "厂家", "找厂"),
     "供应商寻源会先尝试抓取 1688 搜索结果（按价格升序输出名称、报价、起订量、店铺评分、成交额、链接）；如果平台返回拦截页，会自动改用演示供应商并明确标记「演示数据、低置信度」。"),
    (("趋势", "google", "走势"),
     "趋势分析先尝试 Google Trends 的月度热度序列，用前后半段均值对比判方向（>1.1 倍上升，<0.9 倍下降，否则稳定）；取不到时用演示序列兜底并标记低置信度。若月度点里非零月份占比低于 60%（低样本），方向仅作参考、置信度降为 Low，不用于提前终止。注意热度是相对指数，不等于搜索量或销量。"),
    (("评论", "差评", "痛点", "评价"),
     "评论分析从评论里用关键词匹配提取称赞点与抱怨点，给出情感占比和改进建议；没有评论数据时返回空结构和 Low 置信度，不编造。"),
    (("关键词", "长尾", "搜索词", "cpc"),
     "关键词研究先尝试 Amazon 搜索建议（Autocomplete）；取不到时用预设扩展词兜底。竞争度按词长估算：去空格字符数 ≥5 低竞争、≥3 中、否则高（FR-009 原始规则）；搜索量与 CPC 为估算值。"),
    (("选品", "怎么选", "流程", "调研", "步骤"),
     "完整选品调研固定 9 步：市场概览 → 趋势分析 → 类目穿透 → 竞品分析 → 评论分析 → 关键词研究 → 利润测算 → 供应商寻源 → 综合评分，最后输出带来源 / 证据 / 置信度 / 更新时间的 Markdown 报告。趋势下行且样本充足（非零月份占比 ≥ 60%）、或利润率低于目标（默认 25%）会提前终止并建议放弃或调价；趋势低样本只标注、不提前终止。"),
    (("类目", "bsr", "节点"),
     "类目穿透返回从根类目逐级下钻的类目树，每个节点有 BSR 基准线和类目规模估计；这些是估计值，不接真实类目接口。"),
    (("评分", "打分", "综合"),
     "综合评分按五维加权：市场需求 30%、趋势 15%、竞争 25%、利润 20%、供应链 10%；≥80 为 A（go），≥65 为 B（go），≥50 为 C（caution），<50 为 D（abandon）。维度得分是启发式估算，并附证据。"),
    (("报告", "来源", "置信度"),
     "调研报告的每条结论都以表格给出「结论 | 证据 | 来源 | 置信度 | 数据更新时间」；使用演示兜底数据的结果会明确标注「演示数据」，置信度为 Low。"),
]

_DEFAULT = (
    "我暂时只熟悉选品调研相关的问题。你可以：①输入关键词做完整调研（如「帮我完整调研宠物饮水机 US 站」）；"
    "②指定单维度查询（市场概览 / 趋势 / 竞品 / 评论 / 关键词 / 利润 / 供应商 / 类目 / 综合评分）；③问选品方法类问题。"
)


def rule_answer(text: str) -> str:
    lowered = (text or "").lower()
    for keys, answer in _FAQ:
        if any(k.lower() in lowered for k in keys):
            return answer
    return _DEFAULT


def answer_question(text: str, llm: Optional[LLMClient] = None) -> dict[str, Any]:
    """返回 {answer, method, source, fallback_reason}。method: llm / rule_fallback。"""
    fallback_reason = ""
    if llm is not None and getattr(llm, "available", False):
        try:
            ans = llm.chat(
                [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": text}],
                max_tokens=600,
            )
            if ans and ans.strip():
                return {"answer": ans.strip(), "method": "llm", "source": "LLM 通用问答", "fallback_reason": ""}
            fallback_reason = "LLM 返回空内容"
        except LLMError as exc:
            fallback_reason = f"LLM 调用失败：{exc}"
    return {
        "answer": rule_answer(text),
        "method": "rule_fallback",
        "source": "内置 FAQ 规则（无 LLM 时兜底）",
        "fallback_reason": fallback_reason,
    }
