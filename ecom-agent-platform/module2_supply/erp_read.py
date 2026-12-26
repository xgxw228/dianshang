"""模块二 —— ERP 只读客户端（只读参考，绝不写回）。

约束（刻意写死在代码里）：
1. 本客户端只实现 GET；任何非 GET 请求都会在 `_request` 里被直接拒绝，
   不提供 post / put / patch / delete 之类的公开方法。
2. 唯一允许的 POST 是登录换令牌：`POST /api/auth-server/oauth/access-token`
   （只做认证，不改业务数据）。
3. 令牌缓存在内存，到期前 5 分钟自动重登；GET 遇到 401 时重登并重试一次。
4. 分页按各资源自己的 limit 上限取数（products/replenishment ≤ 200，supplier-quotes ≤ 100）。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import httpx

from core.settings import Settings

LOGIN_PATH = "/api/auth-server/oauth/access-token"
_READ_PATH_RE = re.compile(r"/api/v1/[A-Za-z0-9_\-]+(/[A-Za-z0-9_\-]+)*")
MAX_LIMIT: dict[str, int] = {
    "products": 200,
    "replenishment": 200,
    "supplier-quotes": 100,
    "stock/balances": 100,
    "warehouses": 100,
    "suppliers": 100,
}

FBA_WAREHOUSE_TYPES = {"FBA仓", "平台仓"}


class ErpReadError(RuntimeError):
    """ERP 只读访问失败（网络、状态码、结构异常）。"""


class ErpAuthError(ErpReadError):
    """登录失败 / 账号口令错误。"""


class ErpPermissionError(ErpReadError):
    """HTTP 403：账号或角色没有该资源的读取权限。"""


class ErpWriteForbidden(ErpReadError):
    """试图对 ERP 发起非 GET 请求：直接拒绝。"""


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class ErpSnapshot:
    """一次拉取的只读快照（全部在内存里）。"""

    fetched_at: str
    base_url: str
    products: dict[str, dict] = field(default_factory=dict)          # sku -> product
    replenishment: dict[str, list[dict]] = field(default_factory=dict)  # sku -> 行
    stock: dict[str, list[dict]] = field(default_factory=dict)       # sku -> 库存批次（已附 warehouse_type）
    quotes: dict[str, list[dict]] = field(default_factory=dict)      # sku -> 全部报价
    warehouses: dict[str, dict] = field(default_factory=dict)        # 仓库名 -> 仓库行
    raw_counts: dict[str, int] = field(default_factory=dict)

    def skus(self) -> list[str]:
        keys = set(self.replenishment) | set(self.products)
        return sorted(keys)


@dataclass
class ErpSkuBundle:
    """从快照里切出来的单个 SKU 视图，供 erp_mapping 装配 store。"""

    sku: str
    product: Optional[dict]
    replenishment_rows: list[dict]
    stock_rows: list[dict]
    quotes: list[dict]
    warehouses: dict[str, dict]
    fetched_at: str
    base_url: str = ""


class ErpReadClient:
    def __init__(
        self,
        base_url: str,
        app_id: str,
        app_secret: str,
        *,
        timeout: float = 20.0,
        verify_tls: bool = False,
        transport: Optional[httpx.BaseTransport] = None,
        token_ttl_margin: float = 300.0,
        snapshot_ttl_seconds: int = 300,
    ) -> None:
        if not (base_url and app_id and app_secret):
            raise ErpReadError("ERP 未配置：需要 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET")
        self.base_url = base_url.rstrip("/")
        self._app_id = app_id
        self._app_secret = app_secret
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._token_ttl_margin = token_ttl_margin
        self._snapshot_ttl = snapshot_ttl_seconds
        self._snapshot_cache: Optional[ErpSnapshot] = None
        self._snapshot_cached_at: float = 0.0
        self.user: Optional[dict] = None
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout,
            verify=verify_tls,
            transport=transport,
            follow_redirects=True,
        )

    # ------------------------------------------------------------------ 构造
    @classmethod
    def from_settings(cls, settings: Settings) -> "ErpReadClient":
        if not settings.erp_configured:
            raise ErpReadError("ERP 未配置：请在 .env 填写 ERP_BASE_URL / ERP_APP_ID / ERP_APP_SECRET")
        return cls(
            settings.erp_base_url,
            settings.erp_app_id,
            settings.erp_app_secret,
            timeout=settings.erp_timeout_seconds,
            verify_tls=settings.erp_verify_tls,
            snapshot_ttl_seconds=settings.erp_snapshot_ttl_seconds,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "ErpReadClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ------------------------------------------------------------------ 认证
    def _login(self) -> None:
        try:
            resp = self._client.post(
                LOGIN_PATH,
                data={"appId": self._app_id, "appSecret": self._app_secret},
            )
        except httpx.HTTPError as exc:
            raise ErpReadError(f"登录 ERP 失败（网络）：{type(exc).__name__}: {exc}") from exc
        if resp.status_code != 200:
            message = ""
            try:
                message = str(resp.json().get("message") or resp.text)[:120]
            except Exception:  # noqa: BLE001
                message = resp.text[:120]
            raise ErpAuthError(f"登录 ERP 失败：HTTP {resp.status_code} {message}")
        try:
            payload = resp.json()
            data = payload.get("data") or {}
            token = data.get("access_token")
            expires_in = float(data.get("expires_in") or 7200)
        except Exception as exc:  # noqa: BLE001
            raise ErpAuthError(f"登录 ERP 响应无法解析：{exc}") from exc
        if not token:
            raise ErpAuthError(f"登录 ERP 未返回 access_token：{str(payload)[:160]}")
        self._token = token
        self._token_expires_at = time.monotonic() + expires_in
        self.user = data.get("user")

    def _ensure_token(self) -> None:
        now = time.monotonic()
        if not self._token or now >= self._token_expires_at - self._token_ttl_margin:
            self._login()

    # ------------------------------------------------------------------ 请求
    def _request(self, method: str, path: str, *, params: Optional[dict] = None) -> dict:
        """唯一的请求入口：非 GET 一律拒绝（只读约束）。"""
        if method.upper() != "GET":
            raise ErpWriteForbidden(f"只读客户端禁止 {method.upper()} 请求：{path}")
        if not _READ_PATH_RE.fullmatch(path):
            raise ErpReadError(f"只允许访问 /api/v1/ 下的只读接口（不允许 .. 或特殊字符）：{path}")

        self._ensure_token()
        for attempt in (1, 2):
            try:
                resp = self._client.get(
                    path, params=params, headers={"Authorization": f"Bearer {self._token}"}
                )
            except httpx.HTTPError as exc:
                raise ErpReadError(f"读取 ERP 失败（网络）：{type(exc).__name__}: {exc}") from exc
            if resp.status_code == 401 and attempt == 1:
                self._token = None
                self._ensure_token()  # 令牌过期：重登后重试一次
                continue
            break

        if resp.status_code == 403:
            message = self._message(resp)
            raise ErpPermissionError(f"ERP 拒绝读取 {path}：{message}")
        if resp.status_code != 200:
            raise ErpReadError(f"读取 ERP 失败：{path} HTTP {resp.status_code} {self._message(resp)}")
        try:
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ErpReadError(f"ERP 响应不是 JSON：{path} {exc}") from exc

    @staticmethod
    def _message(resp: httpx.Response) -> str:
        try:
            body = resp.json()
            if isinstance(body, dict):
                return str(body.get("message") or body.get("code") or body)[:160]
        except Exception:  # noqa: BLE001
            pass
        return resp.text[:160]

    def _get_all(self, resource: str, *, params: Optional[dict] = None) -> list[dict]:
        """按资源上限分页拉全量。"""
        limit = MAX_LIMIT.get(resource, 100)
        items: list[dict] = []
        offset = 0
        seen_keys: set[str] = set()
        for _ in range(500):  # 防御：最多 500 页
            page_params = dict(params or {})
            page_params.update({"limit": limit, "offset": offset})
            data = self._request("GET", f"/api/v1/{resource}", params=page_params)
            got = data.get("items") or []
            total = data.get("total")
            if not got:
                break
            # 防御：某些接口忽略 offset 时会出现重复页，检测到无新增即停
            fresh = 0
            for row in got:
                key = str(row.get("id") if row.get("id") is not None else row)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append(row)
                fresh += 1
            if fresh == 0:
                break
            if total is not None and len(items) >= int(total):
                break
            offset += len(got)
        return items

    # ------------------------------------------------------------------ 快照
    def snapshot(self, *, force: bool = False) -> ErpSnapshot:
        """拉一次全量只读快照（products / replenishment / stock / quotes / warehouses），内存缓存 TTL。"""
        now = time.monotonic()
        if (
            not force
            and self._snapshot_cache is not None
            and now - self._snapshot_cached_at < self._snapshot_ttl
        ):
            return self._snapshot_cache

        warehouses_list = self._get_all("warehouses")
        wh_by_name = {str(w.get("name")): w for w in warehouses_list}

        products_list = self._get_all("products")
        replenishment_list = self._get_all("replenishment")
        stock_list = self._get_all("stock/balances")
        quotes_list = self._get_all("supplier-quotes")

        snap = ErpSnapshot(fetched_at=_now_iso(), base_url=self.base_url)
        snap.raw_counts = {
            "products": len(products_list),
            "replenishment": len(replenishment_list),
            "stock/balances": len(stock_list),
            "supplier-quotes": len(quotes_list),
            "warehouses": len(warehouses_list),
        }
        snap.warehouses = wh_by_name

        for p in products_list:
            sku = p.get("sku")
            if sku:
                snap.products[str(sku)] = p

        # 补货建议：同一 recommendation_no 有重复行（实测 4 条完全一样），按单号去重
        seen_rec: set[str] = set()
        for row in replenishment_list:
            sku = row.get("sku")
            if not sku:
                continue
            key = str(row.get("recommendation_no") or row.get("id"))
            if key in seen_rec:
                continue
            seen_rec.add(key)
            snap.replenishment.setdefault(str(sku), []).append(row)

        for row in stock_list:
            sku = row.get("sku")
            if not sku:
                continue
            wh = wh_by_name.get(str(row.get("warehouse_name")), {})
            enriched = dict(row)
            enriched["_warehouse_type"] = str(wh.get("warehouse_type") or "")
            snap.stock.setdefault(str(sku), []).append(enriched)

        for q in quotes_list:
            sku = q.get("sku")
            if not sku:
                continue
            snap.quotes.setdefault(str(sku), []).append(q)

        self._snapshot_cache = snap
        self._snapshot_cached_at = now
        return snap

    def bundle(self, snapshot: ErpSnapshot, sku_key: str) -> ErpSkuBundle:
        return ErpSkuBundle(
            sku=sku_key,
            product=snapshot.products.get(sku_key),
            replenishment_rows=list(snapshot.replenishment.get(sku_key, [])),
            stock_rows=list(snapshot.stock.get(sku_key, [])),
            quotes=list(snapshot.quotes.get(sku_key, [])),
            warehouses=snapshot.warehouses,
            fetched_at=snapshot.fetched_at,
            base_url=snapshot.base_url,
        )

    def candidates(self, snapshot: Optional[ErpSnapshot] = None, *, limit: int = 40) -> list[dict]:
        """挑出可算的 SKU：有补货建议行且有生效报价，按建议补货量降序。"""
        snap = snapshot or self.snapshot()
        out: list[dict] = []
        for sku, rows in snap.replenishment.items():
            quotes = [
                q for q in snap.quotes.get(sku, [])
                if q.get("status") == "effective" and q.get("enabled")
            ]
            if not quotes:
                continue
            row = dict(rows[0])
            row["effective_quotes"] = len({q.get("supplier_id") for q in quotes})
            row["has_product"] = sku in snap.products
            out.append(row)
        out.sort(key=lambda r: (-(r.get("suggested_qty") or 0), str(r.get("sku"))))
        return out[:limit]
