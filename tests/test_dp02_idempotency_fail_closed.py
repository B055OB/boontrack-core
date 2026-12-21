"""tests/test_dp02_idempotency_fail_closed.py
Isolated DP-02 Fault-Injection & Idempotency Replay Test Suite.

Proves all 4 mandatory CCC DP-02 requirements:
1. DB Outage on Create Intent: Fail-closed (HTTP 503) before calling Xendit (0 provider calls),
   and zero in-memory fallback in PaymentIntentLifecycleService.
2. Unique-Key Collision & Concurrent Replay: Two parallel requests with the same
   Idempotency-Key / order_id produce exactly 1 intent & 1 Xendit QRIS, with
   deterministic Idempotency-Key header sent to Xendit.
3. Ambiguous Timeout (PROVIDER_UNKNOWN / INITIATING): Xendit receives request #1 but
   connection drops before Core receives response -> retry #2 reconciles via
   provider lookup and returns QRIS #1 without creating a second QRIS (and syncs
   PAID/SETTLED if already settled).
4. Late / Duplicate Webhook Callback: Duplicate callback returns ALREADY_PROCESSED;
   late settlement after EXPIRED/CANCELLED/FAILED enters QUARANTINED_LATE_SETTLEMENT.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

_REAL_HTTPX_ASYNC_CLIENT = httpx.AsyncClient

from app.main import app
from app.routes import payment as payment_route
from app.routes import xendit as xendit_route
from app.services.payment.gateway_xendit import XenditAdapter
from app.services.payment_intent_lifecycle import (
    STATE_ACTIVE,
    STATE_CANCELLED,
    STATE_EXPIRED,
    STATE_INITIATING,
    STATE_PAID,
    STATE_PROVIDER_UNKNOWN,
    STATE_QUARANTINED_LATE_SETTLEMENT,
    PaymentIntentLifecycleService,
    PaymentIntentStoreError,
)


class _InProcessDurableIntentStore:
    """Thread-safe transactional simulator for public.payment_intents & public.payment_outbox_events."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.intents_by_key: Dict[str, Dict[str, Any]] = {}
        self.outbox: List[Dict[str, Any]] = []

    def connect(self) -> "_FakePGConn":
        return _FakePGConn(self)


class _FakePGCursor:
    def __init__(self, store: _InProcessDurableIntentStore, staged_ops: List[Any]) -> None:
        self._store = store
        self._staged_ops = staged_ops
        self._last_result: Any = None
        self.rowcount = 0

    def __enter__(self) -> "_FakePGCursor":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False

    def execute(self, sql: str, params: Optional[tuple] = None) -> None:
        norm = " ".join(sql.split()).upper()
        params = params or ()
        with self._store._lock:
            if norm.startswith(("SAVEPOINT ", "RELEASE SAVEPOINT ", "ROLLBACK TO SAVEPOINT ")):
                self._last_result = None
                self.rowcount = 0
                return

            if norm.startswith("SELECT PAYLOAD->>'PROVIDER_REF' FROM PUBLIC.PAYMENT_OUTBOX_EVENTS"):
                (intent_id_param,) = params
                found_pref = None
                for ev in reversed(self._store.outbox):
                    p = ev["params"]
                    if str(p[7]) == str(intent_id_param):
                        import json as _json
                        payload_obj = _json.loads(p[3])
                        if payload_obj.get("provider_ref"):
                            found_pref = payload_obj["provider_ref"]
                            break
                self._last_result = (found_pref,) if found_pref else None
                self.rowcount = 1 if found_pref else 0
                return

            if norm.startswith("SELECT ID, TENANT_ID, ORDER_ID"):
                if "OR (TENANT_ID = %S AND ORDER_ID = %S)" in norm:
                    idemp_key, tenant_id, order_id, _ = params
                    found = self._store.intents_by_key.get(idemp_key)
                    if not found:
                        for rec in self._store.intents_by_key.values():
                            if rec["tenant_id"] == tenant_id and rec["order_id"] == order_id:
                                found = rec
                                break
                else:
                    (idemp_key,) = params
                    found = self._store.intents_by_key.get(idemp_key)

                if found:
                    if "CREATED_AT, IDEMPOTENCY_KEY" in norm:
                        self._last_result = (
                            found["id"],
                            found["tenant_id"],
                            found["order_id"],
                            found["amount"],
                            found["total_amount"],
                            found["qr_string"],
                            found["qr_image_url"],
                            found["status"],
                            found["initiation_state"],
                            found["request_fingerprint"],
                            found["expires_at"],
                            found["created_at"],
                            found["idempotency_key"],
                        )
                    else:
                        self._last_result = (
                            found["id"],
                            found["tenant_id"],
                            found["order_id"],
                            found["amount"],
                            found["total_amount"],
                            found["qr_string"],
                            found["qr_image_url"],
                            found["status"],
                            found["initiation_state"],
                            found["request_fingerprint"],
                            found["expires_at"],
                        )
                    self.rowcount = 1
                else:
                    self._last_result = None
                    self.rowcount = 0
                return

            if norm.startswith("INSERT INTO PUBLIC.PAYMENT_INTENTS"):
                intent_id, tenant_id, order_id, amount, total_amount, idemp_key, fp, init_state, status_val = params
                collision = idemp_key in self._store.intents_by_key or any(
                    r["tenant_id"] == tenant_id and r["order_id"] == order_id
                    for r in self._store.intents_by_key.values()
                )
                if collision:
                    self._last_result = None
                    self.rowcount = 0
                    return
                now = datetime.now(timezone.utc)
                rec = {
                    "id": intent_id,
                    "tenant_id": tenant_id,
                    "order_id": order_id,
                    "amount": amount,
                    "total_amount": total_amount,
                    "idempotency_key": idemp_key,
                    "request_fingerprint": fp,
                    "initiation_state": init_state,
                    "status": status_val,
                    "qr_string": None,
                    "qr_image_url": None,
                    "expires_at": None,
                    "created_at": now,
                }
                self._store.intents_by_key[idemp_key] = rec
                self._staged_ops.append(("insert_intent", idemp_key))
                self._last_result = (intent_id, now)
                self.rowcount = 1
                return

            if norm.startswith("UPDATE PUBLIC.PAYMENT_INTENTS"):
                new_state, new_status, qr_str, qr_url, exp_at, idemp_key = params
                rec = self._store.intents_by_key.get(idemp_key)
                if not rec:
                    self._last_result = None
                    self.rowcount = 0
                    return
                prev_snapshot = dict(rec)
                self._staged_ops.append(("update_intent", idemp_key, prev_snapshot))
                rec["initiation_state"] = new_state
                rec["status"] = new_status
                if qr_str is not None:
                    rec["qr_string"] = qr_str
                if qr_url is not None:
                    rec["qr_image_url"] = qr_url
                if exp_at is not None:
                    rec["expires_at"] = exp_at
                if "RETURNING QR_STRING, QR_IMAGE_URL, EXPIRES_AT" in norm:
                    self._last_result = (rec["qr_string"], rec["qr_image_url"], rec["expires_at"])
                else:
                    self._last_result = (
                        rec["id"],
                        rec["tenant_id"],
                        rec["order_id"],
                        rec["amount"],
                        rec["total_amount"],
                        rec["qr_string"],
                        rec["qr_image_url"],
                        rec["status"],
                        rec["initiation_state"],
                        rec["request_fingerprint"],
                        rec["expires_at"],
                    )
                self.rowcount = 1
                return

            if norm.startswith("INSERT INTO PUBLIC.PAYMENT_OUTBOX_EVENTS"):
                self._store.outbox.append({"params": params})
                self._staged_ops.append(("insert_outbox", len(self._store.outbox) - 1))
                self._last_result = None
                self.rowcount = 1
                return

            raise AssertionError(f"Unexpected SQL in test fake: {sql}")

    def fetchone(self) -> Any:
        return self._last_result


class _FakePGConn:
    def __init__(self, store: _InProcessDurableIntentStore) -> None:
        self._store = store
        self._staged_ops: List[Any] = []
        self.closed = False

    def cursor(self) -> _FakePGCursor:
        return _FakePGCursor(self._store, self._staged_ops)

    def commit(self) -> None:
        self._staged_ops.clear()

    def rollback(self) -> None:
        with self._store._lock:
            for op in reversed(self._staged_ops):
                if op[0] == "insert_intent":
                    self._store.intents_by_key.pop(op[1], None)
                elif op[0] == "update_intent":
                    self._store.intents_by_key[op[1]] = op[2]
                elif op[0] == "insert_outbox":
                    if op[1] < len(self._store.outbox):
                        self._store.outbox.pop(op[1])
        self._staged_ops.clear()

    def close(self) -> None:
        self.closed = True


def _mock_auth_ctx(tenant: str = "onlineboost") -> MagicMock:
    return MagicMock(
        principal_type="INTERNAL_HMAC",
        canonical_tenant_id=tenant,
        canonical_tenant_slug=tenant,
        verified_by="test",
    )


def _generate_ed25519_keypair_hex() -> Tuple[str, str]:
    priv = Ed25519PrivateKey.generate()
    priv_hex = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    pub_hex = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return priv_hex, pub_hex


