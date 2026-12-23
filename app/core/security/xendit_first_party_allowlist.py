"""app/core/security/xendit_first_party_allowlist.py
Fail-closed server-side allowlist validator for first-party Xendit Dynamic QRIS.

Canonical environment variables (zero fallback to NODE_ENV, APP_ENV, or defaults):
- BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON
- BOONTRACK_DEPLOYMENT_ENV

Security invariants:
1. Zero hardcoded tenant UUIDs, credential profile IDs, provider account IDs, or secrets.
2. Strict JSON schema v1 validation with unknown-key rejection (blocks secrets in allowlist JSON).
3. Exact case-sensitive environment parity between JSON `environment` and BOONTRACK_DEPLOYMENT_ENV.
4. Strict canonical hyphenated UUID validation on `canonical_tenant_id` (rejects literal slugs).
5. Duplicate entry detection fails closed for the entire allowlist configuration.
6. Exact match across all 6 identity/routing fields plus DB credential profile re-validation
   (`ACTIVE`, `XENDIT`, matching `environment`, matching `canonical_tenant_id`).
7. Never logs raw allowlist JSON, API keys, secrets, or callback tokens.
"""

from __future__ import annotations

from dataclasses import dataclass
import hmac
import json
import logging
import os
import re
from typing import Any, FrozenSet, Mapping, Optional, Tuple
import uuid

from app.services.payment.base import PaymentAuthorizationError

logger = logging.getLogger("XENDIT_FIRST_PARTY_ALLOWLIST")

ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON: str = "BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON"
ENV_DEPLOYMENT_ENV: str = "BOONTRACK_DEPLOYMENT_ENV"

ALLOWLIST_SCHEMA_VERSION: int = 1
ALLOWED_PROVIDER: str = "XENDIT"
ALLOWED_CHANNEL: str = "DYNAMIC_QRIS"

ERROR_CODE_NOT_AUTHORIZED: str = "XENDIT_FIRST_PARTY_NOT_AUTHORIZED"

_REQUIRED_ROOT_KEYS: FrozenSet[str] = frozenset({"schema_version", "environment", "entries"})
_REQUIRED_ENTRY_KEYS: FrozenSet[str] = frozenset(
    {
        "provider",
        "purpose",
        "channel",
        "canonical_tenant_id",
        "credential_profile_id",
        "expected_provider_account_id",
        "merchant_display_name",
    }
)
_UUID_HYPHEN_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ENV_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_FORBIDDEN_SECRET_KEYS: FrozenSet[str] = frozenset(
    {
        "secret",
        "secret_key",
        "api_key",
        "server_key",
        "callback_token",
        "verification_token",
        "xendit_secret_key",
        "client_secret",
        "private_key",
        "secret_value",
        "password",
    }
)


class XenditFirstPartyAllowlistError(PaymentAuthorizationError):
    """Fail-closed authorization error raised when first-party Xendit Dynamic QRIS is denied."""

    def __init__(
        self,
        message: str,
        *,
        reason: str,
        error_code: str = ERROR_CODE_NOT_AUTHORIZED,
        http_status: int = 403,
    ) -> None:
        super().__init__(message=message, error_code=error_code, http_status=http_status)
        self.reason = reason


@dataclass(frozen=True)
class XenditFirstPartyAllowlistEntry:
    """Validated immutable allowlist entry for a single first-party Xendit Dynamic QRIS binding."""

    provider: str
    purpose: str
    channel: str
    canonical_tenant_id: str
    credential_profile_id: str
    expected_provider_account_id: str
    merchant_display_name: str


@dataclass(frozen=True)
class XenditFirstPartyAllowlistConfig:
    """Validated immutable allowlist configuration loaded strictly from server env."""

    schema_version: int
    environment: str
    entries: Tuple[XenditFirstPartyAllowlistEntry, ...]


