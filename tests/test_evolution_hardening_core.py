"""tests/test_evolution_hardening_core.py
Security & Lifecycle Hardening Regression Suite for BoonTrack Core:
- P0-01 Webhook fail-closed secret verification + strict whatsapp_connections resolution before connection.update
- P0-02 Tenant UUID authorization, cross-tenant anti-IDOR, whatsapp_control lockdown, GET ?force=true -> 405
- Server-side release gate (WHATSAPP_NON_WABA_ENABLED=true else 503 FEATURE_COMING_SOON)
- Canonical bt_<tenant_uuid> naming, opaque credential_ref ('env://EVOLUTION_API_KEY'), idempotent lazy create + consent check
- P0-03 Single-Writer public.orders (zero orders upsert/insert in transaction_dispatcher & whatsapp_gateway_routes)
- Compare-and-Set Auto-Cleanup Worker (5-minute PENDING_QR expiry, race condition safety: never deletes CONNECTED)
"""

from __future__ import annotations

import pathlib
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.security.inter_service_auth import create_inter_service_signed_headers, replay_guard
from app.services.whatsapp.evolution_cleanup_worker import run_pending_qr_cleanup_cycle
from app.services.whatsapp.transaction_dispatcher import dispatch_universal_transaction_webhook

client = TestClient(app)

TENANT_A_UUID = "11111111-1111-4111-8111-111111111111"
TENANT_B_UUID = "22222222-2222-4222-8222-222222222222"


def _make_fake_supabase_for_connect(
    *,
    tenant_uuid: str = TENANT_A_UUID,
    tenant_slug: str = "toko-a",
    tier: str = "PRO_SCALE",
    status: str = "active",
    has_consent: bool = True,
):
    recorded_upserts = []

    class QueryBuilder:
        def __init__(self, table_name: str):
            self.table_name = table_name
            self._filters = {}
            self._op = "select"
            self._payload = None

        def select(self, *_args, **_kwargs):
            self._op = "select"
            return self

        def eq(self, col, val):
            self._filters[col] = val
            return self

        def or_(self, *_args):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def limit(self, *_args):
            return self

        def upsert(self, payload, **_kwargs):
            self._op = "upsert"
            self._payload = payload
            return self

        def execute(self):
            if self._op == "upsert":
                recorded_upserts.append((self.table_name, dict(self._payload)))
                return SimpleNamespace(data=[self._payload])

            if self.table_name == "tenants":
                val = str(self._filters.get("id") or self._filters.get("slug") or "").lower()
                if val in (tenant_uuid, tenant_slug):
                    return SimpleNamespace(
                        data=[
                            {
                                "id": tenant_uuid,
                                "slug": tenant_slug,
                                "tier": tier,
                                "status": status,
                                "metadata": {},
                            }
                        ]
                    )
                return SimpleNamespace(data=[])

            if self.table_name == "whatsapp_consent_audit_logs":
                if has_consent:
                    return SimpleNamespace(
                        data=[
                            {
                                "id": "consent-1",
                                "consent_version": "non_waba_qr_v1",
                                "accepted_at": datetime.now(timezone.utc).isoformat(),
                            }
                        ]
                    )
                return SimpleNamespace(data=[])

            if self.table_name == "whatsapp_connections":
                return SimpleNamespace(data=[])

            return SimpleNamespace(data=[])

    sb = MagicMock()
    sb.table.side_effect = lambda name: QueryBuilder(name)
    sb.recorded_upserts = recorded_upserts
    return sb


def test_core_webhook_rejects_missing_and_mismatched_secret(monkeypatch):
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "real-webhook-secret-xyz")
    monkeypatch.setenv("EVOLUTION_API_KEY", "provider-api-key-only")

    res_missing = client.post(
        f"/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
        json={"event": "connection.update", "instance": f"bt_{TENANT_A_UUID}", "data": {"state": "open"}},
    )
    assert res_missing.status_code == 401

    res_wrong = client.post(
        f"/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
        headers={"x-evolution-webhook-secret": "provider-api-key-only"},
        json={"event": "connection.update", "instance": f"bt_{TENANT_A_UUID}", "data": {"state": "open"}},
    )
    assert res_wrong.status_code == 403


@pytest.mark.asyncio
async def test_core_connection_update_requires_registered_connection_and_updates_connected():
    from app.routes.whatsapp_gateway_routes import process_evolution_webhook_payload

    # Unregistered instance -> must fail closed, never guess slug from instance name
    with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=None):
        res_unmapped = await process_evolution_webhook_payload(
            {"event": "connection.update", "instance": "tenant_rogue", "data": {"state": "open"}}
        )
        assert res_unmapped["status"] == "ignored"
        assert res_unmapped["reason"] == "SECURITY_UNMAPPED_WHATSAPP_INSTANCE"

    # Registered instance -> updates CONNECTED + clears qr_expires_at/lease
    updates = []

    class ConnUpdateBuilder:
        def update(self, fields):
            updates.append(dict(fields))
            return self

        def eq(self, col, val):
            updates[-1][f"_eq_{col}"] = val
            return self

        def execute(self):
            return SimpleNamespace(data=[updates[-1]])

    fake_sb = MagicMock()
    fake_sb.table.return_value = ConnUpdateBuilder()

    reg_conn = {
        "tenant_id": TENANT_A_UUID,
        "tenant_slug": "toko-a",
        "instance_name": f"bt_{TENANT_A_UUID}",
        "status": "PENDING_QR",
    }
    with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=reg_conn), patch(
        "app.routes.whatsapp_gateway_routes.get_supabase", return_value=fake_sb
    ):
        res_ok = await process_evolution_webhook_payload(
            {
                "event": "connection.update",
                "instance": f"bt_{TENANT_A_UUID}",
                "data": {"state": "open"},
            }
        )
        assert res_ok["status"] == "connection_update_processed"
        assert res_ok["connection_status"] == "CONNECTED"
        assert res_ok["is_connected"] is True

    assert len(updates) == 1
    assert updates[0]["status"] == "CONNECTED"
    assert updates[0]["is_connected"] is True
    assert updates[0]["qr_expires_at"] is None
    assert updates[0]["cleanup_lease_until"] is None
    assert updates[0]["cleanup_lease_owner"] is None
    assert updates[0]["_eq_tenant_id"] == TENANT_A_UUID


