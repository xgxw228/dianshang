"""模块四 广告与经营 —— 数据对象（对应 14.1.4）。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class AdFact:
    """广告日事实：一行 = 某活动 × 某天 × 某粒度（关键词/搜索词/广告位）× 某归因窗口 × 某币种。

    分币整数：spend_cents / attributed_sales_cents。
    自动投放关键词 keyword_text 允许为 None（不拿活动名填充）。
    """
    fact_id: str
    business_date: str
    campaign_id: str
    store_id: str
    sku: str
    currency: str = ""
    attribution_window_days: Optional[int] = None
    keyword_text: Optional[str] = None
    match_type: Optional[str] = None
    search_term: Optional[str] = None
    placement: Optional[str] = None
    impressions: int = 0
    clicks: int = 0
    attributed_orders: int = 0
    spend_cents: int = 0
    attributed_sales_cents: int = 0
    observation_cutoff: str = ""          # 观察截点：抓数时点（用于判断窗口是否成熟）

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class MetricResult:
    """广告指标结果（14.1.4）：dimension / group_key / currency / window + 五个指标 + null 标注。"""
    dimension: str
    group_key: Any
    currency: str
    attribution_window_days: Optional[int]
    ctr: Optional[float]
    cpc: Optional[float]
    cvr: Optional[float]
    acos: Optional[float]
    roas: Optional[float]
    null_flags: list[str] = field(default_factory=list)
    row_count: int = 0
    facts_scope: str = ""

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ExperimentDraft:
    """广告实验建议单（14.1.4）：只出建议，不执行外部广告修改；审批走模块二状态机。"""
    experiment_id: str
    object_type: str                 # keyword / search_term / campaign / budget / placement
    object_ref: str
    current_state: str
    sole_change: str                 # 唯一主改动
    date_window: str
    population: str
    primary_metric: str
    guardrail_metric: str
    budget_cap_cents: int
    stop_line: str
    owner: str
    rollback_action: str
    observe_days: int = 7
    interference_notes: list[str] = field(default_factory=list)
    why: str = ""
    evidence_to_stop_or_rollback: str = ""
    mode: str = ""
    approval_required: bool = True
    executable: bool = False
    status: str = "draft"

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)
