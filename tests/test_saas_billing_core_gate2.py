"""tests/test_saas_billing_core_gate2.py

BoonTrack Core - Gate 2 SaaS Billing Acceptance Tests (Opsi 2 - CCC Mandated).

Covers:
- G2-01: Core single financial authority (SSOT gross_amount, client amount ignored,
  proration, unique_code separation, signed inter-service auth on /create & /recover-pending,
  single-ingress Xendit webhook in app/routes/xendit.py, legacy webhook routes locked/retired).
- G2-02: Fail-closed Class 1 affiliate identity verification (NULL/missing record,
  is_bank_verified=None/False, screening_status=None/empty/PENDING/unknown/REJECTED,
  self-referral UUID & slug; ZERO commission accrual / ZERO payout writes).
- G2-04: Settlement idempotency, monotonic SETTLED (late EXPIRED/FAILED cannot downgrade),
  PENDING_PROVIDER pre-reservation & recovery without duplicate invoice creation,
  webhook signature/token & HMAC verification, non-integer IDR 422, DB/RPC failure returning
  non-2xx for safe Xendit retry, and SAAS_BILLING_STAGE3_HOLD=true fail-closed enforcement.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.security.inter_service_auth import (
    create_inter_service_signed_headers,
    replay_guard,
)
from app.routes.billing_routes import billing_router
from app.routes.shop_subscription_routes import (
    shop_subscription_fastapi_router,
)
from app.routes.xendit import process_xendit_webhook_core, xendit_router
from app.services.saas_billing_service import (
    SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
    SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE,
    STAGE3_BILLING_HOLD_ERROR_CODE,
    compute_tier_lifecycle_pricing,
    create_saas_billing_invoice,
    evaluate_affiliate_identity_and_self_referral,
    is_saas_billing_webhook_payload,
    recover_pending_provider_invoice,
    resolve_authoritative_billing_attribution,
    resolve_canonical_billing_target,
)


TENANT_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_TENANT_UUID = "22222222-2222-4222-8222-222222222222"
AFFILIATE_UUID = "33333333-3333-4333-8333-333333333333"
AFF_TENANT_UUID = "44444444-4444-4444-8444-444444444444"


class _FakeExecResult:
    def __init__(self, data: Any = None):
        self.data = data


class _FakeQuery:
    def __init__(self, db: "FakeSupabaseDB", table: str):
        self.db = db
        self.table = table
        self.op = "select"
        self.payload: Any = None
        self.filters: List[tuple] = []
        self.single_mode = False

    def select(self, *_args, **_kwargs):
        self.op = "select"
        return self

    def insert(self, payload: Dict[str, Any]):
        self.op = "insert"
        self.payload = dict(payload)
        return self

    def update(self, payload: Dict[str, Any]):
        self.op = "update"
        self.payload = dict(payload)
        return self

    def eq(self, col: str, val: Any):
        self.filters.append((col, val))
        return self

    def limit(self, _n: int):
        return self

    def maybe_single(self):
        self.single_mode = True
        return self

    def single(self):
        self.single_mode = True
        return self

    def execute(self):
        if self.table in self.db.fail_tables:
            raise RuntimeError(f"SIMULATED_DB_ERROR:{self.table}:{self.op}")

        if self.op == "insert":
            if self.table == "saas_billing_invoices" and self.db.fail_invoice_insert:
                raise RuntimeError("SIMULATED_INSERT_FAILED")
            row = dict(self.payload)
            if self.table == "saas_billing_invoices" and row.get("idempotency_key"):
                for existing in self.db.tables.get(self.table, []):
                    if (
                        str(existing.get("tenant_id")) == str(row.get("tenant_id"))
                        and existing.get("idempotency_key") == row.get("idempotency_key")
                    ):
                        raise RuntimeError("23505: duplicate key value violates unique constraint uq_saas_billing_invoices_tenant_idempotency")
            row.setdefault("id", str(uuid.uuid4()))
            self.db.tables.setdefault(self.table, []).append(row)
            self.db.write_log.append((self.table, "insert", row))
            return _FakeExecResult(dict(row) if self.single_mode else [dict(row)])

        if self.op == "update":
            if self.table == "saas_billing_invoices" and self.db.fail_invoice_update:
                raise RuntimeError("SIMULATED_POST_PROVIDER_UPDATE_FAILED")
            updated = []
            for row in self.db.tables.get(self.table, []):
                if all(str(row.get(c)) == str(v) for c, v in self.filters):
                    row.update(self.payload)
                    updated.append(dict(row))
            self.db.write_log.append((self.table, "update", updated))
            if self.single_mode:
                return _FakeExecResult(updated[0] if updated else None)
            return _FakeExecResult(updated)

        matched = [
            dict(row)
            for row in self.db.tables.get(self.table, [])
            if all(str(row.get(c)) == str(v) for c, v in self.filters)
        ]
        if self.single_mode:
            return _FakeExecResult(matched[0] if matched else None)
        return _FakeExecResult(matched)


class _FakeRpcCall:
    def __init__(self, db: "FakeSupabaseDB", fn_name: str, params: Dict[str, Any]):
        self.db = db
        self.fn_name = fn_name
        self.params = dict(params)

    def execute(self):
        self.db.rpc_calls.append((self.fn_name, self.params))
        if self.db.fail_rpc:
            raise RuntimeError("SIMULATED_RPC_DB_DOWN")
        if self.fn_name != "fn_settle_saas_billing_webhook":
            raise RuntimeError(f"UNEXPECTED_RPC:{self.fn_name}")
        return _FakeExecResult(self.db.simulate_settle_rpc(self.params))


class FakeSupabaseDB:
    """In-memory transactional simulator matching fn_settle_saas_billing_webhook semantics."""

    def __init__(self):
        self.tables: Dict[str, List[Dict[str, Any]]] = {
            "tenants": [],
            "affiliates": [],
            "affiliate_referrals": [],
            "saas_billing_invoices": [],
            "saas_billing_webhook_events": [],
            "affiliate_commissions": [],
            "payout_requests": [],
        }
        self.write_log: List[tuple] = []
        self.rpc_calls: List[tuple] = []
        self.fail_tables: set = set()
        self.fail_invoice_insert: bool = False
        self.fail_invoice_update: bool = False
        self.fail_rpc: bool = False
        self.activation_count: int = 0

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self, name)

    def from_(self, name: str) -> _FakeQuery:
        return _FakeQuery(self, name)

    def rpc(self, fn_name: str, params: Dict[str, Any]) -> _FakeRpcCall:
        return _FakeRpcCall(self, fn_name, params)

    def simulate_settle_rpc(self, params: Dict[str, Any]) -> Dict[str, Any]:
        ev_id = params["p_provider_event_id"]
        lookup_id = params["p_invoice_lookup_id"]
        xendit_id = params["p_xendit_invoice_id"]
        ev_status = str(params["p_event_status"] or "").upper()
        paid_amount = params["p_paid_amount"]
        is_settled = ev_status in ("PAID", "SETTLED", "SETTLEMENT", "SUCCEEDED", "SUCCESS", "COMPLETED")

        for ev in self.tables["saas_billing_webhook_events"]:
            if ev["provider_event_id"] == ev_id:
                return {
                    "success": True,
                    "status_code": 200,
                    "outcome": "DUPLICATE_EVENT_IGNORED",
                    "is_duplicate": True,
                }

        inv = None
        for row in self.tables["saas_billing_invoices"]:
            if (lookup_id and (row.get("invoice_id") == lookup_id or row.get("xendit_external_id") == lookup_id)) or (
                xendit_id and row.get("xendit_invoice_id") == xendit_id
            ):
                inv = row
                break
        if inv is None:
            return {"success": False, "status_code": 404, "outcome": "INVOICE_NOT_FOUND", "error": "INVOICE_NOT_FOUND"}

        if str(inv.get("status", "")).upper() == "SETTLED":
            outcome = "DUPLICATE_SETTLEMENT_IGNORED" if is_settled else "STALE_OUT_OF_ORDER_IGNORED"
            self.tables["saas_billing_webhook_events"].append(
                {"provider_event_id": ev_id, "invoice_id": inv["invoice_id"], "outcome": outcome}
            )
            return {
                "success": True,
                "status_code": 200,
                "outcome": outcome,
                "is_duplicate": is_settled,
                "ignored_out_of_order": not is_settled,
                "invoice": dict(inv),
            }

        if not is_settled:
            if ev_status == "EXPIRED":
                inv["status"] = "EXPIRED"
            elif ev_status in ("FAILED", "VOID", "CANCELLED", "CANCELED"):
                inv["status"] = "FAILED"
            self.tables["saas_billing_webhook_events"].append(
                {"provider_event_id": ev_id, "invoice_id": inv["invoice_id"], "outcome": "UNSETTLED_NO_ACTIVATION"}
            )
            return {
                "success": True,
                "status_code": 200,
                "outcome": "UNSETTLED_NO_ACTIVATION",
                "invoice": dict(inv),
            }

        if paid_amount is None or paid_amount < int(inv["payable_amount_idr"]):
            return {"success": False, "status_code": 400, "outcome": "INSUFFICIENT_PAID_AMOUNT", "error": "UNDERPAID"}

        inv["status"] = "SETTLED"
        inv["paid_amount_idr"] = paid_amount
        inv["settlement_event_id"] = ev_id
        self.activation_count += 1
        self.tables["saas_billing_webhook_events"].append(
            {"provider_event_id": ev_id, "invoice_id": inv["invoice_id"], "outcome": "SETTLED_AND_ACTIVATED"}
        )
        return {
            "success": True,
            "status_code": 200,
            "outcome": "SETTLED_AND_ACTIVATED",
            "invoice": dict(inv),
            "subscription": {"id": "sub-activated-1", "status": "ACTIVE"},
        }


def _seed_tenant(db: FakeSupabaseDB, **overrides) -> Dict[str, Any]:
    row = {
        "id": TENANT_UUID,
        "slug": "shabu-ajhi",
        "name": "Shabu Ajhi",
        "tier": "FREE_FOREVER",
        "status": "ACTIVE",
        "subscription_tier": "FREE_FOREVER",
        "subscription_status": "ACTIVE",
        "subscription_ends_at": None,
        "trial_ends_at": None,
        "metadata": {"email": "owner@shabu-ajhi.id", "whatsapp": "081234567890"},
    }
    row.update(overrides)
    db.tables["tenants"].append(row)
    return row


def test_authoritative_ssot_pricing_and_unique_code_separation():
    target = resolve_canonical_billing_target(plan_tier="PRO_SCALE", duration_months=1)
    assert target["gross_amount"] == 299000
    assert target["ssot_amount_idr"] == 299000

    now = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
    lifecycle = compute_tier_lifecycle_pricing(
        current_tier_raw="STARTER",
        current_status_raw="ACTIVE",
        current_expires_at=(now + timedelta(days=15)).isoformat(),
        is_trial=False,
        target=target,
        unique_code=327,
        now=now,
    )
    assert lifecycle["is_upgrade"] is True
    assert lifecycle["gross_amount"] == 299000
    assert lifecycle["proration_credit_idr"] == 49500
    assert lifecycle["unique_code"] == 327
    assert lifecycle["invoice_amount"] == (299000 - 49500) + 327
    assert lifecycle["payable_amount_idr"] == lifecycle["invoice_amount"]


def test_non_waba_addon_blocked_under_strict_hold(monkeypatch):
    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "false")
    with pytest.raises(PermissionError, match="ADDON_NOT_AVAILABLE"):
        resolve_canonical_billing_target(addon_sku="SHOP-WA-NONWABA-ENGINE")


@pytest.mark.parametrize(
    "aff_row,expected_status",
    [
        (None, "FAILED_CLASS1_IDENTITY"),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": None,
                "is_bank_verified": True,
            },
            "PENDING_CLASS1_VERIFICATION",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": "",
                "is_bank_verified": True,
            },
            "PENDING_CLASS1_VERIFICATION",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": "PENDING",
                "is_bank_verified": True,
            },
            "PENDING_CLASS1_VERIFICATION",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": "APPROVED",
                "is_bank_verified": None,
            },
            "PENDING_CLASS1_VERIFICATION",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": "APPROVED",
                "is_bank_verified": False,
            },
            "PENDING_CLASS1_VERIFICATION",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": AFF_TENANT_UUID,
                "screening_status": "REJECTED",
                "is_bank_verified": True,
            },
            "FAILED_CLASS1_IDENTITY",
        ),
        (
            {
                "id": AFFILIATE_UUID,
                "referral_code": "partner1",
                "status": "active",
                "tenant_id": TENANT_UUID,
                "screening_status": "APPROVED",
                "is_bank_verified": True,
            },
            "FAILED_SELF_REFERRAL",
        ),
    ],
)
def test_g2_02_fail_closed_class1_never_promotes_incomplete_records(aff_row, expected_status):
    res = evaluate_affiliate_identity_and_self_referral(
        aff_row=aff_row,
        buyer_tenant_id=TENANT_UUID,
        buyer_tenant_slug="shabu-ajhi",
    )
    assert res["validation_status"] == expected_status
    assert res["validation_status"] != "VERIFIED_CLASS1"


def test_g2_02_locked_metadata_missing_affiliate_row_fails_closed():
    db = FakeSupabaseDB()
    tenant = _seed_tenant(
        db,
        metadata={
            "billing_attribution": {
                "referral_code": "ghost-ref",
                "affiliate_id": AFFILIATE_UUID,
            }
        },
    )
    attr = resolve_authoritative_billing_attribution(
        supabase=db,
        tenant=tenant,
        tenant_slug="shabu-ajhi",
    )
    assert attr["attribution_validation_status"] == "FAILED_CLASS1_IDENTITY"
    assert attr["attribution_validation_status"] != "VERIFIED_CLASS1"
    assert attr["affiliate_id"] is None
    assert attr["attribution_reason"] == "LOCKED_AFFILIATE_RECORD_NOT_FOUND"
    assert db.tables["affiliate_commissions"] == []
    assert db.tables["payout_requests"] == []


def test_g2_02_verified_class1_only_when_record_exists_and_all_checks_pass():
    db = FakeSupabaseDB()
    tenant = _seed_tenant(db)
    db.tables["affiliates"].append({
        "id": AFFILIATE_UUID,
        "referral_code": "mitra-resmi",
        "status": "active",
        "tenant_id": AFF_TENANT_UUID,
        "screening_status": "APPROVED",
        "is_bank_verified": True,
    })
    attr = resolve_authoritative_billing_attribution(
        supabase=db,
        tenant=tenant,
        tenant_slug="shabu-ajhi",
        requested_referral_code="mitra-resmi",
    )
    assert attr["attribution_validation_status"] == "VERIFIED_CLASS1"
    assert attr["affiliate_id"] == AFFILIATE_UUID
    assert db.tables["affiliate_commissions"] == []
    assert db.tables["payout_requests"] == []


@pytest.mark.asyncio
async def test_pending_provider_reserved_before_xendit_and_recovered_without_duplicate(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)

    db.fail_invoice_update = True
    xendit_posts = []

    async def fake_post(url, headers, payload):
        xendit_posts.append((url, payload))
        return 200, {
            "id": "xnd_inv_stuck_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/stuck001",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201010212STUCK001"}],
        }

    create_res = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        unique_code=123,  # Observasi G2-01: Core locks unique_code=0 authoritatively
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert create_res["success"] is False
    assert create_res["status_code"] == 500
    assert len(xendit_posts) == 1
    assert xendit_posts[0][1]["amount"] == 99000
    assert len(db.tables["saas_billing_invoices"]) == 1
    stuck_inv = db.tables["saas_billing_invoices"][0]
    assert stuck_inv["status"] == "PENDING_PROVIDER"
    assert stuck_inv["gross_amount"] == 99000
    assert stuck_inv["unique_code"] == 0
    assert stuck_inv["invoice_amount"] == 99000

    db.fail_invoice_update = False

    async def fake_get(url, headers):
        return 200, [
            {
                "id": "xnd_inv_stuck_001",
                "external_id": stuck_inv["xendit_external_id"],
                "status": "PAID",
                "paid_amount": 99000,
                "currency": "IDR",
            }
        ]

    rec_res = await recover_pending_provider_invoice(
        invoice_id=stuck_inv["invoice_id"],
        tenant_id=TENANT_UUID,
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_get=fake_get,
    )
    assert rec_res["success"] is True
    assert rec_res["outcome"] == "SETTLED_AND_ACTIVATED"
    assert len(xendit_posts) == 1
    assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
    assert db.activation_count == 1

    rec_again = await recover_pending_provider_invoice(
        invoice_id=stuck_inv["invoice_id"],
        tenant_id=TENANT_UUID,
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_get=fake_get,
    )
    assert rec_again["success"] is True
    assert rec_again["outcome"] == "ALREADY_SETTLED"
    assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
    assert db.activation_count == 1


@pytest.mark.asyncio
async def test_xendit_single_ingress_stage3_hold_signature_replay_monotonic_and_db_failure(monkeypatch):
    db = FakeSupabaseDB()
    _seed_tenant(db)
    inv_id = "SUB-shabu-ajhi-STARTER-1-1765400000000-abcdef"
    db.tables["saas_billing_invoices"].append({
        "invoice_id": inv_id,
        "xendit_invoice_id": "xnd_inv_live_999",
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
        "status": "PENDING",
    })

    secret = "xendit-super-secret-token"
    monkeypatch.setenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN", secret)

    paid_payload = {
        "id": "xnd_inv_live_999",
        "external_id": inv_id,
        "status": "PAID",
        "paid_amount": 99000,
        "currency": "IDR",
        "event_id": "evt-paid-001",
        "metadata": {"billing_domain": "SAAS_BILLING", "tenant_id": TENANT_UUID, "tenant_slug": "shabu-ajhi"},
    }
    raw_paid = json.dumps(paid_payload, separators=(",", ":"))
    assert is_saas_billing_webhook_payload(paid_payload, inv_id) is True

    with patch("app.services.saas_billing_service._default_supabase_getter", return_value=db):
        monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "true")
        hold_res = await process_xendit_webhook_core(
            paid_payload,
            {"x-callback-token": secret},
            raw_body=raw_paid,
        )
        assert hold_res["http_status"] == 403
        assert hold_res["response"]["error_code"] == SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE
        assert len(db.rpc_calls) == 0

        monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")

        bad_sig = await process_xendit_webhook_core(
            paid_payload,
            {"x-callback-token": "wrong-token"},
            raw_body=raw_paid,
        )
        assert bad_sig["http_status"] == 401
        assert bad_sig["response"]["error"] == "INVALID_WEBHOOK_SIGNATURE"

        float_payload = {**paid_payload, "paid_amount": 99000.5, "event_id": "evt-float-001"}
        float_res = await process_xendit_webhook_core(
            float_payload,
            {"x-callback-token": secret},
            raw_body=json.dumps(float_payload),
        )
        assert float_res["http_status"] == 422
        assert float_res["response"]["error"] == "INVALID_IDR_AMOUNT"

        db.fail_rpc = True
        db_down = await process_xendit_webhook_core(
            paid_payload,
            {"x-callback-token": secret},
            raw_body=raw_paid,
        )
        assert db_down["http_status"] == 503
        assert db_down["response"]["error"] == "SETTLEMENT_RPC_FAILED"
        assert db.tables["saas_billing_invoices"][0]["status"] == "PENDING"

        db.fail_rpc = False
        valid_hmac = hmac.new(secret.encode("utf-8"), raw_paid.encode("utf-8"), hashlib.sha256).hexdigest()
        ok_res = await process_xendit_webhook_core(
            paid_payload,
            {"x-webhook-signature": f"sha256={valid_hmac}"},
            raw_body=raw_paid,
        )
        assert ok_res["http_status"] == 200
        assert ok_res["response"]["outcome"] == "SETTLED_AND_ACTIVATED"
        assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
        assert db.activation_count == 1

        dup_same = await process_xendit_webhook_core(
            paid_payload,
            {"x-callback-token": secret},
            raw_body=raw_paid,
        )
        assert dup_same["http_status"] == 200
        assert dup_same["response"]["is_duplicate"] is True
        assert db.activation_count == 1

        dup_new_evt = {**paid_payload, "event_id": "evt-paid-002"}
        dup_second = await process_xendit_webhook_core(
            dup_new_evt,
            {"x-callback-token": secret},
            raw_body=json.dumps(dup_new_evt),
        )
        assert dup_second["http_status"] == 200
        assert dup_second["response"]["outcome"] == "DUPLICATE_SETTLEMENT_IGNORED"
        assert db.activation_count == 1

        late_expired = {
            **paid_payload,
            "status": "EXPIRED",
            "event_id": "evt-late-expired-003",
        }
        stale_res = await process_xendit_webhook_core(
            late_expired,
            {"x-callback-token": secret},
            raw_body=json.dumps(late_expired),
        )
        assert stale_res["http_status"] == 200
        assert stale_res["response"]["outcome"] == "STALE_OUT_OF_ORDER_IGNORED"
        assert stale_res["response"]["ignored_out_of_order"] is True
        assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
        assert db.activation_count == 1


def test_core_subscription_create_requires_signed_inter_service_auth_and_enforces_hold(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-gate2-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "true")

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    app.include_router(billing_router)
    app.include_router(xendit_router)
    client = TestClient(app)

    payload_dict = {
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "amount": 1,
    }
    raw_body = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")

    unauth = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers={"Content-Type": "application/json"})
    assert unauth.status_code == 401

    with patch.object(replay_guard, "acquire_nonce", return_value=True):
        signed_headers = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-hold-001",
        )
        hold_resp = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=signed_headers)
        assert hold_resp.status_code == 403
        assert hold_resp.json()["detail"]["error"] == STAGE3_BILLING_HOLD_ERROR_CODE

    with patch.object(replay_guard, "acquire_nonce", return_value=True):
        cross_headers = create_inter_service_signed_headers(
            authenticated_tenant_id=OTHER_TENANT_UUID,
            body=raw_body,
            request_id="req-cross-001",
        )
        cross_resp = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=cross_headers)
        assert cross_resp.status_code == 403

    with patch.object(replay_guard, "acquire_nonce", return_value=False):
        replay_headers = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-replay-001",
        )
        replay_resp = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=replay_headers)
        assert replay_resp.status_code == 401

    assert client.post("/api/v1/billing/invoices/inv-1/pay", json={}).status_code == 401
    assert client.post("/api/v1/billing/topup-session", json={"tenant_slug": "shabu-ajhi"}).status_code == 401

    assert client.post("/api/v1/shop/subscriptions/webhook/xendit", json={}).status_code == 403
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    retired_resp = client.post("/api/v1/shop/subscriptions/webhook/xendit", json={})
    assert retired_resp.status_code == 410
    assert retired_resp.json()["detail"]["error_code"] == SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE

    db = FakeSupabaseDB()
    _seed_tenant(db)

    async def fake_post(url, headers, payload):
        assert payload["amount"] == 99000
        return 200, {
            "id": "xnd_inv_ok_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/ok001",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201010212OK001"}],
        }

    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")
    with patch.object(replay_guard, "acquire_nonce", return_value=True), \
         patch("app.services.saas_billing_service._default_supabase_getter", return_value=db), \
         patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=fake_post):
        ok_headers = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-ok-001",
        )
        ok_resp = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=ok_headers)
        assert ok_resp.status_code == 200
        body = ok_resp.json()
        assert body["success"] is True
        assert body["gross_amount"] == 99000
        assert body["invoice_amount"] == 99000
        assert body["unique_code"] == 0
        assert body["qr_string"] == "000201010212OK001"


@pytest.mark.asyncio
async def test_g2_05_idempotency_key_reuses_pending_and_settled_invoice_without_duplicate(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)
    xendit_posts = []

    async def fake_post(url, headers, payload):
        xendit_posts.append((url, payload))
        idx = len(xendit_posts)
        return 200, {
            "id": f"xnd_inv_idem_{idx}",
            "external_id": payload["external_id"],
            "invoice_url": f"https://checkout.xendit.co/web/idem{idx}",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": f"000201010212IDEM{idx}"}],
        }

    first = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-session-key-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert first["success"] is True
    assert first["status"] == "PENDING"
    assert len(xendit_posts) == 1

    second = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-session-key-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert second["success"] is True
    assert second["idempotent_replay"] is True
    assert second["invoice_id"] == first["invoice_id"]
    assert second["invoice_url"] == first["invoice_url"]
    assert len(xendit_posts) == 1
    assert len(db.tables["saas_billing_invoices"]) == 1

    db.tables["saas_billing_invoices"][0]["status"] = "SETTLED"
    third = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-session-key-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert third["success"] is True
    assert third["idempotent_replay"] is True
    assert third["status"] == "SETTLED"
    assert third["invoice_id"] == first["invoice_id"]
    assert len(xendit_posts) == 1

    fourth = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="PRO_SCALE",
        idempotency_key="idem-session-key-002",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert fourth["success"] is True
    assert fourth["invoice_id"] != first["invoice_id"]
    assert len(xendit_posts) == 2


@pytest.mark.asyncio
async def test_g2_06_timeout_and_5xx_mark_provider_unknown_and_recover_cleanly(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)
    post_calls = 0

    async def timeout_post(url, headers, payload):
        nonlocal post_calls
        post_calls += 1
        raise TimeoutError("Read timed out talking to Xendit")

    res_timeout = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-timeout-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=timeout_post,
    )
    assert res_timeout["success"] is False
    assert res_timeout["status_code"] == 502
    assert res_timeout["status"] == "PROVIDER_UNKNOWN"
    assert res_timeout["recoverable"] is True
    assert db.tables["saas_billing_invoices"][0]["status"] == "PROVIDER_UNKNOWN"
    assert post_calls == 1

    async def get_found_pending(url, headers):
        return 200, [
            {
                "id": "xnd_inv_recovered_from_timeout",
                "external_id": res_timeout["external_id"],
                "status": "PENDING",
                "invoice_url": "https://checkout.xendit.co/web/recovered001",
                "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201REC001"}],
            }
        ]

    res_retry = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-timeout-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=timeout_post,
        http_get=get_found_pending,
    )
    assert res_retry["success"] is True
    assert res_retry["idempotent_replay"] is True
    assert res_retry["recovered_from"] == "PROVIDER_UNKNOWN"
    assert res_retry["invoice_id"] == res_timeout["invoice_id"]
    assert res_retry["invoice_url"] == "https://checkout.xendit.co/web/recovered001"
    assert res_retry["status"] == "PENDING"
    assert db.tables["saas_billing_invoices"][0]["status"] == "PENDING"
    assert post_calls == 1

    async def post_503(url, headers, payload):
        return 503, {"error_code": "SERVER_ERROR", "message": "Xendit temporary outage"}

    res_503 = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-503-002",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=post_503,
    )
    assert res_503["success"] is False
    assert res_503["status"] == "PROVIDER_UNKNOWN"
    inv_503 = [r for r in db.tables["saas_billing_invoices"] if r["invoice_id"] == res_503["invoice_id"]][0]
    assert inv_503["status"] == "PROVIDER_UNKNOWN"

    async def get_empty(url, headers):
        return 200, []

    rec_503 = await recover_pending_provider_invoice(
        invoice_id=res_503["invoice_id"],
        tenant_id=TENANT_UUID,
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_get=get_empty,
    )
    assert rec_503["success"] is True
    assert rec_503["outcome"] == "RECOVERED_AS_PROVIDER_FAILED"
    assert inv_503["status"] == "PROVIDER_FAILED"

    async def post_400(url, headers, payload):
        return 400, {"error_code": "API_VALIDATION_ERROR", "message": "Invalid currency"}

    res_400 = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-400-003",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=post_400,
    )
    assert res_400["success"] is False
    assert res_400["status"] == "PROVIDER_FAILED"
    assert res_400["recoverable"] is False
    inv_400 = [r for r in db.tables["saas_billing_invoices"] if r["invoice_id"] == res_400["invoice_id"]][0]
    assert inv_400["status"] == "PROVIDER_FAILED"


def test_g2_01_and_g2_05_route_locks_unique_code_zero_and_enforces_idempotency(monkeypatch):
    monkeypatch.setenv("BOONTRACK_HMAC_SECRET", "test-gate2-hmac-secret-32chars-ok")
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_dev_test_key")

    app = FastAPI()
    app.include_router(shop_subscription_fastapi_router)
    client = TestClient(app)

    db = FakeSupabaseDB()
    _seed_tenant(db)
    xendit_posts = []

    async def fake_post(url, headers, payload):
        xendit_posts.append(payload)
        return 200, {
            "id": f"xnd_inv_route_{len(xendit_posts)}",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/route001",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201ROUTE001"}],
        }

    payload_dict = {
        "tenant_id": TENANT_UUID,
        "tenant_slug": "shabu-ajhi",
        "plan_tier": "STARTER",
        "unique_code": 777,
        "amount": 1,
        "idempotency_key": "idem-route-session-99",
    }
    raw_body = json.dumps(payload_dict, separators=(",", ":")).encode("utf-8")

    with patch.object(replay_guard, "acquire_nonce", return_value=True),          patch("app.services.saas_billing_service._default_supabase_getter", return_value=db),          patch("app.services.saas_billing_service._default_xendit_http_post", side_effect=fake_post):
        h1 = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-route-idem-1",
        )
        r1 = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=h1)
        assert r1.status_code == 200
        b1 = r1.json()
        assert b1["unique_code"] == 0
        assert b1["gross_amount"] == 99000
        assert b1["invoice_amount"] == 99000
        assert len(xendit_posts) == 1
        assert xendit_posts[0]["amount"] == 99000

        h2 = create_inter_service_signed_headers(
            authenticated_tenant_id=TENANT_UUID,
            body=raw_body,
            request_id="req-route-idem-2",
        )
        r2 = client.post("/api/v1/shop/subscriptions/create", content=raw_body, headers=h2)
        assert r2.status_code == 200
        b2 = r2.json()
        assert b2["idempotent_replay"] is True
        assert b2["invoice_id"] == b1["invoice_id"]
        assert len(xendit_posts) == 1


@pytest.mark.asyncio
async def test_p1_b_fast_webhook_settled_before_create_update_cannot_downgrade_to_pending(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)

    async def fast_webhook_post(url, headers, payload):
        inv_row = db.tables["saas_billing_invoices"][0]
        inv_row["xendit_invoice_id"] = "xnd_inv_fast_race_001"
        settle_out = db.simulate_settle_rpc({
            "p_provider_event_id": "evt-fast-race-001",
            "p_invoice_lookup_id": payload["external_id"],
            "p_xendit_invoice_id": "xnd_inv_fast_race_001",
            "p_event_status": "PAID",
            "p_paid_amount": 99000,
        })
        assert settle_out["outcome"] == "SETTLED_AND_ACTIVATED"
        assert inv_row["status"] == "SETTLED"
        return 200, {
            "id": "xnd_inv_fast_race_001",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/fastrace001",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201RACE001"}],
        }

    res = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-race-settled-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fast_webhook_post,
    )
    assert db.tables["saas_billing_invoices"][0]["status"] == "SETTLED"
    assert res["success"] is True
    assert res["status_code"] == 200
    assert res["status"] == "SETTLED"
    assert db.activation_count == 1


@pytest.mark.asyncio
async def test_p1_b_timeout_and_5xx_after_concurrent_settlement_cannot_downgrade_settled(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)

    async def timeout_after_settlement_post(url, headers, payload):
        inv_row = [r for r in db.tables["saas_billing_invoices"] if r["xendit_external_id"] == payload["external_id"]][0]
        inv_row["xendit_invoice_id"] = "xnd_inv_timeout_settled_001"
        db.simulate_settle_rpc({
            "p_provider_event_id": "evt-timeout-settled-001",
            "p_invoice_lookup_id": payload["external_id"],
            "p_xendit_invoice_id": "xnd_inv_timeout_settled_001",
            "p_event_status": "PAID",
            "p_paid_amount": 99000,
        })
        raise TimeoutError("Connection reset after Xendit already processed invoice")

    res_timeout = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-race-timeout-settled-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=timeout_after_settlement_post,
    )
    inv1 = [r for r in db.tables["saas_billing_invoices"] if r["idempotency_key"] == "idem-race-timeout-settled-001"][0]
    assert inv1["status"] == "SETTLED"
    assert res_timeout["success"] is True
    assert res_timeout["status"] == "SETTLED"

    async def http_500_after_settlement_post(url, headers, payload):
        inv_row = [r for r in db.tables["saas_billing_invoices"] if r["xendit_external_id"] == payload["external_id"]][0]
        inv_row["xendit_invoice_id"] = "xnd_inv_500_settled_002"
        db.simulate_settle_rpc({
            "p_provider_event_id": "evt-500-settled-002",
            "p_invoice_lookup_id": payload["external_id"],
            "p_xendit_invoice_id": "xnd_inv_500_settled_002",
            "p_event_status": "PAID",
            "p_paid_amount": 99000,
        })
        return 502, {"error_code": "BAD_GATEWAY", "message": "Proxy timeout"}

    res_500 = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        idempotency_key="idem-race-500-settled-002",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=http_500_after_settlement_post,
    )
    inv2 = [r for r in db.tables["saas_billing_invoices"] if r["idempotency_key"] == "idem-race-500-settled-002"][0]
    assert inv2["status"] == "SETTLED"
    assert res_500["success"] is True
    assert res_500["status"] == "SETTLED"


@pytest.mark.asyncio
async def test_g2_05a_idempotency_key_reused_with_different_target_or_duration_returns_409(monkeypatch):
    monkeypatch.setenv("SAAS_BILLING_STAGE3_HOLD", "false")
    db = FakeSupabaseDB()
    _seed_tenant(db)
    xendit_posts = []

    async def fake_post(url, headers, payload):
        xendit_posts.append(payload)
        return 200, {
            "id": f"xnd_inv_fp_{len(xendit_posts)}",
            "external_id": payload["external_id"],
            "invoice_url": "https://checkout.xendit.co/web/fp001",
            "expiry_date": (datetime.now(timezone.utc) + timedelta(hours=24)).isoformat(),
            "available_qr_codes": [{"qr_code_type": "QRIS", "qr_string": "000201FP001"}],
        }

    first = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        duration_months=1,
        idempotency_key="idem-fp-lock-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert first["success"] is True
    assert len(xendit_posts) == 1

    diff_tier = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="PRO_SCALE",
        duration_months=1,
        idempotency_key="idem-fp-lock-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert diff_tier["success"] is False
    assert diff_tier["status_code"] == 409
    assert diff_tier["error"] == "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"
    assert len(xendit_posts) == 1

    diff_dur = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        plan_tier="STARTER",
        duration_months=12,
        idempotency_key="idem-fp-lock-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert diff_dur["success"] is False
    assert diff_dur["status_code"] == 409
    assert diff_dur["error"] == "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"
    assert len(xendit_posts) == 1

    diff_type = await create_saas_billing_invoice(
        tenant_id=TENANT_UUID,
        tenant_slug="shabu-ajhi",
        addon_sku="SHOP-DYNAMIC-QRIS",
        idempotency_key="idem-fp-lock-001",
        xendit_api_key="xnd_dev_secret_key",
        supabase=db,
        http_post=fake_post,
    )
    assert diff_type["success"] is False
    assert diff_type["status_code"] == 409
    assert diff_type["error"] == "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST"
    assert len(xendit_posts) == 1