def test_core_connect_enforces_auth_anti_idor_release_gate_and_no_get_mutation(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "hmac-test-secret-minimum-32-characters-long")
    monkeypatch.setenv("INTERNAL_API_SECRET", "internal-test-secret-minimum-32-chars")
    replay_guard.reset()

    # 1. Unauthenticated call -> 401
    res_unauth = client.post("/api/v1/whatsapp/sessions/toko-a/connect")
    assert res_unauth.status_code == 401

    # 2. whatsapp_control unauthenticated -> 401 (no hardcoded onlineboost fallback)
    res_ctrl_unauth = client.get("/api/v1/whatsapp/config/status?tenant=toko-a")
    assert res_ctrl_unauth.status_code == 401

    # 3. Cross-tenant HMAC call (Tenant B requesting Tenant A) -> 403 TENANT_BOUNDARY_MISMATCH
    with patch(
        "app.services.whatsapp.evolution_security.resolve_canonical_tenant_record",
        return_value={"id": TENANT_A_UUID, "slug": "toko-a", "tier": "PRO_SCALE", "status": "active", "metadata": {}},
    ):
        headers_b = create_inter_service_signed_headers(authenticated_tenant_id=TENANT_B_UUID, body=b"")
        res_idor = client.post("/api/v1/whatsapp/sessions/toko-a/connect", headers=headers_b)
        assert res_idor.status_code == 403
        assert res_idor.json()["code"] == "TENANT_BOUNDARY_MISMATCH"

    # 4. Authenticated but WHATSAPP_NON_WABA_ENABLED=false -> 503 FEATURE_COMING_SOON
    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "false")
    with patch(
        "app.services.whatsapp.evolution_security.resolve_canonical_tenant_record",
        return_value={"id": TENANT_A_UUID, "slug": "toko-a", "tier": "PRO_SCALE", "status": "active", "metadata": {}},
    ):
        headers_a = create_inter_service_signed_headers(authenticated_tenant_id=TENANT_A_UUID, body=b"")
        res_hold = client.post("/api/v1/whatsapp/sessions/toko-a/connect", headers=headers_a)
        assert res_hold.status_code == 503
        assert res_hold.json()["code"] == "FEATURE_COMING_SOON"

    # 5. GET ?force=true -> 405 METHOD_NOT_ALLOWED
    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    res_get_force = client.get(
        "/api/v1/whatsapp/sessions/toko-a/connect?force=true",
        headers={"x-internal-secret": "internal-test-secret-minimum-32-chars"},
    )
    assert res_get_force.status_code == 405


@pytest.mark.asyncio
async def test_lazy_create_requires_consent_and_uses_canonical_name_and_opaque_ref(monkeypatch):
    from app.services.whatsapp.evolution import get_or_create_evolution_session

    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("EVOLUTION_API_URL", "https://staging-evo.boontrack.test")
    monkeypatch.setenv("EVOLUTION_API_KEY", "raw-secret-never-store")
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "dedicated-webhook-secret-xyz")
    monkeypatch.setenv("BOONTRACK_INBOX_PUBLIC_URL", "https://inbox.boontrack.test")

    # Without consent -> rejected 403 CONSENT_REQUIRED, 0 POST /instance/create calls
    sb_no_consent = _make_fake_supabase_for_connect(has_consent=False)
    create_calls = []

    class MockAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **_kwargs):
            if "/instance/connectionState/" in url:
                return SimpleNamespace(status_code=404, json=lambda: {})
            if "/webhook/find/" in url:
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "enabled": True,
                        "url": f"https://inbox.boontrack.test/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
                        "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                        "headers": {"x-evolution-webhook-secret": "dedicated-webhook-secret-xyz"},
                    },
                )
            if "/instance/connect/" in url:
                return SimpleNamespace(status_code=200, json=lambda: {"base64": "ZmFrZV9xcg==", "code": "2@qr"})
            return SimpleNamespace(status_code=404, json=lambda: {})

        async def post(self, url, **kwargs):
            create_calls.append((url, kwargs.get("json")))
            return SimpleNamespace(status_code=201, json=lambda: {})

    with patch("app.services.whatsapp_service.get_supabase", return_value=sb_no_consent), patch(
        "httpx.AsyncClient", MockAsyncClient
    ):
        res_no_consent = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert res_no_consent["success"] is False
        assert res_no_consent["code"] == "CONSENT_REQUIRED"
        assert len(create_calls) == 0

    # With consent -> creates bt_<uuid>, sets PENDING_QR + 5m TTL + env://EVOLUTION_API_KEY
    sb_with_consent = _make_fake_supabase_for_connect(has_consent=True)
    with patch("app.services.whatsapp_service.get_supabase", return_value=sb_with_consent), patch(
        "httpx.AsyncClient", MockAsyncClient
    ):
        res_ok = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert res_ok["success"] is True
        assert res_ok["status"] == "PENDING_QR"
        assert res_ok["instance_name"] == f"bt_{TENANT_A_UUID}"
        assert res_ok["qr_expires_at"] is not None

    instance_create_reqs = [c for c in create_calls if "/instance/create" in c[0]]
    assert len(instance_create_reqs) == 1
    assert instance_create_reqs[0][1]["instanceName"] == f"bt_{TENANT_A_UUID}"
    assert "token" not in instance_create_reqs[0][1]

    conn_upserts = [row for tbl, row in sb_with_consent.recorded_upserts if tbl == "whatsapp_connections"]
    assert len(conn_upserts) >= 1
    saved = conn_upserts[-1]
    assert saved["status"] == "PENDING_QR"
    assert saved["credential_ref"] == "env://EVOLUTION_API_KEY"
    assert saved["connected_at"] is None
    assert "raw-secret-never-store" not in str(saved)


