"""app/routes/d2c_order_routes.py
API Core Endpoints for D2C Orders and Payment Webhooks.
"""

import asyncio
import logging
from typing import List, Optional, Dict, Any
from fastapi import APIRouter, HTTPException, Header, Request, status
from pydantic import BaseModel, Field
from psycopg2.extras import RealDictCursor

from app.core.database import get_db_connection
from app.services.checkout_flow_service import (
    create_d2c_order_and_dispatch_qris,
    reconcile_payment_webhook,
)
from app.services.order_fulfillment_service import handle_order_paid_fulfillment
from app.services.meta_capi_service import send_meta_capi_purchase

logger = logging.getLogger(__name__)

d2c_router = APIRouter(tags=["D2C Checkout & Orders"])


class CheckoutItem(BaseModel):
    product_id: str
    title: str
    price: int
    quantity: int = 1


class CheckoutRequest(BaseModel):
    merchant_slug: str = Field(..., description="Store slug")
    customer_name: str
    customer_phone: str
    items: List[CheckoutItem]
    total_amount: int
    is_digital: bool = True
    delivery_asset_url: Optional[str] = None
    correlation_id: Optional[str] = Field(None, description="Trace or correlation identifier")
    checkout_purpose: Optional[str] = Field(
        None,
        description="First-party Xendit Dynamic QRIS checkout purpose (HMAC-bound via raw_body).",
    )
    metadata: Optional[Dict[str, Any]] = None


# Payload ringkas untuk modal keranjang etalase cepat
class QuickQrisRequest(BaseModel):
    merchant_slug: str
    merchant_name: Optional[str] = "Store"
    product_name: str
    customer_phone: str
    total_amount: int
    correlation_id: Optional[str] = None
    checkout_purpose: Optional[str] = Field(
        None,
        description="First-party Xendit Dynamic QRIS checkout purpose (HMAC-bound via raw_body).",
    )
    metadata: Optional[Dict[str, Any]] = None


_CLIENT_OVERRIDE_KEYS = (
    "credential_profile_id",
    "expected_provider_account_id",
    "provider_account_id",
)


def _reject_client_account_overrides(raw_meta: Dict[str, Any]) -> None:
    for override_key in _CLIENT_OVERRIDE_KEYS:
        if override_key in raw_meta:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error_code": "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN",
                    "message": f"Client-supplied '{override_key}' is strictly prohibited.",
                },
            )