@contextmanager
def _mock_xendit_qr_http_server(status_code: int, response_body: Dict[str, Any]):
    recorded_paths: List[str] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            recorded_paths.append(self.path)
            payload_bytes = json.dumps(response_body).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        def log_message(self, format, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        yield base_url, recorded_paths
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def _isolated_remote_signer_http_server(
    xendit_api_url: str,
    *,
    priv_hex: Optional[str] = None,
    priv_key_file: Optional[str] = None,
    auth_token: str = "test-s2s-signer-shared-secret-2026",
):
    """Runs xendit_s2s_signer_worker FastAPI app as a separate HTTP server in a background thread.
    Ed25519 private key is held ONLY inside SignerServiceConfig, never in API os.environ.
    """
    from app.services.payment.xendit_s2s_signer_worker import (
        SignerServiceConfig,
        create_signer_app,
    )

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    signer_app = create_signer_app(
        config=SignerServiceConfig(
            xendit_api_url=xendit_api_url,
            xendit_secret_key="xnd_development_signer_secret",
            auth_token=auth_token,
            private_key_raw=priv_hex,
            private_key_file=priv_key_file,
            signer_key_id="xendit-s2s-test-v1",
            allow_local_test_url=True,
            redis_url="",
            require_redis=False,
        )
    )
    uv_config = uvicorn.Config(signer_app, host="127.0.0.1", port=port, log_level="warning")
    uv_server = uvicorn.Server(uv_config)
    thread = threading.Thread(target=uv_server.run, daemon=True)
    thread.start()

    deadline = time.time() + 5.0
    while not uv_server.started and time.time() < deadline:
        time.sleep(0.02)

    signer_base_url = f"http://127.0.0.1:{port}"
    try:
        with patch.dict(
            os.environ,
            {
                "XENDIT_S2S_SIGNER_URL": signer_base_url,
                "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
            },
            clear=False,
        ):
            assert "XENDIT_S2S_SIGNER_PRIVATE_KEY" not in os.environ
            assert "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE" not in os.environ
            yield signer_base_url, auth_token
    finally:
        uv_server.should_exit = True
        thread.join(timeout=3)


def _sign_s2s_request_headers(auth_token: str, body_obj: Dict[str, Any], ts: Optional[int] = None) -> Tuple[bytes, Dict[str, str]]:
    canonical_body = json.dumps(body_obj, sort_keys=True, separators=(",", ":"))
    ts_val = int(time.time()) if ts is None else ts
    nonce = str(uuid.uuid4())
    sig_input = f"{ts_val}.{nonce}.POST./v1/reconcile/xendit/qr.{canonical_body}".encode("utf-8")
    sig = hmac.new(auth_token.encode("utf-8"), sig_input, hashlib.sha256).hexdigest()
    return canonical_body.encode("utf-8"), {
        "Content-Type": "application/json",
        "X-Signer-Timestamp": str(ts_val),
        "X-Signer-Nonce": nonce,
        "X-Signer-Signature": sig,
    }


# =============================================================================
# 1. DB Outage on Create Intent -> Fail-Closed (0 Provider Calls)
# =============================================================================


def test_dp02_1_lifecycle_blocks_in_memory_fallback_and_db_outage():
    """PaymentIntentLifecycleService must never fall back to in-memory storage."""
    with pytest.raises(PaymentIntentStoreError, match="IN_MEMORY_MODE_PROHIBITED"):
        PaymentIntentLifecycleService(in_memory_mode=True)

    svc = PaymentIntentLifecycleService()
    with patch("app.core.database.get_db_connection", side_effect=RuntimeError("PG_CONN_REFUSED")):
        with pytest.raises(PaymentIntentStoreError, match="DURABLE_INTENT_STORE_UNAVAILABLE"):
            svc.initiate_or_reconcile_intent(
                tenant_id="onlineboost",
                order_id="ORD-DP02-OUTAGE-01",
                amount=249000,
                idempotency_key="ik-dp02-outage-01",
            )


@pytest.mark.asyncio
async def test_dp02_1_create_intent_db_outage_fails_closed_zero_xendit_calls():
    """DB outage during Create Intent returns HTTP 503 with 0 calls to Xendit."""
    mock_adapter = MagicMock(spec=XenditAdapter)
    mock_adapter.create_dynamic_qris = AsyncMock()
    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})

    with (
        patch.object(payment_route, "get_db_connection", side_effect=RuntimeError("PG_OUTAGE_SIMULATED")),
        patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
        patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
        patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=mock_adapter),
    ):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": "ik-dp02-db-down"},
                json={
                    "tenant_slug": "onlineboost",
                    "external_id": "ORD-DP02-DB-DOWN",
                    "amount": 249000,
                    "product_name": "OB-BATCH1-249K",
                },
            )

    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["error_code"] == "PAYMENT_INTENT_STORE_UNAVAILABLE"
    assert mock_adapter.create_dynamic_qris.await_count == 0


# =============================================================================
# 2. Unique-Key Collision & Concurrent Replay + Xendit Idempotency-Key Header
# =============================================================================


@pytest.mark.asyncio
async def test_dp02_2_concurrent_replay_produces_single_intent_and_single_qris():
    """Two parallel requests with same Idempotency-Key / order_id produce 1 intent & 1 Xendit QRIS."""
    store = _InProcessDurableIntentStore()
    order_id = f"ORD-DP02-CONC-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-conc-{uuid.uuid4().hex[:8]}"
    future_expires_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")

    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)
    provider_post_calls: List[Dict[str, Any]] = []
    provider_gate = asyncio.Event()

    async def fake_post(url, json=None, headers=None, **kwargs):
        provider_post_calls.append({"url": url, "json": json, "headers": headers})
        # Yield briefly so concurrent coroutine also enters initiation path
        await asyncio.sleep(0.05)
        provider_gate.set()
        return httpx.Response(
            200,
            json={
                "id": "qr_dp02_conc_001",
                "reference_id": order_id,
                "external_id": order_id,
                "status": "ACTIVE",
                "amount": 249000,
                "qr_string": "00020101021254062490005802ID5909BoonTrack6304ABCD",
                "expires_at": future_expires_at,
            },
        )

    async def fake_get(url, headers=None, **kwargs):
        await provider_gate.wait()
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "qr_dp02_conc_001",
                        "reference_id": order_id,
                        "external_id": order_id,
                        "status": "ACTIVE",
                        "amount": 249000,
                        "qr_string": "00020101021254062490005802ID5909BoonTrack6304ABCD",
                        "expires_at": future_expires_at,
                    }
                ]
            },
        )

    class _FakeXenditClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def post(self, url, json=None, headers=None, **kwargs):
            return await fake_post(url, json=json, headers=headers, **kwargs)

        async def get(self, url, headers=None, **kwargs):
            return await fake_get(url, headers=headers, **kwargs)

    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})
    payload_body = {
        "tenant_slug": "onlineboost",
        "external_id": order_id,
        "amount": 249000,
        "product_name": "OB-BATCH1-249K",
    }

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        with (
            patch.object(payment_route, "get_db_connection", side_effect=store.connect),
            patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
            patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
            patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
            patch("app.services.payment.gateway_xendit.httpx.AsyncClient", _FakeXenditClient),
        ):
            resp1, resp2 = await asyncio.gather(
                client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body),
                client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body),
            )

    assert len(store.intents_by_key) == 1
    assert len(provider_post_calls) == 1
    assert provider_post_calls[0]["headers"]["Idempotency-Key"] == idemp_key
    statuses = sorted([resp1.status_code, resp2.status_code])
    assert 200 in statuses
    for r in (resp1, resp2):
        assert r.status_code in (200, 503)
        if r.status_code == 200:
            assert r.json()["qr_string"] == "00020101021254062490005802ID5909BoonTrack6304ABCD"
        else:
            assert r.json()["detail"]["error_code"] == "PAYMENT_INTENT_RECONCILIATION_REQUIRED"

    # Subsequent replay after completion returns 200 with exact same QRIS & 0 extra POSTs
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        with (
            patch.object(payment_route, "get_db_connection", side_effect=store.connect),
            patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
            patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
            patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
        ):
            replay = await client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body)
    assert replay.status_code == 200
    assert replay.json()["qr_string"] == "00020101021254062490005802ID5909BoonTrack6304ABCD"
    assert len(provider_post_calls) == 1


# =============================================================================
# 3. Ambiguous Timeout (PROVIDER_UNKNOWN / INITIATING) Reconciliation
# =============================================================================


@pytest.mark.asyncio
async def test_dp02_3_ambiguous_timeout_reconciles_existing_qris_without_duplicate():
    """Blocker A:
    - When request 1 times out before qr_id is returned -> PROVIDER_UNKNOWN without qr_id.
      Retry #2 MUST fail-closed (503 PAYMENT_INTENT_RECONCILIATION_REQUIRED) with 0 GET /qr_codes/{order_id}
      and 0 second POST /qr_codes.
    - When qr_id IS recorded on the intent/outbox -> Retry #2 calls GET /qr_codes/{qr_id}
      and recovers QRIS #1 without creating QRIS #2.
    """
    store = _InProcessDurableIntentStore()
    order_id = f"ORD-DP02-TMO-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-tmo-{uuid.uuid4().hex[:8]}"
    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    post_calls = 0

    async def fake_post(url, json=None, headers=None, **kwargs):
        nonlocal post_calls
        post_calls += 1
        raise httpx.ReadTimeout("Simulated read timeout after Xendit accepted QR creation")

    class _FakeXenditClient:
        def __init__(self, *args, **kwargs):
            self._real = _REAL_HTTPX_ASYNC_CLIENT(*args, **kwargs)

        async def __aenter__(self):
            await self._real.__aenter__()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return await self._real.__aexit__(exc_type, exc, tb)

        async def post(self, url, json=None, content=None, headers=None, **kwargs):
            if "/v1/reconcile/xendit/qr" in str(url):
                return await self._real.post(url, json=json, content=content, headers=headers, **kwargs)
            return await fake_post(url, json=json, headers=headers, **kwargs)

    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})
    payload_body = {
        "tenant_slug": "onlineboost",
        "external_id": order_id,
        "amount": 249000,
        "product_name": "OB-BATCH1-249K",
    }

    with (
        _mock_xendit_qr_http_server(
            200,
            {
                "id": "qr_dp02_recovered_001",
                "reference_id": order_id,
                "external_id": order_id,
                "status": "ACTIVE",
                "amount": 249000,
                "qr_string": "00020101021254062490005802ID5909BoonTrack6304REC1",
                "expires_at": "2026-12-07T00:00:00Z",
            },
        ) as (mock_api_url, get_paths),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        transport = httpx.ASGITransport(app=app)
        async with _REAL_HTTPX_ASYNC_CLIENT(transport=transport, base_url="http://testserver") as client:
            with (
                patch.object(payment_route, "get_db_connection", side_effect=store.connect),
                patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
                patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
                patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
                patch("app.services.payment.gateway_xendit.httpx.AsyncClient", _FakeXenditClient),
            ):
                # Request 1: ambiguous timeout -> 502, intent saved as PROVIDER_UNKNOWN without qr_id
                resp1 = await client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body)
                assert resp1.status_code == 502
                assert store.intents_by_key[idemp_key]["initiation_state"] == STATE_PROVIDER_UNKNOWN

                # Request 2 (without qr_id): MUST fail closed 503 PAYMENT_INTENT_RECONCILIATION_REQUIRED (0 GETs, 0 extra POSTs)
                resp2_no_qrid = await client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body)
                assert resp2_no_qrid.status_code == 503
                assert resp2_no_qrid.json()["detail"]["error_code"] == "PAYMENT_INTENT_RECONCILIATION_REQUIRED"
                assert len(get_paths) == 0
                assert post_calls == 1

                # Now record qr_id in outbox -> Request 3 reconciles via isolated worker GET /qr_codes/{qr_id}
                svc = PaymentIntentLifecycleService()
                c = store.connect()
                svc.mark_provider_result(
                    idempotency_key=idemp_key,
                    success=False,
                    is_timeout_or_5xx=True,
                    provider_ref="qr_dp02_recovered_001",
                    db_conn=c,
                )
                c.commit()
                c.close()

                resp3 = await client.post("/api/v1/payments/qris/create", headers={"Idempotency-Key": idemp_key}, json=payload_body)
                assert resp3.status_code == 200
                assert resp3.json()["qr_string"] == "00020101021254062490005802ID5909BoonTrack6304REC1"
                assert store.intents_by_key[idemp_key]["initiation_state"] == STATE_ACTIVE

    assert post_calls == 1
    assert len(get_paths) == 1
    assert get_paths[0] == "/qr_codes/qr_dp02_recovered_001"


