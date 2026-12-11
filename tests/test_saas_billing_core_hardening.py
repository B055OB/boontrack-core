"""tests/test_saas_billing_core_hardening.py

Unit tests verifying SaaS Billing & Subscription Core Hardening:
1. /api/v1/billing/invoices/{invoice_id}/pay locked (HMAC + 403 Stage 3 Hold / 410 Retired).
2. Mandatory inter_service_auth (HMAC-SHA256) on subscriptions/create, billing/topup-session,
   and GET/POST billing/prorate-upgrade.
3. Anti client override (topup price/sessions, subscription upgrade amount, prorate-upgrade
   days_remaining/current_tier, and no premature merchants upsert).
4. Unified SSOT pricing between subscription_service.PLAN_PRICING and billing_service.TIER_MONTHLY_PRICING.
5. Idempotency-Key support on billing/topup-session and subscriptions/create (no duplicate invoices).
6. Fail-closed subscription_guard.get_tenant_subscription_state on DB unavailable / exception.
7. Zero hardcoded slug privileges in entitlement_routes.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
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
from app.routes.billing_routes import _TOPUP_IDEMPOTENCY_CACHE, billing_router
from app.routes.entitlement_routes import (
    can_use,
    get_entitlements_endpoint,
    get_limit,
    get_tenant_entitlement,
)
from app.routes.shop_subscription_routes import shop_subscription_fastapi_router
from app.services.billing_service import TIER_MONTHLY_PRICING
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
    _TOPUP_IDEMPOTENCY_CACHE.clear()
    yield
    _TOPUP_IDEMPOTENCY_CACHE.clear()


def test_ssot_pricing_unified_across_services():
    assert PLAN_PRICING is PLAN_PRICING_LOWER
    assert TIER_MONTHLY_PRICING is CANONICAL_TIER_MONTHLY_PRICING_IDR
    for tier_key, price in CANONICAL_TIER_MONTHLY_PRICING_IDR.items():
        assert PLAN_PRICING[tier_key.lower()] == price


def test_pay_invoice_endpoint_locked_hmac_and_stage3_hold(monkeypatch):
    client = _build_test_app()

    # Unsigned request must fail with 401
    resp_unauth = client.post("/api/v1/billing/invoices/INV-TEST-001/pay", json={"payment_ref": "REF1"})
    assert resp_unauth.status_code == 401

    # Signed request under default Stage 3 Hold must fail-closed with 403 BILLING_STAGE3_HOLD
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "true")
    body = {"payment_ref": "REF1"}
    headers = create_inter_service_signed_headers("tenant-a", body=body, request_id=f"req-{uuid.uuid4().hex}")
    resp_hold = client.post("/api/v1/billing/invoices/INV-TEST-001/pay", json=body, headers=headers)
    assert resp_hold.status_code == 403
    assert resp_hold.json()["detail"]["error"] == "BILLING_STAGE3_HOLD"

    # Signed request when Stage 3 Hold is lifted must return 410 Retired
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    headers2 = create_inter_service_signed_headers("tenant-a", body=body, request_id=f"req-{uuid.uuid4().hex}")
    resp_retired = client.post("/api/v1/billing/invoices/INV-TEST-001/pay", json=body, headers=headers2)
    assert resp_retired.status_code == 410
    assert resp_retired.json()["detail"]["error"] == "SAAS_BILLING_LEGACY_WEBHOOK_RETIRED"


def test_mandatory_hmac_on_subscription_topup_and_prorate():
    client = _build_test_app()

    assert client.post(
        "/api/v1/shop/subscriptions/create",
        json={"tenant_slug": "tokoa", "plan_tier": "starter"},
    ).status_code == 401

    assert client.post(
        "/api/v1/billing/topup-session",
        json={"tenant_slug": "tokoa", "package_id": "topup_100"},
    ).status_code == 401

    assert client.post(
        "/api/v1/billing/prorate-upgrade",
        json={"tenant_id": "tokoa", "new_tier": "PRO_SCALE"},
    ).status_code == 401

    assert client.get(
        "/api/v1/billing/prorate-upgrade?tenant_id=tokoa&new_tier=PRO_SCALE",
    ).status_code == 401


def test_prorate_upgrade_ignores_client_overrides_and_enforces_tenant_boundary():
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    renewal_dt = (datetime.now(timezone.utc) + timedelta(days=15)).isoformat()

    mock_sb = MagicMock()
    mock_sb.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(
        data={
            "id": tenant_uuid,
            "slug": "toko-ssot",
            "tier": "STARTER",
            "subscription_ends_at": renewal_dt,
            "metadata": {},
        }
    )

    # Cross-tenant attempt must be rejected with 403
    bad_body = {"tenant_id": tenant_uuid, "new_tier": "PRO_SCALE"}
    bad_raw = json.dumps(bad_body)
    bad_headers = create_inter_service_signed_headers("other-tenant", body=bad_raw, request_id=f"req-{uuid.uuid4().hex}")
    assert client.post("/api/v1/billing/prorate-upgrade", content=bad_raw, headers=bad_headers).status_code == 403

    # Valid signed request with malicious client overrides (days_remaining=1, current_tier=ENTERPRISE)
    body = {
        "tenant_id": tenant_uuid,
        "new_tier": "PRO_SCALE",
        "days_remaining": 1,
        "current_tier": "ENTERPRISE",
    }
    raw_body = json.dumps(body)
    headers = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.billing_service.get_supabase", return_value=mock_sb):
        resp = client.post("/api/v1/billing/prorate-upgrade", content=raw_body, headers=headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["current_tier"] == "STARTER"
    assert data["days_remaining"] >= 14
    assert data["prorated_amount"] > 0


def test_topup_session_ignores_client_price_sessions_and_supports_idempotency(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock(
        return_value={"id": "xnd_topup_1", "invoice_url": "https://checkout.xendit.co/web/xnd_topup_1"}
    )

    body = {
        "tenant_slug": "toko-topup",
        "package_id": "topup_100",
        "price": 1,
        "sessions": 999999,
    }
    raw_body = json.dumps(body)
    idemp_key = "idem-topup-001"

    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=None):
        h1 = create_inter_service_signed_headers("toko-topup", body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
        h1["Idempotency-Key"] = idemp_key
        r1 = client.post("/api/v1/billing/topup-session", content=raw_body, headers=h1)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["sessions"] == TOPUP_PACKAGE_CATALOG_SSOT["topup_100"]["sessions"]
        assert d1["amount"] == TOPUP_PACKAGE_CATALOG_SSOT["topup_100"]["amount"]

        # Retry with same Idempotency-Key must not call Xendit again
        h2 = create_inter_service_signed_headers("toko-topup", body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
        h2["Idempotency-Key"] = idemp_key
        r2 = client.post("/api/v1/billing/topup-session", content=raw_body, headers=h2)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["external_id"] == d1["external_id"]
        assert d2.get("idempotent") is True
        mock_xendit.create_invoice.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_subscription_invoice_ignores_client_amount_on_upgrade():
    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"id": "xnd_upg_1", "invoice_url": "https://checkout.xendit.co/web/xnd_upg_1"}

    proration = ProrationResult({
        "current_tier": "STARTER",
        "target_tier": "PRO_SCALE",
        "days_remaining": 15,
        "credit_amount": 99500,
        "new_tier_cost": 149500,
        "final_upgrade_amount": 50000,
        "new_valid_until": "2026-10-04T12:00:00+00:00",
    })

    with patch("httpx.AsyncClient.post", return_value=mock_resp), \
         patch("app.services.subscription_service.get_supabase", return_value=None):
        res = await create_subscription_invoice(
            tenant_slug="toko-upg",
            plan_tier="PRO_SCALE",
            amount=1,  # malicious client override
            is_upgrade=True,
            proration_data=proration,
        )
        assert res["amount"] == 50000


def test_subscription_guard_fail_closed_on_db_unavailable_or_error():
    with patch("app.services.whatsapp_service.get_supabase", return_value=None):
        state = get_tenant_subscription_state("any-tenant")
        assert state["is_suspended"] is True
        assert state["subscription_status"] == "suspended"

    bad_sb = MagicMock()
    bad_sb.from_.side_effect = RuntimeError("DB connection refused")
    with patch("app.services.whatsapp_service.get_supabase", return_value=bad_sb):
        state_err = get_tenant_subscription_state("any-tenant")
        assert state_err["is_suspended"] is True
        assert state_err["subscription_status"] == "suspended"


def test_entitlement_routes_no_hardcoded_slug_privileges():
    # Without DB row, even formerly hardcoded slugs ('onlineboost', 'pro_scale') must default to starter
    mock_db = MagicMock()
    mock_db.execute.return_value.mappings.return_value.first.return_value = None

    ent = get_tenant_entitlement(mock_db, "onlineboost")
    assert ent["plan_id"] == "starter"
    assert ent["max_seats"] == 1
    assert ent["ai_closing_enabled"] is False
    assert can_use(mock_db, "onlineboost", "AI_CLOSING") is False
    assert can_use(mock_db, "onlineboost", "OMNICHANNEL") is False
    assert get_limit(mock_db, "onlineboost", "SEATS") == 1

    with patch("app.routes.entitlement_routes._SessionFactory", None), \
         patch("app.services.whatsapp_service.get_supabase", return_value=None):
        resp = get_entitlements_endpoint("onlineboost")
        assert resp["plan_id"] == "starter"
        assert resp["max_seats"] == 1
        assert resp["ai_closing_enabled"] is False
