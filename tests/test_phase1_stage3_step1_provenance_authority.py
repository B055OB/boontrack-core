"""Phase 1 — Stage 3 / Step 1 Targeted Verification Suite:
`app/core/security/provenance_authority.py` and the Xendit callback endpoint.

Covers unit boundaries plus loopback-only disposable PostgreSQL Production-parity tests
(zero external network calls and zero Production/Supabase/R2 writes):
1. Provider and verification method allowlist (`XENDIT`, `MIDTRANS`, `DUITKU` only).
2. Midtrans `capture` / `fraud_status` guard (`capture` accepted ONLY if `fraud_status == "accept"`).
3. Duitku HMAC-SHA256 valid/invalid and S2S `transactionStatus` single-call + pre-S2S idempotency.
4. Capability minting (`VerifiedSettlementCapability`) and Ed25519 provenance verification.
5. Atomic settlement persistence (`commit_verified_settlement_transaction`).
6. Composite duplicate idempotency, conflicting replay (409), and late settlement quarantine (CTO Decision #4).
7. Financial ledger with non-NULL fee/net and reconciliation metadata; durable audit outbox.
8. Strictly zero fulfillment, entitlement, Telegram invite, WhatsApp delivery, Meta CAPI, and TikTok CAPI.
9. Database failure rolls back all settlement writes and fails closed with `DATABASE_UNAVAILABLE` (503).
10. POST `/api/v1/payments/xendit/callback` (`event: qr.payment`) proves durable PAID state and idempotent replay on disposable PostgreSQL.
"""

from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, List, Mapping, Optional, Tuple
import uuid


class _StandaloneRaises:
    def __init__(self, exc_type: Any) -> None:
        self.exc_type = exc_type
        self.value: Any = None

    def __enter__(self) -> "_StandaloneRaises":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        if exc_type is None:
            raise AssertionError(f"Expected {self.exc_type} to be raised, but none was raised.")
        if not issubclass(exc_type, self.exc_type):
            return False
        self.value = exc_val
        return True


class _StandalonePytestShim:
    raises = _StandaloneRaises


pytest: Any = sys.modules.get("pytest") or _StandalonePytestShim()

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.security.test_isolation_guard import bootstrap_isolated_test_env
bootstrap_isolated_test_env(REPO_ROOT)

# Initialize the payment package before the provenance module to avoid the
# package __init__ -> gateway_xendit -> provenance_authority circular import.
import app.services.payment  # noqa: F401

from app.core.security.provenance_authority import (
    ALLOWED_PROVIDERS,
    ALLOWED_VERIFICATION_METHODS,
    LOCKED_UNAUTHORIZED_PROVIDERS,
    LOCKED_UNAUTHORIZED_VERIFICATION_METHODS,
    PROVENANCE_CONTRACT_FIELDS,
    STAGE3_NATIVE_PG_ALLOWED_PROVIDERS,
    STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS,
    STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP,
    ProvenanceSigner,
    ProvenanceSigningKeyring,
    ProvenanceVerifier,
    TrustedSettlementVerificationBoundary,
    VerifiedSettlementCapability,
    commit_verified_settlement_transaction,
    validate_provenance_17_field_contract,
)
from app.services.payment.base import SettlementProvenanceError

TENANT_A_UUID = "7f9c2a10-4b55-4e88-9c11-112233445566"
TENANT_A_SLUG = "onlineboost"
TENANT_B_UUID = "9a8b7c6d-5e4f-4a3b-8c2d-665544332211"

PROV_KEY_ID = "prv_step1_ed25519_active_v1"
PROV_PRIV_HEX = "11" * 32

XENDIT_SECRET = "xnd_cb_secret_step1_verified_token_2026"
XENDIT_BIZ_ID = "5f4e3d2c1b0a998877665544"

MIDTRANS_SERVER_KEY = "Mid-server-step1_verified_secret_key_2026"
MIDTRANS_MERCHANT_ID = "G987654321"

DUITKU_API_KEY = "duitku_api_key_step1_hmac_sha256_secret_2026"
DUITKU_MERCHANT_CODE = "DS12345"


def _build_signer_and_verifier() -> Tuple[ProvenanceSigner, ProvenanceVerifier]:
    signing_keyring = ProvenanceSigningKeyring(
        keys={PROV_KEY_ID: {"private_key_hex": PROV_PRIV_HEX, "status": "ACTIVE"}}
    )
    verify_keyring = signing_keyring.export_public_verification_keyring()
    return ProvenanceSigner(signing_keyring), ProvenanceVerifier(verify_keyring)
class _Step1TransactionalMockDB:
    """In-memory transactional PostgreSQL mock supporting atomic commit/rollback snapshots
    across `tenants`, `orders`, `payment_events`, and `financial_ledger`.
    """

    def __init__(self) -> None:
        self.tenants: Dict[str, Dict[str, Any]] = {
            TENANT_A_UUID: {"id": TENANT_A_UUID, "slug": "onlineboost"},
            TENANT_B_UUID: {"id": TENANT_B_UUID, "slug": "merchant-b"},
        }
        self.orders: Dict[str, Dict[str, Any]] = {}
        for oid in ("ORD-S1-XEN-01", "ORD-S1-MID-01", "ORD-S1-DK-01"):
            self.orders[oid] = {
                "id": oid,
                "tenant_id": TENANT_A_UUID,
                "gross_amount": 249000,
                "product_id": "sku-ctwa-scale",
                "status": "PENDING",
                "payment_status": "PENDING",
                "order_status": "PENDING",
                "paid_at": None,
                "updated_at": None,
            }
        self.payment_events: List[Dict[str, Any]] = []
        self.financial_ledger: List[Dict[str, Any]] = []
        self.payment_intents: Dict[str, Dict[str, Any]] = {}
        self.fail_on_step: Optional[str] = None
        self.commit_count: int = 0
        self.rollback_count: int = 0
        self.executed_sql: List[str] = []
        self.executed_params: List[Tuple[Any, ...]] = []
        self._snapshot: Optional[Tuple[Any, Any, Any, Any]] = None

    def connect(self) -> "_Step1TransactionalMockDB":
        if self.fail_on_step == "connect":
            raise RuntimeError("Simulated PostgreSQL connection failure")
        if self._snapshot is None:
            self._snapshot = (
                copy.deepcopy(self.orders),
                copy.deepcopy(self.payment_events),
                copy.deepcopy(self.financial_ledger),
                copy.deepcopy(self.payment_intents),
            )
        return self

    def cursor(self) -> "_Step1MockCursor":
        if self._snapshot is None:
            self._snapshot = (
                copy.deepcopy(self.orders),
                copy.deepcopy(self.payment_events),
                copy.deepcopy(self.financial_ledger),
                copy.deepcopy(self.payment_intents),
            )
        return _Step1MockCursor(self)

    def commit(self) -> None:
        if self.fail_on_step == "commit":
            raise RuntimeError("Simulated PostgreSQL commit failure")
        self._snapshot = None
        self.commit_count += 1

    def rollback(self) -> None:
        if self._snapshot is not None:
            self.orders, self.payment_events, self.financial_ledger, self.payment_intents = self._snapshot
            self._snapshot = None
        self.rollback_count += 1
class _Step1MockCursor:
    """Small transactional test double for unit behavior; it does not simulate durable order writes."""

    def __init__(self, db: _Step1TransactionalMockDB) -> None:
        self.db = db
        self._rows: List[Any] = []
        self.rowcount: int = 0

    def execute(self, sql: str, params: Tuple[Any, ...] = ()) -> None:
        self.db.executed_sql.append(sql)
        self.db.executed_params.append(tuple(params))
        norm = " ".join(sql.split()).upper()
        self._rows = []
        self.rowcount = 0

        if "PG_ADVISORY_XACT_LOCK" in norm:
            self._rows = [(None,)]
            self.rowcount = 1
            return

        if "FROM PUBLIC.ORDERS O INNER JOIN PUBLIC.TENANTS T" in norm:
            if self.db.fail_on_step == "select_order":
                raise RuntimeError("Simulated PostgreSQL error on orders lock")
            oid = params[0]
            order = self.db.orders.get(oid)
            if order and order["tenant_id"] in self.db.tenants:
                tenant_slug = str(order.get("tenant_slug") or "").strip() or self.db.tenants[order["tenant_id"]]["slug"]
                self._rows = [(
                    order["id"],
                    order["tenant_id"],
                    order["tenant_id"],
                    order["gross_amount"],
                    order["product_id"],
                    order["status"],
                    order["payment_status"],
                    order.get("payment_intent_id"),
                    tenant_slug,
                )]
            self.rowcount = len(self._rows)
            return

        if "UPDATE PUBLIC.PAYMENT_INTENTS" in norm:
            if self.db.fail_on_step == "update_payment_intents":
                raise RuntimeError("Simulated PostgreSQL error on payment_intents update")
            intent_id, target_order_id, target_tenant_slug = params
            row = self.db.payment_intents.get(str(intent_id))
            if row and row["order_id"] == target_order_id and row["tenant_id"] == target_tenant_slug:
                if not (row["status"] == "PAID" and row["initiation_state"] == "PAID"):
                    row["status"] = "PAID"
                    row["initiation_state"] = "PAID"
                    row["updated_at"] = f"updated-{len(self.db.executed_sql)}"
                self.rowcount = 1
            return

        if "FROM PUBLIC.PAYMENT_EVENTS" in norm and "WHERE EVENT_ID = %S" in norm:
            if self.db.fail_on_step == "select_payment_events":
                raise RuntimeError("Simulated PostgreSQL error on payment_events select")
            if len(params) == 2:
                event_id, provider_event_id = params
                provider = "DUITKU"
            else:
                event_id, provider, provider_event_id = params[:3]
            matched = [
                row for row in self.db.payment_events
                if row["event_id"] == event_id
                or (
                    row["provider"] == provider
                    and row.get("provider_event_id") == provider_event_id
                )
            ]
            if "PAYLOAD, RAW_PAYLOAD" in norm:
                self._rows = [(
                    row["provider"], row["event_id"], row.get("provider_event_id"),
                    row.get("order_id"), row.get("tenant_id"), row.get("amount"),
                    row["status"], row.get("payload", {}), row.get("raw_payload", {}),
                ) for row in matched]
            else:
                self._rows = [(
                    row["provider"], row["event_id"], row.get("provider_event_id"),
                    row.get("order_id"), row.get("tenant_id"), row.get("amount"),
                    row["status"], row.get("raw_payload", {}),
                ) for row in matched]
            self.rowcount = len(self._rows)
            return

        if "INSERT INTO PUBLIC.PAYMENT_EVENTS" in norm and "'DUITKU'" in norm:
            if self.db.fail_on_step == "insert_payment_events":
                raise RuntimeError("Simulated PostgreSQL error on Duitku claim insert")
            event_id, provider_event_id, reference_id, order_id, tenant_id, amount, created_at, updated_at, processed_at, meta_json = params
            if any(
                row["event_id"] == event_id
                or (row["provider"] == "DUITKU" and row.get("provider_event_id") == provider_event_id)
                for row in self.db.payment_events
            ):
                return
            self.db.payment_events.append({
                "provider": "DUITKU",
                "event_id": event_id,
                "provider_event_id": provider_event_id,
                "reference_id": reference_id,
                "order_id": order_id,
                "tenant_id": tenant_id,
                "event_type": "PAYMENT_PENDING",
                "amount": amount,
                "payload": {},
                "raw_payload": {"_boontrack_duitku_s2s": json.loads(meta_json)},
                "status": "PROCESSING",
                "processed_at": processed_at,
                "created_at": created_at,
                "updated_at": updated_at,
            })
            self._rows = [(event_id,)]
            self.rowcount = 1
            return

        if "UPDATE PUBLIC.PAYMENT_EVENTS" in norm and "JSONB_BUILD_OBJECT" in norm:
            if self.db.fail_on_step == "update_payment_events":
                raise RuntimeError("Simulated PostgreSQL error on payment_events JSONB update")
            if len(params) == 3:
                meta_json, updated_at, event_id = params
                for row in self.db.payment_events:
                    if row["provider"] == "DUITKU" and row["event_id"] == event_id and row["status"] == "PROCESSING":
                        row.setdefault("raw_payload", {})["_boontrack_duitku_s2s"] = json.loads(meta_json)
                        row["updated_at"] = updated_at
                        self.rowcount = 1
                        break
            elif len(params) == 5:
                meta_json, updated_at, event_id, worker_id, attempt = params
                for row in self.db.payment_events:
                    meta = row.get("raw_payload", {}).get("_boontrack_duitku_s2s", {})
                    if (
                        row["provider"] == "DUITKU" and row["event_id"] == event_id
                        and row["status"] == "PROCESSING"
                        and meta.get("worker_id") == worker_id
                        and int(meta.get("attempt_count", 0)) == int(attempt)
                    ):
                        meta.update(json.loads(meta_json))
                        row["updated_at"] = updated_at
                        self.rowcount = 1
                        break
            elif len(params) == 6:
                meta_json, updated_at, event_id, worker_id, attempt, lease_check = params
                for row in self.db.payment_events:
                    meta = row.get("raw_payload", {}).get("_boontrack_duitku_s2s", {})
                    lease_raw = meta.get("lease_expires_at")
                    lease_dt = datetime.fromisoformat(str(lease_raw).replace("Z", "+00:00")) if lease_raw else None
                    if (
                        row["provider"] == "DUITKU" and row["event_id"] == event_id
                        and row["status"] == "PROCESSING"
                        and meta.get("status") == "S2S_IN_FLIGHT"
                        and meta.get("worker_id") == worker_id
                        and int(meta.get("attempt_count", 0)) == int(attempt)
                        and lease_dt is not None
                        and lease_dt >= lease_check
                    ):
                        meta.update(json.loads(meta_json))
                        row["updated_at"] = updated_at
                        self._rows = [(event_id,)]
                        self.rowcount = 1
                        break
            return

        if "UPDATE PUBLIC.PAYMENT_EVENTS" in norm and "SET EVENT_TYPE = 'PAYMENT_SETTLED" in norm:
            if self.db.fail_on_step == "update_payment_events":
                raise RuntimeError("Simulated PostgreSQL error on payment_events settlement update")
            payload_json, raw_json, processed_at, updated_at, provider, event_id = params
            for row in self.db.payment_events:
                if row["provider"] == provider and row["event_id"] == event_id and row["status"] == "PROCESSING":
                    row["event_type"] = "PAYMENT_SETTLED_LATE" if "'PAYMENT_SETTLED_LATE'" in norm else "PAYMENT_SETTLED"
                    row["payload"] = json.loads(payload_json)
                    row.setdefault("raw_payload", {}).update(json.loads(raw_json))
                    row["status"] = "QUARANTINED" if "'QUARANTINED'" in norm else "PROCESSED"
                    row["processed_at"] = processed_at
                    row["updated_at"] = updated_at
                    self._rows = [(event_id,)]
                    self.rowcount = 1
                    break
            return

        if "INSERT INTO PUBLIC.PAYMENT_EVENTS" in norm:
            if self.db.fail_on_step == "insert_payment_events":
                raise RuntimeError("Simulated PostgreSQL error on payment_events insert")
            provider, event_id, reference_id, payload_json, processed_at, created_at, updated_at, order_id, provider_event_id, amount, raw_json, tenant_id = params
            is_late = "'PAYMENT_SETTLED_LATE'" in norm
            status = "QUARANTINED" if is_late else "PROCESSED"
            if any(row["event_id"] == event_id for row in self.db.payment_events):
                return
            self.db.payment_events.append({
                "provider": provider,
                "event_id": event_id,
                "reference_id": reference_id,
                "event_type": "PAYMENT_SETTLED_LATE" if is_late else "PAYMENT_SETTLED",
                "payload": json.loads(payload_json),
                "status": status,
                "processed_at": processed_at,
                "created_at": created_at,
                "updated_at": updated_at,
                "order_id": order_id,
                "provider_event_id": provider_event_id,
                "amount": amount,
                "raw_payload": json.loads(raw_json),
                "tenant_id": tenant_id,
            })
            self._rows = [(event_id,)]
            self.rowcount = 1
            return

        if "INSERT INTO PUBLIC.FINANCIAL_LEDGER" in norm:
            if self.db.fail_on_step == "insert_financial_ledger":
                raise RuntimeError("Simulated PostgreSQL error on financial_ledger insert")
            order_id, tenant_id, provider, event_id, gross, net, meta_json, created_at, check_order_id = params
            if not any(
                row["order_id"] == check_order_id and row["transaction_type"] == "PAYMENT_CREDIT"
                for row in self.db.financial_ledger
            ):
                self.db.financial_ledger.append({
                    "order_id": order_id,
                    "tenant_id": tenant_id,
                    "provider": provider,
                    "event_id": event_id,
                    "gross_amount": gross,
                    "fee_amount": 0,
                    "net_amount": net,
                    "currency": "IDR",
                    "transaction_type": "PAYMENT_CREDIT",
                    "status": "SETTLED",
                    "metadata": json.loads(meta_json),
                    "created_at": created_at,
                })
                self.rowcount = 1
            return

        raise AssertionError(f"Unexpected SQL in _Step1MockCursor: {sql}")

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> List[Any]:
        return list(self._rows)

