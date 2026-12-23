"""app/routes/billing_routes.py
Internal & Billing Engine Routes (Gate 2 Hardened - Opsi 2).

Architectural Authority:
- Kalkulasi prorata upgrade resmi dari backend.
- Endpoint mutasi (pay & topup-session) wajib signed inter-service auth dan tunduk
  pada SAAS_BILLING_STAGE3_HOLD=true.
- Pelunasan webhook SaaS Billing hanya diizinkan melalui single ingress
  app/routes/xendit.py -> fn_settle_saas_billing_webhook.
"""

import logging
import uuid
from typing import Any, Dict, Optional
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.security.inter_service_auth import (
    enforce_tenant_boundary,
    verify_inter_service_tenant_boundary,
)
from app.services.billing_service import (
    BillingDatabaseUnavailableError,
    BillingStage3HoldError,
    BillingTenantNotFoundError,
    ProrationResult,
    billing_service,
)
from app.services.saas_billing_service import (
    AI_QUOTA_TOPUP_DISABLED_WAVE1_ERROR_CODE,
    SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
    STAGE3_BILLING_HOLD_ERROR_CODE,
    STAGE3_BILLING_HOLD_MESSAGE,
    calculate_saas_billing_lifecycle,
    is_stage3_billing_hold_active,
)

logger = logging.getLogger("BILLING_ROUTES")

billing_router = APIRouter(prefix="/api/v1/billing", tags=["Billing & Prorata Engine"])


class ProrationCalculateRequest(BaseModel):
    tenant_id: str = Field(..., description="ID atau slug tenant yang ingin upgrade")
    new_tier: Optional[str] = Field(None, description="Tier target baru e.g. PRO_SCALE, TEAM_SCALE, ENTERPRISE, ADS_PERFORMANCE")
    addon_sku: Optional[str] = Field(None, description="Opsional: SKU add-on (mis. SHOP-DYNAMIC-QRIS)")
    billing_cycle: Optional[str] = Field(None, description="Opsional: monthly, semiannual, annual")
    duration_months: Optional[int] = Field(None, description="Opsional: 1, 6, atau 12 bulan")
    days_remaining: Optional[int] = Field(None, description="Diabaikan server-side (SSOT DB only)")
    current_tier: Optional[str] = Field(None, description="Diabaikan server-side (SSOT DB only)")


class InvoicePayWebhookRequest(BaseModel):
    payment_ref: Optional[str] = Field(None, description="Kode referensi pembayaran dari gateway / bank")


class TopupSessionRequest(BaseModel):
    tenant_id: str = Field(..., description="UUID kanonik tenant yang akan melakukan top-up kuota sesi")
    tenant_slug: Optional[str] = Field(None, description="Opsional; diverifikasi cocok dengan slug milik tenant_id di DB")
    package_id: str = Field("topup_100", description="ID paket: topup_100 (100 sesi - Rp 49.000) atau topup_250 (250 sesi - Rp 99.000)")
    idempotency_key: Optional[str] = Field(None, description="Idempotency key untuk mencegah penerbitan invoice ganda")
    customer_phone: Optional[str] = Field(None, description="Nomor telepon admin/merchant")
    customer_email: Optional[str] = Field(None, description="Email admin/merchant")


def _map_proration_exception(err: Exception) -> HTTPException:
    if isinstance(err, BillingTenantNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "TENANT_NOT_FOUND", "message": str(err)},
        )
    if isinstance(err, BillingDatabaseUnavailableError):
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "BILLING_DB_UNAVAILABLE", "message": str(err)},
        )
    if isinstance(err, BillingStage3HoldError):
        return HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error": STAGE3_BILLING_HOLD_ERROR_CODE, "message": str(err)},
        )
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=f"Gagal menghitung prorata upgrade: {str(err)}",
    )