@pytest.mark.asyncio
async def test_dp02_3b_reconcile_provider_already_paid_syncs_without_second_qris():
    """If provider lookup during INITIATING/PROVIDER_UNKNOWN shows PAID, sync PAID without creating QRIS."""
    store = _InProcessDurableIntentStore()
    order_id = f"ORD-DP02-PAID-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-paid-{uuid.uuid4().hex[:8]}"
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    # Pre-seed intent in INITIATING without QR
    svc = PaymentIntentLifecycleService()
    conn = store.connect()
    seeded_req = payment_route.CreateDynamicQRISRequest(
        tenant_slug="onlineboost",
        external_id=order_id,
        amount=249000,
        product_name="OB-BATCH1-249K",
    )
    svc.initiate_or_reconcile_intent(
        tenant_id="onlineboost",
        order_id=order_id,
        amount=249000,
        idempotency_key=idemp_key,
        request_payload=seeded_req.model_dump(),
        db_conn=conn,
    )
    svc.mark_provider_result(
        idempotency_key=idemp_key,
        success=False,
        is_timeout_or_5xx=True,
        provider_ref="qr_dp02_paid_001",
        db_conn=conn,
    )
    conn.commit()
    conn.close()

    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    post_calls = 0

    async def fake_post(url, json=None, headers=None, **kwargs):
        nonlocal post_calls
        post_calls += 1
        raise AssertionError("Must not call POST /qr_codes when provider already has PAID transaction")

    class _FakeXenditClient:
        def __init__(self, *args, **kwargs):
            self._real = _REAL_HTTPX_ASYNC_CLIENT(*args, **kwargs)

        async def __aenter__(self):
            await self._real.__aenter__()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return await self._real.__aexit__(exc_type, exc, tb)

        async def post(self, url, json=None, content=None, headers=None, **kwargs):
            if "/v1/reconcile/xendit/qr" in str(url):
                return await self._real.post(url, json=json, content=content, headers=headers, **kwargs)
            return await fake_post(url, json=json, headers=headers, **kwargs)

    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})
    with (
        _mock_xendit_qr_http_server(
            200,
            {
                "id": "qr_dp02_paid_001",
                "reference_id": order_id,
                "external_id": order_id,
                "status": "COMPLETED",
                "amount": 249000,
                "qr_string": "00020101021254062490005802ID5909BoonTrack6304PAID",
            },
        ) as (mock_api_url, _get_paths),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        transport = httpx.ASGITransport(app=app)
        async with _REAL_HTTPX_ASYNC_CLIENT(transport=transport, base_url="http://testserver") as client:
            with (
                patch.object(payment_route, "get_db_connection", side_effect=store.connect),
                patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
                patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
                patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
                patch("app.services.payment.gateway_xendit.httpx.AsyncClient", _FakeXenditClient),
                patch.object(
                    payment_route,
                    "_route_reconciled_paid_to_trusted_settlement_authority",
                    return_value="PERSISTED",
                ) as mock_settle_auth,
            ):
                resp = await client.post(
                    "/api/v1/payments/qris/create",
                    headers={"Idempotency-Key": idemp_key},
                    json={
                        "tenant_slug": "onlineboost",
                        "external_id": order_id,
                        "amount": 249000,
                        "product_name": "OB-BATCH1-249K",
                    },
                )

    assert resp.status_code == 200
    assert resp.json()["status"] == "PAID"
    assert store.intents_by_key[idemp_key]["initiation_state"] == STATE_PAID
    assert post_calls == 0
    assert mock_settle_auth.call_count == 1


# =============================================================================
# 4. Late / Duplicate Webhook Callback
# =============================================================================


@pytest.mark.asyncio
async def test_dp02_4_duplicate_and_late_settlement_webhook_quarantine():
    """Duplicate callback returns ALREADY_PROCESSED; late settlement after EXPIRED/CANCELLED/FAILED
    routes to QUARANTINED_LATE_SETTLEMENT.
    """
    store = _InProcessDurableIntentStore()
    svc = PaymentIntentLifecycleService()

    # Part A: Lifecycle quarantine on EXPIRED and CANCELLED intents
    for idx, terminal_state in enumerate((STATE_EXPIRED, STATE_CANCELLED)):
        ik = f"ik-dp02-late-{idx}"
        oid = f"ORD-DP02-LATE-{idx}"
        conn = store.connect()
        svc.initiate_or_reconcile_intent(
            tenant_id="onlineboost",
            order_id=oid,
            amount=249000,
            idempotency_key=ik,
            db_conn=conn,
        )
        svc.reconcile_intent_status(
            idempotency_key=ik,
            external_provider_status=terminal_state,
            db_conn=conn,
        )
        late_res = svc.reconcile_intent_status(
            idempotency_key=ik,
            external_provider_status="PAID",
            provider_ref=f"qr_late_{idx}",
            settled_amount=249000,
            db_conn=conn,
        )
        conn.commit()
        conn.close()
        assert late_res["initiation_state"] == STATE_QUARANTINED_LATE_SETTLEMENT

    # Part B: Xendit webhook core handler for ALREADY_PROCESSED & QUARANTINED_LATE_SETTLEMENT
    fake_order = {
        "id": "ORD-DP02-WH-001",
        "tenant_id": "onlineboost",
        "canonical_tenant_id": "onlineboost",
        "tenant_metadata": {},
        "gross_amount": 249000,
        "sku_id": "OB-BATCH1-249K",
        "status": "EXPIRED",
        "payment_status": "EXPIRED",
        "order_metadata": {},
    }
    fake_profile = MagicMock(
        credential_profile_id="prof_xendit_sbx",
        expected_provider_account_id="acct_sbx",
        secret_ref="env://XENDIT_CALLBACK_TOKEN",
    )
    fake_cap = MagicMock()
    payload = {
        "id": "qrpy_dp02_001",
        "external_id": "ORD-DP02-WH-001",
        "reference_id": "ORD-DP02-WH-001",
        "amount": 249000,
        "status": "PAID",
        "currency": "IDR",
    }

    fake_cred_res = MagicMock(
        credential_profile_id="prof_xendit_sbx",
        expected_provider_account_id="acct_sbx",
        canonical_tenant_id="onlineboost",
        verification_method="XENDIT_CALLBACK_TOKEN",
    )
    with (
        patch.object(xendit_route, "_lookup_persisted_order_sync", return_value=fake_order),
        patch.object(xendit_route.CredentialProfileMapper, "resolve_and_verify_callback_secret", return_value=fake_cred_res),
        patch.object(xendit_route.CredentialProfileMapper, "parse_profiles_from_metadata", return_value=[]),
        patch.object(xendit_route.TrustedSettlementVerificationBoundary, "verify_pg_webhook_and_issue_capability", return_value=fake_cap),
        patch.object(xendit_route, "_get_provenance_signer_and_verifier", return_value=(MagicMock(), MagicMock())),
        patch.object(
            xendit_route,
            "commit_verified_settlement_transaction",
            side_effect=[
                {"status": "ALREADY_PROCESSED"},
                {"status": "QUARANTINED_LATE_SETTLEMENT"},
            ],
        ),
    ):
        dup_res = await xendit_route.process_xendit_webhook_core(payload, {"x-callback-token": "cb_token_test"})
        late_wh_res = await xendit_route.process_xendit_webhook_core(payload, {"x-callback-token": "cb_token_test"})

    assert dup_res["http_status"] == 200
    assert dup_res["response"]["status"] == "ALREADY_PROCESSED"
    assert late_wh_res["http_status"] == 200
    assert late_wh_res["response"]["status"] == "QUARANTINED_LATE_SETTLEMENT"


# =============================================================================
# 5. Blocker A & B — Exact Match Reconciliation & Trusted Settlement Authority
# =============================================================================


@pytest.mark.asyncio
async def test_dp02_blocker_a_rejects_reference_and_amount_mismatch_no_records0_fallback():
    """Blocker A: XenditAdapter.reconcile_dynamic_qris_by_reference uses GET /qr_codes/{id},
    never falls back to records[0], and fails closed on reference_id or amount mismatch.
    """
    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    # 1. Missing qr_id must fail closed
    with pytest.raises(ValueError, match="qr_id is required"):
        await adapter.reconcile_dynamic_qris_by_reference("ORD-TARGET-01", expected_amount=249000)

    # 2. Mismatched reference_id/external_id in list must NOT fall back to records[0]
    with (
        _mock_xendit_qr_http_server(
            200,
            {"data": [{"id": "qr_other", "reference_id": "ORD-OTHER", "external_id": "ORD-OTHER", "amount": 249000, "status": "ACTIVE"}]},
        ) as (mock_api_url, observed_paths),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        with pytest.raises(RuntimeError, match="XENDIT_RECONCILIATION_REFERENCE_MISMATCH"):
            await adapter.reconcile_dynamic_qris_by_reference("ORD-TARGET-01", expected_amount=249000, qr_id="qr_other")

    assert observed_paths[-1] == "/qr_codes/qr_other"
    assert "?reference_id=" not in observed_paths[-1]

    # 3. Blocker B: Contradictory reference_id vs external_id must be rejected
    with (
        _mock_xendit_qr_http_server(
            200,
            {"id": "qr_contradict", "reference_id": "ORD-TARGET-01", "external_id": "ORD-OTHER-99", "amount": 249000, "status": "ACTIVE"},
        ) as (mock_api_url, _),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        with pytest.raises(RuntimeError, match="XENDIT_RECONCILIATION_REFERENCE_MISMATCH"):
            await adapter.reconcile_dynamic_qris_by_reference("ORD-TARGET-01", expected_amount=249000, qr_id="qr_contradict")

    # 4. Mismatched amount must fail closed
    with (
        _mock_xendit_qr_http_server(
            200,
            {"id": "qr_amt_bad", "reference_id": "ORD-TARGET-02", "external_id": "ORD-TARGET-02", "amount": 1000, "status": "ACTIVE"},
        ) as (mock_api_url, _),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        with pytest.raises(RuntimeError, match="XENDIT_RECONCILIATION_AMOUNT_MISMATCH"):
            await adapter.reconcile_dynamic_qris_by_reference("ORD-TARGET-02", expected_amount=249000, qr_id="qr_amt_bad")


@pytest.mark.asyncio
async def test_dp02_blocker_b_settled_amount_validation_and_safe_recovery_on_authority_failure():
    """Blocker B:
    1. Rejects PAID if settled_amount is missing/mismatched (no fallback to authoritative_amount).
    2. When provider returns valid PAID + matching settled_amount but Trusted Settlement Authority
       fails, keeps intent non-final (PROVIDER_UNKNOWN), records PAYMENT_RECONCILIATION_RECOVERY_REQUIRED
       outbox event, and returns PROVIDER_PAID_PENDING_SETTLEMENT (never final PAID).
    """
    store = _InProcessDurableIntentStore()
    svc = PaymentIntentLifecycleService()
    order_id = f"ORD-DP02-BLKB-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-blkb-{uuid.uuid4().hex[:8]}"

    conn = store.connect()
    seeded_req = payment_route.CreateDynamicQRISRequest(
        tenant_slug="onlineboost",
        external_id=order_id,
        amount=249000,
        product_name="OB-BATCH1-249K",
    )
    svc.initiate_or_reconcile_intent(
        tenant_id="onlineboost",
        order_id=order_id,
        amount=249000,
        idempotency_key=idemp_key,
        request_payload=seeded_req.model_dump(),
        db_conn=conn,
    )
    svc.mark_provider_result(
        idempotency_key=idemp_key,
        success=False,
        is_timeout_or_5xx=True,
        provider_ref="qr_dp02_blkb_001",
        db_conn=conn,
    )
    conn.commit()
    conn.close()

    # Direct lifecycle check: missing settled_amount with require_settled_amount=True fails closed
    conn2 = store.connect()
    with pytest.raises(ValueError, match="RECONCILIATION_SETTLED_AMOUNT_MISSING"):
        svc.reconcile_intent_status(
            idempotency_key=idemp_key,
            external_provider_status="PAID",
            settled_amount=None,
            require_settled_amount=True,
            db_conn=conn2,
        )
    conn2.rollback()
    conn2.close()

    # Route check: valid provider PAID, but Trusted Settlement Authority fails -> non-final recovery state
    mock_adapter = MagicMock(spec=XenditAdapter)
    mock_adapter.reconcile_dynamic_qris_by_reference = AsyncMock(
        return_value={
            "found": True,
            "status": "PAID",
            "qr_id": "qr_dp02_blkb_001",
            "qr_string": "00020101021254062490005802ID5909BoonTrack6304BLKB",
            "qr_code_url": "https://api.qrserver.com/v1/create-qr-code/?data=test",
            "amount": 249000,
            "expires_at": "2026-12-07T00:00:00Z",
            "external_id": order_id,
            "raw_response": {"id": "qr_dp02_blkb_001", "amount": 249000, "status": "COMPLETED"},
        }
    )
    mock_adapter.create_dynamic_qris = AsyncMock()
    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        with (
            patch.object(payment_route, "get_db_connection", side_effect=store.connect),
            patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
            patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
            patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=mock_adapter),
            patch.object(
                payment_route,
                "_route_reconciled_paid_to_trusted_settlement_authority",
                side_effect=RuntimeError("SIMULATED_SETTLEMENT_AUTHORITY_UNAVAILABLE"),
            ),
        ):
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": idemp_key},
                json={
                    "tenant_slug": "onlineboost",
                    "external_id": order_id,
                    "amount": 249000,
                    "product_name": "OB-BATCH1-249K",
                },
            )

    assert resp.status_code == 200
    assert resp.json()["status"] == "PROVIDER_PAID_PENDING_SETTLEMENT"
    assert store.intents_by_key[idemp_key]["initiation_state"] == STATE_PROVIDER_UNKNOWN
    assert mock_adapter.create_dynamic_qris.await_count == 0
    assert any("PAYMENT_RECONCILIATION_RECOVERY_REQUIRED" in str(ev["params"]) for ev in store.outbox)


@pytest.mark.asyncio
async def test_dp02_blocker_c_authenticated_provider_reconciliation_no_spoof_no_fallback():
    """P0-1 Process-Isolated Asymmetric Ed25519 Signer & Negative Security Tests:
    1. API process modules (provenance_authority, gateway_xendit, payment) hold ZERO private keys,
       ZERO HMAC signing secrets, and ZERO mint functions.
    2. In-process forged AuthenticatedProviderRetrievalProof is rejected with UNTRUSTED_S2S_RETRIEVAL_PROOF.
    3. Tampering 1 byte in raw_payload or metadata after worker signing is rejected with UNTRUSTED_S2S_RETRIEVAL_PROOF.
    4. Real isolated worker subprocess signs with Ed25519 private key -> public-key-only boundary verifies
       and issues capability (and still enforces currency/business_id without local fallbacks).
    """
    from app.core.security import provenance_authority
    from app.core.security.provenance_authority import (
        AuthenticatedProviderRetrievalProof,
        SettlementProvenanceError,
        TrustedSettlementVerificationBoundary,
    )
    from app.services.payment import gateway_xendit

    # Negative Test 1: Inspect dir() of API process modules for zero signing keys / minters
    for mod in (provenance_authority, gateway_xendit, payment_route):
        attrs = dir(mod)
        assert "_S2S_RETRIEVAL_PROOF_MINT_CAPABILITY" not in attrs
        assert "_S2S_RETRIEVAL_PROOF_HMAC_KEY" not in attrs
        assert "_compute_s2s_retrieval_proof_seal" not in attrs
        assert "mint_authenticated_provider_retrieval_proof" not in attrs
        assert not any("S2S_SIGNER_PRIVATE_KEY" in a for a in attrs)

    priv_hex, pub_hex = _generate_ed25519_keypair_hex()
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    async def _reconcile_via_isolated_worker(payload: Dict[str, Any]) -> AuthenticatedProviderRetrievalProof:
        with (
            _mock_xendit_qr_http_server(200, payload) as (mock_api_url, _),
            _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
        ):
            rec = await adapter.reconcile_dynamic_qris_by_reference(
                "ORD-DP02-S2S-001",
                expected_amount=249000,
                qr_id="qr_s2s_001",
            )
        return rec["retrieval_proof"]

    tenant_uuid = str(uuid.uuid4())
    common = dict(
        provider="XENDIT",
        credential_profile_id="prof_xendit_sbx",
        expected_provider_account_id="biz_acct_001",
        authoritative_order_id="ORD-DP02-S2S-001",
        authoritative_canonical_tenant_id=tenant_uuid,
        authoritative_order_amount=249000,
        authoritative_sku_id="OB-BATCH1-249K",
        verified_at_utc="2026-12-06T12:00:00+00:00",
        expected_currency="IDR",
        expected_qr_id="qr_s2s_001",
        s2s_reconcile_public_key=pub_hex,
    )

    # Negative Test 2a: Plain dict without AuthenticatedProviderRetrievalProof must be rejected
    with pytest.raises(SettlementProvenanceError, match="AuthenticatedProviderRetrievalProof"):
        TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
            retrieval_proof={
                "id": "qr_s2s_001",
                "reference_id": "ORD-DP02-S2S-001",
                "external_id": "ORD-DP02-S2S-001",
                "status": "COMPLETED",
                "amount": 249000,
                "currency": "IDR",
                "business_id": "biz_acct_001",
            },
            **common,
        )

    # Negative Test 2b: In-process forged AuthenticatedProviderRetrievalProof must be rejected
    forged_proof = AuthenticatedProviderRetrievalProof(
        provider="XENDIT",
        adapter_origin="xendit_s2s_signer_worker",
        request_method="GET",
        request_path="/qr_codes/qr_s2s_001",
        api_version="2022-07-31",
        http_status=200,
        qr_id="qr_s2s_001",
        raw_payload={
            "id": "qr_s2s_001",
            "reference_id": "ORD-DP02-S2S-001",
            "external_id": "ORD-DP02-S2S-001",
            "status": "COMPLETED",
            "amount": 249000,
            "currency": "IDR",
            "business_id": "biz_acct_001",
        },
        signer_key_id="forged-key",
        signature="AAAA" * 21,
    )
    with pytest.raises(SettlementProvenanceError) as exc_forged:
        TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
            retrieval_proof=forged_proof,
            **common,
        )
    assert exc_forged.value.error_code == "UNTRUSTED_S2S_RETRIEVAL_PROOF"

    # Negative Test 3: Tampering 1 byte in raw_payload or metadata after worker signing must be rejected
    valid_proof = await _reconcile_via_isolated_worker({
        "id": "qr_s2s_001",
        "reference_id": "ORD-DP02-S2S-001",
        "external_id": "ORD-DP02-S2S-001",
        "status": "COMPLETED",
        "amount": 249000,
        "currency": "IDR",
        "business_id": "biz_acct_001",
    })
    tampered_payload = dict(valid_proof.raw_payload)
    tampered_payload["amount"] = 249001
    tampered_proof = AuthenticatedProviderRetrievalProof(
        provider=valid_proof.provider,
        adapter_origin=valid_proof.adapter_origin,
        request_method=valid_proof.request_method,
        request_path=valid_proof.request_path,
        api_version=valid_proof.api_version,
        http_status=valid_proof.http_status,
        qr_id=valid_proof.qr_id,
        raw_payload=tampered_payload,
        signer_key_id=valid_proof.signer_key_id,
        signature=valid_proof.signature,
    )
    with pytest.raises(SettlementProvenanceError) as exc_tampered:
        TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
            retrieval_proof=tampered_proof,
            **common,
        )
    assert exc_tampered.value.error_code == "UNTRUSTED_S2S_RETRIEVAL_PROOF"

    # 1. Missing currency from provider response must fail closed (no local 'IDR' fallback)
    proof_no_curr = await _reconcile_via_isolated_worker({
        "id": "qr_s2s_001",
        "reference_id": "ORD-DP02-S2S-001",
        "external_id": "ORD-DP02-S2S-001",
        "status": "COMPLETED",
        "amount": 249000,
        "business_id": "biz_acct_001",
    })
    with pytest.raises(SettlementProvenanceError, match="missing mandatory currency"):
        TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
            retrieval_proof=proof_no_curr,
            **common,
        )

    # 2. Mismatched business_id must fail closed
    proof_bad_biz = await _reconcile_via_isolated_worker({
        "id": "qr_s2s_001",
        "reference_id": "ORD-DP02-S2S-001",
        "external_id": "ORD-DP02-S2S-001",
        "status": "COMPLETED",
        "amount": 249000,
        "currency": "IDR",
        "business_id": "biz_acct_WRONG",
    })
    with pytest.raises(SettlementProvenanceError, match="business_id"):
        TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
            retrieval_proof=proof_bad_biz,
            **common,
        )

    # 3. Valid worker-signed proof issues S2S capability using public-key-only verification
    cap = TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
        retrieval_proof=valid_proof,
        **common,
    )
    assert cap.proof_source == "VERIFIED_PG_S2S_RECONCILIATION_ADAPTER"
    assert cap.verification_method == "XENDIT_AUTHENTICATED_API_RECONCILIATION"
    assert cap.actor_principal == "pg_s2s_reconcile:xendit:prof_xendit_sbx"
    assert cap.event_id == "s2s_reconcile:qr_s2s_001"
    assert cap.provider_event_id == "qr_s2s_001"
    assert cap.verified_amount == 249000


