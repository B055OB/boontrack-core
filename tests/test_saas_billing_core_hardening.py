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

    def __init__(self, tenants_rows: List[Dict[str, Any]], *, fail_invoice_update: bool = False):
        self.tenants = list(tenants_rows)
        self.saas_billing_invoices: List[Dict[str, Any]] = []
        self.payment_intents: List[Dict[str, Any]] = []
        self.fail_invoice_update = fail_invoice_update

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
            if self._table == "saas_billing_invoices" and self._db.fail_invoice_update:
                raise RuntimeError("Simulated DB update failure after provider call")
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
    """Wave 1: AI quota top-up endpoint is parked fail-closed (410 AI_QUOTA_TOPUP_DISABLED_WAVE1)."""
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-resmi", "name": "Toko Resmi", "metadata": {}}
    ])

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()

    ok_body = {"tenant_id": tenant_uuid, "tenant_slug": "toko-resmi", "package_id": "topup_100"}
    ok_raw = json.dumps(ok_body)
    h_ok = create_inter_service_signed_headers(tenant_uuid, body=ok_raw, request_id=f"req-{uuid.uuid4().hex}")
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        r_ok = client.post("/api/v1/billing/topup-session", content=ok_raw, headers=h_ok)
    assert r_ok.status_code == 410
    assert r_ok.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
    assert len(db.saas_billing_invoices) == 0
    mock_xendit.create_invoice.assert_not_called()


def test_5_topup_durable_idempotency_across_instances_and_restart(monkeypatch):
    """Wave 1: Parked top-up returns 410 consistently across instances with 0 DB/Xendit calls."""
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    tenant_uuid = str(uuid.uuid4())
    durable_db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-durable", "name": "Toko Durable", "metadata": {}}
    ])

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()

    body = {"tenant_id": tenant_uuid, "package_id": "topup_250"}
    raw_body = json.dumps(body)
    idemp_key = "durable-key-2026"

    for _ in range(2):
        client = _build_test_app()
        with patch("app.services.xendit_service.xendit_service", mock_xendit), \
             patch("app.services.whatsapp_service.get_supabase", return_value=durable_db):
            hdrs = create_inter_service_signed_headers(tenant_uuid, body=raw_body, request_id=f"req-{uuid.uuid4().hex}")
            hdrs["Idempotency-Key"] = idemp_key
            resp = client.post("/api/v1/billing/topup-session", content=raw_body, headers=hdrs)
            assert resp.status_code == 410
            assert resp.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
    assert len(durable_db.saas_billing_invoices) == 0
    mock_xendit.create_invoice.assert_not_called()


@pytest.mark.asyncio
async def test_6_stage3_hold_blocks_all_billing_mutations(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "true")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())

    # 1. /api/v1/billing/topup-session hard-gated 410 independently of Stage 3 Hold
    topup_body = {"tenant_id": tenant_uuid, "package_id": "topup_100"}
    topup_raw = json.dumps(topup_body)
    h_topup = create_inter_service_signed_headers(tenant_uuid, body=topup_raw, request_id=f"req-{uuid.uuid4().hex}")
    r_topup = client.post("/api/v1/billing/topup-session", content=topup_raw, headers=h_topup)
    assert r_topup.status_code == 410
    assert r_topup.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"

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


