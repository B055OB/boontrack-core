"""Idempotent & Reconcilable Core SaaS Billing Outbox Consumer.

Only handles SAAS_* outbox events. The generic Inbox projection dispatcher excludes
these events so SaaS state cannot leak into the merchant order projection or Studio
public.tenant_entitlements credit tables.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
from typing import Any, Callable
from uuid import uuid4

from app.core.database import get_worker_elevated_db_connection, managed_elevated_transaction
from app.services.saas_billing_catalog import add_calendar_months_jakarta_utc
from app.services.saas_billing_xendit import SaaSXenditProvider, redact_qr_string

logger = logging.getLogger("SAAS_OUTBOX_CONSUMER")


class SaaSOutboxConsumer:
    def __init__(
        self,
        connection_factory: Callable[[], Any] | None = None,
        provider_factory: Callable[[], Any] | None = None,
        worker_id: str | None = None,
    ) -> None:
        self._connection_factory = connection_factory or get_worker_elevated_db_connection
        self._provider_factory = provider_factory or SaaSXenditProvider
        self._worker_id = worker_id or f"saas-outbox-{uuid4().hex[:12]}"

    def _tx(self):
        return managed_elevated_transaction("saas_billing_outbox_consumer", self._connection_factory)

    @staticmethod
    def _table_exists(cur: Any, qualified_name: str) -> bool:
        cur.execute("SELECT to_regclass(%s);", (qualified_name,))
        row = cur.fetchone()
        return bool(row and row[0])

    @staticmethod
    def _table_columns(cur: Any, table_name: str) -> set[str]:
        cur.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s;
            """,
            (table_name,),
        )
        return {str(row[0]) for row in cur.fetchall()}

    def reconcile_stalled_activations(self, stale_seconds: int = 300) -> int:
        """Reset expired PROCESSING leases back to PENDING for safe idempotent replay."""
        with self._tx() as conn:
            if conn is None or getattr(conn, "closed", False):
                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'PENDING',
                        locked_by = NULL,
                        locked_at = NULL,
                        next_retry_at = NOW(),
                        updated_at = NOW()
                    WHERE event_type IN (
                        'SAAS_PAYMENT_INTENT_CREATE_REQUESTED',
                        'SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED'
                    )
                      AND delivery_status = 'PENDING'
                      AND status = 'PROCESSING'
                      AND locked_at < NOW() - (%s * INTERVAL '1 second');
                    """,
                    (int(stale_seconds),),
                )
                return cur.rowcount

    def _claim_one(self) -> dict[str, Any] | None:
        with self._tx() as conn:
            if conn is None or getattr(conn, "closed", False):
                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, event_id, event_type, aggregate_id, payload, attempt_count
                    FROM public.payment_outbox_events
                    WHERE event_type IN (
                        'SAAS_PAYMENT_INTENT_CREATE_REQUESTED',
                        'SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED'
                    )
                      AND delivery_status = 'PENDING'
                      AND next_retry_at <= NOW()
                      AND (
                          status = 'PENDING'
                          OR (status = 'PROCESSING' AND locked_at < NOW() - INTERVAL '5 minutes')
                      )
                    ORDER BY next_retry_at, created_at
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED;
                    """
                )
                row = cur.fetchone()
                if not row:
                    return None
                event = {
                    "id": str(row[0]),
                    "event_id": str(row[1]),
                    "event_type": str(row[2]),
                    "aggregate_id": str(row[3] or ""),
                    "payload": row[4] if isinstance(row[4], dict) else json.loads(row[4] or "{}"),
                    "attempt_count": int(row[5] or 0) + 1,
                }
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'PROCESSING', attempt_count = %s,
                        locked_by = %s, locked_at = NOW(), updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (event["attempt_count"], self._worker_id, event["id"]),
                )
            return event

    def _complete_event(self, event_id: str) -> None:
        with self._tx() as conn:
            if conn is None or getattr(conn, "closed", False):
                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'DELIVERED', delivery_status = 'DELIVERED',
                        delivered_at = NOW(), locked_by = NULL, locked_at = NULL,
                        last_error = NULL, updated_at = NOW()
                    WHERE id = %s AND status = 'PROCESSING';
                    """,
                    (event_id,),
                )
                if cur.rowcount != 1:
                    raise RuntimeError("BILLING_OUTBOX_LEASE_LOST")

    def _reschedule(self, event: dict[str, Any], error_code: str) -> None:
        with self._tx() as conn:
            if conn is None or getattr(conn, "closed", False):
                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
            with conn.cursor() as cur:
                delay_seconds = min(300, 2 ** min(event["attempt_count"], 8))
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'PENDING', delivery_status = 'PENDING',
                        next_retry_at = NOW() + (%s * INTERVAL '1 second'),
                        locked_by = NULL, locked_at = NULL,
                        last_error = %s, updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (delay_seconds, error_code[:300], event["id"]),
                )
                if event["event_type"] == "SAAS_PAYMENT_INTENT_CREATE_REQUESTED":
                    purchase_id = str(event["payload"].get("purchase_id") or event["aggregate_id"])
                    cur.execute(
                        """
                        UPDATE public.saas_billing_purchases
                        SET payment_status = 'PROVIDER_UNKNOWN', updated_at = NOW()
                        WHERE id = %s AND payment_status IN ('INITIATING', 'ACTIVE');
                        """,
                        (purchase_id,),
                    )
                    cur.execute(
                        """
                        UPDATE public.payment_intents pi
                        SET initiation_state = 'PROVIDER_UNKNOWN', updated_at = NOW()
                        FROM public.saas_billing_purchases p
                        WHERE p.id = %s AND pi.id = p.payment_intent_id;
                        """,
                        (purchase_id,),
                    )

    def _project_shop_subscription(
        self,
        cur: Any,
        *,
        tenant_id: str,
        tenant_slug: str,
        purchase_id: str,
        provider_invoice_id: str | None,
        total_idr: int,
        line_items: list[dict[str, Any]],
        now_utc: datetime,
    ) -> int:
        """Idempotently project activated SHOP entitlements onto public.shop_subscriptions.

        Never writes to public.tenant_entitlements (Studio credit model).
        """
        if not self._table_exists(cur, "public.shop_subscriptions"):
            return 0
        cols = self._table_columns(cur, "shop_subscriptions")
        invoice_ref = str(provider_invoice_id or purchase_id)
        projected = 0

        effective_now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
        for item in line_items:
            sku = str(item.get("sku") or "").strip().upper()
            if not sku or sku == "SHOP-TIER-FREE-FOREVER":
                continue

            validity_months = item.get("validity_months")
            validity_days = (
                item.get("entitlement_validity_days")
                if item.get("entitlement_validity_days") is not None
                else item.get("validity_days")
            )
            if validity_months is not None:
                if isinstance(validity_months, bool) or int(validity_months) <= 0:
                    raise ValueError("BILLING_SUBSCRIPTION_VALIDITY_INVALID")
                period_end: datetime | None = add_calendar_months_jakarta_utc(effective_now, int(validity_months))
            elif validity_days is not None:
                if isinstance(validity_days, bool) or int(validity_days) <= 0:
                    raise ValueError("BILLING_SUBSCRIPTION_VALIDITY_INVALID")
                period_end = effective_now + timedelta(days=int(validity_days))
            else:
                period_end = None

            if period_end is None:
                raise ValueError(f"BILLING_SUBSCRIPTION_PERIOD_END_REQUIRED:{sku}")

            # Atomic closure of prior Bot Statis entitlement when activating Bot Hybrid
            if sku == "SHOP-ADDON-BOT-HYBRID-M30":
                cur.execute(
                    """
                    UPDATE public.saas_billing_entitlement_events
                    SET event_status = 'REVOKED',
                        valid_until = NOW(),
                        updated_at = NOW()
                    WHERE canonical_tenant_id = %s
                      AND product = 'SHOP'
                      AND sku = 'SHOP-ADDON-BOT-STATIC-M30'
                      AND event_status = 'ACTIVATED';
                    """,
                    (tenant_id,),
                )
                if "status" in cols and "plan_tier" in cols and "tenant_slug" in cols:
                    cur.execute(
                        """
                        UPDATE public.shop_subscriptions
                        SET status = 'SUPERSEDED'
                        WHERE lower(tenant_slug) = lower(%s)
                          AND upper(plan_tier) = 'SHOP-ADDON-BOT-STATIC-M30'
                          AND status = 'ACTIVE';
                        """,
                        (tenant_slug,),
                    )

            # Idempotency check so duplicate consumer runs never duplicate subscription cycles
            if "xendit_invoice_id" in cols:
                cur.execute(
                    """
                    SELECT 1 FROM public.shop_subscriptions
                    WHERE lower(tenant_slug) = lower(%s)
                      AND xendit_invoice_id = %s
                      AND upper(plan_tier) = %s
                    LIMIT 1;
                    """,
                    (tenant_slug, invoice_ref, sku),
                )
                if cur.fetchone():
                    continue
            else:
                cur.execute(
                    """
                    SELECT 1 FROM public.shop_subscriptions
                    WHERE lower(tenant_slug) = lower(%s)
                      AND upper(plan_tier) = %s
                      AND status = 'ACTIVE'
                    LIMIT 1;
                    """,
                    (tenant_slug, sku),
                )
                if cur.fetchone():
                    continue

            insert_cols = ["tenant_slug", "plan_tier", "status", "current_period_end"]
            insert_vals: list[Any] = [tenant_slug, sku, "ACTIVE", period_end]
            if "tenant_id" in cols:
                insert_cols.append("tenant_id")
                insert_vals.append(tenant_id)
            if "amount" in cols:
                insert_cols.append("amount")
                insert_vals.append(int(item.get("line_amount_idr") or total_idr))
            if "xendit_invoice_id" in cols:
                insert_cols.append("xendit_invoice_id")
                insert_vals.append(invoice_ref)
            if "current_period_start" in cols:
                insert_cols.append("current_period_start")
                insert_vals.append(effective_now)
            if "current_period_ends_at" in cols:
                insert_cols.append("current_period_ends_at")
                insert_vals.append(period_end)
            if "expires_at" in cols:
                insert_cols.append("expires_at")
                insert_vals.append(period_end)

            placeholders = ", ".join(["%s"] * len(insert_cols))
            col_sql = ", ".join(insert_cols)
            cur.execute(
                f"INSERT INTO public.shop_subscriptions ({col_sql}) VALUES ({placeholders});",
                tuple(insert_vals),
            )
            projected += 1

        return projected

    async def process_one(self) -> dict[str, Any]:
        event = self._claim_one()
        if event is None:
            return {"processed": False, "reason": "NO_PENDING_SAAS_EVENTS"}

        try:
            event_type = event["event_type"]
            payload = event["payload"]
            purchase_id = str(payload.get("purchase_id") or event["aggregate_id"])
            if event_type == "SAAS_PAYMENT_INTENT_CREATE_REQUESTED":
                with self._tx() as conn:
                    if conn is None or getattr(conn, "closed", False):
                        raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT id, total_idr, product, line_items, provider_invoice_id,
                                   payment_intent_id, credential_profile_id, provider_environment,
                                   expires_at
                            FROM public.saas_billing_purchases
                            WHERE id = %s
                            FOR UPDATE;
                            """,
                            (purchase_id,),
                        )
                        purchase = cur.fetchone()
                        if not purchase:
                            raise RuntimeError("BILLING_PURCHASE_NOT_FOUND")
                        (
                            _id, total_idr, product, line_items, existing_invoice_id,
                            payment_intent_id, profile_id, environment, existing_expires_at,
                        ) = purchase

                if str(environment) != "sandbox":
                    raise RuntimeError("BILLING_PROVIDER_ENVIRONMENT_FORBIDDEN")
                if not existing_invoice_id:
                    provider = self._provider_factory()
                    lines = line_items if isinstance(line_items, list) else json.loads(line_items or "[]")
                    description = "BoonTrack " + str(product) + " SaaS: " + ", ".join(
                        str(item.get("sku", "")) for item in lines if isinstance(item, dict)
                    )
                    use_qris = hasattr(provider, "create_dynamic_qris") and payload.get("payment_method", "DYNAMIC_QRIS") == "DYNAMIC_QRIS"
                    if use_qris:
                        exp_iso = existing_expires_at.isoformat() if hasattr(existing_expires_at, "isoformat") else None
                        result = await provider.create_dynamic_qris(
                            purchase_reference=purchase_id,
                            amount_idr=int(total_idr),
                            description=description[:180],
                            expires_at=exp_iso,
                        )
                        provider_ref = str(result.get("provider_qr_id") or "").strip()
                        qr_string = str(result.get("qr_string") or "").strip()
                        expires_at_val = str(result.get("expires_at") or "").strip()
                        if (
                            str(result.get("environment")) != "sandbox"
                            or str(result.get("profile_id")) != str(profile_id)
                            or int(result.get("amount_idr") or 0) != int(total_idr)
                            or not provider_ref
                            or not qr_string
                            or not expires_at_val
                        ):
                            raise RuntimeError("BILLING_PROVIDER_RESPONSE_MISMATCH")
                        logger.info(
                            "[SAAS_OUTBOX] Bound QRIS for purchase=%s qr=%s",
                            purchase_id,
                            redact_qr_string(qr_string),
                        )
                        with self._tx() as conn:
                            if conn is None or getattr(conn, "closed", False):
                                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
                            with conn.cursor() as cur:
                                has_qr_col = "qr_string" in self._table_columns(cur, "saas_billing_purchases")
                                if has_qr_col:
                                    cur.execute(
                                        """
                                        UPDATE public.saas_billing_purchases
                                        SET provider_invoice_id = %s, qr_string = %s, expires_at = %s,
                                            payment_status = 'ACTIVE', updated_at = NOW()
                                        WHERE id = %s AND provider_environment = 'sandbox'
                                          AND credential_profile_id = %s
                                          AND provider_invoice_id IS NULL;
                                        """,
                                        (provider_ref, qr_string, expires_at_val, purchase_id, str(profile_id)),
                                    )
                                else:
                                    cur.execute(
                                        """
                                        UPDATE public.saas_billing_purchases
                                        SET provider_invoice_id = %s, expires_at = %s,
                                            payment_status = 'ACTIVE', updated_at = NOW()
                                        WHERE id = %s AND provider_environment = 'sandbox'
                                          AND credential_profile_id = %s
                                          AND provider_invoice_id IS NULL;
                                        """,
                                        (provider_ref, expires_at_val, purchase_id, str(profile_id)),
                                    )
                                if cur.rowcount != 1:
                                    raise RuntimeError("BILLING_PURCHASE_PROVIDER_BINDING_CONFLICT")
                                cur.execute(
                                    """
                                    UPDATE public.payment_intents
                                    SET qr_string = %s, expires_at = %s,
                                        status = 'PENDING', initiation_state = 'ACTIVE', updated_at = NOW()
                                    WHERE id = %s;
                                    """,
                                    (qr_string, expires_at_val, payment_intent_id),
                                )
                    else:
                        result = await provider.create_invoice(
                            purchase_reference=purchase_id,
                            amount_idr=int(total_idr),
                            description=description[:180],
                        )
                        if (
                            str(result.get("environment")) != "sandbox"
                            or str(result.get("profile_id")) != str(profile_id)
                            or int(result.get("amount_idr") or 0) != int(total_idr)
                            or not result.get("provider_invoice_id")
                        ):
                            raise RuntimeError("BILLING_PROVIDER_RESPONSE_MISMATCH")
                        with self._tx() as conn:
                            if conn is None or getattr(conn, "closed", False):
                                raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
                            with conn.cursor() as cur:
                                cur.execute(
                                    """
                                    UPDATE public.saas_billing_purchases
                                    SET provider_invoice_id = %s,
                                        payment_status = 'ACTIVE', updated_at = NOW()
                                    WHERE id = %s AND provider_environment = 'sandbox'
                                      AND credential_profile_id = %s
                                      AND provider_invoice_id IS NULL;
                                    """,
                                    (str(result["provider_invoice_id"]), purchase_id, str(profile_id)),
                                )
                                if cur.rowcount != 1:
                                    raise RuntimeError("BILLING_PURCHASE_PROVIDER_BINDING_CONFLICT")
                                cur.execute(
                                    """
                                    UPDATE public.payment_intents
                                    SET status = 'PENDING', initiation_state = 'ACTIVE', updated_at = NOW()
                                    WHERE id = %s;
                                    """,
                                    (payment_intent_id,),
                                )
                self._complete_event(event["id"])
                return {
                    "processed": True,
                    "event_type": event_type,
                    "purchase_id": purchase_id,
                    "payment_status": "ACTIVE",
                }

            if event_type == "SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED":
                with self._tx() as conn:
                    if conn is None or getattr(conn, "closed", False):
                        raise RuntimeError("BILLING_DATABASE_UNAVAILABLE")
                    now_utc = datetime.now(timezone.utc)
                    with conn.cursor() as cur:
                        cur.execute(
                            """
                            SELECT p.canonical_tenant_id, p.product, p.payment_status,
                                   p.provider_invoice_id, p.total_idr, p.line_items,
                                   pi.status, t.slug
                            FROM public.saas_billing_purchases p
                            JOIN public.payment_intents pi ON pi.id = p.payment_intent_id
                            JOIN public.tenants t ON t.id = p.canonical_tenant_id
                            WHERE p.id = %s
                            FOR UPDATE OF p;
                            """,
                            (purchase_id,),
                        )
                        p_row = cur.fetchone()
                        if not p_row:
                            raise RuntimeError("BILLING_PURCHASE_NOT_FOUND")
                        (
                            tenant_id,
                            product,
                            purchase_status,
                            provider_invoice_id,
                            total_idr,
                            line_items_raw,
                            intent_status,
                            tenant_slug,
                        ) = p_row
                        if str(purchase_status).upper() != "PAID" or str(intent_status).upper() != "SETTLED":
                            raise RuntimeError("BILLING_ACTIVATION_REQUIRES_SETTLED_PAYMENT")

                        lines = line_items_raw if isinstance(line_items_raw, list) else json.loads(line_items_raw or "[]")
                        projected_subs = 0
                        if str(product).upper() == "SHOP":
                            projected_subs = self._project_shop_subscription(
                                cur,
                                tenant_id=str(tenant_id),
                                tenant_slug=str(tenant_slug),
                                purchase_id=purchase_id,
                                provider_invoice_id=provider_invoice_id,
                                total_idr=int(total_idr),
                                line_items=lines,
                                now_utc=now_utc,
                            )

                        cur.execute(
                            """
                            UPDATE public.saas_billing_entitlement_events
                            SET event_status = 'ACTIVATED', updated_at = NOW(), failure_code = NULL
                            WHERE purchase_id = %s AND event_status = 'REQUESTED';
                            """,
                            (purchase_id,),
                        )
                        activated = cur.rowcount
                self._complete_event(event["id"])
                return {
                    "processed": True,
                    "event_type": event_type,
                    "purchase_id": purchase_id,
                    "activated_entitlements": activated,
                    "projected_subscriptions": projected_subs,
                    "event_status": "ACTIVATED",
                }

            raise RuntimeError("BILLING_OUTBOX_EVENT_TYPE_UNSUPPORTED")
        except Exception as exc:
            error_code = str(exc)[:300] or "BILLING_OUTBOX_PROCESSING_FAILED"
            self._reschedule(event, error_code)
            return {
                "processed": False,
                "event_id": event["event_id"],
                "reason": error_code,
                "retry_scheduled": True,
            }

    async def run_batch(self, limit: int = 20) -> list[dict[str, Any]]:
        """Process up to `limit` pending SAAS_* outbox events and return execution results."""
        results: list[dict[str, Any]] = []
        for _ in range(max(1, int(limit))):
            outcome = await self.process_one()
            if not outcome.get("processed") and outcome.get("reason") == "NO_PENDING_SAAS_EVENTS":
                break
            results.append(outcome)
        return results


async def run_saas_outbox_worker_tick(
    *,
    limit: int = 20,
    reclaim_stale_seconds: int = 300,
    connection_factory: Callable[[], Any] | None = None,
    provider_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Worker tick entrypoint: reclaims stalled leases and processes pending SAAS_* outbox events."""
    consumer = SaaSOutboxConsumer(
        connection_factory=connection_factory,
        provider_factory=provider_factory,
    )
    reclaimed = consumer.reconcile_stalled_activations(stale_seconds=reclaim_stale_seconds)
    processed = await consumer.run_batch(limit=limit)
    return {
        "worker_id": consumer._worker_id,
        "reclaimed_leases": reclaimed,
        "processed_count": len(processed),
        "results": processed,
    }