def _parse_canonical_uuid(value: Any, *, field_name: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise XenditFirstPartyAllowlistError(
            f"Allowlist field '{field_name}' must be a canonical UUID string.",
            reason="INVALID_CANONICAL_TENANT_ID",
        )
    if not _UUID_HYPHEN_RE.fullmatch(value):
        raise XenditFirstPartyAllowlistError(
            f"Allowlist field '{field_name}' must be a valid hyphenated UUID (slugs rejected).",
            reason="INVALID_CANONICAL_TENANT_ID",
        )
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError) as exc:
        raise XenditFirstPartyAllowlistError(
            f"Allowlist field '{field_name}' is not a valid UUID.",
            reason="INVALID_CANONICAL_TENANT_ID",
        ) from exc
    return str(parsed).lower()


def _require_non_empty_exact_str(value: Any, *, field_name: str, reason: str = "INVALID_ALLOWLIST_ENTRY") -> str:
    if type(value) is not str or not value or value != value.strip():
        raise XenditFirstPartyAllowlistError(
            f"Field '{field_name}' must be a non-empty string without surrounding whitespace.",
            reason=reason,
        )
    return value


def _reject_secret_keys(mapping: Mapping[str, Any], *, context: str) -> None:
    for key in mapping.keys():
        if type(key) is str and key.strip().lower() in _FORBIDDEN_SECRET_KEYS:
            raise XenditFirstPartyAllowlistError(
                f"Secret-bearing field is strictly prohibited in {context}.",
                reason="SECRET_FIELD_FORBIDDEN_IN_ALLOWLIST",
            )


def get_strict_deployment_env(environ: Optional[Mapping[str, str]] = None) -> str:
    """Reads BOONTRACK_DEPLOYMENT_ENV strictly without fallback to NODE_ENV/APP_ENV/defaults."""
    env = environ if environ is not None else os.environ
    raw_env = env.get(ENV_DEPLOYMENT_ENV)
    if type(raw_env) is not str or not raw_env or raw_env != raw_env.strip():
        raise XenditFirstPartyAllowlistError(
            f"{ENV_DEPLOYMENT_ENV} must be explicitly configured (fail-closed).",
            reason="DEPLOYMENT_ENV_MISSING_OR_INVALID",
        )
    if not _ENV_TOKEN_RE.fullmatch(raw_env):
        raise XenditFirstPartyAllowlistError(
            f"{ENV_DEPLOYMENT_ENV} must be a strict lowercase environment identifier.",
            reason="DEPLOYMENT_ENV_MISSING_OR_INVALID",
        )
    return raw_env