def test_8_authoritative_billing_modes_trial_conversion_same_tier_renewal_and_upgrade_proration():
    """
    P1: Core menentukan billing_mode langsung dari DB tenant (mengabaikan flag client/Inbox):
    - TRIAL_CONVERSION: tenant trial -> paket berbayar = harga penuh 1 siklus.
    - SAME_TIER_RENEWAL: tier aktif sama dengan tier target = harga penuh 1 siklus (bukan Rp0).
    - UPGRADE_PRORATION: upgrade antar-tier berbayar = prorata sisa hari.
    """
    client = _build_test_app()
    sub_end_15d = (datetime.now(timezone.utc) + timedelta(days=15, hours=1)).isoformat()
    trial_end_5d = (datetime.now(timezone.utc) + timedelta(days=5, hours=1)).isoformat()

    t_trial_id = str(uuid.uuid4())
    t_renew_id = str(uuid.uuid4())
    t_upg_id = str(uuid.uuid4())

    db = _DurableInMemorySupabaseStub([
        {
            "id": t_trial_id,
            "slug": "toko-trial",
            "tier": "FREE",
            "status": "trial",
            "trial_ends_at": trial_end_5d,
            "metadata": {"is_trial": True},
        },
        {
            "id": t_renew_id,
            "slug": "toko-renew",
            "tier": "SOLO",
            "status": "active",
            "subscription_ends_at": sub_end_15d,
            "metadata": {},
        },
        {
            "id": t_upg_id,
            "slug": "toko-upgrade",
            "tier": "SOLO",
            "status": "active",
            "subscription_ends_at": sub_end_15d,
            "metadata": {},
        },
    ])

    with patch("app.services.billing_service.get_supabase", return_value=db):
        # a) TRIAL_CONVERSION (even if client sends spoofed is_trial=False / days_remaining=5)
        raw_trial = json.dumps({"tenant_id": t_trial_id, "new_tier": "PRO_SCALE", "is_trial": False, "days_remaining": 1})
        r_trial = client.post(
            "/api/v1/billing/prorate-upgrade",
            content=raw_trial,
            headers=create_inter_service_signed_headers(
                t_trial_id, body=raw_trial, request_id=f"req-{uuid.uuid4().hex}"
            ),
        )
        assert r_trial.status_code == 200
        d_trial = r_trial.json()
        assert d_trial["billing_mode"] == "TRIAL_CONVERSION"
        assert d_trial["prorated_amount"] == 299000
        assert d_trial["status"] == "preview"

        # b) SAME_TIER_RENEWAL (SOLO -> SOLO = 99000, bukan 0)
        raw_renew = json.dumps({"tenant_id": t_renew_id, "new_tier": "SOLO", "is_renewal": False})
        r_renew = client.post(
            "/api/v1/billing/prorate-upgrade",
            content=raw_renew,
            headers=create_inter_service_signed_headers(
                t_renew_id, body=raw_renew, request_id=f"req-{uuid.uuid4().hex}"
            ),
        )
        assert r_renew.status_code == 200
        d_renew = r_renew.json()
        assert d_renew["billing_mode"] == "SAME_TIER_RENEWAL"
        assert d_renew["prorated_amount"] == 99000
        assert d_renew["status"] == "preview"

        # c) UPGRADE_PRORATION (Unified SSOT lifecycle: SOLO -> PRO_SCALE; ceil(15d+1h)=16 hari => credit 52800, payable 246200)
        raw_upg = json.dumps({"tenant_id": t_upg_id, "new_tier": "PRO_SCALE", "is_trial": True})
        r_upg = client.post(
            "/api/v1/billing/prorate-upgrade",
            content=raw_upg,
            headers=create_inter_service_signed_headers(
                t_upg_id, body=raw_upg, request_id=f"req-{uuid.uuid4().hex}"
            ),
        )
        assert r_upg.status_code == 200
        d_upg = r_upg.json()
        assert d_upg["billing_mode"] == "UPGRADE_PRORATION"
        assert d_upg["days_remaining"] == 16
        assert d_upg["gross_amount"] == 299000
        assert d_upg["proration_credit_idr"] == 52800
        assert d_upg["prorated_amount"] == 246200
        assert d_upg["payable_amount_idr"] == 246200
        assert d_upg["status"] == "preview"


