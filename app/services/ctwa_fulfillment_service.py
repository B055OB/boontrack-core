"""app/services/ctwa_fulfillment_service.py
Post-Payment Fulfillment Service for Tenant 'onlineboost' (Kelas Inkubasi CTWA Batch 1).

Responsibilities:
1. Target: Handler transaksi lunas (status == 'PAID' / 'SETTLED').
2. Penerbitan Single-Use Link Anti-Bocor:
   - Panggil Telegram Bot API createChatInviteLink:
     chat_id: "-1004371114362" (atau env TELEGRAM_CTWA_CHAT_ID)
     member_limit: 1 (link otomatis hangus setelah 1 kali join)
     expire_date: int(time.time()) + 86400 (aktif 24 jam)
     name: f"Invite-{order_id}"
   - Simpan link ke orders.metadata['telegram_single_invite_link'] (idempoten, cegah link ganda saat retry).
3. Kirim Akses via WhatsApp Outbox:
   - Kirim pesan konfirmasi pembayaran sukses via WABA ke nomor pembeli.
4. Dispatch server-side event Meta CAPI Purchase.
"""

import os
import socket
import time
import json
import uuid
import asyncio
import secrets
import logging
from typing import Dict, Any, List, Optional
import httpx
from datetime import datetime, timedelta, timezone

from app.services.whatsapp_service import normalize_phone_number, get_supabase
from app.services.whatsapp import cloud_api
from app.modules.tracking.capi_dispatcher import capi_dispatcher

logger = logging.getLogger("CTWA_FULFILLMENT_SERVICE")

DEFAULT_CTWA_CHAT_ID = "-1004371114362"
_ISSUED_TELEGRAM_LINKS_CACHE: Dict[str, str] = {}

# P2-03: Canonical & historical replay SKU mapping for consistent fulfillment & CAPI attribution.
CANONICAL_ONLINEBOOST_SKU = "OB-BATCH1-299K"
CANONICAL_ONLINEBOOST_SLUG = "tiket-inkubasi-onlineboost-batch-1"
ONLINEBOOST_SKU_PROFILES: Dict[str, Dict[str, Any]] = {
    "CANONICAL_299K": {
        "skus": {"OB-BATCH1-299K"},
        "slugs": {"tiket-inkubasi-onlineboost-batch-1"},
        "label": "OnlineBoost Founding Batch 1",
        "capi_product_ids": ["tiket-inkubasi-onlineboost-batch-1"],
    },
    "HISTORICAL_249K": {
        "skus": {"OB-BATCH1-249K", "SKU-BTA-ALUMNI-249K"},
        "slugs": {"kelas-inkubasi-ctwa-batch-1-scale"},
        "label": "Kelas Inkubasi CTWA Batch 1",
        "capi_product_ids": ["kelas-inkubasi-ctwa-batch-1-scale"],
    },
    "INTERNAL_PENNY": {
        "skus": {"TEST-PENNY-1500"},
        "slugs": {"test-penny-1500"},
        "label": "Verifikasi Internal Sistem OnlineBoost",
        "capi_product_ids": [],
    },
}
ALL_ONLINEBOOST_FULFILLMENT_SKUS = (
    ONLINEBOOST_SKU_PROFILES["CANONICAL_299K"]["skus"]
    | ONLINEBOOST_SKU_PROFILES["HISTORICAL_249K"]["skus"]
)
PAID_SETTLEMENT_STATES = {"PAID", "SETTLED", "LUNAS", "COMPLETED"}
ONLINEBOOST_FULFILLMENT_EVENT_TYPE = "ONLINEBOOST_TELEGRAM_FULFILLMENT"
ONLINEBOOST_FULFILLMENT_MAX_RETRIES = 5
ONLINEBOOST_FULFILLMENT_LEASE_SECONDS = 120
ONLINEBOOST_CANONICAL_TENANT_ID = "e12acd29-6c18-487b-ade7-5422878c1c36"
EXTERNAL_PHASE_REQUEST_STARTED = "EXTERNAL_REQUEST_STARTED"
EXTERNAL_PHASE_PRE_SEND_SAFE = "PRE_SEND_SAFE_RETRY"
_fulfillment_worker_task: Optional[asyncio.Task] = None
_fulfillment_worker_stop: Optional[asyncio.Event] = None


class TelegramPreSendError(RuntimeError):
    """Guaranteed non-ambiguous failure before Telegram processed an invite creation."""


class TelegramAmbiguousOutcomeError(RuntimeError):
    """Ambiguous external Telegram outcome after send started (must quarantine)."""


class OutboxPreSendError(RuntimeError):
    """Failed durably recording EXTERNAL_REQUEST_STARTED before Telegram HTTP send."""


class OutboxLookupError(RuntimeError):
    """Failed reading durable outbox quarantine state from PostgreSQL (fail-closed)."""


def _generate_worker_id() -> str:
    return f"ob-fulfill-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _is_fulfillment_worker_disabled() -> bool:
    return os.getenv("DISABLE_ONLINEBOOST_FULFILLMENT_WORKER", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


def start_onlineboost_fulfillment_worker(interval_seconds: int = 30) -> Optional[asyncio.Task]:
    """Start singleton background retry worker for durable OnlineBoost fulfillments."""
    global _fulfillment_worker_task, _fulfillment_worker_stop
    if _is_fulfillment_worker_disabled():
        logger.info("[ONLINEBOOST_FULFILLMENT_WORKER] Disabled via env flag.")
        return None
    if _fulfillment_worker_task is not None and not _fulfillment_worker_task.done():
        return _fulfillment_worker_task

    loop = asyncio.get_running_loop()
    stop_event = asyncio.Event()
    _fulfillment_worker_stop = stop_event
    period = max(5, int(interval_seconds))
    worker_id = _generate_worker_id()

    async def _runner() -> None:
        logger.info(
            "[ONLINEBOOST_FULFILLMENT_WORKER] Started singleton worker_id=%s interval=%ss",
            worker_id,
            period,
        )
        while not stop_event.is_set():
            try:
                await process_pending_onlineboost_fulfillments(worker_id=worker_id)
            except asyncio.CancelledError:
                break
            except Exception as w_err:
                logger.warning("[ONLINEBOOST_FULFILLMENT_WORKER] Cycle error: %s", w_err)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=period)
            except asyncio.TimeoutError:
                continue
        logger.info("[ONLINEBOOST_FULFILLMENT_WORKER] Stopped worker_id=%s", worker_id)

    _fulfillment_worker_task = loop.create_task(_runner(), name="onlineboost_fulfillment_worker")
    return _fulfillment_worker_task


async def stop_onlineboost_fulfillment_worker() -> None:
    """Gracefully stop singleton OnlineBoost fulfillment retry worker."""
    global _fulfillment_worker_task, _fulfillment_worker_stop
    task = _fulfillment_worker_task
    stop_ev = _fulfillment_worker_stop
    _fulfillment_worker_task = None
    _fulfillment_worker_stop = None
    if stop_ev is not None:
        stop_ev.set()
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass


def build_fulfillment_outbox_idempotency_key(order_id: str) -> str:
    return f"ONLINEBOOST_FULFILL:{str(order_id).strip()}"


