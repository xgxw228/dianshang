"""模块二 —— ERP 只读客户端与映射的离线单测（全部用 MockTransport / 内存夹具，不联网）。"""
from __future__ import annotations

import unittest

import httpx

from module2_supply.control_plane import approve
from module2_supply.erp_mapping import DEFAULT_BUDGET_CNY, build_store_from_erp
from module2_supply.erp_read import (
    ErpAuthError,
    ErpPermissionError,
    ErpReadClient,
    ErpReadError,
    ErpSkuBundle,
    ErpWriteForbidden,
)
from module2_supply.orchestrator import run_supply_chain
from module2_supply.replenishment import run_replenishment
from module2_supply.suppliers import rank_suppliers

AS_OF = "2026-12-25"


class FakeErp:
    """假 ERP：只实现登录 POST + 各资源 GET 分页，记录每一次请求。"""

    def __init__(self, dataset=None, *, login_status=200, first_get_401=False, forbid=()):
        self.dataset = dataset or {}
        self.calls: list[tuple[str, str, dict]] = []
        self.login_count = 0
        self.login_status = login_status
        self.first_get_401 = first_get_401
        self._401_done = False
        self.forbid = set(forbid)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        self.calls.append((request.method, request.url.path, params))
        if request.url.path.endswith("/oauth/access-token"):
            self.login_count += 1
            if self.login_status != 200:
                return httpx.Response(self.login_status, json={"code": 401, "message": "账号或密码错误"})
            return httpx.Response(200, json={
                "code": 0,
                "data": {"access_token": f"tok-{self.login_count}", "expires_in": 7200,
                         "user": {"username": "ecom-agent-ro", "role": "readonly-agent"}},
            })
        if self.first_get_401 and not self._401_done:
            self._401_done = True
            return httpx.Response(401, json={"code": 401, "message": "token expired"})
        resource = request.url.path.split("/api/v1/", 1)[1]
        if resource in self.forbid:
            return httpx.Response(403, json={"code": 403, "message": "无操作权限：缺少 costs:read"})
        items = self.dataset.get(resource, [])
        limit = int(params.get("limit", 50))
        offset = int(params.get("offset", 0))
        return httpx.Response(200, json={
            "items": items[offset:offset + limit], "total": len(items),
            "limit": limit, "offset": offset,
        })


def sample_dataset(products=2, quotes=2):
    return {
        "warehouses": [
            {"id": 1, "name": "华东本地仓", "warehouse_type": "本地仓"},
            {"id": 2, "name": "FBA仓", "warehouse_type": "FBA仓"},
            {"id": 3, "name": "某平台仓", "warehouse_type": "平台仓"},
        ],
        "products": [
            {"id": 100 + i, "sku": f"SKU-{i}", "name": f"商品{i}", "category": "3C电子",
             "cost": 100.0, "moq": 100, "procurement_lead_days": 10, "default_carton_qty": 10}
            for i in range(products)
        ],
        "replenishment": [
            {"id": 200 + i, "recommendation_no": f"REC-{i}", "sku": f"SKU-{i}", "daily_sales": 10.0,
             "fba_available": 0, "local_available": 0, "inbound": 0, "lead_days": 15, "safety_days": 5,
             "moq": 100, "suggested_qty": 999, "suggested_purchase_date": "2026-12-25",
             "stockout_date": "2026-12-28", "status_text": "待处理", "generated_at": "2026-11-19T17:02:37+08:00",
             "store_name": "测试店铺"}
            for i in range(products)
        ],
        "stock/balances": [
            {"id": 300 + i, "sku": f"SKU-{i}", "warehouse_name": "华东本地仓", "quantity": 50, "available": 50}
            for i in range(products)
        ],
        "supplier-quotes": [
            {"id": 400 + i, "quote_no": f"Q-{i}", "supplier_id": 10 + i, "supplier_code": f"S-{i}",
             "supplier_name": f"供应商{i}", "sku": "SKU-0", "currency": "CNY",
             "unit_price": f"{100 + i}.00", "minimum_quantity": 100, "lead_days": 10 + i,
             "status": "effective", "enabled": True, "version": 1}
            for i in range(quotes)
        ],
    }