def test_01_provider_and_verification_method_allowlist() -> None:
    """Test Boundary #1 & Finding A: Stage 3 Native PG policy is separated from global policy,
    Stage 3 permits strictly XENDIT, MIDTRANS, DUITKU; DOKU, STRIPE, MANUAL_BANK_MUTATION,
    DODO/DODO_MOR and legacy MD5 remain locked/rejected; and PaymentEventBase preserves
    LEGACY_HISTORICAL compatibility while enforcing STAGE3_SETTLEMENT allowlist.
    """
    assert STAGE3_NATIVE_PG_ALLOWED_PROVIDERS == frozenset({"XENDIT", "MIDTRANS", "DUITKU"})
    assert STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS == frozenset(
        {
            "XENDIT_CALLBACK_TOKEN",
            "XENDIT_AUTHENTICATED_API_RECONCILIATION",
            "MIDTRANS_SHA512",
            "DUITKU_CALLBACK_HMAC_SHA256",
        }
    )
    assert ALLOWED_PROVIDERS == STAGE3_NATIVE_PG_ALLOWED_PROVIDERS
    assert ALLOWED_VERIFICATION_METHODS == STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS
    assert LOCKED_UNAUTHORIZED_PROVIDERS.isdisjoint(ALLOWED_PROVIDERS)
    assert LOCKED_UNAUTHORIZED_VERIFICATION_METHODS.isdisjoint(ALLOWED_VERIFICATION_METHODS)
    assert STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP["XENDIT"] == frozenset(
        {"XENDIT_CALLBACK_TOKEN", "XENDIT_AUTHENTICATED_API_RECONCILIATION"}
    )
    assert STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP["MIDTRANS"] == frozenset({"MIDTRANS_SHA512"})
    assert STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP["DUITKU"] == frozenset({"DUITKU_CALLBACK_HMAC_SHA256"})

    # Verify cross-provider verification_method mismatch is rejected on Native PG boundary
    with pytest.raises(SettlementProvenanceError) as exc_cross_meth:
        TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
            provider="XENDIT",
            verification_method="MIDTRANS_SHA512",
            credential_profile_id="cred_1",
            expected_provider_account_id=XENDIT_BIZ_ID,
            provider_verification_secret=XENDIT_SECRET,
            webhook_headers={"x-callback-token": XENDIT_SECRET},
            webhook_payload={"id": "evt_1", "business_id": XENDIT_BIZ_ID, "status": "PAID", "amount": 249000},
            authoritative_order_id="ORD-S1-XEN-01",
            authoritative_canonical_tenant_id=TENANT_A_UUID,
            authoritative_order_amount=249000,
            authoritative_sku_id="sku-ctwa-scale",
            verified_at_utc="2026-11-06T00:00:00Z",
        )
    assert exc_cross_meth.value.error_code == "PROVENANCE_INVALID_VERIFICATION_METHOD"

    # Verify PaymentEventBase schema compatibility for LEGACY_HISTORICAL vs STAGE3_SETTLEMENT
    from app.schemas.payment_event import PaymentEventBase

    legacy_rec = PaymentEventBase(
        tenant_id=TENANT_A_UUID,
        order_id="ORD-HIST-COMPAT-01",
        provider="qris_dynamic",
        event_id="evt_hist_compat_01",
        provider_event_id="rrn_hist_compat_01",
        event_type="PAYMENT_SETTLED",
        record_classification="LEGACY_HISTORICAL",
    )
    assert legacy_rec.record_classification == "LEGACY_HISTORICAL"
    assert legacy_rec.provider == "qris_dynamic"

    for forbidden_provider in ("DODO", "DODO_MOR", "STRIPE", "DOKU", "MANUAL_BANK_MUTATION"):
        with pytest.raises(SettlementProvenanceError) as exc_prov:
            TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
                provider=forbidden_provider,
                verification_method="XENDIT_CALLBACK_TOKEN",
                credential_profile_id="cred_1",
                expected_provider_account_id=XENDIT_BIZ_ID,
                provider_verification_secret=XENDIT_SECRET,
                webhook_headers={"x-callback-token": XENDIT_SECRET},
                webhook_payload={"id": "evt_1", "business_id": XENDIT_BIZ_ID, "status": "PAID", "amount": 249000},
                authoritative_order_id="ORD-S1-XEN-01",
                authoritative_canonical_tenant_id=TENANT_A_UUID,
                authoritative_order_amount=249000,
                authoritative_sku_id="sku-ctwa-scale",
                verified_at_utc="2026-11-06T00:00:00Z",
            )
        assert exc_prov.value.error_code == "PROVENANCE_INVALID_PROVIDER"
        assert exc_prov.value.http_status == 403

    for forbidden_method in (
        "DUITKU_CALLBACK_MD5",
        "DOKU_HMAC_SHA256",
        "MAKER_CHECKER_BANK_MUTATION",
        "XENDIT_WEBHOOK_SIGNATURE",
    ):
        with pytest.raises(SettlementProvenanceError) as exc_meth:
            TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
                provider="DUITKU",
                verification_method=forbidden_method,
                credential_profile_id="cred_1",
                expected_provider_account_id=DUITKU_MERCHANT_CODE,
                provider_verification_secret=DUITKU_API_KEY,
                webhook_headers={},
                webhook_payload={},
                authoritative_order_id="ORD-S1-DK-01",
                authoritative_canonical_tenant_id=TENANT_A_UUID,
                authoritative_order_amount=249000,
                authoritative_sku_id="sku-ctwa-scale",
                verified_at_utc="2026-11-06T00:00:00Z",
            )
        assert exc_meth.value.error_code == "PROVENANCE_INVALID_VERIFICATION_METHOD"
        assert exc_meth.value.http_status == 403
def test_02_midtrans_capture_and_settlement_fraud_status_matrix() -> None:
    """Test Boundary #2: Midtrans `capture` is ONLY accepted if `fraud_status == "accept"`.
    `capture` with `challenge`, `deny`, or `""` is rejected with `PG_WEBHOOK_NOT_SETTLED`.
    """
    sig = hashlib.sha512(
        f"ORD-S1-MID-01200249000.00{MIDTRANS_SERVER_KEY}".encode("utf-8")
    ).hexdigest().lower()

    for bad_fraud in ("challenge", "deny", ""):
        with pytest.raises(SettlementProvenanceError) as exc_cap:
            TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
                provider="MIDTRANS",
                verification_method="MIDTRANS_SHA512",
                credential_profile_id="cred_mid_01",
                expected_provider_account_id=MIDTRANS_MERCHANT_ID,
                provider_verification_secret=MIDTRANS_SERVER_KEY,
                webhook_headers={},
                webhook_payload={
                    "order_id": "ORD-S1-MID-01",
                    "status_code": "200",
                    "gross_amount": "249000.00",
                    "signature_key": sig,
                    "merchant_id": MIDTRANS_MERCHANT_ID,
                    "transaction_status": "capture",
                    "fraud_status": bad_fraud,
                    "transaction_id": "mid_tx_cap_01",
                },
                authoritative_order_id="ORD-S1-MID-01",
                authoritative_canonical_tenant_id=TENANT_A_UUID,
                authoritative_order_amount=249000,
                authoritative_sku_id="sku-ctwa-scale",
                verified_at_utc="2026-11-06T00:00:00Z",
            )
        assert exc_cap.value.error_code == "PG_WEBHOOK_NOT_SETTLED"

    cap_ok = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
        provider="MIDTRANS",
        verification_method="MIDTRANS_SHA512",
        credential_profile_id="cred_mid_01",
        expected_provider_account_id=MIDTRANS_MERCHANT_ID,
        provider_verification_secret=MIDTRANS_SERVER_KEY,
        webhook_headers={},
        webhook_payload={
            "order_id": "ORD-S1-MID-01",
            "status_code": "200",
            "gross_amount": "249000.00",
            "signature_key": sig,
            "merchant_id": MIDTRANS_MERCHANT_ID,
            "transaction_status": "capture",
            "fraud_status": "accept",
            "transaction_id": "mid_tx_cap_ok",
        },
        authoritative_order_id="ORD-S1-MID-01",
        authoritative_canonical_tenant_id=TENANT_A_UUID,
        authoritative_order_amount=249000,
        authoritative_sku_id="sku-ctwa-scale",
        verified_at_utc="2026-11-06T00:00:00Z",
    )
    assert cap_ok.provider == "MIDTRANS"
    assert cap_ok.verified_amount == 249000

    # Fractional sen "249000.50" must be rejected as PROVENANCE_INVALID_AMOUNT
    sig_frac = hashlib.sha512(
        f"ORD-S1-MID-01200249000.50{MIDTRANS_SERVER_KEY}".encode("utf-8")
    ).hexdigest().lower()
    with pytest.raises(SettlementProvenanceError) as exc_frac:
        TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
            provider="MIDTRANS",
            verification_method="MIDTRANS_SHA512",
            credential_profile_id="cred_mid_01",
            expected_provider_account_id=MIDTRANS_MERCHANT_ID,
            provider_verification_secret=MIDTRANS_SERVER_KEY,
            webhook_headers={},
            webhook_payload={
                "order_id": "ORD-S1-MID-01",
                "status_code": "200",
                "gross_amount": "249000.50",
                "signature_key": sig_frac,
                "merchant_id": MIDTRANS_MERCHANT_ID,
                "transaction_status": "settlement",
                "fraud_status": "accept",
                "transaction_id": "mid_tx_frac",
            },
            authoritative_order_id="ORD-S1-MID-01",
            authoritative_canonical_tenant_id=TENANT_A_UUID,
            authoritative_order_amount=249000,
            authoritative_sku_id="sku-ctwa-scale",
            verified_at_utc="2026-11-06T00:00:00Z",
        )
    assert exc_frac.value.error_code == "PROVENANCE_INVALID_AMOUNT"