def _get_outbox_status_for_order(order_id: str) -> str:
    """Lookup durable outbox status for order_id strictly fail-closed.

    Returns uppercase status string when a row exists, or '' ONLY when the DB
    query succeeded with zero rows. Raises OutboxLookupError on any DB error so
    outages are never confused with 'no quarantine row exists'.
    """
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        raise OutboxLookupError("OUTBOX_LOOKUP_UNAVAILABLE:missing_order_id")
    try:
        from app.core.database import get_db_connection

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status
                    FROM public.payment_outbox_events
                    WHERE idempotency_key = %s
                    LIMIT 1;
                    """,
                    (build_fulfillment_outbox_idempotency_key(clean_order_id),),
                )
                row = cur.fetchone()
                if not row:
                    return ""
                raw_status = row.get("status") if isinstance(row, dict) else row[0]
                return str(raw_status or "").strip().upper()
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as lookup_err:
        raise OutboxLookupError(f"OUTBOX_LOOKUP_UNAVAILABLE:{clean_order_id}:{lookup_err}") from lookup_err


def mark_onlineboost_fulfillment_external_started(
    order_id: str,
    *,
    amount: Any,
    sku_id: str = "",
    tenant_id: str = "onlineboost",
    canonical_tenant_id: str = ONLINEBOOST_CANONICAL_TENANT_ID,
    worker_id: Optional[str] = None,
    direct_owner_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Durably persist external_phase='EXTERNAL_REQUEST_STARTED' BEFORE sending HTTP to Telegram.

    Commits in its own transaction before any external network call leaves the process.
    Raises OutboxPreSendError if persistence fails so Telegram is never invoked unrecorded.
    Both worker and direct webhook paths bind an explicit `locked_by` owner so safe-retry
    releases can never mutate another worker's row or downgrade terminal states.
    """
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        raise OutboxPreSendError("OUTBOX_EXTERNAL_STARTED_FAILED:missing_order_id")

    idemp_key = build_fulfillment_outbox_idempotency_key(clean_order_id)
    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.isoformat()
    owner_to_stamp = str(worker_id or direct_owner_id or _generate_worker_id()).strip()
    phase_patch = json.dumps(
        {
            "external_phase": EXTERNAL_PHASE_REQUEST_STARTED,
            "external_request_started_at": now_iso,
        }
    )
    base_payload = json.dumps(
        {
            "order_id": clean_order_id,
            "verified_amount": amount,
            "sku_id": str(sku_id or "").strip().upper(),
            "tenant_slug": str(tenant_id or "onlineboost").strip().lower(),
            "external_phase": EXTERNAL_PHASE_REQUEST_STARTED,
            "external_request_started_at": now_iso,
        }
    )

    from app.core.database import get_db_connection

    try:
        conn = get_db_connection()
    except Exception as conn_err:
        raise OutboxPreSendError(f"OUTBOX_EXTERNAL_STARTED_FAILED:{clean_order_id}:{conn_err}") from conn_err

    try:
        with conn.cursor() as cur:
            if worker_id:
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb,
                        updated_at = %s
                    WHERE idempotency_key = %s
                      AND status = 'DELIVERING'
                      AND locked_by = %s
                    RETURNING id, idempotency_key, status, locked_by;
                    """,
                    (phase_patch, now_utc, idemp_key, worker_id),
                )
            else:
                cur.execute(
                    """
                    INSERT INTO public.payment_outbox_events (
                        aggregate_id, event_type, payload, canonical_tenant_id,
                        order_id, provider, idempotency_key,
                        status, delivery_status, attempt_count, retry_count,
                        locked_by, locked_at,
                        last_error, next_attempt_at, next_retry_at, updated_at
                    )
                    VALUES (
                        %s, %s, %s::jsonb, %s,
                        %s, 'XENDIT', %s,
                        'DELIVERING', 'PENDING', 1, 0,
                        %s, %s,
                        NULL, %s, %s, %s
                    )
                    ON CONFLICT (idempotency_key) DO UPDATE SET
                        payload = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.payload
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.payload
                            ELSE COALESCE(public.payment_outbox_events.payload, '{}'::jsonb) || %s::jsonb
                        END,
                        status = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.status
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.status
                            ELSE 'DELIVERING'
                        END,
                        delivery_status = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.delivery_status
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.delivery_status
                            ELSE 'PENDING'
                        END,
                        locked_by = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.locked_by
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.locked_by
                            ELSE EXCLUDED.locked_by
                        END,
                        locked_at = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.locked_at
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.locked_at
                            ELSE EXCLUDED.locked_at
                        END,
                        next_attempt_at = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.next_attempt_at
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.next_attempt_at
                            ELSE EXCLUDED.next_attempt_at
                        END,
                        updated_at = CASE
                            WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.updated_at
                            WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.locked_by IS DISTINCT FROM EXCLUDED.locked_by THEN public.payment_outbox_events.updated_at
                            ELSE EXCLUDED.updated_at
                        END
                    RETURNING id, idempotency_key, status, locked_by;
                    """,
                    (
                        clean_order_id,
                        ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                        base_payload,
                        canonical_tenant_id,
                        clean_order_id,
                        idemp_key,
                        owner_to_stamp,
                        now_utc,
                        now_utc + timedelta(seconds=ONLINEBOOST_FULFILLMENT_LEASE_SECONDS),
                        now_utc,
                        now_utc,
                        phase_patch,
                    ),
                )
            row = cur.fetchone()
            if not row:
                raise OutboxPreSendError("empty RETURNING row recording EXTERNAL_REQUEST_STARTED")
            if isinstance(row, dict):
                row_id = str(row.get("id"))
                row_key = row.get("idempotency_key") or idemp_key
                row_status = str(row.get("status") or "").upper()
                row_locked_by = row.get("locked_by")
            else:
                row_id = str(row[0])
                row_key = row[1] or idemp_key
                row_status = str(row[2] or "").upper()
                row_locked_by = row[3] if len(row) >= 4 else None
            if row_status == "REQUIRES_RECONCILIATION":
                conn.rollback()
                raise OutboxPreSendError(f"OUTBOX_ALREADY_QUARANTINED:{clean_order_id}")
            if row_status == "FULFILLED":
                conn.rollback()
                raise OutboxPreSendError(f"OUTBOX_ALREADY_FULFILLED:{clean_order_id}")
            if row_locked_by != owner_to_stamp:
                conn.rollback()
                raise OutboxPreSendError(f"OUTBOX_CLAIM_OWNED_BY_OTHER:{clean_order_id}")
            conn.commit()
            return {
                "id": row_id,
                "idempotency_key": row_key,
                "status": row_status,
                "locked_by": row_locked_by,
                "external_phase": EXTERNAL_PHASE_REQUEST_STARTED,
            }
    except OutboxPreSendError:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    except Exception as err:
        try:
            conn.rollback()
        except Exception:
            pass
        raise OutboxPreSendError(f"OUTBOX_EXTERNAL_STARTED_FAILED:{clean_order_id}:{err}") from err
    finally:
        try:
            conn.close()
        except Exception:
            pass


def release_onlineboost_fulfillment_to_safe_retry(
    order_id: str,
    *,
    owner_id: str,
    last_error: str = "",
    delay_seconds: int = 60,
) -> Dict[str, Any]:
    """Owner-bound transition from DELIVERING/EXTERNAL_REQUEST_STARTED to safe retry.

    Strictly conditional on `status = 'DELIVERING' AND locked_by = %s`:
    - Cannot modify a row owned by another worker.
    - Cannot downgrade FULFILLED or REQUIRES_RECONCILIATION.
    - Resets payload.external_phase to PRE_SEND_SAFE_RETRY, clears lease owner,
      and reschedules next_attempt_at / next_retry_at for worker retry.
    """
    clean_order_id = str(order_id or "").strip()
    clean_owner = str(owner_id or "").strip()
    if not clean_order_id or not clean_owner:
        raise RuntimeError("SAFE_RETRY_RELEASE_MISSING_ORDER_OR_OWNER")

    idemp_key = build_fulfillment_outbox_idempotency_key(clean_order_id)
    now_utc = datetime.now(timezone.utc)
    next_at = now_utc + timedelta(seconds=max(0, int(delay_seconds)))
    phase_patch = json.dumps({"external_phase": EXTERNAL_PHASE_PRE_SEND_SAFE})
    safe_error = str(last_error or "TELEGRAM_PRE_SEND_SAFE_RETRY")[:1000]

    from app.core.database import get_db_connection

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.payment_outbox_events
                SET status = 'PENDING',
                    delivery_status = 'PENDING',
                    payload = COALESCE(payload, '{}'::jsonb) || %s::jsonb,
                    locked_by = NULL,
                    locked_at = NULL,
                    last_error = %s,
                    next_attempt_at = %s,
                    next_retry_at = %s,
                    updated_at = %s
                WHERE idempotency_key = %s
                  AND status = 'DELIVERING'
                  AND locked_by = %s
                  AND status NOT IN ('FULFILLED', 'REQUIRES_RECONCILIATION')
                RETURNING id, idempotency_key, status, delivery_status, locked_by;
                """,
                (
                    phase_patch,
                    safe_error,
                    next_at,
                    next_at,
                    now_utc,
                    idemp_key,
                    clean_owner,
                ),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                raise RuntimeError(f"SAFE_RETRY_RELEASE_CLAIM_LOST:{clean_order_id}")
            conn.commit()
        if isinstance(row, dict):
            return {
                "id": str(row.get("id")),
                "idempotency_key": row.get("idempotency_key") or idemp_key,
                "status": row.get("status") or "PENDING",
                "delivery_status": row.get("delivery_status") or "PENDING",
                "locked_by": row.get("locked_by"),
                "external_phase": EXTERNAL_PHASE_PRE_SEND_SAFE,
                "next_retry_at": next_at.isoformat(),
            }
        return {
            "id": str(row[0]),
            "idempotency_key": row[1],
            "status": row[2],
            "delivery_status": row[3],
            "locked_by": row[4],
            "external_phase": EXTERNAL_PHASE_PRE_SEND_SAFE,
            "next_retry_at": next_at.isoformat(),
        }
    except Exception as err:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RuntimeError(f"DURABLE_FULFILLMENT_SAFE_RETRY_RELEASE_FAILED:{clean_order_id}:{err}") from err
    finally:
        try:
            conn.close()
        except Exception:
            pass


