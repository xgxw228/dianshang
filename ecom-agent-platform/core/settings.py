"""平台配置：从项目根目录 .env 读取，缺省给默认值（8.1.18 配置管理）。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"

load_dotenv(ENV_PATH, override=False)


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value is not None else default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name) or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(_env(name) or default))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env(name)
    if not raw:
        return default
    return raw.lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Settings:
    llm_provider: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_timeout_seconds: float
    llm_temperature: float
    default_marketplace: str = "US"
    target_profit_margin: float = 25.0
    cache_ttl_hours: float = 6.0
    crawler_timeout: float = 12.0
    crawler_max_retries: int = 4
    crawler_delay: float = 2.0
    crawler_proxy: str = ""  # 爬虫代理显式配置（CRAWLER_PROXY / TRENDS_PROXY），留空则自动找系统代理
    crawler_brand_limit: int = 24  # 搜索后补抓详情页品牌的最大商品数（在缺品牌商品里按排名等间隔取样，默认 24 条；0=不补抓）
    crawler_brand_cache: str = ""  # 品牌本地持久缓存文件路径（CRAWLER_BRAND_CACHE）：留空=用户缓存目录，off=禁用
    result_cache_path: str = ""  # 工具结果信封本地持久缓存路径（RESULT_CACHE_PATH）：留空=用户缓存目录，off=禁用
    # ---- 只读参考 ERP（只读快照，不写回）----
    erp_base_url: str = ""
    erp_app_id: str = ""
    erp_app_secret: str = ""
    erp_timeout_seconds: float = 20.0
    erp_verify_tls: bool = False
    erp_snapshot_ttl_seconds: int = 300

    @property
    def llm_enabled(self) -> bool:
        return bool(self.llm_api_key)

    @property
    def erp_configured(self) -> bool:
        return bool(self.erp_base_url and self.erp_app_id and self.erp_app_secret)


def get_settings() -> Settings:
    return Settings(
        llm_provider=_env("LLM_PROVIDER", "openai_compatible").lower() or "openai_compatible",
        llm_api_key=_env("LLM_API_KEY"),
        llm_base_url=_env("LLM_BASE_URL", "https://api.deepseek.com/v1").rstrip("/"),
        llm_model=_env("LLM_MODEL", "deepseek-chat"),
        llm_timeout_seconds=_env_float("LLM_TIMEOUT_SECONDS", 60.0),
        llm_temperature=_env_float("LLM_TEMPERATURE", 0.3),
        default_marketplace=(_env("DEFAULT_MARKETPLACE", "US") or "US").upper(),
        target_profit_margin=_env_float("TARGET_PROFIT_MARGIN", 25.0),
        cache_ttl_hours=_env_float("CACHE_TTL_HOURS", 6.0),
        crawler_timeout=_env_float("CRAWLER_TIMEOUT", 12.0),
        crawler_max_retries=_env_int("CRAWLER_MAX_RETRIES", 4),
        crawler_delay=_env_float("CRAWLER_DELAY", 2.0),
        crawler_proxy=_env("CRAWLER_PROXY") or _env("TRENDS_PROXY"),
        crawler_brand_limit=_env_int("CRAWLER_BRAND_LIMIT", 24),
        crawler_brand_cache=_env("CRAWLER_BRAND_CACHE"),
        result_cache_path=_env("RESULT_CACHE_PATH"),
        erp_base_url=_env("ERP_BASE_URL").rstrip("/"),
        erp_app_id=_env("ERP_APP_ID"),
        erp_app_secret=_env("ERP_APP_SECRET"),
        erp_timeout_seconds=_env_float("ERP_TIMEOUT_SECONDS", 20.0),
        erp_verify_tls=_env_bool("ERP_VERIFY_TLS", False),
        erp_snapshot_ttl_seconds=_env_int("ERP_SNAPSHOT_TTL_SECONDS", 300),
    )