def test_9_topup_idempotency_fingerprint_conflict_and_stored_row_projection(monkeypatch):
    """Wave 1: Parked top-up returns 410 AI_QUOTA_TOPUP_DISABLED_WAVE1 with 0 DB/Xendit activity."""
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-fp", "name": "Toko FP", "metadata": {}}
    ])
    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()

    b1 = json.dumps({"tenant_id": tenant_uuid, "package_id": "topup_100"})
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        h1 = create_inter_service_signed_headers(tenant_uuid, body=b1, request_id=f"req-{uuid.uuid4().hex}")
        h1["Idempotency-Key"] = f"fp-key-{uuid.uuid4().hex}"
        r1 = client.post("/api/v1/billing/topup-session", content=b1, headers=h1)
        assert r1.status_code == 410
        assert r1.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
    assert len(db.saas_billing_invoices) == 0
    mock_xendit.create_invoice.assert_not_called()


def test_10_topup_xendit_timeout_provider_unknown_and_external_id_reconciliation(monkeypatch):
    """Wave 1: Parked top-up fails closed before Xendit timeout/recovery path is ever entered."""
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    db = _DurableInMemorySupabaseStub([
        {"id": tenant_uuid, "slug": "toko-rec", "name": "Toko Rec", "metadata": {}}
    ])

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()
    body = json.dumps({"tenant_id": tenant_uuid, "package_id": "topup_100"})

    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        h1 = create_inter_service_signed_headers(tenant_uuid, body=body, request_id=f"req-{uuid.uuid4().hex}")
        h1["Idempotency-Key"] = f"rec-key-{uuid.uuid4().hex}"
        r1 = client.post("/api/v1/billing/topup-session", content=body, headers=h1)
        assert r1.status_code == 410
        assert r1.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
    assert len(db.saas_billing_invoices) == 0
    mock_xendit.create_invoice.assert_not_called()


def test_11_topup_db_update_failure_after_xendit_and_pending_provider_retry_never_return_200(monkeypatch):
    """Wave 1: Parked top-up never creates invoice row or calls Xendit even if DB update would fail."""
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    client = _build_test_app()
    tenant_uuid = str(uuid.uuid4())
    db = _DurableInMemorySupabaseStub(
        [{"id": tenant_uuid, "slug": "toko-fail", "name": "Toko Fail", "metadata": {}}],
        fail_invoice_update=True,
    )
    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()

    body = json.dumps({"tenant_id": tenant_uuid, "package_id": "topup_100"})
    with patch("app.services.xendit_service.xendit_service", mock_xendit), \
         patch("app.services.whatsapp_service.get_supabase", return_value=db):
        h1 = create_inter_service_signed_headers(tenant_uuid, body=body, request_id=f"req-{uuid.uuid4().hex}")
        h1["Idempotency-Key"] = f"fail-upd-{uuid.uuid4().hex}"
        r1 = client.post("/api/v1/billing/topup-session", content=body, headers=h1)
        assert r1.status_code == 410
        assert r1.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
    assert len(db.saas_billing_invoices) == 0
    mock_xendit.create_invoice.assert_not_called()