def make_client(fake: FakeErp) -> ErpReadClient:
    return ErpReadClient("https://erp.test", "u", "p", transport=httpx.MockTransport(fake))


class ErpReadClientTests(unittest.TestCase):
    def test_snapshot_reads_all_resources_with_get_only(self):
        fake = FakeErp(sample_dataset(products=2, quotes=2))
        with make_client(fake) as client:
            snap = client.snapshot()

        self.assertEqual(snap.raw_counts["products"], 2)
        self.assertEqual(snap.raw_counts["replenishment"], 2)
        self.assertEqual(snap.raw_counts["stock/balances"], 2)
        self.assertEqual(snap.raw_counts["supplier-quotes"], 2)
        self.assertEqual(snap.raw_counts["warehouses"], 3)
        # 库存行附上了仓库类型
        self.assertEqual(snap.stock["SKU-0"][0]["_warehouse_type"], "本地仓")
        # 除登录外，全部是 GET
        non_get = [c for c in fake.calls if c[0] != "GET"]
        self.assertEqual(len(non_get), 1)
        self.assertEqual(non_get[0][1], "/api/auth-server/oauth/access-token")
        self.assertEqual(fake.login_count, 1)
        # 仓库在商品之前拉：先建仓库类型映射，再给库存行打标
        self.assertTrue(fake.calls[1][1].endswith("/api/v1/warehouses"))

    def test_only_get_enforced(self):
        fake = FakeErp(sample_dataset())
        with make_client(fake) as client:
            for name in ("post", "put", "patch", "delete", "create_purchase_order"):
                self.assertFalse(hasattr(client, name), f"只读客户端不应该有 {name}")
            with self.assertRaises(ErpWriteForbidden):
                client._request("POST", "/api/v1/products")
            with self.assertRaises(ErpWriteForbidden):
                client._request("DELETE", "/api/v1/purchase-orders")
            with self.assertRaises(ErpReadError):
                client._request("GET", "/api/v1/../api/auth-server/oauth/access-token")
        # 被拒绝的写请求不会真的发出去
        self.assertTrue(all(c[0] == "GET" for c in fake.calls))

    def test_401_triggers_single_relogin(self):
        fake = FakeErp(sample_dataset(products=1, quotes=1), first_get_401=True)
        with make_client(fake) as client:
            snap = client.snapshot()
        self.assertEqual(fake.login_count, 2)
        self.assertEqual(snap.raw_counts["products"], 1)

    def test_403_raises_permission_error_with_message(self):
        fake = FakeErp(sample_dataset(), forbid={"supplier-quotes"})
        with make_client(fake) as client:
            with self.assertRaises(ErpPermissionError) as ctx:
                client.snapshot()
        self.assertIn("无操作权限", str(ctx.exception))

    def test_login_failure_raises_auth_error(self):
        fake = FakeErp(sample_dataset(), login_status=401)
        with make_client(fake) as client:
            with self.assertRaises(ErpAuthError):
                client.snapshot()

    def test_pagination_respects_limit_caps(self):
        fake = FakeErp(sample_dataset(products=450, quotes=250))
        with make_client(fake) as client:
            snap = client.snapshot()
        self.assertEqual(snap.raw_counts["products"], 450)
        self.assertEqual(snap.raw_counts["supplier-quotes"], 250)
        prod_offsets = [int(c[2].get("offset")) for c in fake.calls if c[1].endswith("/products")]
        quote_limits = {int(c[2].get("limit")) for c in fake.calls if c[1].endswith("/supplier-quotes")}
        prod_limits = {int(c[2].get("limit")) for c in fake.calls if c[1].endswith("/products")}
        self.assertEqual(prod_offsets, [0, 200, 400])  # 200 条一页
        self.assertEqual(prod_limits, {200})
        self.assertEqual(quote_limits, {100})  # supplier-quotes 上限 100

    def test_snapshot_cache_reuses_result(self):
        fake = FakeErp(sample_dataset())
        with make_client(fake) as client:
            snap1 = client.snapshot()
            n_calls = len(fake.calls)
            snap2 = client.snapshot()
            self.assertEqual(len(fake.calls), n_calls)  # 不重复请求
            snap3 = client.snapshot(force=True)
            self.assertGreater(len(fake.calls), n_calls)
        self.assertEqual(snap1.fetched_at, snap2.fetched_at)
        self.assertEqual(snap3.raw_counts["products"], 2)

    def test_replenishment_duplicate_recommendation_rows_deduped(self):
        ds = sample_dataset(products=1, quotes=1)
        ds["replenishment"] = ds["replenishment"] * 4
        # 假数据里重复行 id 相同 → 去重后只剩 1 条
        fake = FakeErp(ds)
        with make_client(fake) as client:
            snap = client.snapshot()
        self.assertEqual(len(snap.replenishment["SKU-0"]), 1)

    def test_from_settings_requires_config(self):
        from core.settings import Settings

        empty = Settings(llm_provider="openai_compatible", llm_api_key="", llm_base_url="", llm_model="",
                         llm_timeout_seconds=10.0, llm_temperature=0.0)
        with self.assertRaises(ErpReadError):
            ErpReadClient.from_settings(empty)