def _preview_upgrade_via_saas_lifecycle(
    *,
    tenant_id_or_slug: str,
    new_tier: Optional[str] = None,
    addon_sku: Optional[str] = None,
    billing_cycle: Optional[str] = None,
    duration_months: Optional[int] = None,
) -> ProrationResult:
    """Single read-only preview path backed directly by saas_billing_service.calculate_saas_billing_lifecycle()."""
    from app.services import billing_service as billing_service_mod

    supabase = billing_service_mod.get_supabase()
    if not supabase:
        raise BillingDatabaseUnavailableError(
            "BILLING_DB_UNAVAILABLE: Koneksi database billing tidak tersedia."
        )

    clean_key = str(tenant_id_or_slug or "").strip().lower()
    is_uuid = False
    try:
        uuid.UUID(clean_key)
        is_uuid = True
    except (ValueError, AttributeError):
        is_uuid = False

    try:
        query = supabase.table("tenants").select(
            "id, slug, tier, status, subscription_tier, subscription_status, "
            "subscription_ends_at, trial_ends_at, metadata"
        )
        t_res = (query.eq("id", clean_key) if is_uuid else query.eq("slug", clean_key)).maybe_single().execute()
    except Exception as db_err:
        logger.error(f"[BillingRoutes] Tenant lookup DB failure: {db_err}")
        raise BillingDatabaseUnavailableError(
            f"BILLING_DB_UNAVAILABLE: Gagal membaca data tenant: {db_err}"
        ) from db_err

    if not t_res or not t_res.data:
        raise BillingTenantNotFoundError(
            f"TENANT_NOT_FOUND: Tenant '{clean_key}' tidak ditemukan."
        )

    tenant_row = dict(t_res.data)
    try:
        target, lifecycle = calculate_saas_billing_lifecycle(
            tenant=tenant_row,
            plan_tier=new_tier,
            addon_sku=addon_sku,
            billing_cycle=billing_cycle,
            duration_months=duration_months,
            unique_code=0,
        )
    except PermissionError as perm_err:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"error": str(perm_err) or "ADDON_NOT_AVAILABLE", "message": "Add-on atau paket belum tersedia."},
        ) from perm_err
    except ValueError as val_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": str(val_err) or "INVALID_BILLING_TARGET", "message": "Target paket tidak valid."},
        ) from val_err

    billing_mode = str(lifecycle.get("billing_mode") or "UPGRADE_PRORATION")
    days_remaining = int(lifecycle.get("days_remaining") or 0)
    payable_amount = int(lifecycle["payable_amount_idr"])
    renewal_date_iso = str(lifecycle.get("renewal_date") or "") or None
    current_tier = str(lifecycle.get("current_tier") or "CHECKOUT_LITE")
    new_tier_canonical = str(target.get("canonical_tier") or target.get("target_sku") or new_tier or "").strip().upper()
    invoice_type = (
        "UPGRADE_PRORATION_PREVIEW"
        if billing_mode == "UPGRADE_PRORATION"
        else f"{billing_mode}_PREVIEW"
    )
    renewal_label = renewal_date_iso[:10] if renewal_date_iso else "-"
    summary = (
        f"Preview {billing_mode} dari {current_tier} ke {new_tier_canonical} (Sisa {days_remaining} hari). "
        f"Estimasi Tagihan: Rp {payable_amount:,.0f}. Tanggal referensi siklus: {renewal_label}."
    )
    return ProrationResult(
        tenant_id=str(tenant_row.get("id") or clean_key),
        tenant_slug=str(tenant_row.get("slug") or clean_key),
        current_tier=current_tier,
        new_tier=new_tier_canonical,
        current_tier_price=int(lifecycle.get("current_tier_price") or 0),
        new_tier_price=int(lifecycle.get("new_tier_price") or lifecycle["gross_amount"]),
        days_remaining=days_remaining,
        total_cycle_days=30,
        prorated_amount=payable_amount,
        renewal_date=renewal_date_iso,
        invoice_id="",
        invoice_type=invoice_type,
        billing_mode=billing_mode,
        status="preview",
        summary_message=summary,
        gross_amount=int(lifecycle["gross_amount"]),
        ssot_amount_idr=int(target["ssot_amount_idr"]),
        proration_credit_idr=int(lifecycle["proration_credit_idr"]),
        unique_code=int(lifecycle["unique_code"]),
        invoice_amount=int(lifecycle["invoice_amount"]),
        payable_amount_idr=payable_amount,
        duration_months=int(target["duration_months"]),
        is_upgrade=bool(lifecycle["is_upgrade"]),
        is_renewal=bool(lifecycle["is_renewal"]),
    )


