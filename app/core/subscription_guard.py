"""
app/core/subscription_guard.py
Centralized subscription guard & Contract C evaluator for multi-tenant isolation.
Zero Hardcoding Policy: Dynamically inspects PostgreSQL / Supabase tenant & entitlement tables.
"""

from __future__ import annotations

import logging
import math
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Mapping, Optional

from fastapi import HTTPException, status

logger = logging.getLogger("SUBSCRIPTION_GUARD")

DEFAULT_GRACE_PERIOD_HOURS = 72
FREE_FOREVER_PLAN_CODE = "SHOP_FREE_FOREVER"

SUBSCRIPTION_MUTATION_RESTRICTED_PAYLOAD = {
    "error": "SUBSCRIPTION_REQUIRED",
    "message": "Masa aktif paket/trial telah berakhir. Toko dalam mode baca-saja. Silakan lakukan upgrade langganan.",
}

_PAID_PLAN_ALIASES: Dict[str, str] = {
    "CHECKOUT_LITE": "CHECKOUT_LITE",
    "LITE": "CHECKOUT_LITE",
    "STARTER": "SHOP_STARTER_GROWTH_BUNDLE",
    "SOLO": "SHOP_STARTER_GROWTH_BUNDLE",
    "GROWTH": "SHOP_STARTER_GROWTH_BUNDLE",
    "SHOP_STARTER_GROWTH_BUNDLE": "SHOP_STARTER_GROWTH_BUNDLE",
    "PRO_SCALE": "SHOP_ADS_PERFORMANCE",
    "PROSCALE": "SHOP_ADS_PERFORMANCE",
    "ADS_PERF": "SHOP_ADS_PERFORMANCE",
    "ADS_PERFORMANCE": "SHOP_ADS_PERFORMANCE",
    "SHOP_ADS_PERFORMANCE": "SHOP_ADS_PERFORMANCE",
    "TEAM_SCALE": "TEAM_SCALE",
    "TEAM": "TEAM_SCALE",
    "ENTERPRISE": "TEAM_SCALE",
    "SCALE": "TEAM_SCALE",
}

_FREE_PLAN_ALIASES = {"", "FREE", "SHOP_FREE_FOREVER", "FREE_FOREVER", "NONE", "NULL"}


def get_grace_period_hours(environ: Optional[Mapping[str, str]] = None) -> int:
    """Resolve configurable grace period duration in hours (default 72h / 3 days)."""
    env = environ if environ is not None else os.environ
    for key in ("SAAS_SUBSCRIPTION_GRACE_PERIOD_HOURS", "SAAS_BILLING_GRACE_PERIOD_HOURS"):
        raw = str(env.get(key, "")).strip()
        if raw:
            try:
                hours = int(raw)
                if hours >= 0:
                    return hours
            except ValueError:
                logger.warning(f"Invalid {key}='{raw}'; using default {DEFAULT_GRACE_PERIOD_HOURS}h")

    raw_days = str(env.get("SAAS_GRACE_PERIOD_DAYS", "")).strip()
    if raw_days:
        try:
            days = int(raw_days)
            if days >= 0:
                return days * 24
        except ValueError:
            logger.warning(f"Invalid SAAS_GRACE_PERIOD_DAYS='{raw_days}'; using default {DEFAULT_GRACE_PERIOD_HOURS}h")

    return DEFAULT_GRACE_PERIOD_HOURS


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
        return dt_val.astimezone(timezone.utc)
    try:
        s = str(dt_val).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception as exc:
        logger.debug(f"Failed to parse datetime '{dt_val}': {exc}")
        return None


def _normalize_plan_code(raw_plan: Any, *, default: str = FREE_FOREVER_PLAN_CODE) -> str:
    clean = str(raw_plan or "").strip().upper().replace("-", "_").replace(" ", "_")
    if clean in _FREE_PLAN_ALIASES:
        return default
    if clean in ("SOLO_TRIAL", "TRIAL"):
        return "SOLO_TRIAL"
    return _PAID_PLAN_ALIASES.get(clean, clean)


def _plan_code_to_legacy_tier(plan_code: str) -> str:
    clean = str(plan_code or "").strip().upper()
    if clean in ("FREE", FREE_FOREVER_PLAN_CODE):
        return "FREE"
    if clean in ("TEAM_SCALE", "ENTERPRISE"):
        return "ENTERPRISE"
    if clean in ("SHOP_ADS_PERFORMANCE", "ADS_PERF", "PRO_SCALE"):
        return "PRO_SCALE"
    if clean in ("SHOP_STARTER_GROWTH_BUNDLE", "SOLO", "STARTER"):
        return "STARTER"
    return clean or "FREE"