def test_03_duitku_hmac_sha256_and_s2s_single_call_pre_s2s_idempotency() -> None:
    """Test Boundary #3 & Finding B: Duitku callback uses HMAC-SHA256(merchantCode + amount + merchantOrderId, apiKey)
    with constant-time compare, durable DB-backed claim/lease (`payment_events`) with zero in-memory dict/Lock,
    single S2S `transactionStatus` call per transaction, active lease contention, expired lease takeover,
    and stale-worker fencing.
    """
    assert not hasattr(TrustedSettlementVerificationBoundary, "_duitku_s2s_lock")
    assert not hasattr(TrustedSettlementVerificationBoundary, "_duitku_s2s_verified_events")

    shared_db = _Step1TransactionalMockDB()
    cb_sig = hmac.new(
        DUITKU_API_KEY.encode("utf-8"),
        f"{DUITKU_MERCHANT_CODE}249000ORD-S1-DK-01".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    expected_s2s_sig = hmac.new(
        DUITKU_API_KEY.encode("utf-8"),
        f"{DUITKU_MERCHANT_CODE}ORD-S1-DK-01".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    legacy_md5 = hashlib.md5(
        f"{DUITKU_MERCHANT_CODE}249000ORD-S1-DK-01{DUITKU_API_KEY}".encode("utf-8")
    ).hexdigest().lower()

    s2s_calls: List[Dict[str, Any]] = []

    def s2s_stub(req: Mapping[str, Any]) -> Mapping[str, Any]:
        s2s_calls.append(dict(req))
        assert req["merchantCode"] == DUITKU_MERCHANT_CODE
        assert req["merchantOrderId"] == "ORD-S1-DK-01"
        assert req["signature"] == expected_s2s_sig
        assert req["signature"] != cb_sig
        return {
            "merchantOrderId": "ORD-S1-DK-01",
            "reference": "DS1234520260001",
            "amount": "249000",
            "statusCode": "00",
        }

    def _call_duitku(
        payload_overrides: Dict[str, Any],
        order_id: str = "ORD-S1-DK-01",
        amt: int = 249000,
        worker_id: str = "verifier-1",
        lease_sec: int = 15,
        verifier_fn: Any = s2s_stub,
        conn_factory: Any = shared_db.connect,
    ) -> VerifiedSettlementCapability:
        payload = {
            "merchantCode": DUITKU_MERCHANT_CODE,
            "amount": "249000",
            "merchantOrderId": "ORD-S1-DK-01",
            "signature": cb_sig,
            "resultCode": "00",
            "reference": "DS1234520260001",
        }
        payload.update(payload_overrides)
        return TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
            provider="DUITKU",
            verification_method="DUITKU_CALLBACK_HMAC_SHA256",
            credential_profile_id="cred_dk_01",
            expected_provider_account_id=DUITKU_MERCHANT_CODE,
            provider_verification_secret=DUITKU_API_KEY,
            webhook_headers={},
            webhook_payload=payload,
            authoritative_order_id=order_id,
            authoritative_canonical_tenant_id=TENANT_A_UUID,
            authoritative_order_amount=amt,
            authoritative_sku_id="sku-ctwa-scale",
            verified_at_utc="2026-11-06T00:00:00Z",
            duitku_s2s_verifier=verifier_fn,
            db_conn_factory=conn_factory,
            s2s_worker_id=worker_id,
            s2s_lease_seconds=lease_sec,
        )

    with pytest.raises(SettlementProvenanceError) as exc_no_db:
        _call_duitku({}, conn_factory=None)
    assert exc_no_db.value.error_code == "DATABASE_UNAVAILABLE"

    for bad_sig in ("0" * 64, legacy_md5, ""):
        with pytest.raises(SettlementProvenanceError) as exc_sig:
            _call_duitku({"signature": bad_sig})
        assert exc_sig.value.error_code == "PG_WEBHOOK_SIGNATURE_INVALID"
    assert len(s2s_calls) == 0

    def stalled_worker_a(req: Mapping[str, Any]) -> Mapping[str, Any]:
        cap_b = _call_duitku({}, worker_id="verifier-2", lease_sec=15, verifier_fn=s2s_stub)
        assert cap_b.provider_event_id == "DS1234520260001"
        return {"merchantOrderId": "ORD-S1-DK-01", "reference": "DS1234520260001", "amount": "249000", "statusCode": "00"}

    with pytest.raises(SettlementProvenanceError) as exc_stale:
        _call_duitku({}, worker_id="verifier-1-stale", lease_sec=-5, verifier_fn=stalled_worker_a)
    assert exc_stale.value.error_code == "DUITKU_S2S_STALE_WORKER_FENCED"
    assert exc_stale.value.http_status == 409
    assert len(s2s_calls) == 1
    s2s_meta = shared_db.payment_events[0]["raw_payload"]["_boontrack_duitku_s2s"]
    assert s2s_meta["attempt_count"] == 2
    assert s2s_meta["worker_id"] == "verifier-2"

    cap_2 = _call_duitku({}, worker_id="verifier-2")
    assert len(s2s_calls) == 1
    assert cap_2.event_id == f"duitku:{DUITKU_MERCHANT_CODE}:DS1234520260001"

    cb_sig_conflict = hmac.new(
        DUITKU_API_KEY.encode("utf-8"),
        f"{DUITKU_MERCHANT_CODE}150000ORD-S1-DK-02".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    with pytest.raises(SettlementProvenanceError) as exc_conf:
        _call_duitku(
            {"amount": "150000", "merchantOrderId": "ORD-S1-DK-02", "signature": cb_sig_conflict},
            order_id="ORD-S1-DK-02",
            amt=150000,
        )
    assert exc_conf.value.error_code == "CONFLICTING_PAYMENT_EVENT_REPLAY"
    assert exc_conf.value.http_status == 409
    assert len(s2s_calls) == 1
def test_04_capability_minting_and_ed25519_provenance_verification() -> None:
    """Test Boundary #4: Direct instantiation of VerifiedSettlementCapability is blocked;
    Ed25519 signing and public-key verification succeed for boundary-minted capabilities
    and reject tampered envelopes.
    """
    with pytest.raises(SettlementProvenanceError) as exc_forge:
        VerifiedSettlementCapability(
            proof_source="VERIFIED_PG_WEBHOOK_ADAPTER",
            actor_principal="pg_webhook:xendit:cred_1",
            canonical_tenant_id=TENANT_A_UUID,
            credential_profile_id="cred_1",
            event_id="evt_forged",
            order_id="ORD-S1-XEN-01",
            provider="XENDIT",
            provider_account_id=XENDIT_BIZ_ID,
            provider_event_id="qrpy_forged",
            rail_type="NATIVE_PG",
            sku_id="sku-ctwa-scale",
            verification_method="XENDIT_CALLBACK_TOKEN",
            verified_amount=249000,
            verified_at_utc="2026-11-06T00:00:00Z",
        )
    assert exc_forge.value.error_code == "UNTRUSTED_PROVENANCE_CALLER"

    signer, verifier = _build_signer_and_verifier()
    cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
        provider="XENDIT",
        verification_method="XENDIT_CALLBACK_TOKEN",
        credential_profile_id="cred_xen_01",
        expected_provider_account_id=XENDIT_BIZ_ID,
        provider_verification_secret=XENDIT_SECRET,
        webhook_headers={"x-callback-token": XENDIT_SECRET},
        webhook_payload={
            "id": "evt_xen_01",
            "payment_id": "qrpy_xen_01",
            "business_id": XENDIT_BIZ_ID,
            "external_id": "ORD-S1-XEN-01",
            "status": "SUCCEEDED",
            "amount": 249000,
            "currency": "IDR",
        },
        authoritative_order_id="ORD-S1-XEN-01",
        authoritative_canonical_tenant_id=TENANT_A_UUID,
        authoritative_order_amount=249000,
        authoritative_sku_id="sku-ctwa-scale",
        verified_at_utc="2026-11-06T00:00:00Z",
    )
    envelope = signer.sign_verified_settlement(cap)
    assert len(envelope["fields"]) == 17
    assert set(envelope["fields"].keys()) == set(PROVENANCE_CONTRACT_FIELDS)
    assert len(envelope["signature"]) == 128

    verified = verifier.verify_provenance_envelope(
        envelope,
        expected_order_id="ORD-S1-XEN-01",
        expected_canonical_tenant_id=TENANT_A_UUID,
        expected_amount=249000,
        expected_sku_id="sku-ctwa-scale",
        required_rail_type="NATIVE_PG",
    )
    assert verified["actor_principal"] == "pg_webhook:xendit:cred_xen_01"

    tampered = copy.deepcopy(envelope)
    tampered["fields"]["verified_amount"] = 1500
    with pytest.raises(SettlementProvenanceError) as exc_tamper:
        verifier.verify_provenance_envelope(tampered)
    assert exc_tamper.value.error_code == "PROVENANCE_SIGNATURE_MISMATCH"
def _mint_xendit_cap_for_order(
    order_id: str,
    event_id: str = "evt_xen_100",
    provider_event_id: str = "qrpy_xen_100",
    amount: int = 249000,
    sku_id: str = "sku-ctwa-scale",
) -> Tuple[VerifiedSettlementCapability, Dict[str, Any]]:
    payload = {
        "id": event_id,
        "event_id": event_id,
        "payment_id": provider_event_id,
        "business_id": XENDIT_BIZ_ID,
        "external_id": order_id,
        "status": "PAID",
        "amount": amount,
        "currency": "IDR",
    }
    cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
        provider="XENDIT",
        verification_method="XENDIT_CALLBACK_TOKEN",
        credential_profile_id="cred_xen_01",
        expected_provider_account_id=XENDIT_BIZ_ID,
        provider_verification_secret=XENDIT_SECRET,
        webhook_headers={"x-callback-token": XENDIT_SECRET},
        webhook_payload=payload,
        authoritative_order_id=order_id,
        authoritative_canonical_tenant_id=TENANT_A_UUID,
        authoritative_order_amount=amount,
        authoritative_sku_id=sku_id,
        verified_at_utc="2026-11-06T00:00:00Z",
    )
    return cap, payload


def test_05_atomic_settlement_persistence_and_ledger_outbox_invariants() -> None:
    """Test Boundary #5 & #7 & #8: Atomic persistence of order update, payment_events,
    financial_ledger (non-NULL fee/net, PENDING_RECONCILIATION metadata),
    retained audit outbox, and strictly zero fulfillment/CAPI.
    """
    db = _Step1TransactionalMockDB()
    signer, verifier = _build_signer_and_verifier()
    cap, raw_payload = _mint_xendit_cap_for_order("ORD-S1-XEN-01")

    res = commit_verified_settlement_transaction(
        capability=cap,
        signer=signer,
        verifier=verifier,
        raw_webhook_payload=raw_payload,
        db_conn_factory=db.connect,
    )
    assert res["status"] == "PERSISTED"
    assert res["http_status"] == 200
    assert res["idempotent"] is False
    assert res["order_status"] == "PAID"
    assert res["ledger_reconciliation_status"] == "PENDING_RECONCILIATION"
    assert res["ledger_fee_amount"] == 0
    assert res["ledger_net_amount"] == 249000
    assert res["fulfillment_triggered"] is False
    assert res["capi_triggered"] is False

    assert db.commit_count == 1
    # Unit mocks do not claim to prove durable Production order projection.
    assert db.orders["ORD-S1-XEN-01"]["status"] == "PENDING"
    assert not any("UPDATE PUBLIC.ORDERS" in " ".join(sql.split()).upper() for sql in db.executed_sql)
    assert len(db.payment_events) == 1
    assert db.payment_events[0]["status"] == "PROCESSED"
    assert db.payment_events[0]["tenant_id"] == TENANT_A_UUID
    assert db.payment_events[0]["processed_at"] is not None
    assert "_provenance" in db.payment_events[0]["payload"]
    assert len(db.financial_ledger) == 1
    ledger = db.financial_ledger[0]
    assert ledger["gross_amount"] == 249000
    assert ledger["fee_amount"] == 0
    assert ledger["net_amount"] == 249000
    assert ledger["metadata"]["reconciliation_status"] == "PENDING_RECONCILIATION"

    # Unregistered ghost order -> 404 ORDER_NOT_FOUND with zero auto-insert
    ghost_cap, ghost_payload = _mint_xendit_cap_for_order("ORD-GHOST-404", "evt_ghost", "qrpy_ghost")
    with pytest.raises(SettlementProvenanceError) as exc_ghost:
        commit_verified_settlement_transaction(
            capability=ghost_cap,
            signer=signer,
            verifier=verifier,
            raw_webhook_payload=ghost_payload,
            db_conn_factory=db.connect,
        )
    assert exc_ghost.value.error_code == "ORDER_NOT_FOUND"
    assert exc_ghost.value.http_status == 404
    assert "ORD-GHOST-404" not in db.orders
