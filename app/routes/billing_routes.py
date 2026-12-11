"""app/routes/billing_routes.py
Internal & Billing Engine Routes (Gate 2 Hardened - Opsi 2).

Architectural Authority:
- Kalkulasi prorata upgrade resmi dari backend.
- Endpoint mutasi (pay & topup-session) wajib signed inter-service auth dan tunduk
  pada SAAS_BILLING_STAGE3_HOLD=true.
- Pelunasan webhook SaaS Billing hanya diizinkan melalui single ingress
  app/routes/xendit.py -> fn_settle_saas_billing_webhook.
"""

import time
import logging
from typing import Optional
from fastapi import APIRouter, Body, Depends, HTTPException, status
from pydantic import BaseModel, Field

from app.core.security.inter_service_auth import (
    enforce_tenant_boundary,
    verify_inter_service_tenant_boundary,
)
from app.services.billing_service import billing_service, ProrationResult
from app.services.saas_billing_service import (
    SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
    STAGE3_BILLING_HOLD_ERROR_CODE,
    STAGE3_BILLING_HOLD_MESSAGE,
    is_stage3_billing_hold_active,
)

logger = logging.getLogger("BILLING_ROUTES")

billing_router = APIRouter(prefix="/api/v1/billing", tags=["Billing & Prorata Engine"])


class ProrationCalculateRequest(BaseModel):
    tenant_id: str = Field(..., description="ID atau slug tenant yang ingin upgrade")
    new_tier: str = Field(..., description="Tier target baru e.g. PRO_SCALE, TEAM_SCALE, ENTERPRISE, ADS_PERFORMANCE")
    days_remaining: Optional[int] = Field(None, description="Sisa hari siklus (opsional untuk override kalkulasi)")
    current_tier: Optional[str] = Field(None, description="Tier saat ini (opsional untuk override)")


class InvoicePayWebhookRequest(BaseModel):
    payment_ref: Optional[str] = Field(None, description="Kode referensi pembayaran dari gateway / bank")


class TopupSessionRequest(BaseModel):
    tenant_slug: str = Field(..., description="Slug tenant yang akan melakukan top-up kuota sesi")
    package_id: str = Field("topup_100", description="ID paket: topup_100 (100 sesi - Rp 49.000) atau topup_250 (250 sesi - Rp 99.000)")
    customer_phone: Optional[str] = Field(None, description="Nomor telepon admin/merchant")
    customer_email: Optional[str] = Field(None, description="Email admin/merchant")


@billing_router.post(
    "/prorate-upgrade",
    response_model=ProrationResult,
    status_code=status.HTTP_200_OK,
    summary="Calculate Prorated Upgrade Billing & Generate Pending Invoice",
)
async def calculate_prorate_upgrade_endpoint(
    payload: ProrationCalculateRequest = Body(...),
):
    try:
        result = await billing_service.calculate_upgrade_proration(
            tenant_id_or_slug=payload.tenant_id,
            new_tier=payload.new_tier,
            override_days_remaining=payload.days_remaining,
            override_current_tier=payload.current_tier,
        )
        return result
    except Exception as err:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal menghitung prorata upgrade: {str(err)}",
        )


@billing_router.get(
    "/invoices/{invoice_id}",
    status_code=status.HTTP_200_OK,
    summary="Get Billing Invoice by ID",
)
async def get_invoice_endpoint(
    invoice_id: str,
    _authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    invoice = billing_service.get_invoice(invoice_id)
    if not invoice:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Invoice '{invoice_id}' tidak ditemukan.")
    return invoice


@billing_router.post(
    "/invoices/{invoice_id}/pay",
    status_code=status.HTTP_200_OK,
    summary="Retired Legacy Settlement Hook (Locked & Routed via Single-Ingress Xendit Webhook)",
)
async def pay_invoice_webhook_endpoint(
    invoice_id: str,
    payload: Optional[InvoicePayWebhookRequest] = None,
    _authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    """Gate 2 Hardening: direct invoice pay hook is blocked under Stage 3 hold and retired
    so settlement only occurs via app/routes/xendit.py -> fn_settle_saas_billing_webhook.
    """
    if is_stage3_billing_hold_active():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "success": False,
                "fail_closed": True,
                "billing_hold": True,
                "stage3_hold": True,
                "error": STAGE3_BILLING_HOLD_ERROR_CODE,
                "message": STAGE3_BILLING_HOLD_MESSAGE,
            },
        )
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "success": False,
            "fail_closed": True,
            "error": SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
            "message": "Direct invoice pay hook is retired. Settlement is strictly executed via /api/v1/webhooks/xendit.",
        },
    )