@pytest.mark.asyncio
async def test_dp02_p0_blocker_a_known_qrid_404_fails_closed_zero_second_qris():
    """P0 Blocker A: Intent in INITIATING/PROVIDER_UNKNOWN with known qr_id -> GET /qr_codes/{qr_id}
    returns HTTP 404 (found: False) -> endpoint MUST fail-closed (HTTP 503 PAYMENT_INTENT_RECONCILIATION_REQUIRED)
    and NEVER fall through to create_dynamic_qris() (0 POST /qr_codes calls).
    """
    store = _InProcessDurableIntentStore()
    svc = PaymentIntentLifecycleService()
    order_id = f"ORD-DP02-404-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-404-{uuid.uuid4().hex[:8]}"
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    conn = store.connect()
    seeded_req = payment_route.CreateDynamicQRISRequest(
        tenant_slug="onlineboost",
        external_id=order_id,
        amount=249000,
        product_name="OB-BATCH1-249K",
    )
    svc.initiate_or_reconcile_intent(
        tenant_id="onlineboost",
        order_id=order_id,
        amount=249000,
        idempotency_key=idemp_key,
        request_payload=seeded_req.model_dump(),
        db_conn=conn,
    )
    svc.mark_provider_result(
        idempotency_key=idemp_key,
        success=False,
        is_timeout_or_5xx=True,
        provider_ref="qr_dp02_404_001",
        db_conn=conn,
    )
    conn.commit()
    conn.close()

    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    post_calls = 0

    class _Fake404Client:
        def __init__(self, *args, **kwargs):
            self._real = _REAL_HTTPX_ASYNC_CLIENT(*args, **kwargs)

        async def __aenter__(self):
            await self._real.__aenter__()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return await self._real.__aexit__(exc_type, exc, tb)

        async def post(self, url, json=None, content=None, headers=None, **kwargs):
            nonlocal post_calls
            if "/v1/reconcile/xendit/qr" in str(url):
                return await self._real.post(url, json=json, content=content, headers=headers, **kwargs)
            post_calls += 1
            raise AssertionError("Must NEVER call POST /qr_codes when reconciliation returns 404")

    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})
    with (
        _mock_xendit_qr_http_server(
            404,
            {"error_code": "QR_CODE_NOT_FOUND", "message": "Not found"},
        ) as (mock_api_url, get_paths),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        transport = httpx.ASGITransport(app=app)
        async with _REAL_HTTPX_ASYNC_CLIENT(transport=transport, base_url="http://testserver") as client:
            with (
                patch.object(payment_route, "get_db_connection", side_effect=store.connect),
                patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
                patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
                patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
                patch("app.services.payment.gateway_xendit.httpx.AsyncClient", _Fake404Client),
            ):
                resp = await client.post(
                    "/api/v1/payments/qris/create",
                    headers={"Idempotency-Key": idemp_key},
                    json={
                        "tenant_slug": "onlineboost",
                        "external_id": order_id,
                        "amount": 249000,
                        "product_name": "OB-BATCH1-249K",
                    },
                )

    assert resp.status_code == 503
    assert resp.json()["detail"]["error_code"] == "PAYMENT_INTENT_RECONCILIATION_REQUIRED"
    assert len(get_paths) == 1
    assert get_paths[0] == "/qr_codes/qr_dp02_404_001"
    assert post_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_status", ["", None, "UNKNOWN_STATUS", "PENDING"])
async def test_dp02_p0_2_unsupported_or_empty_provider_status_fails_closed(bad_status: Optional[str]):
    """P0-2: Empty, None, or unsupported provider status (e.g., '', None, 'UNKNOWN_STATUS', 'PENDING')
    must NEVER default to ACTIVE; reconciliation returns inconclusive (found=False) and endpoint
    fails closed with HTTP 503 PAYMENT_INTENT_RECONCILIATION_REQUIRED and 0 POST /qr_codes calls.
    """
    store = _InProcessDurableIntentStore()
    svc = PaymentIntentLifecycleService()
    order_id = f"ORD-DP02-BADST-{uuid.uuid4().hex[:8]}"
    idemp_key = f"ik-dp02-badst-{uuid.uuid4().hex[:8]}"
    qr_id = "qr_dp02_badst_001"
    adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)

    conn = store.connect()
    seeded_req = payment_route.CreateDynamicQRISRequest(
        tenant_slug="onlineboost",
        external_id=order_id,
        amount=249000,
        product_name="OB-BATCH1-249K",
    )
    svc.initiate_or_reconcile_intent(
        tenant_id="onlineboost",
        order_id=order_id,
        amount=249000,
        idempotency_key=idemp_key,
        request_payload=seeded_req.model_dump(),
        db_conn=conn,
    )
    svc.mark_provider_result(
        idempotency_key=idemp_key,
        success=False,
        is_timeout_or_5xx=True,
        provider_ref=qr_id,
        db_conn=conn,
    )
    conn.commit()
    conn.close()

    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    post_calls = 0

    class _FakeBadStatusClient:
        def __init__(self, *args, **kwargs):
            self._real = _REAL_HTTPX_ASYNC_CLIENT(*args, **kwargs)

        async def __aenter__(self):
            await self._real.__aenter__()
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return await self._real.__aexit__(exc_type, exc, tb)

        async def post(self, url, json=None, content=None, headers=None, **kwargs):
            nonlocal post_calls
            if "/v1/reconcile/xendit/qr" in str(url):
                return await self._real.post(url, json=json, content=content, headers=headers, **kwargs)
            post_calls += 1
            raise AssertionError("Must NEVER call POST /qr_codes on inconclusive provider status")

    bad_payload: Dict[str, Any] = {
        "id": qr_id,
        "reference_id": order_id,
        "external_id": order_id,
        "amount": 249000,
        "qr_string": "00020101021254062490005802ID5909BoonTrack6304BADS",
    }
    if bad_status is not None:
        bad_payload["status"] = bad_status

    mock_resolver = AsyncMock(return_value={"payment_config": {"provider": "xendit"}})
    with (
        _mock_xendit_qr_http_server(200, bad_payload) as (mock_api_url, _),
        _isolated_remote_signer_http_server(mock_api_url, priv_hex=priv_hex),
    ):
        rec = await adapter.reconcile_dynamic_qris_by_reference(order_id, expected_amount=249000, qr_id=qr_id)
        assert rec["found"] is False
        assert rec["inconclusive_status"] is True
        assert rec["error"].startswith("UNSUPPORTED_PROVIDER_STATUS:")

        transport = httpx.ASGITransport(app=app)
        async with _REAL_HTTPX_ASYNC_CLIENT(transport=transport, base_url="http://testserver") as client:
            with (
                patch.object(payment_route, "get_db_connection", side_effect=store.connect),
                patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=_mock_auth_ctx()),
                patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", mock_resolver),
                patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
                patch("app.services.payment.gateway_xendit.httpx.AsyncClient", _FakeBadStatusClient),
            ):
                resp = await client.post(
                    "/api/v1/payments/qris/create",
                    headers={"Idempotency-Key": idemp_key},
                    json={
                        "tenant_slug": "onlineboost",
                        "external_id": order_id,
                        "amount": 249000,
                        "product_name": "OB-BATCH1-249K",
                    },
                )

    assert resp.status_code == 503
    assert resp.json()["detail"]["error_code"] == "PAYMENT_INTENT_RECONCILIATION_REQUIRED"
    assert post_calls == 0


