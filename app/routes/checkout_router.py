"""app/routes/checkout_router.py
Dual Delivery Checkout Endpoint.
"""

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from pydantic import BaseModel
import os
from datetime import datetime
from typing import Any, Dict, Optional
from app.utils.phone_sanitizer import sanitize_phone_number
from app.services.whatsapp_dispatcher import dispatch_whatsapp_qris
from app.services.tenant_context_resolver import tenant_context_resolver
from app.services.payment.base import PaymentAuthorizationError, PaymentConfigurationError
from app.services.payment.factory import PaymentAdapterFactory
from app.services.payment.manual_adapter import ManualTransferAdapter
from app.core.security.xendit_first_party_allowlist import (
    build_payment_auth_error_detail,
    enforce_direct_xendit_qris_allowlist,
    XenditFirstPartyAllowlistError,
)

checkout_api_router = APIRouter(prefix="/v1/orders", tags=["Checkout"])


class CreateOrderRequest(BaseModel):
    merchant_slug: str
    merchant_name: str
    product_name: str
    customer_phone: str
    total_amount: int
    checkout_purpose: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None


@checkout_api_router.post("/qris-checkout")
async def handle_qris_checkout(
    payload: CreateOrderRequest,
    background_tasks: BackgroundTasks,
    request: Request = None,
):
    raw_meta = payload.metadata if isinstance(payload.metadata, dict) else {}
    for override_key in ("credential_profile_id", "expected_provider_account_id", "provider_account_id"):
        if override_key in raw_meta:
            raise HTTPException(
                status_code=403,
                detail={
                    "error_code": "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN",
                    "message": f"Client-supplied '{override_key}' is strictly prohibited.",
                },
            )

    clean_phone = sanitize_phone_number(payload.customer_phone)
    if not clean_phone:
        raise HTTPException(status_code=400, detail="Format nomor WhatsApp tidak valid.")

    order_id = f"ORD-{payload.merchant_slug.upper()[:4]}-{int(datetime.now().timestamp())}"

    # 1. Resolve tenant context & payment method (P0-B & P0-C: Fail-Closed, Direct Tenant Rail Disabled)
    tenant_ctx = await tenant_context_resolver.resolve_context(payload.merchant_slug)
    if not tenant_ctx:
        raise HTTPException(
            status_code=422,
            detail="MERCHANT_QRIS_NOT_CONFIGURED",
        )

    try:
        adapter = PaymentAdapterFactory.resolve(tenant_ctx)
    except PaymentAuthorizationError as auth_err:
        status_code, detail = build_payment_auth_error_detail(auth_err)
        raise HTTPException(status_code=status_code, detail=detail)
    except PaymentConfigurationError as cfg_err:
        raise HTTPException(
            status_code=422,
            detail=str(cfg_err),
        )

    if isinstance(adapter, ManualTransferAdapter):
        raise HTTPException(
            status_code=422,
            detail="DIRECT_TENANT_RAIL_DISABLED: Manual transfer and static QRIS checkout are disabled.",
        )

    # Legacy unmounted router defense-in-depth: block Xendit Dynamic QRIS fail-closed
    # unless explicitly authorized by the canonical allowlist perimeter.
    adapter_provider = getattr(adapter, "provider", None)
    is_non_xendit = type(adapter_provider) is str and adapter_provider.strip().upper() != "XENDIT"
    if not is_non_xendit:
        try:
            enforce_direct_xendit_qris_allowlist(
                checkout_purpose=None,
                resolved_canonical_tenant_id=None,
                credential_profile=getattr(adapter, "credential_profile", None),
                provider=(adapter_provider if type(adapter_provider) is str else "XENDIT"),
                caller="checkout_router.handle_qris_checkout",
            )
        except XenditFirstPartyAllowlistError as allow_err:
            status_code, detail = build_payment_auth_error_detail(allow_err)
            raise HTTPException(status_code=status_code, detail=detail)

    # Buat transaksi QRIS dinamis via Native Payment Gateway
    if not callable(getattr(adapter, "create_dynamic_qris", None)):
        raise HTTPException(
            status_code=422,
            detail="UNSUPPORTED_PAYMENT_ADAPTER: Checkout requires the Xendit Dynamic QRIS adapter.",
        )
    qris_res = await adapter.create_dynamic_qris(
        external_id=order_id,
        amount=payload.total_amount,
        tenant_id=payload.merchant_slug,
        customer_phone=clean_phone,
        metadata={
            "merchant_slug": payload.merchant_slug,
            "canonical_tenant_id": str(getattr(tenant_ctx, "tenant_id", "") or ""),
            "provider": getattr(adapter, "provider", "XENDIT"),
            "credential_profile_id": getattr(adapter, "credential_profile_id", None),
            "customer_name": payload.merchant_name,
            "product_name": payload.product_name,
        },
    )
    qris_image_url = qris_res.get("qr_code_url") or qris_res.get("qr_string_image_url")
    wa_token = os.getenv("META_WA_TOKEN", "")
    wa_phone_id = os.getenv("META_WA_PHONE_NUMBER_ID", "")

    # 2. Jadwalkan pengiriman WhatsApp di background task (Non-blocking UI)
    background_tasks.add_task(
        dispatch_whatsapp_qris,
        raw_phone=clean_phone,
        merchant_name=payload.merchant_name,
        product_name=payload.product_name,
        order_id=order_id,
        total_amount=payload.total_amount,
        qris_image_url=qris_image_url,
        wa_token=wa_token,
        wa_phone_number_id=wa_phone_id,
    )

    # 3. Respon cepat ke Frontend Web Checkout
    return {
        "status": "success",
        "order_id": order_id,
        "total_amount": payload.total_amount,
        "qr_code_url": qris_image_url,
        "qr_string": qris_res.get("qr_string"),
        "invoice_url": qris_res.get("invoice_url") or qris_res.get("web_pay_url"),
        "web_pay_url": qris_res.get("web_pay_url") or qris_res.get("invoice_url"),
        "expires_in_seconds": 900,
    }