def load_xendit_first_party_allowlist(
    environ: Optional[Mapping[str, str]] = None,
) -> XenditFirstPartyAllowlistConfig:
    """Loads and validates the v1 first-party Xendit Dynamic QRIS allowlist strictly from env."""
    env = environ if environ is not None else os.environ
    deployment_env = get_strict_deployment_env(env)

    raw_json = env.get(ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON)
    if type(raw_json) is not str or not raw_json.strip():
        raise XenditFirstPartyAllowlistError(
            f"{ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON} is missing or empty (fail-closed).",
            reason="ALLOWLIST_ENV_MISSING_OR_EMPTY",
        )

    try:
        parsed = json.loads(raw_json)
    except (ValueError, TypeError) as exc:
        raise XenditFirstPartyAllowlistError(
            f"{ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON} contains invalid JSON.",
            reason="ALLOWLIST_JSON_INVALID",
        ) from exc

    if type(parsed) is not dict:
        raise XenditFirstPartyAllowlistError(
            "Allowlist JSON root must be an object.",
            reason="ALLOWLIST_SCHEMA_INVALID",
        )

    _reject_secret_keys(parsed, context="allowlist JSON root")
    root_keys = set(parsed.keys())
    if root_keys != _REQUIRED_ROOT_KEYS:
        raise XenditFirstPartyAllowlistError(
            "Allowlist JSON root must contain exactly schema_version, environment, and entries.",
            reason="ALLOWLIST_SCHEMA_INVALID",
        )

    schema_version = parsed["schema_version"]
    if type(schema_version) is not int or schema_version != ALLOWLIST_SCHEMA_VERSION:
        raise XenditFirstPartyAllowlistError(
            f"Allowlist schema_version must be integer {ALLOWLIST_SCHEMA_VERSION}.",
            reason="ALLOWLIST_SCHEMA_VERSION_INVALID",
        )

    json_env = parsed["environment"]
    if type(json_env) is not str or not json_env or json_env != json_env.strip():
        raise XenditFirstPartyAllowlistError(
            "Allowlist JSON environment must be a non-empty strict string.",
            reason="ALLOWLIST_ENVIRONMENT_INVALID",
        )
    if (json_env.lower() == "production" or deployment_env.lower() == "production") and (
        json_env != "production" or deployment_env != "production"
    ):
        raise XenditFirstPartyAllowlistError(
            "Allowlist production environment requires exact BOONTRACK_DEPLOYMENT_ENV='production' "
            "and JSON environment='production'.",
            reason="ALLOWLIST_ENVIRONMENT_MISMATCH",
        )
    if not hmac.compare_digest(json_env, deployment_env):
        raise XenditFirstPartyAllowlistError(
            "Allowlist JSON environment does not match BOONTRACK_DEPLOYMENT_ENV.",
            reason="ALLOWLIST_ENVIRONMENT_MISMATCH",
        )

    raw_entries = parsed["entries"]
    if type(raw_entries) is not list or len(raw_entries) == 0:
        raise XenditFirstPartyAllowlistError(
            "Allowlist entries must be a non-empty list.",
            reason="ALLOWLIST_ENTRIES_EMPTY_OR_INVALID",
        )

    validated_entries = []
    seen_purpose_tenant = set()
    seen_purpose_profile = set()
    seen_purpose_account = set()

    for idx, raw_entry in enumerate(raw_entries):
        if type(raw_entry) is not dict:
            raise XenditFirstPartyAllowlistError(
                f"Allowlist entry at index {idx} must be an object.",
                reason="INVALID_ALLOWLIST_ENTRY",
            )
        _reject_secret_keys(raw_entry, context=f"allowlist entry[{idx}]")
        if set(raw_entry.keys()) != _REQUIRED_ENTRY_KEYS:
            raise XenditFirstPartyAllowlistError(
                f"Allowlist entry[{idx}] is missing required fields or contains unapproved fields.",
                reason="INVALID_ALLOWLIST_ENTRY",
            )

        provider = _require_non_empty_exact_str(raw_entry["provider"], field_name="provider")
        purpose = _require_non_empty_exact_str(raw_entry["purpose"], field_name="purpose")
        channel = _require_non_empty_exact_str(raw_entry["channel"], field_name="channel")
        canonical_tenant_id = _parse_canonical_uuid(
            raw_entry["canonical_tenant_id"],
            field_name="canonical_tenant_id",
        )
        credential_profile_id = _require_non_empty_exact_str(
            raw_entry["credential_profile_id"],
            field_name="credential_profile_id",
        )
        expected_provider_account_id = _require_non_empty_exact_str(
            raw_entry["expected_provider_account_id"],
            field_name="expected_provider_account_id",
        )
        merchant_display_name = _require_non_empty_exact_str(
            raw_entry["merchant_display_name"],
            field_name="merchant_display_name",
        )

        if provider != ALLOWED_PROVIDER:
            raise XenditFirstPartyAllowlistError(
                f"Allowlist entry[{idx}] provider must be exactly '{ALLOWED_PROVIDER}'.",
                reason="ALLOWLIST_PROVIDER_INVALID",
            )
        if channel != ALLOWED_CHANNEL:
            raise XenditFirstPartyAllowlistError(
                f"Allowlist entry[{idx}] channel must be exactly '{ALLOWED_CHANNEL}'.",
                reason="ALLOWLIST_CHANNEL_INVALID",
            )

        key_purpose_tenant = (provider, purpose, channel, canonical_tenant_id)
        key_purpose_profile = (provider, purpose, channel, credential_profile_id)
        key_purpose_account = (provider, purpose, channel, expected_provider_account_id)
        if (
            key_purpose_tenant in seen_purpose_tenant
            or key_purpose_profile in seen_purpose_profile
            or key_purpose_account in seen_purpose_account
        ):
            raise XenditFirstPartyAllowlistError(
                "Duplicate identity/purpose/tenant/profile entry detected in allowlist configuration.",
                reason="ALLOWLIST_DUPLICATE_ENTRY",
            )
        seen_purpose_tenant.add(key_purpose_tenant)
        seen_purpose_profile.add(key_purpose_profile)
        seen_purpose_account.add(key_purpose_account)

        validated_entries.append(
            XenditFirstPartyAllowlistEntry(
                provider=provider,
                purpose=purpose,
                channel=channel,
                canonical_tenant_id=canonical_tenant_id,
                credential_profile_id=credential_profile_id,
                expected_provider_account_id=expected_provider_account_id,
                merchant_display_name=merchant_display_name,
            )
        )

    return XenditFirstPartyAllowlistConfig(
        schema_version=schema_version,
        environment=json_env,
        entries=tuple(validated_entries),
    )


