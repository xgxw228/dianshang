"""模块五 领域常量与异常。

阈值说明（需求文档未给具体数字，实现处显式落数并标注为可配置）：
- LOW_SAMPLE_MIN = 30：FR-076「样本量不足」的履约件数阈值（课堂示例乙 20 件即低样本）；
- IMMATURE_WINDOW_DAYS = 14：观察期未成熟阈值；
- DEFAULT_DUE_DAYS = 21：合规预审补齐时限（自预审日起算）。
"""
from __future__ import annotations

LOW_SAMPLE_MIN = 30
IMMATURE_WINDOW_DAYS = 14
DEFAULT_DUE_DAYS = 21

RMA_STAGES = ["申请", "授权", "收货", "检验", "处置"]
RMA_FINAL_STAGE = RMA_STAGES[-1]

SAFETY_KEYWORDS = ["发热", "发烫", "冒烟", "冒火星", "起火", "燃烧", "鼓包", "漏电", "爆炸", "焦味", "烧焦", "触电"]

SERVICE_ROLES = {
    "cs_agent": "客服专员",
    "safety_compliance": "产品安全 / 合规负责人",
    "viewer": "只读查看",
}


class IllegalTransitionError(ValueError):
    """RMA 非法状态迁移 / 跳步。"""


class RateLimitedError(RuntimeError):
    """知识检索排队超过 5 秒：HTTP 429 + Retry-After。"""

    def __init__(self, retry_after: int = 3) -> None:
        super().__init__("知识检索排队超过 5 秒，返回 HTTP 429")
        self.status_code = 429
        self.retry_after = retry_after


class KnowledgeAccessError(PermissionError):
    """缺少或无效 X-API-Key。"""


class PermissionDeniedForRole(PermissionError):
    """角色无权执行该动作。"""
