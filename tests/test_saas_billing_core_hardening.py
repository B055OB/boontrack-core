"""tests/test_saas_billing_core_hardening.py

Unit tests verifying P1 & P2 SaaS Billing & Subscription Core Hardening (CCC Mandated):
1. SSOT pricing reconciliation: CHECKOUT_LITE=0, STARTER/SOLO=99000, PRO_SCALE=299000, TEAM_SCALE=499000.
2. Read-only preview on /api/v1/billing/prorate-upgrade (zero payment_intents writes, zero invoice creation).
3. Fail-closed proration: DB unavailable -> 503 BILLING_DB_UNAVAILABLE; tenant missing -> 404 TENANT_NOT_FOUND.
4. Tenant boundary UUID + slug consistency on /api/v1/billing/topup-session (mismatch -> 403 TENANT_BOUNDARY_MISMATCH).
5. Durable & atomic DB idempotency on /api/v1/billing/topup-session (concurrent, cross-instance, post-restart).
6. SAAS_BILLING_STAGE3_HOLD=true rejects all billing mutation operations.
7. Fail-closed subscription_guard & zero hardcoded slug privileges in entitlement_routes.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.billing_pricing_ssot import (
    CANONICAL_TIER_MONTHLY_PRICING_IDR,
    PLAN_PRICING_LOWER,
    TOPUP_PACKAGE_CATALOG_SSOT,
)
from app.core.security.inter_service_auth import (
    create_inter_service_signed_headers,
    replay_guard,
)
from app.core.subscription_guard import get_tenant_subscription_state
from app.routes.billing_routes import billing_router
from app.routes.entitlement_routes import (
    can_use,
    get_entitlements_endpoint,
    get_limit,
    get_tenant_entitlement,
)
from app.routes.shop_subscription_routes import shop_subscription_fastapi_router
from app.services.billing_service import (
    BillingStage3HoldError,
    TIER_MONTHLY_PRICING,
    billing_service,
)
from app.services.subscription_service import (
    PLAN_PRICING,
    ProrationResult,
    create_subscription_invoice,
)


def _build_test_app() -> TestClient:
    app = FastAPI()
    app.include_router(billing_router)
    app.include_router(shop_subscription_fastapi_router)
    return TestClient(app)


class _DurableInMemorySupabaseStub:
    """Simulates durable PostgreSQL/Supabase tables across instances and restarts."""

    def __init__(self, tenants_rows: List[Dict[str, Any]]):
        self.tenants = list(tenants_rows)
        self.saas_billing_invoices: List[Dict[str, Any]] = []
        self.payment_intents: List[Dict[str, Any]] = []

    def table(self, name: str):
        return _TableQueryStub(self, name)


class _TableQueryStub:
    def __init__(self, db: _DurableInMemorySupabaseStub, table_name: str):
        self._db = db
        self._table = table_name
        self._op = "select"
        self._filters: Dict[str, Any] = {}
        self._payload: Any = None
        self._maybe_single = False

    def select(self, *_args, **_kwargs):
        self._op = "select"
        return self

    def insert(self, payload: Dict[str, Any]):
        self._op = "insert"
        self._payload = dict(payload)
        return self

    def update(self, payload: Dict[str, Any]):
        self._op = "update"
        self._payload = dict(payload)
        return self

    def upsert(self, payload: Dict[str, Any], **_kwargs):
        self._op = "upsert"
        self._payload = dict(payload)
        return self

    def eq(self, col: str, val: Any):
        self._filters[col] = val
        return self

    def limit(self, _n: int):
        return self

    def maybe_single(self):
        self._maybe_single = True
        return self

    def execute(self):
        rows = getattr(self._db, self._table, None)
        if rows is None:
            rows = []

        if self._op == "select":
            matched = [
                dict(r)
                for r in rows
                if all(str(r.get(k, "")).lower() == str(v).lower() for k, v in self._filters.items())
            ]
            if self._maybe_single:
                return MagicMock(data=matched[0] if matched else None)
            return MagicMock(data=matched)

        if self._op == "insert":
            if self._table == "saas_billing_invoices":
                for r in rows:
                    if (
                        str(r.get("tenant_id", "")).lower() == str(self._payload.get("tenant_id", "")).lower()
                        and r.get("idempotency_key") == self._payload.get("idempotency_key")
                    ):
                        raise RuntimeError("duplicate key value violates unique constraint (23505)")
            rows.append(dict(self._payload))
            return MagicMock(data=[dict(self._payload)])

        if self._op == "update":
            updated = []
            for r in rows:
                if all(str(r.get(k, "")).lower() == str(v).lower() for k, v in self._filters.items()):
                    r.update(self._payload)
                    updated.append(dict(r))
            return MagicMock(data=updated)

        if self._op == "upsert":
            rows.append(dict(self._payload))
            return MagicMock(data=[dict(self._payload)])

        return MagicMock(data=[])


@pytest.fixture(autouse=True)
def _reset_caches(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-hmac-secret-key-for-unit-tests")
    seen_nonces = set()

    def _local_acquire_nonce(request_id: str, tenant_id: str, service_name: str = "inbox") -> bool:
        key = (service_name, tenant_id, request_id)
        if key in seen_nonces:
            return False
        seen_nonces.add(key)
        return True

    monkeypatch.setattr(replay_guard, "acquire_nonce", _local_acquire_nonce)
    yield


def test_1_ssot_pricing_reconciled_across_services():
    assert PLAN_PRICING is PLAN_PRICING_LOWER
    assert TIER_MONTHLY_PRICING is CANONICAL_TIER_MONTHLY_PRICING_IDR

    assert TIER_MONTHLY_PRICING["CHECKOUT_LITE"] == 0
    assert TIER_MONTHLY_PRICING["FREE_FOREVER"] == 0
    assert TIER_MONTHLY_PRICING["STARTER"] == 99000
    assert TIER_MONTHLY_PRICING["SOLO"] == 99000
    assert TIER_MONTHLY_PRICING["PRO_SCALE"] == 299000
    assert TIER_MONTHLY_PRICING["ADS_PERFORMANCE"] == 299000
    assert TIER_MONTHLY_PRICING["TEAM_SCALE"] == 499000

    # Proration checks against reconciled SSOT
    assert billing_service.calculate_proration("CHECKOUT_LITE", "STARTER", 15) == (0, 99000, 49500)
    assert billing_service.calculate_proration("STARTER", "PRO_SCALE", 15) == (99000, 299000, 100000)
    assert billing_service.calculate_proration("PRO_SCALE", "TEAM_SCALE", 15) == (299000, 499000, 100000)


def test_2_prorate_upgrade_preview_is_strictly_readonly_no_payment_intents():
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    renewal_dt = (datetime.now(timezone.utc) + timedelta(days=15)).isoformat()
    db = _DurableInMemorySupabaseStub([
        {
            "id": tenant_uuid,
            "slug": "toko-readonly",
            "tier": "STARTER",
            "subscription_ends_at": renewal_dt,
            "metadata": {},
        }
    ])

    body = {
        "tenant_id": tenant_uuid,
        "new_tier": "PRO_SCALE",
        "days_remaining": 1,
        "current_tier": "TEAM_SCALE",
    }
    raw_body = json.dumps(body)
    headers = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")

    before_invoices = len(billing_service._invoices)
    with patch("app.services.billing_service.get_supabase", return_value=db):
        resp = client.post("/api/v1/billing/prorate-upgrade", content=raw_body, headers=headers)

    assert resp.status_code == 200
    data = resp.json()
    assert data["current_tier"] == "STARTER"
    assert data["days_remaining"] >= 14
    assert data["status"] == "preview"
    assert data["invoice_type"] == "UPGRADE_PRORATION_PREVIEW"
    assert data["invoice_id"] == ""
    assert len(db.payment_intents) == 0
    assert len(billing_service._invoices) == before_invoices


def test_3_proration_fail_closed_on_db_unavailable_and_tenant_not_found():
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    body = {"tenant_id": tenant_uuid, "new_tier": "PRO_SCALE"}
    raw_body = json.dumps(body)

    # DB unavailable -> 503 BILLING_DB_UNAVAILABLE
    h1 = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.billing_service.get_supabase", return_value=None):
        r503 = client.post("/api/v1/billing/prorate-upgrade", content=raw_body, headers=h1)
    assert r503.status_code == 503
    assert r503.json()["detail"]["error"] == "BILLING_DB_UNAVAILABLE"

    # Tenant missing -> 404 TENANT_NOT_FOUND
    empty_db = _DurableInMemorySupabaseStub([])
    h2 = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.billing_service.get_supabase", return_value=empty_db):
        r404 = client.post("/api/v1/billing/prorate-upgrade", content=raw_body, headers=h2)
    assert r404.status_code == 404
    assert r404.json()["detail"]["error"] == "TENANT_NOT_FOUND"


def test_4_topup_uuid_and_slug_boundary_enforcement(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-resmi", "name": "Toko Resmi", "metadata": {}}
    ])

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock(
        return_value={"id": "xnd_topup_ok", "invoice_url": "https://checkout.xendit.co/web/xnd_topup_ok"}
    )

    # Mismatched tenant_slug for verified UUID -> 403 TENANT_BOUNDARY_MISMATCH
    bad_body = {"tenant_id": tenant_uuid, "tenant_slug": "toko-lain", "package_id": "topup_100"}
    bad_raw = json.dumps(bad_body)
    h_bad = create_inter_service_signed_headers(tenant_uuid, body=bad_raw, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        r_bad = client.post("/api/v1/billing/topup-session", content=bad_raw, headers=h_bad)
    assert r_bad.status_code == 403
    assert r_bad.json()["detail"]["error"] == "TENANT_BOUNDARY_MISMATCH"
    mock_xendit.create_invoice.assert_not_called()

    # Matching UUID + slug -> 200 OK
    ok_body = {"tenant_id": tenant_uuid, "tenant_slug": "toko-resmi", "package_id": "topup_100"}
    ok_raw = json.dumps(ok_body)
    h_ok = create_inter_service_signed_headers(tenant_uuid, body=ok_raw, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        r_ok = client.post("/api/v1/billing/topup-session", content=ok_raw, headers=h_ok)
    assert r_ok.status_code == 200
    assert r_ok.json()["tenant_id"] == tenant_uuid
    assert r_ok.json()["tenant_slug"] == "toko-resmi"
    assert r_ok.json()["amount"] == TOPUP_PACKAGE_CATALOG_SSOT["topup_100"]["amount"]


def test_5_topup_durable_idempotency_across_instances_and_restart(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    tenant_uuid = str(uuid.uuid4())
    durable_db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-durable", "name": "Toko Durable", "metadata": {}}
    ])

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock(
        return_value={"id": "xnd_durable_1", "invoice_url": "https://checkout.xendit.co/web/xnd_durable_1"}
    )

    body = {"tenant_id": tenant_uuid, "package_id": "topup_250"}
    raw_body = json.dumps(body)
    idemp_key = "durable-key-2026"

    # Instance A (before restart)
    client_a = _build_test_app()
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=durable_db):
        h1 = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
        h1["Idempotency-Key"] = idemp_key
        r1 = client_a.post("/api/v1/billing/topup-session", content=raw_body, headers=h1)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["idempotent"] is False

    # Instance B (simulated new process / post-restart sharing only durable DB)
    client_b = _build_test_app()
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=durable_db):
        h2 = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
        h2["Idempotency-Key"] = idemp_key
        r2 = client_b.post("/api/v1/billing/topup-session", content=raw_body, headers=h2)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["idempotent"] is True
        assert d2["external_id"] == d1["external_id"]
        assert d2["invoice_id"] == d1["invoice_id"]
        mock_xendit.create_invoice.assert_awaited_once()


@pytest.mark.asyncio
async def test_6_stage3_hold_blocks_all_billing_mutations(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "true")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())

    # 1. /api/v1/billing/topup-session blocked 403
    topup_body = {"tenant_id": tenant_uuid, "package_id": "topup_100"}
    topup_raw = json.dumps(topup_body)
    h_topup = create_inter_service_signed_headers(tenant_uuid, body=topup_raw, request_id=f"req-{uuid.uuid4().hex}")
    r_topup = client.post("/api/v1/billing/topup-session", content=topup_raw, headers=h_topup)
    assert r_topup.status_code == 403
    assert r_topup.json()["detail"]["error"] == "BILLING_STAGE3_HOLD"

    # 2. /api/v1/billing/invoices/{id}/pay blocked 403
    pay_body = {"payment_ref": "REF1"}
    pay_raw = json.dumps(pay_body)
    h_pay = create_inter_service_signed_headers(tenant_uuid, body=pay_raw, request_id=f"req-{uuid.uuid4().hex}")
    r_pay = client.post("/api/v1/billing/invoices/INV-1/pay", content=pay_raw, headers=h_pay)
    assert r_pay.status_code == 403
    assert r_pay.json()["detail"]["error"] == "BILLING_STAGE3_HOLD"

    # 3. /api/v1/shop/subscriptions/create blocked 403
    sub_body = {"tenant_id": tenant_uuid, "tenant_slug": "toko-hold", "plan_tier": "STARTER"}
    sub_raw = json.dumps(sub_body)
    h_sub = create_inter_service_signed_headers(tenant_uuid, body=sub_raw, request_id=f"req-{uuid.uuid4().hex}")
    r_sub = client.post("/api/v1/shop/subscriptions/create", content=sub_raw, headers=h_sub)
    assert r_sub.status_code == 403
    assert r_sub.json()["detail"]["error"] == "BILLING_STAGE3_HOLD"

    # 4. billing_service checkout intent creation (read_only_preview=False) blocked
    with pytest.raises(BillingStage3HoldError):
        await billing_service.calculate_upgrade_proration(
            tenant_id_or_slug=tenant_uuid,
            new_tier="PRO_SCALE",
            override_days_remaining=15,
            override_current_tier="STARTER",
            read_only_preview=False,
        )


def test_7_subscription_guard_fail_closed_and_no_hardcoded_entitlements():
    with patch("app.services.whatsapp_service.get_supabase", return_value=None):
        state = get_tenant_subscription_state("any-tenant")
        assert state["is_suspended"] is True
        assert state["subscription_status"] == "suspended"

    mock_db = MagicMock()
    mock_db.execute.return_value.mappings.return_value.first.return_value = None
    ent = get_tenant_entitlement(mock_db, "onlineboost")
    assert ent["plan_id"] == "starter"
    assert ent["max_seats"] == 1
    assert can_use(mock_db, "onlineboost", "AI_CLOSING") is False
    assert get_limit(mock_db, "onlineboost", "SEATS") == 1

    with patch("app.routes.entitlement_routes._SessionFactory", None), \
         patch("app.services.whatsapp_service.get_supabase", return_value=None):
        resp = get_entitlements_endpoint("onlineboost")
        assert resp["plan_id"] == "starter"
        assert resp["max_seats"] == 1