@pytest.mark.asyncio
async def test_p0_03_single_writer_public_orders_removed_from_core(monkeypatch):
    # Ensure Core transaction_dispatcher NEVER touches supabase orders table
    import json
    import httpx
    from app.services.whatsapp.transaction_dispatcher import derive_canonical_order_uuid

    mock_sb = MagicMock()
    mock_sb.table.side_effect = AssertionError("Core MUST NOT write to Supabase tables directly")
    tenant_uuid = "11111111-1111-4111-8111-111111111111"
    expected_order_id = derive_canonical_order_uuid(tenant_uuid, "INV-TEST-001")
    assert expected_order_id == derive_canonical_order_uuid(tenant_uuid, "INV-TEST-001")

    monkeypatch.setenv("BOONTRACK_INBOX_INTERNAL_URL", "http://inbox.internal.local")
    monkeypatch.setenv("INTER_SERVICE_SHARED_SECRET", "test-secret-key-for-p0-03")

    captured_payload = {}

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content.decode("utf-8"))
        captured_payload.update(sent)
        return httpx.Response(
            201,
            json={
                "success": True,
                "tenant_id": sent["tenant_id"],
                "order_id": sent["order_id"],
                "status": "PENDING",
                "idempotent": False,
            },
        )

    transport = httpx.MockTransport(_mock_handler)
    real_async_client = httpx.AsyncClient

    def _client_factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    with patch("app.services.whatsapp_service.get_supabase", return_value=mock_sb), \
         patch("app.services.whatsapp.evolution_security.resolve_canonical_tenant_record", return_value={"id": tenant_uuid, "slug": "toko-a"}), \
         patch("httpx.AsyncClient", side_effect=_client_factory):
        res = await dispatch_universal_transaction_webhook(
            tenant_slug="toko-a",
            invoice={
                "external_id": "INV-TEST-001",
                "product_id": "22222222-2222-4222-8222-222222222222",
                "amount": 50000,
                "product_name": "Produk A",
                "provider": "native_qris",
            },
            buyer_name="Budi",
            buyer_phone="628123456789",
            gateway_channel="unofficial_evolution",
        )
        assert captured_payload["order_id"] == expected_order_id
        assert captured_payload["tenant_id"] == tenant_uuid
        assert captured_payload["payment"]["provider"] == "native_qris"
        assert res["success"] is True
        assert res["order_id"] == expected_order_id
        assert res["tenant_id"] == tenant_uuid
        assert res["status"] == "PENDING"
        assert res["idempotent"] is False
    mock_sb.table.assert_not_called()

    # Source invariant check on both files named in P0-03
    repo_root = pathlib.Path(__file__).resolve().parent.parent
    dispatcher_src = (repo_root / "app/services/whatsapp/transaction_dispatcher.py").read_text(encoding="utf-8")
    gateway_src = (repo_root / "app/routes/whatsapp_gateway_routes.py").read_text(encoding="utf-8")
    assert 'table("orders")' not in dispatcher_src
    assert "table('orders')" not in dispatcher_src
    assert 'table("orders")' not in gateway_src
    assert "table('orders')" not in gateway_src