async def _enforce_d2c_xendit_first_party_perimeter(
    *,
    request: Optional[Request],
    tenant_ctx: Any,
    target_tenant: str,
    order_id: str,
    derived_amount: int,
    sku_id: str,
    body_purpose_top: Optional[str],
    raw_meta: Dict[str, Any],
    adapter: Any = None,
) -> Optional[str]:
    """Fail-closed perimeter for mounted D2C endpoints targeting Xendit Dynamic QRIS.

    Non-Xendit providers return None immediately without altering their flow.
    """
    from app.core.security.payment_auth_guard import (
        HDR_KEY_ID,
        HDR_NONCE,
        HDR_SIGNATURE,
        HDR_TIMESTAMP,
        PaymentAuthorizationError,
        verify_stage2_payment_initiation_request,
    )
    from app.core.security.xendit_first_party_allowlist import (
        ERROR_CODE_NOT_AUTHORIZED,
        XenditFirstPartyAllowlistError,
        build_payment_auth_error_detail,
        resolve_and_verify_checkout_purpose,
        validate_first_party_xendit_dynamic_qris_request,
    )

    if request is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": ERROR_CODE_NOT_AUTHORIZED,
                "reason": "MISSING_AUTHENTICATED_REQUEST_CONTEXT",
                "message": "Authenticated internal HMAC request context is required for Xendit Dynamic QRIS.",
            },
        )

    req_headers = dict(request.headers)
    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in req_headers.items()}
    has_hmac_headers = any(
        norm_headers.get(h)
        for h in (HDR_KEY_ID, HDR_TIMESTAMP, HDR_NONCE, HDR_SIGNATURE)
    )
    if not has_hmac_headers:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": ERROR_CODE_NOT_AUTHORIZED,
                "reason": "MISSING_INTERNAL_HMAC_CONTRACT",
                "message": "Verified internal HMAC contract is required for Xendit Dynamic QRIS.",
            },
        )

    raw_body = await request.body()
    try:
        auth_ctx = verify_stage2_payment_initiation_request(
            headers=req_headers,
            http_method=request.method,
            canonical_path=request.url.path,
            order_id=order_id,
            tenant_id_or_slug=target_tenant,
            derived_amount=derived_amount,
            sku_id=sku_id,
            raw_body=raw_body,
            db_connection_factory=get_db_connection,
        )
    except PaymentAuthorizationError as auth_err:
        status_code, detail = build_payment_auth_error_detail(auth_err)
        raise HTTPException(status_code=status_code, detail=detail)

    if auth_ctx is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": ERROR_CODE_NOT_AUTHORIZED,
                "reason": "MISSING_INTERNAL_HMAC_CONTRACT",
                "message": "Verified internal HMAC context is required for Xendit Dynamic QRIS.",
            },
        )

    resolved_auth_tenant_id = getattr(auth_ctx, "canonical_tenant_id", None)
    ctx_tenant_id = (
        tenant_ctx.get("tenant_id")
        if isinstance(tenant_ctx, dict)
        else getattr(tenant_ctx, "tenant_id", None)
    )
    if (
        type(resolved_auth_tenant_id) is str
        and type(ctx_tenant_id) is str
        and ctx_tenant_id.strip()
        and ctx_tenant_id.strip().lower() != resolved_auth_tenant_id.strip().lower()
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": ERROR_CODE_NOT_AUTHORIZED,
                "reason": "TENANT_CONTEXT_MISMATCH",
                "message": "Resolved tenant context does not match authenticated canonical_tenant_id.",
            },
        )

    meta_tenant_claim = raw_meta.get("canonical_tenant_id")
    if (
        "canonical_tenant_id" in raw_meta
        and type(resolved_auth_tenant_id) is str
        and (
            type(meta_tenant_claim) is not str
            or meta_tenant_claim.strip().lower() != resolved_auth_tenant_id.strip().lower()
        )
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN",
                "message": "Client-supplied metadata.canonical_tenant_id conflicts with authoritative tenant.",
            },
        )

    try:
        resolved_checkout_purpose, _ = resolve_and_verify_checkout_purpose(
            body_purpose_top=body_purpose_top,
            raw_meta=raw_meta,
            auth_ctx=auth_ctx,
            req_headers=req_headers,
        )
    except XenditFirstPartyAllowlistError as allow_err:
        status_code, detail = build_payment_auth_error_detail(allow_err)
        raise HTTPException(status_code=status_code, detail=detail)

    adapter_provider = getattr(adapter, "provider", None) if adapter is not None else None
    if type(adapter_provider) is not str:
        adapter_provider = None
    adapter_profile = getattr(adapter, "credential_profile", None) if adapter is not None else None
    if adapter_profile is not None and (
        not hasattr(adapter_profile, "profile_status")
        or type(getattr(adapter_profile, "profile_status", None)) is not str
    ):
        adapter_profile = None

    raw_channel = getattr(adapter, "channel", "DYNAMIC_QRIS") if adapter is not None else "DYNAMIC_QRIS"
    effective_channel = raw_channel if type(raw_channel) is str and raw_channel.strip() else "DYNAMIC_QRIS"

    try:
        validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=resolved_checkout_purpose,
            resolved_canonical_tenant_id=resolved_auth_tenant_id,
            credential_profile=adapter_profile,
            provider=(adapter_provider or "XENDIT"),
            channel=effective_channel,
        )
    except XenditFirstPartyAllowlistError as allow_err:
        status_code, detail = build_payment_auth_error_detail(allow_err)
        raise HTTPException(status_code=status_code, detail=detail)

    return resolved_checkout_purpose


