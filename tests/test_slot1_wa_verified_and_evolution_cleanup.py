"""tests/test_slot1_wa_verified_and_evolution_cleanup.py
Unit tests for Slot 1 post-Migration 038 audit & fixes (0 SQL, 0 ENV):
1. Finding 1: metadata.wa_verified parity across onboarding & all 3 activation writers.
2. Finding 2: Core _resolve_verified_user_membership contract (no tenant_user_memberships dependency, fail-closed on PENDING_WA_VERIFICATION).
3. Finding 3: EVOLUTION_CLEANUP_WORKER graceful degradation on missing RPC (404/PGRST202) and missing lifecycle columns (400/42703).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.routes import auth_routes
from app.routes import whatsapp_gateway_routes
from app.schemas.onboarding_schema import TenantOnboardRequest
from app.services.onboarding_service import OnboardingService, onboarding_service
from app.services.whatsapp import evolution_cleanup_worker
from app.services.whatsapp.evolution_cleanup_worker import (
    reset_cleanup_worker_schema_cache,
    run_pending_qr_cleanup_cycle,
)
from app.whatsapp.platform_webhook_router import PlatformWebhookRouter as SplitPlatformRouter
from app.whatsapp.traffic_splitter import (
    PlatformWebhookRouter as TrafficPlatformRouter,
    WebhookExecutionTrace,
)


class _CapturingTable:
    def __init__(self, rows, calls, table_name):
        self._rows = rows
        self._calls = calls
        self._table_name = table_name
        self._op = None
        self._payload = None
        self._eqs = {}
        self._in = {}
        self._filters = []

    def select(self, *_args):
        self._op = "select"
        return self

    def upsert(self, payload, **_kwargs):
        self._op = "upsert"
        self._payload = dict(payload)
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = dict(payload)
        return self

    def delete(self):
        self._op = "delete"
        return self

    def eq(self, col, val):
        self._eqs[col] = val
        return self

    def ilike(self, col, val):
        self._eqs[col] = val
        return self

    def in_(self, col, vals):
        self._in[col] = [str(v) for v in vals]
        return self

    def filter(self, path, _op, val):
        self._filters.append((path, val))
        return self

    def limit(self, *_args):
        return self

    def _matches(self, row):
        for col, val in self._eqs.items():
            if str(row.get(col) or "").lower() != str(val or "").lower():
                return False
        for col, vals in self._in.items():
            if str(row.get(col) or "") not in vals:
                return False
        for path, val in self._filters:
            if path == "metadata->>wa_verification_token":
                meta = row.get("metadata") or {}
                if str(meta.get("wa_verification_token") or "") != str(val):
                    return False
        return True

    def execute(self):
        self._calls.append((self._table_name, self._op, self._payload))
        if self._op == "select":
            return SimpleNamespace(data=[dict(r) for r in self._rows if self._matches(r)])
        if self._op == "upsert":
            self._rows.append(dict(self._payload))
            return SimpleNamespace(data=[dict(self._payload)])
        if self._op == "update":
            updated = []
            for r in self._rows:
                if self._matches(r):
                    r.update(self._payload)
                    updated.append(dict(r))
            return SimpleNamespace(data=updated)
        return SimpleNamespace(data=[])


class _FakeSupabase:
    def __init__(self, tables):
        self._tables = tables
        self.calls = []

    def table(self, name):
        self._tables.setdefault(name, [])
        return _CapturingTable(self._tables[name], self.calls, name)


@pytest.mark.asyncio
async def test_finding1_onboarding_initializes_wa_verified_false():
    svc = OnboardingService(in_memory_mode=True)
    fake_sb = _FakeSupabase({"tenants": [], "plan_entitlements": []})

    req = TenantOnboardRequest(
        name="Toko Uji Parity",
        slug="toko-uji-parity-slot1",
        tier="FREE",
        admin_email="owner@example.com",
        admin_phone="628111111111",
    )

    try:
        with patch("app.services.onboarding_service.get_supabase", return_value=fake_sb):
            result = await svc.onboard_tenant(req)

        tenant_meta = result["tenant"]["metadata"]
        assert tenant_meta["wa_verification_status"] == "pending"
        assert tenant_meta["wa_verified"] is False
        assert tenant_meta["is_verified"] is False

        upsert_calls = [p for t, op, p in fake_sb.calls if t == "tenants" and op == "upsert"]
        assert len(upsert_calls) == 1
        db_meta = upsert_calls[0]["metadata"]
        assert db_meta["wa_verification_status"] == "pending"
        assert db_meta["wa_verified"] is False
        assert db_meta["is_verified"] is False
        assert db_meta["is_trial"] is False
        assert upsert_calls[0]["tier"] == "FREE"
    finally:
        svc.clear_state()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_tier", ["FREE_FOREVER", "free_forever", "  free-forever  "])
async def test_finding2_onboarding_maps_free_forever_to_free_tier(raw_tier):
    svc = OnboardingService(in_memory_mode=True)
    fake_sb = _FakeSupabase({"tenants": [], "plan_entitlements": []})
    slug = f"toko-ff-{raw_tier.strip().lower().replace('-', '_')}"

    req = TenantOnboardRequest(
        name="Toko Free Forever",
        slug=slug,
        tier=raw_tier,
        admin_email="ff@example.com",
        admin_phone="628111111222",
    )

    try:
        with patch("app.services.onboarding_service.get_supabase", return_value=fake_sb):
            result = await svc.onboard_tenant(req)

        assert result["tenant"]["tier"] == "FREE"
        upsert_calls = [p for t, op, p in fake_sb.calls if t == "tenants" and op == "upsert"]
        assert len(upsert_calls) == 1
        assert upsert_calls[0]["tier"] == "FREE"
        assert upsert_calls[0]["metadata"]["is_trial"] is False
    finally:
        svc.clear_state()


@pytest.mark.asyncio
async def test_finding1_gateway_activation_sets_wa_verified_true():
    tenant_row = {
        "id": "t-gw-001",
        "slug": "toko-gw-slot1",
        "name": "Toko Gateway Slot 1",
        "status": "pending_wa_verification",
        "is_active": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "wa_verification_token": "BT-GW11",
            "wa_verification_status": "pending",
            "wa_verified": False,
            "is_verified": False,
            "phone": "6281200001111",
        },
    }
    fake_sb = _FakeSupabase({"tenants": [dict(tenant_row)], "store_registrations": []})
    onboarding_service._tenants_by_slug["toko-gw-slot1"] = dict(tenant_row)

    try:
        with (
            patch.object(whatsapp_gateway_routes, "get_supabase", return_value=fake_sb),
            patch("app.services.whatsapp.cloud_api.send_whatsapp_text", new_callable=AsyncMock, return_value=True),
            patch.object(whatsapp_gateway_routes, "log_to_supabase_messages", new_callable=AsyncMock, return_value=None),
            patch("app.services.telemetry_service.track_whatsapp_message"),
        ):
            res = await whatsapp_gateway_routes.handle_store_activation_request(
                token="BT-GW11",
                sender_phone="6281200001111",
                raw_text="AKTIVASI BT-GW11",
            )

        assert res["verified"] is True
        updates = [p for t, op, p in fake_sb.calls if t == "tenants" and op == "update"]
        assert len(updates) == 1
        assert updates[0]["status"] == "active"
        assert updates[0]["is_active"] is True
        assert updates[0]["metadata"]["wa_verification_status"] == "verified"
        assert updates[0]["metadata"]["wa_verified"] is True
        assert updates[0]["metadata"]["is_verified"] is True
        assert updates[0]["metadata"]["wa_verified_at"]
        assert onboarding_service._tenants_by_slug["toko-gw-slot1"]["metadata"]["wa_verified"] is True
    finally:
        onboarding_service._tenants_by_slug.pop("toko-gw-slot1", None)


@pytest.mark.asyncio
async def test_finding1_platform_router_activation_sets_wa_verified_true():
    tenant_row = {
        "id": "t-pr-001",
        "slug": "toko-pr-slot1",
        "name": "Toko PR Slot 1",
        "status": "pending_wa_verification",
        "is_active": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "wa_verification_token": "BT-PR22",
            "wa_verification_status": "pending",
            "wa_verified": False,
            "is_verified": False,
            "phone": "6281200002222",
        },
    }
    fake_sb = _FakeSupabase({"tenants": [dict(tenant_row)]})

    with (
        patch("app.whatsapp.platform_webhook_router.get_supabase", return_value=fake_sb),
        patch("app.whatsapp.platform_webhook_router.send_whatsapp_text", new_callable=AsyncMock, return_value=True),
    ):
        res = await SplitPlatformRouter._process_activation(
            token_suffix="PR22",
            sender_phone="6281200002222",
            phone_number_id="phone-platform-test",
            raw_text="AKTIVASI BT-PR22",
            is_user_initiated=True,
        )

    assert res["verified"] is True
    updates = [p for t, op, p in fake_sb.calls if t == "tenants" and op == "update"]
    assert len(updates) == 1
    assert updates[0]["metadata"]["wa_verification_status"] == "verified"
    assert updates[0]["metadata"]["wa_verified"] is True
    assert updates[0]["metadata"]["is_verified"] is True
    assert updates[0]["metadata"]["wa_verified_at"]


@pytest.mark.asyncio
async def test_finding1_traffic_splitter_activation_sets_wa_verified_true():
    tenant_row = {
        "id": "t-ts-001",
        "slug": "toko-ts-slot1",
        "name": "Toko TS Slot 1",
        "status": "pending_wa_verification",
        "is_active": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "wa_verification_token": "BT-TS33",
            "wa_verification_status": "pending",
            "wa_verified": False,
            "is_verified": False,
            "phone": "6281200003333",
        },
    }
    fake_sb = _FakeSupabase({"tenants": [dict(tenant_row)], "store_registrations": []})
    trace = WebhookExecutionTrace(
        message_id="msg-slot1",
        phone_number_id="phone-platform-test",
        sender_phone="6281200003333",
        raw_text="AKTIVASI BT-TS33",
    )

    with (
        patch("app.whatsapp.traffic_splitter.get_supabase", return_value=fake_sb),
        patch("app.whatsapp.traffic_splitter.send_whatsapp_text", new_callable=AsyncMock, return_value=True),
    ):
        res = await TrafficPlatformRouter._process_activation(
            token_suffix="TS33",
            sender_phone="6281200003333",
            phone_number_id="phone-platform-test",
            raw_text="AKTIVASI BT-TS33",
            trace=trace,
            is_user_initiated=True,
        )

    assert res["verified"] is True
    updates = [p for t, op, p in fake_sb.calls if t == "tenants" and op == "update"]
    assert len(updates) == 1
    assert updates[0]["metadata"]["wa_verification_status"] == "verified"
    assert updates[0]["metadata"]["wa_verified"] is True
    assert updates[0]["metadata"]["is_verified"] is True
    assert updates[0]["metadata"]["wa_verified_at"]


def test_finding2_resolve_verified_user_membership_does_not_depend_on_tenant_user_memberships():
    fake_sb = _FakeSupabase(
        {
            "merchants": [
                {
                    "slug": "free-active-store",
                    "owner_email": "active@example.com",
                    "status": "ACTIVE",
                },
                {
                    "slug": "free-pending-store",
                    "owner_email": "pending@example.com",
                    "status": "PENDING_WA_VERIFICATION",
                },
            ]
        }
    )

    with (
        patch("app.core.database.get_db_connection", side_effect=RuntimeError("Force Supabase fallback")),
        patch.object(auth_routes, "get_supabase", return_value=fake_sb),
        patch.object(auth_routes, "_is_test_registry_allowed", return_value=False),
    ):
        active_member, active_err = auth_routes._resolve_verified_user_membership(
            "active@example.com", "free-active-store"
        )
        pending_member, pending_err = auth_routes._resolve_verified_user_membership(
            "pending@example.com", "free-pending-store"
        )

    assert active_err is None
    assert active_member == {"role": "merchant", "tenant_slug": "free-active-store", "is_active": True}

    assert pending_err is None
    assert pending_member == {"role": "merchant", "tenant_slug": "free-pending-store", "is_active": False}

    queried_tables = {t for t, _op, _p in fake_sb.calls}
    assert queried_tables == {"merchants"}
    assert "tenant_user_memberships" not in queried_tables


class _ApiError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        super().__init__({"code": code, "message": message})
        self.code = code
        self.message = message
        self.status_code = status_code


class _MissingSchemaQuery:
    def __init__(self, counters, raise_missing=True):
        self._counters = counters
        self._raise_missing = raise_missing
        self._op = None

    def select(self, *_args):
        self._op = "select"
        return self

    def delete(self):
        self._counters["delete_calls"] += 1
        raise AssertionError("Cleanup worker MUST NOT delete rows when schema is missing")

    def eq(self, *_args):
        return self

    def is_(self, *_args):
        return self

    def lte(self, *_args):
        return self

    def limit(self, *_args):
        return self

    def execute(self):
        self._counters["table_calls"] += 1
        if self._raise_missing:
            raise _ApiError(
                code="42703",
                message="column whatsapp_connections.qr_expires_at does not exist",
                status_code=400,
            )
        return SimpleNamespace(data=[])


class _MissingSchemaSupabase:
    def __init__(self, counters, raise_missing=True):
        self._counters = counters
        self._raise_missing = raise_missing

    def rpc(self, _name, _params):
        self._counters["rpc_calls"] += 1
        raise _ApiError(
            code="PGRST202",
            message="Could not find the function public.fn_claim_expired_pending_qr_connections",
            status_code=404,
        )

    def table(self, _name):
        return _MissingSchemaQuery(self._counters, raise_missing=self._raise_missing)


@pytest.mark.asyncio
async def test_finding3_cleanup_worker_degrades_cleanly_on_missing_schema_explicit_client(caplog):
    reset_cleanup_worker_schema_cache()
    counters = {"rpc_calls": 0, "table_calls": 0, "delete_calls": 0}
    sb = _MissingSchemaSupabase(counters, raise_missing=True)

    with caplog.at_level(logging.WARNING, logger="EVOLUTION_CLEANUP_WORKER"):
        summary = await run_pending_qr_cleanup_cycle(supabase_client=sb)

    assert summary["claimed"] == 0
    assert summary["cleaned"] == 0
    assert summary["aborted_cas"] == 0
    assert summary["errors"] == 0
    assert summary["mode"] == "DEGRADED_SCHEMA_MISSING"
    assert summary["skipped_reason"] == "WHATSAPP_CONNECTIONS_LIFECYCLE_COLUMNS_MISSING"
    assert counters["delete_calls"] == 0
    assert all(rec.levelno < logging.ERROR for rec in caplog.records)
    # Explicit client must not pollute background cooldown state
    assert evolution_cleanup_worker._schema_missing_backoff_until is None
    assert evolution_cleanup_worker._rpc_missing_backoff_until is None


@pytest.mark.asyncio
async def test_finding3_cleanup_worker_backs_off_and_warns_once_in_background_mode(caplog):
    reset_cleanup_worker_schema_cache()
    counters = {"rpc_calls": 0, "table_calls": 0, "delete_calls": 0}
    t0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

    try:
        missing_sb = _MissingSchemaSupabase(counters, raise_missing=True)
        with (
            patch("app.services.whatsapp_service.get_supabase", return_value=missing_sb),
            caplog.at_level(logging.WARNING, logger="EVOLUTION_CLEANUP_WORKER"),
        ):
            r1 = await run_pending_qr_cleanup_cycle(now_dt=t0)
            r2 = await run_pending_qr_cleanup_cycle(now_dt=t0 + timedelta(seconds=60))

        assert r1["mode"] == "DEGRADED_SCHEMA_MISSING" and r1["errors"] == 0
        assert r2["mode"] == "DEGRADED_SCHEMA_MISSING" and r2["errors"] == 0
        assert counters["rpc_calls"] == 1
        assert counters["table_calls"] == 1
        assert counters["delete_calls"] == 0
        assert all(rec.levelno < logging.ERROR for rec in caplog.records)
        assert sum("lifecycle columns" in rec.message for rec in caplog.records) == 1

        # After cooldown expires and columns exist, worker probes again and clears backoff
        healed_sb = _MissingSchemaSupabase(counters, raise_missing=False)
        with patch("app.services.whatsapp_service.get_supabase", return_value=healed_sb):
            r3 = await run_pending_qr_cleanup_cycle(
                now_dt=t0 + timedelta(seconds=evolution_cleanup_worker._SCHEMA_MISSING_COOLDOWN_SECONDS + 10)
            )

        assert r3["errors"] == 0
        assert r3["mode"] == "SOFT_EXPIRE_DEFERRED"
        assert counters["table_calls"] == 2
        assert evolution_cleanup_worker._schema_missing_backoff_until is None
    finally:
        reset_cleanup_worker_schema_cache()


@pytest.mark.asyncio
async def test_finding3_cleanup_worker_still_reports_unrelated_db_errors(caplog):
    reset_cleanup_worker_schema_cache()

    class _TimeoutTable:
        def select(self, *_args):
            return self

        def eq(self, *_args):
            return self

        def is_(self, *_args):
            return self

        def lte(self, *_args):
            return self

        def limit(self, *_args):
            return self

        def execute(self):
            raise RuntimeError("connection timeout")

    class _TimeoutSb:
        def rpc(self, *_args, **_kwargs):
            raise RuntimeError("Force Python CAS fallback path")

        def table(self, _name):
            return _TimeoutTable()

    with caplog.at_level(logging.ERROR, logger="EVOLUTION_CLEANUP_WORKER"):
        summary = await run_pending_qr_cleanup_cycle(supabase_client=_TimeoutSb())

    assert summary["errors"] == 1
    assert summary["cleaned"] == 0
    assert any(rec.levelno == logging.ERROR for rec in caplog.records)