def should_enforce_first_party_xendit_allowlist(
    *,
    provider: Any,
    adapter_env: Any = None,
    adapter_is_sandbox: Any = None,
    credential_profile: Any = None,
    checkout_purpose_supplied: bool = False,
    environ: Optional[Mapping[str, str]] = None,
) -> bool:
    """Determines whether the first-party Xendit Dynamic QRIS allowlist gate applies.

    Always returns False for non-Xendit providers.
    Returns True for Xendit whenever:
    - checkout_purpose is explicitly supplied (including staging/test checks such as SAAS_BILLING_SHOP),
    - BOONTRACK_DEPLOYMENT_ENV or BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON is present in env,
    - runtime is production (APP_ENV/ENVIRONMENT/RAILWAY_ENVIRONMENT/NODE_ENV/ENV),
    - adapter is configured for production (env == 'production' or is_sandbox is False), or
    - selected DB credential profile targets production.
    """
    if type(provider) is str and provider.strip().upper() != ALLOWED_PROVIDER:
        return False

    if checkout_purpose_supplied:
        return True

    env = environ if environ is not None else os.environ
    if ENV_DEPLOYMENT_ENV in env or ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON in env:
        return True

    for key in ("APP_ENV", "ENVIRONMENT", "RAILWAY_ENVIRONMENT", "NODE_ENV", "ENV"):
        raw = env.get(key)
        if type(raw) is str and raw.strip().lower() in ("production", "prod", "live"):
            return True

    if type(adapter_env) is str and adapter_env.strip().lower() == "production":
        return True
    if adapter_is_sandbox is False:
        return True

    if credential_profile is not None:
        prof_env = getattr(credential_profile, "environment", None)
        if type(prof_env) is str and prof_env.strip().lower() == "production":
            return True

    return False