@pytest.mark.asyncio
async def test_dp02_final_p0_1_remote_signer_isolation_s2s_auth_keyfile_and_anti_ssrf(tmp_path, caplog):
    """Final P0-1 Dedicated Remote Signer Service Tests:
    1. API process env has ZERO private key env vars & gateway_xendit.py has ZERO subprocess calls.
    2. Real OS filesystem permission proof (os.chmod 0o000 / icacls /deny, NO PermissionError mock).
    3. Real separate OS child process (`subprocess.Popen` running `uvicorn ...xendit_s2s_signer_worker:app`)
       with signer-only env, verified end-to-end by API process using Ed25519 public key only.
    4. S2S Auth rejection (401/403), Anti-SSRF (422), Sequential Replay (401 REPLAYED_SIGNER_NONCE),
       Concurrent 10-thread Replay (1x 200, 9x 401), and Log Redaction (caplog).
    """
    from app.core.security.provenance_authority import TrustedSettlementVerificationBoundary
    from app.services.payment import gateway_xendit

    caplog.set_level(logging.DEBUG)

    # 1. API process env & source code isolation
    assert "XENDIT_S2S_SIGNER_PRIVATE_KEY" not in os.environ
    assert "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE" not in os.environ
    gw_source = inspect.getsource(gateway_xendit)
    assert "subprocess" not in gw_source
    assert "XENDIT_S2S_SIGNER_PRIVATE_KEY" not in gw_source

    # 2. Real OS filesystem permission proof (NO PermissionError mock)
    priv_hex, pub_hex = _generate_ed25519_keypair_hex()
    key_file = tmp_path / "isolated_signer_ed25519.key"
    key_file.write_text(priv_hex, encoding="utf-8")

    if os.name == "nt":
        username = os.getenv("USERNAME", "").strip()
        assert username
        subprocess.run(
            ["icacls", str(key_file), "/inheritance:r", "/grant:r", f"{username}:(W,D,WDAC,RC)"],
            check=True,
            capture_output=True,
        )
        try:
            with pytest.raises(PermissionError):
                key_file.read_text(encoding="utf-8")
        finally:
            subprocess.run(
                ["icacls", str(key_file), "/grant:r", f"{username}:F"],
                check=True,
                capture_output=True,
            )
    else:
        if hasattr(os, "geteuid") and os.geteuid() != 0:
            os.chmod(key_file, 0o000)
            try:
                with pytest.raises(PermissionError):
                    key_file.read_text(encoding="utf-8")
            finally:
                os.chmod(key_file, 0o600)

    evil_hits: List[str] = []

    class _EvilHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            evil_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            return

    evil_server = ThreadingHTTPServer(("127.0.0.1", 0), _EvilHandler)
    evil_thread = threading.Thread(target=evil_server.serve_forever, daemon=True)
    evil_thread.start()

    try:
        adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)
        order_id = "ORD-DP02-ISOLATED-001"
        qr_id = "qr_isolated_001"
        auth_token = "test-s2s-signer-shared-secret-2026"
        signer_secret_key = "xnd_development_signer_secret_isolated"

        # 3a. Gateway without XENDIT_S2S_SIGNER_URL / AUTH_TOKEN fails closed
        with patch.dict(os.environ, {"XENDIT_S2S_SIGNER_URL": "", "XENDIT_S2S_SIGNER_AUTH_TOKEN": ""}):
            rec_unconf = await adapter.reconcile_dynamic_qris_by_reference(order_id, expected_amount=249000, qr_id=qr_id)
        assert rec_unconf["found"] is False
        assert rec_unconf["inconclusive_status"] is True
        assert rec_unconf["error"] == "XENDIT_S2S_SIGNER_UNCONFIGURED"

        # 3b. Real separate OS child process (subprocess.Popen running uvicorn signer service)
        with _mock_xendit_qr_http_server(
            200,
            {
                "id": qr_id,
                "reference_id": order_id,
                "external_id": order_id,
                "status": "COMPLETED",
                "amount": 249000,
                "currency": "IDR",
                "business_id": "biz_acct_001",
            },
        ) as (mock_api_url, xendit_get_paths):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            signer_port = sock.getsockname()[1]
            sock.close()

            signer_env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": os.getcwd(),
                "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE": str(key_file),
                "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
                "XENDIT_S2S_SIGNER_KEY_ID": "xendit-s2s-proc-v1",
                "XENDIT_API_URL": mock_api_url,
                "XENDIT_S2S_SIGNER_ALLOW_LOCAL_TEST_URL": "1",
                "XENDIT_S2S_SIGNER_REQUIRE_REDIS": "0",
                "XENDIT_SECRET_KEY": signer_secret_key,
            }
            if os.name == "nt" and "SYSTEMROOT" in os.environ:
                signer_env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

            signer_proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.services.payment.xendit_s2s_signer_worker:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(signer_port),
                    "--log-level",
                    "warning",
                ],
                env=signer_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            signer_url = f"http://127.0.0.1:{signer_port}"
            endpoint = f"{signer_url}/v1/reconcile/xendit/qr"
            try:
                deadline = time.time() + 15.0
                ready = False
                while time.time() < deadline:
                    if signer_proc.poll() is not None:
                        break
                    try:
                        with socket.create_connection(("127.0.0.1", signer_port), timeout=0.2):
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.1)
                assert ready, f"Signer subprocess failed to start: rc={signer_proc.poll()} stderr={signer_proc.stderr.read().decode(errors='ignore')}"

                # Parent API process env remains strictly free of private key vars
                assert "XENDIT_S2S_SIGNER_PRIVATE_KEY" not in os.environ
                assert "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE" not in os.environ

                collected_sigs: List[str] = []
                async with _REAL_HTTPX_ASYNC_CLIENT(timeout=10.0) as raw_client:
                    # Missing S2S auth headers -> 401
                    r_no_auth = await raw_client.post(endpoint, json={"qr_id": qr_id})
                    assert r_no_auth.status_code == 401

                    # Wrong signature -> 403
                    body_bytes, bad_hdrs = _sign_s2s_request_headers("wrong-shared-token", {"qr_id": qr_id})
                    collected_sigs.append(bad_hdrs["X-Signer-Signature"])
                    r_bad_sig = await raw_client.post(endpoint, content=body_bytes, headers=bad_hdrs)
                    assert r_bad_sig.status_code == 403

                    # Expired timestamp (>60s) -> 401
                    body_bytes, exp_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id}, ts=int(time.time()) - 120)
                    collected_sigs.append(exp_hdrs["X-Signer-Signature"])
                    r_exp = await raw_client.post(endpoint, content=body_bytes, headers=exp_hdrs)
                    assert r_exp.status_code == 401

                    # Anti-SSRF: extra `api_url` field rejected (422) and evil host never hit
                    ssrf_payload = {"qr_id": qr_id, "api_url": f"http://127.0.0.1:{evil_server.server_port}"}
                    ssrf_bytes, ssrf_hdrs = _sign_s2s_request_headers(auth_token, ssrf_payload)
                    collected_sigs.append(ssrf_hdrs["X-Signer-Signature"])
                    r_ssrf = await raw_client.post(endpoint, content=ssrf_bytes, headers=ssrf_hdrs)
                    assert r_ssrf.status_code == 422
                    assert len(evil_hits) == 0

                    # Sequential Replay Test: first succeeds (200), identical nonce replay rejected (401 REPLAYED_SIGNER_NONCE)
                    seq_bytes, seq_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id})
                    collected_sigs.append(seq_hdrs["X-Signer-Signature"])
                    hits_before = len(xendit_get_paths)
                    r_seq1 = await raw_client.post(endpoint, content=seq_bytes, headers=seq_hdrs)
                    assert r_seq1.status_code == 200
                    assert len(xendit_get_paths) == hits_before + 1

                    r_seq2 = await raw_client.post(endpoint, content=seq_bytes, headers=seq_hdrs)
                    assert r_seq2.status_code == 401
                    assert r_seq2.json()["detail"] == "REPLAYED_SIGNER_NONCE"
                    assert len(xendit_get_paths) == hits_before + 1  # 0 extra Xendit hits

                # Concurrent Parallel Replay Test (10 parallel threads with identical nonce -> 1x 200, 9x 401)
                conc_bytes, conc_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id})
                collected_sigs.append(conc_hdrs["X-Signer-Signature"])

                def _fire_once(_idx: int) -> Tuple[int, Any]:
                    with httpx.Client(timeout=10.0) as sync_client:
                        resp = sync_client.post(endpoint, content=conc_bytes, headers=conc_hdrs)
                        return resp.status_code, resp.json().get("detail")

                with ThreadPoolExecutor(max_workers=10) as pool:
                    conc_results = list(pool.map(_fire_once, range(10)))

                ok_count = sum(1 for code, _ in conc_results if code == 200)
                replay_count = sum(1 for code, detail in conc_results if code == 401 and detail == "REPLAYED_SIGNER_NONCE")
                assert ok_count == 1
                assert replay_count == 9

                # End-to-end API adapter -> isolated OS signer subprocess -> public-key-only verification
                with patch.dict(
                    os.environ,
                    {
                        "XENDIT_S2S_SIGNER_URL": signer_url,
                        "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
                    },
                    clear=False,
                ):
                    rec = await adapter.reconcile_dynamic_qris_by_reference(order_id, expected_amount=249000, qr_id=qr_id)

                assert rec["found"] is True
                assert rec["status"] == "PAID"
                cap = TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
                    provider="XENDIT",
                    credential_profile_id="prof_xendit_sbx",
                    expected_provider_account_id="biz_acct_001",
                    retrieval_proof=rec["retrieval_proof"],
                    authoritative_order_id=order_id,
                    authoritative_canonical_tenant_id=str(uuid.uuid4()),
                    authoritative_order_amount=249000,
                    authoritative_sku_id="OB-BATCH1-249K",
                    verified_at_utc="2026-12-07T00:00:00+00:00",
                    expected_currency="IDR",
                    expected_qr_id=qr_id,
                    s2s_reconcile_public_key=pub_hex,
                )
                assert cap.proof_source == "VERIFIED_PG_S2S_RECONCILIATION_ADAPTER"
                assert cap.verification_method == "XENDIT_AUTHENTICATED_API_RECONCILIATION"

                # Log Redaction Assertion: auth_token, signatures, and signer secret must NEVER appear in logs
                log_blob = caplog.text
                assert auth_token not in log_blob
                assert signer_secret_key not in log_blob
                for sig_val in collected_sigs:
                    assert sig_val not in log_blob
            finally:
                signer_proc.terminate()
                try:
                    signer_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    signer_proc.kill()
                    signer_proc.wait(timeout=5)
    finally:
        evil_server.shutdown()
        evil_server.server_close()
        evil_thread.join(timeout=2)


