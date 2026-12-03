"""Comprehensive SBX-01 through SBX-27 Mock & Contract Verification Suite.

100% mock-based: executes zero live Xendit sandbox calls, zero Staging/Production
SQL migrations, and zero mutations against legacy tenants.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
from pathlib import Path
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.logging_sanitizer import mask_pii_string, sanitize_pii_recursive
from app.routes.saas_billing_routes import (
    create_saas_billing_quote,
    create_saas_payment_intent,
    read_saas_payment_intent,
    receive_saas_xendit_webhook,
)
from app.schemas.saas_billing import SaaSProduct, SaaSQuoteLineRequest, SaaSQuoteRequest
from app.services.saas_billing_catalog import (
    CANONICAL_SHOP_SKU_ALLOWLIST_V1,
    CATALOG_VERSION,
    CatalogError,
    TaxPolicy,
    add_calendar_months_jakarta_utc,
    calculate_shop_upgrade_proration,
    compute_annual_subcycle_windows,
    evaluate_ai_session_quota,
    get_catalog_entry,
    quantize_idr,
    quote_catalog_items,
)
from app.services.saas_billing_commission import (
    PAYOUT_BLOCKED_REASON,
    SaaSCommissionPayoutLockedError,
    assert_commission_payout_eligible,
    calculate_saas_commission,
    evaluate_commission_hold_status,
)
from app.services.saas_billing_repository import (
    SaaSBillingIdempotencyConflict,
    SaaSBillingRepository,
    SaaSBillingRepositoryError,
    clear_in_memory_quote_cache,
)
from app.services.saas_billing_settlement import SaaSBillingSettlementRepository, SaaSSettlementError
from app.services.saas_billing_webhook_security import (
    WebhookReplayWindowCache,
    sign_saas_webhook_ed25519,
)
from app.services.saas_billing_xendit import SaaSXenditProvider, SaaSXenditSandboxProfile, redact_qr_string
from app.workers.saas_billing_outbox_consumer import SaaSOutboxConsumer, run_saas_outbox_worker_tick


class _MockRequest:
    def __init__(self, payload: dict | None = None, headers: dict | None = None, raw_body: bytes | None = None):
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self._raw_body = (
            raw_body
            if raw_body is not None
            else json.dumps(self._payload, separators=(",", ":")).encode("utf-8")
        )

    async def body(self) -> bytes:
        return self._raw_body

    async def json(self) -> dict:
        return self._payload


class _InMemoryMockDB:
    """Thread-safe in-memory PostgreSQL simulator for 100% offline/mock SBX verification."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.tenants: dict[str, dict] = {
            "00000000-0000-0000-0000-00000000000a": {"id": "00000000-0000-0000-0000-00000000000a", "slug": "tenant_alpha"},
            "00000000-0000-0000-0000-00000000000b": {"id": "00000000-0000-0000-0000-00000000000b", "slug": "tenant_beta"},
        }
        self.quotes: dict[str, dict] = {}
        self.payment_intents: dict[str, dict] = {}
        self.purchases: dict[str, dict] = {}
        self.webhook_events: dict[str, dict] = {}
        self.ledger_entries: list[dict] = []
        self.commissions: list[dict] = []
        self.entitlement_events: list[dict] = []
        self.outbox_events: list[dict] = []
        self.shop_subscriptions: list[dict] = []
        self.tenant_entitlements_touched = False
        self.fail_on_outbox_insert = False

    def snapshot(self) -> dict:
        return {
            "quotes": dict(self.quotes),
            "payment_intents": dict(self.payment_intents),
            "purchases": dict(self.purchases),
            "webhook_events": dict(self.webhook_events),
            "ledger_entries": list(self.ledger_entries),
            "commissions": list(self.commissions),
            "entitlement_events": list(self.entitlement_events),
            "outbox_events": list(self.outbox_events),
            "shop_subscriptions": list(self.shop_subscriptions),
        }

    def restore(self, snap: dict) -> None:
        self.quotes = snap["quotes"]
        self.payment_intents = snap["payment_intents"]
        self.purchases = snap["purchases"]
        self.webhook_events = snap["webhook_events"]
        self.ledger_entries = snap["ledger_entries"]
        self.commissions = snap["commissions"]
        self.entitlement_events = snap["entitlement_events"]
        self.outbox_events = snap["outbox_events"]
        self.shop_subscriptions = snap["shop_subscriptions"]