@d2c_router.post("/api/v1/orders/qris-checkout", summary="Quick QRIS Creation from Storefront Cart")
@d2c_router.post("/v1/orders/qris-checkout", summary="Quick QRIS Creation from Storefront Cart Alias")
@d2c_router.post("/api/v1/orders/qris/create", summary="Order QRIS Creation Alias")
@d2c_router.post("/api/v1/order/qris-checkout", summary="Order QRIS Creation Alias 2")
async def quick_qris_checkout_endpoint(
    payload: QuickQrisRequest,
    request: Request = None,
    x_correlation_id: Optional[str] = Header(None, alias="x-correlation-id"),
    x_request_id: Optional[str] = Header(None, alias="x-request-id"),
):
    """
    Endpoint yang dipanggil saat buyer memilih Dynamic QRIS di storefront.
    Xendit is dispatched only through PaymentAdapterFactory's tenant-bound credential profile
    and the fail-closed first-party Xendit Dynamic QRIS allowlist gate.
    Direct Tenant Rail and unsupported providers fail closed.
    """
    from app.services.payment.base import PaymentAuthorizationError, PaymentConfigurationError
    from app.core.security.xendit_first_party_allowlist import build_payment_auth_error_detail
    try:
        raw_meta = payload.metadata if isinstance(payload.metadata, dict) else {}
        _reject_client_account_overrides(raw_meta)

        resolved_corr_id = payload.correlation_id or x_correlation_id or x_request_id
        from app.services.tenant_context_resolver import tenant_context_resolver
        from app.services.payment.factory import PaymentAdapterFactory
        from app.services.payment.manual_adapter import ManualTransferAdapter
        from uuid import uuid4

        tenant_ctx = await tenant_context_resolver.resolve_context(payload.merchant_slug)
        if not tenant_ctx:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="MERCHANT_QRIS_NOT_CONFIGURED",
            )

        try:
            adapter = PaymentAdapterFactory.resolve(tenant_ctx)
        except PaymentAuthorizationError as auth_err:
            status_code, detail = build_payment_auth_error_detail(auth_err)
            raise HTTPException(
                status_code=status_code,
                detail=detail,
            )
        except PaymentConfigurationError as cfg_err:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(cfg_err),
            )

        if isinstance(adapter, ManualTransferAdapter):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="DIRECT_TENANT_RAIL_DISABLED: Manual transfer and static QRIS checkout are disabled.",
            )

        generated_order_id = (
            str(
                (request.headers.get("x-order-id") if request is not None else None)
                or raw_meta.get("order_id")
                or ""
            ).strip()
            or f"INV-{payload.merchant_slug.upper()[:6]}-{uuid4().hex[:8].upper()}"
        )
        adapter_provider = getattr(adapter, "provider", None)
        is_non_xendit = type(adapter_provider) is str and adapter_provider.strip().upper() != "XENDIT"
        if not is_non_xendit:
            await _enforce_d2c_xendit_first_party_perimeter(
                request=request,
                tenant_ctx=tenant_ctx,
                target_tenant=payload.merchant_slug,
                order_id=generated_order_id,
                derived_amount=payload.total_amount,
                sku_id=str(raw_meta.get("sku") or raw_meta.get("sku_id") or payload.product_name or "PROD_DEFAULT"),
                body_purpose_top=payload.checkout_purpose,
                raw_meta=raw_meta,
                adapter=adapter,
            )

        if not callable(getattr(adapter, "create_dynamic_qris", None)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="UNSUPPORTED_PAYMENT_ADAPTER: Storefront QRIS requires the Xendit Dynamic QRIS adapter.",
            )
        qris_data = await adapter.create_dynamic_qris(
            external_id=generated_order_id,
            amount=payload.total_amount,
            tenant_id=payload.merchant_slug,
            customer_phone=payload.customer_phone,
            metadata={
                "merchant_slug": payload.merchant_slug,
                "canonical_tenant_id": str(getattr(tenant_ctx, "tenant_id", "") or ""),
                "provider": getattr(adapter, "provider", "XENDIT"),
                "credential_profile_id": getattr(adapter, "credential_profile_id", None),
                "customer_name": payload.merchant_name or "Buyer",
                "product_name": payload.product_name,
                "correlation_id": resolved_corr_id,
            },
        )
        return {
            "status": "success",
            "order_id": qris_data.get("external_id"),
            "tenant_id": payload.merchant_slug,
            "total_amount": qris_data.get("amount"),
            "qr_string": qris_data.get("qr_string"),
            "qr_code_url": qris_data.get("qr_code_url"),
            "invoice_url": qris_data.get("invoice_url") or qris_data.get("web_pay_url"),
            "web_pay_url": qris_data.get("web_pay_url") or qris_data.get("invoice_url"),
            "expires_at": qris_data.get("expires_at"),
            "correlation_id": resolved_corr_id,
        }
    except PaymentAuthorizationError as auth_err:
        status_code, detail = build_payment_auth_error_detail(auth_err)
        raise HTTPException(status_code=status_code, detail=detail)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@d2c_router.post("/api/v1/orders/checkout", summary="Submit Full Web Checkout & Trigger Dual QRIS")