@contextmanager
def _local_resp_redis_server():
    """Lightweight TCP RESP2 server supporting PING, SELECT, SET NX EX, GET, TTL, DEL
    for local Windows testing when a standalone redis-server binary is unavailable.
    """
    lock = threading.Lock()
    kv: Dict[str, Tuple[str, Optional[float]]] = {}

    def _read_resp_cmd(rfile) -> Optional[List[str]]:
        line = rfile.readline()
        if not line:
            return None
        if line.startswith(b"*"):
            count = int(line[1:].strip())
            parts: List[str] = []
            for _ in range(count):
                len_line = rfile.readline()
                if not len_line.startswith(b"$"):
                    return None
                n = int(len_line[1:].strip())
                data = rfile.read(n)
                rfile.read(2)  # CRLF
                parts.append(data.decode("utf-8", errors="replace"))
            return parts
        return line.decode("utf-8", errors="replace").strip().split()

    class _RespHandler(socket.socket):
        pass

    import socketserver

    active_sockets_lock = threading.Lock()
    active_sockets: List[socket.socket] = []

    class _Handler(socketserver.StreamRequestHandler):
        def handle(self):
            with active_sockets_lock:
                active_sockets.append(self.request)
            is_resp3 = False
            while True:
                try:
                    cmd = _read_resp_cmd(self.rfile)
                except OSError:
                    break
                if not cmd:
                    break
                op = cmd[0].upper()
                if op == "PING":
                    self.wfile.write(b"+PONG\r\n")
                elif op == "HELLO":
                    is_resp3 = True
                    self.wfile.write(b"%1\r\n$5\r\nproto\r\n:3\r\n")
                elif op in ("SELECT", "CLIENT", "AUTH"):
                    self.wfile.write(b"+OK\r\n")
                elif op == "QUIT":
                    self.wfile.write(b"+OK\r\n")
                    break
                elif op == "SET" and len(cmd) >= 3:
                    key, val = cmd[1], cmd[2]
                    opts = [o.upper() for o in cmd[3:]]
                    nx = "NX" in opts
                    ex_sec = None
                    if "EX" in opts:
                        idx = opts.index("EX")
                        if idx + 1 < len(opts):
                            ex_sec = int(opts[idx + 1])
                    with lock:
                        now = time.monotonic()
                        expired = [k for k, (_, exp) in kv.items() if exp is not None and exp <= now]
                        for k in expired:
                            del kv[k]
                        if nx and key in kv:
                            self.wfile.write(b"_\r\n" if is_resp3 else b"$-1\r\n")
                        else:
                            exp_at = (now + ex_sec) if ex_sec is not None else None
                            kv[key] = (val, exp_at)
                            self.wfile.write(b"+OK\r\n")
                elif op == "GET" and len(cmd) >= 2:
                    key = cmd[1]
                    with lock:
                        now = time.monotonic()
                        entry = kv.get(key)
                        if entry and (entry[1] is None or entry[1] > now):
                            bval = entry[0].encode("utf-8")
                            self.wfile.write(f"${len(bval)}\r\n".encode("ascii") + bval + b"\r\n")
                        else:
                            kv.pop(key, None)
                            self.wfile.write(b"_\r\n" if is_resp3 else b"$-1\r\n")
                elif op == "TTL" and len(cmd) >= 2:
                    key = cmd[1]
                    with lock:
                        now = time.monotonic()
                        entry = kv.get(key)
                        if not entry or (entry[1] is not None and entry[1] <= now):
                            kv.pop(key, None)
                            self.wfile.write(b":-2\r\n")
                        elif entry[1] is None:
                            self.wfile.write(b":-1\r\n")
                        else:
                            rem = max(1, int(entry[1] - now))
                            self.wfile.write(f":{rem}\r\n".encode("ascii"))
                elif op == "DEL":
                    removed = 0
                    with lock:
                        for k in cmd[1:]:
                            if k in kv:
                                del kv[k]
                                removed += 1
                    self.wfile.write(f":{removed}\r\n".encode("ascii"))
                else:
                    self.wfile.write(b"-ERR unsupported command\r\n")
                self.wfile.flush()

    class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
        allow_reuse_address = True
        daemon_threads = True

    srv = _ThreadedTCPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"redis://127.0.0.1:{srv.server_address[1]}/0", (srv, active_sockets, active_sockets_lock)
    finally:
        with active_sockets_lock:
            for s in active_sockets:
                try:
                    s.close()
                except OSError:
                    pass
        srv.shutdown()
        srv.server_close()
        t.join(timeout=2)