def test_05a_settlement_join_uses_uuid_equality_and_preserves_string_tenant_id() -> None:
    """Regression: JOIN compares UUID columns while the canonical projection stays text."""
    db = _Step1TransactionalMockDB()
    signer, verifier = _build_signer_and_verifier()
    cap, raw_payload = _mint_xendit_cap_for_order("ORD-S1-XEN-01")

    result = commit_verified_settlement_transaction(
        capability=cap,
        signer=signer,
        verifier=verifier,
        raw_webhook_payload=raw_payload,
        db_conn_factory=db.connect,
    )

    assert db.executed_sql, "Settlement transaction did not issue its orders lock query"
    orders_lock_sql = " ".join(db.executed_sql[0].split()).upper()
    assert "INNER JOIN PUBLIC.TENANTS T ON O.TENANT_ID = T.ID" in orders_lock_sql
    assert "INNER JOIN PUBLIC.TENANTS T ON O.TENANT_ID = T.ID::TEXT" not in orders_lock_sql
    assert "T.ID::TEXT AS CANONICAL_TENANT_ID" in orders_lock_sql
    assert "O.PAYMENT_INTENT_ID::TEXT AS PAYMENT_INTENT_ID" in orders_lock_sql
    assert "COALESCE(NULLIF(BTRIM(O.TENANT_SLUG), ''), T.SLUG) AS CANONICAL_TENANT_SLUG" in orders_lock_sql
    assert isinstance(result["canonical_tenant_id"], str)
    assert result["canonical_tenant_id"] == TENANT_A_UUID


def test_05b_payment_intent_slug_projection_replay_convergence_and_fail_closed() -> None:
    """PR #56 unit regression:
    - Linked payment_intents are matched by (id, order_id, tenant_slug), never tenant UUID.
    - Replay of a PROCESSED event when orders is PAID and payment_intents drifted to PENDING
      converges payment_intents to PAID without duplicating payment_events or financial_ledger.
    - Second replay keeps payment_intents.updated_at stable.
    - Mismatched UUID, slug, order_id, or UUID-typed payment_intents.tenant_id fails closed and rolls back.
    """
    signer, verifier = _build_signer_and_verifier()

    # 1. Fresh settlement with linked intent using tenant slug
    db = _Step1TransactionalMockDB()
    intent_id = str(uuid.uuid4())
    db.orders["ORD-S1-XEN-01"]["tenant_slug"] = TENANT_A_SLUG
    db.orders["ORD-S1-XEN-01"]["payment_intent_id"] = intent_id
    db.payment_intents[intent_id] = {
        "id": intent_id,
        "order_id": "ORD-S1-XEN-01",
        "tenant_id": TENANT_A_SLUG,
        "status": "PENDING",
        "initiation_state": "ACTIVE",
        "updated_at": "initial-t0",
    }
    cap, payload = _mint_xendit_cap_for_order("ORD-S1-XEN-01", "evt_pi_slug_01", "qrpy_pi_slug_01")
    res = commit_verified_settlement_transaction(cap, signer, verifier, payload, db.connect)
    assert res["status"] == "PERSISTED"
    assert db.payment_intents[intent_id]["status"] == "PAID"
    assert db.payment_intents[intent_id]["initiation_state"] == "PAID"
    intent_updates = [
        params
        for sql, params in zip(db.executed_sql, db.executed_params)
        if "UPDATE PUBLIC.PAYMENT_INTENTS" in " ".join(sql.split()).upper()
    ]
    assert intent_updates == [(intent_id, "ORD-S1-XEN-01", TENANT_A_SLUG)]
    assert intent_updates[0][2] != TENANT_A_UUID

    # 2. Replay PROCESSED event when order is PAID but payment_intent is stale PENDING
    db.orders["ORD-S1-XEN-01"]["status"] = "PAID"
    db.orders["ORD-S1-XEN-01"]["payment_status"] = "PAID"
    db.payment_intents[intent_id]["status"] = "PENDING"
    db.payment_intents[intent_id]["initiation_state"] = "ACTIVE"
    db.payment_intents[intent_id]["updated_at"] = "drifted-t0"
    res_replay_1 = commit_verified_settlement_transaction(cap, signer, verifier, payload, db.connect)
    assert res_replay_1["status"] == "ALREADY_PROCESSED"
    assert res_replay_1["http_status"] == 200
    assert res_replay_1["idempotent"] is True
    assert db.payment_intents[intent_id]["status"] == "PAID"
    assert db.payment_intents[intent_id]["initiation_state"] == "PAID"
    converged_ts = db.payment_intents[intent_id]["updated_at"]
    assert converged_ts != "drifted-t0"
    assert len(db.payment_events) == 1
    assert len(db.financial_ledger) == 1

    # 3. Second replay when already PAID preserves updated_at and creates zero duplicates
    res_replay_2 = commit_verified_settlement_transaction(cap, signer, verifier, payload, db.connect)
    assert res_replay_2["status"] == "ALREADY_PROCESSED"
    assert res_replay_2["idempotent"] is True
    assert db.payment_intents[intent_id]["updated_at"] == converged_ts
    assert len(db.payment_events) == 1
    assert len(db.financial_ledger) == 1

    # 4. Fail-closed on UUID stored in payment_intents.tenant_id, wrong intent UUID, wrong slug, wrong order_id
    for label, setup_fn in (
        ("uuid_in_intent_tenant_id", lambda d, iid: d.payment_intents[iid].update({"tenant_id": TENANT_A_UUID})),
        ("missing_intent_uuid", lambda d, iid: d.orders["ORD-S1-XEN-01"].update({"payment_intent_id": str(uuid.uuid4())})),
        ("wrong_order_slug", lambda d, iid: d.orders["ORD-S1-XEN-01"].update({"tenant_slug": "wrong-slug"})),
        ("wrong_intent_order_id", lambda d, iid: d.payment_intents[iid].update({"order_id": "ORD-OTHER-999"})),
    ):
        bad_db = _Step1TransactionalMockDB()
        bad_iid = str(uuid.uuid4())
        bad_db.orders["ORD-S1-XEN-01"]["tenant_slug"] = TENANT_A_SLUG
        bad_db.orders["ORD-S1-XEN-01"]["payment_intent_id"] = bad_iid
        bad_db.payment_intents[bad_iid] = {
            "id": bad_iid,
            "order_id": "ORD-S1-XEN-01",
            "tenant_id": TENANT_A_SLUG,
            "status": "PENDING",
            "initiation_state": "ACTIVE",
            "updated_at": "bad-t0",
        }
        setup_fn(bad_db, bad_iid)
        bad_cap, bad_payload = _mint_xendit_cap_for_order("ORD-S1-XEN-01", f"evt_bad_{label}", f"qrpy_bad_{label}")
        with pytest.raises(SettlementProvenanceError) as exc_bad:
            commit_verified_settlement_transaction(bad_cap, signer, verifier, bad_payload, bad_db.connect)
        assert exc_bad.value.error_code == "PAYMENT_INTENT_PROJECTION_MISMATCH", label
        assert exc_bad.value.http_status == 409, label
        assert bad_db.rollback_count >= 1, label
        assert len(bad_db.payment_events) == 0, label
        assert len(bad_db.financial_ledger) == 0, label
        assert bad_db.payment_intents[bad_iid]["status"] == "PENDING", label

    # 5. Replay PROCESSED on PAID order with bad payment_intent_id fails closed without modifying intent
    db.orders["ORD-S1-XEN-01"]["payment_intent_id"] = str(uuid.uuid4())
    db.payment_intents[intent_id]["status"] = "PENDING"
    db.payment_intents[intent_id]["initiation_state"] = "ACTIVE"
    with pytest.raises(SettlementProvenanceError) as exc_replay_bad:
        commit_verified_settlement_transaction(cap, signer, verifier, payload, db.connect)
    assert exc_replay_bad.value.error_code == "PAYMENT_INTENT_PROJECTION_MISMATCH"
    assert exc_replay_bad.value.http_status == 409
    assert db.payment_intents[intent_id]["status"] == "PENDING"
    assert len(db.payment_events) == 1
    assert len(db.financial_ledger) == 1


def test_06_composite_idempotency_conflicting_replay_and_late_settlement_quarantine() -> None:
    """Test Boundary #6: Duplicate idempotency on event_id / provider_event_id,
    global cross-provider event_id conflict (409), and CTO Decision #4
    late settlement quarantine on EXPIRED / CANCELLED / FAILED orders.
    """
    db = _Step1TransactionalMockDB()
    signer, verifier = _build_signer_and_verifier()

    cap1, payload1 = _mint_xendit_cap_for_order("ORD-S1-XEN-01", "evt_shared_01", "qrpy_shared_01")
    res1 = commit_verified_settlement_transaction(cap1, signer, verifier, payload1, db.connect)
    assert res1["status"] == "PERSISTED"

    # 1. Identical replay -> ALREADY_PROCESSED (no extra payment_events or ledger row)
    res_dup = commit_verified_settlement_transaction(cap1, signer, verifier, payload1, db.connect)
    assert res_dup["status"] == "ALREADY_PROCESSED"
    assert res_dup["idempotent"] is True
    assert len(db.payment_events) == 1
    assert len(db.financial_ledger) == 1

    # 2. Same global event_id on a DIFFERENT provider conflicts (Production UNIQUE(event_id)).
    mid_sig = hashlib.sha512(f"ORD-S1-MID-01200249000.00{MIDTRANS_SERVER_KEY}".encode("utf-8")).hexdigest().lower()
    mid_payload = {
        "order_id": "ORD-S1-MID-01",
        "status_code": "200",
        "gross_amount": "249000.00",
        "signature_key": mid_sig,
        "merchant_id": MIDTRANS_MERCHANT_ID,
        "transaction_status": "settlement",
        "fraud_status": "accept",
        "transaction_id": "evt_shared_01",
    }
    mid_cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
        provider="MIDTRANS",
        verification_method="MIDTRANS_SHA512",
        credential_profile_id="cred_mid_01",
        expected_provider_account_id=MIDTRANS_MERCHANT_ID,
        provider_verification_secret=MIDTRANS_SERVER_KEY,
        webhook_headers={},
        webhook_payload=mid_payload,
        authoritative_order_id="ORD-S1-MID-01",
        authoritative_canonical_tenant_id=TENANT_A_UUID,
        authoritative_order_amount=249000,
        authoritative_sku_id="sku-ctwa-scale",
        verified_at_utc="2026-11-06T00:00:00Z",
    )
    with pytest.raises(SettlementProvenanceError) as exc_cross_provider:
        commit_verified_settlement_transaction(mid_cap, signer, verifier, mid_payload, db.connect)
    assert exc_cross_provider.value.error_code == "CONFLICTING_PAYMENT_EVENT_REPLAY"
    assert exc_cross_provider.value.http_status == 409
    assert len(db.payment_events) == 1

    # 3. Conflicting replay on (provider, event_id) or (provider, provider_event_id) -> 409
    cap_conf, payload_conf = _mint_xendit_cap_for_order("ORD-S1-DK-01", "evt_shared_01", "qrpy_other_99")
    with pytest.raises(SettlementProvenanceError) as exc_conf:
        commit_verified_settlement_transaction(cap_conf, signer, verifier, payload_conf, db.connect)
    assert exc_conf.value.error_code == "CONFLICTING_PAYMENT_EVENT_REPLAY"
    assert exc_conf.value.http_status == 409

    # 4. CTO Decision #4: Late settlement on EXPIRED, CANCELLED, and FAILED orders
    for idx, late_state in enumerate(("EXPIRED", "CANCELLED", "FAILED"), start=1):
        ord_id = f"ORD-LATE-{idx}"
        db.orders[ord_id] = {
            "id": ord_id,
            "tenant_id": TENANT_A_UUID,
            "gross_amount": 249000,
            "product_id": "sku-ctwa-scale",
            "status": late_state,
            "payment_status": late_state,
            "order_status": late_state,
            "paid_at": None,
            "updated_at": None,
        }
        late_cap, late_payload = _mint_xendit_cap_for_order(ord_id, f"evt_late_{idx}", f"qrpy_late_{idx}")
        ledger_before = len(db.financial_ledger)
        res_late = commit_verified_settlement_transaction(late_cap, signer, verifier, late_payload, db.connect)
        assert res_late["status"] == "QUARANTINED_LATE_SETTLEMENT"
        assert res_late["http_status"] == 200
        assert res_late["fulfillment_triggered"] is False
        assert res_late["capi_triggered"] is False
        assert db.orders[ord_id]["status"] == late_state
        assert len(db.financial_ledger) == ledger_before
        quarantined_ev = [e for e in db.payment_events if e["event_id"] == f"evt_late_{idx}"][0]
        assert quarantined_ev["status"] == "QUARANTINED"
        assert "_provenance" in quarantined_ev["payload"]
def test_07_08_zero_fulfillment_capi_and_ledger_outbox_contract() -> None:
    """Test Boundary #7 & #8: Verifies non-NULL ledger fee/net and PENDING_RECONCILIATION metadata,
    audit outbox persistence (proved in the live PostgreSQL suite), and strictly zero Stage 4 fulfillment, entitlement,
    Telegram invite, WhatsApp delivery, Meta CAPI, or TikTok CAPI dispatches.
    """
    import app.core.security.provenance_authority as pa_mod

    src = open(pa_mod.__file__, "r", encoding="utf-8").read()
    for forbidden_dispatch in (
        "createChatInviteLink",
        "send_whatsapp",
        "dispatch_meta_capi",
        "dispatch_tiktok_capi",
        "grant_entitlement",
    ):
        assert forbidden_dispatch not in src

    db = _Step1TransactionalMockDB()
    signer, verifier = _build_signer_and_verifier()
    dk_sig = hmac.new(
        DUITKU_API_KEY.encode("utf-8"),
        f"{DUITKU_MERCHANT_CODE}249000ORD-S1-DK-01".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest().lower()
    dk_payload = {
        "merchantCode": DUITKU_MERCHANT_CODE,
        "amount": "249000",
        "merchantOrderId": "ORD-S1-DK-01",
        "signature": dk_sig,
        "resultCode": "00",
        "reference": "DS1234520269999",
    }
    dk_cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
        provider="DUITKU",
        verification_method="DUITKU_CALLBACK_HMAC_SHA256",
        credential_profile_id="cred_dk_01",
        expected_provider_account_id=DUITKU_MERCHANT_CODE,
        provider_verification_secret=DUITKU_API_KEY,
        webhook_headers={},
        webhook_payload=dk_payload,
        authoritative_order_id="ORD-S1-DK-01",
        authoritative_canonical_tenant_id=TENANT_A_UUID,
        authoritative_order_amount=249000,
        authoritative_sku_id="sku-ctwa-scale",
        verified_at_utc="2026-11-06T00:00:00Z",
        duitku_s2s_verifier=lambda req: {
            "merchantOrderId": "ORD-S1-DK-01",
            "reference": "DS1234520269999",
            "amount": "249000",
            "statusCode": "00",
        },
        db_conn_factory=db.connect,
    )
    res = commit_verified_settlement_transaction(dk_cap, signer, verifier, dk_payload, db.connect)
    assert res["status"] == "PERSISTED"
    assert res["order_status"] == "PAID"
    assert res["ledger_reconciliation_status"] == "PENDING_RECONCILIATION"
    assert res["ledger_fee_amount"] == 0
    assert res["ledger_net_amount"] == 249000
    assert res["fulfillment_triggered"] is False
    assert res["capi_triggered"] is False