@d2c_router.post("/v1/orders/checkout", summary="Submit Full Web Checkout & Trigger Dual QRIS Alias")
@d2c_router.post("/api/v1/order/checkout", summary="Submit Full Web Checkout Alias")
@d2c_router.post("/api/v1/checkout", summary="Direct Checkout Alias")
async def submit_checkout_endpoint(
    payload: CheckoutRequest,
    request: Request = None,
    x_correlation_id: Optional[str] = Header(None, alias="x-correlation-id"),
    x_request_id: Optional[str] = Header(None, alias="x-request-id"),
):
    from app.services.payment.base import PaymentAuthorizationError, PaymentConfigurationError
    from app.core.security.xendit_first_party_allowlist import build_payment_auth_error_detail
    try:
        raw_meta = payload.metadata if isinstance(payload.metadata, dict) else {}
        _reject_client_account_overrides(raw_meta)

        resolved_corr_id = payload.correlation_id or x_correlation_id or x_request_id
        from app.services.tenant_context_resolver import tenant_context_resolver
        from app.services.payment.factory import PaymentAdapterFactory
        import os

        tenant_ctx = await tenant_context_resolver.resolve_context(payload.merchant_slug)
        if not tenant_ctx:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="MERCHANT_QRIS_NOT_CONFIGURED",
            )

        tenant_meta = getattr(tenant_ctx, "metadata", None)
        tenant_meta = tenant_meta if isinstance(tenant_meta, dict) else {}
        pay_cfg = tenant_meta.get("payment_config") if isinstance(tenant_meta.get("payment_config"), dict) else {}
        configured_provider = str(
            pay_cfg.get("active_provider")
            or tenant_meta.get("active_provider")
            or pay_cfg.get("provider")
            or pay_cfg.get("gateway")
            or os.getenv("PAYMENT_GATEWAY_PROVIDER")
            or ""
        ).strip().upper()
        is_non_xendit = configured_provider in ("MIDTRANS", "DUITKU")

        verified_purpose: Optional[str] = None
        if not is_non_xendit:
            try:
                adapter = PaymentAdapterFactory.resolve(tenant_ctx)
            except PaymentAuthorizationError as auth_err:
                status_code, detail = build_payment_auth_error_detail(auth_err)
                raise HTTPException(status_code=status_code, detail=detail)
            except PaymentConfigurationError as cfg_err:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=str(cfg_err),
                )

            order_ref = str(
                (request.headers.get("x-order-id") if request is not None else None)
                or raw_meta.get("order_id")
                or payload.correlation_id
                or ""
            ).strip()
            first_sku = (
                str(payload.items[0].product_id)
                if payload.items
                else str(raw_meta.get("sku") or raw_meta.get("sku_id") or "PROD_DEFAULT")
            )
            verified_purpose = await _enforce_d2c_xendit_first_party_perimeter(
                request=request,
                tenant_ctx=tenant_ctx,
                target_tenant=payload.merchant_slug,
                order_id=order_ref,
                derived_amount=payload.total_amount,
                sku_id=first_sku,
                body_purpose_top=payload.checkout_purpose,
                raw_meta=raw_meta,
                adapter=adapter,
            )

        result = await create_d2c_order_and_dispatch_qris(
            merchant_slug=payload.merchant_slug,
            customer_name=payload.customer_name,
            customer_phone=payload.customer_phone,
            items=[item.model_dump() for item in payload.items],
            total_amount=payload.total_amount,
            is_digital=payload.is_digital,
            delivery_asset_url=payload.delivery_asset_url,
            correlation_id=resolved_corr_id,
            checkout_purpose=verified_purpose,
        )
        return result
    except PaymentAuthorizationError as auth_err:
        status_code, detail = build_payment_auth_error_detail(auth_err)
        raise HTTPException(status_code=status_code, detail=detail)
    except PaymentConfigurationError as cfg_err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(cfg_err),
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@d2c_router.post("/webhooks/payment", summary="Payment Gateway Webhook Listener (Contained)")
@d2c_router.post("/api/v1/webhooks/payment", summary="Payment Gateway Webhook Listener Alias")
@d2c_router.post("/api/v1/webhook/payment", summary="Payment Gateway Webhook Listener Alias 2")
async def payment_webhook_listener(request: Request, x_callback_token: Optional[str] = Header(None)):
    """
    Phase 1 Stage 2 Containment (P0-B):
    Generic unverified payment webhook listener is blocked from mutating orders
    or triggering fulfillment until Stage 3 provider integration.
    """
    logger.warning("[PaymentPerimeterLockdown] Blocked unverified generic payment webhook request.")
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": "UNVERIFIED_WEBHOOK_MUTATION_BLOCKED",
            "message": (
                "UNVERIFIED_WEBHOOK_MUTATION_BLOCKED: Generic payment webhook lacks verified provider "
                "signature and account binding. Mutation path is blocked until Stage 3."
            ),
        },
    )