@billing_router.post(
    "/prorate-upgrade",
    response_model=ProrationResult,
    status_code=status.HTTP_200_OK,
    summary="Calculate Prorated Upgrade Billing (Read-Only Preview via SSOT Lifecycle)",
)
async def calculate_prorate_upgrade_endpoint(
    payload: ProrationCalculateRequest = Body(...),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    enforce_tenant_boundary(
        authenticated_tenant_id=authenticated_tenant,
        target_tenant_id=payload.tenant_id,
        context_desc="billing_prorate_upgrade",
    )
    try:
        # Strict SSOT Read-Only Preview: uses exact same lifecycle engine as create_saas_billing_invoice()
        return _preview_upgrade_via_saas_lifecycle(
            tenant_id_or_slug=payload.tenant_id,
            new_tier=payload.new_tier,
            addon_sku=payload.addon_sku,
            billing_cycle=payload.billing_cycle,
            duration_months=payload.duration_months,
        )
    except HTTPException:
        raise
    except Exception as err:
        raise _map_proration_exception(err)


@billing_router.get(
    "/prorate-upgrade",
    response_model=ProrationResult,
    status_code=status.HTTP_200_OK,
    summary="Calculate Prorated Upgrade Billing (GET Read-Only Preview, HMAC Protected)",
)
async def get_prorate_upgrade_endpoint(
    tenant_id: str = Query(..., description="ID atau slug tenant yang ingin upgrade"),
    new_tier: Optional[str] = Query(None, description="Tier target baru"),
    addon_sku: Optional[str] = Query(None, description="Opsional: SKU add-on"),
    billing_cycle: Optional[str] = Query(None, description="Opsional: monthly, semiannual, annual"),
    duration_months: Optional[int] = Query(None, description="Opsional: 1, 6, atau 12 bulan"),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    enforce_tenant_boundary(
        authenticated_tenant_id=authenticated_tenant,
        target_tenant_id=tenant_id,
        context_desc="billing_prorate_upgrade_get",
    )
    try:
        return _preview_upgrade_via_saas_lifecycle(
            tenant_id_or_slug=tenant_id,
            new_tier=new_tier,
            addon_sku=addon_sku,
            billing_cycle=billing_cycle,
            duration_months=duration_months,
        )
    except HTTPException:
        raise
    except Exception as err:
        raise _map_proration_exception(err)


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
    status_code=status.HTTP_410_GONE,
    summary="AI Session Quota Top-Up (Parked / Disabled in Wave 1)",
)
async def topup_session_endpoint(
    payload: TopupSessionRequest = Body(...),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    """Wave 1 hard gate: AI quota top-up is unconditionally disabled regardless of SAAS_BILLING_STAGE3_HOLD."""
    # Hard fail-closed gate runs FIRST (before Stage 3 hold check, DB lookup, or Xendit call)
    # so behavior is 100% identical whether SAAS_BILLING_STAGE3_HOLD is true or false.
    _ = (payload, authenticated_tenant, idempotency_key_header)
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail={
            "success": False,
            "fail_closed": True,
            "error": AI_QUOTA_TOPUP_DISABLED_WAVE1_ERROR_CODE,
            "error_code": AI_QUOTA_TOPUP_DISABLED_WAVE1_ERROR_CODE,
            "message": (
                "Fitur top-up kuota sesi AI diparkir pada Wave 1. "
                "Tidak ada invoice DB maupun tagihan Xendit yang dibuat."
            ),
        },
    )