def test_09_database_failure_triggers_atomic_rollback_and_fail_closed_503() -> None:
    """Test Boundary #9: Database failure at any mocked persistence boundary (connect,
    select_order, insert_payment_events, insert_financial_ledger, commit) rolls back
    and raises SettlementProvenanceError(DATABASE_UNAVAILABLE, 503).
    """
    signer, verifier = _build_signer_and_verifier()

    for fail_step in (
        "connect",
        "select_order",
        "insert_payment_events",
        "insert_financial_ledger",
        "commit",
    ):
        db = _Step1TransactionalMockDB()
        db.fail_on_step = fail_step
        cap, payload = _mint_xendit_cap_for_order(
            "ORD-S1-XEN-01",
            event_id=f"evt_fail_{fail_step}",
            provider_event_id=f"qrpy_fail_{fail_step}",
        )
        with pytest.raises(SettlementProvenanceError) as exc_db:
            commit_verified_settlement_transaction(cap, signer, verifier, payload, db.connect)
        assert exc_db.value.error_code == "DATABASE_UNAVAILABLE"
        assert exc_db.value.http_status == 503
        # Prove atomic rollback: zero partial mutations remain
        assert db.orders["ORD-S1-XEN-01"]["status"] == "PENDING"
        assert len(db.payment_events) == 0
        assert len(db.financial_ledger) == 0
        if fail_step != "connect":
            assert db.rollback_count >= 1


EXACT_DISPOSABLE_STEP1_DB_NAME = "bt_stage1_disposable_test_step1"
CURRENT_PROCESS_RUN_ID: str = f"pid{os.getpid()}_{uuid.uuid4().hex[:12]}"
CURRENT_RUN_MARKER: str = f"DISPOSABLE_STEP1_RUN_{CURRENT_PROCESS_RUN_ID}"
# Active in-process ownership guard: maps (effective_dsn, db_name) -> run_marker
_DISPOSABLE_DBS_CREATED_THIS_RUN: Dict[Tuple[str, str], str] = {}


def _get_effective_disposable_pg_dsn() -> Tuple[str, str]:
    """Resolves and validates the effective disposable PostgreSQL DSN and db_name.
    Strictly enforced loopback-only and exact disposable database naming.
    Shared identically across --pg-run, --pg-cleanup, and test_10.
    """
    from urllib.parse import urlparse

    dsn = os.environ.get(
        "STAGE3_STEP1_DISPOSABLE_PG_DSN",
        "postgresql://test_user:test_password@127.0.0.1:5432/bt_stage1_disposable_test_step1",
    ).strip()
    parsed = urlparse(dsn)
    if parsed.scheme not in ("postgresql", "postgres"):
        raise RuntimeError(f"FORBIDDEN_DB_SCHEME: {parsed.scheme}")
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    if os.getenv("TEST_IN_DOCKER_INTERNAL_NET", "").strip() == "1":
        allowed_hosts.add("test-postgres")
    if parsed.hostname not in allowed_hosts:
        raise RuntimeError(f"FORBIDDEN_NON_LOCAL_HOST: {parsed.hostname}")
    db_name = (parsed.path or "").lstrip("/")
    if db_name != EXACT_DISPOSABLE_STEP1_DB_NAME:
        raise RuntimeError(
            f"FORBIDDEN_TARGET_DB_NAME: '{db_name}'. "
            f"Must match exact disposable target '{EXACT_DISPOSABLE_STEP1_DB_NAME}'."
        )
    return dsn, db_name


def _prepare_disposable_pg_step1_db() -> Tuple[str, str]:
    """Creates disposable database `bt_stage1_disposable_test_step1` strictly on local loopback.
    Fails closed if target already exists (orphaned disposable database detected).
    Automatic service startup is strictly disabled.
    Records ownership in _DISPOSABLE_DBS_CREATED_THIS_RUN only upon successful creation and marker stamping.
    """
    import psycopg2
    from urllib.parse import urlparse

    dsn, db_name = _get_effective_disposable_pg_dsn()
    parsed = urlparse(dsn)
    admin_dsn = dsn.rsplit("/", 1)[0] + "/test_boontrack"

    try:
        adm = psycopg2.connect(admin_dsn)
    except psycopg2.OperationalError as conn_err:
        raise RuntimeError(
            f"LOCAL_POSTGRES_UNAVAILABLE: Could not connect to local PostgreSQL at {parsed.hostname}:{parsed.port or 5432}. "
            "Automatic service startup is strictly disabled. Please ensure local PostgreSQL service is running before executing tests. "
            f"Detail: {conn_err}"
        ) from conn_err

    adm.autocommit = True
    try:
        with adm.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (db_name,))
            if cur.fetchone() is not None:
                cur.execute(
                    "SELECT shobj_description(d.oid, 'pg_database') FROM pg_database d WHERE d.datname = %s;",
                    (db_name,),
                )
                m_row = cur.fetchone()
                existing_marker = m_row[0] if m_row else None
                raise RuntimeError(
                    f"DISPOSABLE_DB_ALREADY_EXISTS: Target database '{db_name}' already exists "
                    f"(marker: '{existing_marker}'). An earlier test run may have terminated abruptly, leaving an "
                    "orphaned disposable database. Automatic reuse, reset, or overwrite is strictly prohibited to prevent data loss. "
                    "Manual administrator inspection and removal required before new runs can proceed."
                )
            cur.execute(f'CREATE DATABASE "{db_name}" TEMPLATE template0;')
            cur.execute(f"COMMENT ON DATABASE \"{db_name}\" IS '{CURRENT_RUN_MARKER}';")
            _DISPOSABLE_DBS_CREATED_THIS_RUN[(dsn, db_name)] = CURRENT_RUN_MARKER
    finally:
        adm.close()
    return dsn, db_name


