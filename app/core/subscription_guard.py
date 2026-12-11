"""
app/core/subscription_guard.py
Centralized subscription guard for multi-tenant isolation and write-protection.
Zero Hardcoding Policy: Dynamically inspects Supabase tenants table.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Dict, Any, Optional, Tuple
from fastapi import HTTPException, status

import uuid

logger = logging.getLogger("SUBSCRIPTION_GUARD")

SUBSCRIPTION_MUTATION_RESTRICTED_PAYLOAD = {
    "error": "SUBSCRIPTION_REQUIRED",
    "message": "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan.",
}


def _is_valid_uuid(val: Any) -> bool:
    try:
        uuid.UUID(str(val).strip())
        return True
    except (ValueError, AttributeError, TypeError):
        return False


def _parse_iso_datetime(dt_val: Any) -> Optional[datetime]:
    if not dt_val:
        return None
    if isinstance(dt_val, datetime):
        if dt_val.tzinfo is None:
            return dt_val.replace(tzinfo=timezone.utc)
        return dt_val
    try:
        s = str(dt_val).strip()
        # Handle trailing Z or offsets
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception as exc:
        logger.debug(f"Failed to parse datetime '{dt_val}': {exc}")
        return None


def _fetch_tenant_row_from_postgres(clean_target: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """
    Fallback query directly against PostgreSQL `public.tenants` when Supabase HTTP client
    is unavailable or fails. Uses `to_jsonb(t)` so optional columns (e.g. trial_ends_at)
    work across both minimal test schemas and full production schemas.

    Returns (row_dict_or_none, query_succeeded).
    """
    conn = None
    try:
        from app.core.database import get_db_connection
        conn = get_db_connection()
        with conn.cursor() as cur:
            if _is_valid_uuid(clean_target):
                cur.execute(
                    """
                    SELECT to_jsonb(t)
                    FROM public.tenants t
                    WHERE t.id::text = %s OR lower(t.slug) = %s
                    LIMIT 1;
                    """,
                    (clean_target, clean_target),
                )
            else:
                cur.execute(
                    """
                    SELECT to_jsonb(t)
                    FROM public.tenants t
                    WHERE lower(t.slug) = %s
                    LIMIT 1;
                    """,
                    (clean_target,),
                )
            row = cur.fetchone()
            if not row or row[0] is None:
                return None, True
            payload = row[0]
            if isinstance(payload, str):
                payload = json.loads(payload)
            if isinstance(payload, dict):
                return payload, True
            return None, False
    except Exception as pg_err:
        logger.warning(f"PostgreSQL fallback query failed in subscription guard for {clean_target}: {pg_err}")
        return None, False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _evaluate_tenant_subscription_row(t_row: Dict[str, Any]) -> Dict[str, Any]:
    """Evaluates a `public.tenants` row dict into normalized subscription state."""
    t_status = str(t_row.get("status") or "active").strip().lower()
    is_active = t_row.get("is_active") is not False
    meta = t_row.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    meta_sub_status = str(meta.get("subscription_status") or "").strip().lower()

    # Check Special Grant
    sub_obj = meta.get("subscription") if isinstance(meta.get("subscription"), dict) else {}
    is_special_grant = bool(
        sub_obj.get("type") == "granted"
        or sub_obj.get("subscription_type") == "granted"
        or sub_obj.get("billing_cycle") == "grant"
        or meta.get("subscription_type") == "granted"
        or sub_obj.get("is_grant") is True
    )

    if is_special_grant:
        return {
            "tenant_id": t_row.get("id"),
            "slug": t_row.get("slug"),
            "tier": t_row.get("tier"),
            "is_active": is_active,
            "status": t_status,
            "subscription_status": "active",
            "is_suspended": False,
            "reason": None,
            "trial_ends_at": t_row.get("trial_ends_at") or meta.get("trial_ends_at"),
            "subscription_ends_at": t_row.get("subscription_ends_at") or meta.get("subscription_ends_at"),
            "metadata": meta,
        }

    now = datetime.now(timezone.utc)
    is_suspended = False
    reason = None

    # 1. Explicit status check
    if t_status in ["expired", "suspended"] or meta_sub_status in ["expired", "suspended"]:
        is_suspended = True
        reason = "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan."

    # 2. Deactivated tenant
    elif not is_active:
        is_suspended = True
        reason = "Status toko non-aktif."

    # 3. Check trial expiration
    else:
        is_trial = (
            t_status == "trial"
            or meta_sub_status == "trial"
            or bool(meta.get("is_trial"))
            or bool(t_row.get("trial_ends_at"))
            or bool(meta.get("trial_ends_at"))
        )
        trial_ends_at = _parse_iso_datetime(t_row.get("trial_ends_at") or meta.get("trial_ends_at"))
        sub_ends_at = _parse_iso_datetime(t_row.get("subscription_ends_at") or meta.get("subscription_ends_at"))

        if is_trial and trial_ends_at:
            if now > trial_ends_at:
                if not sub_ends_at or now > sub_ends_at:
                    is_suspended = True
                    reason = "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan."

        if not is_suspended and sub_ends_at:
            if now > sub_ends_at:
                is_suspended = True
                reason = "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan."

    resolved_status = "expired" if is_suspended else (meta_sub_status or t_status or "active")

    return {
        "tenant_id": t_row.get("id"),
        "slug": t_row.get("slug"),
        "tier": t_row.get("tier"),
        "is_active": is_active,
        "status": t_status,
        "subscription_status": resolved_status,
        "is_suspended": is_suspended,
        "reason": reason,
        "trial_ends_at": t_row.get("trial_ends_at") or meta.get("trial_ends_at"),
        "subscription_ends_at": t_row.get("subscription_ends_at") or meta.get("subscription_ends_at"),
        "metadata": meta,
    }


def _resolve_non_prod_test_fixture_subscription(clean_target: str) -> Optional[Dict[str, Any]]:
    """
    In non-production environments ONLY, allows explicit in-memory test fixtures
    (`_test_tenants_registry` or active `_merchant_memberships`) to satisfy
    subscription checks when no row exists in Supabase/PostgreSQL.
    Never consulted in production.
    """
    try:
        from app.routes.media_routes import is_production_environment
        if is_production_environment():
            return None
    except Exception:
        return None

    try:
        from app.api.deps import _test_tenants_registry
        for key, t_data in _test_tenants_registry.items():
            if str(key).strip().lower() == clean_target:
                is_active = bool(t_data.get("is_active", True))
                return {
                    "tenant_id": t_data.get("id") or clean_target,
                    "slug": t_data.get("slug") or clean_target,
                    "tier": t_data.get("tier") or "STARTER",
                    "is_active": is_active,
                    "status": "active" if is_active else "suspended",
                    "subscription_status": "active" if is_active else "suspended",
                    "is_suspended": not is_active,
                    "reason": None if is_active else "Status toko non-aktif.",
                }
    except Exception:
        pass

    try:
        from app.routes.media_routes import _merchant_memberships
        for (_, t_id), mem in _merchant_memberships.items():
            if str(t_id).strip().lower() == clean_target and mem.get("is_active", True):
                return {
                    "tenant_id": clean_target,
                    "slug": clean_target,
                    "tier": "STARTER",
                    "is_active": True,
                    "status": "active",
                    "subscription_status": "active",
                    "is_suspended": False,
                    "reason": None,
                }
    except Exception:
        pass

    return None


def get_tenant_subscription_state(slug_or_id: str) -> Dict[str, Any]:
    """
    Queries Supabase 'tenants' table (with PostgreSQL fallback) and determines
    whether the tenant is active or suspended/expired.
    Strictly fail-closed if both Supabase and PostgreSQL fail or tenant is not found.
    """
    clean_target = str(slug_or_id or "").strip().lower()
    if not clean_target:
        return {
            "is_suspended": True,
            "subscription_status": "suspended",
            "reason": "Tenant identifier is empty.",
        }

    try:
        from app.services.whatsapp_service import get_supabase
        supabase = get_supabase()
    except Exception as e:
        logger.warning(f"Could not initialize Supabase in subscription guard: {e}")
        supabase = None

    if supabase:
        try:
            # Query tenants table by slug or id safely without Postgres UUID cast error
            if _is_valid_uuid(clean_target):
                query = (
                    supabase.from_("tenants")
                    .select("id, slug, tier, is_active, status, subscription_ends_at, trial_ends_at, metadata")
                    .eq("id", clean_target)
                )
            else:
                query = (
                    supabase.from_("tenants")
                    .select("id, slug, tier, is_active, status, subscription_ends_at, trial_ends_at, metadata")
                    .eq("slug", clean_target)
                )
            res = query.limit(1).execute()
            data = res.data if res else None
            if not data or len(data) == 0:
                fixture_state = _resolve_non_prod_test_fixture_subscription(clean_target)
                if fixture_state is not None:
                    return fixture_state
                return {
                    "is_suspended": True,
                    "not_found": True,
                    "subscription_status": "suspended",
                    "reason": "Tenant not found.",
                }
            return _evaluate_tenant_subscription_row(data[0])
        except Exception as exc:
            logger.warning(
                f"Supabase subscription lookup failed for {clean_target} ({exc}); falling back to PostgreSQL."
            )

    # Fallback: direct PostgreSQL query against public.tenants
    t_row, pg_ok = _fetch_tenant_row_from_postgres(clean_target)
    if not pg_ok:
        fixture_state = _resolve_non_prod_test_fixture_subscription(clean_target)
        if fixture_state is not None:
            return fixture_state
        return {
            "is_suspended": True,
            "subscription_status": "suspended",
            "reason": "Layanan verifikasi langganan tidak tersedia (fail-closed).",
        }
    if not t_row:
        fixture_state = _resolve_non_prod_test_fixture_subscription(clean_target)
        if fixture_state is not None:
            return fixture_state
        return {
            "is_suspended": True,
            "not_found": True,
            "subscription_status": "suspended",
            "reason": "Tenant not found.",
        }
    return _evaluate_tenant_subscription_row(t_row)


def assert_tenant_subscription_active(slug_or_id: str) -> Dict[str, Any]:
    """
    Guards execution against expired or suspended tenants.
    Raises HTTP 403 Forbidden with exact mandatory payload if subscription is not active.
    """
    state = get_tenant_subscription_state(slug_or_id)
    if state.get("is_suspended") or state.get("subscription_status") in ["expired", "suspended"]:
        logger.warning(
            f"[SUBSCRIPTION GUARD REJECTED] Tenant '{slug_or_id}' blocked from execution: {state.get('reason')}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SUBSCRIPTION_MUTATION_RESTRICTED_PAYLOAD,
        )
    return state


def assert_tenant_mutation_allowed(slug_or_id: str) -> Dict[str, Any]:
    """
    Guards mutation endpoints (POST/PUT/PATCH/DELETE) against expired/suspended tenants.
    Enforces read-only mode for tenants whose trial has expired or subscription suspended.
    Raises HTTP 403 Forbidden with exact payload required by Acceptance Criteria:
    {"error": "SUBSCRIPTION_REQUIRED", "message": "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan."}
    """
    state = get_tenant_subscription_state(slug_or_id)
    if state.get("is_suspended") or state.get("subscription_status") in ["expired", "suspended"]:
        logger.warning(
            f"[MUTATION GUARD REJECTED] Tenant '{slug_or_id}' blocked from mutation: {state.get('reason')}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SUBSCRIPTION_MUTATION_RESTRICTED_PAYLOAD,
        )
    return state