@pytest.mark.asyncio
async def test_cas_cleanup_worker_expires_pending_qr_and_never_deletes_connected():
    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    expired_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    connected_id = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    raced_id = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"

    rows = {
        expired_id: {
            "id": expired_id,
            "tenant_id": TENANT_A_UUID,
            "tenant_slug": "toko-a",
            "instance_name": f"bt_{TENANT_A_UUID}",
            "provider": "EVOLUTION",
            "status": "PENDING_QR",
            "is_connected": False,
            "connected_at": None,
            "qr_expires_at": (now - timedelta(minutes=2)).isoformat(),
            "cleanup_lease_until": None,
            "cleanup_lease_owner": None,
        },
        # Connected session even with old qr_expires_at must NEVER be touched
        connected_id: {
            "id": connected_id,
            "tenant_id": TENANT_B_UUID,
            "tenant_slug": "toko-b",
            "instance_name": f"bt_{TENANT_B_UUID}",
            "provider": "EVOLUTION",
            "status": "CONNECTED",
            "is_connected": True,
            "connected_at": (now - timedelta(hours=1)).isoformat(),
            "qr_expires_at": (now - timedelta(hours=2)).isoformat(),
            "cleanup_lease_until": None,
            "cleanup_lease_owner": None,
        },
        # Race condition row: initially PENDING_QR at candidate scan, but webhook sets CONNECTED before Phase 2 re-check
        raced_id: {
            "id": raced_id,
            "tenant_id": "33333333-3333-4333-8333-333333333333",
            "tenant_slug": "toko-c",
            "instance_name": "bt_33333333-3333-4333-8333-333333333333",
            "provider": "EVOLUTION",
            "status": "PENDING_QR",
            "is_connected": False,
            "connected_at": None,
            "qr_expires_at": (now - timedelta(seconds=30)).isoformat(),
            "cleanup_lease_until": None,
            "cleanup_lease_owner": None,
        },
    }

    select_reads_for_race = {"count": 0}

    class CasFakeTable:
        def __init__(self):
            self._op = "select"
            self._eqs = {}
            self._null_checks = set()
            self._lte = {}
            self._payload = None

        def select(self, *_args):
            self._op = "select"
            return self

        def update(self, payload):
            self._op = "update"
            self._payload = dict(payload)
            return self

        def eq(self, col, val):
            self._eqs[col] = val
            return self

        def is_(self, col, val):
            if val == "null":
                self._null_checks.add(col)
            return self

        def lte(self, col, val):
            self._lte[col] = val
            return self

        def limit(self, *_args):
            return self

        def _matches(self, r):
            for col, val in self._eqs.items():
                if r.get(col) != val:
                    return False
            for col in self._null_checks:
                if r.get(col) is not None:
                    return False
            for col, val in self._lte.items():
                rv = r.get(col)
                if not rv or rv > val:
                    return False
            return True

        def execute(self):
            if self._op == "select":
                matched = [dict(r) for r in rows.values() if self._matches(r)]
                # Simulate race condition: right after raced_id lease claim, webhook transitions raced_id to CONNECTED
                if self._eqs.get("id") == raced_id:
                    select_reads_for_race["count"] += 1
                    rows[raced_id]["status"] = "CONNECTED"
                    rows[raced_id]["is_connected"] = True
                    rows[raced_id]["connected_at"] = now.isoformat()
                    matched = [dict(rows[raced_id])]
                return SimpleNamespace(data=matched)

            updated = []
            for r in rows.values():
                if self._matches(r):
                    r.update(self._payload)
                    updated.append(dict(r))
            return SimpleNamespace(data=updated)

    class FakeSb:
        def rpc(self, *_args, **_kwargs):
            raise RuntimeError("Force Python CAS fallback path")

        def table(self, _name):
            return CasFakeTable()

    deleted_instances = []

    class FakeHttpClient:
        async def delete(self, url, headers=None):
            deleted_instances.append(url)
            return SimpleNamespace(status_code=200)

    summary = await run_pending_qr_cleanup_cycle(
        supabase_client=FakeSb(),
        evolution_base_url="https://staging-evo.boontrack.test",
        evolution_api_key="evo-test-key",
        now_dt=now,
        lease_owner="worker-test-1",
        http_client=FakeHttpClient(),
    )

    assert summary["claimed"] == 2
    assert summary["cleaned"] == 1
    assert summary["aborted_cas"] == 1

    # B04 Soft-Expire / Deferred Cleanup: expired row marked EXPIRED with ZERO unfenced remote DELETE
    assert len(deleted_instances) == 0
    assert summary["remote_deleted"] == 0
    assert summary["mode"] == "SOFT_EXPIRE_DEFERRED"
    assert rows[expired_id]["status"] == "EXPIRED"

    # Both pre-existing CONNECTED and raced-to-CONNECTED instances were NEVER deleted and remain CONNECTED!
    assert rows[connected_id]["status"] == "CONNECTED"
    assert rows[connected_id]["is_connected"] is True
    assert rows[raced_id]["status"] == "CONNECTED"
    assert rows[raced_id]["is_connected"] is True
    assert all(f"bt_{TENANT_B_UUID}" not in u and "bt_3333" not in u for u in deleted_instances)
