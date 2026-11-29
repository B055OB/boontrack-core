"""Server-to-server authorization boundary for SaaS billing mutations.

This deliberately reuses Core's payment HMAC verifier (canonical tenant resolution,
bound principal, timestamp/nonce checks, and PostgreSQL anti-replay). It does not
accept browser identity or trust a tenant header by itself.
"""
from __future__ import annotations

import json
import os
from typing import Any, Mapping

from app.schemas.saas_billing import SaaSProduct, SaaSQuoteRequest
from app.services.saas_billing_catalog import SaaSQuote, CatalogError


class SaaSBillingAuthorizationError(PermissionError):
    def __init__(self, code: str, http_status: int = 403):
        self.code = code
        self.http_status = http_status
        super().__init__(code)


def _trusted_principals(
    product: SaaSProduct,
    environ: Mapping[str, str],
) -> frozenset[str]:
    raw = str(environ.get("SAAS_BILLING_TRUSTED_PRINCIPALS_JSON", "")).strip()
    if not raw:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_NOT_CONFIGURED", 503)
    try:
        config = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_INVALID", 503) from exc
    if not isinstance(config, dict):
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_INVALID", 503)
    values = config.get(product.value)
    if not isinstance(values, list):
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_INVALID", 503)
    principals = frozenset(str(value).strip() for value in values if str(value).strip())
    if not principals:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_INVALID", 503)
    return principals


