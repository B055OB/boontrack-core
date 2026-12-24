"""tests/test_wave1_saas_billing_direct_qris.py

Wave 1 SaaS Billing Tests:
1. Single-instrument Xendit Invoice ONLY (POST /v2/invoices 1x with invoice_duration >= 86400,
   no payment_methods/available_qr_codes restriction, POST /qr_codes 0x), returning
   provider_invoice_id, invoice_url, payment_url, expires_at, and payable_amount_idr.
2. Fail-safe invoice_duration lower bound (>= 86400s) and single-invoice recover-pending.
3. Preview upgrade vs actual invoice 100% parity (FREE->STARTER, CHECKOUT_LITE->PRO_SCALE,
   active prorata upgrades, renewal, annual) with 0 DB writes and 0 Xendit calls on preview.
4. Parked AI quota top-up fail-closed (410 AI_QUOTA_TOPUP_DISABLED_WAVE1, 0 DB/Xendit) +
   SAAS_BILLING_STAGE3_HOLD (403) + webhook TOPUP-/TOPUP_ blocked (403).
5. Existing Xendit webhook settlement idempotency & storefront order isolation.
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
    """Single-instrument Wave 1 policy: POST /v2/invoices 1x (>= 86400s), POST /qr_codes 0x."""
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")
    monkeypatch.setenv("APP_DOMAIN", "https://api.boontrack.com")
    monkeypatch.delenv("SAAS_BILLING_INVOICE_DURATION_SECONDS", raising=False)

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)

    qris_calls = []
    inv_calls = []

    async def fake_qris_post(url, headers, payload):
        qris_calls.append((url, headers, payload))
        raise AssertionError("POST /qr_codes must NEVER be called under Wave 1 single-instrument policy")

    from datetime import datetime, timedelta, timezone
    valid_expiry = (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat()

    async def fake_inv_post(url, headers, payload):
        inv_calls.append((url, headers, payload))
        return 200, {
            "id": "xnd_inv_wave1_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/wave1001",
            "expiry_date": valid_expiry,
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
        assert d1["provider_invoice_id"] == "xnd_inv_wave1_001"
        assert d1["external_id"].startswith("SUB-")
        assert d1["invoice_url"] == "https://checkout.xendit.co/web/wave1001"
        assert d1["payment_url"] == "https://checkout.xendit.co/web/wave1001"
        assert d1["expires_at"] == valid_expiry
        assert d1["payable_amount_idr"] == 99000
        assert d1["payment_instrument"] == "XENDIT_INVOICE"
        assert d1["invoice_duration_seconds"] == 86400
        assert d1["qr_id"] is None
        assert d1["qr_string"] is None

        # Verify single-instrument /v2/invoices contract & zero /qr_codes calls
        assert len(qris_calls) == 0
        assert len(inv_calls) == 1
        i_url, _i_hdr, i_pay = inv_calls[0]
        assert i_url.endswith("/v2/invoices")
        assert i_pay["invoice_duration"] >= 86400
        assert i_pay["amount"] == 99000
        assert "payment_methods" not in i_pay
        assert "available_qr_codes" not in i_pay
        assert i_pay["external_id"] == d1["external_id"]

        # Idempotent replay preserves single-instrument contract with 0 extra provider calls
        h2 = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-wave1-create-2",
        )
        r2 = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=h2)
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["idempotent_replay"] is True
        assert d2["provider_invoice_id"] == "xnd_inv_wave1_001"
        assert d2["invoice_url"] == d1["invoice_url"]
        assert d2["payment_url"] == d1["payment_url"]
        assert d2["payment_instrument"] == "XENDIT_INVOICE"
        assert d2["expires_at"] == valid_expiry
        assert len(qris_calls) == 0
        assert len(inv_calls) == 1


def test_wave1_qris_and_invoice_fallback_resilience(monkeypatch):
    """Fail-safe invoice_duration floor (>= 86400s) + recover-pending single-invoice flow."""
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)

    seen_durations = []

    async def timeout_inv(url, headers, payload):
        seen_durations.append(payload["invoice_duration"])
        raise TimeoutError("Invoice API timeout")

    from datetime import datetime, timedelta, timezone
    valid_48h_expiry = (datetime.now(timezone.utc) + timedelta(hours=48)).isoformat()

    async def ok_inv(url, headers, payload):
        seen_durations.append(payload["invoice_duration"])
        return 200, {
            "id": "xnd_inv_dur_ok",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/durok001",
            "expiry_date": valid_48h_expiry,
        }

    # Case A: env < 86400 is clamped up to 86400; timeout yields PROVIDER_UNKNOWN (0 /qr_codes calls)
    monkeypatch.setenv("SAAS_BILLING_INVOICE_DURATION_SECONDS", "300")
    body_a = json.dumps({
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "idempotency_key": f"idem-timeout-{uuid.uuid4().hex[:6]}",
    }, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=timeout_inv), \
         patch("app.services.saas_billing_service._default_xendit_qris_http_post", side_effect=AssertionError("No /qr_codes")):
        ha = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=body_a,
            request_id="req-wave1-timeout",
        )
        ra = client.post("/api/v1/shop/subscriptions/create", content=body_a, headers=ha)
        assert ra.status_code == 502
        assert seen_durations[-1] == 86400
        stuck_invoice_id = ra.json()["detail"]["invoice_id"]
        stuck_ext_id = ra.json()["detail"]["external_id"]

    # Recover stuck invoice via single-invoice GET /v2/invoices?external_id=...
    async def fake_get(url, headers):
        assert "/v2/invoices?external_id=" in url
        return 200, [{
            "id": "xnd_inv_recovered_001",
            "external_id": stuck_ext_id,
            "status": "PENDING",
            "invoice_url": "https://checkout.xendit.co/web/recovered001",
        }]

    rec_body = json.dumps({"tenant_id": TENANT_UUID, "invoice_id": stuck_invoice_id}, separators=(",", ":")).encode("utf-8")
    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_http_get", side_effect=fake_get):
        h_rec = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=rec_body,
            request_id="req-wave1-recover",
        )
        r_rec = client.post("/api/v1/shop/subscriptions/recover-pending", content=rec_body, headers=h_rec)
        assert r_rec.status_code == 200
        assert r_rec.json()["invoice"]["xendit_invoice_id"] == "xnd_inv_recovered_001"
        assert r_rec.json()["invoice"]["invoice_url"] == "https://checkout.xendit.co/web/recovered001"
        assert r_rec.json()["invoice"]["status"] == "PENDING"

    # Case B: env > 86400 (172800 = 48h) is respected
    monkeypatch.setenv("SAAS_BILLING_INVOICE_DURATION_SECONDS", "172800")
    body_b = json.dumps({
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "idempotency_key": f"idem-48h-{uuid.uuid4().hex[:6]}",
    }, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=ok_inv), \
         patch("app.services.saas_billing_service._default_xendit_qris_http_post", side_effect=AssertionError("No /qr_codes")):
        hb = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=body_b,
            request_id="req-wave1-48h",
        )
        rb = client.post("/api/v1/shop/subscriptions/create", content=body_b, headers=hb)
        assert rb.status_code == 200
        assert seen_durations[-1] == 172800
        assert rb.json()["invoice_duration_seconds"] == 172800
        assert rb.json()["payment_url"] == "https://checkout.xendit.co/web/durok001"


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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "current_tier,current_status,days_ahead,target_tier,billing_cycle,expected_gross,expected_credit,expected_payable,expected_mode",
    [
        ("FREE", "active", None, "STARTER", None, 99000, 0, 99000, "FREE_TIER_CONVERSION"),
        ("CHECKOUT_LITE", "active", None, "PRO_SCALE", None, 299000, 0, 299000, "FREE_TIER_CONVERSION"),
        ("STARTER", "active", 15, "PRO_SCALE", None, 299000, 49500, 249500, "UPGRADE_PRORATION"),
        ("STARTER", "active", 10, "ENTERPRISE", None, 499000, 33000, 466000, "UPGRADE_PRORATION"),
        ("STARTER", "active", 15, "STARTER", None, 99000, 0, 99000, "SAME_TIER_RENEWAL"),
        ("CHECKOUT_LITE", "active", None, "PRO_SCALE", "annual", 2990000, 0, 2990000, "FREE_TIER_CONVERSION"),
    ],
)
async def test_wave1_preview_upgrade_matches_actual_invoice_exactly(
    monkeypatch,
    current_tier,
    current_status,
    days_ahead,
    target_tier,
    billing_cycle,
    expected_gross,
    expected_credit,
    expected_payable,
    expected_mode,
):
    from datetime import datetime, timedelta, timezone
    from app.routes.billing_routes import billing_router
    from app.services.saas_billing_service import create_saas_billing_invoice

    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")

    fixed_now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    ends_at = (fixed_now + timedelta(days=days_ahead)).isoformat() if days_ahead is not None else None

    db = FakeSupabaseDB()
    db.tables["tenants"].append({
        "id": TENANT_UUID,
        "slug": "shabu-ajhi",
        "name": "Shabu Ajhi",
        "tier": current_tier,
        "status": current_status,
        "subscription_tier": current_tier,
        "subscription_status": current_status,
        "subscription_ends_at": ends_at,
        "trial_ends_at": None,
        "metadata": {},
    })

    app = FastAPI()
    app.include_router(billing_router)
    client = TestClient(app)

    preview_body = {"tenant_id": TENANT_UUID, "new_tier": target_tier}
    if billing_cycle:
        preview_body["billing_cycle"] = billing_cycle
    raw_body = json.dumps(preview_body, separators=(",", ":")).encode("utf-8")
    headers = create_inter_service_signed_headers(
        authenticated_tenant_id=TENANT_UUID,
        body=raw_body,
        request_id=f"req-parity-{uuid.uuid4().hex[:8]}",
    )

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.billing_service.get_supabase", return_value=db), \
         patch("app.services.saas_billing_service.datetime", _FixedDatetime):
        r_prev = client.post("/api/v1/billing/prorate-upgrade", content=raw_body, headers=headers)

    assert r_prev.status_code == 200, r_prev.text
    prev = r_prev.json()
    assert prev["status"] == "preview"
    assert prev["invoice_id"] == ""
    assert prev["billing_mode"] == expected_mode
    assert prev["gross_amount"] == expected_gross
    assert prev["proration_credit_idr"] == expected_credit
    assert prev["payable_amount_idr"] == expected_payable
    assert prev["prorated_amount"] == expected_payable
    assert len(db.write_log) == 0, "Preview MUST NOT perform any DB writes"

    xendit_posts = []

    async def fake_inv_post(url, _hdr, payload):
        xendit_posts.append((url, payload))
        return 200, {
            "id": f"xnd_parity_{len(xendit_posts)}",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/parity001",
            "expiry_date": (fixed_now + timedelta(hours=24)).isoformat(),
        }

    actual = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier=target_tier,
        billing_cycle=billing_cycle,
        idempotency_key=f"idem-parity-{uuid.uuid4().hex[:8]}",
        xendit_api_key="xnd_dev_test_key",
        now=fixed_now,
        supabase=db,
        http_post=fake_inv_post,
    )
    assert actual["success"] is True
    assert len(xendit_posts) == 1
    assert xendit_posts[0][0].endswith("/v2/invoices")
    assert prev["ssot_amount_idr"] == actual["ssot_amount_idr"]
    assert prev["gross_amount"] == actual["gross_amount"]
    assert prev["proration_credit_idr"] == actual["proration_credit_idr"]
    assert prev["invoice_amount"] == actual["invoice_amount"]
    assert prev["payable_amount_idr"] == actual["payable_amount_idr"]
    assert xendit_posts[0][1]["amount"] == prev["payable_amount_idr"]


def test_wave1_topup_parked_fail_closed_and_webhook_blocked(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from app.routes.billing_routes import billing_router

    secret = "xendit-wave1-callback-token"
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("XENDIT_CALLBACK_TOKEN", secret)

    app = FastAPI()
    app.include_router(billing_router)
    app.include_router(xendit_router)
    client = TestClient(app)

    raw_body = json.dumps({"tenant_id": TENANT_UUID, "package_id": "topup_100"}).encode("utf-8")
    mock_sb = MagicMock()
    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()

    # 1. Hard gate returns 410 AI_QUOTA_TOPUP_DISABLED_WAVE1 BOTH when hold=true AND hold=false (0 DB, 0 Xendit)
    for hold_val in (None, "true", "false"):
        if hold_val is None:
            monkeypatch.delenv("SAAS_BILLING_STAGE3_HOLD", raising=False)
        else:
            monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", hold_val)
        with patch.object(replay_guard, "acquire_nonce", return_value=True), \
             patch("app.services.whatsapp_service.get_supabase", return_value=mock_sb), \
             patch("app.services.xendit_service.xendit_service", mock_xendit):
            h_req = create_inter_service_signed_headers(
                TENANT_UUID,
                body=raw_body,
                request_id=f"req-topup-gate-{hold_val or 'unset'}",
            )
            r_gate = client.post("/api/v1/billing/topup-session", content=raw_body, headers=h_req)
        assert r_gate.status_code == 410
        assert r_gate.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
        assert not mock_sb.table.called
        assert mock_xendit.create_invoice.await_count == 0

    # 2. Webhook TOPUP- and TOPUP_ remain strictly blocked 403 even when SAAS_BILLING_STAGE3_HOLD=false
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    for prefix in ("TOPUP-shop-100-abc", "TOPUP_shop_100_abc"):
        r_wh = client.post(
            "/api/v1/payments/xendit/callback",
            json={"external_id": prefix, "status": "PAID", "paid_amount": 49000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_wh.status_code == 403
        wh_json = r_wh.json()
        err_val = wh_json.get("error_code") or (wh_json.get("detail") if isinstance(wh_json.get("detail"), str) else (wh_json.get("detail") or {}).get("error_code"))
        assert "SAAS_BILLING_WEBHOOK_STAGE3_HOLD" in str(err_val)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        None,
        "http://checkout.xendit.co/web/insecure",
        "not-a-url",
        "https:///nohost",
        "javascript:alert(1)",
    ],
)
async def test_wave1_adapter_rejects_invalid_invoice_urls_fail_closed(monkeypatch, bad_url):
    from datetime import datetime, timedelta, timezone
    from app.services.saas_billing_service import create_saas_billing_invoice

    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)
    fixed_now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)

    async def fake_bad_url_post(_url, _hdr, payload):
        return 200, {
            "id": "xnd_bad_url_001",
            "external_id": payload["external_id"],
            "invoice_url": bad_url,
            "expiry_date": (fixed_now + timedelta(hours=24)).isoformat(),
        }

    res = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key=f"idem-badurl-{uuid.uuid4().hex[:8]}",
        xendit_api_key="xnd_dev_test_key",
        now=fixed_now,
        supabase=db,
        http_post=fake_bad_url_post,
    )
    assert res["success"] is False
    assert res["status"] == "PROVIDER_UNKNOWN"
    assert res["error"] == "INVALID_INVOICE_URL"
    assert res.get("invoice_url") is None
    assert res.get("payment_url") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "expiry_offset_seconds,expect_ok,expected_err",
    [
        (86400, True, None),
        (86345, True, None),   # within <=60s clock skew tolerance
        (86330, False, "INVOICE_EXPIRY_TOO_SHORT"),  # beyond 60s tolerance
        (900, False, "INVOICE_EXPIRY_TOO_SHORT"),    # 15m short expiry rejected
        (None, False, "INVALID_INVOICE_EXPIRY"),     # missing expiry rejected
    ],
)
async def test_wave1_adapter_validates_provider_expires_at_min_24h(
    monkeypatch,
    expiry_offset_seconds,
    expect_ok,
    expected_err,
):
    from datetime import datetime, timedelta, timezone
    from app.services.saas_billing_service import create_saas_billing_invoice

    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)
    fixed_now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    provider_expiry = (
        (fixed_now + timedelta(seconds=expiry_offset_seconds)).isoformat()
        if expiry_offset_seconds is not None
        else None
    )

    async def fake_exp_post(_url, _hdr, payload):
        body = {
            "id": "xnd_exp_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/exp001",
        }
        if provider_expiry is not None:
            body["expiry_date"] = provider_expiry
        return 200, body

    res = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key=f"idem-exp-{uuid.uuid4().hex[:8]}",
        xendit_api_key="xnd_dev_test_key",
        now=fixed_now,
        supabase=db,
        http_post=fake_exp_post,
    )
    if expect_ok:
        assert res["success"] is True
        assert res["expires_at"] == provider_expiry
    else:
        assert res["success"] is False
        assert res["status"] == "PROVIDER_UNKNOWN"
        assert res["error"] == expected_err


@pytest.mark.asyncio
async def test_wave1_full_sku_matrix_addon_and_tamper_ignored_parity(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from app.routes.billing_routes import billing_router
    from app.services.saas_billing_service import create_saas_billing_invoice

    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-wave1-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    fixed_now = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    fixed_anchor = (fixed_now + timedelta(days=15)).isoformat()

    app = FastAPI()
    app.include_router(billing_router)
    client = TestClient(app)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    cases = [
        ("STARTER", None, "FREE_FOREVER", None, 99000, 0, 99000),
        ("PRO_SCALE", None, "FREE_FOREVER", None, 299000, 0, 299000),
        ("ADS_PERFORMANCE", None, "FREE_FOREVER", None, 299000, 0, 299000),
        ("ENTERPRISE", None, "FREE_FOREVER", None, 499000, 0, 499000),
        ("TEAM_SCALE", None, "FREE_FOREVER", None, 499000, 0, 499000),
        ("PRO_SCALE", None, "STARTER", fixed_anchor, 299000, 49500, 249500),
        (None, "SHOP-DYNAMIC-QRIS", "STARTER", fixed_anchor, 39000, 0, 39000),
        (None, "SHOP-ADDON-DYNAMIC-QRIS-M30", "STARTER", fixed_anchor, 39000, 0, 39000),
    ]

    for plan_tier, addon_sku, cur_tier, ends_at, exp_gross, exp_credit, exp_payable in cases:
        db = FakeSupabaseDB()
        db.tables["tenants"].append({
            "id": TENANT_UUID,
            "slug": "shabu-ajhi",
            "name": "Shabu Ajhi",
            "tier": cur_tier,
            "status": "ACTIVE",
            "subscription_tier": cur_tier,
            "subscription_status": "ACTIVE",
            "subscription_ends_at": ends_at,
            "metadata": {},
        })
        # Include tampered client values — server MUST ignore them all.
        prev_payload = {
            "tenant_id": TENANT_UUID,
            "amount": 1,
            "proration_credit": 999999,
            "unique_code": 777,
            "anchor_date": "1999-01-01T00:00:00Z",
            "payable_amount": 1,
        }
        if plan_tier:
            prev_payload["new_tier"] = plan_tier
        if addon_sku:
            prev_payload["addon_sku"] = addon_sku
        raw = json.dumps(prev_payload, separators=(",", ":")).encode("utf-8")
        hdrs = create_inter_service_signed_headers(TENANT_UUID, body=raw, request_id=f"req-sku-{uuid.uuid4().hex[:8]}")

        with patch.object(replay_guard, "acquire_nonce", return_value=True), \
             patch("app.services.billing_service.get_supabase", return_value=db), \
             patch("app.services.saas_billing_service.datetime", _FixedDatetime):
            r_prev = client.post("/api/v1/billing/prorate-upgrade", content=raw, headers=hdrs)
        assert r_prev.status_code == 200, (plan_tier, addon_sku, r_prev.text)
        prev = r_prev.json()
        assert len(db.write_log) == 0
        if ends_at and plan_tier == "PRO_SCALE" and cur_tier == "STARTER":
            assert prev["renewal_date"] == fixed_anchor

        async def _fake_inv(_url, _hdr, payload):
            return 200, {
                "id": f"xnd_sku_{uuid.uuid4().hex[:6]}",
                "external_id": payload["external_id"],
                "invoice_url": "https://checkout.xendit.co/web/sku001",
                "expiry_date": (fixed_now + timedelta(hours=24)).isoformat(),
            }

        actual = await create_saas_billing_invoice(
            tenant_id=TENANT_UUID,
            tenant_slug="shabu-ajhi",
            plan_tier=plan_tier,
            addon_sku=addon_sku,
            unique_code=777,
            idempotency_key=f"idem-sku-{uuid.uuid4().hex[:8]}",
            xendit_api_key="xnd_dev_test_key",
            now=fixed_now,
            supabase=db,
            http_post=_fake_inv,
        )
        assert actual["success"] is True
        assert prev["gross_amount"] == actual["gross_amount"] == exp_gross
        assert prev["proration_credit_idr"] == actual["proration_credit_idr"] == exp_credit
        assert prev["unique_code"] == actual["unique_code"] == 0
        assert prev["payable_amount_idr"] == actual["payable_amount_idr"] == exp_payable
        assert prev["prorated_amount"] == exp_payable


def test_wave1_invoice_webhook_10_scenario_regression(monkeypatch):
    """CTO Item #9: 10-scenario Xendit Invoice webhook regression (incl. late payment after EXPIRED)."""
    secret = "xendit-wave1-callback-token"
    monkeypatch.setenv("XENDIT_CALLBACK_TOKEN", secret)
    monkeypatch.setenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN", secret)
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")

    class _StrictExpiryFakeDB(FakeSupabaseDB):
        def simulate_settle_rpc(self, params):
            ev_status = str(params["p_event_status"] or "").upper()
            is_settled = ev_status in ("PAID", "SETTLED", "SETTLEMENT", "SUCCEEDED", "SUCCESS", "COMPLETED")
            lookup_id = params["p_invoice_lookup_id"]
            if is_settled:
                for row in self.tables["saas_billing_invoices"]:
                    if row.get("invoice_id") == lookup_id or row.get("xendit_external_id") == lookup_id:
                        if str(row.get("status") or "").upper() == "EXPIRED":
                            return {
                                "success": True,
                                "status_code": 200,
                                "outcome": "LATE_PAYMENT_EXPIRED_NO_AUTO_GRANT",
                                "ignored_out_of_order": True,
                                "invoice": dict(row),
                            }
            return super().simulate_settle_rpc(params)

    app = FastAPI()
    app.include_router(xendit_router)
    client = TestClient(app)

    def _seed_inv(db_obj, inv_id, status="PENDING"):
        db_obj.tables["saas_billing_invoices"].append({
            "invoice_id": inv_id,
            "xendit_invoice_id": f"xnd_{inv_id}",
            "xendit_external_id": inv_id,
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
            "status": status,
        })

    db = _StrictExpiryFakeDB()
    _seed_tenant(db)
    inv_ok = "SUB-shabu-ajhi-STARTER-1-whok"
    _seed_inv(db, inv_ok)
    with patch("app.services.saas_billing_service._default_supabase_getter", return_value=db):
        # 1. Invalid signature -> 401
        r_sig = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_1", "external_id": inv_ok, "status": "PAID", "paid_amount": 99000, "currency": "IDR"},
            headers={"x-callback-token": "wrong"},
        )
        assert r_sig.status_code == 401
        assert db.activation_count == 0

        # 2. PENDING -> no activation
        r_pend = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_pend", "external_id": inv_ok, "status": "PENDING", "amount": 99000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_pend.status_code == 200
        assert db.activation_count == 0

        # 3. Non-IDR -> rejected 400
        r_cur = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_usd", "external_id": inv_ok, "status": "PAID", "paid_amount": 99000, "currency": "USD"},
            headers={"x-callback-token": secret},
        )
        assert r_cur.status_code == 400
        assert db.activation_count == 0

        # 4. Underpayment -> rejected 400
        r_under = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_under", "external_id": inv_ok, "status": "PAID", "paid_amount": 50000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_under.status_code == 400
        assert db.activation_count == 0

        # 5. PAID IDR valid -> settle & activate
        r_paid = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_paid_1", "external_id": inv_ok, "status": "PAID", "paid_amount": 99000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_paid.status_code == 200
        assert r_paid.json()["outcome"] == "SETTLED_AND_ACTIVATED"
        assert db.activation_count == 1

        # 6. Duplicate PAID webhook -> idempotent
        r_dup = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_paid_1", "external_id": inv_ok, "status": "PAID", "paid_amount": 99000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["is_duplicate"] is True
        assert db.activation_count == 1

        # 7. Out-of-order EXPIRED after SETTLED -> cannot downgrade
        r_ooo = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_ooo_exp", "external_id": inv_ok, "status": "EXPIRED", "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_ooo.status_code == 200
        assert r_ooo.json()["ignored_out_of_order"] is True
        assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"

        # 8. EXPIRED on pending invoice -> no activation
        inv_exp = "SUB-shabu-ajhi-STARTER-1-whexp"
        _seed_inv(db, inv_exp)
        r_exp = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_exp_1", "external_id": inv_exp, "status": "EXPIRED", "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_exp.status_code == 200
        assert db.tables["saas_billing_invoices"][1]["status"] == "EXPIRED"
        assert db.activation_count == 1

        # 9. Late payment after EXPIRED -> no auto-grant
        r_late = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_late_paid", "external_id": inv_exp, "status": "PAID", "paid_amount": 99000, "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_late.status_code == 200
        assert r_late.json()["outcome"] == "LATE_PAYMENT_EXPIRED_NO_AUTO_GRANT"
        assert db.tables["saas_billing_invoices"][1]["status"] == "EXPIRED"
        assert db.activation_count == 1

        # 10. FAILED on pending invoice -> no activation
        inv_fail = "SUB-shabu-ajhi-STARTER-1-whfail"
        _seed_inv(db, inv_fail)
        r_fail = client.post(
            "/api/v1/payments/xendit/callback",
            json={"id": "evt_fail_1", "external_id": inv_fail, "status": "FAILED", "currency": "IDR"},
            headers={"x-callback-token": secret},
        )
        assert r_fail.status_code == 200
        assert db.tables["saas_billing_invoices"][2]["status"] == "FAILED"
        assert db.activation_count == 1