# ------------------------------------------------------------------ 映射层夹具
def make_bundle(*, product=True, daily_sales=10.0, extra_quotes=None, overrides=None) -> ErpSkuBundle:
    prod = {
        "id": 1, "sku": "TEST-SKU", "name": "测试耳机", "category": "3C电子", "cost": 1000.0,
        "moq": 100, "procurement_lead_days": 10, "default_carton_qty": 10,
    }
    repl = {
        "id": 2, "recommendation_no": "REC-TEST-1", "sku": "TEST-SKU",
        "daily_sales": daily_sales, "fba_available": 20, "local_available": 50, "inbound": 30,
        "lead_days": 15, "safety_days": 5, "moq": 100, "suggested_qty": 999,
        "suggested_purchase_date": "2026-12-25", "stockout_date": "2026-12-28",
        "status_text": "待处理", "generated_at": "2026-11-19T17:02:37+08:00", "store_name": "测试店铺",
    }
    if overrides:
        repl.update(overrides)
    stock = [
        {"id": 3, "sku": "TEST-SKU", "warehouse_name": "华东本地仓", "quantity": 50, "available": 50,
         "_warehouse_type": "本地仓"},
        {"id": 4, "sku": "TEST-SKU", "warehouse_name": "FBA仓", "quantity": 20, "available": 20,
         "_warehouse_type": "FBA仓"},
    ]
    quotes = [
        {"quote_no": "Q-1", "supplier_id": 1, "supplier_code": "S1", "supplier_name": "甲供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "100.00", "minimum_quantity": 100, "lead_days": 10,
         "status": "effective", "enabled": True, "version": 1},
        {"quote_no": "Q-1b", "supplier_id": 1, "supplier_code": "S1", "supplier_name": "甲供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "105.00", "minimum_quantity": 100, "lead_days": 10,
         "status": "effective", "enabled": True, "version": 2},   # 同供应商更高价 → 应取 100
        {"quote_no": "Q-2", "supplier_id": 2, "supplier_code": "S2", "supplier_name": "乙供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "90.00", "minimum_quantity": 200, "lead_days": 15,
         "status": "effective", "enabled": True, "version": 1},
        {"quote_no": "Q-3", "supplier_id": 3, "supplier_code": "S3", "supplier_name": "丙供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "110.00", "minimum_quantity": 300, "lead_days": 8,
         "status": "effective", "enabled": True, "version": 1},
        {"quote_no": "Q-USD", "supplier_id": 4, "supplier_code": "S4", "supplier_name": "美元供", "sku": "TEST-SKU",
         "currency": "USD", "unit_price": "50.00", "minimum_quantity": 100, "lead_days": 12,
         "status": "effective", "enabled": True, "version": 1},
        {"quote_no": "Q-EXP", "supplier_id": 5, "supplier_code": "S5", "supplier_name": "过期供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "80.00", "minimum_quantity": 100, "lead_days": 12,
         "status": "expired", "enabled": True, "version": 1},
        {"quote_no": "Q-DIS", "supplier_id": 6, "supplier_code": "S6", "supplier_name": "停用供", "sku": "TEST-SKU",
         "currency": "CNY", "unit_price": "70.00", "minimum_quantity": 100, "lead_days": 12,
         "status": "effective", "enabled": False, "version": 1},
    ] + list(extra_quotes or [])
    return ErpSkuBundle(
        sku="TEST-SKU", product=prod if product else None, replenishment_rows=[repl],
        stock_rows=stock, quotes=quotes, warehouses={}, fetched_at="2026-12-25T11:00:00",
        base_url="https://erp.test",
    )