def validate_first_party_xendit_dynamic_qris_request(
    *,
    checkout_purpose: Any,
    resolved_canonical_tenant_id: Any,
    credential_profile: Any,
    provider: str = ALLOWED_PROVIDER,
    channel: str = ALLOWED_CHANNEL,
    environ: Optional[Mapping[str, str]] = None,
) -> XenditFirstPartyAllowlistEntry:
    """Validates a first-party Xendit Dynamic QRIS request and DB credential profile fail-closed.

    Must be called after internal HMAC verification and DB tenant/profile resolution,
    and strictly before initiate_or_reconcile_intent() and any Xendit provider call.
    """
    config = load_xendit_first_party_allowlist(environ=environ)

    if type(provider) is not str or provider != ALLOWED_PROVIDER:
        raise XenditFirstPartyAllowlistError(
            "Only exact provider 'XENDIT' is authorized on first-party Dynamic QRIS allowlist.",
            reason="PROVIDER_NOT_ALLOWED",
        )
    if type(channel) is not str or channel != ALLOWED_CHANNEL:
        raise XenditFirstPartyAllowlistError(
            "Only exact channel 'DYNAMIC_QRIS' is authorized on first-party Dynamic QRIS allowlist.",
            reason="CHANNEL_NOT_ALLOWED",
        )

    purpose = _require_non_empty_exact_str(
        checkout_purpose,
        field_name="checkout_purpose",
        reason="CHECKOUT_PURPOSE_MISSING_OR_INVALID",
    )
    tenant_uuid = _parse_canonical_uuid(
        resolved_canonical_tenant_id,
        field_name="resolved_canonical_tenant_id",
    )

    # Re-validate DB credential profile strictly (zero fallback to any default profile).
    if credential_profile is None:
        raise XenditFirstPartyAllowlistError(
            "An authoritative DB credential profile is required for first-party Xendit Dynamic QRIS.",
            reason="CREDENTIAL_PROFILE_MISSING",
        )

    prof_status = getattr(credential_profile, "profile_status", None)
    prof_provider = getattr(credential_profile, "provider", None)
    prof_env = getattr(credential_profile, "environment", None)
    prof_tenant_raw = getattr(credential_profile, "canonical_tenant_id", None)
    prof_id_raw = getattr(credential_profile, "credential_profile_id", None)
    prof_account_raw = getattr(credential_profile, "expected_provider_account_id", None)

    if type(prof_status) is not str or prof_status != "ACTIVE":
        raise XenditFirstPartyAllowlistError(
            "Selected DB credential profile is not ACTIVE.",
            reason="CREDENTIAL_PROFILE_NOT_ACTIVE",
        )
    if type(prof_provider) is not str or prof_provider != ALLOWED_PROVIDER:
        raise XenditFirstPartyAllowlistError(
            "Selected DB credential profile provider must be exactly 'XENDIT'.",
            reason="CREDENTIAL_PROFILE_PROVIDER_MISMATCH",
        )
    expected_profile_env = "production" if config.environment == "production" else "sandbox"
    if type(prof_env) is not str or not hmac.compare_digest(prof_env, expected_profile_env):
        raise XenditFirstPartyAllowlistError(
            f"Selected DB credential profile environment must be '{expected_profile_env}' "
            f"for BOONTRACK_DEPLOYMENT_ENV='{config.environment}'.",
            reason="CREDENTIAL_PROFILE_ENVIRONMENT_MISMATCH",
        )

    prof_tenant_uuid = _parse_canonical_uuid(
        prof_tenant_raw,
        field_name="credential_profile.canonical_tenant_id",
    )
    if not hmac.compare_digest(prof_tenant_uuid, tenant_uuid):
        raise XenditFirstPartyAllowlistError(
            "Selected DB credential profile canonical_tenant_id does not match resolved tenant UUID.",
            reason="CREDENTIAL_PROFILE_TENANT_MISMATCH",
        )

    prof_id = _require_non_empty_exact_str(
        prof_id_raw,
        field_name="credential_profile.credential_profile_id",
        reason="CREDENTIAL_PROFILE_ID_INVALID",
    )
    prof_account_id = _require_non_empty_exact_str(
        prof_account_raw,
        field_name="credential_profile.expected_provider_account_id",
        reason="CREDENTIAL_PROFILE_ACCOUNT_INVALID",
    )

    for entry in config.entries:
        if (
            hmac.compare_digest(entry.provider, ALLOWED_PROVIDER)
            and hmac.compare_digest(entry.channel, ALLOWED_CHANNEL)
            and hmac.compare_digest(entry.purpose, purpose)
            and hmac.compare_digest(entry.canonical_tenant_id, tenant_uuid)
            and hmac.compare_digest(entry.credential_profile_id, prof_id)
            and hmac.compare_digest(entry.expected_provider_account_id, prof_account_id)
        ):
            logger.info(
                "[XENDIT_ALLOWLIST_ALLOW] purpose=%s env=%s tenant_id=%s profile_id=%s",
                entry.purpose,
                config.environment,
                entry.canonical_tenant_id,
                entry.credential_profile_id,
            )
            return entry

    logger.warning(
        "[XENDIT_ALLOWLIST_DENY] purpose=%s env=%s tenant_id=%s profile_id=%s",
        purpose,
        config.environment,
        tenant_uuid,
        prof_id,
    )
    raise XenditFirstPartyAllowlistError(
        "Request tuple is not authorized by the first-party Xendit Dynamic QRIS allowlist.",
        reason="ALLOWLIST_TUPLE_NOT_ALLOWED",
    )


def build_payment_auth_error_detail(
    exc: PaymentAuthorizationError,
    *,
    fallback_status: int = 403,
) -> Tuple[int, dict[str, Any]]:
    """Maps PaymentAuthorizationError to safe HTTP status + JSON detail (never HTTP 500 or stack trace)."""
    raw_status = getattr(exc, "http_status", None)
    status_code = (
        raw_status
        if type(raw_status) is int and 400 <= raw_status < 500 or (type(raw_status) is int and raw_status == 503)
        else fallback_status
    )
    error_code = str(getattr(exc, "error_code", None) or "PAYMENT_AUTHORIZATION_FAILED").strip()
    message = str(getattr(exc, "message", None) or str(exc) or "Payment operation is not authorized.").strip()
    detail: dict[str, Any] = {
        "error_code": error_code,
        "message": message,
    }
    reason = getattr(exc, "reason", None)
    if type(reason) is str and reason.strip():
        detail["reason"] = reason.strip()
    return status_code, detail