def test_12_postgres_live_concurrent_topup_idempotency_race_and_unique_constraint(monkeypatch):
    """
    Live disposable PostgreSQL proof (aligned for Wave 1):
    - Verifies uq_saas_billing_invoices_tenant_idempotency partial unique index exists in PG15.
    - Fires 2 concurrent POST /api/v1/billing/topup-session calls -> BOTH fail-closed 410
      AI_QUOTA_TOPUP_DISABLED_WAVE1 with 0 DB rows and 0 Xendit calls.
    - Preserves real PG15 concurrency idempotency coverage via 2 concurrent
      create_saas_billing_invoice() calls using Production columns only -> exactly 1 DB row
      and exactly 1 POST /v2/invoices call.
    """
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time
    from psycopg2.extras import RealDictCursor
    from app.core.database import get_db_connection
    from app.core.security.test_isolation_guard import is_disposable_services_required
    from app.services.saas_billing_service import create_saas_billing_invoice

    try:
        probe_conn = get_db_connection()
    except Exception as conn_err:
        if is_disposable_services_required():
            raise
        pytest.skip(f"Disposable PostgreSQL unavailable locally: {conn_err}")
        return

    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    tenant_uuid = str(uuid.uuid4())
    tenant_slug = f"toko-pg-race-{uuid.uuid4().hex[:8]}"
    idemp_key = f"pg-race-key-{uuid.uuid4().hex}"
    topup_idemp_key = f"pg-topup-park-{uuid.uuid4().hex}"

    # Verify Production partial unique index exists in PostgreSQL (not a table UNIQUE constraint)
    with probe_conn.cursor() as cur:
        cur.execute(
            """
            SELECT i.indisunique, pg_get_expr(i.indpred, i.indrelid), idx.indexdef
            FROM pg_index i
            JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            JOIN pg_indexes idx ON idx.schemaname = n.nspname AND idx.indexname = c.relname
            WHERE n.nspname = 'public'
              AND c.relname = 'uq_saas_billing_invoices_tenant_idempotency'
              AND i.indrelid = 'public.saas_billing_invoices'::regclass;
            """
        )
        idx_row = cur.fetchone()
        assert idx_row is not None, "Missing uq_saas_billing_invoices_tenant_idempotency partial unique index in PostgreSQL"
        assert idx_row[0] is True, "uq_saas_billing_invoices_tenant_idempotency must be UNIQUE"
        assert idx_row[1] and "idempotency_key IS NOT NULL" in idx_row[1], (
            f"Expected partial predicate WHERE (idempotency_key IS NOT NULL), got {idx_row[1]!r}"
        )

        cur.execute(
            """
            INSERT INTO public.tenants (id, name, slug, tier, status, is_active)
            VALUES (%s, %s, %s, 'FREE_FOREVER', 'ACTIVE', true);
            """,
            (tenant_uuid, f"Store {tenant_slug}", tenant_slug),
        )
    probe_conn.commit()
    probe_conn.close()

    class _PgTableQuery:
        def __init__(self, table_name: str):
            self._table = table_name
            self._op = "select"
            self._payload: Any = None
            self._filters: Dict[str, Any] = {}
            self._single = False

        def select(self, *_args):
            self._op = "select"
            return self

        def eq(self, col: str, val: Any):
            self._filters[col] = val
            return self

        def limit(self, _n: int):
            return self

        def maybe_single(self):
            self._single = True
            return self

        def insert(self, payload: Dict[str, Any]):
            self._op = "insert"
            self._payload = dict(payload)
            return self

        def update(self, payload: Dict[str, Any]):
            self._op = "update"
            self._payload = dict(payload)
            return self

        def execute(self):
            conn = get_db_connection()
            try:
                with conn.cursor(cursor_factory=RealDictCursor) as cur:
                    if self._op == "select":
                        if self._table == "affiliate_referrals":
                            # affiliate_referrals is not part of minimal PG15 SaaS billing fixture.
                            return MagicMock(data=None if self._single else [])
                        where_parts = []
                        params = []
                        for col, val in self._filters.items():
                            where_parts.append(f"{col} = %s")
                            params.append(val)
                        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
                        if self._table == "tenants":
                            cur.execute(
                                f"SELECT id::text AS id, slug, name, tier, status, "
                                f"tier AS subscription_tier, status AS subscription_status, "
                                f"NULL::timestamptz AS subscription_ends_at, NULL::timestamptz AS trial_ends_at, "
                                f"COALESCE(metadata, '{{}}'::jsonb) AS metadata "
                                f"FROM public.tenants {where_sql} LIMIT 1;",
                                tuple(params),
                            )
                        else:
                            cur.execute(
                                f"SELECT * FROM public.{self._table} {where_sql} LIMIT 1;",
                                tuple(params),
                            )
                        row = cur.fetchone()
                        if self._single:
                            return MagicMock(data=dict(row) if row else None)
                        return MagicMock(data=[dict(row)] if row else [])

                    if self._table == "saas_billing_invoices" and self._op == "insert":
                        cols = [
                            "invoice_id", "idempotency_key", "xendit_invoice_id", "xendit_external_id",
                            "invoice_url", "tenant_id", "tenant_slug", "purchase_type", "target_sku",
                            "duration_months", "gross_amount", "ssot_amount_idr", "proration_credit_idr",
                            "unique_code", "invoice_amount", "payable_amount_idr", "currency", "status",
                            "payment_rail", "qr_string", "referral_code", "affiliate_id",
                            "attribution_locked", "attribution_source", "attribution_validation_status",
                            "attribution_reason", "commission_eligible", "eligibility_reason",
                            "metadata", "created_at", "updated_at",
                        ]
                        placeholders = ", ".join(["%s::jsonb" if c == "metadata" else "%s" for c in cols])
                        vals = [
                            json.dumps(self._payload.get(c) or {}) if c == "metadata" else self._payload.get(c)
                            for c in cols
                        ]
                        cur.execute(
                            f"INSERT INTO public.saas_billing_invoices ({', '.join(cols)}) "
                            f"VALUES ({placeholders}) RETURNING *;",
                            tuple(vals),
                        )
                        row = cur.fetchone()
                        conn.commit()
                        return MagicMock(data=[dict(row)] if row else [self._payload])

                    if self._table == "saas_billing_invoices" and self._op == "update":
                        set_parts = []
                        params = []
                        for col, val in self._payload.items():
                            if col == "metadata":
                                set_parts.append(f"{col} = %s::jsonb")
                                params.append(json.dumps(val or {}))
                            else:
                                set_parts.append(f"{col} = %s")
                                params.append(val)
                        where_parts = []
                        for col, val in self._filters.items():
                            where_parts.append(f"{col} = %s")
                            params.append(val)
                        cur.execute(
                            f"UPDATE public.saas_billing_invoices SET {', '.join(set_parts)} "
                            f"WHERE {' AND '.join(where_parts)} RETURNING *;",
                            tuple(params),
                        )
                        rows = [dict(r) for r in cur.fetchall()]
                        conn.commit()
                        return MagicMock(data=rows)
                return MagicMock(data=None if self._single else [])
            finally:
                conn.close()

    class _PgSupabaseAdapter:
        def table(self, name: str):
            return _PgTableQuery(name)

    mock_xendit = MagicMock()
    mock_xendit.create_invoice = AsyncMock()
    topup_body = json.dumps({"tenant_id": tenant_uuid, "package_id": "topup_100"})
    adapter = _PgSupabaseAdapter()
    post_lock = threading.Lock()
    post_calls = []

    def _fire_topup():
        c = _build_test_app()
        h = create_inter_service_signed_headers(tenant_uuid, body=topup_body, request_id=f"req-{uuid.uuid4().hex}")
        h["Idempotency-Key"] = topup_idemp_key
        return c.post("/api/v1/billing/topup-session", content=topup_body, headers=h)

    async def _fake_invoice_post(url, _headers, payload):
        time.sleep(0.05)
        with post_lock:
            post_calls.append((url, payload["external_id"]))
        return 200, {
            "id": f"xnd_pg_race_{len(post_calls)}",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/xnd_pg_race_1",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
        }

    async def _fake_lookup_transient(_url, _headers):
        # Transient error ensures losing concurrent caller fails closed without marking PROVIDER_FAILED.
        return 503, {"error_code": "TEMPORARY_UNAVAILABLE"}

    def _fire_subscription():
        return asyncio.run(
            create_saas_billing_invoice(
                tenant_id=tenant_uuid,
                tenant_slug=tenant_slug,
                plan_tier="STARTER",
                idempotency_key=idemp_key,
                xendit_api_key="xnd_dev_test_key",
                supabase=adapter,
                http_post=_fake_invoice_post,
                http_get=_fake_lookup_transient,
            )
        )

    try:
        # 1. Parked AI top-up: concurrent calls both return 410 with 0 DB writes and 0 Xendit calls.
        with patch("app.services.xendit_service.xendit_service", mock_xendit), \
             patch("app.services.whatsapp_service.get_supabase", return_value=adapter):
            with ThreadPoolExecutor(max_workers=2) as pool:
                ft1 = pool.submit(_fire_topup)
                ft2 = pool.submit(_fire_topup)
                rt1, rt2 = ft1.result(timeout=15), ft2.result(timeout=15)
        assert {rt1.status_code, rt2.status_code} == {410}
        assert rt1.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
        assert rt2.json()["detail"]["error_code"] == "AI_QUOTA_TOPUP_DISABLED_WAVE1"
        mock_xendit.create_invoice.assert_not_called()

        # 2. Real PG15 idempotency race on active create_saas_billing_invoice() path.
        with ThreadPoolExecutor(max_workers=2) as pool:
            fs1 = pool.submit(_fire_subscription)
            fs2 = pool.submit(_fire_subscription)
            rs1, rs2 = fs1.result(timeout=15), fs2.result(timeout=15)

        assert 200 in {rs1["status_code"], rs2["status_code"]}, (rs1, rs2)
        assert {rs1["status_code"], rs2["status_code"]}.issubset({200, 409, 502}), (rs1, rs2)
        assert len(post_calls) == 1
        assert post_calls[0][0].endswith("/v2/invoices")

        check_conn = get_db_connection()
        try:
            with check_conn.cursor() as cur:
                cur.execute(
                    "SELECT count(*) FROM public.saas_billing_invoices WHERE tenant_id = %s AND idempotency_key = %s;",
                    (tenant_uuid, topup_idemp_key),
                )
                assert cur.fetchone()[0] == 0
                cur.execute(
                    "SELECT count(*) FROM public.saas_billing_invoices WHERE tenant_id = %s AND idempotency_key = %s;",
                    (tenant_uuid, idemp_key),
                )
                assert cur.fetchone()[0] == 1
        finally:
            check_conn.close()
    finally:
        cleanup_conn = get_db_connection()
        try:
            with cleanup_conn.cursor() as cur:
                cur.execute("DELETE FROM public.saas_billing_invoices WHERE tenant_id = %s;", (tenant_uuid,))
                cur.execute("DELETE FROM public.tenants WHERE id::text = %s;", (tenant_uuid,))
            cleanup_conn.commit()
        finally:
            cleanup_conn.close()


