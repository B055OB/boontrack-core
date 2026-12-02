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
    is_free_quote = quote.quote_status == "FREE_ENTITLEMENT"
    if isinstance(signed_amount, bool) or not isinstance(signed_amount, int) or (
        signed_amount < 0 if is_free_quote else signed_amount <= 0
    ):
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
        from app.core.database import get_elevated_db_connection_factory
        db_connection_factory = get_elevated_db_connection_factory("saas_billing_auth")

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


def verify_internal_saas_billing_read_request(
    *,
    headers: Mapping[str, Any],
    canonical_path: str,
    intent_id: str,
    db_connection_factory: Any = None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Verify an authenticated product-server read (GET payment-intents/{intent_id})."""
    env = environ if environ is not None else os.environ
    normalized_headers = {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}
    tenant_hint = normalized_headers.get("x-tenant-id", "")
    if not tenant_hint:
        raise SaaSBillingAuthorizationError("BILLING_TENANT_CONTEXT_REQUIRED", 401)
    clean_intent = str(intent_id or "").strip()
    if not clean_intent:
        raise SaaSBillingAuthorizationError("BILLING_PAYMENT_INTENT_ID_REQUIRED", 422)

    if db_connection_factory is None:
        from app.core.database import get_elevated_db_connection_factory
        db_connection_factory = get_elevated_db_connection_factory("saas_billing_auth")

    from app.core.security.payment_auth_guard import (
        PaymentAuthorizationError,
        verify_stage2_payment_initiation_request,
    )

    try:
        auth_context = verify_stage2_payment_initiation_request(
            headers=headers,
            http_method="GET",
            canonical_path=canonical_path,
            order_id=clean_intent,
            tenant_id_or_slug=tenant_hint,
            derived_amount=0,
            sku_id="SAAS_PAYMENT_INTENT_READ",
            raw_body=b"",
            db_connection_factory=db_connection_factory,
            environ=env,
        )
    except PaymentAuthorizationError as exc:
        raise SaaSBillingAuthorizationError(
            getattr(exc, "error_code", "BILLING_AUTH_REQUIRED"),
            getattr(exc, "http_status", 403),
        ) from exc

    all_principals: set[str] = set()
    for prod in (SaaSProduct.SHOP, SaaSProduct.STUDIO):
        try:
            all_principals.update(_trusted_principals(prod, env))
        except SaaSBillingAuthorizationError:
            pass
    if not all_principals:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPALS_NOT_CONFIGURED", 503)
    principal = str(getattr(auth_context, "verified_actor_principal", "")).strip()
    if not principal or principal not in all_principals:
        raise SaaSBillingAuthorizationError("BILLING_PRODUCT_PRINCIPAL_FORBIDDEN", 403)

    return auth_context