class _MockCursor:
    def __init__(self, conn: "_MockConnection") -> None:
        self._conn = conn
        self._rows: list[tuple] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def execute(self, sql: str, params: tuple = ()) -> None:
        q = " ".join(sql.split())
        db = self._conn.db
        self._rows = []
        self.rowcount = 0

        if "tenant_entitlements" in q.lower():
            db.tenant_entitlements_touched = True

        if q.startswith("SELECT to_regclass"):
            name = params[0] if params else ("public.saas_billing_commissions" if "saas_billing_commissions" in q else "")
            known = {
                "public.saas_billing_quotes",
                "public.saas_billing_commissions",
                "public.shop_subscriptions",
            }
            self._rows = [(name if name in known else None,)]
            return

        if "FROM information_schema.columns" in q:
            if not params:
                if "saas_billing_webhook_events" in q and "l2_key_id" in q:
                    self._rows = [(1,)]
                return
            if len(params) == 2:
                tbl, col = params
                cols_map = {
                    "saas_billing_purchases": {"qr_string"},
                    "saas_billing_webhook_events": {"l2_key_id"},
                }
                if col in cols_map.get(tbl, set()):
                    self._rows = [(1,)]
                return
            tbl = params[0]
            if tbl == "saas_billing_purchases":
                self._rows = [("qr_string",), ("provider_invoice_id",)]
            elif tbl == "shop_subscriptions":
                self._rows = [
                    ("id",), ("tenant_id",), ("tenant_slug",), ("plan_tier",),
                    ("amount",), ("status",), ("xendit_invoice_id",),
                    ("current_period_start",), ("current_period_end",),
                ]
            return

        if q.startswith("SELECT pg_advisory_xact_lock"):
            return

        if "FROM public.saas_billing_quotes" in q and q.startswith("SELECT"):
            if len(params) == 3:
                tid, prod, idem = params
                for row in db.quotes.values():
                    if row["canonical_tenant_id"] == tid and row["product"] == prod and row["idempotency_key"] == idem:
                        self._rows = [(
                            row["quote_id"], row["request_fingerprint"], row["request_reference"],
                            row["catalog_version"], row["line_items"], row["subtotal_idr"],
                            row["tax_policy_id"], row["tax_amount_idr"], row["total_idr"],
                            row["currency"], row["quote_status"], row["payment_intent_allowed"],
                            row["affiliate_id"], row["am_id"], row["expires_at"],
                        )]
                        return
            else:
                qid = params[0]
                row = db.quotes.get(qid)
                if row:
                    self._rows = [(
                        row["quote_id"], row["canonical_tenant_id"], row["product"],
                        row["request_reference"], row["idempotency_key"], row["catalog_version"],
                        row["request_fingerprint"], row["line_items"], row["subtotal_idr"],
                        row["tax_policy_id"], row["tax_amount_idr"], row["total_idr"],
                        row["currency"], row["quote_status"], row["payment_intent_allowed"],
                        row["affiliate_id"], row["am_id"], row["expires_at"],
                    )]
            return

        if q.startswith("INSERT INTO public.saas_billing_quotes"):
            qid, tid, prod, ref, idem, cv, fp, lines_json, sub, tpid, tamt, tot, cur, qs, pia, aff, am, exp = params
            db.quotes[qid] = {
                "quote_id": qid, "canonical_tenant_id": tid, "product": prod,
                "request_reference": ref, "idempotency_key": idem, "catalog_version": cv,
                "request_fingerprint": fp, "line_items": json.loads(lines_json),
                "subtotal_idr": sub, "tax_policy_id": tpid, "tax_amount_idr": tamt,
                "total_idr": tot, "currency": cur, "quote_status": qs,
                "payment_intent_allowed": pia, "affiliate_id": aff, "am_id": am, "expires_at": exp,
            }
            self.rowcount = 1
            return

        if "FROM public.saas_billing_purchases p LEFT JOIN public.payment_intents pi" in q:
            idem = params[0]
            for p in db.purchases.values():
                if p["idempotency_key"] == idem:
                    pi = db.payment_intents.get(p["payment_intent_id"], {})
                    self._rows = [(
                        p["id"], p["canonical_tenant_id"], p["product"], p["request_reference"],
                        p["request_fingerprint"], p["payment_intent_id"], p["payment_status"],
                        p["provider_invoice_id"], p["expires_at"], p["total_idr"], p["currency"],
                        pi.get("qr_string"), pi.get("status"),
                    )]
                    return
            return

        if q.startswith("SELECT id FROM public.tenants"):
            tid = params[0]
            if tid in db.tenants:
                self._rows = [(tid,)]
            return

        if q.startswith("SELECT slug FROM public.tenants"):
            tid = params[0]
            t = db.tenants.get(tid)
            if t:
                self._rows = [(t["slug"],)]
            return

        if "SELECT COUNT(*) FROM public.saas_billing_entitlement_events" in q:
            tid, prod, sku = params
            now = datetime.now(timezone.utc)
            cnt = sum(
                1 for e in db.entitlement_events
                if e["canonical_tenant_id"] == tid
                and e["product"] == prod
                and e["sku"] == sku
                and e["event_status"] == "ACTIVATED"
                and (e["valid_until"] is None or e["valid_until"] > now)
            )
            self._rows = [(cnt,)]
            return

        if q.startswith("INSERT INTO public.payment_intents"):
            tid, order_id, amt, tot, idem, fp = params
            pi_id = str(uuid4())
            db.payment_intents[pi_id] = {
                "id": pi_id, "tenant_id": tid, "order_id": order_id, "amount": amt,
                "total_amount": tot, "status": "PENDING", "initiation_state": "INITIATING",
                "idempotency_key": idem, "request_fingerprint": fp, "qr_string": None, "expires_at": None,
            }
            self._rows = [(pi_id,)]
            self.rowcount = 1
            return

        if q.startswith("INSERT INTO public.saas_billing_purchases"):
            tid, prod, ref, qid, cv, fp, idem, lines_json, sub, tpid, tamt, tot, pi_id, prof_id = params
            p_id = str(uuid4())
            now = datetime.now(timezone.utc)
            db.purchases[p_id] = {
                "id": p_id, "canonical_tenant_id": tid, "product": prod,
                "request_reference": ref, "quote_id": qid, "catalog_version": cv,
                "request_fingerprint": fp, "idempotency_key": idem,
                "line_items": json.loads(lines_json), "subtotal_idr": sub,
                "tax_policy_id": tpid, "tax_amount_idr": tamt, "total_idr": tot,
                "currency": "IDR", "payment_status": "INITIATING",
                "payment_intent_id": pi_id, "provider": "XENDIT",
                "provider_environment": "sandbox", "credential_profile_id": prof_id,
                "provider_invoice_id": None, "qr_string": None, "expires_at": None,
                "created_at": now,
            }
            self._rows = [(p_id, "INITIATING", now)]
            self.rowcount = 1
            return

        if q.startswith("INSERT INTO public.payment_outbox_events"):
            if db.fail_on_outbox_insert:
                raise RuntimeError("MOCK_OUTBOX_INSERT_FAILURE")
            if len(params) == 7:
                eid, agg, pl_json, tid, oid, pi_id, idem = params
                ev_type = "SAAS_PAYMENT_INTENT_CREATE_REQUESTED"
                peid = None
            else:
                eid, agg, pl_json, tid, oid, pi_id, peid, idem = params
                ev_type = "SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED"
            if any(o["idempotency_key"] == idem for o in db.outbox_events):
                return
            db.outbox_events.append({
                "id": str(uuid4()), "event_id": eid, "aggregate_id": agg,
                "event_type": ev_type, "payload": json.loads(pl_json),
                "canonical_tenant_id": tid, "order_id": oid, "payment_intent_id": pi_id,
                "provider": "XENDIT", "provider_event_id": peid, "idempotency_key": idem,
                "status": "PENDING", "delivery_status": "PENDING", "attempt_count": 0,
                "next_retry_at": datetime.now(timezone.utc), "locked_at": None, "locked_by": None,
                "created_at": datetime.now(timezone.utc),
            })
            self.rowcount = 1
            return

        if q.startswith("UPDATE public.saas_billing_purchases SET provider_invoice_id"):
            if "qr_string = %s" in q:
                qr_id, qr_str, exp, p_id, prof_id = params[:5]
            else:
                qr_id, exp, p_id, prof_id = params[:4]
                qr_str = None
            p = db.purchases.get(p_id)
            if p and p["credential_profile_id"] == prof_id and p["provider_environment"] == "sandbox":
                p["provider_invoice_id"] = qr_id
                if qr_str is not None:
                    p["qr_string"] = qr_str
                p["expires_at"] = exp
                p["payment_status"] = "ACTIVE"
                self.rowcount = 1
            return

        if q.startswith("UPDATE public.payment_intents SET qr_string"):
            qr_str, exp, pi_id = params
            pi = db.payment_intents.get(pi_id)
            if pi:
                pi["qr_string"] = qr_str
                pi["expires_at"] = exp
                pi["status"] = "PENDING"
                pi["initiation_state"] = "ACTIVE"
                self.rowcount = 1
            return

        if "FROM public.saas_billing_purchases p JOIN public.payment_intents pi ON pi.id = p.payment_intent_id WHERE p.payment_intent_id::text" in q:
            pi_id = params[0]
            for p in db.purchases.values():
                if p["payment_intent_id"] == pi_id:
                    pi = db.payment_intents[pi_id]
                    self._rows = [(
                        p["id"], p["canonical_tenant_id"], p["product"], p["payment_intent_id"],
                        p["payment_status"], p["total_idr"], p["currency"], p["expires_at"],
                        pi.get("qr_string"), pi.get("status"),
                    )]
                    return
            return

        if "FROM public.saas_billing_purchases WHERE id::text = %s FOR UPDATE" in q:
            p = db.purchases.get(params[0])
            if p:
                self._rows = [(
                    p["id"], p["canonical_tenant_id"], p["product"], p["request_reference"],
                    p["catalog_version"], p["line_items"], p["subtotal_idr"], p["tax_policy_id"],
                    p["tax_amount_idr"], p["total_idr"], p["currency"], p["payment_status"],
                    p["payment_intent_id"], p["provider_environment"], p["credential_profile_id"],
                    p["provider_invoice_id"],
                )]
            return

        if "FROM public.saas_billing_webhook_events WHERE provider = 'XENDIT'" in q:
            ev = db.webhook_events.get(params[0])
            if ev:
                if "processing_status" in q:
                    self._rows = [(ev["payload_sha256"], ev["processing_status"])]
                else:
                    self._rows = [(ev["payload_sha256"],)]
            return

        if q.startswith("INSERT INTO public.saas_billing_webhook_events"):
            peid, phash, p_id, pi_id = params[:4]
            l2_key = params[4] if len(params) > 4 else None
            l2_ok = params[5] if len(params) > 5 else False
            wid = str(uuid4())
            db.webhook_events[peid] = {
                "id": wid, "provider_event_id": peid, "payload_sha256": phash,
                "purchase_id": p_id, "payment_intent_id": pi_id,
                "processing_status": "RECEIVED", "l2_key_id": l2_key,
                "l2_signature_verified": l2_ok,
            }
            self._rows = [(wid,)]
            self.rowcount = 1
            return

        if q.startswith("INSERT INTO public.saas_billing_ledger_entries"):
            tid, p_id, pi_id, prod, sku, amt, peid, cv, pref, meta_json = params
            lid = str(uuid4())
            db.ledger_entries.append({
                "id": lid, "canonical_tenant_id": tid, "purchase_id": p_id,
                "payment_intent_id": pi_id, "product": prod, "sku": sku,
                "amount_idr": amt, "provider_event_id": peid, "catalog_version": cv,
                "policy_reference": pref, "metadata": json.loads(meta_json),
            })
            self._rows = [(lid,)]
            self.rowcount = 1
            return

        if q.startswith("INSERT INTO public.saas_billing_commissions"):
            p_id, tid, sku, net_amt, model, aff, am, aff_bps, am_bps, aff_amt, am_amt, plat_net, h_days, locked = params
            db.commissions.append({
                "purchase_id": p_id, "canonical_tenant_id": tid, "sku": sku,
                "net_catalog_amount_idr": net_amt, "commission_model": model,
                "affiliate_id": aff, "am_id": am, "affiliate_rate_bps": aff_bps,
                "am_rate_bps": am_bps, "affiliate_amount_idr": aff_amt,
                "am_amount_idr": am_amt, "platform_net_idr": plat_net,
                "hold_status": "PENDING_HOLD", "holding_period_days": h_days,
                "final_am_attribution_locked": locked, "payout_eligible": False,
            })
            self.rowcount = 1
            return

        if q.startswith("INSERT INTO public.saas_billing_entitlement_events"):
            if len(params) == 11 and isinstance(params[9], datetime):
                eid, tid, prod, p_id, lid, sku, ekey, qty, cu, vf, vu = params
            else:
                eid, tid, prod, p_id, lid, sku, ekey, qty, cu, vdays, _ = params
                vf = datetime.now(timezone.utc)
                vu = vf + timedelta(days=int(vdays)) if vdays is not None else None
            db.entitlement_events.append({
                "event_id": eid, "canonical_tenant_id": tid, "product": prod,
                "purchase_id": p_id, "ledger_entry_id": lid, "sku": sku,
                "entitlement_key": ekey, "quantity": qty, "credit_units": cu,
                "valid_from": vf, "valid_until": vu, "event_status": "REQUESTED",
            })
            self.rowcount = 1
            return

        if q.startswith("UPDATE public.saas_billing_purchases SET payment_status = 'PAID'"):
            db.purchases[params[0]]["payment_status"] = "PAID"
            self.rowcount = 1
            return

        if q.startswith("UPDATE public.payment_intents SET status = 'SETTLED'"):
            db.payment_intents[params[0]]["status"] = "SETTLED"
            db.payment_intents[params[0]]["initiation_state"] = "PAID"
            self.rowcount = 1
            return

        if q.startswith("UPDATE public.saas_billing_webhook_events SET processing_status = 'PROCESSED'"):
            for ev in db.webhook_events.values():
                if ev["id"] == params[0]:
                    ev["processing_status"] = "PROCESSED"
                    self.rowcount = 1
                    return
            return

        if "FROM public.payment_outbox_events WHERE event_type IN" in q:
            for ev in db.outbox_events:
                if ev["delivery_status"] == "PENDING" and ev["status"] == "PENDING":
                    self._rows = [(
                        ev["id"], ev["event_id"], ev["event_type"],
                        ev["aggregate_id"], ev["payload"], ev["attempt_count"],
                    )]
                    return
            return

        if q.startswith("UPDATE public.payment_outbox_events SET status = 'PROCESSING'"):
            att, wid, oid = params
            for ev in db.outbox_events:
                if ev["id"] == oid:
                    ev["status"] = "PROCESSING"
                    ev["attempt_count"] = att
                    ev["locked_by"] = wid
                    ev["locked_at"] = datetime.now(timezone.utc)
                    self.rowcount = 1
                    return
            return

        if q.startswith("UPDATE public.payment_outbox_events SET status = 'DELIVERED'"):
            oid = params[0]
            for ev in db.outbox_events:
                if ev["id"] == oid and ev["status"] == "PROCESSING":
                    ev["status"] = "DELIVERED"
                    ev["delivery_status"] = "DELIVERED"
                    self.rowcount = 1
                    return
            return

        if q.startswith("UPDATE public.payment_outbox_events SET status = 'PENDING', delivery_status = 'PENDING'"):
            if len(params) == 3:
                _delay, err, oid = params
                for ev in db.outbox_events:
                    if ev["id"] == oid:
                        ev["status"] = "PENDING"
                        ev["delivery_status"] = "PENDING"
                        ev["last_error"] = err
                        self.rowcount = 1
                        return
            else:
                for ev in db.outbox_events:
                    if ev["status"] == "PROCESSING":
                        ev["status"] = "PENDING"
                        ev["locked_by"] = None
                        ev["locked_at"] = None
                        self.rowcount += 1
            return

        if "FROM public.saas_billing_purchases p JOIN public.payment_intents pi ON pi.id = p.payment_intent_id JOIN public.tenants t" in q:
            p_id = params[0]
            p = db.purchases.get(p_id)
            if p:
                pi = db.payment_intents[p["payment_intent_id"]]
                t = db.tenants[p["canonical_tenant_id"]]
                self._rows = [(
                    p["canonical_tenant_id"], p["product"], p["payment_status"],
                    p["provider_invoice_id"], p["total_idr"], p["line_items"],
                    pi["status"], t["slug"],
                )]
            return

        if q.startswith("UPDATE public.saas_billing_entitlement_events SET event_status = 'REVOKED'"):
            tid = params[0]
            for e in db.entitlement_events:
                if e["canonical_tenant_id"] == tid and e["sku"] == "SHOP-ADDON-BOT-STATIC-M30" and e["event_status"] == "ACTIVATED":
                    e["event_status"] = "REVOKED"
                    e["valid_until"] = datetime.now(timezone.utc)
                    self.rowcount += 1
            return

        if q.startswith("UPDATE public.shop_subscriptions SET status = 'SUPERSEDED'"):
            tslug = params[0].lower()
            for s in db.shop_subscriptions:
                if s["tenant_slug"].lower() == tslug and s["plan_tier"].upper() == "SHOP-ADDON-BOT-STATIC-M30" and s["status"] == "ACTIVE":
                    s["status"] = "SUPERSEDED"
                    self.rowcount += 1
            return

        if "FROM public.shop_subscriptions WHERE lower(tenant_slug)" in q and "xendit_invoice_id" in q:
            tslug, inv, sku = params
            for s in db.shop_subscriptions:
                if s["tenant_slug"].lower() == tslug.lower() and s.get("xendit_invoice_id") == inv and s["plan_tier"].upper() == sku:
                    self._rows = [(1,)]
                    return
            return

        if q.startswith("INSERT INTO public.shop_subscriptions"):
            tslug, sku, status, p_end, tid, amt, inv, p_start = params
            db.shop_subscriptions.append({
                "id": str(uuid4()), "tenant_slug": tslug, "plan_tier": sku,
                "status": status, "current_period_end": p_end, "tenant_id": tid,
                "amount": amt, "xendit_invoice_id": inv, "current_period_start": p_start,
            })
            self.rowcount = 1
            return

        if q.startswith("UPDATE public.saas_billing_entitlement_events SET event_status = 'ACTIVATED'"):
            p_id = params[0]
            for e in db.entitlement_events:
                if e["purchase_id"] == p_id and e["event_status"] == "REQUESTED":
                    e["event_status"] = "ACTIVATED"
                    self.rowcount += 1
            return

        if "FROM public.shop_subscriptions WHERE lower(tenant_slug) = %s AND status::text = 'ACTIVE'" in q:
            tslug = params[0].lower()
            for s in reversed(db.shop_subscriptions):
                if s["tenant_slug"].lower() == tslug and s["status"] == "ACTIVE":
                    self._rows = [(s["plan_tier"], s["status"], s["current_period_end"])]
                    return
            return

        if "SELECT sku, entitlement_key, valid_from, valid_until FROM public.saas_billing_entitlement_events" in q:
            tid, prod = params
            now = datetime.now(timezone.utc)
            for e in db.entitlement_events:
                if (
                    e["canonical_tenant_id"] == tid
                    and e["product"] == prod
                    and e["event_status"] == "ACTIVATED"
                    and (e["valid_until"] is None or e["valid_until"] > now)
                ):
                    self._rows.append((e["sku"], e["entitlement_key"], e["valid_from"], e["valid_until"]))
            return