@pytest.mark.asyncio
async def test_b02_reservation_first_before_instance_create(monkeypatch):
    # B02: Core MUST persist PENDING_QR to DB strictly BEFORE POST /instance/create and fail closed if DB write fails.
    from app.services.whatsapp.evolution import get_or_create_evolution_session

    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("EVOLUTION_API_URL", "https://staging-evo.boontrack.test")
    monkeypatch.setenv("EVOLUTION_API_KEY", "raw-evo-api-key")
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "dedicated-webhook-secret-b02")
    monkeypatch.setenv("BOONTRACK_INBOX_PUBLIC_URL", "https://inbox.boontrack.test")

    timeline = []
    sb = _make_fake_supabase_for_connect(has_consent=True)
    orig_table = sb.table.side_effect

    def tracked_table(name):
        qb = orig_table(name)
        orig_exec = qb.execute

        def wrapped_exec():
            if qb._op == "upsert" and name == "whatsapp_connections":
                timeline.append(f"db:upsert:{qb._payload.get('status')}")
            return orig_exec()

        qb.execute = wrapped_exec
        return qb

    sb.table.side_effect = tracked_table

    class TrackingClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **_kwargs):
            if "/instance/connectionState/" in url:
                return SimpleNamespace(status_code=404, json=lambda: {})
            if "/webhook/find/" in url:
                timeline.append("http:webhook_find")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "enabled": True,
                        "url": f"https://inbox.boontrack.test/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
                        "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                        "headers": {"x-evolution-webhook-secret": "dedicated-webhook-secret-b02"},
                    },
                )
            if "/webhook/find/" in url:
                timeline.append("http:webhook_find")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "enabled": True,
                        "url": f"https://inbox.boontrack.test/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
                        "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                        "headers": {"x-evolution-webhook-secret": "dedicated-webhook-secret-b02"},
                    },
                )
            if "/webhook/find/" in url:
                timeline.append("http:webhook_find")
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "enabled": True,
                        "url": f"https://inbox.boontrack.test/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
                        "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                        "headers": {"x-evolution-webhook-secret": "dedicated-webhook-secret-b02"},
                    },
                )
            if "/instance/connect/" in url:
                timeline.append("http:connect")
                return SimpleNamespace(status_code=200, json=lambda: {"base64": "ZmFrZV9xcg==", "code": "2@qr"})
            return SimpleNamespace(status_code=404, json=lambda: {})

        async def post(self, url, **kwargs):
            if "/instance/create" in url:
                timeline.append("http:create")
                assert kwargs["json"]["webhook"]["headers"]["x-evolution-webhook-secret"] == "dedicated-webhook-secret-b02"
            return SimpleNamespace(status_code=201, json=lambda: {})

    with patch("app.services.whatsapp_service.get_supabase", return_value=sb), patch(
        "httpx.AsyncClient", lambda *a, **k: TrackingClient()
    ):
        res = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert res["success"] is True

    assert "db:upsert:PENDING_QR" in timeline
    assert "http:create" in timeline
    assert timeline.index("db:upsert:PENDING_QR") < timeline.index("http:create")

    create_hits = []

    class FailingSb:
        def table(self, name):
            qb = _make_fake_supabase_for_connect(has_consent=True).table(name)
            orig_exec = qb.execute

            def fail_on_upsert():
                if qb._op == "upsert" and name == "whatsapp_connections":
                    raise RuntimeError("db write failed")
                return orig_exec()

            qb.execute = fail_on_upsert
            return qb

    class CountingClient(TrackingClient):
        async def post(self, url, **kwargs):
            if "/instance/create" in url:
                create_hits.append(url)
            return SimpleNamespace(status_code=201, json=lambda: {})

    with patch("app.services.whatsapp_service.get_supabase", return_value=FailingSb()), patch(
        "httpx.AsyncClient", lambda *a, **k: CountingClient()
    ):
        res_fail = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert res_fail["success"] is False
        assert res_fail["status_code"] == 503
        assert res_fail["code"] == "RESERVATION_FAILED"
        assert len(create_hits) == 0


