"""tests/test_wave1_saas_billing_direct_qris.py

Wave 1 Tests:
1. POST /api/v1/shop/subscriptions/create generates Direct Dynamic QRIS (POST /qr_codes,
   api-version: 2022-07-31, type: DYNAMIC) and returns qr_string, qr_id, reference_id,
   expires_at alongside fallback invoice_url.
2. Bidirectional resilience: fallback /v2/invoices failure does not fail primary QRIS;
   primary /qr_codes failure falls back cleanly to /v2/invoices.
3. POST /api/v1/payments/xendit/callback handles event="qr.payment" with data.status="SUCCEEDED"
   for SUB-... (and DB-registered saas_billing_invoices reference_id), activating the package
   and recording affiliate commission idempotently (never 404 Order not found).
4. Storefront/OnlineBoost (non-SUB-...) orders remain 100% unaffected.
"""

from __future__ import annotations

import json
import uuid
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.security.inter_service_auth import (
    create_inter_service_signed_headers,
    replay_guard,
)
from app.routes.shop_subscription_routes import shop_subscription_fastapi_router
from app.routes.xendit import xendit_router
from tests.test_saas_billing_core_gate2 import (
    FakeSupabaseDB,
    TENANT_UUID,
    _seed_tenant,
)


def _seed_verified_affiliate(db: FakeSupabaseDB, aff_id: str = "aff-wave1-001", ref_code: str = "WAVE1REF"):
    db.tables["affiliates"].append({
        "id": aff_id,
        "auth_user_id": "auth-uid-wave1",
        "identity_class": "CLASS_1_EXACT_LINKED_HEALTHY",
        "is_linked": True,
        "is_bank_verified": True,
        "screening_status": "APPROVED",
        "status": "ACTIVE",
        "referral_code": ref_code,
        "commission_rate": 20.0,
    })
    return aff_id, ref_code


def test_wave1_subscription_create_returns_direct_dynamic_qris_and_fallback_invoice(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")
    monkeypatch.setenv("APP_DOMAIN", "https://api.boontrack.com")

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)

    qris_calls = []
    inv_calls = []

    async def fake_qris_post(url, headers, payload):
        qris_calls.append((url, headers, payload))
        return 200, {
            "id": "qr_wave1_001",
            "reference_id": payload["reference_id"],
            "external_id": payload["external_id"],
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": payload["amount"],
            "qr_string": "00020101021226650013ID.CO.XENDIT.WWW01189360089800000000010215WAVE1QRIS001",
            "expires_at": "2026-12-16T00:00:00Z",
            "status": "ACTIVE",
        }

    async def fake_inv_post(url, headers, payload):
        inv_calls.append((url, headers, payload))
        return 200, {
            "id": "xnd_inv_wave1_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/wave1fallback001",
        }

    body_dict = {
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "idempotency_key": f"idem-wave1-{uuid.uuid4().hex[:8]}",
    }
    raw_body = json.dumps(body_dict, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_qris_http_post", side_effect=fake_qris_post), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=fake_inv_post):
        h1 = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-wave1-create-1",
        )
        r1 = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=h1)
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["success"] is True
        assert d1["qr_string"] == "00020101021226650013ID.CO.XENDIT.WWW01189360089800000000010215WAVE1QRIS001"
        assert d1["qr_id"] == "qr_wave1_001"
        assert d1["reference_id"] == d1["external_id"]
        assert d1["reference_id"].startswith("SUB-")
        assert d1["expires_at"] == "2026-12-16T00:00:00Z"
        assert d1["invoice_url"] == "https://checkout.xendit.co/web/wave1fallback001"

        # Verify OnlineBoost /qr_codes header & payload contract
        assert len(qris_calls) == 1
        q_url, q_hdr, q_pay = qris_calls[0]
        assert q_url.endswith("/qr_codes")
        assert q_hdr["api-version"] == "2022-07-31"
        assert q_pay["type"] == "DYNAMIC"
        assert q_pay["currency"] == "IDR"
        assert q_pay["amount"] == 99000
        assert q_pay["reference_id"] == d1["reference_id"]
        assert len(inv_calls) == 1

        # Idempotent replay preserves qr_id, qr_string, reference_id, expires_at, invoice_url
        h2 = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-wave1-create-2",
        )
        r2 = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=h2)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["idempotent_replay"] is True
        assert d2["qr_id"] == "qr_wave1_001"
        assert d2["qr_string"] == d1["qr_string"]
        assert d2["reference_id"] == d1["reference_id"]
        assert d2["expires_at"] == "2026-12-16T00:00:00Z"
        assert d2["invoice_url"] == d1["invoice_url"]
        assert len(qris_calls) == 1
        assert len(inv_calls) == 1