def _resolve_origin_entitlement(
    tenant_row: Mapping[str, Any],
    billing_entitlements: Optional[Mapping[str, Any]] = None,
) -> tuple[str, str, Optional[datetime], list[str]]:
    """Determine (entitlement_source, origin_plan_code, period_ends_at, active_keys).

    Separates origin entitlement source (PAID | TRIAL | GRANTED | FREE_DEFAULT)
    from effective status evaluation.
    """
    meta = tenant_row.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    t_status = str(tenant_row.get("status") or "active").strip().lower()
    meta_sub_status = str(meta.get("subscription_status") or "").strip().lower()
    sub_obj = meta.get("subscription") if isinstance(meta.get("subscription"), dict) else {}
    raw_tier = (
        meta.get("plan_code")
        or tenant_row.get("tier")
        or meta.get("tier")
        or meta.get("plan_tier")
        or ""
    )
    explicit_source = str(
        meta.get("entitlement_source") or sub_obj.get("entitlement_source") or ""
    ).strip().upper()

    active_keys: list[str] = []
    if billing_entitlements:
        active_keys = list(billing_entitlements.get("active_entitlement_keys") or [])

    # 1. GRANTED (explicit grant metadata or explicit GRANTED source)
    is_special_grant = bool(
        explicit_source == "GRANTED"
        or sub_obj.get("type") == "granted"
        or sub_obj.get("subscription_type") == "granted"
        or sub_obj.get("billing_cycle") == "grant"
        or meta.get("subscription_type") == "granted"
        or sub_obj.get("is_grant") is True
    )
    if is_special_grant:
        grant_plan = _normalize_plan_code(
            sub_obj.get("plan_code") or raw_tier,
            default="TEAM_SCALE",
        )
        grant_end = _parse_iso_datetime(
            sub_obj.get("ends_at")
            or tenant_row.get("subscription_ends_at")
            or meta.get("subscription_ends_at")
            or tenant_row.get("trial_ends_at")
            or meta.get("trial_ends_at")
        )
        return "GRANTED", grant_plan, grant_end, active_keys

    # 2. Authoritative Core billing entitlement events / shop_subscriptions (PAID)
    if billing_entitlements:
        paid_plan = billing_entitlements.get("latest_paid_plan_code") or billing_entitlements.get("legacy_plan_id")
        paid_until = _parse_iso_datetime(
            billing_entitlements.get("latest_paid_valid_until")
            or billing_entitlements.get("legacy_period_end")
        )
        if paid_plan and str(paid_plan).strip().upper() not in _FREE_PLAN_ALIASES:
            return (
                "PAID",
                _normalize_plan_code(paid_plan, default=FREE_FOREVER_PLAN_CODE),
                paid_until,
                active_keys,
            )

    # 3. TRIAL indicators
    trial_ends_at = _parse_iso_datetime(
        tenant_row.get("trial_ends_at") or meta.get("trial_ends_at")
    )
    sub_ends_at = _parse_iso_datetime(
        tenant_row.get("subscription_ends_at") or meta.get("subscription_ends_at")
    )
    is_trial = bool(
        explicit_source == "TRIAL"
        or t_status == "trial"
        or meta_sub_status == "trial"
        or meta.get("is_trial")
        or str(raw_tier).strip().upper() in ("SOLO_TRIAL", "TRIAL")
    )
    if is_trial:
        trial_plan = _normalize_plan_code(raw_tier, default="SOLO_TRIAL")
        return "TRIAL", trial_plan, trial_ends_at or sub_ends_at, active_keys

    # 4. Paid tier configured on tenant row
    clean_raw_tier = str(raw_tier or "").strip().upper().replace("-", "_").replace(" ", "_")
    if explicit_source == "PAID" or (clean_raw_tier and clean_raw_tier not in _FREE_PLAN_ALIASES):
        # If there is a trial_ends_at but no subscription_ends_at and tier is STARTER/FREE,
        # treat as TRIAL when trial_ends_at is the sole period timestamp and explicit_source != PAID.
        if explicit_source != "PAID" and trial_ends_at is not None and sub_ends_at is None:
            return "TRIAL", _normalize_plan_code(raw_tier, default="SOLO_TRIAL"), trial_ends_at, active_keys
        return (
            "PAID",
            _normalize_plan_code(raw_tier, default="SHOP_STARTER_GROWTH_BUNDLE"),
            sub_ends_at,
            active_keys,
        )

    # 5. If trial_ends_at is present even with FREE/empty tier
    if trial_ends_at is not None:
        return "TRIAL", "SOLO_TRIAL", trial_ends_at, active_keys

    # 6. FREE_DEFAULT
    return "FREE_DEFAULT", FREE_FOREVER_PLAN_CODE, None, active_keys