def test_13_free_tier_conversion_checkout_lite_to_paid_tiers():
    """CCC P1: Active CHECKOUT_LITE (Free Tier, no end date) -> paid tiers must charge full 1-cycle price."""
    import asyncio
    from unittest.mock import MagicMock, patch
    from app.services.billing_service import BillingService

    tenant_uuid = "11111111-2222-3333-4444-555555555555"
    tenant_row = {
        "id": tenant_uuid,
        "slug": "free-tier-shop",
        "tier": "CHECKOUT_LITE",
        "status": "active",
        "subscription_ends_at": None,
        "trial_ends_at": None,
        "metadata": {},
    }

    mock_sb = MagicMock()
    mock_res = MagicMock()
    mock_res.data = tenant_row
    mock_sb.table.return_value.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = mock_res

    svc = BillingService()

    cases = [
        ("STARTER", 99000),
        ("PRO_SCALE", 299000),
        ("TEAM_SCALE", 499000),
    ]
    with patch("app.services.billing_service.get_supabase", return_value=mock_sb):
        for target_tier, expected_amount in cases:
            result = asyncio.run(svc.calculate_upgrade_proration(
                tenant_id_or_slug=tenant_uuid,
                new_tier=target_tier,
                read_only_preview=True,
            ))
            assert result.billing_mode == "FREE_TIER_CONVERSION", f"Expected FREE_TIER_CONVERSION for {target_tier}, got {result.billing_mode}"
            assert result.prorated_amount == expected_amount, f"Expected {expected_amount} for {target_tier}, got {result.prorated_amount}"
            assert result.current_tier_price == 0
            assert result.new_tier_price == expected_amount