class ErpMappingTests(unittest.TestCase):
    def test_mapping_numbers_follow_replenishment_formula(self):
        res = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers={"ERP-1"})
        rep = run_replenishment(res.store, sku_key="TEST-SKU", as_of=AS_OF, idempotency_key="k1")
        calc = rep["calculation"]
        self.assertEqual(rep["outcome"]["status"], "ok")
        self.assertEqual(calc["daily_avg_sales"], 10.0)        # round(10*30)/30
        self.assertEqual(calc["on_hand"], 50)
        self.assertEqual(calc["fba"], 20)
        self.assertEqual(calc["effective_in_transit"], 30)     # inbound 30，ETA=观察日+15=目标到仓日
        self.assertEqual(calc["target_stock"], 200.0)          # 10*(15+5)
        self.assertEqual(calc["net_gap"], 100.0)               # 200-50-20-30
        self.assertEqual(calc["suggested_qty"], 100)           # ceil(100/10)*10
        self.assertEqual(calc["cargo_value_cny"], 100_000.0)   # 100*1000（products.cost）
        self.assertEqual(rep["outcome"]["approval_route"], "approval")
        self.assertEqual(calc["stockout_date"], "2027-01-04")  # 100 件可售 ÷ 10 = 10 天
        self.assertTrue(calc["stockout_risk"])                 # 到仓 01-09 晚于断货 01-04
        # ERP 自己的 suggested_qty=999 只作对照，不进入计算
        self.assertEqual(res.erp_reference["suggested_qty"], 999)
        self.assertNotEqual(calc["suggested_qty"], 999)
        # 预算为本地参数，来源写清楚
        budget_row = next(p for p in res.provenance if p["field"] == "采购预算")
        self.assertEqual(budget_row["source"], "本地参数")
        self.assertEqual(budget_row["value"], DEFAULT_BUDGET_CNY)

    def test_compliance_option_a_requires_manual_verification(self):
        res = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers={"ERP-1"})
        ranking = rank_suppliers(res.store.suppliers["TEST-SKU"])
        self.assertEqual([r["supplier_id"] for r in ranking["ranked"]], ["ERP-1"])
        excluded = {e["supplier_id"]: e["compliance"] for e in ranking["excluded"]}
        self.assertEqual(excluded, {"ERP-2": "pending", "ERP-3": "pending"})
        # 未勾选任何一家 → 评分无合规供应商
        res_none = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers=())
        self.assertEqual(rank_suppliers(res_none.store.suppliers["TEST-SKU"])["ranked"], [])
        # 报价选项保留三家 CNY + 一家 USD（被排除），过期的/停用的不出现
        included = [o for o in res.supplier_options if o["included"]]
        excluded_opts = [o for o in res.supplier_options if not o["included"]]
        self.assertEqual(sorted(o["supplier_id"] for o in included), ["ERP-1", "ERP-2", "ERP-3"])
        self.assertEqual([o["supplier_id"] for o in excluded_opts], ["ERP-4"])
        self.assertTrue(any("USD" in w for w in res.warnings))

    def test_duplicate_quotes_same_supplier_take_lowest_price(self):
        res = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers={"ERP-1"})
        opt1 = next(o for o in res.supplier_options if o["supplier_id"] == "ERP-1")
        self.assertEqual(opt1["price"], 100.0)

    def test_all_verified_ranking_and_recommendation(self):
        res = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers={"ERP-1", "ERP-2", "ERP-3"})
        ranking = rank_suppliers(res.store.suppliers["TEST-SKU"])
        self.assertEqual([r["supplier_id"] for r in ranking["ranked"]], ["ERP-1", "ERP-3", "ERP-2"])
        self.assertEqual(ranking["ranked"][0]["score"], 90.0)
        self.assertEqual(ranking["ranked"][1]["score"], 86.06)
        self.assertEqual(ranking["ranked"][2]["score"], 81.0)
        self.assertEqual(ranking["excluded"], [])

    def test_end_to_end_on_erp_store_stops_for_approval_then_executes(self):
        res = build_store_from_erp(
            make_bundle(), as_of=AS_OF, verified_suppliers={"ERP-1", "ERP-2", "ERP-3"},
        )
        run = run_supply_chain(res.store, sku_key="TEST-SKU", as_of=AS_OF,
                               idempotency_key="erp-e2e-1", role="planner")
        self.assertEqual(run.status, "PENDING_APPROVAL")
        self.assertEqual(run.purchase_order["qty"], 100)
        self.assertEqual(run.purchase_order["supplier_id"], "ERP-1")
        self.assertEqual(run.approval["required_approvers"], ["采购经理"])
        # 审批通过后写本地 ERP 打桩（只写内存，不碰参考 ERP）
        approve(res.store.approvals[run.approval["approval_id"]], "采购经理")
        from module2_supply.orchestrator import resume_run

        run2 = resume_run(res.store, run_id=run.run_id, as_of=AS_OF, role="planner")
        self.assertEqual(run2.status, "COMPLETED")
        self.assertTrue(run2.purchase_order["erp_receipt"]["confirmed"])
        self.assertTrue(run2.purchase_order["erp_receipt"]["po_no"].startswith("PO-2026-"))

    def test_unverified_all_stops_no_compliant_supplier(self):
        res = build_store_from_erp(make_bundle(), as_of=AS_OF, verified_suppliers=())
        run = run_supply_chain(res.store, sku_key="TEST-SKU", as_of=AS_OF,
                               idempotency_key="erp-e2e-2", role="planner")
        self.assertEqual(run.status, "STOPPED")
        self.assertEqual(run.stop_reason, "no_compliant_supplier")

    def test_missing_product_raises(self):
        with self.assertRaises(ValueError):
            build_store_from_erp(make_bundle(product=False), as_of=AS_OF)

    def test_missing_daily_sales_triggers_stop(self):
        res = build_store_from_erp(make_bundle(daily_sales=None), as_of=AS_OF, verified_suppliers={"ERP-1"})
        rep = run_replenishment(res.store, sku_key="TEST-SKU", as_of=AS_OF, idempotency_key="k2")
        self.assertEqual(rep["outcome"]["status"], "stopped")
        self.assertEqual(rep["outcome"]["stop_reason"], "missing_sales")
        self.assertIn("daily_sales", res.missing)

    def test_stock_discrepancy_warning(self):
        # 补货建议行说 local_available=0，库存批次算出 50 → 要告警
        res = build_store_from_erp(make_bundle(overrides={"local_available": 0}), as_of=AS_OF,
                                   verified_suppliers={"ERP-1"})
        self.assertTrue(any("local_available=0" in w for w in res.warnings))

    def test_zero_carton_triggers_invalid_carton(self):
        bundle = make_bundle()
        bundle.product["default_carton_qty"] = 0
        res = build_store_from_erp(bundle, as_of=AS_OF, verified_suppliers={"ERP-1"})
        rep = run_replenishment(res.store, sku_key="TEST-SKU", as_of=AS_OF, idempotency_key="k3")
        self.assertEqual(rep["outcome"]["stop_reason"], "invalid_carton")
        self.assertIn("default_carton_qty", res.missing)


if __name__ == "__main__":
    unittest.main()