@billing_router.post(
    "/topup-session",
    status_code=status.HTTP_200_OK,
    summary="Create Official Xendit Invoice for AI Session Quota Top-Up",
)
async def topup_session_endpoint(
    payload: TopupSessionRequest = Body(...),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    """Authoritative server-priced AI session quota top-up (locked under Stage 3 Hold)."""
    if is_stage3_billing_hold_active():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "success": False,
                "fail_closed": True,
                "billing_hold": True,
                "stage3_hold": True,
                "error": STAGE3_BILLING_HOLD_ERROR_CODE,
                "message": STAGE3_BILLING_HOLD_MESSAGE,
            },
        )

    from app.services.xendit_service import xendit_service
    from app.services.whatsapp_service import get_supabase

    clean_slug = payload.tenant_slug.strip().lower()
    enforce_tenant_boundary(
        authenticated_tenant_id=authenticated_tenant,
        target_tenant_id=clean_slug,
        context_desc="billing_topup_session",
    )

    # Server-authoritative catalog only (no client price/sessions override)
    if payload.package_id == "topup_250":
        sessions = 250
        amount = 99000
    elif payload.package_id == "topup_100":
        sessions = 100
        amount = 49000
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Paket top-up '{payload.package_id}' tidak terdaftar di katalog SSOT.",
        )

    supabase = get_supabase()
    tenant_name = clean_slug
    customer_phone = payload.customer_phone
    customer_email = payload.customer_email

    if supabase:
        try:
            res = supabase.from_("tenants").select("id, name, slug, metadata").eq("slug", clean_slug).maybe_single().execute()
            if not res or not res.data:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Tenant '{clean_slug}' tidak ditemukan.")
            tenant_name = res.data.get("name") or clean_slug
            meta = res.data.get("metadata") or {}
            if not customer_phone:
                customer_phone = meta.get("whatsapp_number") or meta.get("phone")
            if not customer_email:
                customer_email = meta.get("email")
        except HTTPException:
            raise
        except Exception as err:
            logger.warning(f"[TOPUP_TENANT_FETCH_WARN] {err}")

    external_id = f"TOPUP-{clean_slug}-{sessions}-{int(time.time())}"
    product_title = f"Top-Up Kuota Sesi AI (+{sessions} Sesi) - {tenant_name}"

    try:
        inv_res = await xendit_service.create_invoice(
            external_id=external_id,
            amount=amount,
            product_name=product_title,
            customer_phone=customer_phone,
            customer_email=customer_email,
            tenant_id=clean_slug,
        )
    except Exception as xerr:
        logger.error(f"[XENDIT_TOPUP_ERROR] {xerr}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal menerbitkan invoice Xendit: {str(xerr)}",
        )

    invoice_url = inv_res.get("invoice_url") or inv_res.get("web_pay_url")
    invoice_id = inv_res.get("id") or external_id

    return {
        "status": "success",
        "invoice_id": invoice_id,
        "invoice_url": invoice_url,
        "external_id": external_id,
        "sessions": sessions,
        "amount": amount,
        "package_id": payload.package_id,
        "tenant_slug": clean_slug,
        "message": f"Invoice Xendit untuk +{sessions} sesi AI berhasil diterbitkan.",
    }
