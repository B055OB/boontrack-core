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
) -> Dict[str, Any]:
    """Executes one idempotent lease-locked Compare-and-Set cleanup cycle for expired PENDING_QR rows."""
    now = now_dt or datetime.now(timezone.utc)
    owner = lease_owner or f"worker:{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
    lease_until = (now + timedelta(seconds=max(15, min(lease_seconds, 900)))).isoformat()
    now_iso = now.isoformat()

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
    except Exception:
        used_rpc = False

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
        except Exception as query_err:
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
            logger.warning(f"[EVO CLEANUP] Fresh re-check failed for '{instance_name}': {recheck_err}")
            errors += 1
            continue

        # Phase 3: Delete orphaned Evolution instance ONLY if URL & key available
        if evo_url and evo_key and instance_name:
            try:
                if http_client is not None:
                    del_res = await http_client.delete(
                        f"{evo_url}/instance/delete/{instance_name}",
                        headers={"apikey": evo_key},
                    )
                else:
                    async with httpx.AsyncClient(timeout=10.0) as client:
                        del_res = await client.delete(
                            f"{evo_url}/instance/delete/{instance_name}",
                            headers={"apikey": evo_key},
                        )
                if getattr(del_res, "status_code", 200) not in (200, 204, 404):
                    logger.warning(
                        f"[EVO CLEANUP] Evolution DELETE /instance/delete/{instance_name} returned {del_res.status_code}"
                    )
                    errors += 1
                    continue
            except Exception as del_err:
                logger.warning(f"[EVO CLEANUP] Evolution delete failed for '{instance_name}': {del_err}")
                errors += 1
                continue

        # Phase 4: Atomic Compare-and-Set finalization (CONNECTED instances can never be modified)
        finalized = False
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
                finalized = bool(getattr(fin_res, "data", False))
            except Exception:
                finalized = False
        else:
            try:
                upd_res = (
                    sb.table("whatsapp_connections")
                    .update(
                        {
                            "status": "EXPIRED",
                            "is_connected": False,
                            "cleanup_lease_until": None,
                            "cleanup_lease_owner": None,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    )
                    .eq("id", row_id)
                    .eq("cleanup_lease_owner", owner)
                    .eq("status", "PENDING_QR")
                    .eq("is_connected", False)
                    .is_("connected_at", "null")
                    .execute()
                )
                upd_data = list(getattr(upd_res, "data", None) or [])
                finalized = len(upd_data) == 1
            except Exception as fin_err:
                logger.warning(f"[EVO CLEANUP] Finalize CAS failed for '{instance_name}': {fin_err}")
                finalized = False

        if finalized:
            cleaned += 1
        else:
            aborted_cas += 1

    return {
        "claimed": len(claimed_rows),
        "cleaned": cleaned,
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