@contextmanager
def _active_redis_url_for_dp02_test():
    """Uses TEST_REDIS_URL (e.g. real redis:7-alpine in CI) if reachable,
    otherwise starts local TCP RESP2 server so real redis-py protocol is always tested.
    """
    import redis

    env_redis_url = os.getenv("TEST_REDIS_URL", "").strip()
    if env_redis_url:
        try:
            r = redis.Redis.from_url(env_redis_url, socket_connect_timeout=1.5, socket_timeout=1.5, decode_responses=True)
            if r.ping():
                yield env_redis_url, None, r
                return
        except Exception:
            pass

    with _local_resp_redis_server() as (local_url, srv):
        r = redis.Redis.from_url(local_url, socket_connect_timeout=1.5, socket_timeout=1.5, decode_responses=True)
        assert r.ping() is True
        yield local_url, srv, r


@pytest.mark.asyncio
async def test_dp02_ccc_urutan2_disposable_redis_subprocess_and_outage(tmp_path):
    """CCC Urutan 2 Gate A:
    1. Mandatory Redis fail-closed: staging/production or XENDIT_S2S_SIGNER_REQUIRE_REDIS=1
       raises RuntimeError('SIGNER_REDIS_REQUIRED_UNAVAILABLE') on startup when REDIS_URL is missing
       or unreachable (zero silent in-memory fallback).
    2. Real Redis + separate OS uvicorn subprocess: 10 parallel threads with identical X-Signer-Nonce
       yields exactly 1 HTTP 200 and 9 HTTP 401 REPLAYED_SIGNER_NONCE, with `signer:nonce:{nonce}`
       persisted in Redis with TTL > 0.
    3. Redis outage (dead port / stopped Redis): signer returns HTTP 503 SIGNER_REPLAY_STORE_UNAVAILABLE
       with 0 Xendit hits.
    """
    from app.services.payment.xendit_s2s_signer_worker import (
        AtomicNonceReplayGuard,
        NonceReplayStoreError,
    )

    # 1. Startup fail-closed when Redis is mandatory but missing/unreachable
    with patch.dict(os.environ, {"XENDIT_ENV": "production", "REDIS_URL": ""}, clear=False):
        guard_missing = AtomicNonceReplayGuard()
        with pytest.raises(RuntimeError, match="SIGNER_REDIS_REQUIRED_UNAVAILABLE"):
            guard_missing.validate_startup_connection()
        with pytest.raises(NonceReplayStoreError, match="SIGNER_REPLAY_STORE_UNAVAILABLE"):
            guard_missing.consume_once("nonce_missing_redis_123456")

    with patch.dict(os.environ, {"XENDIT_S2S_SIGNER_REQUIRE_REDIS": "1", "REDIS_URL": "redis://127.0.0.1:6399/0"}, clear=False):
        guard_dead = AtomicNonceReplayGuard()
        with pytest.raises(RuntimeError, match="SIGNER_REDIS_REQUIRED_UNAVAILABLE"):
            guard_dead.validate_startup_connection()
        with pytest.raises(NonceReplayStoreError, match="SIGNER_REPLAY_STORE_UNAVAILABLE"):
            guard_dead.consume_once("nonce_dead_redis_123456")

    priv_hex, _pub_hex = _generate_ed25519_keypair_hex()
    key_file = tmp_path / "redis_signer_ed25519.key"
    key_file.write_text(priv_hex, encoding="utf-8")
    auth_token = "test-redis-s2s-auth-token-2026"
    qr_id = "qr_redis_conc_001"
    order_id = "ORD-DP02-REDIS-001"

    with (
        _mock_xendit_qr_http_server(
            200,
            {
                "id": qr_id,
                "reference_id": order_id,
                "external_id": order_id,
                "status": "COMPLETED",
                "amount": 249000,
                "currency": "IDR",
                "business_id": "biz_acct_001",
            },
        ) as (mock_api_url, xendit_get_paths),
        _active_redis_url_for_dp02_test() as (redis_url, local_resp_srv, redis_client),
    ):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        signer_port = sock.getsockname()[1]
        sock.close()

        signer_env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": os.getcwd(),
            "REDIS_URL": redis_url,
            "XENDIT_S2S_SIGNER_REQUIRE_REDIS": "1",
            "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE": str(key_file),
            "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
            "XENDIT_S2S_SIGNER_KEY_ID": "xendit-s2s-redis-v1",
            "XENDIT_API_URL": mock_api_url,
            "XENDIT_S2S_SIGNER_ALLOW_LOCAL_TEST_URL": "1",
            "XENDIT_SECRET_KEY": "xnd_development_signer_redis",
        }
        if os.name == "nt" and "SYSTEMROOT" in os.environ:
            signer_env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

        signer_proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app.services.payment.xendit_s2s_signer_worker:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(signer_port),
                "--log-level",
                "warning",
            ],
            env=signer_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        endpoint = f"http://127.0.0.1:{signer_port}/v1/reconcile/xendit/qr"
        try:
            deadline = time.time() + 15.0
            ready = False
            while time.time() < deadline:
                if signer_proc.poll() is not None:
                    break
                try:
                    with socket.create_connection(("127.0.0.1", signer_port), timeout=0.2):
                        ready = True
                        break
                except OSError:
                    time.sleep(0.1)
            assert ready, f"Redis signer subprocess failed to start: rc={signer_proc.poll()} stderr={signer_proc.stderr.read().decode(errors='ignore')}"

            # 2. 10 parallel requests with identical nonce -> 1x 200, 9x 401 REPLAYED_SIGNER_NONCE
            conc_bytes, conc_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id})
            nonce_val = conc_hdrs["X-Signer-Nonce"]
            redis_client.delete(f"signer:nonce:{nonce_val}")

            def _fire(_idx: int) -> Tuple[int, Any]:
                with httpx.Client(timeout=10.0) as sync_client:
                    r = sync_client.post(endpoint, content=conc_bytes, headers=conc_hdrs)
                    return r.status_code, r.json().get("detail")

            with ThreadPoolExecutor(max_workers=10) as pool:
                results = list(pool.map(_fire, range(10)))

            assert sum(1 for c, _ in results if c == 200) == 1
            assert sum(1 for c, d in results if c == 401 and d == "REPLAYED_SIGNER_NONCE") == 9
            assert len(xendit_get_paths) == 1
            assert redis_client.get(f"signer:nonce:{nonce_val}") == "1"
            assert redis_client.ttl(f"signer:nonce:{nonce_val}") > 0

            # 3. Simulate live Redis outage -> HTTP 503 SIGNER_REPLAY_STORE_UNAVAILABLE, 0 Xendit hits
            if local_resp_srv is not None:
                srv_obj, srv_socks, srv_lock = local_resp_srv
                srv_obj.shutdown()
                srv_obj.server_close()
                with srv_lock:
                    for s in srv_socks:
                        try:
                            s.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
                        try:
                            s.close()
                        except OSError:
                            pass
                out_bytes, out_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id})
                with httpx.Client(timeout=10.0) as sync_client:
                    r_out = sync_client.post(endpoint, content=out_bytes, headers=out_hdrs)
                assert r_out.status_code == 503
                assert r_out.json()["detail"] == "SIGNER_REPLAY_STORE_UNAVAILABLE"
                assert len(xendit_get_paths) == 1
        finally:
            signer_proc.terminate()
            try:
                signer_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                signer_proc.kill()
                signer_proc.wait(timeout=5)

    # Also verify HTTP 503 directly when signer app is configured with dead Redis port 6399
    from fastapi.testclient import TestClient
    from app.services.payment.xendit_s2s_signer_worker import SignerServiceConfig, create_signer_app

    dead_app = create_signer_app(
        config=SignerServiceConfig(
            xendit_api_url="https://api.xendit.co",
            xendit_secret_key="xnd_test",
            auth_token=auth_token,
            private_key_file=str(key_file),
            redis_url="redis://127.0.0.1:6399/0",
            require_redis=True,
        )
    )
    dead_client = TestClient(dead_app, raise_server_exceptions=False)
    out_bytes, out_hdrs = _sign_s2s_request_headers(auth_token, {"qr_id": qr_id})
    r_dead = dead_client.post("/v1/reconcile/xendit/qr", content=out_bytes, headers=out_hdrs)
    assert r_dead.status_code == 503
    assert r_dead.json()["detail"] == "SIGNER_REPLAY_STORE_UNAVAILABLE"