def test_wave1_qris_and_invoice_fallback_resilience(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)

    # Case A: Invoice fallback fails (502), primary Dynamic QRIS still succeeds!
    async def ok_qris(url, headers, payload):
        return 201, {
            "id": "qr_only_001",
            "reference_id": payload["reference_id"],
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": payload["amount"],
            "qr_string": "000201010212QRONLY001",
            "expires_at": "2026-12-16T01:00:00Z",
        }

    async def failing_inv(url, headers, payload):
        raise TimeoutError("Invoice API timeout")

    body_a = json.dumps({
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "idempotency_key": f"idem-qr-only-{uuid.uuid4().hex[:6]}",
    }, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_qris_http_post", side_effect=ok_qris), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=failing_inv):
        ha = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=body_a,
            request_id="req-wave1-qronly",
        )
        ra = client.post("/api/v1/shop/subscriptions/create", content=body_a, headers=ha)
        assert ra.status_code == 200
        da = ra.json()
        assert da["success"] is True
        assert da["qr_string"] == "000201010212QRONLY001"
        assert da["qr_id"] == "qr_only_001"
        assert da["reference_id"].startswith("SUB-")
        assert da["expires_at"] == "2026-12-16T01:00:00Z"
        assert da["invoice_url"] is None

    # Case B: QRIS fails, fallback /v2/invoices succeeds!
    async def failing_qris(url, headers, payload):
        return 503, {"error_code": "SERVICE_UNAVAILABLE", "message": "QRIS down"}

    async def ok_inv(url, headers, payload):
        return 200, {
            "id": "xnd_inv_fallback_only",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/invonly002",
        }

    body_b = json.dumps({
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "idempotency_key": f"idem-inv-only-{uuid.uuid4().hex[:6]}",
    }, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_qris_http_post", side_effect=failing_qris), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=ok_inv):
        hb = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=body_b,
            request_id="req-wave1-invonly",
        )
        rb = client.post("/api/v1/shop/subscriptions/create", content=body_b, headers=hb)
        assert rb.status_code == 200
        db_res = rb.json()
        assert db_res["success"] is True
        assert db_res["invoice_url"] == "https://checkout.xendit.co/web/invonly002"