class _MockConnection:
    def __init__(self, db: _InMemoryMockDB) -> None:
        self.db = db
        self.closed = False
        self.db.lock.acquire()
        self._snapshot = self.db.snapshot()

    def cursor(self) -> _MockCursor:
        return _MockCursor(self)

    def commit(self) -> None:
        self._snapshot = self.db.snapshot()

    def rollback(self) -> None:
        self.db.restore(self._snapshot)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.db.lock.release()


class TestSaaSBillingSBXMatrix(unittest.IsolatedAsyncioTestCase):
    TENANT_ID = "00000000-0000-0000-0000-00000000000a"

    def setUp(self) -> None:
        clear_in_memory_quote_cache()
        self.db = _InMemoryMockDB()

    def _conn_factory(self):
        return _MockConnection(self.db)

    # SBX-01: Canonical 15-SKU Allowlist v1 & Final Pricing/Entitlements
    def test_sbx_01_canonical_15_sku_allowlist_and_entitlements(self):
        self.assertEqual(len(CANONICAL_SHOP_SKU_ALLOWLIST_V1), 15)
        starter = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-STARTER-M30")
        ads = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-ADS-PERFORMANCE-M30")
        team = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-TEAM-SCALE-M30")
        starter_a12 = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-STARTER-A12")
        ads_a12 = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-ADS-PERFORMANCE-A12")
        team_a12 = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-TEAM-SCALE-A12")
        bot_static = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-BOT-STATIC-M30")
        bot_hybrid = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-BOT-HYBRID-M30")
        reseller = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-RESELLER-50-M30")
        domain = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-DOMAIN-WL-365")

        self.assertEqual((starter.amount_idr, starter.included_addon_skus), (99000, ()))
        self.assertEqual((ads.amount_idr, ads.ai_session_quota), (299000, 300))
        self.assertIn("SHOP-ADDON-DYNAMIC-QRIS-M30", ads.included_addon_skus)
        self.assertEqual((team.amount_idr, team.ai_session_quota), (499000, 600))
        self.assertEqual((starter_a12.amount_idr, starter_a12.validity_months), (990000, 12))
        self.assertEqual((ads_a12.amount_idr, ads_a12.validity_months), (2990000, 12))
        self.assertEqual((team_a12.amount_idr, team_a12.validity_months), (4990000, 12))
        self.assertEqual(
            set(team.included_addon_skus),
            {
                "SHOP-ADDON-DYNAMIC-QRIS-M30",
                "SHOP-ADDON-BOOKING-PRO-M30",
                "SHOP-ADDON-DOMAIN-WL-365",
                "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
            },
        )
        self.assertEqual((bot_static.amount_idr, bot_static.ai_session_quota), (49000, 0))
        self.assertEqual((bot_hybrid.amount_idr, bot_hybrid.ai_session_quota), (99000, 100))
        self.assertEqual((reseller.amount_idr, reseller.max_per_account), (49000, 1))
        self.assertEqual((domain.amount_idr, domain.entitlement_validity_days), (149000, 365))

    # SBX-02: Foreign/Legacy SKU Rejection (D-13)
    def test_sbx_02_foreign_sku_rejection(self):
        for bad_sku in ("TEAM_SCALE", "SHOP_STARTER_GROWTH_BUNDLE", "SHOP-WABA-OFFICIAL", "FOREIGN-SKU-999"):
            with self.assertRaises(CatalogError) as exc:
                get_catalog_entry(SaaSProduct.SHOP, bad_sku)
            self.assertEqual(exc.exception.code, "BILLING_SKU_NOT_FOUND")

    # SBX-03: Free Forever Rp 0 never creates payment intent
    async def test_sbx_03_free_forever_never_creates_payment_intent(self):
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-FREE-FOREVER")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        self.assertEqual(quote.total_idr, 0)
        self.assertFalse(quote.payment_intent_allowed)
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        repo.save_quote(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="free-ref-01",
            idempotency_key="free-idem-0001",
            quote=quote,
        )
        req = _MockRequest({
            "product": "SHOP",
            "quote_id": quote.quote_id,
            "request_reference": "free-ref-01",
            "idempotency_key": "free-pi-idem-0001",
        })
        fake_auth = SimpleNamespace(
            verified_actor_principal="shop-service",
            canonical_tenant_id=self.TENANT_ID,
        )
        with patch("app.routes.saas_billing_routes.verify_internal_saas_billing_request", return_value=fake_auth), patch(
            "app.routes.saas_billing_routes.SaaSBillingRepository", return_value=repo
        ):
            resp = await create_saas_payment_intent(req)
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(json.loads(resp.body)["error"]["code"], "BILLING_FREE_TIER_NO_PAYMENT_INTENT")

    # SBX-04: Extra Reseller +50 max 1/account
    def test_sbx_04_reseller_50_max_one_per_account(self):
        with self.assertRaises(CatalogError) as qty_err:
            quote_catalog_items(
                product=SaaSProduct.SHOP,
                items=[SaaSQuoteLineRequest(sku="SHOP-ADDON-RESELLER-50-M30", quantity=2)],
                tax_policy=TaxPolicy.default_exempt(),
            )
        self.assertEqual(qty_err.exception.code, "BILLING_SKU_MAX_PER_ACCOUNT_EXCEEDED")

        self.db.entitlement_events.append({
            "event_id": "reseller-active-1",
            "canonical_tenant_id": self.TENANT_ID,
            "product": "SHOP",
            "purchase_id": "p-existing",
            "ledger_entry_id": "l-existing",
            "sku": "SHOP-ADDON-RESELLER-50-M30",
            "entitlement_key": "SHOP_ADDON_RESELLER_50",
            "quantity": 1,
            "credit_units": 0,
            "valid_from": datetime.now(timezone.utc) - timedelta(days=1),
            "valid_until": datetime.now(timezone.utc) + timedelta(days=29),
            "event_status": "ACTIVATED",
        })
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-ADDON-RESELLER-50-M30", quantity=1)],
            tax_policy=TaxPolicy.default_exempt(),
        )
        with self.assertRaises(SaaSBillingRepositoryError) as acct_err:
            repo.create_purchase(
                canonical_tenant_id=self.TENANT_ID,
                product=SaaSProduct.SHOP,
                request_reference="reseller-2",
                idempotency_key="reseller-idem-0002",
                quote=quote,
                tax_policy_id=quote.tax_policy_id or "TAX",
                credential_profile_id="prof-1",
            )
        self.assertEqual(acct_err.exception.code, "BILLING_SKU_MAX_PER_ACCOUNT_EXCEEDED")

    # SBX-05: WABA + Broadcast Feature Gate (D-12)
    def test_sbx_05_waba_broadcast_gate_and_no_official_label(self):
        entry = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-WABA-BROADCAST-M30")
        self.assertNotIn("official", entry.display_name.lower())
        with self.assertRaises(CatalogError) as gated:
            quote_catalog_items(
                product=SaaSProduct.SHOP,
                items=[SaaSQuoteLineRequest(sku="SHOP-ADDON-WABA-BROADCAST-M30")],
                tax_policy=TaxPolicy.default_exempt(),
                environ={"META_TEMPLATE_BROADCAST_MODULE": "DISABLED"},
            )
        self.assertEqual(gated.exception.code, "BILLING_FEATURE_NOT_READY")
        ready = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-ADDON-WABA-BROADCAST-M30")],
            tax_policy=TaxPolicy.default_exempt(),
            environ={"META_TEMPLATE_BROADCAST_MODULE": "FEATURE_READY"},
        )
        self.assertEqual(ready.total_idr, 149000)

    # SBX-06: Annual A12 Calendar Months Asia/Jakarta stored in UTC & 10-for-12 pricing
    def test_sbx_06_annual_a12_calendar_months_jakarta_utc(self):
        # 2024-02-29 01:00 WIB = 2024-02-28 18:00 UTC -> +12 months in Jakarta = 2025-02-28 01:00 WIB = 2025-02-27 18:00 UTC
        start_utc = datetime(2024, 2, 28, 18, 0, 0, tzinfo=timezone.utc)
        end_utc = add_calendar_months_jakarta_utc(start_utc, 12)
        self.assertEqual(end_utc, datetime(2025, 2, 27, 18, 0, 0, tzinfo=timezone.utc))

        for sku, expected_total in (
            ("SHOP-TIER-STARTER-A12", 990000),
            ("SHOP-TIER-ADS-PERFORMANCE-A12", 2990000),
            ("SHOP-TIER-TEAM-SCALE-A12", 4990000),
        ):
            quote = quote_catalog_items(
                product=SaaSProduct.SHOP,
                items=[SaaSQuoteLineRequest(sku=sku)],
                tax_policy=TaxPolicy.default_exempt(),
            )
            self.assertEqual(quote.total_idr, expected_total)
            self.assertEqual(quote.lines[0].validity_months, 12)

    # SBX-07: Decimal ROUND_HALF_UP to Rp 1
    def test_sbx_07_decimal_round_half_up(self):
        self.assertEqual(quantize_idr(Decimal("100.5")), 101)
        self.assertEqual(quantize_idr(Decimal("100.49")), 100)
        self.assertEqual(quantize_idr(Decimal("101.5")), 102)

    # SBX-08: Second-precision M30 -> M30 upgrade proration
    def test_sbx_08_second_precision_m30_upgrade_proration(self):
        start = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        end = start + timedelta(days=30)
        now = start + timedelta(days=15, seconds=43200)  # 14.5 days remaining (1252800 / 2592000s)
        res = calculate_shop_upgrade_proration(
            current_sku="SHOP-TIER-STARTER-M30",
            target_sku="SHOP-TIER-ADS-PERFORMANCE-M30",
            current_period_start_utc=start,
            current_period_end_utc=end,
            now_utc=now,
        )
        self.assertEqual(res["upgrade_kind"], "M30_TIER_UPGRADE")
        self.assertEqual(res["remaining_seconds"], 1252800)
        self.assertEqual(res["credit_idr"], 47850)
        self.assertEqual(res["new_tier_prorated_cost_idr"], 144517)
        self.assertEqual(res["payable_idr"], 96667)
        self.assertEqual(res["new_period_end"], end.isoformat())

        with self.assertRaises(CatalogError) as downgrade:
            calculate_shop_upgrade_proration(
                current_sku="SHOP-TIER-TEAM-SCALE-M30",
                target_sku="SHOP-TIER-STARTER-M30",
                current_period_start_utc=start,
                current_period_end_utc=end,
                now_utc=now,
            )
        self.assertEqual(downgrade.exception.code, "BILLING_DOWNGRADE_NOT_SUPPORTED")

    # SBX-09: Cross-cadence transition rejection (UNSUPPORTED_CADENCE_TRANSITION)
    def test_sbx_09_cross_cadence_rejected(self):
        start = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        end = start + timedelta(days=30)
        for cur, tgt in (
            ("SHOP-TIER-STARTER-M30", "SHOP-TIER-ADS-PERFORMANCE-A12"),
            ("SHOP-TIER-STARTER-A12", "SHOP-TIER-ADS-PERFORMANCE-M30"),
        ):
            with self.assertRaises(CatalogError) as exc:
                calculate_shop_upgrade_proration(
                    current_sku=cur,
                    target_sku=tgt,
                    current_period_start_utc=start,
                    current_period_end_utc=end,
                    now_utc=start + timedelta(days=5),
                )
            self.assertEqual(exc.exception.code, "UNSUPPORTED_CADENCE_TRANSITION")

    # SBX-10: Bot Statis -> Bot Hybrid upgrade (new 30d 100 AI + prorata credit + atomic closure)
    def test_sbx_10_bot_static_to_bot_hybrid_upgrade(self):
        start = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        end = start + timedelta(days=30)
        now = start + timedelta(days=15)  # half cycle left -> credit 24500
        res = calculate_shop_upgrade_proration(
            current_sku="SHOP-ADDON-BOT-STATIC-M30",
            target_sku="SHOP-ADDON-BOT-HYBRID-M30",
            current_period_start_utc=start,
            current_period_end_utc=end,
            now_utc=now,
        )
        self.assertEqual(res["upgrade_kind"], "BOT_STATIC_TO_HYBRID")
        self.assertEqual(res["credit_idr"], 24500)
        self.assertEqual(res["payable_idr"], 74500)
        self.assertEqual(res["ai_session_quota"], 100)
        self.assertEqual(res["close_prior_entitlement_sku"], "SHOP-ADDON-BOT-STATIC-M30")
        self.assertEqual(res["new_period_end"], (now + timedelta(days=30)).isoformat())

    # SBX-11: Annual A12 AI quota monthly sub-cycle reset without carry-over
    def test_sbx_11_annual_subcycle_reset_no_carryover(self):
        start = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
        windows = compute_annual_subcycle_windows(start, 12)
        self.assertEqual(len(windows), 12)
        res = evaluate_ai_session_quota(
            cycle_quota=300,
            used_in_current_subcycle=0,
            previous_subcycle_unused=250,
            now_utc=windows[1][1],
        )
        self.assertEqual(res["carry_over_applied"], 0)
        self.assertEqual(res["remaining_sessions"], 299)

    # SBX-12: Hard ban on AI auto-overage + 24-hour rolling window
    def test_sbx_12_ai_auto_overage_ban_and_24h_rolling_window(self):
        now = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)
        within_window = evaluate_ai_session_quota(
            cycle_quota=100,
            used_in_current_subcycle=100,
            active_session_started_at=now - timedelta(hours=23),
            now_utc=now,
        )
        self.assertTrue(within_window["allowed"])
        self.assertFalse(within_window["consumed_new_session"])
        self.assertFalse(within_window["auto_overage_allowed"])

        with self.assertRaises(CatalogError) as exhausted:
            evaluate_ai_session_quota(
                cycle_quota=100,
                used_in_current_subcycle=100,
                active_session_started_at=now - timedelta(hours=25),
                now_utc=now,
            )
        self.assertEqual(exhausted.exception.code, "AI_AUTO_OVERAGE_FORBIDDEN")

    # SBX-13: Immutable Quote -> Purchase -> Payment Intent & UX-QRIS contract (no checkout_url)
    async def test_sbx_13_quote_to_payment_intent_ux_qris_contract(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        fake_auth = SimpleNamespace(
            verified_actor_principal="shop-service",
            canonical_tenant_id=self.TENANT_ID,
        )
        fake_profile = SimpleNamespace(profile_id="saas-sbx-prof", business_id="saas-sbx-biz")

        class FakeProvider:
            profile = fake_profile

            async def create_dynamic_qris(self, *, purchase_reference, amount_idr, description, expires_at=None):
                return {
                    "provider": "XENDIT",
                    "environment": "sandbox",
                    "profile_id": fake_profile.profile_id,
                    "provider_qr_id": "qr-" + purchase_reference,
                    "qr_string": "00020101021226580011ID.XENDIT.WWW.TEST",
                    "expires_at": expires_at or "2026-12-02T15:00:00+00:00",
                    "amount_idr": amount_idr,
                    "status": "PENDING",
                }

        quote_req = _MockRequest({
            "product": "SHOP",
            "items": [{"sku": "SHOP-TIER-ADS-PERFORMANCE-M30"}],
            "request_reference": "sbx13-ref-01",
            "idempotency_key": "sbx13-quote-idem-01",
            "affiliate_id": "aff-01",
            "am_id": "am-01",
        })
        with patch("app.routes.saas_billing_routes.verify_internal_saas_billing_request", return_value=fake_auth), patch(
            "app.routes.saas_billing_routes.SaaSBillingRepository", return_value=repo
        ):
            q_resp = await create_saas_billing_quote(quote_req)
        self.assertEqual(q_resp.status_code, 200)
        q_data = json.loads(q_resp.body)
        self.assertEqual(q_data["amount_idr"], 299000)

        pi_req = _MockRequest({
            "product": "SHOP",
            "quote_id": q_data["quote_id"],
            "request_reference": "sbx13-ref-01",
            "idempotency_key": "sbx13-pi-idem-01",
        })
        with patch("app.routes.saas_billing_routes.verify_internal_saas_billing_request", return_value=fake_auth), patch(
            "app.routes.saas_billing_routes.SaaSBillingRepository", return_value=repo
        ), patch("app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()):
            pi_resp = await create_saas_payment_intent(pi_req)
        self.assertEqual(pi_resp.status_code, 200)
        pi_data = json.loads(pi_resp.body)
        self.assertEqual(set(pi_data.keys()), {
            "purchase_id", "payment_intent_id", "status", "amount_idr",
            "currency", "qr_string", "expires_at", "reused",
        })
        self.assertNotIn("checkout_url", pi_data)
        self.assertEqual(pi_data["status"], "PENDING")
        self.assertEqual(pi_data["amount_idr"], 299000)
        self.assertEqual(pi_data["currency"], "IDR")
        self.assertFalse(pi_data["reused"])

        with patch("app.routes.saas_billing_routes.verify_internal_saas_billing_read_request", return_value=fake_auth), patch(
            "app.routes.saas_billing_routes.SaaSBillingRepository", return_value=repo
        ):
            get_resp = await read_saas_payment_intent(pi_data["payment_intent_id"], _MockRequest())
        self.assertEqual(get_resp.status_code, 200)
        get_data = json.loads(get_resp.body)
        self.assertNotIn("checkout_url", get_data)
        self.assertEqual(get_data["amount_idr"], 299000)
        self.assertEqual(get_data["qr_string"], pi_data["qr_string"])

    # SBX-14: Idempotency (reused=true) & changed payload conflict (409)
    def test_sbx_14_idempotency_reuse_and_conflict(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        q1 = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        q2 = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-ADS-PERFORMANCE-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        first = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="sbx14-ref",
            idempotency_key="sbx14-idem-key-01",
            quote=q1,
            tax_policy_id="TAX",
            credential_profile_id="prof-1",
        )
        second = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="sbx14-ref",
            idempotency_key="sbx14-idem-key-01",
            quote=q1,
            tax_policy_id="TAX",
            credential_profile_id="prof-1",
        )
        self.assertFalse(first["reused"])
        self.assertTrue(second["reused"])
        self.assertEqual(first["id"], second["id"])

        with self.assertRaises(SaaSBillingIdempotencyConflict):
            repo.create_purchase(
                canonical_tenant_id=self.TENANT_ID,
                product=SaaSProduct.SHOP,
                request_reference="sbx14-ref",
                idempotency_key="sbx14-idem-key-01",
                quote=q2,
                tax_policy_id="TAX",
                credential_profile_id="prof-1",
            )

    # SBX-15: Concurrent payment-intent initiation race
    def test_sbx_15_concurrent_idempotency_serialization(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-ADS-PERFORMANCE-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )

        def _worker(_idx: int):
            return repo.create_purchase(
                canonical_tenant_id=self.TENANT_ID,
                product=SaaSProduct.SHOP,
                request_reference="sbx15-concurrent-ref",
                idempotency_key="sbx15-concurrent-idem",
                quote=quote,
                tax_policy_id="TAX",
                credential_profile_id="prof-1",
            )

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(6)))
        self.assertEqual(sum(1 for r in results if not r["reused"]), 1)
        self.assertEqual(sum(1 for r in results if r["reused"]), 5)
        self.assertEqual(len({r["id"] for r in results}), 1)
        self.assertEqual(len(self.db.purchases), 1)

    # SBX-16: qr_string log redaction & non-settlement invariant
    def test_sbx_16_qr_string_redaction_and_non_settlement(self):
        sample_qr = "00020101021226580011ID.XENDIT.WWW01189360052300001234565802ID5910BOONTRACK6304ABCD"
        self.assertNotIn(sample_qr, redact_qr_string(sample_qr))
        self.assertNotIn(sample_qr, mask_pii_string(f"qr={sample_qr}"))
        sanitized = sanitize_pii_recursive({"qr_string": sample_qr, "amount_idr": 299000})
        self.assertEqual(sanitized["qr_string"], "[REDACTED_QR_STRING]")

        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-ADS-PERFORMANCE-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        p = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="sbx16-ref",
            idempotency_key="sbx16-idem-0001",
            quote=quote,
            tax_policy_id="TAX",
            credential_profile_id="prof-1",
        )
        repo.bind_dynamic_qris_result(
            purchase_id=p["id"],
            payment_intent_id=p["payment_intent_id"],
            credential_profile_id="prof-1",
            provider_qr_id="qr-16",
            qr_string=sample_qr,
            expires_at="2026-12-02T15:00:00+00:00",
        )
        self.assertEqual(self.db.purchases[p["id"]]["payment_status"], "ACTIVE")
        self.assertEqual(len(self.db.entitlement_events), 0)

    # SBX-17: Settlement ordering & out-of-order rejection
    async def test_sbx_17_settlement_ordering_and_out_of_order_rejection(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        p = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="sbx17-ref",
            idempotency_key="sbx17-idem-0001",
            quote=quote,
            tax_policy_id="TAX",
            credential_profile_id="prof-1",
        )
        # Inject premature SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED before PAID/SETTLED
        self.db.outbox_events.clear()
        self.db.outbox_events.append({
            "id": str(uuid4()),
            "event_id": "premature-activate",
            "aggregate_id": p["id"],
            "event_type": "SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED",
            "payload": {"purchase_id": p["id"]},
            "status": "PENDING",
            "delivery_status": "PENDING",
            "attempt_count": 0,
        })
        consumer = SaaSOutboxConsumer(connection_factory=self._conn_factory)
        res = await consumer.process_one()
        self.assertFalse(res["processed"])
        self.assertEqual(res["reason"], "BILLING_ACTIVATION_REQUIRES_SETTLED_PAYMENT")

    # SBX-18: Full Settlement -> Ledger -> Outbox -> SaaSOutboxConsumer -> shop_subscriptions + ACTIVATED
    async def test_sbx_18_settlement_to_outbox_to_shop_subscriptions_and_activated(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-TEAM-SCALE-M30")],
            tax_policy=TaxPolicy.default_exempt(),
            affiliate_id="aff-18",
            am_id="am-18",
        )
        p = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference="sbx18-ref",
            idempotency_key="sbx18-idem-0001",
            quote=quote,
            tax_policy_id="TAX",
            credential_profile_id="prof-18",
        )
        repo.bind_dynamic_qris_result(
            purchase_id=p["id"],
            payment_intent_id=p["payment_intent_id"],
            credential_profile_id="prof-18",
            provider_qr_id="qr-18",
            qr_string="00020101021226580011ID.XENDIT.WWW18",
            expires_at="2026-12-03T00:00:00+00:00",
        )
        # Mark initial intent creation outbox delivered
        self.db.outbox_events[0]["status"] = "DELIVERED"
        self.db.outbox_events[0]["delivery_status"] = "DELIVERED"

        settlement = SaaSBillingSettlementRepository(connection_factory=self._conn_factory)
        settled = settlement.settle_xendit_paid_event(
            {
                "id": "qr-18",
                "external_id": p["id"],
                "business_id": "biz-18",
                "status": "PAID",
                "amount": 499000,
                "currency": "IDR",
            },
            credential_profile_id="prof-18",
            business_id="biz-18",
            l2_key_id="wh-key-v1",
            l2_signature_verified=True,
        )
        self.assertEqual(settled["payment_status"], "PAID")
        self.assertEqual(settled["ledger_entries"], 1)
        self.assertEqual(settled["entitlement_events"], 1)

        tick = await run_saas_outbox_worker_tick(connection_factory=self._conn_factory)
        self.assertEqual(tick["processed_count"], 1)
        self.assertEqual(tick["results"][0]["event_status"], "ACTIVATED")
        self.assertEqual(tick["results"][0]["projected_subscriptions"], 1)
        self.assertEqual(len(self.db.shop_subscriptions), 1)
        self.assertEqual(self.db.shop_subscriptions[0]["plan_tier"], "SHOP-TIER-TEAM-SCALE-M30")
        self.assertEqual(self.db.entitlement_events[0]["event_status"], "ACTIVATED")

        # Duplicate consumer tick creates 0 extra rows
        tick2 = await run_saas_outbox_worker_tick(connection_factory=self._conn_factory)
        self.assertEqual(tick2["processed_count"], 0)
        self.assertEqual(len(self.db.shop_subscriptions), 1)

    # SBX-19: Zero mixing with Studio public.tenant_entitlements
    async def test_sbx_19_zero_mixing_with_studio_tenant_entitlements(self):
        await self.test_sbx_18_settlement_to_outbox_to_shop_subscriptions_and_activated()
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        effective = repo.get_effective_tenant_entitlements(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
        )
        self.assertFalse(self.db.tenant_entitlements_touched)
        self.assertIn("SHOP_TIER_TEAM_SCALE", effective["active_entitlement_keys"])
        self.assertEqual(len(effective["activated_entitlements"]), 1)

    # SBX-20: Affiliate & AM commission calculation (D-09) on net catalog price
    def test_sbx_20_commission_calculation_models(self):
        am_direct = calculate_saas_commission(
            sku="SHOP-TIER-ADS-PERFORMANCE-M30",
            net_catalog_amount_idr=299000,
            affiliate_id=None,
            am_id="am-1",
        )
        self.assertEqual((am_direct.affiliate_amount_idr, am_direct.am_amount_idr, am_direct.platform_net_idr), (0, 89700, 209300))

        aff_am = calculate_saas_commission(
            sku="SHOP-TIER-ADS-PERFORMANCE-M30",
            net_catalog_amount_idr=299000,
            affiliate_id="aff-1",
            am_id="am-1",
        )
        self.assertEqual((aff_am.affiliate_amount_idr, aff_am.am_amount_idr, aff_am.platform_net_idr), (74750, 14950, 209300))

        aff_ind = calculate_saas_commission(
            sku="SHOP-TIER-STARTER-M30",
            net_catalog_amount_idr=99000,
            affiliate_id="aff-2",
            am_id=None,
        )
        self.assertEqual((aff_ind.affiliate_amount_idr, aff_ind.am_amount_idr, aff_ind.platform_net_idr), (24750, 0, 74250))

        a12_aff_am = calculate_saas_commission(
            sku="SHOP-TIER-TEAM-SCALE-A12",
            net_catalog_amount_idr=4990000,
            affiliate_id="aff-1",
            am_id="am-1",
        )
        self.assertEqual(
            (a12_aff_am.affiliate_amount_idr, a12_aff_am.am_amount_idr, a12_aff_am.platform_net_idr),
            (1247500, 249500, 3493000),
        )
        self.assertEqual(a12_aff_am.holding_period_days, 14)
        self.assertTrue(a12_aff_am.final_am_attribution_lock)
        self.assertFalse(a12_aff_am.payout_eligible)

        addon = calculate_saas_commission(
            sku="SHOP-ADDON-DYNAMIC-QRIS-M30",
            net_catalog_amount_idr=39000,
            affiliate_id="aff-1",
            am_id="am-1",
        )
        self.assertEqual((addon.affiliate_amount_idr, addon.am_amount_idr, addon.platform_net_idr), (0, 0, 39000))

        tpl = calculate_saas_commission(
            sku="SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
            net_catalog_amount_idr=149000,
            affiliate_id="aff-1",
            am_id="am-1",
        )
        self.assertEqual((tpl.affiliate_amount_idr, tpl.am_amount_idr), (0, 0))

    # SBX-21: Commission PENDING_HOLD (14d), attribution lock & fail-closed payout lock
    def test_sbx_21_commission_pending_hold_and_fail_closed_payout(self):
        snap = calculate_saas_commission(
            sku="SHOP-TIER-TEAM-SCALE-M30",
            net_catalog_amount_idr=499000,
            affiliate_id="aff-1",
            am_id="am-1",
        )
        self.assertEqual(snap.hold_status, "PENDING_HOLD")
        self.assertFalse(snap.payout_eligible)
        self.assertEqual(snap.holding_period_days, 14)
        self.assertTrue(snap.final_am_attribution_locked)
        self.assertTrue(snap.final_am_attribution_lock)
        self.assertEqual(snap.payout_blocked_reason, PAYOUT_BLOCKED_REASON)
        self.assertEqual(PAYOUT_BLOCKED_REASON, "STAGE_3_BILLING_HOLD_AND_GATE_DE_NOT_AUTHORIZED")
        with self.assertRaises(SaaSCommissionPayoutLockedError):
            assert_commission_payout_eligible(snap)

        settled_at = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        before_14d = evaluate_commission_hold_status(
            settled_at=settled_at,
            now_utc=settled_at + timedelta(days=13, hours=23),
        )
        self.assertEqual(before_14d["hold_status"], "PENDING_HOLD")
        self.assertFalse(before_14d["payout_eligible"])

        after_14d = evaluate_commission_hold_status(
            settled_at=settled_at,
            now_utc=settled_at + timedelta(days=14),
        )
        self.assertEqual(after_14d["hold_status"], "HOLD_CLEARED")
        self.assertFalse(after_14d["payout_eligible"])
        self.assertEqual(after_14d["payout_blocked_reason"], PAYOUT_BLOCKED_REASON)
        with self.assertRaises(SaaSCommissionPayoutLockedError):
            assert_commission_payout_eligible(after_14d)

        reversed_hold = evaluate_commission_hold_status(
            settled_at=settled_at,
            now_utc=settled_at + timedelta(days=14),
            refunded_or_chargeback=True,
        )
        self.assertEqual(reversed_hold["hold_status"], "REVERSED")
        self.assertFalse(reversed_hold["payout_eligible"])

    # SBX-22: Two-layer webhook validation (D-10)
    async def test_sbx_22_two_layer_webhook_isolation(self):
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
        keyring_json = json.dumps({"k1": {"public_key_hex": pub_hex, "status": "ACTIVE"}})
        payload = {"id": "inv-22", "external_id": "p-22", "business_id": "biz-22", "status": "PAID", "amount": 99000, "currency": "IDR"}
        raw_body = json.dumps(payload).encode("utf-8")
        ts = str(int(time.time()))
        sig = sign_saas_webhook_ed25519(raw_body=raw_body, key_id="k1", timestamp=ts, private_key_hex=priv_hex)

        class FakeProvider:
            profile = SimpleNamespace(profile_id="prof-22", business_id="biz-22")

            def verify_callback_token(self, token):
                return token == "good-l1-token"

        # L1 pass, L2 fail -> 403
        with patch.dict("os.environ", {"SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON": keyring_json}), patch(
            "app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()
        ), patch("app.routes.saas_billing_routes.SaaSBillingSettlementRepository") as settle:
            r1 = await receive_saas_xendit_webhook(_MockRequest(payload, {
                "x-callback-token": "good-l1-token",
                "x-webhook-key-id": "k1",
                "x-webhook-timestamp": ts,
                "x-webhook-signature": "00" * 64,
            }, raw_body))
        self.assertEqual(r1.status_code, 403)
        settle.assert_not_called()

        # L2 pass, L1 fail -> 403
        with patch.dict("os.environ", {"SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON": keyring_json}), patch(
            "app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()
        ), patch("app.routes.saas_billing_routes.SaaSBillingSettlementRepository") as settle:
            r2 = await receive_saas_xendit_webhook(_MockRequest(payload, {
                "x-callback-token": "bad-l1-token",
                "x-webhook-key-id": "k1",
                "x-webhook-timestamp": ts,
                "x-webhook-signature": sig,
            }, raw_body))
        self.assertEqual(r2.status_code, 403)
        settle.assert_not_called()

    # SBX-23: Ed25519 key rotation (ACTIVE, VERIFY_ONLY, REVOKED)
    async def test_sbx_23_ed25519_key_rotation(self):
        k_active = Ed25519PrivateKey.generate()
        k_verify = Ed25519PrivateKey.generate()
        k_revoked = Ed25519PrivateKey.generate()

        def _hex(k):
            return (
                k.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()).hex(),
                k.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex(),
            )

        a_priv, a_pub = _hex(k_active)
        v_priv, v_pub = _hex(k_verify)
        r_priv, r_pub = _hex(k_revoked)
        keyring_json = json.dumps({
            "key-active": {"public_key_hex": a_pub, "status": "ACTIVE"},
            "key-verify": {"public_key_hex": v_pub, "status": "VERIFY_ONLY"},
            "key-revoked": {"public_key_hex": r_pub, "status": "REVOKED"},
        })
        payload = {"id": "inv-23", "external_id": "p-23", "business_id": "biz-23", "status": "PAID", "amount": 99000, "currency": "IDR"}
        raw_body = json.dumps(payload).encode("utf-8")
        ts = str(int(time.time()))

        class FakeProvider:
            profile = SimpleNamespace(profile_id="prof-23", business_id="biz-23")

            def verify_callback_token(self, token):
                return token == "l1-tok"

        class FakeSettle:
            def settle_xendit_paid_event(self, *args, **kwargs):
                return {"payment_status": "PAID", "l2_key_id": kwargs.get("l2_key_id")}

        for key_id, priv_hex, expected_status in (
            ("key-active", a_priv, 200),
            ("key-verify", v_priv, 200),
            ("key-revoked", r_priv, 403),
        ):
            sig = sign_saas_webhook_ed25519(raw_body=raw_body, key_id=key_id, timestamp=ts, private_key_hex=priv_hex)
            with patch.dict("os.environ", {"SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON": keyring_json}), patch(
                "app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()
            ), patch("app.routes.saas_billing_routes.SaaSBillingSettlementRepository", return_value=FakeSettle()):
                resp = await receive_saas_xendit_webhook(_MockRequest(payload, {
                    "x-callback-token": "l1-tok",
                    "x-webhook-key-id": key_id,
                    "x-webhook-timestamp": ts,
                    "x-webhook-signature": sig,
                }, raw_body))
            self.assertEqual(resp.status_code, expected_status)

    # SBX-24: Webhook 5-minute replay window & duplicate replay protection
    def test_sbx_24_webhook_5_min_replay_window(self):
        from app.services.saas_billing_webhook_security import (
            Ed25519WebhookPublicKeyring,
            SaaSWebhookSecurityError,
            verify_webhook_layer2_ed25519,
        )

        priv = Ed25519PrivateKey.generate()
        priv_hex = priv.private_bytes(
            serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()
        ).hex()
        pub_hex = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw).hex()
        keyring = Ed25519WebhookPublicKeyring.from_json(
            json.dumps({"k24": {"public_key_hex": pub_hex, "status": "ACTIVE"}})
        )
        cache = WebhookReplayWindowCache()
        raw_body = b'{"id":"inv-24","status":"PAID"}'
        now_ts = 1800000000

        # Expired (> 300s) fails 403
        old_ts = str(now_ts - 301)
        old_sig = sign_saas_webhook_ed25519(raw_body=raw_body, key_id="k24", timestamp=old_ts, private_key_hex=priv_hex)
        with self.assertRaises(SaaSWebhookSecurityError) as old_exc:
            verify_webhook_layer2_ed25519(
                raw_body=raw_body,
                headers={"x-webhook-key-id": "k24", "x-webhook-timestamp": old_ts, "x-webhook-signature": old_sig},
                keyring=keyring,
                replay_cache=cache,
                now_ts=now_ts,
            )
        self.assertEqual(old_exc.exception.code, "BILLING_WEBHOOK_L2_REPLAY_WINDOW_EXPIRED")

        # Valid inside 300s passes once, then immediate duplicate replay fails 403
        good_ts = str(now_ts - 120)
        good_sig = sign_saas_webhook_ed25519(raw_body=raw_body, key_id="k24", timestamp=good_ts, private_key_hex=priv_hex)
        headers = {"x-webhook-key-id": "k24", "x-webhook-timestamp": good_ts, "x-webhook-signature": good_sig}
        res = verify_webhook_layer2_ed25519(raw_body=raw_body, headers=headers, keyring=keyring, replay_cache=cache, now_ts=now_ts)
        self.assertTrue(res["verified"])
        with self.assertRaises(SaaSWebhookSecurityError) as replay_exc:
            verify_webhook_layer2_ed25519(raw_body=raw_body, headers=headers, keyring=keyring, replay_cache=cache, now_ts=now_ts)
        self.assertEqual(replay_exc.exception.code, "BILLING_WEBHOOK_L2_REPLAY_DETECTED")

    # SBX-25: Redacted 403 Diagnostic Bundle (D-11)
    async def test_sbx_25_redacted_403_diagnostic_bundle(self):
        payload = {"id": "inv-403", "status": "PAID", "amount": 99000}
        raw_body = json.dumps(payload).encode("utf-8")

        class FakeProvider:
            profile = SimpleNamespace(profile_id="prof-25", business_id="biz-25")

            def verify_callback_token(self, token):
                return False

        with patch.dict("os.environ", {"GITHUB_SHA": "deadbeef12345678"}), patch(
            "app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()
        ), self.assertLogs("SAAS_BILLING_WEBHOOK_SECURITY", level=logging.WARNING) as logs:
            resp = await receive_saas_xendit_webhook(_MockRequest(payload, {
                "x-callback-token": "super-secret-callback-token",
                "x-webhook-signature": "secret-sig-value",
                "x-webhook-key-id": "wh-key-v1",
            }, raw_body))
        self.assertEqual(resp.status_code, 403)
        joined = "\n".join(logs.output)
        expected_sha = hashlib.sha256(raw_body).hexdigest()
        self.assertIn(expected_sha, joined)
        self.assertIn("inv-403:PAID", joined)
        self.assertIn("deadbeef12345678", joined)
        self.assertIn("[REDACTED]", joined)
        self.assertNotIn("super-secret-callback-token", joined)
        self.assertNotIn("secret-sig-value", joined)

    # SBX-26: Transaction rollback behavior on failure
    def test_sbx_26_atomic_rollback_on_failure(self):
        repo = SaaSBillingRepository(connection_factory=self._conn_factory)
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
            tax_policy=TaxPolicy.default_exempt(),
        )
        self.db.fail_on_outbox_insert = True
        with self.assertRaises(SaaSBillingRepositoryError):
            repo.create_purchase(
                canonical_tenant_id=self.TENANT_ID,
                product=SaaSProduct.SHOP,
                request_reference="sbx26-ref",
                idempotency_key="sbx26-idem-0001",
                quote=quote,
                tax_policy_id="TAX",
                credential_profile_id="prof-26",
            )
        self.assertEqual(len(self.db.payment_intents), 0)
        self.assertEqual(len(self.db.purchases), 0)
        self.assertEqual(len(self.db.outbox_events), 0)

    # SBX-27: Review-only Migration 039 artifact check + legacy tenant non-mutation
    def test_sbx_27_review_only_migration_039_and_legacy_tenants_intact(self):
        root = Path(__file__).resolve().parents[1]
        up_sql = (root / "migrations" / "039_saas_billing_qris_quotes_commission_review_only.sql").read_text(encoding="utf-8")
        down_sql = (root / "migrations" / "039_saas_billing_qris_quotes_commission_review_only_rollback.sql").read_text(encoding="utf-8")

        self.assertIn("REVIEW-ONLY ARTIFACT", up_sql)
        self.assertIn("saas_billing_quotes", up_sql)
        self.assertIn("saas_billing_commissions", up_sql)
        self.assertIn("qr_string", up_sql)
        self.assertIn("FORCE ROW LEVEL SECURITY", up_sql)
        self.assertNotIn("CREATE OR REPLACE FUNCTION public.process_payment_match", up_sql)
        self.assertNotIn("ALTER TABLE public.tenant_entitlements", up_sql)
        self.assertIn("DROP TABLE IF EXISTS public.saas_billing_commissions", down_sql)
        self.assertIn("DROP TABLE IF EXISTS public.saas_billing_quotes", down_sql)

        for legacy in ("shabu-ajhi", "littlebitefeeding", "buzzerukm"):
            self.assertNotIn(legacy, up_sql)
            self.assertNotIn(legacy, down_sql)

    # SBX-28: shop_subscriptions staging schema alignment (current_period_ends_at / expires_at) & fail-closed
    async def test_sbx_28_shop_subscriptions_period_columns_and_fail_closed(self):
        class _StagingColsCursor:
            def __init__(self, state: dict) -> None:
                self._state = state
                self._rows: list[tuple] = []
                self.rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

            def execute(self, sql: str, params: tuple = ()) -> None:
                q = " ".join(sql.split())
                self._rows = []
                self.rowcount = 0
                if "tenant_entitlements" in q.lower():
                    self._state["studio_touched"] = True
                if q.startswith("SELECT to_regclass"):
                    self._rows = [(params[0],)]
                    return
                if "FROM information_schema.columns" in q:
                    self._rows = [
                        ("id",), ("tenant_id",), ("tenant_slug",), ("plan_tier",),
                        ("amount",), ("status",), ("xendit_invoice_id",),
                        ("current_period_start",), ("current_period_end",),
                        ("current_period_ends_at",), ("expires_at",),
                    ]
                    return
                if q.startswith("UPDATE public.saas_billing_entitlement_events SET event_status = 'REVOKED'"):
                    self._state["revoked_calls"] += 1
                    return
                if q.startswith("UPDATE public.shop_subscriptions SET status = 'SUPERSEDED'"):
                    self._state["superseded_calls"] += 1
                    return
                if "FROM public.shop_subscriptions WHERE lower(tenant_slug)" in q and "xendit_invoice_id" in q:
                    tslug, inv, sku = params
                    for row in self._state["rows"]:
                        if (
                            row["tenant_slug"].lower() == tslug.lower()
                            and row["xendit_invoice_id"] == inv
                            and row["plan_tier"].upper() == sku
                        ):
                            self._rows = [(1,)]
                            return
                    return
                if q.startswith("INSERT INTO public.shop_subscriptions"):
                    if self._state.get("fail_insert"):
                        raise RuntimeError("SIMULATED_CONSTRAINT_VIOLATION")
                    col_part = q.split("(", 1)[1].split(")", 1)[0]
                    cols = [c.strip() for c in col_part.split(",")]
                    record = dict(zip(cols, params))
                    for required in ("current_period_end", "current_period_ends_at", "expires_at"):
                        if record.get(required) is None:
                            raise RuntimeError(f"NOT_NULL_VIOLATION:{required}")
                    self._state["rows"].append(record)
                    self.rowcount = 1
                    return

        class _StagingConn:
            def __init__(self, state: dict) -> None:
                self._state = state
                self.closed = False
                self.committed = False
                self.rolled_back = False

            def cursor(self):
                return _StagingColsCursor(self._state)

            def commit(self):
                self.committed = True

            def rollback(self):
                self.rolled_back = True

            def close(self):
                self.closed = True

        state = {"rows": [], "studio_touched": False, "revoked_calls": 0, "superseded_calls": 0, "fail_insert": False}
        consumer = SaaSOutboxConsumer(connection_factory=lambda: _StagingConn(state))
        now_utc = datetime(2026, 12, 3, 4, 0, 0, tzinfo=timezone.utc)

        # 1. Valid SHOP period fills current_period_end, current_period_ends_at, expires_at identically
        conn1 = _StagingConn(state)
        with conn1.cursor() as cur:
            projected = consumer._project_shop_subscription(
                cur,
                tenant_id=self.TENANT_ID,
                tenant_slug="tenant_alpha",
                purchase_id="p-sbx28-1",
                provider_invoice_id="inv-sbx28-1",
                total_idr=99000,
                line_items=[{"sku": "SHOP-TIER-STARTER-M30", "entitlement_validity_days": 30, "line_amount_idr": 99000}],
                now_utc=now_utc,
            )
        self.assertEqual(projected, 1)
        self.assertEqual(len(state["rows"]), 1)
        rec = state["rows"][0]
        expected_end = now_utc + timedelta(days=30)
        self.assertEqual(rec["current_period_end"], expected_end)
        self.assertEqual(rec["current_period_ends_at"], expected_end)
        self.assertEqual(rec["expires_at"], expected_end)

        # 2. Duplicate event is idempotent (0 extra rows)
        with conn1.cursor() as cur:
            projected_dup = consumer._project_shop_subscription(
                cur,
                tenant_id=self.TENANT_ID,
                tenant_slug="tenant_alpha",
                purchase_id="p-sbx28-1",
                provider_invoice_id="inv-sbx28-1",
                total_idr=99000,
                line_items=[{"sku": "SHOP-TIER-STARTER-M30", "entitlement_validity_days": 30, "line_amount_idr": 99000}],
                now_utc=now_utc,
            )
        self.assertEqual(projected_dup, 0)
        self.assertEqual(len(state["rows"]), 1)

        # 3. SKU without validity period (period_end=None) fails closed before INSERT with 0 rows
        with conn1.cursor() as cur:
            with self.assertRaisesRegex(ValueError, "BILLING_SUBSCRIPTION_PERIOD_END_REQUIRED"):
                consumer._project_shop_subscription(
                    cur,
                    tenant_id=self.TENANT_ID,
                    tenant_slug="tenant_alpha",
                    purchase_id="p-sbx28-lt",
                    provider_invoice_id="inv-sbx28-lt",
                    total_idr=149000,
                    line_items=[{"sku": "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT", "line_amount_idr": 149000}],
                    now_utc=now_utc,
                )
        self.assertEqual(len(state["rows"]), 1)

        # 4. INSERT failure propagates so managed_elevated_transaction rolls back atomically
        state["fail_insert"] = True
        with conn1.cursor() as cur:
            with self.assertRaisesRegex(RuntimeError, "SIMULATED_CONSTRAINT_VIOLATION"):
                consumer._project_shop_subscription(
                    cur,
                    tenant_id=self.TENANT_ID,
                    tenant_slug="tenant_alpha",
                    purchase_id="p-sbx28-err",
                    provider_invoice_id="inv-sbx28-err",
                    total_idr=99000,
                    line_items=[{"sku": "SHOP-ADDON-BOT-HYBRID-M30", "entitlement_validity_days": 30, "line_amount_idr": 99000}],
                    now_utc=now_utc,
                )
        self.assertEqual(len(state["rows"]), 1)
        self.assertFalse(state["studio_touched"])


if __name__ == "__main__":
    unittest.main()