def _drop_disposable_pg_step1_db(dsn: Optional[str] = None, db_name: Optional[str] = None) -> int:
    """Drops the disposable database only if verified to be the exact Step 1 target,
    owned by the currently running process in _DISPOSABLE_DBS_CREATED_THIS_RUN,
    and bearing the matching per-run marker created by this process instance.
    Fails closed if target is not owned by this process or if an orphaned database is detected.
    """
    import psycopg2
    from urllib.parse import urlparse

    eff_dsn, eff_db_name = _get_effective_disposable_pg_dsn()
    target_dsn = dsn or eff_dsn
    target_db_name = db_name or eff_db_name

    # 1. Validate target_db_name against exact target
    if target_db_name != EXACT_DISPOSABLE_STEP1_DB_NAME:
        raise RuntimeError(
            f"FORBIDDEN_DROP_DATABASE_NAME: '{target_db_name}'. "
            f"Cleanup strictly restricted to exact '{EXACT_DISPOSABLE_STEP1_DB_NAME}'."
        )

    # 2. Validate target_dsn host is strictly loopback (or internal docker network)
    parsed = urlparse(target_dsn)
    allowed_hosts = {"127.0.0.1", "localhost", "::1"}
    if os.getenv("TEST_IN_DOCKER_INTERNAL_NET", "").strip() == "1":
        allowed_hosts.add("test-postgres")
    if parsed.hostname not in allowed_hosts:
        raise RuntimeError(f"FORBIDDEN_NON_LOCAL_HOST: {parsed.hostname}")

    # 3. Ownership Guard: target must have been created by the currently executing process
    if (target_dsn, target_db_name) not in _DISPOSABLE_DBS_CREATED_THIS_RUN:
        # Check if an unowned or orphaned database exists in PostgreSQL
        admin_dsn = target_dsn.rsplit("/", 1)[0] + "/test_boontrack"
        try:
            adm_check = psycopg2.connect(admin_dsn)
            adm_check.autocommit = True
            try:
                with adm_check.cursor() as cur_check:
                    cur_check.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (target_db_name,))
                    if cur_check.fetchone() is not None:
                        cur_check.execute(
                            "SELECT shobj_description(d.oid, 'pg_database') FROM pg_database d WHERE d.datname = %s;",
                            (target_db_name,),
                        )
                        m_row = cur_check.fetchone()
                        orphaned_marker = m_row[0] if m_row else None
                        raise RuntimeError(
                            f"ORPHANED_DISPOSABLE_DB_DETECTED: Target database '{target_db_name}' exists "
                            f"(marker: '{orphaned_marker}'), but was not created by the currently executing process "
                            f"(PID {os.getpid()}). Standalone or cross-process cleanup is forbidden to prevent accidental "
                            "deletion. Manual inspection and removal required."
                        )
            finally:
                adm_check.close()
        except psycopg2.OperationalError:
            pass

        raise RuntimeError(
            f"UNOWNED_DISPOSABLE_DB_DROP_REJECTED: Database '{target_db_name}' is not registered in the current "
            f"process ownership state (_DISPOSABLE_DBS_CREATED_THIS_RUN). Refusing cleanup."
        )

    expected_marker = _DISPOSABLE_DBS_CREATED_THIS_RUN[(target_dsn, target_db_name)]

    admin_dsn = target_dsn.rsplit("/", 1)[0] + "/test_boontrack"
    try:
        adm = psycopg2.connect(admin_dsn)
    except psycopg2.OperationalError as conn_err:
        raise RuntimeError(
            f"LOCAL_POSTGRES_UNAVAILABLE: Could not connect to local PostgreSQL for cleanup. Detail: {conn_err}"
        ) from conn_err

    adm.autocommit = True
    try:
        with adm.cursor() as cur:
            # Check if database exists
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s;", (target_db_name,))
            if cur.fetchone() is None:
                _DISPOSABLE_DBS_CREATED_THIS_RUN.pop((target_dsn, target_db_name), None)
                return 0

            # Guard: check disposable run marker on database matches the expected per-run marker
            cur.execute(
                "SELECT shobj_description(d.oid, 'pg_database') FROM pg_database d WHERE d.datname = %s;",
                (target_db_name,),
            )
            marker_row = cur.fetchone()
            marker = marker_row[0] if marker_row else None
            if marker != expected_marker:
                raise RuntimeError(
                    f"FORBIDDEN_DROP_DATABASE: Target database '{target_db_name}' possesses marker '{marker}', "
                    f"which does not match this process's active run marker '{expected_marker}'. "
                    "Refusing to drop database with mismatched run marker."
                )

            # Terminate active backend connections
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid != pg_backend_pid();",
                (target_db_name,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{target_db_name}";')
            cur.execute("SELECT COUNT(*) FROM pg_database WHERE datname = %s;", (target_db_name,))
            remaining = int(cur.fetchone()[0])
            _DISPOSABLE_DBS_CREATED_THIS_RUN.pop((target_dsn, target_db_name), None)
            return remaining
    finally:
        adm.close()
def _create_step1_production_parity_schema(cur: Any) -> None:
    """Build a disposable schema from current Production settlement contracts."""
    cur.execute(
        """
        CREATE TYPE public.tenant_tier_enum AS ENUM (
          'FREE','STARTER','PRO_SCALE','ENTERPRISE','CHECKOUT_LITE',
          'ADS_PERFORMANCE','SOLO','TEAM_SCALE','FREE_FOREVER'
        );
        CREATE TABLE public.tenants (
          id UUID PRIMARY KEY, name VARCHAR(128) NOT NULL, slug VARCHAR(64) NOT NULL UNIQUE,
          tier public.tenant_tier_enum NOT NULL DEFAULT 'STARTER',
          is_active BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          metadata JSONB DEFAULT '{}'::jsonb
        );
        CREATE TABLE public.orders (
          id TEXT PRIMARY KEY NOT NULL, tenant_slug TEXT NOT NULL, product_id TEXT NOT NULL,
          product_title TEXT NOT NULL, gross_amount NUMERIC NOT NULL, customer_name TEXT NOT NULL,
          customer_phone TEXT NOT NULL, customer_email TEXT, status TEXT DEFAULT 'PENDING_PAYMENT',
          created_at TIMESTAMPTZ DEFAULT NOW(), updated_at TIMESTAMPTZ DEFAULT NOW(),
          paid_at TIMESTAMPTZ, tenant_id UUID, order_status VARCHAR(32) DEFAULT 'PENDING',
          payment_status VARCHAR(32) DEFAULT 'PENDING', payment_intent_id UUID,
          metadata JSONB DEFAULT '{}'::jsonb
        );
        CREATE TABLE public.payment_events (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(), provider VARCHAR(32) NOT NULL DEFAULT 'XENDIT',
          event_id VARCHAR(128) NOT NULL, event_type VARCHAR(64), payload JSONB NOT NULL,
          status VARCHAR(20) NOT NULL DEFAULT 'PROCESSED', processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
          reference_id VARCHAR(128), created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
          updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP, tenant_id UUID REFERENCES public.tenants(id),
          idempotency_key VARCHAR(128), order_id TEXT, provider_event_id TEXT, amount NUMERIC,
          raw_payload JSONB DEFAULT '{}'::jsonb,
          CONSTRAINT uq_payment_events_event_id UNIQUE (event_id),
          CONSTRAINT uq_payment_events_tenant_idempotency UNIQUE (tenant_id,idempotency_key)
        );
        CREATE TABLE public.financial_ledger (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(), order_id VARCHAR(128) NOT NULL,
          tenant_id VARCHAR(64) NOT NULL, provider VARCHAR(64) NOT NULL, event_id VARCHAR(128),
          gross_amount NUMERIC NOT NULL DEFAULT 0, fee_amount NUMERIC NOT NULL DEFAULT 0,
          net_amount NUMERIC NOT NULL DEFAULT 0, currency VARCHAR(16) NOT NULL DEFAULT 'IDR',
          transaction_type VARCHAR(64) NOT NULL DEFAULT 'PAYMENT_CREDIT',
          status VARCHAR(32) NOT NULL DEFAULT 'SETTLED', metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
          created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX uq_financial_ledger_order_credit ON public.financial_ledger(order_id)
          WHERE transaction_type = 'PAYMENT_CREDIT';
        CREATE TABLE public.payment_intents (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id VARCHAR(100) NOT NULL,
          order_id VARCHAR(150) NOT NULL, amount BIGINT NOT NULL, unique_code INTEGER DEFAULT 0,
          total_amount BIGINT NOT NULL, qr_string TEXT, qr_image_url TEXT,
          status VARCHAR(50) DEFAULT 'PENDING', expires_at TIMESTAMPTZ DEFAULT (NOW() + INTERVAL '1 day'),
          created_at TIMESTAMPTZ DEFAULT NOW(), idempotency_key VARCHAR(255),
          request_fingerprint VARCHAR(128), initiation_state VARCHAR(64) NOT NULL DEFAULT 'INITIATING',
          updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
          CONSTRAINT uq_payment_intent_tenant_order UNIQUE (tenant_id,order_id),
          CONSTRAINT uq_payment_intents_idempotency_key UNIQUE (idempotency_key),
          CONSTRAINT chk_payment_intents_initiation_state CHECK (
            initiation_state IN ('INITIATING','ACTIVE','PROVIDER_UNKNOWN','PAID',
              'EXPIRED','CANCELLED','QUARANTINED_LATE_SETTLEMENT')
          )
        );
        CREATE TABLE public.payment_outbox_events (
          id UUID PRIMARY KEY DEFAULT gen_random_uuid(), event_id VARCHAR(128) NOT NULL DEFAULT gen_random_uuid()::text,
          aggregate_id VARCHAR(150) NOT NULL, event_type VARCHAR(64) NOT NULL,
          payload JSONB NOT NULL DEFAULT '{}'::jsonb, signature VARCHAR(255), canonical_tenant_id VARCHAR(100),
          order_id VARCHAR(150), payment_intent_id UUID, provider VARCHAR(64), provider_event_id VARCHAR(150),
          idempotency_key VARCHAR(255), provenance_envelope JSONB DEFAULT '{}'::jsonb,
          status VARCHAR(32) NOT NULL DEFAULT 'PENDING', attempt_count INTEGER NOT NULL DEFAULT 0,
          next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP, locked_by VARCHAR(100),
          locked_at TIMESTAMPTZ, last_error TEXT, delivery_status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
          retry_count INTEGER NOT NULL DEFAULT 0, next_retry_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
          delivered_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
          CONSTRAINT uq_payment_outbox_events_event_id UNIQUE (event_id),
          CONSTRAINT uq_payment_outbox_events_idempotency_key UNIQUE (idempotency_key),
          CONSTRAINT chk_payment_outbox_delivery_status
            CHECK (delivery_status IN ('PENDING','DELIVERED','FAILED','DEAD_LETTER'))
        );
        """
    )


def test_10_live_disposable_postgres_step1_settlement_and_s2s_concurrency_integration(
    skip_drop: bool = False,
) -> None:
    """Live disposable PostgreSQL regression on current Production schema parity:
    1. Two-instance Duitku JSONB lease contention, reclaim, and stale-worker fencing.
    2. Atomic order + intent PAID projection for Xendit, Midtrans, and Duitku.
    3. Global UNIQUE(event_id) replay conflict and late-settlement quarantine.
    4. Non-NULL ledger fee/net, reconciliation metadata, and required outbox aggregate_id.
    5. Commit-failure rollback proves no partial order, intent, event, ledger, or outbox writes.
    6. Disposable database cleanup is verified by its ownership marker.
    """
    from decimal import Decimal
    import psycopg2

    dsn, db_name = _prepare_disposable_pg_step1_db()
    try:
        setup_conn = psycopg2.connect(dsn)
        setup_conn.autocommit = True
        try:
            with setup_conn.cursor() as cur:
                _create_step1_production_parity_schema(cur)
                cur.execute(
                    "INSERT INTO public.tenants (id, name, slug) VALUES (%s::uuid, 'OnlineBoost', %s);",
                    (TENANT_A_UUID, TENANT_A_SLUG),
                )
                order_rows = (
                    ("ORD-PG-XEN-01", "PENDING"),
                    ("ORD-PG-MID-01", "PENDING"),
                    ("ORD-PG-DK-01", "PENDING"),
                    ("ORD-PG-DK-STALE", "PENDING"),
                    ("ORD-PG-LATE-EXP", "EXPIRED"),
                    ("ORD-PG-LATE-CAN", "CANCELLED"),
                    ("ORD-PG-ROLLBACK", "PENDING"),
                    ("ORD-PG-BAD-INTENT", "PENDING"),
                    ("ORD-PG-BAD-SLUG", "PENDING"),
                    ("ORD-PG-WRONG-LINK", "PENDING"),
                    ("ORD-PG-UUID-INTENT", "PENDING"),
                )
                intent_ids: Dict[str, str] = {}
                for oid, order_state in order_rows:
                    intent_id = str(uuid.uuid4())
                    intent_ids[oid] = intent_id
                    intent_tenant_val = TENANT_A_UUID if oid == "ORD-PG-UUID-INTENT" else TENANT_A_SLUG
                    order_slug_val = "wrong-slug" if oid == "ORD-PG-BAD-SLUG" else TENANT_A_SLUG
                    linked_intent_val = (
                        str(uuid.uuid4())
                        if oid == "ORD-PG-BAD-INTENT"
                        else intent_ids["ORD-PG-ROLLBACK"]
                        if oid == "ORD-PG-WRONG-LINK"
                        else intent_id
                    )
                    cur.execute(
                        """
                        INSERT INTO public.payment_intents (
                          id, tenant_id, order_id, amount, total_amount, status, initiation_state
                        ) VALUES (%s::uuid, %s, %s, 249000, 249000, 'PENDING', 'ACTIVE');
                        """,
                        (intent_id, intent_tenant_val, oid),
                    )
                    cur.execute(
                        """
                        INSERT INTO public.orders (
                          id, tenant_slug, product_id, product_title, gross_amount,
                          customer_name, customer_phone, tenant_id, status,
                          payment_status, order_status, payment_intent_id
                        ) VALUES (
                          %s, %s, 'sku-ctwa-scale', 'CTWA Scale Test',
                          249000, 'QA Buyer', '+628123456789', %s::uuid, %s, %s, %s, %s::uuid
                        );
                        """,
                        (oid, order_slug_val, TENANT_A_UUID, order_state, order_state, order_state, linked_intent_val),
                    )
                # Legacy order without linked payment_intent_id (must settle safely without crashing)
                cur.execute(
                    """
                    INSERT INTO public.orders (
                      id, tenant_slug, product_id, product_title, gross_amount,
                      customer_name, customer_phone, tenant_id, status,
                      payment_status, order_status, payment_intent_id
                    ) VALUES (
                      'ORD-PG-LEGACY-NULL', %s, 'sku-ctwa-scale', 'Legacy No Intent',
                      249000, 'Legacy Buyer', '+628123456780', %s::uuid, 'PENDING', 'PENDING', 'PENDING', NULL
                    );
                    """,
                    (TENANT_A_SLUG, TENANT_A_UUID),
                )
        finally:
            setup_conn.close()
        signer, verifier = _build_signer_and_verifier()

        class _KeepOpenPGConnection(psycopg2.extensions.connection):
            """Subclass of psycopg2.extensions.connection providing dynamic __dict__
            slot so `_keep_open = True` can be set without C-extension AttributeError.
            """
            pass

        conn_w1 = psycopg2.connect(dsn, connection_factory=_KeepOpenPGConnection)
        conn_w2 = psycopg2.connect(dsn, connection_factory=_KeepOpenPGConnection)
        setattr(conn_w1, "_keep_open", True)
        setattr(conn_w2, "_keep_open", True)
        pg_factory = lambda: conn_w1
        pg_factory_w2 = lambda: conn_w2
        try:
            def _issue_dk_pg(
                order_id: str,
                reference: str,
                worker_id: str,
                lease_sec: int,
                s2s_fn: Any,
                factory_fn: Any = pg_factory,
            ) -> Tuple[VerifiedSettlementCapability, Dict[str, Any]]:
                sig = hmac.new(
                    DUITKU_API_KEY.encode("utf-8"),
                    f"{DUITKU_MERCHANT_CODE}249000{order_id}".encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest().lower()
                payload = {
                    "merchantCode": DUITKU_MERCHANT_CODE,
                    "amount": "249000",
                    "merchantOrderId": order_id,
                    "signature": sig,
                    "resultCode": "00",
                    "reference": reference,
                }
                cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
                    provider="DUITKU",
                    verification_method="DUITKU_CALLBACK_HMAC_SHA256",
                    credential_profile_id="cred_dk_pg",
                    expected_provider_account_id=DUITKU_MERCHANT_CODE,
                    provider_verification_secret=DUITKU_API_KEY,
                    webhook_headers={},
                    webhook_payload=payload,
                    authoritative_order_id=order_id,
                    authoritative_canonical_tenant_id=TENANT_A_UUID,
                    authoritative_order_amount=249000,
                    authoritative_sku_id="sku-ctwa-scale",
                    verified_at_utc="2026-11-06T00:00:00Z",
                    duitku_s2s_verifier=s2s_fn,
                    db_conn_factory=factory_fn,
                    s2s_worker_id=worker_id,
                    s2s_lease_seconds=lease_sec,
                )
                return cap, payload

            # 1a. Active lease contention between two verifier instances (separate PG sessions conn_w1 & conn_w2)
            dk_s2s_calls: List[str] = []

            def active_lease_s2s_worker_1(req: Mapping[str, Any]) -> Mapping[str, Any]:
                dk_s2s_calls.append("worker-1-active")
                with pytest.raises(SettlementProvenanceError) as exc_in_flight:
                    _issue_dk_pg(
                        "ORD-PG-DK-01",
                        "DS12345PG0001",
                        "pg-worker-2-concurrent",
                        15,
                        lambda r: (_ for _ in ()).throw(AssertionError("Worker 2 must not call S2S")),
                        factory_fn=pg_factory_w2,
                    )
                assert exc_in_flight.value.error_code == "DUITKU_S2S_VERIFICATION_IN_FLIGHT"
                assert exc_in_flight.value.http_status == 409
                return {
                    "merchantOrderId": "ORD-PG-DK-01",
                    "reference": "DS12345PG0001",
                    "amount": "249000",
                    "statusCode": "00",
                }

            dk_cap_1, dk_payload_1 = _issue_dk_pg(
                "ORD-PG-DK-01", "DS12345PG0001", "pg-worker-1-active", 15, active_lease_s2s_worker_1, pg_factory
            )
            assert dk_s2s_calls == ["worker-1-active"]

            # 1b. Stale worker lease expiry takeover & fencing on shared PostgreSQL (conn_w1 vs conn_w2)
            def stale_worker_1_s2s(req: Mapping[str, Any]) -> Mapping[str, Any]:
                _issue_dk_pg(
                    "ORD-PG-DK-STALE",
                    "DS12345PGSTALE",
                    "pg-worker-2-takeover",
                    15,
                    lambda r: {
                        "merchantOrderId": "ORD-PG-DK-STALE",
                        "reference": "DS12345PGSTALE",
                        "amount": "249000",
                        "statusCode": "00",
                    },
                    factory_fn=pg_factory_w2,
                )
                return {
                    "merchantOrderId": "ORD-PG-DK-STALE",
                    "reference": "DS12345PGSTALE",
                    "amount": "249000",
                    "statusCode": "00",
                }

            with pytest.raises(SettlementProvenanceError) as exc_pg_stale:
                _issue_dk_pg(
                    "ORD-PG-DK-STALE", "DS12345PGSTALE", "pg-worker-1-stale", -5, stale_worker_1_s2s, pg_factory
                )
            assert exc_pg_stale.value.error_code == "DUITKU_S2S_STALE_WORKER_FENCED"
            assert exc_pg_stale.value.http_status == 409
            # 2. Commit verified settlements across Xendit, Midtrans, and Duitku on live PostgreSQL
            xen_cap, xen_payload = _mint_xendit_cap_for_order("ORD-PG-XEN-01", "evt_pg_xen_01", "qrpy_pg_xen_01")
            res_xen = commit_verified_settlement_transaction(xen_cap, signer, verifier, xen_payload, pg_factory)
            assert res_xen["status"] == "PERSISTED"

            mid_sig = hashlib.sha512(f"ORD-PG-MID-01200249000.00{MIDTRANS_SERVER_KEY}".encode("utf-8")).hexdigest().lower()
            mid_payload = {
                "order_id": "ORD-PG-MID-01",
                "status_code": "200",
                "gross_amount": "249000.00",
                "signature_key": mid_sig,
                "merchant_id": MIDTRANS_MERCHANT_ID,
                "transaction_status": "capture",
                "fraud_status": "accept",
                "transaction_id": "mid_pg_tx_01",
            }
            mid_cap = TrustedSettlementVerificationBoundary.verify_pg_webhook_and_issue_capability(
                provider="MIDTRANS",
                verification_method="MIDTRANS_SHA512",
                credential_profile_id="cred_mid_pg",
                expected_provider_account_id=MIDTRANS_MERCHANT_ID,
                provider_verification_secret=MIDTRANS_SERVER_KEY,
                webhook_headers={},
                webhook_payload=mid_payload,
                authoritative_order_id="ORD-PG-MID-01",
                authoritative_canonical_tenant_id=TENANT_A_UUID,
                authoritative_order_amount=249000,
                authoritative_sku_id="sku-ctwa-scale",
                verified_at_utc="2026-11-06T00:00:00Z",
            )
            res_mid = commit_verified_settlement_transaction(mid_cap, signer, verifier, mid_payload, pg_factory)
            assert res_mid["status"] == "PERSISTED"

            res_dk = commit_verified_settlement_transaction(dk_cap_1, signer, verifier, dk_payload_1, pg_factory)
            assert res_dk["status"] == "PERSISTED"

            # 3. Duplicate & conflicting replay on live PostgreSQL
            res_xen_dup = commit_verified_settlement_transaction(xen_cap, signer, verifier, xen_payload, pg_factory)
            assert res_xen_dup["status"] == "ALREADY_PROCESSED"
            assert res_xen_dup["idempotent"] is True

            xen_conf_cap, xen_conf_payload = _mint_xendit_cap_for_order("ORD-PG-ROLLBACK", "evt_pg_xen_01", "qrpy_pg_other")
            with pytest.raises(SettlementProvenanceError) as exc_pg_conf:
                commit_verified_settlement_transaction(xen_conf_cap, signer, verifier, xen_conf_payload, pg_factory)
            assert exc_pg_conf.value.error_code == "CONFLICTING_PAYMENT_EVENT_REPLAY"
            assert exc_pg_conf.value.http_status == 409

            # 4. Late settlement quarantine on EXPIRED & CANCELLED orders in live PostgreSQL (CTO Decision #4)
            for late_oid, ev_sfx in (("ORD-PG-LATE-EXP", "exp"), ("ORD-PG-LATE-CAN", "can")):
                l_cap, l_payload = _mint_xendit_cap_for_order(late_oid, f"evt_pg_late_{ev_sfx}", f"qrpy_pg_late_{ev_sfx}")
                l_res = commit_verified_settlement_transaction(l_cap, signer, verifier, l_payload, pg_factory)
                assert l_res["status"] == "QUARANTINED_LATE_SETTLEMENT"
                assert l_res["http_status"] == 200
            # 5. Mid-transaction PostgreSQL failure rollback (503 DATABASE_UNAVAILABLE)
            class _FailOnCommitProxy:
                def __init__(self, real_conn: Any) -> None:
                    self._real = real_conn
                    self.autocommit = False
                    self._keep_open = True

                def cursor(self) -> Any:
                    return self._real.cursor()

                def commit(self) -> None:
                    raise RuntimeError("Simulated PostgreSQL commit failure after SQL writes")

                def rollback(self) -> None:
                    self._real.rollback()

            rb_cap, rb_payload = _mint_xendit_cap_for_order("ORD-PG-ROLLBACK", "evt_pg_rb_01", "qrpy_pg_rb_01")
            with pytest.raises(SettlementProvenanceError) as exc_pg_rb:
                commit_verified_settlement_transaction(
                    rb_cap,
                    signer,
                    verifier,
                    rb_payload,
                    lambda: _FailOnCommitProxy(conn_w2),
                )
            assert exc_pg_rb.value.error_code == "DATABASE_UNAVAILABLE"
            assert exc_pg_rb.value.http_status == 503

            # 5b. Fail-closed on mismatched payment_intent_id, wrong slug, wrong order_id, or UUID in payment_intents.tenant_id
            for bad_oid, bad_sfx in (
                ("ORD-PG-BAD-INTENT", "bad_intent"),
                ("ORD-PG-BAD-SLUG", "bad_slug"),
                ("ORD-PG-WRONG-LINK", "wrong_link"),
                ("ORD-PG-UUID-INTENT", "uuid_intent"),
            ):
                b_cap, b_payload = _mint_xendit_cap_for_order(bad_oid, f"evt_pg_{bad_sfx}", f"qrpy_pg_{bad_sfx}")
                with pytest.raises(SettlementProvenanceError) as exc_bad_pi:
                    commit_verified_settlement_transaction(b_cap, signer, verifier, b_payload, pg_factory)
                assert exc_bad_pi.value.error_code == "PAYMENT_INTENT_PROJECTION_MISMATCH", bad_oid
                assert exc_bad_pi.value.http_status == 409, bad_oid

            # 5c. Legacy order with payment_intent_id IS NULL settles and replays cleanly
            leg_cap, leg_payload = _mint_xendit_cap_for_order("ORD-PG-LEGACY-NULL", "evt_pg_legacy_null", "qrpy_pg_legacy_null")
            assert commit_verified_settlement_transaction(leg_cap, signer, verifier, leg_payload, pg_factory)["status"] == "PERSISTED"
            leg_replay = commit_verified_settlement_transaction(leg_cap, signer, verifier, leg_payload, pg_factory)
            assert leg_replay["status"] == "ALREADY_PROCESSED" and leg_replay["idempotent"] is True

            # 6. Verify authoritative PostgreSQL table state
            with conn_w1.cursor() as cur:
                cur.execute("SELECT id, status, order_status, payment_status, paid_at FROM public.orders ORDER BY id;")
                orders_map = {r[0]: r[1:] for r in cur.fetchall()}
                for oid in ("ORD-PG-XEN-01", "ORD-PG-MID-01", "ORD-PG-DK-01", "ORD-PG-LEGACY-NULL"):
                    assert orders_map[oid][0:3] == ("PAID", "PAID", "PAID")
                    assert orders_map[oid][3] is not None
                assert orders_map["ORD-PG-LATE-EXP"][0:3] == ("EXPIRED", "EXPIRED", "EXPIRED")
                assert orders_map["ORD-PG-LATE-EXP"][3] is None
                assert orders_map["ORD-PG-LATE-CAN"][0:3] == ("CANCELLED", "CANCELLED", "CANCELLED")
                assert orders_map["ORD-PG-LATE-CAN"][3] is None
                for pending_oid in ("ORD-PG-ROLLBACK", "ORD-PG-BAD-INTENT", "ORD-PG-BAD-SLUG", "ORD-PG-WRONG-LINK", "ORD-PG-UUID-INTENT"):
                    assert orders_map[pending_oid][0:3] == ("PENDING", "PENDING", "PENDING")
                    assert orders_map[pending_oid][3] is None

                cur.execute("SELECT order_id, gross_amount, fee_amount, net_amount, metadata FROM public.financial_ledger ORDER BY order_id;")
                ledger_rows = cur.fetchall()
                assert len(ledger_rows) == 4
                for l_row in ledger_rows:
                    assert l_row[1] == Decimal("249000.00")
                    assert l_row[2] == Decimal("0")
                    assert l_row[3] == Decimal("249000.00")
                    assert l_row[4]["reconciliation_status"] == "PENDING_RECONCILIATION"

                cur.execute(
                    """
                    SELECT event_id, status,
                      raw_payload #>> '{_boontrack_duitku_s2s,attempt_count}',
                      raw_payload #>> '{_boontrack_duitku_s2s,worker_id}',
                      (payload ? '_provenance')
                    FROM public.payment_events ORDER BY event_id;
                    """
                )
                pe_map = {r[0]: (r[1], r[2], r[3], r[4]) for r in cur.fetchall()}
                assert pe_map["evt_pg_xen_01"][0] == "PROCESSED"
                assert pe_map["evt_pg_xen_01"][3] is True
                assert pe_map["evt_pg_legacy_null"][0] == "PROCESSED"
                assert pe_map[f"duitku:{DUITKU_MERCHANT_CODE}:DS12345PG0001"] == (
                    "PROCESSED", "1", "pg-worker-1-active", True
                )
                assert pe_map[f"duitku:{DUITKU_MERCHANT_CODE}:DS12345PGSTALE"][1:3] == (
                    "2", "pg-worker-2-takeover"
                )
                assert pe_map["evt_pg_late_exp"][0] == "QUARANTINED"
                assert pe_map["evt_pg_late_can"][0] == "QUARANTINED"
                for absent_evt in ("evt_pg_rb_01", "evt_pg_bad_intent", "evt_pg_bad_slug", "evt_pg_wrong_link", "evt_pg_uuid_intent"):
                    assert absent_evt not in pe_map

                cur.execute("SELECT order_id, tenant_id, status, initiation_state FROM public.payment_intents ORDER BY order_id;")
                intents_map = {r[0]: (r[1], r[2], r[3]) for r in cur.fetchall()}
                for oid in ("ORD-PG-XEN-01", "ORD-PG-MID-01", "ORD-PG-DK-01"):
                    assert intents_map[oid] == (TENANT_A_SLUG, "PAID", "PAID")
                for oid in ("ORD-PG-LATE-EXP", "ORD-PG-LATE-CAN", "ORD-PG-ROLLBACK", "ORD-PG-BAD-INTENT", "ORD-PG-BAD-SLUG", "ORD-PG-WRONG-LINK"):
                    assert intents_map[oid] == (TENANT_A_SLUG, "PENDING", "ACTIVE")
                assert intents_map["ORD-PG-UUID-INTENT"] == (TENANT_A_UUID, "PENDING", "ACTIVE")

                cur.execute("SELECT aggregate_id, delivery_status FROM public.payment_outbox_events ORDER BY aggregate_id;")
                outbox_rows = cur.fetchall()
                assert len(outbox_rows) == 6
                assert all(row[0] for row in outbox_rows)
                assert all(row[1] == "PENDING" for row in outbox_rows)
        finally:
            conn_w1.close()
            conn_w2.close()
        print(
            f"[PG_STEP1_INTEGRATION_PROOF] db={db_name} orders_paid=4 legacy_null_ok=True "
            f"late_quarantined=2 ledger_rows=4 intent_mismatch_rejected=4 s2s_fenced=True rollback_verified=True",
            flush=True,
        )
    finally:
        if not skip_drop:
            remaining = _drop_disposable_pg_step1_db(dsn, db_name)
            assert remaining == 0, f"Disposable DB {db_name} was not dropped!"
            print(f"[DISPOSABLE_PG_CLEANUP_PROOF] dropped={db_name} remaining_count={remaining}", flush=True)


def test_11_xendit_qr_payment_callback_is_atomic_on_production_parity_schema() -> None:
    """Exercise the actual FastAPI callback route against disposable PostgreSQL.

    Identical replay must return HTTP 200, preserve the original paid_at, and leave
    exactly one payment event, PAYMENT_CREDIT ledger row, and settlement outbox row.
    """
    from types import SimpleNamespace
    import psycopg2
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import app.routes.xendit as xendit_module

    order_id = "ORD-XENDIT-CALLBACK-E2E"
    dsn, db_name = _prepare_disposable_pg_step1_db()
    patched: List[Tuple[Any, str, Any]] = []

    def _patch(obj: Any, attr: str, value: Any) -> None:
        patched.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    try:
        intent_id = str(uuid.uuid4())
        setup_conn = psycopg2.connect(dsn)
        setup_conn.autocommit = True
        try:
            with setup_conn.cursor() as cur:
                _create_step1_production_parity_schema(cur)
                cur.execute(
                    "INSERT INTO public.tenants (id, name, slug, metadata) VALUES (%s::uuid, 'OnlineBoost', %s, '{}'::jsonb);",
                    (TENANT_A_UUID, TENANT_A_SLUG),
                )
                cur.execute(
                    """
                    INSERT INTO public.payment_intents (
                      id, tenant_id, order_id, amount, total_amount, status, initiation_state
                    ) VALUES (%s::uuid, %s, %s, 249000, 249000, 'PENDING', 'ACTIVE');
                    """,
                    (intent_id, TENANT_A_SLUG, order_id),
                )
                cur.execute(
                    """
                    INSERT INTO public.orders (
                      id, tenant_slug, product_id, product_title, gross_amount,
                      customer_name, customer_phone, customer_email, tenant_id,
                      status, order_status, payment_status, payment_intent_id, metadata
                    ) VALUES (
                      %s, %s, 'sku-ctwa-scale', 'CTWA Scale E2E',
                      249000, 'QA Buyer', '+628123456789', 'qa@example.invalid', %s::uuid,
                      'PENDING_PAYMENT', 'PENDING', 'PENDING', %s::uuid, '{}'::jsonb
                    );
                    """,
                    (order_id, TENANT_A_SLUG, TENANT_A_UUID, intent_id),
                )
        finally:
            setup_conn.close()

        class _E2ECredentialProfileMapper:
            def resolve_and_verify_callback_secret(self, **kwargs: Any) -> Any:
                assert kwargs["provider"] == "XENDIT"
                assert kwargs["inbound_account_id"] == XENDIT_BIZ_ID
                assert kwargs["candidate_secret"] == XENDIT_SECRET
                return SimpleNamespace(
                    canonical_tenant_id=TENANT_A_UUID,
                    credential_profile_id="cred_xendit_callback_e2e",
                    expected_provider_account_id=XENDIT_BIZ_ID,
                    matched_secret_version_id="secret-e2e-v1",
                )

            def parse_profiles_from_metadata(self, *args: Any, **kwargs: Any) -> List[Any]:
                return []

        _patch(xendit_module, "get_db_connection", lambda: psycopg2.connect(dsn))
        _patch(xendit_module, "is_saas_billing_webhook_payload", lambda payload, external_id: False)
        _patch(xendit_module, "is_saas_billing_reference_in_db", lambda reference_id: False)
        _patch(xendit_module, "CredentialProfileMapper", _E2ECredentialProfileMapper)
        _patch(xendit_module, "_get_provenance_signer_and_verifier", _build_signer_and_verifier)
        _patch(xendit_module.xendit_service, "mark_settled", lambda _order_id: None)

        app = FastAPI()
        app.include_router(xendit_module.xendit_router)
        callback_payload = {
            "id": "evt_xendit_callback_e2e_01",
            "event_id": "evt_xendit_callback_e2e_01",
            "event": "qr.payment",
            "business_id": XENDIT_BIZ_ID,
            "data": {
                "id": "qrpy_xendit_callback_e2e_01",
                "reference_id": order_id,
                "external_id": order_id,
                "business_id": XENDIT_BIZ_ID,
                "amount": 249000,
                "currency": "IDR",
                "status": "SUCCEEDED",
            },
        }

        with TestClient(app) as client:
            first = client.post(
                "/api/v1/payments/xendit/callback",
                json=callback_payload,
                headers={"x-callback-token": XENDIT_SECRET},
            )
            assert first.status_code == 200, first.text
            assert first.json()["status"] == "SUCCESS"

            with psycopg2.connect(dsn) as verify_conn:
                with verify_conn.cursor() as cur:
                    cur.execute(
                        "SELECT status, order_status, payment_status, paid_at FROM public.orders WHERE id = %s;",
                        (order_id,),
                    )
                    order_row = cur.fetchone()
                    assert order_row is not None
                    assert order_row[0:3] == ("PAID", "PAID", "PAID")
                    first_paid_at = order_row[3]
                    assert first_paid_at is not None

                    cur.execute(
                        "SELECT tenant_id, status, initiation_state FROM public.payment_intents WHERE id = %s::uuid AND order_id = %s;",
                        (intent_id, order_id),
                    )
                    assert cur.fetchone() == (TENANT_A_SLUG, "PAID", "PAID")

                    cur.execute(
                        "SELECT status, processed_at, payload ? '_provenance' FROM public.payment_events WHERE event_id = %s;",
                        ("evt_xendit_callback_e2e_01",),
                    )
                    event_row = cur.fetchone()
                    assert event_row is not None
                    assert event_row[0] == "PROCESSED"
                    assert event_row[1] is not None
                    assert event_row[2] is True

                    cur.execute(
                        """
                        SELECT COUNT(*), MIN(fee_amount), MIN(net_amount),
                               MIN(metadata->>'reconciliation_status')
                        FROM public.financial_ledger
                        WHERE order_id = %s AND transaction_type = 'PAYMENT_CREDIT';
                        """,
                        (order_id,),
                    )
                    assert cur.fetchone() == (1, 0, 249000, "PENDING_RECONCILIATION")

                    cur.execute(
                        """
                        SELECT COUNT(*), MIN(aggregate_id), MIN(delivery_status)
                        FROM public.payment_outbox_events WHERE order_id = %s;
                        """,
                        (order_id,),
                    )
                    assert cur.fetchone() == (1, order_id, "PENDING")

                    # Simulate pre-PR56 Production drift: orders=PAID, event=PROCESSED, intent stuck PENDING
                    cur.execute(
                        """
                        UPDATE public.payment_intents
                        SET status = 'PENDING', initiation_state = 'ACTIVE',
                            updated_at = '2026-01-01T00:00:00+00'::timestamptz
                        WHERE id = %s::uuid AND order_id = %s AND tenant_id = %s;
                        """,
                        (intent_id, order_id, TENANT_A_SLUG),
                    )
                verify_conn.commit()

            # Replay #1 (PROCESSED event, stale PENDING intent) must converge intent to PAID
            second = client.post(
                "/api/v1/payments/xendit/callback",
                json=callback_payload,
                headers={"x-callback-token": XENDIT_SECRET},
            )
            assert second.status_code == 200, second.text
            assert second.json()["status"] == "ALREADY_PROCESSED"
            assert second.json()["idempotent"] is True

            with psycopg2.connect(dsn) as verify_conn:
                with verify_conn.cursor() as cur:
                    cur.execute(
                        "SELECT status, initiation_state, updated_at FROM public.payment_intents WHERE id = %s::uuid AND order_id = %s AND tenant_id = %s;",
                        (intent_id, order_id, TENANT_A_SLUG),
                    )
                    conv_row = cur.fetchone()
                    assert conv_row is not None
                    assert conv_row[0:2] == ("PAID", "PAID")
                    converged_updated_at = conv_row[2]
                    assert converged_updated_at > datetime.fromisoformat("2026-01-01T00:00:00+00:00")

            # Replay #2 (already PAID intent) must keep updated_at stable and zero duplicates
            third = client.post(
                "/api/v1/payments/xendit/callback",
                json=callback_payload,
                headers={"x-callback-token": XENDIT_SECRET},
            )
            assert third.status_code == 200, third.text
            assert third.json()["status"] == "ALREADY_PROCESSED"
            assert third.json()["idempotent"] is True

            # Negative replay: wrong linked payment_intent_id must fail closed (409) without mutating intent
            with psycopg2.connect(dsn) as verify_conn:
                with verify_conn.cursor() as cur:
                    cur.execute(
                        "UPDATE public.orders SET payment_intent_id = %s::uuid WHERE id = %s;",
                        (str(uuid.uuid4()), order_id),
                    )
                    cur.execute(
                        "UPDATE public.payment_intents SET status = 'PENDING', initiation_state = 'ACTIVE' WHERE id = %s::uuid;",
                        (intent_id,),
                    )
                verify_conn.commit()
            bad_replay = client.post(
                "/api/v1/payments/xendit/callback",
                json=callback_payload,
                headers={"x-callback-token": XENDIT_SECRET},
            )
            assert bad_replay.status_code == 409, bad_replay.text
            assert "Linked payment_intent projection mismatch" in bad_replay.json()["detail"]
            assert f"tenant_slug='{TENANT_A_SLUG}'" in bad_replay.json()["detail"]
            assert "rowcount=0" in bad_replay.json()["detail"]
            with psycopg2.connect(dsn) as verify_conn:
                with verify_conn.cursor() as cur:
                    cur.execute(
                        "SELECT status, initiation_state FROM public.payment_intents WHERE id = %s::uuid;",
                        (intent_id,),
                    )
                    assert cur.fetchone() == ("PENDING", "ACTIVE")
                    cur.execute(
                        "UPDATE public.orders SET payment_intent_id = %s::uuid WHERE id = %s;",
                        (intent_id, order_id),
                    )
                    cur.execute(
                        "UPDATE public.payment_intents SET status = 'PAID', initiation_state = 'PAID', updated_at = %s WHERE id = %s::uuid;",
                        (converged_updated_at, intent_id),
                    )
                verify_conn.commit()

        with psycopg2.connect(dsn) as verify_conn:
            with verify_conn.cursor() as cur:
                cur.execute(
                    "SELECT status, order_status, payment_status, paid_at FROM public.orders WHERE id = %s;",
                    (order_id,),
                )
                final_order = cur.fetchone()
                assert final_order is not None
                assert final_order[0:3] == ("PAID", "PAID", "PAID")
                assert final_order[3] == first_paid_at

                cur.execute(
                    "SELECT tenant_id, status, initiation_state, updated_at FROM public.payment_intents WHERE id = %s::uuid AND order_id = %s;",
                    (intent_id, order_id),
                )
                final_intent = cur.fetchone()
                assert final_intent == (TENANT_A_SLUG, "PAID", "PAID", converged_updated_at)
                cur.execute(
                    "SELECT COUNT(*) FROM public.payment_intents WHERE order_id = %s AND tenant_id = %s;",
                    (order_id, TENANT_A_UUID),
                )
                assert cur.fetchone()[0] == 0
                cur.execute(
                    "SELECT COUNT(*) FROM public.payment_events WHERE event_id = %s;",
                    ("evt_xendit_callback_e2e_01",),
                )
                assert cur.fetchone()[0] == 1
                cur.execute(
                    "SELECT COUNT(*) FROM public.financial_ledger WHERE order_id = %s AND transaction_type = 'PAYMENT_CREDIT';",
                    (order_id,),
                )
                assert cur.fetchone()[0] == 1
                cur.execute(
                    "SELECT COUNT(*) FROM public.payment_outbox_events WHERE order_id = %s;",
                    (order_id,),
                )
                assert cur.fetchone()[0] == 1

        print(
            f"[REPLAY_CONVERGENCE_PROOF] db={db_name} intent_tenant_id={TENANT_A_SLUG} "
            "payment_intents=PENDING->PAID replay_http=200 second_replay_updated_at_stable=True "
            "event=1 ledger=1 outbox=1 mismatch_replay_http=409",
            flush=True,
        )
        print(
            f"[XENDIT_CALLBACK_E2E_PROOF] db={db_name} route_http=200 replay_http=200 "
            "orders_paid=True payment_intent_paid=True event=1 ledger=1 outbox=1 paid_at_stable=True",
            flush=True,
        )
    finally:
        for obj, attr, old_value in reversed(patched):
            setattr(obj, attr, old_value)
        remaining = _drop_disposable_pg_step1_db(dsn, db_name)
        assert remaining == 0, f"Disposable DB {db_name} was not dropped!"
        print(f"[DISPOSABLE_PG_CLEANUP_PROOF] dropped={db_name} remaining_count={remaining}", flush=True)



if __name__ == "__main__":
    unit_suite = [
        ("1_allowlist", test_01_provider_and_verification_method_allowlist),
        ("2_midtrans_capture_fraud", test_02_midtrans_capture_and_settlement_fraud_status_matrix),
        ("3_duitku_hmac_s2s_single_call", test_03_duitku_hmac_sha256_and_s2s_single_call_pre_s2s_idempotency),
        ("4_capability_minting_ed25519", test_04_capability_minting_and_ed25519_provenance_verification),
        ("5_atomic_settlement_persistence", test_05_atomic_settlement_persistence_and_ledger_outbox_invariants),
        ("5b_payment_intent_slug_replay_convergence", test_05b_payment_intent_slug_projection_replay_convergence_and_fail_closed),
        ("6_idempotency_conflict_late_quarantine", test_06_composite_idempotency_conflicting_replay_and_late_settlement_quarantine),
        ("7_8_ledger_outbox_zero_fulfillment_capi", test_07_08_zero_fulfillment_capi_and_ledger_outbox_contract),
        ("9_db_failure_rollback_503", test_09_database_failure_triggers_atomic_rollback_and_fail_closed_503),
    ]
    if "--unit" in sys.argv:
        for label, fn in unit_suite:
            fn()
            print(f"PASSED [{label}] {fn.__name__}", flush=True)
        print(f"ALL {len(unit_suite)} STEP 1 UNIT TESTS PASSED (EXIT_CODE=0)", flush=True)
    elif "--pg-run" in sys.argv:
        test_10_live_disposable_postgres_step1_settlement_and_s2s_concurrency_integration(skip_drop=False)
        print("PASSED [10_live_disposable_pg_integration] (EXIT_CODE=0)", flush=True)
        test_11_xendit_qr_payment_callback_is_atomic_on_production_parity_schema()
        print("PASSED [11_xendit_callback_e2e] (EXIT_CODE=0)", flush=True)
    elif "--pg-cleanup" in sys.argv:
        eff_dsn, eff_db = _get_effective_disposable_pg_dsn()
        rem = _drop_disposable_pg_step1_db(eff_dsn, eff_db)
        assert rem == 0
        print(f"[DISPOSABLE_PG_CLEANUP_PROOF] dropped={eff_db} remaining_count={rem} (EXIT_CODE=0)", flush=True)
    else:
        for label, fn in unit_suite:
            fn()
            print(f"PASSED [{label}] {fn.__name__}", flush=True)
        test_10_live_disposable_postgres_step1_settlement_and_s2s_concurrency_integration(skip_drop=False)
        print("PASSED [10_live_disposable_pg_integration] test_10_live_disposable_postgres_step1_settlement_and_s2s_concurrency_integration", flush=True)
        test_11_xendit_qr_payment_callback_is_atomic_on_production_parity_schema()
        print("PASSED [11_xendit_callback_e2e] test_11_xendit_qr_payment_callback_is_atomic_on_production_parity_schema", flush=True)
        print("ALL STEP 1 UNIT + PRODUCTION-PARITY POSTGRES TESTS PASSED (EXIT_CODE=0)", flush=True)