def evaluate_subscription_status(
    tenant_row: Mapping[str, Any],
    *,
    billing_entitlements: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    grace_period_hours: Optional[int] = None,
    product: str = "SHOP",
) -> Dict[str, Any]:
    """Authoritative Contract C evaluator.

    Evaluates:
    - entitlement_source: PAID | TRIAL | GRANTED | FREE_DEFAULT (preserved during GRACE_PERIOD)
    - subscription_status: ACTIVE | GRACE_PERIOD | FREE_FOREVER_FALLBACK | SUSPENDED
    - renewal_reminder: H-3 | H-1 | GRACE | NONE
    - grace_period_started_at & grace_period_ends_at
    - automatic fallback to SHOP_FREE_FOREVER / FREE_FOREVER_FALLBACK / FREE_DEFAULT after grace
    """
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    grace_hours = get_grace_period_hours() if grace_period_hours is None else max(0, int(grace_period_hours))

    meta = tenant_row.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    t_status = str(tenant_row.get("status") or "active").strip().lower()
    meta_sub_status = str(meta.get("subscription_status") or "").strip().lower()
    is_active = tenant_row.get("is_active") is not False

    origin_source, origin_plan_code, period_ends_at, active_keys = _resolve_origin_entitlement(
        tenant_row,
        billing_entitlements=billing_entitlements,
    )

    tenant_id = str(tenant_row.get("id")) if tenant_row.get("id") is not None else None
    tenant_slug = str(tenant_row.get("slug") or "").strip().lower()
    trial_ends_raw = tenant_row.get("trial_ends_at") or meta.get("trial_ends_at")
    sub_ends_raw = tenant_row.get("subscription_ends_at") or meta.get("subscription_ends_at")

    def _iso(val: Any) -> Optional[str]:
        if val is None:
            return None
        parsed = _parse_iso_datetime(val)
        return parsed.isoformat() if parsed else str(val)

    # Explicit administrative suspension / tenant deactivation
    if t_status == "suspended" or meta_sub_status == "suspended" or not is_active:
        reason = "Status toko non-aktif." if not is_active else "Toko sedang disuspensi."
        return {
            "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "tenant_slug": tenant_slug,
            "product": product,
            "tier": _plan_code_to_legacy_tier(origin_plan_code),
            "is_active": is_active,
            "status": t_status,
            "entitlement_source": origin_source,
            "subscription_status": "SUSPENDED",
            "effective_plan_code": origin_plan_code,
            "origin_plan_code": origin_plan_code,
            "is_suspended": True,
            "reason": reason,
            "grace_period_hours": grace_hours,
            "grace_period_started_at": None,
            "grace_period_ends_at": None,
            "period_ends_at": period_ends_at.isoformat() if period_ends_at else None,
            "trial_ends_at": _iso(trial_ends_raw),
            "subscription_ends_at": _iso(sub_ends_raw),
            "renewal_reminder": "NONE",
            "days_remaining": 0,
            "hours_remaining": 0,
            "evaluated_at": current_utc.isoformat(),
            "active_entitlement_keys": active_keys,
            "metadata": meta,
        }

    # Native Free Forever
    if origin_source == "FREE_DEFAULT":
        return {
            "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "tenant_slug": tenant_slug,
            "product": product,
            "tier": "FREE",
            "is_active": is_active,
            "status": t_status,
            "entitlement_source": "FREE_DEFAULT",
            "subscription_status": "ACTIVE",
            "effective_plan_code": FREE_FOREVER_PLAN_CODE,
            "origin_plan_code": FREE_FOREVER_PLAN_CODE,
            "is_suspended": False,
            "reason": None,
            "grace_period_hours": grace_hours,
            "grace_period_started_at": None,
            "grace_period_ends_at": None,
            "period_ends_at": None,
            "trial_ends_at": _iso(trial_ends_raw),
            "subscription_ends_at": _iso(sub_ends_raw),
            "renewal_reminder": "NONE",
            "days_remaining": None,
            "hours_remaining": None,
            "evaluated_at": current_utc.isoformat(),
            "active_entitlement_keys": active_keys,
            "metadata": meta,
        }

    # PAID / TRIAL / GRANTED without an end timestamp
    if period_ends_at is None:
        if t_status == "expired" or meta_sub_status == "expired":
            return {
                "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
                "tenant_id": tenant_id,
                "slug": tenant_slug,
                "tenant_slug": tenant_slug,
                "product": product,
                "tier": "FREE",
                "is_active": is_active,
                "status": t_status,
                "entitlement_source": "FREE_DEFAULT",
                "subscription_status": "FREE_FOREVER_FALLBACK",
                "effective_plan_code": FREE_FOREVER_PLAN_CODE,
                "origin_plan_code": origin_plan_code,
                "is_suspended": False,
                "reason": "Masa aktif paket telah berakhir; akun beralih ke Free Forever (maksimal 5 produk aktif).",
                "grace_period_hours": grace_hours,
                "grace_period_started_at": None,
                "grace_period_ends_at": None,
                "period_ends_at": None,
                "trial_ends_at": _iso(trial_ends_raw),
                "subscription_ends_at": _iso(sub_ends_raw),
                "renewal_reminder": "NONE",
                "days_remaining": 0,
                "hours_remaining": 0,
                "evaluated_at": current_utc.isoformat(),
                "active_entitlement_keys": active_keys,
                "metadata": meta,
            }

        return {
            "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "tenant_slug": tenant_slug,
            "product": product,
            "tier": _plan_code_to_legacy_tier(origin_plan_code),
            "is_active": is_active,
            "status": t_status,
            "entitlement_source": origin_source,
            "subscription_status": "ACTIVE",
            "effective_plan_code": origin_plan_code,
            "origin_plan_code": origin_plan_code,
            "is_suspended": False,
            "reason": None,
            "grace_period_hours": grace_hours,
            "grace_period_started_at": None,
            "grace_period_ends_at": None,
            "period_ends_at": None,
            "trial_ends_at": _iso(trial_ends_raw),
            "subscription_ends_at": _iso(sub_ends_raw),
            "renewal_reminder": "NONE",
            "days_remaining": None,
            "hours_remaining": None,
            "evaluated_at": current_utc.isoformat(),
            "active_entitlement_keys": active_keys,
            "metadata": meta,
        }

    # Time-bounded PAID / TRIAL / GRANTED evaluation
    grace_end = period_ends_at + timedelta(hours=grace_hours)

    if current_utc < period_ends_at:
        remaining_seconds = max(0.0, (period_ends_at - current_utc).total_seconds())
        hours_remaining = max(0, int(math.ceil(remaining_seconds / 3600.0)))
        days_remaining = max(0, int(remaining_seconds // 86400))

        if 48 * 3600 < remaining_seconds <= 72 * 3600:
            reminder = "H-3"
        elif 0 < remaining_seconds <= 24 * 3600:
            reminder = "H-1"
        else:
            reminder = "NONE"

        return {
            "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "tenant_slug": tenant_slug,
            "product": product,
            "tier": _plan_code_to_legacy_tier(origin_plan_code),
            "is_active": is_active,
            "status": t_status,
            "entitlement_source": origin_source,
            "subscription_status": "ACTIVE",
            "effective_plan_code": origin_plan_code,
            "origin_plan_code": origin_plan_code,
            "is_suspended": False,
            "reason": None,
            "grace_period_hours": grace_hours,
            "grace_period_started_at": None,
            "grace_period_ends_at": None,
            "period_ends_at": period_ends_at.isoformat(),
            "trial_ends_at": _iso(trial_ends_raw),
            "subscription_ends_at": _iso(sub_ends_raw),
            "renewal_reminder": reminder,
            "days_remaining": days_remaining,
            "hours_remaining": hours_remaining,
            "evaluated_at": current_utc.isoformat(),
            "active_entitlement_keys": active_keys,
            "metadata": meta,
        }

    if current_utc < grace_end:
        grace_remaining_seconds = max(0.0, (grace_end - current_utc).total_seconds())
        hours_remaining = max(0, int(math.ceil(grace_remaining_seconds / 3600.0)))
        days_remaining = max(0, int(grace_remaining_seconds // 86400))

        return {
            "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
            "tenant_id": tenant_id,
            "slug": tenant_slug,
            "tenant_slug": tenant_slug,
            "product": product,
            "tier": _plan_code_to_legacy_tier(origin_plan_code),
            "is_active": is_active,
            "status": t_status,
            "entitlement_source": origin_source,
            "subscription_status": "GRACE_PERIOD",
            "effective_plan_code": origin_plan_code,
            "origin_plan_code": origin_plan_code,
            "is_suspended": False,
            "reason": "Langganan memasuki masa tenggang (grace period). Segera perpanjang sebelum turun ke Free Forever.",
            "grace_period_hours": grace_hours,
            "grace_period_started_at": period_ends_at.isoformat(),
            "grace_period_ends_at": grace_end.isoformat(),
            "period_ends_at": period_ends_at.isoformat(),
            "trial_ends_at": _iso(trial_ends_raw),
            "subscription_ends_at": _iso(sub_ends_raw),
            "renewal_reminder": "GRACE",
            "days_remaining": days_remaining,
            "hours_remaining": hours_remaining,
            "evaluated_at": current_utc.isoformat(),
            "active_entitlement_keys": active_keys,
            "metadata": meta,
        }

    # Past grace period -> Automatic Free Forever Fallback (no history deletion, no blanket 403)
    return {
        "canonical_tenant_id": tenant_id if _is_valid_uuid(tenant_id) else None,
        "tenant_id": tenant_id,
        "slug": tenant_slug,
        "tenant_slug": tenant_slug,
        "product": product,
        "tier": "FREE",
        "is_active": is_active,
        "status": t_status,
        "entitlement_source": "FREE_DEFAULT",
        "subscription_status": "FREE_FOREVER_FALLBACK",
        "effective_plan_code": FREE_FOREVER_PLAN_CODE,
        "origin_plan_code": origin_plan_code,
        "is_suspended": False,
        "reason": "Masa tenggang berakhir; akun otomatis beralih ke paket Free Forever (maksimal 5 produk aktif).",
        "grace_period_hours": grace_hours,
        "grace_period_started_at": period_ends_at.isoformat(),
        "grace_period_ends_at": grace_end.isoformat(),
        "period_ends_at": period_ends_at.isoformat(),
        "trial_ends_at": _iso(trial_ends_raw),
        "subscription_ends_at": _iso(sub_ends_raw),
        "renewal_reminder": "NONE",
        "days_remaining": 0,
        "hours_remaining": 0,
        "evaluated_at": current_utc.isoformat(),
        "active_entitlement_keys": active_keys,
        "metadata": meta,
    }


def get_tenant_subscription_state(
    slug_or_id: str,
    *,
    now: Optional[datetime] = None,
    repository: Optional[Any] = None,
    supabase_client: Optional[Any] = None,
    grace_period_hours: Optional[int] = None,
    allow_synthetic_fallback: bool = True,
) -> Dict[str, Any]:
    """
    Queries PostgreSQL / Supabase 'tenants' & SaaS billing entitlements and determines
    authoritative Contract C subscription state for the tenant.

    ``allow_synthetic_fallback=False`` (used by the authenticated billing read endpoints outside
    dev/test) forbids the in-memory ``onboarding_service`` registry and the permissive default,
    which can contain process-local random tenant UUIDs. In that mode an unreachable
    authoritative source yields ``{"unavailable": True}`` so callers fail closed.
    """
    clean_target = str(slug_or_id or "").strip().lower()
    if not clean_target:
        return {
            "is_suspended": True,
            "subscription_status": "SUSPENDED",
            "entitlement_source": "FREE_DEFAULT",
            "effective_plan_code": FREE_FOREVER_PLAN_CODE,
            "renewal_reminder": "NONE",
            "reason": "Tenant identifier is empty.",
        }

    # 1. Try PostgreSQL SaaSBillingRepository if available / passed (unless caller injected supabase_client)
    if supabase_client is None or repository is not None:
        try:
            if repository is None:
                from app.services.saas_billing_repository import SaaSBillingRepository
                repo = SaaSBillingRepository()
            else:
                repo = repository
            if hasattr(repo, "get_tenant_subscription_status"):
                pg_state = repo.get_tenant_subscription_status(
                    tenant_slug_or_id=clean_target,
                    now=now,
                    grace_period_hours=grace_period_hours,
                )
                if pg_state:
                    return pg_state
        except Exception as pg_exc:
            logger.warning(f"PostgreSQL subscription status lookup unavailable for '{clean_target}': {pg_exc}")

    # 2. Try Supabase client fallback
    supabase = supabase_client
    if supabase is None:
        try:
            from app.services.whatsapp_service import get_supabase
            supabase = get_supabase()
        except Exception as e:
            logger.warning(f"Could not initialize Supabase in subscription guard: {e}")
            supabase = None

    if supabase is not None:
        try:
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
            if data and len(data) > 0:
                return evaluate_subscription_status(
                    data[0],
                    now=now,
                    grace_period_hours=grace_period_hours,
                )
            return {
                "is_suspended": False,
                "not_found": True,
                "subscription_status": "unknown",
                "entitlement_source": "FREE_DEFAULT",
                "effective_plan_code": FREE_FOREVER_PLAN_CODE,
                "renewal_reminder": "NONE",
                "reason": "Tenant not found.",
            }
        except Exception as exc:
            logger.debug(f"Supabase subscription status check note for {clean_target}: {exc}")

    if not allow_synthetic_fallback:
        return {
            "unavailable": True,
            "subscription_status": "unavailable",
            "entitlement_source": "FREE_DEFAULT",
            "effective_plan_code": FREE_FOREVER_PLAN_CODE,
            "renewal_reminder": "NONE",
            "reason": "Authoritative tenant source unavailable.",
        }

    # 3. In-memory onboarding_service registry fallback (used in offline/unit tests)
    try:
        from app.services.onboarding_service import onboarding_service
        t_row = onboarding_service._tenants_by_slug.get(clean_target)
        if not t_row and _is_valid_uuid(clean_target):
            for candidate in onboarding_service._tenants_by_slug.values():
                if str(candidate.get("id", "")).strip().lower() == clean_target:
                    t_row = candidate
                    break
        if isinstance(t_row, Mapping):
            return evaluate_subscription_status(
                t_row,
                now=now,
                grace_period_hours=grace_period_hours,
            )
    except Exception as mem_exc:
        logger.debug(f"In-memory tenant lookup note for {clean_target}: {mem_exc}")

    # 4. Permissive fallback when DB unavailable
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return {
        "tenant_slug": clean_target,
        "slug": clean_target,
        "tier": "FREE",
        "is_active": True,
        "is_suspended": False,
        "entitlement_source": "FREE_DEFAULT",
        "subscription_status": "ACTIVE",
        "effective_plan_code": FREE_FOREVER_PLAN_CODE,
        "renewal_reminder": "NONE",
        "grace_period_hours": get_grace_period_hours() if grace_period_hours is None else grace_period_hours,
        "grace_period_started_at": None,
        "grace_period_ends_at": None,
        "days_remaining": None,
        "hours_remaining": None,
        "evaluated_at": current_utc.isoformat(),
        "reason": None,
    }


# Service-layer camelCase alias required by Contract C
getTenantSubscriptionStatus = get_tenant_subscription_state


def assert_tenant_subscription_active(slug_or_id: str) -> Dict[str, Any]:
    """
    Guards execution against suspended/disabled tenants.
    GRACE_PERIOD and FREE_FOREVER_FALLBACK remain operational (bounded by Contract D quotas).
    Raises HTTP 403 Forbidden with exact mandatory payload if tenant is suspended/missing.
    """
    state = get_tenant_subscription_state(slug_or_id)
    sub_status = str(state.get("subscription_status") or "").strip().upper()
    if state.get("is_suspended") or sub_status in ("SUSPENDED", "EXPIRED"):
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
    Guards mutation endpoints (POST/PUT/PATCH/DELETE) against explicitly suspended tenants.
    Tenants in GRACE_PERIOD or FREE_FOREVER_FALLBACK are allowed to operate within Contract D
    Free Forever quota limits instead of receiving a blanket 403 block.
    """
    state = get_tenant_subscription_state(slug_or_id)
    sub_status = str(state.get("subscription_status") or "").strip().upper()
    if state.get("is_suspended") or sub_status in ("SUSPENDED", "EXPIRED"):
        logger.warning(
            f"[MUTATION GUARD REJECTED] Tenant '{slug_or_id}' blocked from mutation: {state.get('reason')}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SUBSCRIPTION_MUTATION_RESTRICTED_PAYLOAD,
        )
    return state