@pytest.mark.asyncio
async def test_b03_webhook_config_fail_closed_before_instance_create(monkeypatch):
    # B03: Missing callback URL or EVOLUTION_WEBHOOK_SECRET must fail closed BEFORE /instance/create.
    from app.services.whatsapp.evolution import get_or_create_evolution_session

    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("EVOLUTION_API_URL", "https://staging-evo.boontrack.test")
    monkeypatch.setenv("EVOLUTION_API_KEY", "evo-api-key-only")
    monkeypatch.delenv("EVOLUTION_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("BOONTRACK_INBOX_PUBLIC_URL", "https://inbox.boontrack.test")

    create_calls = []

    class NoCreateClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, **_kwargs):
            return SimpleNamespace(status_code=404, json=lambda: {})

        async def post(self, url, **kwargs):
            create_calls.append(url)
            return SimpleNamespace(status_code=201, json=lambda: {})

    sb = _make_fake_supabase_for_connect(has_consent=True)
    with patch("app.services.whatsapp_service.get_supabase", return_value=sb), patch(
        "httpx.AsyncClient", lambda *a, **k: NoCreateClient()
    ):
        r_no_secret = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert r_no_secret["success"] is False
        assert r_no_secret["status_code"] == 503
        assert r_no_secret["code"] == "WEBHOOK_SECRET_UNCONFIGURED"
        assert len(create_calls) == 0

    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "dedicated-webhook-secret-b03")
    monkeypatch.delenv("BOONTRACK_INBOX_PUBLIC_URL", raising=False)
    monkeypatch.delenv("INBOX_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("NEXT_PUBLIC_APP_URL", raising=False)
    monkeypatch.delenv("APP_URL", raising=False)
    with patch("app.services.whatsapp_service.get_supabase", return_value=sb), patch(
        "httpx.AsyncClient", lambda *a, **k: NoCreateClient()
    ):
        r_no_url = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
        assert r_no_url["success"] is False
        assert r_no_url["status_code"] == 503
        assert r_no_url["code"] == "WEBHOOK_CALLBACK_URL_UNCONFIGURED"
        assert len(create_calls) == 0


@pytest.mark.asyncio
async def test_b04_cleanup_worker_aborts_before_remote_delete_on_live_open_or_lost_fence():
    # B04: Anti-TOCTOU fencing aborts BEFORE remote DELETE if provider reports open OR DB pre-delete CAS fails.
    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    live_open_id = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    rows = {
        live_open_id: {
            "id": live_open_id,
            "tenant_id": TENANT_A_UUID,
            "tenant_slug": "toko-a",
            "instance_name": f"bt_{TENANT_A_UUID}",
            "provider": "EVOLUTION",
            "status": "PENDING_QR",
            "is_connected": False,
            "connected_at": None,
            "qr_expires_at": (now - timedelta(minutes=2)).isoformat(),
            "cleanup_lease_until": None,
            "cleanup_lease_owner": None,
        }
    }

    class MinimalTable:
        def __init__(self):
            self._op = "select"
            self._eqs = {}
            self._payload = None

        def select(self, *_a):
            self._op = "select"
            return self

        def update(self, payload):
            self._op = "update"
            self._payload = dict(payload)
            return self

        def eq(self, col, val):
            self._eqs[col] = val
            return self

        def is_(self, *_a):
            return self

        def lte(self, *_a):
            return self

        def limit(self, *_a):
            return self

        def execute(self):
            matched = [r for r in rows.values() if all(r.get(k) == v for k, v in self._eqs.items())]
            if self._op == "select":
                return SimpleNamespace(data=[dict(r) for r in matched])
            out = []
            for r in matched:
                r.update(self._payload)
                out.append(dict(r))
            return SimpleNamespace(data=out)

    class FakeSb:
        def rpc(self, *_a, **_k):
            raise RuntimeError("use python cas")

        def table(self, _n):
            return MinimalTable()

    deleted = []

    class LiveOpenHttp:
        async def get(self, url, headers=None):
            return SimpleNamespace(status_code=200, json=lambda: {"instance": {"state": "open"}})

        async def delete(self, url, headers=None):
            deleted.append(url)
            return SimpleNamespace(status_code=200)

    summary = await run_pending_qr_cleanup_cycle(
        supabase_client=FakeSb(),
        evolution_base_url="https://staging-evo.boontrack.test",
        evolution_api_key="evo-key",
        now_dt=now,
        lease_owner="worker-b04",
        http_client=LiveOpenHttp(),
    )
    assert summary["claimed"] == 1
    assert summary["cleaned"] == 0
    assert summary["aborted_cas"] == 1
    assert len(deleted) == 0


def test_b06_core_get_status_and_connect_are_strictly_readonly(monkeypatch):
    # B06: GET /config/status and GET /sessions/{slug}/connect NEVER mutate DB or call get_or_create_evolution_session.
    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("INTERNAL_API_SECRET", "internal-test-secret-minimum-32-chars")
    headers = {"x-internal-secret": "internal-test-secret-minimum-32-chars"}

    with patch(
        "app.services.whatsapp.evolution_security.resolve_canonical_tenant_record",
        return_value={"id": TENANT_A_UUID, "slug": "toko-a", "tier": "PRO_SCALE", "status": "active", "metadata": {}},
    ), patch(
        "app.routes.whatsapp_control.get_or_create_evolution_session",
        side_effect=AssertionError("GET /status MUST NOT call get_or_create_evolution_session"),
    ), patch(
        "app.routes.whatsapp_control.get_evolution_session_status_readonly",
        new_callable=AsyncMock,
        return_value={"success": True, "status": "DISCONNECTED", "read_only": True},
    ):
        r_status = client.get("/api/v1/whatsapp/config/status?tenant=toko-a", headers=headers)
        assert r_status.status_code == 200
        assert r_status.json()["status"] == "DISCONNECTED"

        r_status_mut = client.get("/api/v1/whatsapp/config/status?tenant=toko-a&force=true", headers=headers)
        assert r_status_mut.status_code == 405

    with patch(
        "app.services.whatsapp.evolution_security.resolve_canonical_tenant_record",
        return_value={"id": TENANT_A_UUID, "slug": "toko-a", "tier": "PRO_SCALE", "status": "active", "metadata": {}},
    ), patch(
        "app.routes.whatsapp_gateway_routes.execute_connect_growth_session",
        side_effect=AssertionError("GET /connect MUST NOT invoke execute_connect_growth_session"),
    ), patch(
        "app.routes.whatsapp_gateway_routes.get_evolution_session_status_readonly",
        new_callable=AsyncMock,
        return_value={"success": True, "status": "DISCONNECTED", "read_only": True, "tenant_slug": "toko-a"},
    ):
        r_get = client.get("/api/v1/whatsapp/sessions/toko-a/connect", headers=headers)
        assert r_get.status_code == 200
        assert r_get.json()["read_only"] is True

        r_get_action = client.get("/api/v1/whatsapp/sessions/toko-a/connect?action=reconnect", headers=headers)
        assert r_get_action.status_code == 405
def test_b07_core_evolution_webhook_routes_retired_410_and_no_parallel_consumer(monkeypatch):
    # B07: Authenticated Evolution webhooks hitting Core return 410 Gone and NEVER invoke parallel consumer.
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "real-webhook-secret-b07")

    with patch(
        "app.routes.whatsapp_gateway_routes.process_evolution_webhook_payload",
        side_effect=AssertionError("Core HTTP webhook MUST NOT invoke parallel consumer"),
    ):
        r1 = client.post(
            f"/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
            headers={"x-evolution-webhook-secret": "real-webhook-secret-b07"},
            json={"event": "messages.upsert", "instance": f"bt_{TENANT_A_UUID}", "data": {}},
        )
        assert r1.status_code == 410
        assert r1.json()["code"] == "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL"
        assert r1.headers.get("Deprecation") == "true"

        r2 = client.post(
            "/api/v1/whatsapp/webhook/evolution",
            headers={"x-evolution-webhook-secret": "real-webhook-secret-b07"},
            json={"event": "connection.update", "instance": f"bt_{TENANT_A_UUID}", "data": {"state": "open"}},
        )
        assert r2.status_code == 410
        assert r2.json()["code"] == "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL"