def test_wave1_xendit_callback_qr_payment_succeeded_activates_saas_idempotently(monkeypatch):
    secret = "xendit-wave1-callback-token"
    monkeypatch.setenv("XENDIT_CALLBACK_TOKEN", secret)
    monkeypatch.setenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN", secret)
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")

    app = FastAPI()
    app.include_router(xendit_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)
    aff_id, ref_code = _seed_verified_affiliate(db)

    sub_ref = "SUB-shabu-ajhi-STARTER-1-1765400000000-wave1qr"
    db.tables["saas_billing_invoices"].append({
        "invoice_id": sub_ref,
        "xendit_invoice_id": "qr_wave1_live_001",
        "xendit_external_id": sub_ref,
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "purchase_type": "TIER",
        "target_sku": "STARTER",
        "duration_months": 1,
        "gross_amount": 99000,
        "ssot_amount_idr": 99000,
        "proration_credit_idr": 0,
        "unique_code": 0,
        "invoice_amount": 99000,
        "payable_amount_idr": 99000,
        "currency": "IDR",
        "status": "PENDING",
        "affiliate_id": aff_id,
        "referral_code": ref_code,
        "commission_eligible": True,
    })

    qr_webhook_payload = {
        "event": "qr.payment",
        "created": "2026-12-15T16:30:00.000Z",
        "business_id": "xnd_biz_prod_01",
        "data": {
            "id": "qrpy_wave1_001",
            "qr_id": "qr_wave1_live_001",
            "reference_id": sub_ref,
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": 99000,
            "status": "SUCCEEDED",
            "metadata": {},
        },
    }

    with patch("app.services.saas_billing_service._default_supabase_getter", return_value=db):
        # 1. Invalid token rejected 401
        r_bad = client.post(
            "/api/v1/payments/xendit/callback",
            json=qr_webhook_payload,
            headers={"x-callback-token": "wrong-token"},
        )
        assert r_bad.status_code == 401

        # 2. Valid token settles & activates package + affiliate commission (never 404 Order not found)
        r_ok = client.post(
            "/api/v1/payments/xendit/callback",
            json=qr_webhook_payload,
            headers={"x-callback-token": secret},
        )
        assert r_ok.status_code == 200
        d_ok = r_ok.json()
        assert d_ok["success"] is True
        assert d_ok["outcome"] == "SETTLED_AND_ACTIVATED"
        assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
        assert db.activation_count == 1
        assert len(db.rpc_calls) == 1
        assert db.rpc_calls[0][1]["p_paid_amount"] == 99000
        assert db.rpc_calls[0][1]["p_event_status"] == "SUCCEEDED"

        # 3. Duplicate qr.payment webhook is idempotent (does NOT activate twice)
        r_dup = client.post(
            "/api/v1/payments/xendit/callback",
            json=qr_webhook_payload,
            headers={"x-callback-token": secret},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["is_duplicate"] is True
        assert db.activation_count == 1

        # 4. Different qr.payment event id for same SUB-... is also idempotent
        qr_webhook_dup2 = {
            **qr_webhook_payload,
            "data": {**qr_webhook_payload["data"], "id": "qrpy_wave1_002"},
        }
        r_dup2 = client.post(
            "/api/v1/payments/xendit/callback",
            json=qr_webhook_dup2,
            headers={"x-callback-token": secret},
        )
        assert r_dup2.status_code == 200
        assert r_dup2.json()["outcome"] == "DUPLICATE_SETTLEMENT_IGNORED"
        assert db.activation_count == 1


def test_wave1_non_sub_db_saas_reference_routed_and_storefront_order_untouched(monkeypatch):
    secret = "xendit-wave1-callback-token"
    monkeypatch.setenv("XENDIT_CALLBACK_TOKEN", secret)
    monkeypatch.setenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN", secret)
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")

    app = FastAPI()
    app.include_router(xendit_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)

    custom_ref = "CUSTOM-BILLING-REF-001"
    db.tables["saas_billing_invoices"].append({
        "invoice_id": custom_ref,
        "xendit_invoice_id": "qr_custom_001",
        "xendit_external_id": custom_ref,
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "purchase_type": "TIER",
        "target_sku": "STARTER",
        "duration_months": 1,
        "gross_amount": 99000,
        "ssot_amount_idr": 99000,
        "proration_credit_idr": 0,
        "unique_code": 0,
        "invoice_amount": 99000,
        "payable_amount_idr": 99000,
        "currency": "IDR",
        "status": "PENDING",
    })

    # Non-SUB reference recorded in saas_billing_invoices settles cleanly (not 404 Order not found)
    custom_qr_payload = {
        "event": "qr.payment",
        "data": {
            "id": "qrpy_custom_001",
            "qr_id": "qr_custom_001",
            "reference_id": custom_ref,
            "currency": "IDR",
            "amount": 99000,
            "status": "SUCCEEDED",
        },
    }

    with patch("app.services.saas_billing_service._default_supabase_getter", return_value=db):
        r_custom = client.post(
            "/api/v1/payments/xendit/callback",
            json=custom_qr_payload,
            headers={"x-callback-token": secret},
        )
        assert r_custom.status_code == 200
        assert r_custom.json()["outcome"] == "SETTLED_AND_ACTIVATED"

    # Storefront/OnlineBoost order (non-SUB-... and not in saas_billing_invoices) uses normal order lookup
    storefront_payload = {
        "event": "qr.payment",
        "data": {
            "id": "qrpy_storefront_001",
            "reference_id": "ORD-STOREFRONT-999",
            "currency": "IDR",
            "amount": 249000,
            "status": "SUCCEEDED",
        },
    }
    with patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.routes.xendit._lookup_persisted_order_sync", return_value=None) as mock_order_lookup:
        r_store = client.post(
            "/api/v1/payments/xendit/callback",
            json=storefront_payload,
            headers={"x-callback-token": secret},
        )
        mock_order_lookup.assert_called_once_with("ORD-STOREFRONT-999")
        assert r_store.status_code == 404
        assert "not found" in str(r_store.json().get("detail", "")).lower()