def quarantine_onlineboost_fulfillment_outbox(
    order_id: str,
    *,
    amount: Any,
    sku_id: str = "",
    tenant_id: str = "onlineboost",
    canonical_tenant_id: str = ONLINEBOOST_CANONICAL_TENANT_ID,
    last_error: str = "",
    worker_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Quarantine an ambiguous external Telegram outcome as REQUIRES_RECONCILIATION.

    Prevents automatic retry from ever calling createChatInviteLink a second time.
    """
    clean_order_id = str(order_id or "").strip()
    idemp_key = build_fulfillment_outbox_idempotency_key(clean_order_id)
    now_utc = datetime.now(timezone.utc)
    payload = {
        "order_id": clean_order_id,
        "verified_amount": amount,
        "sku_id": str(sku_id or "").strip().upper(),
        "tenant_slug": str(tenant_id or "onlineboost").strip().lower(),
        "ambiguous_external_outcome": True,
    }
    safe_error = str(last_error or "AMBIGUOUS_EXTERNAL_OUTCOME")[:1000]

    from app.core.database import get_db_connection

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            if worker_id:
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'REQUIRES_RECONCILIATION',
                        delivery_status = 'FAILED',
                        locked_by = NULL,
                        locked_at = NULL,
                        last_error = %s,
                        updated_at = %s
                    WHERE idempotency_key = %s
                      AND status = 'DELIVERING'
                      AND locked_by = %s
                    RETURNING id, idempotency_key, status, delivery_status;
                    """,
                    (safe_error, now_utc, idemp_key, worker_id),
                )
                row = cur.fetchone()
            else:
                cur.execute(
                    """
                    INSERT INTO public.payment_outbox_events (
                        aggregate_id, event_type, payload, canonical_tenant_id,
                        order_id, provider, idempotency_key,
                        status, delivery_status, attempt_count, retry_count,
                        last_error, next_attempt_at, next_retry_at, updated_at
                    )
                    VALUES (
                        %s, %s, %s::jsonb, %s,
                        %s, 'XENDIT', %s,
                        'REQUIRES_RECONCILIATION', 'FAILED', 1, 0,
                        %s, %s, %s, %s
                    )
                    ON CONFLICT (idempotency_key) DO UPDATE SET
                        status = CASE
                            WHEN public.payment_outbox_events.status = 'FULFILLED' THEN 'FULFILLED'
                            ELSE 'REQUIRES_RECONCILIATION'
                        END,
                        delivery_status = CASE
                            WHEN public.payment_outbox_events.delivery_status = 'DELIVERED' THEN 'DELIVERED'
                            ELSE 'FAILED'
                        END,
                        locked_by = NULL,
                        locked_at = NULL,
                        last_error = CASE
                            WHEN public.payment_outbox_events.status = 'FULFILLED' THEN public.payment_outbox_events.last_error
                            ELSE EXCLUDED.last_error
                        END,
                        updated_at = EXCLUDED.updated_at
                    RETURNING id, idempotency_key, status, delivery_status;
                    """,
                    (
                        clean_order_id,
                        ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                        json.dumps(payload),
                        canonical_tenant_id,
                        clean_order_id,
                        idemp_key,
                        safe_error,
                        now_utc,
                        now_utc,
                        now_utc,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        if not row:
            raise RuntimeError("quarantine UPDATE matched 0 rows")
        if isinstance(row, dict):
            return {
                "id": str(row.get("id")),
                "idempotency_key": row.get("idempotency_key") or idemp_key,
                "status": row.get("status") or "REQUIRES_RECONCILIATION",
                "delivery_status": row.get("delivery_status") or "FAILED",
            }
        return {
            "id": str(row[0]),
            "idempotency_key": row[1],
            "status": row[2],
            "delivery_status": row[3],
        }
    except Exception as err:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RuntimeError(f"DURABLE_FULFILLMENT_QUARANTINE_FAILED:{clean_order_id}:{err}") from err
    finally:
        try:
            conn.close()
        except Exception:
            pass


def enqueue_onlineboost_fulfillment_outbox(
    order_id: str,
    *,
    amount: Any,
    sku_id: str = "",
    tenant_id: str = "onlineboost",
    canonical_tenant_id: str = ONLINEBOOST_CANONICAL_TENANT_ID,
    last_error: str = "",
    retry_count: int = 0,
    delay_seconds: int = 60,
) -> Dict[str, Any]:
    """Durably enqueue or refresh an OnlineBoost Telegram fulfillment retry record
    in Core-owned `public.payment_outbox_events`.

    Fail-closed: raises RuntimeError if durable persistence fails so callers never
    silently acknowledge HTTP 200 SUCCESS without a persisted recovery record.
    """
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        raise RuntimeError("DURABLE_FULFILLMENT_OUTBOX_FAILED:missing_order_id")

    idemp_key = build_fulfillment_outbox_idempotency_key(clean_order_id)
    now_utc = datetime.now(timezone.utc)
    next_retry_at = now_utc + timedelta(seconds=max(0, int(delay_seconds)))
    payload = {
        "order_id": clean_order_id,
        "verified_amount": amount,
        "sku_id": str(sku_id or "").strip().upper(),
        "tenant_slug": str(tenant_id or "onlineboost").strip().lower(),
    }

    from app.core.database import get_db_connection

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.payment_outbox_events (
                    aggregate_id, event_type, payload, canonical_tenant_id,
                    order_id, provider, idempotency_key,
                    status, delivery_status, attempt_count, retry_count,
                    last_error, next_attempt_at, next_retry_at, updated_at
                )
                VALUES (
                    %s, %s, %s::jsonb, %s,
                    %s, 'XENDIT', %s,
                    'PENDING', 'PENDING', %s, %s,
                    %s, %s, %s, %s
                )
                ON CONFLICT (idempotency_key) DO UPDATE SET
                    payload = CASE
                        WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.payload
                        WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.next_attempt_at > NOW() THEN public.payment_outbox_events.payload
                        ELSE COALESCE(public.payment_outbox_events.payload, '{}'::jsonb) || jsonb_build_object('external_phase', 'PRE_SEND_SAFE_RETRY')
                    END,
                    status = CASE
                        WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.status
                        WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.next_attempt_at > NOW() THEN 'DELIVERING'
                        ELSE 'PENDING'
                    END,
                    delivery_status = CASE
                        WHEN public.payment_outbox_events.delivery_status = 'DELIVERED' THEN 'DELIVERED'
                        WHEN public.payment_outbox_events.status = 'REQUIRES_RECONCILIATION' THEN public.payment_outbox_events.delivery_status
                        ELSE 'PENDING'
                    END,
                    last_error = CASE
                        WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.last_error
                        ELSE EXCLUDED.last_error
                    END,
                    next_attempt_at = CASE
                        WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.next_attempt_at
                        WHEN public.payment_outbox_events.status = 'DELIVERING' AND public.payment_outbox_events.next_attempt_at > NOW() THEN public.payment_outbox_events.next_attempt_at
                        ELSE EXCLUDED.next_attempt_at
                    END,
                    next_retry_at = CASE
                        WHEN public.payment_outbox_events.status IN ('FULFILLED', 'REQUIRES_RECONCILIATION') THEN public.payment_outbox_events.next_retry_at
                        ELSE EXCLUDED.next_retry_at
                    END,
                    updated_at = EXCLUDED.updated_at
                RETURNING id, idempotency_key, status, delivery_status, retry_count;
                """,
                (
                    clean_order_id,
                    ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                    json.dumps(payload),
                    canonical_tenant_id,
                    clean_order_id,
                    idemp_key,
                    max(1, int(retry_count)),
                    max(0, int(retry_count)),
                    str(last_error or "")[:1000] or None,
                    next_retry_at,
                    next_retry_at,
                    now_utc,
                ),
            )
            row = cur.fetchone()
            conn.commit()
        if not row:
            raise RuntimeError("empty RETURNING row from payment_outbox_events upsert")
        if isinstance(row, dict):
            return {
                "id": str(row.get("id")),
                "idempotency_key": row.get("idempotency_key") or idemp_key,
                "status": row.get("status") or "PENDING",
                "delivery_status": row.get("delivery_status") or "PENDING",
                "retry_count": int(row.get("retry_count") or 0),
                "next_retry_at": next_retry_at.isoformat(),
            }
        return {
            "id": str(row[0]),
            "idempotency_key": row[1],
            "status": row[2],
            "delivery_status": row[3],
            "retry_count": int(row[4] or 0),
            "next_retry_at": next_retry_at.isoformat(),
        }
    except Exception as err:
        try:
            conn.rollback()
        except Exception:
            pass
        raise RuntimeError(f"DURABLE_FULFILLMENT_OUTBOX_FAILED:{clean_order_id}:{err}") from err
    finally:
        try:
            conn.close()
        except Exception:
            pass


def mark_onlineboost_fulfillment_outbox_fulfilled(
    order_id: str,
    *,
    worker_id: Optional[str] = None,
) -> bool:
    """Mark an existing durable fulfillment outbox row as FULFILLED/DELIVERED (idempotent).

    When worker_id is provided, enforces exclusive claim-owner verification.
    """
    clean_order_id = str(order_id or "").strip()
    if not clean_order_id:
        return False
    idemp_key = build_fulfillment_outbox_idempotency_key(clean_order_id)
    try:
        from app.core.database import get_db_connection

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                if worker_id:
                    cur.execute(
                        """
                        UPDATE public.payment_outbox_events
                        SET status = 'FULFILLED',
                            delivery_status = 'DELIVERED',
                            delivered_at = COALESCE(delivered_at, NOW()),
                            locked_by = NULL,
                            locked_at = NULL,
                            last_error = NULL,
                            updated_at = NOW()
                        WHERE idempotency_key = %s
                          AND status = 'DELIVERING'
                          AND locked_by = %s;
                        """,
                        (idemp_key, worker_id),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE public.payment_outbox_events
                        SET status = 'FULFILLED',
                            delivery_status = 'DELIVERED',
                            delivered_at = COALESCE(delivered_at, NOW()),
                            locked_by = NULL,
                            locked_at = NULL,
                            last_error = NULL,
                            updated_at = NOW()
                        WHERE idempotency_key = %s
                          AND status <> 'REQUIRES_RECONCILIATION';
                        """,
                        (idemp_key,),
                    )
                updated = cur.rowcount
                conn.commit()
                return bool(updated and updated > 0)
        finally:
            try:
                conn.close()
            except Exception:
                pass
    except Exception as upd_err:
        logger.debug("[CTWA FULFILLMENT] Outbox mark FULFILLED note for %s: %s", clean_order_id, upd_err)
        return False


async def process_pending_onlineboost_fulfillments(
    limit: int = 20,
    now_utc: Optional[datetime] = None,
    worker_id: Optional[str] = None,
    lease_seconds: int = ONLINEBOOST_FULFILLMENT_LEASE_SECONDS,
) -> Dict[str, Any]:
    """Deterministic atomic-claim retry worker for ONLINEBOOST_TELEGRAM_FULFILLMENT outbox rows.

    P1-B guarantees:
    1. Atomic exclusive claim via CTE (SELECT ... FOR UPDATE SKIP LOCKED -> UPDATE status='DELIVERING',
       locked_by=worker_id, locked_at=now, next_attempt_at=lease_expires_at -> RETURNING) before commit.
    2. Stale lease recovery: rows in status='DELIVERING' with next_attempt_at <= now are reclaimable.
    3. Finalization strictly verifies claim ownership (WHERE id = %s AND status = 'DELIVERING' AND locked_by = %s).
    4. Rows in status='REQUIRES_RECONCILIATION' or 'FULFILLED' are never auto-claimed again.
    """
    effective_now = now_utc or datetime.now(timezone.utc)
    owner = str(worker_id or _generate_worker_id()).strip()
    lease_expires_at = effective_now + timedelta(seconds=max(10, int(lease_seconds)))
    summary = {
        "worker_id": owner,
        "claimed": 0,
        "processed": 0,
        "fulfilled": 0,
        "idempotent": 0,
        "retried": 0,
        "quarantined": 0,
        "dead_lettered": 0,
        "claim_lost": 0,
    }

    from app.core.database import get_db_connection
    from psycopg2.extras import RealDictCursor

    conn = get_db_connection()
    claimed_rows: List[Dict[str, Any]] = []
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # P1-C2: Quarantine expired DELIVERING leases where EXTERNAL_REQUEST_STARTED was
            # already committed BEFORE reclaiming any safe rows for automatic retry.
            cur.execute(
                """
                WITH stale_ambiguous AS (
                    SELECT id
                    FROM public.payment_outbox_events
                    WHERE event_type = %s
                      AND status = 'DELIVERING'
                      AND delivery_status = 'PENDING'
                      AND next_attempt_at <= %s
                      AND COALESCE(payload->>'external_phase', '') = %s
                    ORDER BY next_attempt_at ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE public.payment_outbox_events p
                SET status = 'REQUIRES_RECONCILIATION',
                    delivery_status = 'FAILED',
                    locked_by = NULL,
                    locked_at = NULL,
                    last_error = COALESCE(NULLIF(p.last_error, ''), 'STALE_LEASE_AFTER_EXTERNAL_REQUEST_STARTED'),
                    updated_at = %s
                FROM stale_ambiguous s
                WHERE p.id = s.id
                RETURNING p.id, p.order_id;
                """,
                (
                    ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                    effective_now,
                    EXTERNAL_PHASE_REQUEST_STARTED,
                    max(1, int(limit)),
                    effective_now,
                ),
            )
            quarantined_stale = cur.fetchall() or []
            summary["quarantined"] += len(quarantined_stale)

            # Safe claim: only PENDING/RETRYING/FAILED due rows OR expired DELIVERING leases
            # whose external_phase is NOT EXTERNAL_REQUEST_STARTED.
            cur.execute(
                """
                WITH claimable AS (
                    SELECT id
                    FROM public.payment_outbox_events
                    WHERE event_type = %s
                      AND (
                          (status IN ('PENDING', 'RETRYING', 'FAILED')
                           AND delivery_status IN ('PENDING', 'FAILED')
                           AND next_retry_at <= %s)
                          OR (status = 'DELIVERING'
                              AND delivery_status = 'PENDING'
                              AND next_attempt_at <= %s
                              AND COALESCE(payload->>'external_phase', '') <> %s)
                      )
                    ORDER BY next_retry_at ASC
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE public.payment_outbox_events p
                SET status = 'DELIVERING',
                    delivery_status = 'PENDING',
                    locked_by = %s,
                    locked_at = %s,
                    next_attempt_at = %s,
                    updated_at = %s
                FROM claimable c
                WHERE p.id = c.id
                RETURNING p.id, p.idempotency_key, p.order_id, p.payload,
                          p.retry_count, p.attempt_count, p.status, p.delivery_status,
                          p.locked_by, p.locked_at, p.next_attempt_at;
                """,
                (
                    ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                    effective_now,
                    effective_now,
                    EXTERNAL_PHASE_REQUEST_STARTED,
                    max(1, int(limit)),
                    owner,
                    effective_now,
                    lease_expires_at,
                    effective_now,
                ),
            )
            claimed_rows = [dict(r) for r in (cur.fetchall() or [])]
        conn.commit()
    finally:
        try:
            conn.close()
        except Exception:
            pass

    summary["claimed"] = len(claimed_rows)

    for row in claimed_rows:
        summary["processed"] += 1
        row_id = row.get("id")
        order_id = str(row.get("order_id") or "").strip()
        payload = _parse_metadata_dict(row.get("payload"))
        verified_amount = payload.get("verified_amount")
        cur_retry = int(row.get("retry_count") or 0)
        cur_attempt = int(row.get("attempt_count") or 0)

        try:
            res = await fulfill_onlineboost_ctwa_order(
                order_id=order_id,
                amount=verified_amount,
                claim_worker_id=owner,
            )
        except Exception as exec_err:
            res = {"status": "ERROR", "error": str(exec_err)}

        res_status = str((res or {}).get("status") or "").upper()
        conn_upd = get_db_connection()
        try:
            with conn_upd.cursor() as cur_upd:
                if res_status == "SUCCESS":
                    cur_upd.execute(
                        """
                        UPDATE public.payment_outbox_events
                        SET status = 'FULFILLED',
                            delivery_status = 'DELIVERED',
                            attempt_count = %s,
                            delivered_at = COALESCE(delivered_at, %s),
                            locked_by = NULL,
                            locked_at = NULL,
                            last_error = NULL,
                            updated_at = %s
                        WHERE id = %s
                          AND status = 'DELIVERING'
                          AND locked_by = %s;
                        """,
                        (cur_attempt + 1, effective_now, effective_now, row_id, owner),
                    )
                    if cur_upd.rowcount == 1:
                        if (res or {}).get("idempotency_hit"):
                            summary["idempotent"] += 1
                        else:
                            summary["fulfilled"] += 1
                    else:
                        summary["claim_lost"] += 1
                elif res_status == "AMBIGUOUS_EXTERNAL_OUTCOME":
                    err_text = str((res or {}).get("error") or "AMBIGUOUS_EXTERNAL_OUTCOME")[:1000]
                    cur_upd.execute(
                        """
                        UPDATE public.payment_outbox_events
                        SET status = 'REQUIRES_RECONCILIATION',
                            delivery_status = 'FAILED',
                            attempt_count = %s,
                            locked_by = NULL,
                            locked_at = NULL,
                            last_error = %s,
                            updated_at = %s
                        WHERE id = %s
                          AND status = 'DELIVERING'
                          AND locked_by = %s;
                        """,
                        (cur_attempt + 1, err_text, effective_now, row_id, owner),
                    )
                    if cur_upd.rowcount == 1:
                        summary["quarantined"] += 1
                    else:
                        summary["claim_lost"] += 1
                else:
                    next_retry = cur_retry + 1
                    err_text = str((res or {}).get("error") or res_status or "UNKNOWN_FULFILLMENT_ERROR")[:1000]
                    if next_retry >= ONLINEBOOST_FULFILLMENT_MAX_RETRIES:
                        cur_upd.execute(
                            """
                            UPDATE public.payment_outbox_events
                            SET status = 'DEAD_LETTER',
                                delivery_status = 'DEAD_LETTER',
                                retry_count = %s,
                                attempt_count = %s,
                                locked_by = NULL,
                                locked_at = NULL,
                                last_error = %s,
                                updated_at = %s
                            WHERE id = %s
                              AND status = 'DELIVERING'
                              AND locked_by = %s;
                            """,
                            (next_retry, cur_attempt + 1, err_text, effective_now, row_id, owner),
                        )
                        if cur_upd.rowcount == 1:
                            summary["dead_lettered"] += 1
                        else:
                            summary["claim_lost"] += 1
                    else:
                        backoff_s = min(60 * (2 ** (next_retry - 1)), 3600)
                        next_at = effective_now + timedelta(seconds=backoff_s)
                        cur_upd.execute(
                            """
                            UPDATE public.payment_outbox_events
                            SET status = 'RETRYING',
                                delivery_status = 'FAILED',
                                payload = CASE
                                    WHEN %s IN ('PENDING_TELEGRAM_LINK', 'OUTBOX_PERSISTENCE_FAILED', 'OUTBOX_LOOKUP_FAILED')
                                        THEN COALESCE(payload, '{}'::jsonb) || %s::jsonb
                                    ELSE payload
                                END,
                                retry_count = %s,
                                attempt_count = %s,
                                locked_by = NULL,
                                locked_at = NULL,
                                last_error = %s,
                                next_attempt_at = %s,
                                next_retry_at = %s,
                                updated_at = %s
                            WHERE id = %s
                              AND status = 'DELIVERING'
                              AND locked_by = %s;
                            """,
                            (
                                res_status,
                                json.dumps({"external_phase": EXTERNAL_PHASE_PRE_SEND_SAFE}),
                                next_retry,
                                cur_attempt + 1,
                                err_text,
                                next_at,
                                next_at,
                                effective_now,
                                row_id,
                                owner,
                            ),
                        )
                        if cur_upd.rowcount == 1:
                            summary["retried"] += 1
                        else:
                            summary["claim_lost"] += 1
            conn_upd.commit()
        finally:
            try:
                conn_upd.close()
            except Exception:
                pass

    return summary


def _parse_metadata_dict(raw_meta: Any) -> Dict[str, Any]:
    if isinstance(raw_meta, dict):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


def resolve_onlineboost_sku_profile(order_record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolve and cross-validate product_id (slug) and metadata SKU consistently.

    Returns the matching SKU profile dict or None if missing/inconsistent/unrecognized.
    """
    meta = _parse_metadata_dict(order_record.get("metadata"))
    meta_sku = str(meta.get("sku_id") or meta.get("sku") or "").strip().upper()
    prod_id_raw = str(order_record.get("product_id") or "").strip()
    prod_id_lower = prod_id_raw.lower()
    prod_id_upper = prod_id_raw.upper()

    if not meta_sku and not prod_id_raw:
        return None

    sku_profile_key: Optional[str] = None
    slug_profile_key: Optional[str] = None

    for key, profile in ONLINEBOOST_SKU_PROFILES.items():
        if meta_sku and meta_sku in profile["skus"]:
            sku_profile_key = key
        if prod_id_raw and (prod_id_lower in profile["slugs"] or prod_id_upper in profile["skus"]):
            slug_profile_key = key

    if meta_sku and sku_profile_key is None:
        return None
    if prod_id_raw and slug_profile_key is None:
        return None
    if sku_profile_key and slug_profile_key and sku_profile_key != slug_profile_key:
        return None

    matched_key = sku_profile_key or slug_profile_key
    return ONLINEBOOST_SKU_PROFILES[matched_key] if matched_key else None


def format_idr(amount: Any) -> str:
    """Format angka nominal Rupiah (misal: 298.875)."""
    try:
        val = int(float(amount or 0))
        return f"{val:,}".replace(",", ".")
    except Exception:
        return str(amount or "299.000")


async def create_telegram_single_use_invite_link(
    order_id: str,
    buyer_name: str = "Peserta",
    chat_id: Optional[str] = None,
    bot_token: Optional[str] = None,
    before_http_send: Optional[Any] = None,
) -> str:
    """
    Panggil Telegram Bot API createChatInviteLink via @onlineboostbot:
    chat_id: "-1004371114362" (Supergroup OnlineBoost Batch 1)
    member_limit: 1 (link otomatis hangus setelah 1 kali join)
    expire_date: int(time.time()) + 86400 (aktif 24 jam)
    name: f"Invite-{order_id}"

    P1-C1 error taxonomy:
    - Raises TelegramPreSendError for guaranteed non-ambiguous pre-send failures
      (missing bot token/chat_id or explicit non-5xx HTTP 4xx rejection).
    - Raises OutboxPreSendError if `before_http_send()` fails (0 HTTP bytes sent).
    - Raises TelegramAmbiguousOutcomeError for timeout, disconnect, RemoteProtocolError,
      HTTP 5xx, malformed HTTP 200 payload, or unexpected post-start exceptions.
    """
    if order_id and order_id in _ISSUED_TELEGRAM_LINKS_CACHE:
        return _ISSUED_TELEGRAM_LINKS_CACHE[order_id]

    target_chat_id = (
        chat_id
        or os.getenv("TELEGRAM_ONLINEBOOST_CHAT_ID")
        or os.getenv("TELEGRAM_CTWA_CHAT_ID")
        or os.getenv("TELEGRAM_SUPERGROUP_CHAT_ID")
        or DEFAULT_CTWA_CHAT_ID
    )
    resolved_bot_token = (
        bot_token
        or os.getenv("TELEGRAM_ONLINEBOOST_BOT_TOKEN")
    )
    if not resolved_bot_token:
        try:
            from app.core.channels.telegram import get_dynamic_telegram_bot_token
            resolved_bot_token = get_dynamic_telegram_bot_token(bot_username="onlineboostbot")
        except Exception:
            pass

    resolved_bot_token = resolved_bot_token.strip() if resolved_bot_token else ""
    if not resolved_bot_token:
        logger.error("[CTWA FULFILLMENT] OnlineBoost bot token is missing or not configured (fail-closed)")
        raise TelegramPreSendError(
            "OnlineBoost bot token is missing or not configured. Fallback to other bot tokens is strictly prohibited."
        )
    if not target_chat_id:
        raise TelegramPreSendError(f"Telegram target chat_id missing for Order {order_id}.")

    expire_date = int(time.time()) + 86400
    invite_name = f"Invite-{order_id}"

    # Commit durable EXTERNAL_REQUEST_STARTED phase strictly BEFORE sending HTTP bytes.
    if before_http_send is not None:
        before_http_send()

    url = f"https://api.telegram.org/bot{resolved_bot_token}/createChatInviteLink"
    payload = {
        "chat_id": target_chat_id,
        "name": invite_name,
        "member_limit": 1,
        "expire_date": expire_date,
        "creates_join_request": False,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
    except Exception as http_err:
        logger.warning("[CTWA FULFILLMENT] Ambiguous Telegram transport error for %s: %s", order_id, http_err)
        raise TelegramAmbiguousOutcomeError(
            f"AMBIGUOUS_TELEGRAM_TRANSPORT_ERROR for Order {order_id}: {type(http_err).__name__}: {http_err}"
        ) from http_err

    if resp.status_code == 200:
        try:
            data = resp.json()
            invite_link = data.get("result", {}).get("invite_link")
        except Exception as json_err:
            raise TelegramAmbiguousOutcomeError(
                f"AMBIGUOUS_TELEGRAM_RESPONSE_PARSE for Order {order_id}: {json_err}"
            ) from json_err
        if invite_link:
            if order_id:
                _ISSUED_TELEGRAM_LINKS_CACHE[order_id] = invite_link
            logger.info(
                f"[CTWA FULFILLMENT] Generated single-use Telegram link for Order {order_id} via @onlineboostbot: {invite_link}"
            )
            return invite_link
        logger.warning("[CTWA FULFILLMENT] Telegram HTTP 200 missing invite_link for %s: %s", order_id, data)
        raise TelegramAmbiguousOutcomeError(
            f"AMBIGUOUS_TELEGRAM_MISSING_INVITE_LINK for Order {order_id}"
        )

    if resp.status_code >= 500:
        logger.warning("[CTWA FULFILLMENT] Telegram HTTP %s (ambiguous) for %s", resp.status_code, order_id)
        raise TelegramAmbiguousOutcomeError(
            f"AMBIGUOUS_TELEGRAM_HTTP_{resp.status_code} for Order {order_id}"
        )

    # Explicit non-5xx HTTP 4xx rejection (Telegram explicitly refused request).
    logger.warning("[CTWA FULFILLMENT] Telegram API rejected HTTP %s for %s: %s", resp.status_code, order_id, resp.text)
    raise TelegramPreSendError(
        f"Telegram Bot API rejected invite request HTTP {resp.status_code} for Order {order_id}"
    )


def get_stored_telegram_link_from_order(order_data: Dict[str, Any]) -> Optional[str]:
    """Cek apakah link invite sudah ada di metadata, download_url, atau fulfillment_metadata (idempoten)."""
    if not order_data:
        return None
    meta = order_data.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    if isinstance(meta, dict) and meta.get("telegram_single_invite_link"):
        return meta.get("telegram_single_invite_link")
    if order_data.get("download_url") and str(order_data.get("download_url", "")).startswith("https://t.me/"):
        return order_data.get("download_url")
    f_meta = order_data.get("fulfillment_metadata") or {}
    if isinstance(f_meta, str):
        try:
            f_meta = json.loads(f_meta)
        except Exception:
            f_meta = {}
    if isinstance(f_meta, dict) and str(f_meta.get("access_url", "")).startswith("https://t.me/"):
        return f_meta.get("access_url")
    return None


async def fulfill_onlineboost_ctwa_order(
    order_id: str,
    buyer_name: Optional[str] = None,
    buyer_phone: Optional[str] = None,
    amount: Optional[Any] = None,
    tenant_id: str = "onlineboost",
    ctwa_clid: Optional[str] = None,
    chat_id: Optional[str] = None,
    bot_token: Optional[str] = None,
    claim_worker_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Eksekusi fulfillment pesanan lunas onlineboost:
    1. Idempotency guard: cek orders.metadata['telegram_single_invite_link']
    2. Terbitkan single-use Telegram invite link (member_limit=1, expire_date=now+86400)
    3. Simpan link ke orders.metadata['telegram_single_invite_link']
    4. Kirim pesan konfirmasi via WhatsApp WABA
    5. Dispatch Meta CAPI Purchase
    """
    logger.info(f"[CTWA FULFILLMENT] Processing paid fulfillment for order '{order_id}'...")
    sb = get_supabase()
    order_record: Dict[str, Any] = {}

    # 1. Lookup order data dari Supabase / Postgres
    if sb and order_id:
        try:
            res = sb.table("orders").select("*").eq("id", order_id).limit(1).execute()
            if res.data:
                order_record = res.data[0]
        except Exception as sb_err:
            logger.debug(f"[CTWA FULFILLMENT] Supabase order lookup note: {sb_err}")

    if not order_record and order_id:
        try:
            from app.core.database import get_db_connection
            from psycopg2.extras import RealDictCursor
            conn = get_db_connection()
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SELECT * FROM orders WHERE id = %s LIMIT 1;", (order_id,))
                row = cur.fetchone()
                if row:
                    order_record = dict(row)
            conn.close()
        except Exception as db_err:
            logger.debug(f"[CTWA FULFILLMENT] DB lookup note: {db_err}")

    # P1-02: Strict fail-closed validation against authoritative DB order record.
    # ZERO fallback to caller-supplied values or default Rp 299.000 if DB lookup fails
    # or any of the 6 mandatory invariants fails.
    if not order_id or not str(order_id).strip():
        return {
            "status": "REJECTED_ORDER_NOT_FOUND",
            "error_code": "ORDER_NOT_FOUND",
            "order_id": order_id,
            "error": "Order ID is required for fulfillment.",
        }

    if not order_record:
        logger.error(
            "[CTWA FULFILLMENT] Order '%s' not found in authoritative DB (or DB unavailable). Denying fulfillment.",
            order_id,
        )
        return {
            "status": "REJECTED_ORDER_NOT_FOUND",
            "error_code": "ORDER_NOT_FOUND",
            "order_id": order_id,
            "error": f"Authoritative order '{order_id}' not found or database unavailable. Access denied.",
        }

    # Gate 2: Canonical tenant MUST be 'onlineboost'
    order_tenant = str(order_record.get("tenant_slug") or "").strip().lower()
    if not order_tenant:
        order_tenant = str(order_record.get("tenant_id") or "").strip().lower()
    if order_tenant != "onlineboost":
        logger.error(
            "[CTWA FULFILLMENT] Tenant mismatch for order '%s': expected 'onlineboost', got '%s'.",
            order_id,
            order_tenant or "<missing>",
        )
        return {
            "status": "REJECTED_TENANT_MISMATCH",
            "error_code": "TENANT_MISMATCH",
            "order_id": order_id,
            "error": f"Order '{order_id}' does not belong to canonical tenant 'onlineboost'.",
        }

    # Gate 3: SKU & slug MUST match canonical OB-BATCH1-299K (or consistent historical replay mapping / internal penny)
    sku_profile = resolve_onlineboost_sku_profile(order_record)
    if sku_profile is None:
        logger.error(
            "[CTWA FULFILLMENT] Invalid or inconsistent SKU/product_id for order '%s'. Denying fulfillment.",
            order_id,
        )
        return {
            "status": "REJECTED_SKU_MISMATCH",
            "error_code": "SKU_MISMATCH",
            "order_id": order_id,
            "error": f"Order '{order_id}' SKU/product mapping is unrecognized or inconsistent.",
        }

    # Gate 4: Order status AND payment_status MUST both be verified PAID / settled states
    order_st = str(order_record.get("status") or "").strip().upper()
    pay_st = str(order_record.get("payment_status") or "").strip().upper()
    if order_st not in PAID_SETTLEMENT_STATES or pay_st not in PAID_SETTLEMENT_STATES:
        logger.error(
            "[CTWA FULFILLMENT] Order '%s' is not in a verified paid state (status=%s, payment_status=%s). Denying access.",
            order_id,
            order_st or "<missing>",
            pay_st or "<missing>",
        )
        return {
            "status": "REJECTED_UNPAID",
            "error_code": "ORDER_NOT_PAID",
            "order_id": order_id,
            "error": f"Order '{order_id}' has unverified payment status ({order_st}/{pay_st}). Access denied.",
        }

    # Gate 5: Stored authoritative amount MUST exist, be positive, and match webhook amount
    raw_stored_amount = order_record.get("gross_amount")
    if raw_stored_amount is None:
        raw_stored_amount = order_record.get("total_amount")
    try:
        stored_amount_int = int(round(float(raw_stored_amount)))
    except (TypeError, ValueError):
        stored_amount_int = 0
    if stored_amount_int <= 0:
        return {
            "status": "REJECTED_AMOUNT_MISMATCH",
            "error_code": "AMOUNT_MISMATCH",
            "order_id": order_id,
            "error": f"Order '{order_id}' has invalid stored amount.",
        }
    if amount is not None:
        try:
            webhook_amount_int = int(round(float(amount)))
        except (TypeError, ValueError):
            webhook_amount_int = -1
        if webhook_amount_int != stored_amount_int:
            logger.error(
                "[CTWA FULFILLMENT] Amount mismatch for order '%s': webhook=%s, stored=%s.",
                order_id,
                amount,
                stored_amount_int,
            )
            return {
                "status": "REJECTED_AMOUNT_MISMATCH",
                "error_code": "AMOUNT_MISMATCH",
                "order_id": order_id,
                "error": f"Webhook amount does not match stored order amount for '{order_id}'.",
            }
    resolved_amount = stored_amount_int
    amt_formatted = format_idr(resolved_amount)

    # Gate 6: Recipient identity MUST match stored buyer record
    stored_phone = normalize_phone_number(str(order_record.get("customer_phone") or "")) or ""
    if not stored_phone:
        return {
            "status": "REJECTED_BUYER_MISMATCH",
            "error_code": "BUYER_IDENTITY_MISMATCH",
            "order_id": order_id,
            "error": f"Order '{order_id}' is missing stored buyer phone identity.",
        }
    if buyer_phone is not None and str(buyer_phone).strip():
        caller_phone = normalize_phone_number(str(buyer_phone)) or ""
        if caller_phone != stored_phone:
            logger.error(
                "[CTWA FULFILLMENT] Buyer phone mismatch for order '%s'. Denying fulfillment.",
                order_id,
            )
            return {
                "status": "REJECTED_BUYER_MISMATCH",
                "error_code": "BUYER_IDENTITY_MISMATCH",
                "order_id": order_id,
                "error": f"Recipient phone does not match stored buyer for order '{order_id}'.",
            }
    clean_phone = stored_phone

    # Authoritative buyer name from stored order record first
    resolved_name = (
        str(order_record.get("customer_name") or buyer_name or "Kakak")
    ).strip()
    if resolved_name in ("Customer", "Pelanggan", "null", ""):
        resolved_name = "Kakak"

    product_label = str(sku_profile["label"])
    capi_product_ids = list(sku_profile["capi_product_ids"])

    # ------------------------------------------------------------------------
    # STRICT PENNY TEST ISOLATION (ZERO TELEGRAM INVITE & ZERO META CAPI)
    # ------------------------------------------------------------------------
    is_penny_test = (
        sku_profile is ONLINEBOOST_SKU_PROFILES["INTERNAL_PENNY"]
        or resolved_amount == 1500
    )

    if is_penny_test:
        logger.info(f"[CTWA FULFILLMENT] Penny test SKU detected for order '{order_id}'. Executing zero-invite zero-capi fulfillment.")
        is_already_verified = bool(
            _ISSUED_TELEGRAM_LINKS_CACHE.get(f"{order_id}_DELIVERED") == "VERIFIED"
            or (order_record.get("metadata") or {}).get("fulfillment_status") == "VERIFIED"
        )
        if is_already_verified:
            logger.info(f"[CTWA FULFILLMENT] Idempotency hit: Penny order '{order_id}' already verified.")
            return {
                "status": "SUCCESS",
                "order_id": order_id,
                "single_use_invite_link": None,
                "confirmation_message": "Verifikasi Sistem Berhasil",
                "buyer_name": resolved_name,
                "buyer_phone": clean_phone,
                "amount": resolved_amount,
                "wa_result": {"status": "skipped", "reason": "ALREADY_VERIFIED"},
                "capi_result": {"status": "skipped", "reason": "PENNY_TEST_ZERO_CAPI"},
                "idempotency_hit": True,
                "is_internal_test": True,
            }

        current_meta = order_record.get("metadata") or {}
        if isinstance(current_meta, str):
            try:
                current_meta = json.loads(current_meta)
            except Exception:
                current_meta = {}
        if not isinstance(current_meta, dict):
            current_meta = {}

        current_meta["fulfillment_status"] = "VERIFIED"
        current_meta["is_internal_test"] = True
        current_meta["verified_at"] = datetime.now(timezone.utc).isoformat()

        if sb and order_id:
            try:
                sb.table("orders").update({
                    "metadata": current_meta,
                    "status": "PAID",
                    "payment_status": "PAID",
                }).eq("id", order_id).execute()
            except Exception as upd_err:
                logger.warning(f"[CTWA FULFILLMENT] Failed updating Supabase penny order metadata: {upd_err}")

        try:
            from app.core.database import get_db_connection
            conn = get_db_connection()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE orders 
                    SET metadata = %s,
                        status = 'PAID',
                        payment_status = 'PAID',
                        paid_at = COALESCE(paid_at, NOW()),
                        updated_at = NOW()
                    WHERE id = %s;
                    """,
                    (json.dumps(current_meta), order_id)
                )
                conn.commit()
            conn.close()
        except Exception as pg_upd_err:
            logger.debug(f"[CTWA FULFILLMENT] Postgres metadata update note: {pg_upd_err}")

        confirmation_message = "Verifikasi Sistem Berhasil"
        wa_result = None
        if clean_phone:
            try:
                wa_result = await cloud_api.send_whatsapp_text(
                    to_phone=clean_phone,
                    text=confirmation_message,
                    tenant_id=tenant_id,
                )
                logger.info(f"[CTWA FULFILLMENT] WhatsApp verification text sent to {clean_phone} for Penny Order {order_id}")
            except Exception as wa_err:
                logger.warning(f"[CTWA FULFILLMENT] WhatsApp outbox dispatch note: {wa_err}")

        _ISSUED_TELEGRAM_LINKS_CACHE[f"{order_id}_DELIVERED"] = "VERIFIED"

        return {
            "status": "SUCCESS",
            "order_id": order_id,
            "single_use_invite_link": None,
            "confirmation_message": confirmation_message,
            "buyer_name": resolved_name,
            "buyer_phone": clean_phone,
            "amount": resolved_amount,
            "wa_result": wa_result,
            "capi_result": {"status": "skipped", "reason": "PENNY_TEST_ZERO_CAPI"},
            "is_internal_test": True,
        }

    # P1-C3 Guard: Fail-closed outbox quarantine lookup — DB error MUST halt fulfillment.
    try:
        outbox_status = _get_outbox_status_for_order(order_id)
    except OutboxLookupError as lookup_err:
        logger.critical(
            "[CTWA FULFILLMENT CRITICAL] Outbox quarantine lookup failed for order '%s': %s. Aborting fail-closed.",
            order_id,
            lookup_err,
        )
        return {
            "status": "OUTBOX_LOOKUP_FAILED",
            "error_code": "OUTBOX_LOOKUP_UNAVAILABLE",
            "reconciliation_required": False,
            "order_id": order_id,
            "error": str(lookup_err),
        }

    if outbox_status == "REQUIRES_RECONCILIATION":
        logger.error(
            "[CTWA FULFILLMENT] Order '%s' is quarantined as REQUIRES_RECONCILIATION; refusing second Telegram invite call or false SUCCESS.",
            order_id,
        )
        return {
            "status": "AMBIGUOUS_EXTERNAL_OUTCOME",
            "error_code": "REQUIRES_RECONCILIATION",
            "reconciliation_required": True,
            "order_id": order_id,
            "error": f"Order '{order_id}' requires manual reconciliation after prior ambiguous invite persistence.",
        }

    # 2. Cek apakah link single-use sudah diterbitkan sebelumnya (Idempotensi ketat)
    existing_link = (
        _ISSUED_TELEGRAM_LINKS_CACHE.get(order_id)
        or get_stored_telegram_link_from_order(order_record)
    )

    if existing_link:
        single_use_link = existing_link
        logger.info(f"[CTWA FULFILLMENT] Idempotency hit: Reusing existing invite link for Order {order_id}")
        is_already_delivered = bool(
            _ISSUED_TELEGRAM_LINKS_CACHE.get(f"{order_id}_DELIVERED")
            or (order_record.get("metadata") or {}).get("fulfillment_status") == "DELIVERED"
        )
        if is_already_delivered:
            confirmation_message = (
                f"Selamat Kak {resolved_name}! Pembayaran sebesar Rp{amt_formatted} untuk {product_label} telah BERHASIL diverifikasi ✅\n\n"
                f"Berikut link akses eksklusif Kakak untuk bergabung ke Supergroup Praktikum: 🔗 {single_use_link}\n\n"
                f"⚠️ Penting: Tautan di atas adalah link khusus 1 kali masuk dan berlaku selama 24 jam. Jangan dibagikan ke orang lain ya Kak!\n\n"
                f"Sampai jumpa di ruang praktikum!"
            )
            return {
                "status": "SUCCESS",
                "order_id": order_id,
                "single_use_invite_link": single_use_link,
                "confirmation_message": confirmation_message,
                "buyer_name": resolved_name,
                "buyer_phone": clean_phone,
                "amount": resolved_amount,
                "wa_result": {"status": "skipped", "reason": "ALREADY_DELIVERED"},
                "capi_result": {"status": "skipped", "reason": "ALREADY_DELIVERED"},
                "idempotency_hit": True,
            }
    else:
        current_meta_pre = _parse_metadata_dict(order_record.get("metadata"))
        meta_sku_pre = str(
            current_meta_pre.get("sku_id") or current_meta_pre.get("sku") or CANONICAL_ONLINEBOOST_SKU
        ).strip().upper()
        direct_owner_id: Optional[str] = None if claim_worker_id else _generate_worker_id()
        external_started_state = {"committed": False}

        def _persist_external_started() -> None:
            mark_onlineboost_fulfillment_external_started(
                order_id=order_id,
                amount=resolved_amount,
                sku_id=meta_sku_pre,
                tenant_id=tenant_id,
                canonical_tenant_id=str(order_record.get("tenant_id") or ONLINEBOOST_CANONICAL_TENANT_ID),
                worker_id=claim_worker_id,
                direct_owner_id=direct_owner_id,
            )
            external_started_state["committed"] = True

        # Panggil Telegram Bot API createChatInviteLink via @onlineboostbot
        try:
            single_use_link = await create_telegram_single_use_invite_link(
                order_id=order_id,
                buyer_name=resolved_name,
                chat_id=chat_id,
                bot_token=bot_token,
                before_http_send=_persist_external_started,
            )
        except OutboxPreSendError as pre_outbox_err:
            logger.critical(
                "[CTWA FULFILLMENT CRITICAL] Could not persist EXTERNAL_REQUEST_STARTED for %s: %s (0 Telegram call).",
                order_id,
                pre_outbox_err,
            )
            return {
                "status": "OUTBOX_PERSISTENCE_FAILED",
                "error_code": "OUTBOX_PERSISTENCE_FAILED",
                "durable_recovery_persisted": False,
                "order_id": order_id,
                "error": str(pre_outbox_err),
            }
        except TelegramPreSendError as pre_tg_err:
            logger.error("[CTWA FULFILLMENT] Safe pre-send Telegram failure for %s: %s", order_id, pre_tg_err)
            current_meta = _parse_metadata_dict(order_record.get("metadata"))
            current_meta["fulfillment_status"] = "TELEGRAM_INVITE_PENDING_RETRY"
            current_meta["fulfillment_error"] = str(pre_tg_err)

            if claim_worker_id:
                return {
                    "status": "PENDING_TELEGRAM_LINK",
                    "order_id": order_id,
                    "durable_recovery_persisted": True,
                    "outbox_idempotency_key": build_fulfillment_outbox_idempotency_key(order_id),
                    "error": str(pre_tg_err),
                }

            try:
                if external_started_state["committed"] and direct_owner_id:
                    # Release our own DELIVERING/EXTERNAL_REQUEST_STARTED lease directly
                    # to eligible safe retry (never leave DELIVERING stuck during active lease!).
                    outbox_record = release_onlineboost_fulfillment_to_safe_retry(
                        order_id=order_id,
                        owner_id=direct_owner_id,
                        last_error=str(pre_tg_err),
                        delay_seconds=60,
                    )
                else:
                    outbox_record = enqueue_onlineboost_fulfillment_outbox(
                        order_id=order_id,
                        amount=resolved_amount,
                        sku_id=meta_sku_pre,
                        tenant_id=tenant_id,
                        canonical_tenant_id=str(order_record.get("tenant_id") or ONLINEBOOST_CANONICAL_TENANT_ID),
                        last_error=str(pre_tg_err),
                        retry_count=0,
                        delay_seconds=60,
                    )
            except Exception as outbox_err:
                logger.critical(
                    "[CTWA FULFILLMENT CRITICAL] Durable outbox safe-retry transition failed for order %s: %s",
                    order_id,
                    outbox_err,
                )
                return {
                    "status": "OUTBOX_PERSISTENCE_FAILED",
                    "error_code": "OUTBOX_PERSISTENCE_FAILED",
                    "durable_recovery_persisted": False,
                    "order_id": order_id,
                    "error": f"Telegram pre-send failure ({pre_tg_err}) and durable outbox persistence failed ({outbox_err}).",
                }

            if sb and order_id:
                try:
                    sb.table("orders").update({"metadata": current_meta, "status": "PAID", "payment_status": "PAID"}).eq("id", order_id).execute()
                except Exception as sb_meta_err:
                    logger.warning("[CTWA FULFILLMENT] Supabase pending-retry metadata update note: %s", sb_meta_err)

            pending_msg = (
                f"Selamat Kak {resolved_name}! Pembayaran sebesar Rp{amt_formatted} untuk {product_label} telah BERHASIL diverifikasi ✅\n\n"
                f"Tautan akses eksklusif Supergroup Praktikum Kakak sedang dalam antrean penerbitan sistem dan akan segera dikirimkan ke chat ini begitu siap.\n\n"
                f"Sampai jumpa di ruang praktikum!"
            )
            if clean_phone:
                try:
                    await cloud_api.send_whatsapp_text(
                        to_phone=clean_phone,
                        text=pending_msg,
                        tenant_id=tenant_id,
                    )
                except Exception:
                    pass
            return {
                "status": "PENDING_TELEGRAM_LINK",
                "order_id": order_id,
                "durable_recovery_persisted": True,
                "outbox_idempotency_key": outbox_record.get("idempotency_key"),
                "outbox_status": outbox_record.get("status"),
                "error": str(pre_tg_err),
            }
        except Exception as ambig_err:
            # P1-C1: TelegramAmbiguousOutcomeError or any unexpected exception during/after
            # EXTERNAL_REQUEST_STARTED MUST quarantine as REQUIRES_RECONCILIATION (never retry!).
            err_msg = str(ambig_err)
            logger.critical(
                "[CTWA FULFILLMENT CRITICAL] Ambiguous Telegram outcome for %s; quarantining as REQUIRES_RECONCILIATION: %s",
                order_id,
                err_msg,
            )
            _ISSUED_TELEGRAM_LINKS_CACHE.pop(f"{order_id}_DELIVERED", None)
            if not claim_worker_id:
                try:
                    quarantine_onlineboost_fulfillment_outbox(
                        order_id=order_id,
                        amount=resolved_amount,
                        sku_id=meta_sku_pre,
                        tenant_id=tenant_id,
                        canonical_tenant_id=str(order_record.get("tenant_id") or ONLINEBOOST_CANONICAL_TENANT_ID),
                        last_error=err_msg,
                    )
                except Exception as q_err:
                    logger.critical("[CTWA FULFILLMENT CRITICAL] Failed quarantining outbox for %s: %s", order_id, q_err)
            return {
                "status": "AMBIGUOUS_EXTERNAL_OUTCOME",
                "error_code": "TELEGRAM_AMBIGUOUS_OUTCOME",
                "reconciliation_required": True,
                "order_id": order_id,
                "error": err_msg,
            }

        # P1-C: FAIL-CLOSED durable persistence of Telegram invite link into BOTH
        # orders (metadata / download_url / fulfillment_metadata) AND telegram_single_use_tokens.
        current_meta = _parse_metadata_dict(order_record.get("metadata"))
        current_meta["telegram_single_invite_link"] = single_use_link
        current_meta["fulfillment_status"] = "DELIVERED"
        current_meta["delivered_at"] = datetime.now(timezone.utc).isoformat()
        meta_sku = str(current_meta.get("sku_id") or current_meta.get("sku") or CANONICAL_ONLINEBOOST_SKU).strip().upper()

        fulfillment_payload = {
            "type": "digital",
            "delivery_type": "TELEGRAM_GROUP",
            "access_url": single_use_link,
            "download_url": single_use_link,
            "file_format": "TELEGRAM_INVITE",
            "button_text": "Gabung Grup Telegram",
            "delivered_at": datetime.now(timezone.utc).isoformat(),
        }

        order_persisted_sb = False
        order_persisted_pg = False
        token_persisted_pg = False
        persist_errors: List[str] = []

        if sb and order_id:
            try:
                sb_upd = sb.table("orders").update({
                    "metadata": current_meta,
                    "status": "PAID",
                    "payment_status": "PAID",
                    "download_url": single_use_link,
                    "fulfillment_metadata": fulfillment_payload,
                }).eq("id", order_id).execute()
                if sb_upd is not None:
                    order_persisted_sb = True
            except Exception as upd_err:
                persist_errors.append(f"supabase_order_update:{upd_err}")
                logger.error("[CTWA FULFILLMENT] Failed updating Supabase order metadata for %s: %s", order_id, upd_err)

        try:
            from app.core.database import get_db_connection
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE orders
                        SET metadata = %s,
                            status = 'PAID',
                            payment_status = 'PAID',
                            paid_at = COALESCE(paid_at, NOW()),
                            download_url = %s,
                            fulfillment_metadata = %s,
                            updated_at = NOW()
                        WHERE id = %s;
                        """,
                        (json.dumps(current_meta), single_use_link, json.dumps(fulfillment_payload), order_id)
                    )
                    conn.commit()
                    order_persisted_pg = True
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as pg_upd_err:
            persist_errors.append(f"pg_order_update:{pg_upd_err}")
            logger.error("[CTWA FULFILLMENT] Postgres order metadata update failed for %s: %s", order_id, pg_upd_err)

        # Persist single-use token record with tenant RLS context
        try:
            from app.core.database import get_db_connection
            conn_tok = get_db_connection()
            try:
                with conn_tok.cursor() as cur_tok:
                    cur_tok.execute("SELECT set_config('app.current_tenant_id', %s, true);", (tenant_id,))
                    tok_str = f"tok_{order_id}"
                    cur_tok.execute(
                        """
                        INSERT INTO public.telegram_single_use_tokens (
                            token, order_id, invite_link, claimed, expires_at, created_at, tenant_id
                        ) VALUES (%s, %s, %s, FALSE, NOW() + INTERVAL '24 hours', NOW(), %s)
                        ON CONFLICT (token) DO UPDATE SET
                            invite_link = EXCLUDED.invite_link,
                            expires_at = EXCLUDED.expires_at;
                        """,
                        (tok_str, order_id, single_use_link, tenant_id)
                    )
                    conn_tok.commit()
                    token_persisted_pg = True
            finally:
                try:
                    conn_tok.close()
                except Exception:
                    pass
        except Exception as _tok_err:
            persist_errors.append(f"pg_token_insert:{_tok_err}")
            logger.error("[CTWA FULFILLMENT] Failed recording telegram_single_use_tokens for %s: %s", order_id, _tok_err)

        # Fail-closed check: DO NOT mark FULFILLED or return SUCCESS unless BOTH order invite proof
        # AND single-use token row are durably persisted!
        if not ((order_persisted_sb or order_persisted_pg) and token_persisted_pg):
            err_summary = (
                "AMBIGUOUS_EXTERNAL_OUTCOME: Telegram invite created but durable DB persistence failed "
                f"({'; '.join(persist_errors) or 'order_or_token_not_persisted'})."
            )
            logger.critical("[CTWA FULFILLMENT CRITICAL] order=%s %s", order_id, err_summary)
            # Evict process cache so retry/reconciliation cannot mistakenly treat it as delivered.
            _ISSUED_TELEGRAM_LINKS_CACHE.pop(f"{order_id}_DELIVERED", None)
            if not claim_worker_id:
                try:
                    quarantine_onlineboost_fulfillment_outbox(
                        order_id=order_id,
                        amount=resolved_amount,
                        sku_id=meta_sku,
                        tenant_id=tenant_id,
                        canonical_tenant_id=str(order_record.get("tenant_id") or ONLINEBOOST_CANONICAL_TENANT_ID),
                        last_error=err_summary,
                    )
                except Exception as q_err:
                    logger.critical("[CTWA FULFILLMENT CRITICAL] Failed quarantining outbox for %s: %s", order_id, q_err)
            return {
                "status": "AMBIGUOUS_EXTERNAL_OUTCOME",
                "error_code": "INVITE_PERSISTENCE_FAILED_AFTER_ISSUE",
                "reconciliation_required": True,
                "order_id": order_id,
                "order_persisted": bool(order_persisted_sb or order_persisted_pg),
                "token_persisted": token_persisted_pg,
                "error": err_summary,
            }

    # 3. Susun Teks Konfirmasi Resmi Sesuai Profil SKU (kanonis 299K atau replay historis 249K)
    confirmation_message = (
        f"Selamat Kak {resolved_name}! Pembayaran sebesar Rp{amt_formatted} untuk {product_label} telah BERHASIL diverifikasi ✅\n\n"
        f"Berikut link akses eksklusif Kakak untuk bergabung ke Supergroup Praktikum: 🔗 {single_use_link}\n\n"
        f"⚠️ Penting: Tautan di atas adalah link khusus 1 kali masuk dan berlaku selama 24 jam. Jangan dibagikan ke orang lain ya Kak!\n\n"
        f"Sampai jumpa di ruang praktikum!"
    )

    # 4. Kirim Akses via WhatsApp Outbox (WABA)
    wa_result = None
    if clean_phone:
        try:
            wa_result = await cloud_api.send_whatsapp_text(
                to_phone=clean_phone,
                text=confirmation_message,
                tenant_id=tenant_id,
            )
            logger.info(f"[CTWA FULFILLMENT] Outbox message sent to {clean_phone} for Order {order_id}")
        except Exception as wa_err:
            logger.warning(f"[CTWA FULFILLMENT] WhatsApp outbox dispatch note: {wa_err}")

    # 5. Dispatch Event Meta CAPI Purchase (menjaga product_id kanonis vs historis replay)
    capi_result = None
    if clean_phone and capi_product_ids:
        try:
            capi_result = await capi_dispatcher.dispatch_purchase(
                tenant_id=tenant_id,
                phone=clean_phone,
                total_amount=float(resolved_amount),
                product_ids=capi_product_ids,
                order_id=str(order_id),
                ctwa_clid=ctwa_clid or order_record.get("ctwa_clid"),
            )
            logger.info(f"[CTWA FULFILLMENT] Meta CAPI Purchase dispatched for Order {order_id}")
        except Exception as capi_err:
            logger.warning(f"[CTWA FULFILLMENT] Meta CAPI Purchase dispatch note: {capi_err}")

    if order_id:
        _ISSUED_TELEGRAM_LINKS_CACHE[f"{order_id}_DELIVERED"] = single_use_link
        if not claim_worker_id:
            mark_onlineboost_fulfillment_outbox_fulfilled(order_id)

    return {
        "status": "SUCCESS",
        "order_id": order_id,
        "single_use_invite_link": single_use_link,
        "confirmation_message": confirmation_message,
        "buyer_name": resolved_name,
        "buyer_phone": clean_phone,
        "amount": resolved_amount,
        "wa_result": wa_result,
        "capi_result": capi_result,
    }
