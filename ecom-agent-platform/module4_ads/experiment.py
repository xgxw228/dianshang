"""模块四 广告与经营 —— 经营模式差异化 / 单变量实验设计（FR-065 / FR-066）。"""
from __future__ import annotations

from typing import Any, Optional

from module4_ads.models import ExperimentDraft

# FR-065：三种经营模式的决策框架（不是统一阈值，换模式要换目标与依据）
MODE_FRAMEWORKS: dict[str, dict[str, Any]] = {
    "铺货": {
        "goal": "广覆盖、低单品投入、快速试款",
        "decision_basis": ["小额试投", "样本是否达标（曝光/点击是否跑够）", "按品种整体筛选，不按单日波动砍品"],
        "actions": ["单 SKU 设小额预算上限试投", "未达样本不急删品，先补样本或暂停待观察", "达标后再决定加投/保留/淘汰"],
        "cautions": ["铺货整体预算容易失控，单品上限必须硬约束", "低样本时不能断言某关键词无效（ADS-002）"],
        "diff_from_others": "铺货与精品相比不追求单品打深；与品牌相比不做词结构经营，先求覆盖与试错成本可控",
    },
    "精品": {
        "goal": "单品打深，按贡献利润与词效率持续优化",
        "decision_basis": ["贡献利润（广告前贡献率）", "库存覆盖天数与补货 ETA", "词效率（同口径 ACOS/ROAS/CPC 与转化）"],
        "actions": ["按利润口径设预算上限，不追平台通用 ACOS 目标", "钱往高效词/高效广告位倾斜", "低效词先诊断再决定降价/否词/停投"],
        "cautions": ["扩量前先看库存，避免断货", "优化动作一次改一个变量，便于解释"],
        "diff_from_others": "与铺货相比看单品深度与利润；与品牌相比弱化品牌词/非品牌词结构，强调词效率与利润",
    },
    "品牌": {
        "goal": "品牌词守护 + 非品牌词获客探索 + 体验目标并重",
        "decision_basis": ["品牌词与非品牌词分开解读", "自然流量/复购/搜索结构", "体验目标（退货、评价）与利润"],
        "actions": ["品牌词与非品牌词分开设预算与目标", "非品牌词承担获客探索，不以同一 ACOS 目标一刀切", "用自然流量、复购、搜索结构补充证据，不凭词名宣布广告增量"],
        "cautions": ["品牌词可能承接已有需求，广告增量不等于全部归因销售", "单一 ACOS 目标不适用于所有词类"],
        "diff_from_others": "与铺货/精品相比多一层品牌资产与体验目标，不能只替换模式名称",
    },
}


def mode_decision(mode: str) -> dict[str, Any]:
    """FR-065：按经营模式返回差异化决策框架（框架，不是统一阈值）。"""
    if mode not in MODE_FRAMEWORKS:
        raise ValueError(f"经营模式只支持 铺货 / 精品 / 品牌，收到：{mode}")
    fw = MODE_FRAMEWORKS[mode]
    return {
        "mode": mode,
        "goal": fw["goal"],
        "decision_basis": list(fw["decision_basis"]),
        "actions": list(fw["actions"]),
        "cautions": list(fw["cautions"]),
        "diff_from_others": fw["diff_from_others"],
        "note": "这是决策框架，不是统一阈值；不同模式的目标与依据不同，不是换个名称",
    }


def all_modes() -> list[dict[str, Any]]:
    return [mode_decision(m) for m in ("铺货", "精品", "品牌")]


_REQUIRED_TEXT_FIELDS = [
    ("object_type", "实验对象类型（keyword/search_term/campaign/budget/placement）"),
    ("object_ref", "实验对象标识"),
    ("current_state", "现状"),
    ("sole_change", "唯一主改动"),
    ("date_window", "实验日期窗口"),
    ("population", "人群/流量条件"),
    ("primary_metric", "主指标"),
    ("guardrail_metric", "守护指标"),
    ("stop_line", "停止线"),
    ("owner", "负责人"),
    ("rollback_action", "回退动作"),
]


def validate_experiment(payload: dict[str, Any]) -> list[str]:
    """返回拒绝原因列表；空列表 = 通过。"""
    reasons: list[str] = []
    for key, label in _REQUIRED_TEXT_FIELDS:
        val = payload.get(key)
        if not isinstance(val, str) or not val.strip():
            reasons.append(f"缺少{label}（{key}）")
    budget = payload.get("budget_cap_cents")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget <= 0:
        reasons.append("预算上限（budget_cap_cents）必须是大于 0 的分币整数")
    changes = payload.get("changes")
    if changes is not None:
        if not isinstance(changes, (list, tuple)) or len(changes) != 1:
            reasons.append("一次实验只改变一个主因素：changes 必须恰好 1 项，收到 " +
                           (str(list(changes)) if isinstance(changes, (list, tuple)) else type(changes).__name__))
    if reasons:
        return reasons
    if payload.get("primary_metric", "").strip() == payload.get("guardrail_metric", "").strip():
        reasons.append("主指标与守护指标不能是同一个指标")
    observe = payload.get("observe_days")
    if observe is not None and (not isinstance(observe, int) or observe <= 0):
        reasons.append("观察天数（observe_days）必须是正整数")
    return reasons