# =====================================================================
# Phase 1 Stage 2 (P0-A): Mutation Perimeter Lockdown
# =====================================================================

class MarkPaidRequest(BaseModel):
    agent_id: Optional[str] = None
    tenant_id: Optional[str] = None
    notes: Optional[str] = None


@d2c_router.post("/api/v1/orders/{order_id}/mark-paid", summary="Public Mark-Paid Disabled (P0-A Lockdown)")
@d2c_router.post("/v1/orders/{order_id}/mark-paid", summary="Public Mark-Paid Disabled Alias")
async def mark_order_paid_endpoint(
    order_id: str,
    request: Request,
    payload: Optional[MarkPaidRequest] = None,
    authorization: Optional[str] = Header(None),
):
    """
    Phase 1 Stage 2 (P0-A):
    Public /mark-paid is strictly prohibited from performing payment settlement
    or triggering fulfillment / CAPI under any credential (including APP_MASTER_KEY).
    """
    logger.warning(
        "[PaymentPerimeterLockdown] Blocked unauthorized settlement attempt on /mark-paid for order_id=%s",
        order_id,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": "PUBLIC_MARK_PAID_DISABLED",
            "message": (
                "PUBLIC_MARK_PAID_DISABLED: Public /mark-paid endpoint is permanently disabled "
                "for payment settlement. Orders may only settle via verified payment gateway webhooks."
            ),
        },
    )


class UpdateOrderStatusRequest(BaseModel):
    status: str = Field(..., description="Non-settlement administrative status: PENDING, WAITING_PAYMENT, CANCELLED, EXPIRED, FAILED, HOLD")
    notes: Optional[str] = Field(None, description="Catatan internal seller / admin")
    agent_id: Optional[str] = Field(None, description="Ignored for authorization; actor identity comes from verified HMAC header")


