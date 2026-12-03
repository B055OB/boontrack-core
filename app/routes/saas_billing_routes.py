"""Core-owned SaaS billing API routes.

Implements SSOT Dec 2, 2026 catalog, immutable quote snapshots, In-App QRIS
payment intents (UX-QRIS without checkout_url), status retrieval, and two-layer
authenticated Xendit webhook settlement (D-10 & D-11).
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.schemas.saas_billing import (
    SaaSPaymentIntentRequest,
    SaaSProduct,
    SaaSQuote,
    SaaSQuoteLineRequest,
    SaaSQuoteRequest,
)
from app.services.saas_billing_auth import (
    SaaSBillingAuthorizationError,
    verify_internal_saas_billing_read_request,
    verify_internal_saas_billing_request,
)
from app.services.saas_billing_catalog import (
    CATALOG_VERSION,
    CURRENCY,
    CatalogError,
    get_catalog,
    get_runtime_tax_policy,
    is_waba_broadcast_feature_ready,
    quote_catalog_items,
)
from app.services.saas_billing_repository import (
    SaaSBillingIdempotencyConflict,
    SaaSBillingRepository,
    SaaSBillingRepositoryError,
)
from app.services.saas_billing_settlement import (
    SaaSBillingSettlementRepository,
    SaaSSettlementError,
)
from app.services.saas_billing_webhook_security import (
    SaaSWebhookSecurityError,
    build_403_diagnostic_bundle,
    verify_two_layer_saas_webhook,
)
from app.services.saas_billing_xendit import (
    SaaSXenditProfileError,
    SaaSXenditProvider,
    redact_qr_string,
)

logger = logging.getLogger("SAAS_BILLING_ROUTES")

saas_billing_router = APIRouter(
    prefix="/api/v1/saas-billing",
    tags=["Core SaaS Billing"],
)


def _error(code: str, status_code: int, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": code,
                "request_id": None,
                "retryable": retryable,
            }
        },
    )


def _quote_response(quote: Any, canonical_tenant_id: str, *, reused: bool = False) -> dict[str, Any]:
    return {
        "quote_id": quote.quote_id,
        "canonical_tenant_id": canonical_tenant_id,
        "product": quote.product.value,
        "catalog_version": quote.catalog_version,
        "lines": [
            {
                "sku": line.sku,
                "item_kind": line.item_kind.value,
                "cadence": line.cadence.value,
                "quantity": line.quantity,
                "unit_amount_idr": line.unit_amount_idr,
                "line_amount_idr": line.line_amount_idr,
                "entitlement_key": line.entitlement_key,
                "credit_units": line.credit_units,
                "ai_session_quota": line.ai_session_quota,
                "entitlement_validity_days": line.entitlement_validity_days,
                "validity_months": line.validity_months,
                "included_addon_skus": list(line.included_addon_skus),
                "max_per_account": line.max_per_account,
            }
            for line in quote.lines
        ],
        "subtotal_idr": quote.subtotal_idr,
        "tax_status": quote.tax_status,
        "tax_amount_idr": quote.tax_amount_idr,
        "total_idr": quote.total_idr,
        "amount_idr": quote.total_idr,
        "currency": quote.currency,
        "quote_status": quote.quote_status,
        "payment_intent_allowed": quote.payment_intent_allowed,
        "expires_at": quote.expires_at,
        "reused": reused,
    }


def _payment_intent_contract_response(
    *,
    purchase_id: str,
    payment_intent_id: str,
    status: str,
    amount_idr: int,
    currency: str,
    qr_string: str,
    expires_at: str | None,
    reused: bool,
) -> dict[str, Any]:
    """Exact UX-QRIS contract shape without checkout_url."""
    return {
        "purchase_id": str(purchase_id),
        "payment_intent_id": str(payment_intent_id),
        "status": str(status),
        "amount_idr": int(amount_idr),
        "currency": str(currency),
        "qr_string": str(qr_string),
        "expires_at": expires_at,
        "reused": bool(reused),
    }


@saas_billing_router.get("/catalog")
async def read_saas_billing_catalog(product: str) -> JSONResponse:
    """Read-only public pricebook; contains no tenant, payment, or credential data."""
    try:
        selected_product = SaaSProduct(str(product).strip().upper())
    except ValueError:
        return _error("BILLING_PRODUCT_INVALID", 422)

    waba_ready = is_waba_broadcast_feature_ready()
    items = []
    for entry in get_catalog(selected_product):
        gate_ok = entry.feature_gate is None or waba_ready
        items.append(
            {
                "sku": entry.sku,
                "display_name": entry.display_name,
                "item_kind": entry.item_kind.value,
                "cadence": entry.cadence.value,
                "amount_idr": entry.amount_idr,
                "validity_days": entry.entitlement_validity_days,
                "validity_months": entry.validity_months,
                "entitlement_key": entry.entitlement_key,
                "credit_units": entry.credit_units,
                "ai_session_quota": entry.ai_session_quota,
                "sellable": entry.sellable and entry.approval_state.value == "APPROVED" and gate_ok,
                "feature_gate": entry.feature_gate,
                "feature_ready": gate_ok,
                "max_per_account": entry.max_per_account,
                "included_addon_skus": list(entry.included_addon_skus),
                "cs_seat_limit": entry.cs_seat_limit,
                "dependency_keys": list(entry.dependency_keys),
                "is_default_checkout": entry.is_default_checkout,
                "campaign_key": entry.campaign_key,
            }
        )

    return JSONResponse(
        content={
            "catalog_version": CATALOG_VERSION,
            "product": selected_product.value,
            "currency": CURRENCY,
            "items": items,
        }
    )


@saas_billing_router.post("/quotes")
async def create_saas_billing_quote(request: Request) -> JSONResponse:
    """Create and persist an authenticated, immutable server-calculated quote snapshot."""
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        quote_request = SaaSQuoteRequest.from_mapping(payload)
        if not quote_request.request_reference or not quote_request.idempotency_key:
            return _error("BILLING_QUOTE_CONTEXT_REQUIRED", 422)
        tax_policy = get_runtime_tax_policy()
        quote = quote_catalog_items(
            product=quote_request.product,
            items=quote_request.items,
            catalog_version=quote_request.catalog_version,
            tax_policy=tax_policy,
            affiliate_id=quote_request.affiliate_id,
            am_id=quote_request.am_id,
        )
        auth_context = verify_internal_saas_billing_request(
            headers=request.headers,
            http_method="POST",
            canonical_path="/api/v1/saas-billing/quotes",
            raw_body=raw_body,
            quote_request=quote_request,
            quote=quote,
        )
        tenant_id = str(getattr(auth_context, "canonical_tenant_id", "")).strip()
        if not tenant_id:
            return _error("BILLING_CANONICAL_TENANT_UNAVAILABLE", 503, retryable=True)
        repo = SaaSBillingRepository()
        saved = repo.save_quote(
            canonical_tenant_id=tenant_id,
            product=quote_request.product,
            request_reference=quote_request.request_reference,
            idempotency_key=quote_request.idempotency_key,
            quote=quote,
        )
        effective_quote = repo.quote_from_record(saved)
        return JSONResponse(
            content=_quote_response(effective_quote, tenant_id, reused=bool(saved.get("reused")))
        )
    except SaaSBillingAuthorizationError as exc:
        return _error(exc.code, exc.http_status, retryable=exc.http_status == 503)
    except SaaSBillingIdempotencyConflict as exc:
        return _error(exc.code, 409)
    except CatalogError as exc:
        status_code = 409 if exc.code in {"BILLING_TAX_POLICY_PENDING", "BILLING_FEATURE_NOT_READY", "BILLING_SKU_MAX_PER_ACCOUNT_EXCEEDED"} else 422
        return _error(exc.code, status_code)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _error(str(exc) or "BILLING_INVALID_REQUEST", 422)
    except Exception:
        return _error("CORE_BILLING_UNAVAILABLE", 503, retryable=True)


@saas_billing_router.post("/payment-intents")
async def create_saas_payment_intent(request: Request) -> JSONResponse:
    """Create an idempotent In-App QRIS payment intent bound to an immutable quote snapshot."""
    raw_body = await request.body()
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        pi_request = SaaSPaymentIntentRequest.from_mapping(payload)
        tax_policy = get_runtime_tax_policy()
        if tax_policy.status.upper() != "APPROVED":
            return _error("BILLING_TAX_POLICY_PENDING", 409)

        repo = SaaSBillingRepository()
        # Dual-principal audit: pre-auth quote lookup runs strictly via the elevated worker
        # connection (`service_role`) solely inside Core to bind the immutable quote snapshot
        # for HMAC verification. Unauthenticated callers or invalid HMAC/principals must fail
        # before any quote existence (404) or quote metadata (product/tier/expiry) is disclosed.
        quote_record = repo.get_quote_by_id(quote_id=pi_request.quote_id)
        if not quote_record:
            placeholder_quote = SaaSQuote(
                quote_id=pi_request.quote_id,
                product=pi_request.product,
                catalog_version=CATALOG_VERSION,
                currency=CURRENCY,
                lines=(),
                subtotal_idr=1,
                tax_status="APPROVED",
                tax_amount_idr=0,
                total_idr=1,
                quote_status="PAYABLE",
                payment_intent_allowed=True,
            )
            placeholder_req = SaaSQuoteRequest(
                product=pi_request.product,
                items=(),
                catalog_version=CATALOG_VERSION,
                request_reference=pi_request.request_reference,
                idempotency_key=pi_request.idempotency_key,
                affiliate_id=pi_request.affiliate_id,
                am_id=pi_request.am_id,
            )
            verify_internal_saas_billing_request(
                headers=request.headers,
                http_method="POST",
                canonical_path="/api/v1/saas-billing/payment-intents",
                raw_body=raw_body,
                quote_request=placeholder_req,
                quote=placeholder_quote,
            )
            return _error("BILLING_QUOTE_NOT_FOUND", 404)
        quote = repo.quote_from_record(quote_record)
        quote_owner_tenant_id = str(quote_record.get("canonical_tenant_id") or "").strip()
        if not quote_owner_tenant_id:
            return _error("BILLING_CANONICAL_TENANT_UNAVAILABLE", 503, retryable=True)

        if pi_request.affiliate_id or pi_request.am_id:
            quote = type(quote)(
                **{
                    **quote.__dict__,
                    "affiliate_id": pi_request.affiliate_id or quote.affiliate_id,
                    "am_id": pi_request.am_id or quote.am_id,
                }
            )

        quote_req = SaaSQuoteRequest(
            product=pi_request.product,
            items=tuple(SaaSQuoteLineRequest(sku=line.sku, quantity=line.quantity) for line in quote.lines),
            catalog_version=quote.catalog_version,
            request_reference=pi_request.request_reference,
            idempotency_key=pi_request.idempotency_key,
            affiliate_id=quote.affiliate_id,
            am_id=quote.am_id,
        )
        auth_context = verify_internal_saas_billing_request(
            headers=request.headers,
            http_method="POST",
            canonical_path="/api/v1/saas-billing/payment-intents",
            raw_body=raw_body,
            quote_request=quote_req,
            quote=quote,
        )
        tenant_id = str(getattr(auth_context, "canonical_tenant_id", "")).strip()
        if not tenant_id:
            return _error("BILLING_CANONICAL_TENANT_UNAVAILABLE", 503, retryable=True)
        if quote_owner_tenant_id != tenant_id:
            return _error("BILLING_QUOTE_TENANT_MISMATCH", 403)
        if quote.product != pi_request.product:
            return _error("BILLING_PRODUCT_MISMATCH", 403)
        if quote.quote_status == "FREE_ENTITLEMENT" or (quote.total_idr or 0) <= 0:
            return _error("BILLING_FREE_TIER_NO_PAYMENT_INTENT", 422)
        if not quote.payment_intent_allowed:
            return _error("BILLING_TAX_POLICY_PENDING", 409)
        if quote.expires_at:
            exp_dt = datetime.fromisoformat(str(quote.expires_at).replace("Z", "+00:00"))
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if exp_dt <= datetime.now(timezone.utc):
                return _error("BILLING_QUOTE_EXPIRED", 409)

        try:
            provider = SaaSXenditProvider()
        except SaaSXenditProfileError:
            return _error("BILLING_PROVIDER_PROFILE_UNAVAILABLE", 503, retryable=True)

        purchase = repo.create_purchase(
            canonical_tenant_id=tenant_id,
            product=pi_request.product,
            request_reference=pi_request.request_reference,
            idempotency_key=pi_request.idempotency_key,
            quote=quote,
            tax_policy_id=quote.tax_policy_id or tax_policy.policy_id or "SAAS-BILLING-TAX-V1-EXEMPT-0BPS",
            credential_profile_id=provider.profile.profile_id,
        )
        purchase_id = str(purchase.get("purchase_id") or purchase["id"])
        payment_intent_id = str(purchase["payment_intent_id"])
        amount_idr = int(purchase.get("total_idr") or quote.total_idr or 0)
        currency = str(purchase.get("currency") or quote.currency or CURRENCY)
        reused = bool(purchase.get("reused"))
        existing_qr = str(purchase.get("qr_string") or "").strip()
        existing_exp = purchase.get("expires_at")
        existing_exp_iso = (
            existing_exp.isoformat()
            if isinstance(existing_exp, datetime)
            else (str(existing_exp) if existing_exp else None)
        )

        if reused and existing_qr:
            return JSONResponse(
                content=_payment_intent_contract_response(
                    purchase_id=purchase_id,
                    payment_intent_id=payment_intent_id,
                    status="PENDING",
                    amount_idr=amount_idr,
                    currency=currency,
                    qr_string=existing_qr,
                    expires_at=existing_exp_iso,
                    reused=True,
                )
            )

        description = "BoonTrack " + pi_request.product.value + " SaaS: " + ", ".join(
            line.sku for line in quote.lines
        )
        qris = await provider.create_dynamic_qris(
            purchase_reference=purchase_id,
            amount_idr=amount_idr,
            description=description[:180],
            expires_at=quote.expires_at,
        )
        qr_string = str(qris["qr_string"])
        expires_at_iso = str(qris["expires_at"])
        repo.bind_dynamic_qris_result(
            purchase_id=purchase_id,
            payment_intent_id=payment_intent_id,
            credential_profile_id=provider.profile.profile_id,
            provider_qr_id=str(qris["provider_qr_id"]),
            qr_string=qr_string,
            expires_at=expires_at_iso,
            canonical_tenant_id=tenant_id,
        )
        logger.info(
            "[SAAS_PAYMENT_INTENT] Issued intent=%s purchase=%s amount=%s qr=%s reused=%s",
            payment_intent_id,
            purchase_id,
            amount_idr,
            redact_qr_string(qr_string),
            reused,
        )
        return JSONResponse(
            content=_payment_intent_contract_response(
                purchase_id=purchase_id,
                payment_intent_id=payment_intent_id,
                status="PENDING",
                amount_idr=amount_idr,
                currency=currency,
                qr_string=qr_string,
                expires_at=expires_at_iso,
                reused=reused,
            )
        )
    except SaaSBillingAuthorizationError as exc:
        return _error(exc.code, exc.http_status, retryable=exc.http_status == 503)
    except SaaSBillingIdempotencyConflict as exc:
        return _error(exc.code, 409)
    except SaaSBillingRepositoryError as exc:
        return _error(exc.code, exc.status_code, retryable=exc.status_code >= 500)
    except SaaSXenditProfileError as exc:
        return _error(str(exc) or "BILLING_PROVIDER_UNAVAILABLE", 502, retryable=True)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _error(str(exc) or "BILLING_INVALID_REQUEST", 422)
    except Exception:
        return _error("CORE_BILLING_UNAVAILABLE", 503, retryable=True)


@saas_billing_router.get("/payment-intents/{intent_id}")
async def read_saas_payment_intent(intent_id: str, request: Request) -> JSONResponse:
    """Return authoritative In-App QRIS payment intent contract without checkout_url."""
    clean_id = str(intent_id or "").strip()
    if not clean_id:
        return _error("BILLING_PAYMENT_INTENT_ID_REQUIRED", 422)
    try:
        auth_context = verify_internal_saas_billing_read_request(
            headers=request.headers,
            canonical_path=f"/api/v1/saas-billing/payment-intents/{clean_id}",
            intent_id=clean_id,
        )
        tenant_id = str(getattr(auth_context, "canonical_tenant_id", "")).strip()
        if not tenant_id:
            return _error("BILLING_CANONICAL_TENANT_UNAVAILABLE", 503, retryable=True)
        record = SaaSBillingRepository().get_payment_intent(
            payment_intent_id=clean_id,
            canonical_tenant_id=tenant_id,
        )
        return JSONResponse(
            content=_payment_intent_contract_response(
                purchase_id=record["purchase_id"],
                payment_intent_id=record["payment_intent_id"],
                status=record["status"],
                amount_idr=record["amount_idr"],
                currency=record["currency"],
                qr_string=str(record.get("qr_string") or ""),
                expires_at=record.get("expires_at"),
                reused=bool(record.get("reused", False)),
            )
        )
    except SaaSBillingAuthorizationError as exc:
        return _error(exc.code, exc.http_status, retryable=exc.http_status == 503)
    except SaaSBillingRepositoryError as exc:
        return _error(exc.code, exc.status_code, retryable=exc.status_code >= 500)
    except ValueError as exc:
        return _error(str(exc) or "BILLING_INVALID_REQUEST", 422)
    except Exception:
        return _error("CORE_BILLING_UNAVAILABLE", 503, retryable=True)


@saas_billing_router.post("/webhooks/xendit")
async def receive_saas_xendit_webhook(request: Request) -> JSONResponse:
    """Enforce two-layer verification (L1 provider auth + L2 Ed25519 + 5m replay) and settle atomically."""
    try:
        provider = SaaSXenditProvider()
    except SaaSXenditProfileError:
        return _error("BILLING_PROVIDER_PROFILE_UNAVAILABLE", 503, retryable=True)

    raw_body = await request.body()
    payload: Any = None
    try:
        if raw_body:
            payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        payload = None

    try:
        sec = verify_two_layer_saas_webhook(
            provider=provider,
            raw_body=raw_body,
            headers=request.headers,
            payload=payload,
        )
    except SaaSWebhookSecurityError as exc:
        return _error(exc.code, exc.http_status, retryable=exc.http_status >= 500)

    if not isinstance(payload, dict):
        return _error("BILLING_WEBHOOK_PAYLOAD_INVALID", 422)

    try:
        result = SaaSBillingSettlementRepository().settle_xendit_paid_event(
            payload,
            credential_profile_id=provider.profile.profile_id,
            business_id=provider.profile.business_id,
            l2_key_id=sec["key_id"],
            l2_signature_verified=True,
        )
        return JSONResponse(content=result)
    except SaaSSettlementError as exc:
        if exc.status_code == 403:
            build_403_diagnostic_bundle(
                raw_body=raw_body,
                headers=request.headers,
                payload=payload,
                failed_layer="SETTLEMENT_AUTHORIZATION",
                error_code=exc.code,
            )
        return _error(exc.code, exc.status_code, retryable=exc.status_code >= 500)
    except Exception:
        return _error("BILLING_SETTLEMENT_PIPELINE_UNAVAILABLE", 503, retryable=True)


@saas_billing_router.post("/reconciliation/{intent_id}")
async def reconcile_saas_payment_intent(intent_id: str, request: Request) -> JSONResponse:
    return _error("BILLING_RECONCILIATION_NOT_AVAILABLE", 503, retryable=True)
