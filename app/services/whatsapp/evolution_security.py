"""app/services/whatsapp/evolution_security.py
Shared security, tenant UUID authorization, server release gate,
canonical naming, webhook HMAC/secret verification, and consent/entitlement helpers
for WhatsApp Non-WABA (Evolution API / Baileys).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, Mapping, Optional, Tuple

from app.core.security.inter_service_auth import (
    ReplayGuardUnavailableError,
    enforce_tenant_boundary,
    replay_guard,
    verify_inter_service_signature,
)

logger = logging.getLogger("EVOLUTION_SECURITY")

UUID_REGEX = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

NON_WABA_CREDENTIAL_REF = "env://EVOLUTION_API_KEY"
NON_WABA_CONSENT_VERSION = "non_waba_qr_v1"
NON_WABA_QR_TTL_SECONDS = 300

_ALLOWED_EVOLUTION_TIERS = (
    "PRO",
    "PRO_SCALE",
    "ADS_PERFORMANCE",
    "SCALE",
    "TEAM_SCALE",
    "ENTERPRISE",
    "SPECIAL_GRANT",
)


def is_valid_tenant_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    return bool(UUID_REGEX.match(value.strip()))


def get_canonical_evolution_instance_name(tenant_uuid: str) -> str:
    clean = str(tenant_uuid or "").strip().lower()
    if not is_valid_tenant_uuid(clean):
        raise ValueError(f"Canonical tenant_id UUID required for Evolution instance name, got '{tenant_uuid}'")
    return f"bt_{clean}"


def is_whatsapp_non_waba_enabled() -> bool:
    """Server-side release gate: strictly defaults to False (Coming Soon)."""
    return os.getenv("WHATSAPP_NON_WABA_ENABLED", "false").strip() == "true"


def sanitize_connection_metadata(meta: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not meta or not isinstance(meta, Mapping):
        return {}
    cleaned = dict(meta)
    for forbidden_key in (
        "api_key",
        "apikey",
        "apiKey",
        "token",
        "secret",
        "evolution_api_key",
        "evolution_webhook_secret",
        "webhook_secret",
        "access_token",
    ):
        cleaned.pop(forbidden_key, None)
    return cleaned


def _get_header_ci(headers: Mapping[str, str], target: str) -> str:
    low = target.lower()
    for k, v in headers.items():
        if str(k).lower() == low:
            return str(v or "").strip()
    return ""


def verify_evolution_webhook_secret(headers: Mapping[str, str]) -> Tuple[bool, int, str, str]:
    """Fail-closed constant-time verification of dedicated EVOLUTION_WEBHOOK_SECRET.

    Never falls back to EVOLUTION_API_KEY or hardcoded defaults.
    Returns (authorized, http_status, error_code, message).
    """
    expected = (os.getenv("EVOLUTION_WEBHOOK_SECRET") or "").strip()
    if not expected:
        return (
            False,
            401,
            "WEBHOOK_SECRET_UNCONFIGURED",
            "EVOLUTION_WEBHOOK_SECRET is not configured (fail-closed).",
        )

    presented = (
        _get_header_ci(headers, "x-evolution-webhook-secret")
        or _get_header_ci(headers, "x-webhook-secret")
        or _get_header_ci(headers, "x-webhook-token")
    )
    if not presented:
        auth_val = _get_header_ci(headers, "authorization")
        if auth_val.lower().startswith("bearer "):
            presented = auth_val[7:].strip()

    if not presented:
        return (
            False,
            401,
            "WEBHOOK_SECRET_MISSING",
            "Unauthorized: Evolution webhook callback secret header missing.",
        )

    expected_digest = hashlib.sha256(expected.encode("utf-8")).digest()
    presented_digest = hashlib.sha256(presented.encode("utf-8")).digest()
    if not hmac.compare_digest(presented_digest, expected_digest):
        return (
            False,
            403,
            "WEBHOOK_SECRET_MISMATCH",
            "Forbidden: Evolution webhook callback secret mismatch.",
        )

    return (True, 200, "VERIFIED", "Verified")


def resolve_canonical_tenant_record(
    tenant_identifier: str,
    supabase_client: Any = None,
) -> Optional[Dict[str, Any]]:
    """Resolves authoritative tenant record (UUID + slug + lifecycle/tier) from Supabase/Postgres."""
    clean = str(tenant_identifier or "").strip().lower()
    if not clean:
        return None

    sb = supabase_client
    if sb is None:
        try:
            from app.services.whatsapp_service import get_supabase

            sb = get_supabase()
        except Exception:
            sb = None

    if sb is not None:
        try:
            q = sb.table("tenants").select(
                "id, slug, tier, status, subscription_status, subscription_ends_at, trial_ends_at, is_suspended, metadata"
            )
            if is_valid_tenant_uuid(clean):
                res = q.eq("id", clean).limit(1).execute()
            else:
                res = q.eq("slug", clean).limit(1).execute()
            if res and getattr(res, "data", None):
                row = res.data[0]
                if row and is_valid_tenant_uuid(str(row.get("id") or "")):
                    return dict(row)
        except Exception as sb_err:
            logger.debug(f"[EVOLUTION_SECURITY] Supabase tenant resolve fallback note: {sb_err}")

    # Direct PostgreSQL fallback
    try:
        from app.core.database import get_db_connection

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                if is_valid_tenant_uuid(clean):
                    cur.execute(
                        "SELECT id::text, slug, tier, status, metadata FROM public.tenants WHERE id = %s::uuid LIMIT 1",
                        (clean,),
                    )
                else:
                    cur.execute(
                        "SELECT id::text, slug, tier, status, metadata FROM public.tenants WHERE lower(slug) = %s LIMIT 1",
                        (clean,),
                    )
                row = cur.fetchone()
                if row and is_valid_tenant_uuid(str(row[0] or "")):
                    return {
                        "id": str(row[0]),
                        "slug": str(row[1] or ""),
                        "tier": row[2],
                        "status": row[3],
                        "metadata": row[4] if isinstance(row[4], dict) else {},
                    }
        finally:
            if conn and not conn.closed:
                conn.close()
    except Exception as pg_err:
        logger.debug(f"[EVOLUTION_SECURITY] PG tenant resolve note: {pg_err}")

    return None


def verify_internal_or_hmac_caller(
    headers: Mapping[str, str],
    target_tenant_identifier: Optional[str] = None,
    body_bytes: bytes = b"",
    supabase_client: Any = None,
) -> Tuple[bool, int, str, str, Optional[Dict[str, Any]]]:
    """Enforces internal HMAC or shared machine secret AND strict tenant UUID binding.

    Rejects unauthenticated external calls fail-closed (401/403).
    """
    sig = _get_header_ci(headers, "X-Boontrack-Signature")
    ts = _get_header_ci(headers, "X-Boontrack-Timestamp")
    auth_tenant = _get_header_ci(headers, "X-Boontrack-Tenant-Id")
    req_id = _get_header_ci(headers, "X-Boontrack-Request-Id") or _get_header_ci(headers, "X-Boontrack-Nonce")
    service_name = _get_header_ci(headers, "X-Boontrack-Service") or "inbox"

    verified_tenant_claim: Optional[str] = None
    auth_ok = False

    if sig or ts or auth_tenant:
        if not (sig and ts and auth_tenant and req_id):
            return (
                False,
                401,
                "MISSING_INTER_SERVICE_AUTH_HEADERS",
                "Missing mandatory HMAC headers (X-Boontrack-Signature, Timestamp, Tenant-Id, Request-Id).",
                None,
            )
        try:
            is_valid, reason = verify_inter_service_signature(
                signature=sig,
                timestamp=ts,
                authenticated_tenant_id=auth_tenant,
                body=body_bytes,
                request_id=req_id,
            )
        except ValueError as cfg_err:
            return (False, 401, "INTER_SERVICE_SECRET_UNCONFIGURED", str(cfg_err), None)

        if not is_valid:
            return (False, 401, "INVALID_INTER_SERVICE_SIGNATURE", reason, None)

        try:
            acquired = replay_guard.acquire_nonce(
                request_id=req_id,
                tenant_id=auth_tenant,
                service_name=service_name,
            )
        except ReplayGuardUnavailableError as rge:
            return (False, 503, "REPLAY_GUARD_UNAVAILABLE", str(rge), None)

        if not acquired:
            return (False, 401, "REPLAY_REJECTED", "Duplicate HMAC nonce rejected.", None)

        verified_tenant_claim = auth_tenant.strip().lower()
        auth_ok = True
    else:
        # Fallback: constant-time internal machine secret header
        presented_internal = _get_header_ci(headers, "x-internal-secret")
        if not presented_internal:
            bearer = _get_header_ci(headers, "authorization")
            if bearer.lower().startswith("bearer "):
                presented_internal = bearer[7:].strip()

        expected_internal = (
            os.getenv("INTERNAL_API_SECRET")
            or os.getenv("ADMIN_INTERNAL_SECRET")
            or ""
        ).strip()

        if (
            expected_internal
            and len(expected_internal) >= 16
            and presented_internal
            and hmac.compare_digest(
                hashlib.sha256(presented_internal.encode("utf-8")).digest(),
                hashlib.sha256(expected_internal.encode("utf-8")).digest(),
            )
        ):
            auth_ok = True
            header_tenant_claim = _get_header_ci(headers, "x-verified-tenant-id").lower()
            if header_tenant_claim:
                verified_tenant_claim = header_tenant_claim

    if not auth_ok:
        return (
            False,
            401,
            "UNAUTHORIZED",
            "Unauthorized: Endpoint WhatsApp Gateway memerlukan autentikasi internal terverifikasi.",
            None,
        )

    lookup_key = (target_tenant_identifier or verified_tenant_claim or "").strip().lower()
    if not lookup_key:
        return (
            False,
            400,
            "TENANT_IDENTIFIER_REQUIRED",
            "Target tenant identifier wajib diisi.",
            None,
        )

    tenant_record = resolve_canonical_tenant_record(lookup_key, supabase_client=supabase_client)
    if not tenant_record or not is_valid_tenant_uuid(str(tenant_record.get("id") or "")):
        return (
            False,
            403,
            "INVALID_TENANT_UUID",
            f"Tenant '{lookup_key}' tidak terverifikasi atau tidak memiliki tenant_id UUID yang sah.",
            None,
        )

    canonical_uuid = str(tenant_record["id"]).strip().lower()
    canonical_slug = str(tenant_record.get("slug") or "").strip().lower()

    if verified_tenant_claim and verified_tenant_claim not in (canonical_uuid, canonical_slug):
        try:
            enforce_tenant_boundary(
                authenticated_tenant_id=verified_tenant_claim,
                target_tenant_id=canonical_uuid,
                context_desc="whatsapp_gateway_operation",
            )
        except Exception:
            pass
        return (
            False,
            403,
            "TENANT_BOUNDARY_MISMATCH",
            f"Cross-tenant access forbidden: authenticated tenant '{verified_tenant_claim}' cannot act for '{canonical_uuid}'.",
            None,
        )

    return (True, 200, "VERIFIED", "Authorized", tenant_record)


def validate_tenant_entitlement_for_evolution(
    tenant_record: Mapping[str, Any],
    supabase_client: Any = None,
) -> Tuple[bool, str, str]:
    """Validates active whatsapp_engine entitlement (tier + non-expired lifecycle)."""
    if tenant_record.get("is_suspended") is True:
        return False, "TENANT_SUSPENDED", "Tenant disuspensi."

    raw_status = str(tenant_record.get("status") or "").strip().lower()
    raw_sub_status = str(tenant_record.get("subscription_status") or "").strip().lower()
    if raw_status in ("suspended", "expired", "pending_payment") or raw_sub_status in (
        "suspended",
        "expired",
        "pending_payment",
    ):
        return False, "ENTITLEMENT_EXPIRED", "Langganan tenant tidak aktif atau telah kedaluwarsa."

    meta = tenant_record.get("metadata") if isinstance(tenant_record.get("metadata"), Mapping) else {}
    features = meta.get("features") if isinstance(meta.get("features"), Mapping) else {}
    capabilities = meta.get("capabilities") if isinstance(meta.get("capabilities"), Mapping) else {}

    if features.get("whatsapp_engine") is False or capabilities.get("whatsapp_engine") is False:
        return False, "FORBIDDEN", "Fitur WhatsApp Engine dinonaktifkan pada konfigurasi tenant."

    tier_raw = str(tenant_record.get("tier") or meta.get("tier") or "").upper().strip()
    tier_allowed = (
        features.get("whatsapp_engine") is True
        or capabilities.get("whatsapp_engine") is True
        or any(tok in tier_raw for tok in _ALLOWED_EVOLUTION_TIERS)
    )
    if not tier_allowed:
        return (
            False,
            "FORBIDDEN",
            "Fitur WhatsApp Engine eksklusif untuk paket Ads Performance atau Team Scale.",
        )

    # B09: Strict ISO expiry timestamp validation (malformed expiry MUST fail closed)
    iso_ts_re = re.compile(
        r"^\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$",
        re.IGNORECASE,
    )

    def _parse_strict_iso(raw_val: Any) -> Tuple[bool, Optional[datetime]]:
        if raw_val is None:
            return True, None
        s = str(raw_val).strip()
        if not s:
            return True, None
        if not iso_ts_re.match(s):
            return False, None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return True, dt
        except Exception:
            return False, None

    now_dt = datetime.now(timezone.utc)
    sub_meta = meta.get("subscription") if isinstance(meta.get("subscription"), Mapping) else {}
    expiry_candidates = [
        tenant_record.get("subscription_ends_at"),
        meta.get("subscription_ends_at"),
        tenant_record.get("trial_ends_at"),
        meta.get("trial_ends_at"),
        sub_meta.get("valid_until"),
    ]

    parsed_end_dt: Optional[datetime] = None
    for candidate in expiry_candidates:
        valid_ts, dt_val = _parse_strict_iso(candidate)
        if not valid_ts:
            return (
                False,
                "ENTITLEMENT_EXPIRY_MALFORMED",
                "Format tanggal kedaluwarsa langganan tidak valid (fail-closed).",
            )
        if dt_val is not None and parsed_end_dt is None:
            parsed_end_dt = dt_val

    if parsed_end_dt is not None and parsed_end_dt <= now_dt:
        # Check shop_subscriptions table before rejecting
        active_found = False
        if supabase_client is not None:
            try:
                s_res = (
                    supabase_client.table("shop_subscriptions")
                    .select("status, expires_at")
                    .eq("tenant_id", str(tenant_record.get("id")))
                    .eq("status", "ACTIVE")
                    .order("expires_at", desc=True)
                    .limit(1)
                    .execute()
                )
                if s_res and getattr(s_res, "data", None):
                    exp_ok, exp_dt = _parse_strict_iso(s_res.data[0].get("expires_at"))
                    if exp_ok and exp_dt is not None and exp_dt > now_dt:
                        active_found = True
            except Exception:
                active_found = False
        if not active_found:
            return False, "ENTITLEMENT_EXPIRED", "Masa aktif paket langganan tenant telah berakhir."

    return True, "ENTITLED", "Active entitlement verified."


def has_valid_non_waba_consent(tenant_uuid: str, supabase_client: Any = None) -> bool:
    # B09: Canonical audit log proof (`public.whatsapp_consent_audit_logs`) is MANDATORY.
    # Never fall back to mutable `whatsapp_connections.consent_*` columns.
    if not is_valid_tenant_uuid(tenant_uuid):
        return False

    sb = supabase_client
    if sb is None:
        try:
            from app.services.whatsapp_service import get_supabase

            sb = get_supabase()
        except Exception:
            sb = None

    if sb is None:
        return False

    try:
        audit_res = (
            sb.table("whatsapp_consent_audit_logs")
            .select("id, consent_version, accepted_at")
            .eq("tenant_id", tenant_uuid)
            .eq("consent_version", NON_WABA_CONSENT_VERSION)
            .order("accepted_at", desc=True)
            .limit(1)
            .execute()
        )
        if audit_res and getattr(audit_res, "data", None):
            row = audit_res.data[0]
            accepted_raw = row.get("accepted_at") if isinstance(row, Mapping) else None
            version_raw = row.get("consent_version") if isinstance(row, Mapping) else None
            if version_raw != NON_WABA_CONSENT_VERSION or not accepted_raw:
                return False
            dt = datetime.fromisoformat(str(accepted_raw).strip().replace("Z", "+00:00"))
            if dt is not None:
                return True
    except Exception as audit_err:
        logger.debug(f"[EVOLUTION_SECURITY] Consent audit lookup fail-closed: {audit_err}")
        return False

    return False
def resolve_canonical_evolution_webhook_config(
    instance_name: str,
) -> Tuple[bool, str, str, Optional[Dict[str, Any]]]:
    # B03: Fail-closed Evolution callback URL & dedicated EVOLUTION_WEBHOOK_SECRET resolver.
    from urllib.parse import urlparse

    clean_instance = str(instance_name or "").strip()
    webhook_secret = (os.getenv("EVOLUTION_WEBHOOK_SECRET") or "").strip()
    evo_api_key = (
        os.getenv("EVOLUTION_API_KEY")
        or os.getenv("AUTHENTICATION_API_KEY")
        or os.getenv("WA_GATEWAY_INTERNAL_API_KEY")
        or ""
    ).strip()

    if not webhook_secret:
        return (
            False,
            "WEBHOOK_SECRET_UNCONFIGURED",
            "EVOLUTION_WEBHOOK_SECRET wajib dikonfigurasi sebelum membuat instance Evolution (fail-closed).",
            None,
        )

    if evo_api_key and webhook_secret == evo_api_key:
        return (
            False,
            "WEBHOOK_SECRET_MATCHES_API_KEY",
            "EVOLUTION_WEBHOOK_SECRET tidak boleh sama dengan EVOLUTION_API_KEY (fail-closed).",
            None,
        )

    raw_base = (
        os.getenv("BOONTRACK_INBOX_PUBLIC_URL")
        or os.getenv("INBOX_WEBHOOK_URL")
        or os.getenv("NEXT_PUBLIC_APP_URL")
        or os.getenv("APP_URL")
        or ""
    ).strip().rstrip("/")

    if not raw_base:
        return (
            False,
            "WEBHOOK_CALLBACK_URL_UNCONFIGURED",
            "BOONTRACK_INBOX_PUBLIC_URL / INBOX_WEBHOOK_URL wajib dikonfigurasi sebelum membuat instance Evolution (fail-closed).",
            None,
        )

    parsed = urlparse(raw_base)
    host = (parsed.hostname or "").lower()
    is_local_http = parsed.scheme == "http" and (
        host in ("localhost", "127.0.0.1") or host.endswith(".local") or host.endswith(".test")
    )
    if (parsed.scheme != "https" and not is_local_http) or not host:
        return (
            False,
            "WEBHOOK_CALLBACK_URL_INVALID",
            "Callback URL Evolution harus berupa URL HTTPS yang valid (fail-closed).",
            None,
        )

    webhook_cfg: Dict[str, Any] = {
        "enabled": True,
        "url": f"{raw_base}/api/v1/whatsapp/webhook/evolution/{clean_instance}",
        "byEvents": False,
        "base64": True,
        "headers": {"x-evolution-webhook-secret": webhook_secret},
        "events": ["MESSAGES_UPSERT", "CONNECTION_UPDATE", "QRCODE_UPDATED"],
    }
    return (True, "VERIFIED", "Canonical Evolution webhook config verified.", webhook_cfg)