def test_b09_entitlement_rejects_malformed_expiry_and_consent_requires_canonical_audit_log():
    # B09: Malformed expiry timestamp fails closed AND consent requires canonical whatsapp_consent_audit_logs row.
    from app.services.whatsapp.evolution_security import (
        has_valid_non_waba_consent,
        validate_tenant_entitlement_for_evolution,
    )

    ok_bad, code_bad, _ = validate_tenant_entitlement_for_evolution(
        {
            "id": TENANT_A_UUID,
            "slug": "toko-a",
            "tier": "PRO_SCALE",
            "status": "active",
            "subscription_ends_at": "malformed-not-iso-ts",
            "metadata": {},
        }
    )
    assert ok_bad is False
    assert code_bad == "ENTITLEMENT_EXPIRY_MALFORMED"

    class OnlyConnConsentTable:
        def __init__(self, table_name):
            self.table_name = table_name

        def select(self, *_a):
            return self

        def eq(self, *_a):
            return self

        def order(self, *_a, **_k):
            return self

        def limit(self, *_a):
            return self

        def execute(self):
            if self.table_name == "whatsapp_consent_audit_logs":
                return SimpleNamespace(data=[])
            if self.table_name == "whatsapp_connections":
                return SimpleNamespace(
                    data=[{"consent_version": "non_waba_qr_v1", "consent_accepted_at": "2026-12-11T00:00:00Z"}]
                )
            return SimpleNamespace(data=[])

    class FakeSbNoAudit:
        def table(self, name):
            return OnlyConnConsentTable(name)

    assert has_valid_non_waba_consent(TENANT_A_UUID, supabase_client=FakeSbNoAudit()) is False

    class MalformedAuditTable(OnlyConnConsentTable):
        def execute(self):
            if self.table_name == "whatsapp_consent_audit_logs":
                return SimpleNamespace(
                    data=[{"id": "a1", "consent_version": "non_waba_qr_v1", "accepted_at": "not-a-timestamp"}]
                )
            return SimpleNamespace(data=[])

    class FakeSbMalformedAudit:
        def table(self, name):
            return MalformedAuditTable(name)

    assert has_valid_non_waba_consent(TENANT_A_UUID, supabase_client=FakeSbMalformedAudit()) is False
@pytest.mark.asyncio
async def test_b03_webhook_setup_4xx_5xx_network_error_and_readback_mismatch_block_qr(monkeypatch):
    # B03: Provider 4xx/5xx, network exception, or read-back mismatch MUST fail closed and NEVER return QR.
    from app.services.whatsapp.evolution import get_or_create_evolution_session

    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("EVOLUTION_API_URL", "https://staging-evo.boontrack.test")
    monkeypatch.setenv("EVOLUTION_API_KEY", "evo-api-key-only")
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "dedicated-webhook-secret-b03-strict")
    monkeypatch.setenv("BOONTRACK_INBOX_PUBLIC_URL", "https://inbox.boontrack.test")

    sb = _make_fake_supabase_for_connect(has_consent=True)

    def _run_case(mode: str):
        connect_hits = []

        class FaultyWebhookClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def get(self, url, **_kwargs):
                if "/instance/connectionState/" in url:
                    return SimpleNamespace(status_code=404, json=lambda: {})
                if "/webhook/find/" in url:
                    if mode == "find_net_err":
                        raise RuntimeError("readback timeout")
                    if mode == "find_mismatch_url":
                        return SimpleNamespace(
                            status_code=200,
                            json=lambda: {
                                "enabled": True,
                                "url": "https://evil.example.com/hook",
                                "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                                "headers": {"x-evolution-webhook-secret": "dedicated-webhook-secret-b03-strict"},
                            },
                        )
                    if mode == "find_mismatch_secret":
                        return SimpleNamespace(
                            status_code=200,
                            json=lambda: {
                                "enabled": True,
                                "url": f"https://inbox.boontrack.test/api/v1/whatsapp/webhook/evolution/bt_{TENANT_A_UUID}",
                                "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
                                "headers": {"x-evolution-webhook-secret": "wrong-secret"},
                            },
                        )
                    return SimpleNamespace(status_code=500, json=lambda: {})
                if "/instance/connect/" in url:
                    connect_hits.append(url)
                    return SimpleNamespace(status_code=200, json=lambda: {"base64": "SHOULD_NEVER_RETURN", "code": "2@qr"})
                return SimpleNamespace(status_code=404, json=lambda: {})

            async def post(self, url, **_kwargs):
                if "/instance/create" in url:
                    return SimpleNamespace(status_code=201, json=lambda: {})
                if "/webhook/set/" in url:
                    if mode == "set_500":
                        return SimpleNamespace(status_code=500, json=lambda: {})
                    if mode == "set_400":
                        return SimpleNamespace(status_code=400, json=lambda: {})
                    if mode == "set_net_err":
                        raise RuntimeError("network disconnect")
                    return SimpleNamespace(status_code=200, json=lambda: {"ok": True})
                return SimpleNamespace(status_code=200, json=lambda: {})

        return FaultyWebhookClient, connect_hits

    for mode, expected_code in (
        ("set_500", "WEBHOOK_SETUP_FAILED"),
        ("set_400", "WEBHOOK_SETUP_FAILED"),
        ("set_net_err", "WEBHOOK_SETUP_FAILED"),
        ("find_net_err", "WEBHOOK_READBACK_FAILED"),
        ("find_mismatch_url", "WEBHOOK_READBACK_MISMATCH"),
        ("find_mismatch_secret", "WEBHOOK_READBACK_MISMATCH"),
    ):
        client_cls, connect_hits = _run_case(mode)
        with patch("app.services.whatsapp_service.get_supabase", return_value=sb), patch(
            "httpx.AsyncClient", lambda *a, **k: client_cls()
        ):
            res = await get_or_create_evolution_session("toko-a", tenant_id=TENANT_A_UUID)
            assert res["success"] is False, f"mode={mode} should fail closed"
            assert res["status_code"] == 503
            assert res["code"] == expected_code
            assert not res.get("base64")
            assert not res.get("qr_image")
            assert len(connect_hits) == 0


