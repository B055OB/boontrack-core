"""Unit & integration tests for POST /api/v1/payments/ocr-auto-paid/settle.

Verifies exact contract parity with `boontrack-inbox` (`requestCoreOcrAutoPaidSettlement()`
in `lib/payments/ocr-auto-paid-gate.ts` and `public.fn_settle_ocr_vision_auto_paid`).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import json
import time
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg2.extensions import TRANSACTION_STATUS_INTRANS
import pytest

from app.routes import payment as payment_route
from app.services.ocr_auto_paid_service import (
    OCR_AUTO_PAID_SETTLE_PATH,
    OcrAutoPaidSettleRequest,
    invoke_fn_settle_ocr_vision_auto_paid,
    map_ocr_rpc_result_to_http,
)

TEST_KEY_ID = "inbox-ocr-hmac-v1"
TEST_SECRET = "ocr_auto_paid_test_internal_hmac_secret_key_64chars_0123456789ab"
TEST_PRINCIPAL = "service:inbox:checkout"
TEST_APP_MASTER_KEY = "test_app_master_key_must_never_be_accepted_123456"
TEST_KEYRING_JSON = json.dumps(
    {
        TEST_KEY_ID: {
            "secret": TEST_SECRET,
            "status": "ACTIVE",
            "bound_principal": TEST_PRINCIPAL,
        }
    }
)

TENANT_ID = "22222222-3333-4444-5555-666666666666"
TENANT_SLUG = "toko-ocr-p2"
ORDER_ID = "ORD-OCR-P2-001"
EVIDENCE_ID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
PROOF_SHA256 = "a" * 64
REFERENCE_NUMBER = "TRX-BCA-20261225-0001"


class _FakeCursor:
    def __init__(self, conn: "_FakeConnection") -> None:
        self._conn = conn
        self._last_fetchone: Any = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def execute(self, sql: str, params: Any = None) -> None:
        sql_clean = " ".join(sql.split())
        self._conn.executed.append((sql_clean, params))
        upper = sql_clean.upper()

        if upper.startswith("BEGIN"):
            self._conn.tx_status = TRANSACTION_STATUS_INTRANS
            self._last_fetchone = None
            return
        if upper.startswith("SET LOCAL ROLE "):
            self._conn.roles_set.append(sql_clean)
            self._last_fetchone = None
            return
        if upper.startswith("RESET ROLE"):
            self._conn.roles_reset = True
            self._conn.events.append("RESET_ROLE")
            self._last_fetchone = None
            return

        if "FROM ORDERS O" in upper and "INNER JOIN TENANTS T" in upper:
            self._last_fetchone = (
                self._conn.order_row
                if params and params[0] == self._conn.order_row[0]
                else None
            )
            return

        if "FROM ORDERS O" in upper and "WHERE O.ID =" in upper:
            self._last_fetchone = None
            return

        if "INSERT INTO PUBLIC.PAYMENT_HMAC_REPLAY_NONCES" in upper:
            if self._conn.replay_db_error is not None:
                raise self._conn.replay_db_error
            key_id, nonce = params[0], params[1]
            if (key_id, nonce) in self._conn.claimed_nonces:
                self._last_fetchone = None
            else:
                self._conn.claimed_nonces.add((key_id, nonce))
                self._last_fetchone = (key_id, nonce)
            return

        if "SELECT PUBLIC.FN_SETTLE_OCR_VISION_AUTO_PAID(" in upper:
            if self._conn.rpc_error is not None:
                raise self._conn.rpc_error
            self._conn.events.append("RPC")
            self._conn.rpc_calls.append(params)
            self._last_fetchone = (self._conn.rpc_response,)
            return

        self._last_fetchone = None

    def fetchone(self):
        return self._last_fetchone

    def close(self) -> None:
        pass


class _FakeConnection:
    def __init__(
        self,
        *,
        claimed_nonces: Optional[set] = None,
        rpc_response: Any = None,
        rpc_error: Optional[Exception] = None,
        replay_db_error: Optional[Exception] = None,
        order_row: Optional[Tuple[Any, ...]] = None,
    ) -> None:
        self.autocommit = False
        self.closed = False
        self.tx_status = 0
        self.committed = False
        self.rolled_back = False
        self.roles_set: List[str] = []
        self.roles_reset = False
        self.events: List[str] = []
        self.executed: List[Tuple[str, Any]] = []
        self.rpc_calls: List[Any] = []
        self.claimed_nonces = claimed_nonces if claimed_nonces is not None else set()
        self.rpc_response = rpc_response
        self.rpc_error = rpc_error
        self.replay_db_error = replay_db_error
        self.order_row = order_row or (
            ORDER_ID,
            TENANT_ID,
            TENANT_SLUG,
            TENANT_ID,
            TENANT_SLUG,
            150000,
            "SKU-TEST-1",
            "PENDING",
        )

    def get_transaction_status(self) -> int:
        return self.tx_status

    def cursor(self):
        return _FakeCursor(self)

    def commit(self) -> None:
        self.committed = True
        self.events.append("COMMIT")
        self.tx_status = 0

    def rollback(self) -> None:
        self.rolled_back = True
        self.events.append("ROLLBACK")
        self.tx_status = 0

    def close(self) -> None:
        self.closed = True


def _build_inbox_signed_headers(
    *,
    raw_body: bytes,
    order_id: str = ORDER_ID,
    canonical_tenant_id: str = TENANT_ID,
    http_method: str = "POST",
    canonical_path: str = OCR_AUTO_PAID_SETTLE_PATH,
    key_id: str = TEST_KEY_ID,
    secret: str = TEST_SECRET,
    actor: str = TEST_PRINCIPAL,
    timestamp: Optional[int] = None,
    nonce: Optional[str] = None,
) -> Dict[str, str]:
    ts = int(timestamp if timestamp is not None else time.time())
    nc = nonce or str(uuid.uuid4())
    body_sha256 = hashlib.sha256(raw_body).hexdigest()
    signing_string = (
        f"v1|{key_id}|{ts}|{nc}|{http_method.upper()}|{canonical_path}|"
        f"{order_id}|{canonical_tenant_id}|{body_sha256}"
    )
    signature = hmac.new(
        secret.encode("utf-8"),
        signing_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Payment-Internal-Key-Id": key_id,
        "X-Payment-Internal-Timestamp": str(ts),
        "X-Payment-Internal-Nonce": nc,
        "X-Payment-Internal-Signature": signature,
        "X-Payment-Internal-Actor": actor,
    }


def _valid_payload(**overrides: Any) -> Dict[str, Any]:
    data: Dict[str, Any] = {
        "idempotency_key": f"ocr_auto_paid:{ORDER_ID}:{REFERENCE_NUMBER}",
        "order_id": ORDER_ID,
        "tenant_id": TENANT_ID,
        "tenant_slug": TENANT_SLUG,
        "evidence_id": EVIDENCE_ID,
        "expected_amount_idr": 150000,
        "payment_source": "OCR_VISION_AUTO_PAID",
        "proof_sha256": PROOF_SHA256,
        "reference_number": REFERENCE_NUMBER,
        "sender_bank": "BCA",
        "model_used": "gemini-3.5-flash-lite",
        "fallback_triggered": False,
        "confidence_score": 0.96,
        "tamper_signals": [],
        "transfer_status": "BERHASIL",
        "transfer_timestamp": "2026-12-25T04:00:00+00:00",
        "destination_account": "1234567890",
        "destination_name": "Toko OCR P2",
        "settled_at": "2020-01-01T00:00:00Z",  # Must NOT override Core p_now
        "client_ip": "127.0.0.1",
        "user_agent": "pytest-agent/1.0",
    }
    data.update(overrides)
    return data


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(payment_route.payment_router)
    return TestClient(app)


def _setup_hmac_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PAYMENT_INTERNAL_HMAC_KEYRING_JSON", TEST_KEYRING_JSON)
    monkeypatch.setenv("APP_MASTER_KEY", TEST_APP_MASTER_KEY)


def test_settled_success_exact_inbox_contract_and_service_role(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    conns: List[_FakeConnection] = []
    rpc_ok = {
        "ok": True,
        "settled": True,
        "paid_only_metered": True,
        "settlement_event_id": f"ocr_auto_paid:{ORDER_ID}:{REFERENCE_NUMBER}",
        "ledger_entry_id": "11111111-1111-4111-8111-111111111111",
        "outbox_event_id": "33333333-3333-4333-8333-333333333333",
        "access_url": "https://cdn.example.com/ebook.pdf",
        "instructions": "Akses materi aktif.",
        "day_wib": "2026-12-25",
        "daily_used_after_idr": 150000,
        "daily_cap_idr": 2000000,
    }

    def _factory():
        c = _FakeConnection(claimed_nonces=claimed_nonces, rpc_response=rpc_ok)
        conns.append(c)
        return c

    payload = _valid_payload()
    raw_body = json.dumps(payload).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    before_iso = datetime.now(timezone.utc).year

    client = _make_client()
    with (
        patch.object(payment_route, "get_db_connection", side_effect=_factory),
        patch.object(payment_route, "xendit_service") as mock_xendit,
    ):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == 200
    assert resp.headers.get("cache-control") == "no-store"
    body = resp.json()
    assert body["ok"] is True
    assert body["settled"] is True
    assert body["idempotent_replay"] is False
    assert body["paid_only_metered"] is True
    assert body["settlement_event_id"] == rpc_ok["settlement_event_id"]
    assert body["ledger_entry_id"] == rpc_ok["ledger_entry_id"]
    assert body["outbox_event_id"] == rpc_ok["outbox_event_id"]
    assert body["access_url"] == rpc_ok["access_url"]
    assert body["instructions"] == rpc_ok["instructions"]
    assert body["daily_used_after_idr"] == 150000

    # Verify service_role execution, authoritative server clock (ignoring caller settled_at=2020), and zero Xendit calls
    rpc_conns = [c for c in conns if c.rpc_calls]
    assert len(rpc_conns) == 1
    rpc_conn = rpc_conns[0]
    assert "SET LOCAL ROLE service_role;" in rpc_conn.roles_set
    rpc_idx = rpc_conn.events.index("RPC")
    assert rpc_conn.events[rpc_idx + 1] == "COMMIT"
    assert rpc_conn.roles_reset is True
    assert rpc_conn.closed is True
    passed_now = rpc_conn.rpc_calls[0][-1]
    assert datetime.fromisoformat(passed_now).year >= before_iso
    mock_xendit.create_dynamic_qris.assert_not_called()


def test_amount_idr_alias_accepted_and_settled(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    rpc_conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(
            claimed_nonces=claimed_nonces,
            rpc_response={"ok": True, "settled": True, "paid_only_metered": True},
        )
        rpc_conns.append(c)
        return c

    payload = _valid_payload(expected_amount_idr=None, amount_idr=150000)
    del payload["expected_amount_idr"]
    raw_body = json.dumps(payload).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)

    client = _make_client()
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["settled"] is True
    passed_amount = [c.rpc_calls[0][5] for c in rpc_conns if c.rpc_calls][0]
    assert passed_amount == 150000


def test_already_paid_idempotent_replay_returns_200_unmetered(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()

    def _factory():
        return _FakeConnection(
            claimed_nonces=claimed_nonces,
            rpc_response={
                "ok": True,
                "settled": True,
                "idempotent_replay": True,
                "paid_only_metered": False,
                "status": "ALREADY_PAID",
                "settlement_event_id": f"ocr_auto_paid:{ORDER_ID}:{REFERENCE_NUMBER}",
                "outbox_event_id": "33333333-3333-4333-8333-333333333333",
            },
        )

    raw_body = json.dumps(_valid_payload()).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    client = _make_client()
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert data["settled"] is True
    assert data["idempotent_replay"] is True
    assert data["paid_only_metered"] is False
    assert data["status"] == "ALREADY_PAID"


def test_hmac_missing_master_key_expired_and_missing_keyring(monkeypatch):
    raw_body = json.dumps(_valid_payload()).encode("utf-8")
    client = _make_client()
    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection()
        conns.append(c)
        return c

    # 1. Missing keyring fails closed (403)
    monkeypatch.delenv("PAYMENT_INTERNAL_HMAC_KEYRING_JSON", raising=False)
    monkeypatch.setenv("APP_MASTER_KEY", TEST_APP_MASTER_KEY)
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        r_no_key = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)
    assert r_no_key.status_code == 403
    assert r_no_key.json()["error"] == "INTERNAL_HMAC_NOT_CONFIGURED"

    # 2. Missing headers -> 401
    _setup_hmac_env(monkeypatch)
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        r_missing = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body)
    assert r_missing.status_code == 401
    assert r_missing.json()["error"] == "MISSING_HMAC_HEADERS"

    # 3. APP_MASTER_KEY prohibited -> 403
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        r_master = client.post(
            OCR_AUTO_PAID_SETTLE_PATH,
            content=raw_body,
            headers={"X-Master-Key": TEST_APP_MASTER_KEY},
        )
    assert r_master.status_code == 403
    assert r_master.json()["error"] == "APP_MASTER_KEY_FORBIDDEN"

    # 4. Expired timestamp -> 403
    old_headers = _build_inbox_signed_headers(
        raw_body=raw_body,
        timestamp=int(time.time()) - 900,
    )
    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        r_exp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=old_headers)
    assert r_exp.status_code == 403
    assert r_exp.json()["error"] == "TIMESTAMP_OUT_OF_WINDOW"

    assert all(not c.rpc_calls for c in conns)


def test_hmac_invalid_tampered_and_query_string_rejected(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(claimed_nonces=claimed_nonces)
        conns.append(c)
        return c

    original_body = json.dumps(_valid_payload(expected_amount_idr=150000)).encode("utf-8")
    tampered_body = json.dumps(_valid_payload(expected_amount_idr=100)).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=original_body)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        r_tamper = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=tampered_body, headers=headers)
        r_query = client.post(f"{OCR_AUTO_PAID_SETTLE_PATH}?override=1", content=original_body, headers=headers)

    assert r_tamper.status_code == 403
    assert r_tamper.json()["error"] == "INVALID_HMAC_SIGNATURE"
    assert r_query.status_code == 400
    assert r_query.json()["error"] == "QUERY_PARAMETERS_FORBIDDEN"
    assert all(not c.rpc_calls for c in conns)


def test_replay_nonce_and_replay_store_outage_fail_closed(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(
            claimed_nonces=claimed_nonces,
            rpc_response={"ok": True, "settled": True, "paid_only_metered": True},
        )
        conns.append(c)
        return c

    raw_body = json.dumps(_valid_payload()).encode("utf-8")
    fixed_nonce = str(uuid.uuid4())
    headers = _build_inbox_signed_headers(raw_body=raw_body, nonce=fixed_nonce)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        first = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)
        second = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert first.status_code == 200
    assert second.status_code == 403
    assert second.json()["error"] == "DUPLICATE_NONCE_REPLAY"
    assert sum(len(c.rpc_calls) for c in conns) == 1

    # Replay store outage -> 503 with zero secret/stack leak
    def _outage_factory():
        return _FakeConnection(replay_db_error=RuntimeError("password=supersecret db down"))

    headers2 = _build_inbox_signed_headers(raw_body=raw_body)
    with patch.object(payment_route, "get_db_connection", side_effect=_outage_factory):
        r_outage = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers2)
    assert r_outage.status_code == 503
    assert r_outage.json()["error"] == "REPLAY_STORE_UNAVAILABLE"
    assert "supersecret" not in r_outage.text


@pytest.mark.parametrize(
    "override,expected_error",
    [
        ({"proof_sha256": "not-a-sha256"}, "INVALID_PAYLOAD"),
        ({"evidence_id": "not-a-uuid"}, "INVALID_PAYLOAD"),
        ({"reference_number": "   "}, "INVALID_PAYLOAD"),
        ({"idempotency_key": ""}, "INVALID_PAYLOAD"),
        ({"expected_amount_idr": 0}, "INVALID_PAYLOAD"),
        ({"expected_amount_idr": -500}, "INVALID_PAYLOAD"),
        ({"expected_amount_idr": True}, "INVALID_PAYLOAD"),
        ({"expected_amount_idr": 150000, "amount_idr": 100000}, "INVALID_PAYLOAD"),
        ({"payment_source": "XENDIT"}, "INVALID_PAYLOAD"),
        ({"confidence_score": 1.5}, "INVALID_PAYLOAD"),
        ({"tamper_signals": ["FONT_MISMATCH"]}, "TAMPER_SIGNALS_PRESENT"),
        ({"settled_at": "not-a-date"}, "INVALID_PAYLOAD"),
    ],
)
def test_invalid_payload_rejected_422_zero_rpc_calls(monkeypatch, override, expected_error):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(claimed_nonces=claimed_nonces)
        conns.append(c)
        return c

    raw_body = json.dumps(_valid_payload(**override)).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == 422
    assert resp.json()["ok"] is False
    assert resp.json()["settled"] is False
    assert resp.json()["error"] == expected_error
    assert all(not c.rpc_calls for c in conns)


def test_malformed_json_and_invalid_order_id_rejected(monkeypatch):
    _setup_hmac_env(monkeypatch)
    client = _make_client()

    bad_json = b"{broken"
    with patch.object(payment_route, "get_db_connection", side_effect=lambda: _FakeConnection()):
        r_json = client.post(
            OCR_AUTO_PAID_SETTLE_PATH,
            content=bad_json,
            headers=_build_inbox_signed_headers(raw_body=bad_json),
        )
    assert r_json.status_code == 400
    assert r_json.json()["error"] == "INVALID_JSON_BODY"

    bad_order = json.dumps(_valid_payload(order_id="bad order id;DROP")).encode("utf-8")
    with patch.object(payment_route, "get_db_connection", side_effect=lambda: _FakeConnection()):
        r_ord = client.post(
            OCR_AUTO_PAID_SETTLE_PATH,
            content=bad_order,
            headers=_build_inbox_signed_headers(raw_body=bad_order),
        )
    assert r_ord.status_code == 422
    assert r_ord.json()["error"] == "INVALID_ORDER_ID"


@pytest.mark.parametrize(
    "rpc_error,expected_status",
    [
        ("DAILY_RISK_CAP_EXCEEDED", 409),
        ("RISK_CAP_EXCEEDED", 409),
        ("OCR_OPT_IN_DISABLED", 403),
        ("DUPLICATE_PROOF_SHA256", 409),
        ("DUPLICATE_REFERENCE_NUMBER", 409),
        ("CONCURRENT_STATUS_CONFLICT", 409),
        ("ALREADY_PAID", 409),
        ("NON_MANUAL_OR_SUBSCRIPTION_ORDER", 403),
        ("TENANT_BINDING_MISMATCH", 403),
        ("ORDER_NOT_FOUND", 404),
        ("TENANT_NOT_FOUND", 404),
        ("AMOUNT_EXACT_MATCH_FAILED", 422),
        ("INVOICE_EXPIRED", 409),
        ("MISSING_REQUIRED_PARAMETERS", 422),
        ("UNKNOWN_NEW_CODE", 409),
    ],
)
def test_rpc_fail_closed_error_code_mapping(monkeypatch, rpc_error, expected_status):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    rpc_payload: Dict[str, Any] = {"ok": False, "settled": False, "error": rpc_error}
    if rpc_error == "DAILY_RISK_CAP_EXCEEDED":
        rpc_payload.update({"day_wib": "2026-12-25", "daily_used_idr": 1900000, "daily_cap_idr": 2000000})

    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(claimed_nonces=claimed_nonces, rpc_response=rpc_payload)
        conns.append(c)
        return c

    raw_body = json.dumps(_valid_payload()).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == expected_status
    body = resp.json()
    assert body["ok"] is False
    assert body["settled"] is False
    assert body["error"] == rpc_error
    assert body["code"] == rpc_error
    if rpc_error == "DAILY_RISK_CAP_EXCEEDED":
        assert body["day_wib"] == "2026-12-25"
        assert body["daily_used_idr"] == 1900000
        assert body["daily_cap_idr"] == 2000000

    rpc_conn = [c for c in conns if c.rpc_calls][0]
    rpc_idx = rpc_conn.events.index("RPC")
    assert rpc_conn.events[rpc_idx + 1] == "ROLLBACK"
    assert "RESET_ROLE" in rpc_conn.events[rpc_idx + 1 :]
    assert rpc_conn.closed is True


def test_rpc_exception_returns_sanitized_503_without_stack_or_secret(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()

    def _factory():
        return _FakeConnection(
            claimed_nonces=claimed_nonces,
            rpc_error=RuntimeError("psycopg2 internal secret=sk_live_99999 traceback"),
        )

    raw_body = json.dumps(_valid_payload()).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code == 503
    assert resp.json() == {
        "ok": False,
        "settled": False,
        "error": "SETTLEMENT_RPC_UNAVAILABLE",
        "code": "SETTLEMENT_RPC_UNAVAILABLE",
    }
    assert "sk_live_99999" not in resp.text
    assert "traceback" not in resp.text.lower()


def test_non_uuid_tenant_id_rejected_before_rpc(monkeypatch):
    _setup_hmac_env(monkeypatch)
    claimed_nonces: set = set()
    conns: List[_FakeConnection] = []

    def _factory():
        c = _FakeConnection(claimed_nonces=claimed_nonces)
        conns.append(c)
        return c

    raw_body = json.dumps(_valid_payload(tenant_id="not-a-uuid")).encode("utf-8")
    headers = _build_inbox_signed_headers(raw_body=raw_body)
    client = _make_client()

    with patch.object(payment_route, "get_db_connection", side_effect=_factory):
        resp = client.post(OCR_AUTO_PAID_SETTLE_PATH, content=raw_body, headers=headers)

    assert resp.status_code in (403, 422)
    assert resp.json()["ok"] is False
    assert resp.json()["settled"] is False
    assert all(not c.rpc_calls for c in conns)


def test_map_invalid_rpc_payload_fails_closed():
    status_code, body = map_ocr_rpc_result_to_http(None)
    assert status_code == 503
    assert body["error"] == "SETTLEMENT_RPC_INVALID_RESPONSE"

    req = OcrAutoPaidSettleRequest.model_validate(_valid_payload())
    fake_conn = _FakeConnection(rpc_response='{"ok": false, "settled": false, "error": "CONCURRENT_STATUS_CONFLICT"}')
    sc2, body2 = invoke_fn_settle_ocr_vision_auto_paid(
        payload=req,
        canonical_tenant_id=TENANT_ID,
        canonical_tenant_slug=TENANT_SLUG,
        db_conn_factory=lambda: fake_conn,
    )
    assert sc2 == 409
    assert body2["error"] == "CONCURRENT_STATUS_CONFLICT"