@d2c_router.patch("/api/v1/orders/{order_id}/status", summary="Internal Authenticated Non-Settlement Order Status Update")
@d2c_router.patch("/v1/orders/{order_id}/status", summary="Internal Authenticated Non-Settlement Order Status Update Alias")
async def update_order_status_endpoint(
    order_id: str,
    request: Request,
    x_correlation_id: Optional[str] = Header(None, alias="x-correlation-id"),
):
    """
    Phase 1 Stage 2 (P0-A):
    1. Enforces Stage 1 Internal Payment Mutation HMAC + Canonical Tenant Identity + PostgreSQL Replay Store (fail-closed).
    2. Rejects APP_MASTER_KEY and any unauthenticated/spoofed requests.
    3. Strictly forbids transitioning order status to PAID / LUNAS / SETTLED via PATCH /status.
    4. Never dispatches fulfillment or Meta CAPI Purchase events.
    """
    import json
    from datetime import datetime, timezone
    from app.core.tracing import log_structured_event, set_trace_context
    from app.services.whatsapp_service import get_supabase
    from app.core.security.payment_auth_guard import (
        FORBIDDEN_SETTLEMENT_STATUS_VALUES,
        ALLOWED_NON_SETTLEMENT_ADMIN_STATUSES,
        PaymentAuthError,
        ReplayStoreUnavailableError,
        validate_order_status_transition,
        verify_stage2_internal_mutation_request,
    )

    raw_body_bytes = await request.body()
    headers_dict = dict(request.headers)
    raw_query_string = request.scope.get("query_string", b"").decode("latin-1")

    try:
        auth_ctx = verify_stage2_internal_mutation_request(
            headers=headers_dict,
            http_method="PATCH",
            raw_path=request.url.path,
            raw_query_string=raw_query_string,
            order_id=order_id,
            raw_body_bytes=raw_body_bytes,
            db_conn_factory=get_db_connection,
        )
    except ReplayStoreUnavailableError as err:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": err.error_code, "message": err.message},
        )
    except PaymentAuthError as err:
        raise HTTPException(
            status_code=err.http_status,
            detail={"error_code": err.error_code, "message": err.message},
        )

    try:
        body_json = json.loads(raw_body_bytes.decode("utf-8")) if raw_body_bytes else {}
        payload = UpdateOrderStatusRequest(**body_json)
    except Exception as parse_err:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"error_code": "INVALID_PAYLOAD", "message": str(parse_err)},
        )

    raw_status = str(payload.status or "").strip().upper()
    if raw_status in FORBIDDEN_SETTLEMENT_STATUS_VALUES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error_code": "SETTLEMENT_VIA_STATUS_PATCH_FORBIDDEN",
                "message": (
                    f"SETTLEMENT_VIA_STATUS_PATCH_FORBIDDEN: Transitioning order status to '{raw_status}' "
                    "via PATCH /status is strictly prohibited."
                ),
            },
        )

    if raw_status not in ALLOWED_NON_SETTLEMENT_ADMIN_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "error_code": "INVALID_NON_SETTLEMENT_STATUS",
                "message": f"Unsupported non-settlement status '{raw_status}'.",
            },
        )

    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s;", (order_id,))
            order = cur.fetchone()
            if not order:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Pesanan dengan ID '{order_id}' tidak ditemukan.",
                )

            current_status = str(order.get("status") or "").upper()
            try:
                normalized_status = validate_order_status_transition(
                    current_status=current_status,
                    target_status=raw_status,
                    order_id=order_id,
                )
            except PaymentAuthError as trans_err:
                raise HTTPException(
                    status_code=trans_err.http_status,
                    detail={"error_code": trans_err.error_code, "message": trans_err.message},
                )

            tenant_slug = str(order.get("tenant_slug") or auth_ctx.order_context.tenant_slug or "")
            corr_id = x_correlation_id or order.get("correlation_id") or order_id
            set_trace_context(correlation_id=corr_id, tenant_id=tenant_slug)

            cur.execute(
                """
                UPDATE orders 
                SET status = %s, updated_at = NOW()
                WHERE id = %s
                RETURNING id, tenant_slug, product_title, gross_amount, customer_name, customer_phone, customer_email, fbclid, status, updated_at;
                """,
                (normalized_status, order_id),
            )
            updated_order = dict(cur.fetchone())
            conn.commit()
    finally:
        conn.close()

    supabase = get_supabase()
    if supabase:
        try:
            supabase.table("orders").update({
                "status": normalized_status,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", order_id).execute()
        except Exception as sb_err:
            logger.warning(f"[Supabase Status Update Note] {sb_err}")

    log_structured_event(
        service="order_management",
        event_type="ORDER_STATUS_INTERNAL_NON_SETTLEMENT_UPDATE",
        entity_type="order",
        entity_id=order_id,
        status="SUCCESS",
        tenant_id=auth_ctx.canonical_tenant_id,
        correlation_id=corr_id,
        extra_metadata={
            "previous_status": current_status,
            "new_status": normalized_status,
            "verified_actor_id": auth_ctx.actor_id,
            "hmac_key_id": auth_ctx.key_id,
            "notes": payload.notes,
        },
    )

    return {
        "success": True,
        "order_id": str(updated_order["id"]),
        "previous_status": current_status,
        "status": normalized_status,
        "gross_amount": float(updated_order["gross_amount"]),
        "tenant_id": auth_ctx.canonical_tenant_id,
        "tenant_slug": tenant_slug,
        "actor_id": auth_ctx.actor_id,
        "capi_dispatched": False,
        "message": f"Status pesanan '{order_id}' berhasil diubah dari {current_status} ke {normalized_status}.",
    }


@d2c_router.post("/api/v1/orders/{order_id}/approve-and-deliver", summary="Approve & Deliver Contained (P0-A Hold)")
@d2c_router.post("/v1/orders/{order_id}/approve-and-deliver", summary="Approve & Deliver Contained Alias")
async def approve_and_deliver_order_endpoint(
    order_id: str,
    request: Request,
):
    """
    Phase 1 Stage 2 Final Security Containment (P0-A):
    Until Stage 4 provenance guard is installed, /approve-and-deliver is strictly
    prohibited from triggering fulfillment regardless of whether the order has status
    PAID or SETTLED. Internal HMAC is NOT proof of settlement.
    """
    from app.core.security.payment_auth_guard import (
        PaymentAuthError,
        ReplayStoreUnavailableError,
        verify_stage2_internal_mutation_request,
    )

    raw_body_bytes = await request.body()
    headers_dict = dict(request.headers)
    raw_query_string = request.scope.get("query_string", b"").decode("latin-1")

    try:
        auth_ctx = verify_stage2_internal_mutation_request(
            headers=headers_dict,
            http_method="POST",
            raw_path=request.url.path,
            raw_query_string=raw_query_string,
            order_id=order_id,
            raw_body_bytes=raw_body_bytes,
            db_conn_factory=get_db_connection,
        )
    except ReplayStoreUnavailableError as err:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error_code": err.error_code, "message": err.message},
        )
    except PaymentAuthError as err:
        raise HTTPException(
            status_code=err.http_status,
            detail={"error_code": err.error_code, "message": err.message},
        )

    logger.warning(
        "[PaymentPerimeterLockdown] Premature fulfillment blocked on approve-and-deliver for order %s (Stage 4 Hold).",
        order_id,
    )
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "error_code": "FULFILLMENT_PREMATURE_STAGE4_HOLD",
            "message": (
                f"FULFILLMENT_PREMATURE_STAGE4_HOLD: /approve-and-deliver is contained and prohibited from "
                "triggering fulfillment until Stage 4 cryptographic settlement provenance verification is installed. "
                "Internal HMAC is not considered proof of settlement."
            ),
        },
    )