@pytest.mark.asyncio
async def test_b04_barrier_after_cas_connection_flips_open_never_deletes_remote():
    # B04 Barrier Test: Pauses strictly AFTER DB CAS PENDING_QR->EXPIRED, simulates user scanning QR
    # (provider flips to 'open' and Inbox webhook sets DB CONNECTED), and proves ZERO remote DELETE occurs.
    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    raced_post_cas_id = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    rows = {
        raced_post_cas_id: {
            "id": raced_post_cas_id,
            "tenant_id": TENANT_A_UUID,
            "tenant_slug": "toko-a",
            "instance_name": f"bt_{TENANT_A_UUID}",
            "provider": "EVOLUTION",
            "status": "PENDING_QR",
            "is_connected": False,
            "connected_at": None,
            "qr_expires_at": (now - timedelta(minutes=2)).isoformat(),
            "cleanup_lease_until": None,
            "cleanup_lease_owner": None,
        }
    }
    provider_state = {"state": "close"}
    deleted_calls = []

    class BarrierTable:
        def __init__(self):
            self._op = "select"
            self._eqs = {}
            self._nulls = set()
            self._payload = None

        def select(self, *_a):
            self._op = "select"
            return self

        def update(self, payload):
            self._op = "update"
            self._payload = dict(payload)
            return self

        def eq(self, col, val):
            self._eqs[col] = val
            return self

        def is_(self, col, val):
            if val == "null":
                self._nulls.add(col)
            return self

        def lte(self, *_a):
            return self

        def limit(self, *_a):
            return self

        def _matches(self, r):
            for k, v in self._eqs.items():
                if r.get(k) != v:
                    return False
            for col in self._nulls:
                if r.get(col) is not None:
                    return False
            return True

        def execute(self):
            matched = [r for r in rows.values() if self._matches(r)]
            if self._op == "select":
                return SimpleNamespace(data=[dict(r) for r in matched])
            out = []
            for r in matched:
                r.update(self._payload)
                out.append(dict(r))
            return SimpleNamespace(data=out)

    class FakeSb:
        def rpc(self, *_a, **_k):
            raise RuntimeError("use python cas")

        def table(self, _n):
            return BarrierTable()

    class SpyHttpClient:
        async def get(self, url, headers=None):
            return SimpleNamespace(status_code=200, json=lambda: {"instance": {"state": provider_state["state"]}})

        async def delete(self, url, headers=None):
            deleted_calls.append(url)
            return SimpleNamespace(status_code=200)

    barrier_triggered = {"count": 0}

    async def flip_open_right_after_cas(_row):
        barrier_triggered["count"] += 1
        provider_state["state"] = "open"
        rows[raced_post_cas_id]["status"] = "CONNECTED"
        rows[raced_post_cas_id]["is_connected"] = True
        rows[raced_post_cas_id]["connected_at"] = now.isoformat()
        rows[raced_post_cas_id]["cleanup_lease_owner"] = None
        rows[raced_post_cas_id]["cleanup_lease_until"] = None

    summary = await run_pending_qr_cleanup_cycle(
        supabase_client=FakeSb(),
        evolution_base_url="https://staging-evo.boontrack.test",
        evolution_api_key="evo-key",
        now_dt=now,
        lease_owner="worker-barrier-b04",
        http_client=SpyHttpClient(),
        post_cas_barrier=flip_open_right_after_cas,
    )

    assert barrier_triggered["count"] == 1
    assert summary["mode"] == "SOFT_EXPIRE_DEFERRED"
    assert summary["remote_deleted"] == 0
    assert len(deleted_calls) == 0
    assert rows[raced_post_cas_id]["status"] == "CONNECTED"
    assert rows[raced_post_cas_id]["is_connected"] is True