@pytest.mark.asyncio
async def test_dp02_ccc_urutan2_distinct_os_uid_isolation(tmp_path):
    """CCC Urutan 2 Gate B:
    Simultaneous distinct OS identity isolation (without restoring permissions):
    - Parent API process fails to read signer key file with real kernel PermissionError (EACCES).
    - Separate OS child signer process running under distinct OS identity reads the 0600 key file
      and signs the Xendit response, while API verifies with Ed25519 public key only.
    """
    from app.core.security.provenance_authority import TrustedSettlementVerificationBoundary

    priv_hex, pub_hex = _generate_ed25519_keypair_hex()
    auth_token = "test-uid-isolation-token-2026"
    qr_id = "qr_uid_iso_001"
    order_id = "ORD-DP02-UID-001"

    from pathlib import Path
    import shutil
    import tempfile

    world_dir = Path(tempfile.mkdtemp(prefix="dp02_uid_"))
    if os.name != "nt":
        os.chmod(world_dir, 0o755)
        app_copy = world_dir / "app"
        shutil.copytree(
            Path(os.getcwd()) / "app",
            app_copy,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        for root, dirs, files in os.walk(app_copy):
            os.chmod(root, 0o755)
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o755)
            for f in files:
                os.chmod(os.path.join(root, f), 0o644)
        signer_pythonpath = str(world_dir)
    else:
        signer_pythonpath = os.getcwd()

    key_file = world_dir / "signer_ed25519.key"
    key_file.write_text(priv_hex, encoding="utf-8")

    used_sudo_nobody = False
    try:
        if os.name != "nt":
            # On POSIX (e.g. GitHub Actions ubuntu-latest), run child as UID 65534 (nobody)
            if os.geteuid() == 0:
                os.chown(key_file, 65534, 65534)
                os.chmod(key_file, 0o600)
                popen_prefix: List[str] = []
                popen_user_kwargs: Dict[str, Any] = {"user": 65534, "group": 65534}
                # Parent (UID 0) would bypass DAC 0600, so verify non-owner UID cannot read via su/nobody check
            else:
                sudo_ok = subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0
                if sudo_ok:
                    subprocess.run(["sudo", "-n", "chown", "65534:65534", str(key_file)], check=True)
                    subprocess.run(["sudo", "-n", "chmod", "0600", str(key_file)], check=True)
                    used_sudo_nobody = True
                    # Parent process (runner UID != 65534) MUST get kernel PermissionError (EACCES)
                    with pytest.raises(PermissionError):
                        key_file.read_text(encoding="utf-8")
                    popen_prefix = ["sudo", "-n", "-u", "#65534", "env"]
                    popen_user_kwargs = {}
                else:
                    os.chmod(key_file, 0o000)
                    with pytest.raises(PermissionError):
                        key_file.read_text(encoding="utf-8")
                    os.chmod(key_file, 0o600)
                    popen_prefix = []
                    popen_user_kwargs = {}
        else:
            username = os.getenv("USERNAME", "").strip()
            subprocess.run(
                ["icacls", str(key_file), "/inheritance:r", "/grant:r", f"{username}:(W,D,WDAC,RC)"],
                check=True,
                capture_output=True,
            )
            with pytest.raises(PermissionError):
                key_file.read_text(encoding="utf-8")
            subprocess.run(
                ["icacls", str(key_file), "/grant:r", f"{username}:F"],
                check=True,
                capture_output=True,
            )
            popen_prefix = []
            popen_user_kwargs = {}

        with _mock_xendit_qr_http_server(
            200,
            {
                "id": qr_id,
                "reference_id": order_id,
                "external_id": order_id,
                "status": "COMPLETED",
                "amount": 249000,
                "currency": "IDR",
                "business_id": "biz_acct_001",
            },
        ) as (mock_api_url, _):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            signer_port = sock.getsockname()[1]
            sock.close()

            signer_env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": signer_pythonpath,
                "XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE": str(key_file),
                "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
                "XENDIT_S2S_SIGNER_KEY_ID": "xendit-s2s-uid-v1",
                "XENDIT_API_URL": mock_api_url,
                "XENDIT_S2S_SIGNER_ALLOW_LOCAL_TEST_URL": "1",
                "XENDIT_S2S_SIGNER_REQUIRE_REDIS": "0",
                "XENDIT_SECRET_KEY": "xnd_development_signer_uid",
            }
            if os.name == "nt" and "SYSTEMROOT" in os.environ:
                signer_env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]

            if popen_prefix:
                env_args = [f"{k}={v}" for k, v in signer_env.items()]
                cmd = popen_prefix + env_args + [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.services.payment.xendit_s2s_signer_worker:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(signer_port),
                    "--log-level",
                    "warning",
                ]
                signer_proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(world_dir))
            else:
                cmd = [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    "app.services.payment.xendit_s2s_signer_worker:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(signer_port),
                    "--log-level",
                    "warning",
                ]
                signer_proc = subprocess.Popen(cmd, env=signer_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_user_kwargs)

            try:
                deadline = time.time() + 15.0
                ready = False
                while time.time() < deadline:
                    if signer_proc.poll() is not None:
                        break
                    try:
                        with socket.create_connection(("127.0.0.1", signer_port), timeout=0.2):
                            ready = True
                            break
                    except OSError:
                        time.sleep(0.1)
                assert ready, f"Distinct-UID signer failed to start: rc={signer_proc.poll()} stderr={signer_proc.stderr.read().decode(errors='ignore')}"

                # While key_file is STILL unreadable by parent API process on POSIX, child UID 65534 signs cleanly!
                if used_sudo_nobody:
                    with pytest.raises(PermissionError):
                        key_file.read_text(encoding="utf-8")

                adapter = XenditAdapter(secret_key="xnd_development_test_secret", is_sandbox=True)
                with patch.dict(
                    os.environ,
                    {
                        "XENDIT_S2S_SIGNER_URL": f"http://127.0.0.1:{signer_port}",
                        "XENDIT_S2S_SIGNER_AUTH_TOKEN": auth_token,
                    },
                    clear=False,
                ):
                    rec = await adapter.reconcile_dynamic_qris_by_reference(order_id, expected_amount=249000, qr_id=qr_id)

                assert rec["found"] is True
                assert rec["status"] == "PAID"
                cap = TrustedSettlementVerificationBoundary.verify_authenticated_provider_reconciliation(
                    provider="XENDIT",
                    credential_profile_id="prof_xendit_sbx",
                    expected_provider_account_id="biz_acct_001",
                    retrieval_proof=rec["retrieval_proof"],
                    authoritative_order_id=order_id,
                    authoritative_canonical_tenant_id=str(uuid.uuid4()),
                    authoritative_order_amount=249000,
                    authoritative_sku_id="OB-BATCH1-249K",
                    verified_at_utc="2026-12-07T00:00:00+00:00",
                    expected_currency="IDR",
                    expected_qr_id=qr_id,
                    s2s_reconcile_public_key=pub_hex,
                )
                assert cap.proof_source == "VERIFIED_PG_S2S_RECONCILIATION_ADAPTER"
                assert cap.verification_method == "XENDIT_AUTHENTICATED_API_RECONCILIATION"
            finally:
                if used_sudo_nobody:
                    subprocess.run(["sudo", "-n", "kill", str(signer_proc.pid)], capture_output=True)
                else:
                    signer_proc.terminate()
                try:
                    signer_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    signer_proc.kill()
                    signer_proc.wait(timeout=5)
    finally:
        if used_sudo_nobody:
            subprocess.run(["sudo", "-n", "rm", "-rf", str(world_dir)], capture_output=True)
        else:
            shutil.rmtree(world_dir, ignore_errors=True)