# =====================================================================
# aiohttp Handlers & Registrar (Dual-Runner Railway Compliance)
# =====================================================================

async def aiohttp_mark_order_paid(request):
    from aiohttp import web
    order_id = request.match_info.get("order_id", "")
    logger.warning(
        "[PaymentPerimeterLockdown] Blocked aiohttp settlement attempt on /mark-paid for order_id=%s",
        order_id,
    )
    return web.json_response(
        {
            "success": False,
            "error_code": "PUBLIC_MARK_PAID_DISABLED",
            "detail": (
                "PUBLIC_MARK_PAID_DISABLED: Public /mark-paid endpoint is permanently disabled "
                "for payment settlement."
            ),
        },
        status=403,
    )


async def aiohttp_update_order_status(request):
    import json
    from aiohttp import web
    from datetime import datetime, timezone
    from app.services.whatsapp_service import get_supabase
    from app.core.security.payment_auth_guard import (
        FORBIDDEN_SETTLEMENT_STATUS_VALUES,
        ALLOWED_NON_SETTLEMENT_ADMIN_STATUSES,
        PaymentAuthError,
        ReplayStoreUnavailableError,
        validate_order_status_transition,
        verify_stage2_internal_mutation_request,
    )

    order_id = request.match_info.get("order_id", "")
    raw_body_bytes = await request.read()
    headers_dict = dict(request.headers)
    raw_query_string = request.query_string or ""

    try:
        auth_ctx = verify_stage2_internal_mutation_request(
            headers=headers_dict,
            http_method="PATCH",
            raw_path=request.path,
            raw_query_string=raw_query_string,
            order_id=order_id,
            raw_body_bytes=raw_body_bytes,
            db_conn_factory=get_db_connection,
        )
    except ReplayStoreUnavailableError as err:
        return web.json_response(
            {"success": False, "error_code": err.error_code, "detail": err.message},
            status=503,
        )
    except PaymentAuthError as err:
        return web.json_response(
            {"success": False, "error_code": err.error_code, "detail": err.message},
            status=err.http_status,
        )

    try:
        body_json = json.loads(raw_body_bytes.decode("utf-8")) if raw_body_bytes else {}
    except Exception as parse_err:
        return web.json_response(
            {"success": False, "error_code": "INVALID_PAYLOAD", "detail": str(parse_err)},
            status=422,
        )

    raw_status = str(body_json.get("status") or "").strip().upper()
    if raw_status in FORBIDDEN_SETTLEMENT_STATUS_VALUES:
        return web.json_response(
            {
                "success": False,
                "error_code": "SETTLEMENT_VIA_STATUS_PATCH_FORBIDDEN",
                "detail": (
                    f"SETTLEMENT_VIA_STATUS_PATCH_FORBIDDEN: Transitioning order status to '{raw_status}' "
                    "via PATCH /status is strictly prohibited."
                ),
            },
            status=403,
        )

    if raw_status not in ALLOWED_NON_SETTLEMENT_ADMIN_STATUSES:
        return web.json_response(
            {
                "success": False,
                "error_code": "INVALID_NON_SETTLEMENT_STATUS",
                "detail": f"Unsupported non-settlement status '{raw_status}'.",
            },
            status=422,
        )

    conn = get_db_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM orders WHERE id = %s;", (order_id,))
            order = cur.fetchone()
            if not order:
                return web.json_response(
                    {"success": False, "detail": f"Pesanan '{order_id}' tidak ditemukan."},
                    status=404,
                )
            current_status = str(order.get("status") or "").upper()
            try:
                normalized_status = validate_order_status_transition(
                    current_status=current_status,
                    target_status=raw_status,
                    order_id=order_id,
                )
            except PaymentAuthError as trans_err:
                return web.json_response(
                    {
                        "success": False,
                        "error_code": trans_err.error_code,
                        "detail": trans_err.message,
                    },
                    status=trans_err.http_status,
                )
            tenant_slug = str(order.get("tenant_slug") or auth_ctx.order_context.tenant_slug or "")
            cur.execute(
                """
                UPDATE orders 
                SET status = %s, updated_at = NOW()
                WHERE id = %s
                RETURNING id, tenant_slug, product_title, gross_amount, status, updated_at;
                """,
                (normalized_status, order_id),
            )
            updated_order = dict(cur.fetchone())
            conn.commit()
    finally:
        conn.close()

    supabase = get_supabase()
    if supabase:
        try:
            supabase.table("orders").update({
                "status": raw_status,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", order_id).execute()
        except Exception as sb_err:
            logger.warning(f"[Supabase Status Update Note] {sb_err}")

    return web.json_response(
        {
            "success": True,
            "order_id": str(updated_order["id"]),
            "previous_status": current_status,
            "status": raw_status,
            "gross_amount": float(updated_order["gross_amount"]),
            "tenant_id": auth_ctx.canonical_tenant_id,
            "tenant_slug": tenant_slug,
            "actor_id": auth_ctx.actor_id,
            "capi_dispatched": False,
        },
        status=200,
    )


async def aiohttp_approve_and_deliver_order(request):
    from aiohttp import web
    from app.core.security.payment_auth_guard import (
        PaymentAuthError,
        ReplayStoreUnavailableError,
        verify_stage2_internal_mutation_request,
    )

    order_id = request.match_info.get("order_id", "")
    raw_body_bytes = await request.read()
    headers_dict = dict(request.headers)
    raw_query_string = request.query_string or ""

    try:
        auth_ctx = verify_stage2_internal_mutation_request(
            headers=headers_dict,
            http_method="POST",
            raw_path=request.path,
            raw_query_string=raw_query_string,
            order_id=order_id,
            raw_body_bytes=raw_body_bytes,
            db_conn_factory=get_db_connection,
        )
    except ReplayStoreUnavailableError as err:
        return web.json_response(
            {"success": False, "error_code": err.error_code, "detail": err.message},
            status=503,
        )
    except PaymentAuthError as err:
        return web.json_response(
            {"success": False, "error_code": err.error_code, "detail": err.message},
            status=err.http_status,
        )

    logger.warning(
        "[PaymentPerimeterLockdown] Premature fulfillment blocked on aiohttp approve-and-deliver for order %s (Stage 4 Hold).",
        order_id,
    )
    return web.json_response(
        {
            "success": False,
            "error_code": "FULFILLMENT_PREMATURE_STAGE4_HOLD",
            "detail": (
                f"FULFILLMENT_PREMATURE_STAGE4_HOLD: /approve-and-deliver is contained and prohibited from "
                "triggering fulfillment until Stage 4 cryptographic settlement provenance verification is installed. "
                "Internal HMAC is not considered proof of settlement."
            ),
        },
        status=403,
    )


def register_d2c_order_routes(app):
    """Mendaftarkan rute D2C orders ke aplikasi aiohttp."""
    existing_posts = {
        getattr(getattr(r, "resource", None), "canonical", None)
        for r in app.router.routes()
        if getattr(r, "method", None) == "POST"
    }
    existing_patches = {
        getattr(getattr(r, "resource", None), "canonical", None)
        for r in app.router.routes()
        if getattr(r, "method", None) == "PATCH"
    }
    if "/api/v1/orders/{order_id}/mark-paid" not in existing_posts:
        app.router.add_post("/api/v1/orders/{order_id}/mark-paid", aiohttp_mark_order_paid)
    if "/v1/orders/{order_id}/mark-paid" not in existing_posts:
        app.router.add_post("/v1/orders/{order_id}/mark-paid", aiohttp_mark_order_paid)
    if "/api/v1/orders/{order_id}/approve-and-deliver" not in existing_posts:
        app.router.add_post("/api/v1/orders/{order_id}/approve-and-deliver", aiohttp_approve_and_deliver_order)
    if "/v1/orders/{order_id}/approve-and-deliver" not in existing_posts:
        app.router.add_post("/v1/orders/{order_id}/approve-and-deliver", aiohttp_approve_and_deliver_order)
    if "/api/v1/orders/{order_id}/status" not in existing_patches:
        app.router.add_patch("/api/v1/orders/{order_id}/status", aiohttp_update_order_status)
    if "/v1/orders/{order_id}/status" not in existing_patches:
        app.router.add_patch("/v1/orders/{order_id}/status", aiohttp_update_order_status)
