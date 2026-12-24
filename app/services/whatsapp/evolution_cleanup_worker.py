"""app/services/whatsapp/evolution_cleanup_worker.py
Lifecycle-Aware Compare-and-Set Auto-Cleanup Worker for Expired PENDING_QR Evolution Instances.

Guarantees:
1. NEVER deletes instances based solely on `created_at` age.
2. Uses explicit lease/lock (`cleanup_lease_owner`, `cleanup_lease_until`) to prevent concurrent workers
   from deleting the same row.
3. Enforces atomic Compare-and-Set (CAS) preconditions at BOTH claim and finalize steps:
   - status == 'PENDING_QR'
   - is_connected == False
   - connected_at IS NULL
   - qr_expires_at <= now()
4. If an instance flips to `CONNECTED` (`open`) or sets `connected_at` before cleanup finalization,
   cleanup MUST abort safely and NEVER delete or downgrade the active session.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx

logger = logging.getLogger("EVOLUTION_CLEANUP_WORKER")

_cleanup_worker_task: Optional[asyncio.Task] = None

_SCHEMA_MISSING_COOLDOWN_SECONDS = 3600
_LIFECYCLE_COLUMNS = (
    "qr_expires_at",
    "connected_at",
    "cleanup_lease_until",
    "cleanup_lease_owner",
)
_schema_missing_warned: bool = False
_schema_missing_backoff_until: Optional[datetime] = None
_rpc_missing_warned: bool = False
_rpc_missing_backoff_until: Optional[datetime] = None


def reset_cleanup_worker_schema_cache() -> None:
    """Resets module-level schema/RPC degradation flags (intended for tests)."""
    global _schema_missing_warned, _schema_missing_backoff_until
    global _rpc_missing_warned, _rpc_missing_backoff_until
    _schema_missing_warned = False
    _schema_missing_backoff_until = None
    _rpc_missing_warned = False
    _rpc_missing_backoff_until = None


def _extract_error_text_and_code(exc: Exception) -> tuple[str, str]:
    code = str(getattr(exc, "code", "") or getattr(exc, "pgcode", "") or "").strip().lower()
    parts = [
        str(exc),
        str(getattr(exc, "message", "") or ""),
        str(getattr(exc, "details", "") or ""),
        str(getattr(exc, "hint", "") or ""),
    ]
    return " ".join(parts).lower(), code


def _is_missing_rpc_error(exc: Exception) -> bool:
    text, code = _extract_error_text_and_code(exc)
    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        resp = getattr(exc, "response", None)
        status_code = getattr(resp, "status_code", None)
    if code in ("pgrst202", "42883"):
        return True
    if status_code == 404 and (
        "fn_claim_expired_pending_qr_connections" in text
        or "fn_finalize_expired_pending_qr_cleanup" in text
        or "/rpc/" in text
    ):
        return True
    return (
        "pgrst202" in text
        or "42883" in text
        or "could not find the function" in text
        or (
            "fn_claim_expired_pending_qr_connections" in text
            and ("404" in text or "not found" in text)
        )
        or (
            "fn_finalize_expired_pending_qr_cleanup" in text
            and ("404" in text or "not found" in text)
        )
    )


def _is_missing_lifecycle_column_error(exc: Exception) -> bool:
    text, code = _extract_error_text_and_code(exc)
    has_lifecycle_col = any(col in text for col in _LIFECYCLE_COLUMNS)
    if code in ("42703", "pgrst204") and (has_lifecycle_col or "whatsapp_connections" in text):
        return True
    return (
        ("42703" in text or "pgrst204" in text or "does not exist" in text or "could not find the" in text)
        and has_lifecycle_col
    )


def _degraded_schema_missing_result(
    err: Exception,
    *,
    is_background_default: bool,
    now: datetime,
) -> Dict[str, Any]:
    global _schema_missing_warned, _schema_missing_backoff_until
    if is_background_default:
        _schema_missing_backoff_until = now + timedelta(seconds=_SCHEMA_MISSING_COOLDOWN_SECONDS)
        if not _schema_missing_warned:
            _schema_missing_warned = True
            logger.warning(
                "[EVO CLEANUP] Degraded cleanly: whatsapp_connections lifecycle columns "
                "not yet present in database schema (skipping cleanup retries for %ss, 0 rows deleted): %s",
                _SCHEMA_MISSING_COOLDOWN_SECONDS,
                err,
            )
    else:
        logger.warning(
            "[EVO CLEANUP] Degraded cleanly: whatsapp_connections lifecycle columns "
            "not yet present in database schema (0 rows deleted): %s",
            err,
        )
    return {
        "claimed": 0,
        "cleaned": 0,
        "aborted_cas": 0,
        "errors": 0,
        "mode": "DEGRADED_SCHEMA_MISSING",
        "skipped_reason": "WHATSAPP_CONNECTIONS_LIFECYCLE_COLUMNS_MISSING",
    }


def _parse_iso_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except Exception:
        return None


async def run_pending_qr_cleanup_cycle(
    supabase_client: Any = None,
    evolution_base_url: Optional[str] = None,
    evolution_api_key: Optional[str] = None,
    now_dt: Optional[datetime] = None,
    lease_owner: Optional[str] = None,
    lease_seconds: int = 120,
    batch_size: int = 25,
    http_client: Any = None,
    post_cas_barrier: Any = None,
) -> Dict[str, Any]:
    """Executes one idempotent lease-locked Compare-and-Set cleanup cycle for expired PENDING_QR rows."""
    global _schema_missing_warned, _schema_missing_backoff_until
    global _rpc_missing_warned, _rpc_missing_backoff_until
    now = now_dt or datetime.now(timezone.utc)
    owner = lease_owner or f"worker:{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
    lease_until = (now + timedelta(seconds=max(15, min(lease_seconds, 900)))).isoformat()
    now_iso = now.isoformat()

    is_background_default = supabase_client is None
    if is_background_default and _schema_missing_backoff_until is not None and now < _schema_missing_backoff_until:
        return {
            "claimed": 0,
            "cleaned": 0,
            "aborted_cas": 0,
            "errors": 0,
            "mode": "DEGRADED_SCHEMA_MISSING",
            "skipped_reason": "WHATSAPP_CONNECTIONS_LIFECYCLE_COLUMNS_MISSING",
        }

    sb = supabase_client
    if sb is None:
        try:
            from app.services.whatsapp_service import get_supabase

            sb = get_supabase()
        except Exception:
            sb = None

    if sb is None:
        return {
            "claimed": 0,
            "cleaned": 0,
            "aborted_cas": 0,
            "errors": 0,
            "reason": "SUPABASE_UNAVAILABLE",
        }

    evo_url = (
        evolution_base_url
        if evolution_base_url is not None
        else (os.getenv("EVOLUTION_API_URL") or os.getenv("WA_GATEWAY_BASE_URL") or "")
    ).rstrip("/")
    evo_key = (
        evolution_api_key
        if evolution_api_key is not None
        else (
            os.getenv("EVOLUTION_API_KEY")
            or os.getenv("AUTHENTICATION_API_KEY")
            or os.getenv("WA_GATEWAY_INTERNAL_API_KEY")
            or ""
        )
    ).strip()

    # Phase 1: Candidate discovery & Lease Claim (ONLY expired PENDING_QR with connected_at IS NULL)
    claimed_rows: List[Dict[str, Any]] = []
    used_rpc = False
    skip_rpc = is_background_default and _rpc_missing_backoff_until is not None and now < _rpc_missing_backoff_until
    if not skip_rpc:
        try:
            rpc_res = sb.rpc(
                "fn_claim_expired_pending_qr_connections",
                {
                    "p_lease_owner": owner,
                    "p_lease_seconds": lease_seconds,
                    "p_batch_size": batch_size,
                },
            ).execute()
            if rpc_res is not None and isinstance(getattr(rpc_res, "data", None), list):
                claimed_rows = list(rpc_res.data)
                used_rpc = True
                if is_background_default:
                    _rpc_missing_warned = False
                    _rpc_missing_backoff_until = None
                    _schema_missing_warned = False
                    _schema_missing_backoff_until = None
        except Exception as rpc_err:
            used_rpc = False
            if is_background_default and _is_missing_rpc_error(rpc_err):
                _rpc_missing_backoff_until = now + timedelta(seconds=_SCHEMA_MISSING_COOLDOWN_SECONDS)
                if not _rpc_missing_warned:
                    _rpc_missing_warned = True
                    logger.warning(
                        "[EVO CLEANUP] RPC fn_claim_expired_pending_qr_connections missing; "
                        "backing off RPC probe for %ss and checking table fallback: %s",
                        _SCHEMA_MISSING_COOLDOWN_SECONDS,
                        rpc_err,
                    )

    if not used_rpc:
        try:
            cand_res = (
                sb.table("whatsapp_connections")
                .select(
                    "id, tenant_id, tenant_slug, instance_name, status, is_connected, "
                    "qr_expires_at, connected_at, cleanup_lease_until, cleanup_lease_owner"
                )
                .eq("provider", "EVOLUTION")
                .eq("status", "PENDING_QR")
                .eq("is_connected", False)
                .is_("connected_at", "null")
                .lte("qr_expires_at", now_iso)
                .limit(batch_size)
                .execute()
            )
            candidates = list(getattr(cand_res, "data", None) or [])
            if is_background_default:
                _schema_missing_warned = False
                _schema_missing_backoff_until = None
        except Exception as query_err:
            if _is_missing_lifecycle_column_error(query_err):
                return _degraded_schema_missing_result(
                    query_err,
                    is_background_default=is_background_default,
                    now=now,
                )
            logger.error(f"[EVO CLEANUP] Failed querying expired PENDING_QR candidates: {query_err}")
            return {"claimed": 0, "cleaned": 0, "aborted_cas": 0, "errors": 1}

        for row in candidates:
            row_id = row.get("id")
            if not row_id:
                continue
            existing_lease = _parse_iso_dt(row.get("cleanup_lease_until"))
            if existing_lease and existing_lease > now and row.get("cleanup_lease_owner") != owner:
                continue

            # Conditional Lease Claim (CAS): ONLY if still PENDING_QR, connected_at IS NULL, is_connected == False
            try:
                claim_res = (
                    sb.table("whatsapp_connections")
                    .update(
                        {
                            "cleanup_lease_owner": owner,
                            "cleanup_lease_until": lease_until,
                            "updated_at": now_iso,
                        }
                    )
                    .eq("id", row_id)
                    .eq("status", "PENDING_QR")
                    .eq("is_connected", False)
                    .is_("connected_at", "null")
                    .execute()
                )
                claimed_data = list(getattr(claim_res, "data", None) or [])
                if claimed_data:
                    claimed_rows.extend(claimed_data)
            except Exception as claim_err:
                if _is_missing_lifecycle_column_error(claim_err):
                    return _degraded_schema_missing_result(
                        claim_err,
                        is_background_default=is_background_default,
                        now=now,
                    )
                logger.warning(f"[EVO CLEANUP] Lease claim skipped for row {row_id}: {claim_err}")

    cleaned = 0
    aborted_cas = 0
    errors = 0

    for row in claimed_rows:
        row_id = row.get("id")
        instance_name = str(row.get("instance_name") or "").strip()

        # Phase 2: Re-verify state BEFORE issuing any destructive Evolution API delete
        try:
            fresh_res = (
                sb.table("whatsapp_connections")
                .select("id, status, is_connected, connected_at, qr_expires_at, cleanup_lease_owner")
                .eq("id", row_id)
                .limit(1)
                .execute()
            )
            fresh_rows = list(getattr(fresh_res, "data", None) or [])
            if fresh_rows:
                fresh = fresh_rows[0]
                fresh_status = str(fresh.get("status") or "").upper()
                fresh_connected_at = fresh.get("connected_at")
                fresh_is_connected = bool(fresh.get("is_connected"))
                fresh_lease_owner = fresh.get("cleanup_lease_owner")
                fresh_qr_exp = _parse_iso_dt(fresh.get("qr_expires_at"))

                if (
                    fresh_status in ("CONNECTED", "OPEN")
                    or fresh_status != "PENDING_QR"
                    or fresh_is_connected
                    or fresh_connected_at is not None
                    or fresh_lease_owner != owner
                    or (fresh_qr_exp and fresh_qr_exp > now)
                ):
                    logger.info(
                        f"[EVO CLEANUP CAS ABORT] Skip deleting '{instance_name}': "
                        f"status={fresh_status}, connected_at={fresh_connected_at}, lease_owner={fresh_lease_owner}"
                    )
                    aborted_cas += 1
                    continue
        except Exception as recheck_err:
            if _is_missing_lifecycle_column_error(recheck_err):
                return _degraded_schema_missing_result(
                    recheck_err,
                    is_background_default=is_background_default,
                    now=now,
                )
            logger.warning(f"[EVO CLEANUP] Fresh re-check failed for '{instance_name}': {recheck_err}")
            errors += 1
            continue

        # Phase 2.5 (B04 Anti-TOCTOU Fence A): Check live provider connectionState BEFORE remote DELETE
        if evo_url and evo_key and instance_name:
            try:
                state_res = None
                if http_client is not None:
                    if hasattr(http_client, "get"):
                        state_res = await http_client.get(
                            f"{evo_url}/instance/connectionState/{instance_name}",
                            headers={"apikey": evo_key},
                        )
                else:
                    async with httpx.AsyncClient(timeout=8.0) as client:
                        state_res = await client.get(
                            f"{evo_url}/instance/connectionState/{instance_name}",
                            headers={"apikey": evo_key},
                        )
                if state_res is not None and getattr(state_res, "status_code", 0) == 200:
                    state_data = state_res.json() if hasattr(state_res, "json") else {}
                    live_state = str(
                        (state_data.get("instance") or {}).get("state")
                        or state_data.get("state")
                        or state_data.get("connectionStatus")
                        or ""
                    ).strip().lower()
                    if live_state in ("open", "connected"):
                        logger.info(
                            f"[EVO CLEANUP B04 LIVE FENCE ABORT] Provider reports '{instance_name}' is '{live_state}'. Refusing remote DELETE."
                        )
                        aborted_cas += 1
                        continue
            except Exception as live_err:
                logger.warning(f"[EVO CLEANUP B04] Live state fence check failed for '{instance_name}': {live_err}")
                errors += 1
                continue

        # Phase 3 (B04 Anti-TOCTOU Fence B): Atomic DB CAS transition (PENDING_QR -> EXPIRED)
        # strictly BEFORE issuing destructive remote DELETE so concurrent connect/webhook flips abort safely.
        fenced = False
        if used_rpc:
            try:
                fin_res = sb.rpc(
                    "fn_finalize_expired_pending_qr_cleanup",
                    {
                        "p_connection_id": row_id,
                        "p_lease_owner": owner,
                        "p_next_status": "EXPIRED",
                    },
                ).execute()
                fenced = bool(getattr(fin_res, "data", False))
            except Exception as rpc_fin_err:
                logger.warning(f"[EVO CLEANUP B04] Pre-delete RPC fence failed for '{instance_name}': {rpc_fin_err}")
                fenced = False
        else:
            try:
                fence_res = (
                    sb.table("whatsapp_connections")
                    .update(
                        {
                            "status": "EXPIRED",
                            "is_connected": False,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    .eq("id", row_id)
                    .eq("cleanup_lease_owner", owner)
                    .eq("status", "PENDING_QR")
                    .eq("is_connected", False)
                    .is_("connected_at", "null")
                    .lte("qr_expires_at", now_iso)
                    .execute()
                )
                fence_data = list(getattr(fence_res, "data", None) or [])
                fenced = len(fence_data) == 1
            except Exception as fence_err:
                if _is_missing_lifecycle_column_error(fence_err):
                    return _degraded_schema_missing_result(
                        fence_err,
                        is_background_default=is_background_default,
                        now=now,
                    )
                logger.warning(f"[EVO CLEANUP B04] Pre-delete CAS fence failed for '{instance_name}': {fence_err}")
                fenced = False

        if not fenced:
            logger.info(
                f"[EVO CLEANUP B04 CAS FENCE ABORT] Pre-delete DB fence lost for '{instance_name}'. Skipping remote DELETE."
            )
            aborted_cas += 1
            continue

        # Optional deterministic barrier hook placed strictly AFTER CAS and BEFORE any post-CAS action
        # (used by B04 race tests to simulate connection flipping to 'open' / CONNECTED right after CAS).
        if post_cas_barrier is not None:
            barrier_res = post_cas_barrier(dict(row))
            if asyncio.iscoroutine(barrier_res):
                await barrier_res

        # Phase 4 (B04 Soft-Expire / Deferred Cleanup):
        # Evolution API v2 does NOT support atomic conditional DELETE with fencing tokens.
        # To eliminate the CAS-to-DELETE TOCTOU race (where a user scans QR right after CAS),
        # this worker NEVER issues immediate remote DELETE /instance/delete/{instance_name}.
        # The DB row is safely soft-expired to EXPIRED; if the user scans QR concurrently,
        # Inbox CONNECTION_UPDATE ('open') seamlessly promotes the row back to CONNECTED without
        # any active session ever being destroyed remotely.
        logger.info(
            f"[EVO CLEANUP B04 SOFT-EXPIRE] Row '{instance_name}' soft-expired to EXPIRED (deferred remote cleanup; 0 remote DELETE issued)."
        )

        # Phase 5: Release cleanup lease ONLY if row is still EXPIRED & held by this owner (never touches CONNECTED)
        if not used_rpc:
            try:
                (
                    sb.table("whatsapp_connections")
                    .update(
                        {
                            "cleanup_lease_until": None,
                            "cleanup_lease_owner": None,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    .eq("id", row_id)
                    .eq("cleanup_lease_owner", owner)
                    .eq("status", "EXPIRED")
                    .eq("is_connected", False)
                    .is_("connected_at", "null")
                    .execute()
                )
            except Exception as rel_err:
                logger.debug(f"[EVO CLEANUP] Post-soft-expire lease release note for '{instance_name}': {rel_err}")

        cleaned += 1

    return {
        "claimed": len(claimed_rows),
        "cleaned": cleaned,
        "remote_deleted": 0,
        "mode": "SOFT_EXPIRE_DEFERRED",
        "aborted_cas": aborted_cas,
        "errors": errors,
        "lease_owner": owner,
    }


async def _evolution_cleanup_loop(interval_seconds: int = 60) -> None:
    while True:
        try:
            await run_pending_qr_cleanup_cycle()
        except Exception as exc:
            logger.warning(f"[EVO CLEANUP LOOP] Cycle error: {exc}")
        await asyncio.sleep(max(30, interval_seconds))


def start_evolution_cleanup_worker(interval_seconds: int = 60) -> Optional[asyncio.Task]:
    global _cleanup_worker_task
    if _cleanup_worker_task is not None and not _cleanup_worker_task.done():
        return _cleanup_worker_task
    try:
        loop = asyncio.get_running_loop()
        _cleanup_worker_task = loop.create_task(_evolution_cleanup_loop(interval_seconds=interval_seconds))
        logger.info("[EVO CLEANUP] Started CAS PENDING_QR cleanup worker (5-minute TTL).")
        return _cleanup_worker_task
    except RuntimeError:
        return None