def verify_internal_saas_billing_request(
    *,
    headers: Mapping[str, Any],
    http_method: str,
    canonical_path: str,
    raw_body: bytes,
    quote_request: SaaSQuoteRequest,
    quote: SaaSQuote,
    db_connection_factory: Any = None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Verify a signed product-server mutation and enforce product principal binding.

    The request body is verified byte-for-byte by Core's Stage 2 payment HMAC helper.
    The x-tenant-id header is only a lookup hint; the verifier resolves the canonical
    tenant from PostgreSQL and checks it against the HMAC key's bound tenant identity.
    """
    env = environ if environ is not None else os.environ
    if quote.product != quote_request.product:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_MISMATCH", 403)
    # Quotes remain readable while tax policy is pending. Bind the signed request to
    # the deterministic subtotal in that case; payment-intent callers enforce the
    # hard TAX_POLICY_PENDING gate after authentication.
    signed_amount = quote.total_idr if quote.total_idr is not None else quote.subtotal_idr
    if isinstance(signed_amount, bool) or not isinstance(signed_amount, int) or signed_amount <= 0:
        raise CatalogError("BILLING_QUOTE_AMOUNT_INVALID")

    normalized_headers = {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}
    tenant_hint = normalized_headers.get("x-tenant-id", "")
    if not tenant_hint:
        raise SaaSBillingAuthorizationError("BILLING_TENANT_CONTEXT_REQUIRED", 401)

    request_reference = str(quote_request.request_reference or "").strip()
    if not request_reference:
        raise SaaSBillingAuthorizationError("BILLING_REQUEST_REFERENCE_REQUIRED", 422)
    idempotency_key = str(quote_request.idempotency_key or "").strip()
    if not idempotency_key:
        raise SaaSBillingAuthorizationError("BILLING_IDEMPOTENCY_KEY_REQUIRED", 422)

    if db_connection_factory is None:
        from app.core.database import get_db_connection
        db_connection_factory = get_db_connection

    from app.core.security.payment_auth_guard import (
        PaymentAuthorizationError,
        verify_stage2_payment_initiation_request,
    )

    try:
        auth_context = verify_stage2_payment_initiation_request(
            headers=headers,
            http_method=http_method,
            canonical_path=canonical_path,
            order_id=request_reference,
            tenant_id_or_slug=tenant_hint,
            derived_amount=signed_amount,
            sku_id=",".join(line.sku for line in quote.lines),
            raw_body=raw_body,
            db_connection_factory=db_connection_factory,
            environ=env,
        )
    except PaymentAuthorizationError as exc:
        raise SaaSBillingAuthorizationError(
            getattr(exc, "error_code", "BILLING_AUTH_REQUIRED"),
            getattr(exc, "http_status", 403),
        ) from exc

    allowed = _trusted_principals(quote_request.product, env)
    principal = str(getattr(auth_context, "verified_actor_principal", "")).strip()
    if not principal or principal not in allowed:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPAL_FORBIDDEN", 403)

    return auth_context


_AUTHORIZED_MERCHANT_READ_ROLES = frozenset(
    {"merchant", "owner", "admin", "staff", "supervisor", "service"}
)


def _extract_bearer_or_session_token(headers: Mapping[str, str], cookies: Mapping[str, Any] | None = None) -> str | None:
    auth_header = headers.get("authorization", "")
    if auth_header:
        clean = auth_header.strip()
        if clean.lower().startswith("bearer "):
            return clean[7:].strip() or None
        return clean or None
    for hdr in ("x-session-token", "x-merchant-token"):
        val = headers.get(hdr, "").strip()
        if val:
            return val
    if cookies:
        for c_name in ("sb-access-token", "sb:token", "access_token", "session", "auth_token", "merchant_session"):
            c_val = cookies.get(c_name)
            if c_val and str(c_val).strip():
                return str(c_val).strip()
    return None


def verify_tenant_billing_read_request(
    *,
    headers: Mapping[str, Any],
    tenant_slug: str,
    canonical_path: str,
    cookies: Mapping[str, Any] | None = None,
    query_params: Mapping[str, Any] | None = None,
    db_connection_factory: Any = None,
    environ: Mapping[str, str] | None = None,
    expected_canonical_tenant_id: str | None = None,
) -> dict[str, Any]:
    """Authenticate a read request for tenant subscription-status or product-quota.

    Supports:
    1. Signed internal product-server HMAC request (X-Payment-Internal-* headers).
    2. Signed Core or Supabase JWT merchant/tenant session (Bearer / session cookie).

    Enforces strict tenant isolation: path `{tenant_slug}` (and optional X-Tenant-ID/Slug)
    MUST match the authenticated principal's verified tenant identity.
    """
    env = environ if environ is not None else os.environ
    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items() if v is not None}
    clean_slug = str(tenant_slug or "").strip().lower()
    if not clean_slug:
        raise SaaSBillingAuthorizationError("BILLING_TENANT_CONTEXT_REQUIRED", 422)

    header_tenant_hint = norm_headers.get("x-tenant-slug") or norm_headers.get("x-tenant-id") or ""

    # Mode 1: Internal product-server HMAC authentication
    if norm_headers.get("x-payment-internal-key-id") or norm_headers.get("x-payment-internal-signature"):
        if db_connection_factory is None:
            from app.core.database import get_db_connection
            db_connection_factory = get_db_connection

        from app.core.security.payment_auth_guard import (
            PaymentAuthorizationError,
            verify_stage2_payment_initiation_request,
        )

        target_hint = header_tenant_hint or clean_slug
        ref = (
            str((query_params or {}).get("request_reference") or "").strip()
            or f"read:{clean_slug}"
        )
        try:
            auth_ctx = verify_stage2_payment_initiation_request(
                headers=headers,
                http_method="GET",
                canonical_path=canonical_path,
                order_id=ref,
                tenant_id_or_slug=target_hint,
                derived_amount=0,
                sku_id="SAAS_STATUS_READ",
                raw_body=b"",
                allow_query_string=True,
                db_connection_factory=db_connection_factory,
                environ=env,
            )
        except PaymentAuthorizationError as exc:
            raise SaaSBillingAuthorizationError(
                getattr(exc, "error_code", "BILLING_AUTH_REQUIRED"),
                getattr(exc, "http_status", 403),
            ) from exc

        resolved_slug = str(getattr(auth_ctx, "canonical_tenant_slug", "") or "").strip().lower()
        resolved_tid = str(getattr(auth_ctx, "canonical_tenant_id", "") or "").strip().lower()
        if clean_slug not in (resolved_slug, resolved_tid):
            raise SaaSBillingAuthorizationError("BILLING_TENANT_ISOLATION_VIOLATION", 403)

        principal = str(getattr(auth_ctx, "verified_actor_principal", "")).strip()
        allowed_shop = _trusted_principals(SaaSProduct.SHOP, env)
        allowed_studio = _trusted_principals(SaaSProduct.STUDIO, env)
        if not principal or principal not in (allowed_shop | allowed_studio):
            raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPAL_FORBIDDEN", 403)

        return {
            "auth_mode": "internal_hmac",
            "principal": principal,
            "tenant_slug": resolved_slug or clean_slug,
            "canonical_tenant_id": str(getattr(auth_ctx, "canonical_tenant_id", "") or ""),
        }

    # Mode 2: Signed Merchant / Tenant JWT session (Core or Supabase realm)
    token = _extract_bearer_or_session_token(norm_headers, cookies=cookies)
    if not token:
        raise SaaSBillingAuthorizationError("BILLING_AUTH_REQUIRED", 401)

    from app.core.jwt_secret import verify_jwt_token_strict

    verified_claims = None
    for realm in ("core", "supabase"):
        try:
            verified_claims = verify_jwt_token_strict(token, realm=realm)
            if verified_claims:
                break
        except Exception:
            continue

    if not verified_claims:
        raise SaaSBillingAuthorizationError("BILLING_INVALID_SESSION_TOKEN", 401)

    actor_id = (
        verified_claims.get("merchant_id")
        or verified_claims.get("sub")
        or verified_claims.get("user_id")
        or verified_claims.get("email")
    )
    if not actor_id:
        raise SaaSBillingAuthorizationError("BILLING_SESSION_IDENTITY_MISSING", 401)

    app_meta = verified_claims.get("app_metadata")
    if not isinstance(app_meta, Mapping):
        app_meta = {}

    role = str(verified_claims.get("role") or app_meta.get("role") or "").strip().lower()
    if role not in _AUTHORIZED_MERCHANT_READ_ROLES:
        raise SaaSBillingAuthorizationError("BILLING_ROLE_FORBIDDEN", 403)

    # Strict server-side tenant claims only (user_metadata is strictly prohibited)
    claim_slug = str(
        verified_claims.get("tenant_slug") or app_meta.get("tenant_slug") or ""
    ).strip().lower()
    claim_tid = str(
        verified_claims.get("tenant_id") or app_meta.get("tenant_id") or ""
    ).strip().lower()

    if not claim_slug and not claim_tid:
        raise SaaSBillingAuthorizationError("BILLING_TENANT_CLAIM_MISSING", 401)

    allowed_identifiers = {val for val in (claim_slug, claim_tid) if val}
    if expected_canonical_tenant_id:
        expected_tid_lower = str(expected_canonical_tenant_id).strip().lower()
        # Only match expected_canonical_tenant_id if the token actually carries that UUID
        if claim_tid and claim_tid == expected_tid_lower:
            allowed_identifiers.add(clean_slug)

    if clean_slug not in allowed_identifiers:
        raise SaaSBillingAuthorizationError("BILLING_TENANT_ISOLATION_VIOLATION", 403)

    if header_tenant_hint:
        hint_lower = header_tenant_hint.strip().lower()
        if hint_lower not in allowed_identifiers:
            raise SaaSBillingAuthorizationError("BILLING_TENANT_ISOLATION_VIOLATION", 403)

    return {
        "auth_mode": "jwt",
        "principal": str(actor_id).strip(),
        "role": role,
        "tenant_slug": claim_slug or clean_slug,
        "canonical_tenant_id": claim_tid or expected_canonical_tenant_id or "",
    }