DEFAULT_INTERFERENCE = [
    "大促活动：促销会同时改变转化与流量，污染实验，需在实验中标注",
    "断货/库存波动：缺货会压低转化，不能归因到本次改动，需标注",
    "其他同步改动（价格、图片、预算）与竞品变化：会混淆因果，窗口内禁止同步改",
]


def design_experiment(payload: dict[str, Any], *, experiment_id: Optional[str] = None) -> dict[str, Any]:
    """FR-066：校验并输出单变量实验建议单；不合格返回拒绝原因（不产出实验单）。

    只产出建议单：executable=False、approval_required=True，外部广告修改一律不走本系统。
    """
    reasons = validate_experiment(payload)
    if reasons:
        return {"status": "rejected", "reasons": reasons,
                "boundary_note": "实验设计被拒绝：字段不全或一次改动多个因素，不产出建议单"}
    notes = list(payload.get("interference_notes") or [])
    for default_note in DEFAULT_INTERFERENCE:
        if not any(default_note.split("：")[0] in n for n in notes):
            notes.append(default_note)
    draft = ExperimentDraft(
        experiment_id=experiment_id or payload.get("experiment_id") or "EXP-DRAFT-001",
        object_type=payload["object_type"],
        object_ref=payload["object_ref"],
        current_state=payload["current_state"],
        sole_change=payload["sole_change"],
        date_window=payload["date_window"],
        population=payload["population"],
        primary_metric=payload["primary_metric"],
        guardrail_metric=payload["guardrail_metric"],
        budget_cap_cents=int(payload["budget_cap_cents"]),
        stop_line=payload["stop_line"],
        owner=payload["owner"],
        rollback_action=payload["rollback_action"],
        observe_days=int(payload.get("observe_days") or 7),
        interference_notes=notes,
        why=payload.get("why") or f"现状：{payload['current_state']}；拟仅改：{payload['sole_change']}",
        evidence_to_stop_or_rollback=payload.get("evidence_to_stop_or_rollback") or payload["stop_line"],
        mode=payload.get("mode", ""),
        approval_required=True,
        executable=False,
        status="draft",
    ).to_dict()
    draft["answers_four_questions"] = {
        "为什么改": draft["why"],
        "改什么": f"只改 {draft['object_ref']} 的「{draft['sole_change']}」（唯一主改动）",
        "观察多久": f"{draft['observe_days']} 天（窗口 {draft['date_window']}）",
        "什么证据说明该停止或回退": f"停止线：{draft['stop_line']}；回退：{draft['rollback_action']}",
    }
    draft["boundary_note"] = "只产出实验建议单，不执行外部广告修改（不在本系统执行）；预算/竞价/否词调整须先经审批（ADS-003）"
    return draft


def demo_experiment(mode: str = "精品") -> dict[str, Any]:
    """内置课堂示例实验：只调一个关键词的竞价，主指标 CVR/ACOS，守护指标 CPC。"""
    return design_experiment({
        "experiment_id": "EXP-ADS-2026-001",
        "object_type": "keyword",
        "object_ref": "kw-tee-mens-cotton",
        "current_state": "关键词 kw-tee-mens-cotton：7 天窗口，CTR 2.0%、ACOS 12.5%、CPC 0.50，近 7 天样本 10000 曝光/200 点击/20 单",
        "sole_change": "仅将关键词竞价从 $0.55 下调至 $0.50（不同时改预算/否词/素材）",
        "date_window": "2026-12-01 ~ 2026-12-07",
        "population": "美国站 TEE-BK-M 活动 A 的精准匹配流量",
        "primary_metric": "ACOS（同 7 天归因窗口、USD）",
        "guardrail_metric": "CTR 不低于 1.5%，且 CPC 不高于 $0.50",
        "budget_cap_cents": 15000,
        "stop_line": "连续 3 天 CTR < 1.5% 或累计花费达到预算上限 $150 时停止",
        "owner": "广告运营",
        "rollback_action": "恢复到 $0.55 竞价，并暂停该关键词 48 小时观察",
        "observe_days": 7,
        "mode": mode,
        "why": "先固定其它变量，验证竞价小幅下调对 ACOS 的影响，避免同时改预算导致原因分不清",
    }, experiment_id="EXP-ADS-2026-001")