def resolve_and_verify_checkout_purpose(
    *,
    body_purpose_top: Any,
    raw_meta: Mapping[str, Any],
    auth_ctx: Any,
    req_headers: Mapping[str, Any],
) -> Tuple[Optional[str], bool]:
    """Extracts and cross-checks checkout_purpose while rejecting unsigned headers or conflicts."""
    meta_purpose_present = "checkout_purpose" in raw_meta
    body_purpose_meta = raw_meta.get("checkout_purpose") if meta_purpose_present else None
    auth_purpose_raw = getattr(auth_ctx, "checkout_purpose", None)
    auth_purpose = auth_purpose_raw if type(auth_purpose_raw) is str else None
    norm_req_headers = {str(k).strip().lower(): str(v) for k, v in req_headers.items()}
    hdr_purpose_present = "x-checkout-purpose" in norm_req_headers
    hdr_purpose = norm_req_headers.get("x-checkout-purpose") if hdr_purpose_present else None

    if body_purpose_top is not None and meta_purpose_present and body_purpose_top != body_purpose_meta:
        raise XenditFirstPartyAllowlistError(
            "Conflicting checkout_purpose values between payload and metadata.",
            reason="CHECKOUT_PURPOSE_MISMATCH",
        )
    signed_body_purpose = body_purpose_top if body_purpose_top is not None else body_purpose_meta
    if auth_purpose is not None and signed_body_purpose is not None and auth_purpose != signed_body_purpose:
        raise XenditFirstPartyAllowlistError(
            "checkout_purpose conflicts with authenticated request context.",
            reason="CHECKOUT_PURPOSE_MISMATCH",
        )
    resolved_checkout_purpose = auth_purpose if auth_purpose is not None else signed_body_purpose
    if hdr_purpose_present:
        if resolved_checkout_purpose is None:
            raise XenditFirstPartyAllowlistError(
                "Unsigned X-Checkout-Purpose header cannot authorize checkout without HMAC-bound purpose.",
                reason="UNAUTHENTICATED_CHECKOUT_PURPOSE_HEADER",
            )
        if hdr_purpose != resolved_checkout_purpose:
            raise XenditFirstPartyAllowlistError(
                "X-Checkout-Purpose header conflicts with authenticated checkout_purpose.",
                reason="CHECKOUT_PURPOSE_MISMATCH",
            )

    checkout_purpose_supplied = (
        auth_purpose is not None
        or body_purpose_top is not None
        or meta_purpose_present
        or hdr_purpose_present
    )
    return resolved_checkout_purpose, checkout_purpose_supplied


def enforce_direct_xendit_qris_allowlist(
    *,
    checkout_purpose: Any = None,
    resolved_canonical_tenant_id: Any = None,
    credential_profile: Any = None,
    provider: str = ALLOWED_PROVIDER,
    channel: str = ALLOWED_CHANNEL,
    caller: str = "",
    environ: Optional[Mapping[str, str]] = None,
) -> XenditFirstPartyAllowlistEntry:
    """Unconditional fail-closed allowlist guard for direct/legacy Xendit Dynamic QRIS callers.

    Cannot be bypassed by legacy env flags (ENABLE_ACADEMY_DIRECT_CHECKOUT,
    ONLINEBOOST_PAYMENT_STRICT_HOLD, etc.) or missing BOONTRACK_DEPLOYMENT_ENV.
    """
    try:
        return validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=checkout_purpose,
            resolved_canonical_tenant_id=resolved_canonical_tenant_id,
            credential_profile=credential_profile,
            provider=provider,
            channel=channel,
            environ=environ,
        )
    except XenditFirstPartyAllowlistError as exc:
        logger.warning(
            "[XENDIT_ALLOWLIST_DIRECT_DENY] caller=%s reason=%s",
            caller or "unknown",
            exc.reason,
        )
        raise
