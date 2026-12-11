"""app/routes/billing_routes.py
Internal & Billing Engine Routes (Gate 2 Hardened - Opsi 2).

Architectural Authority:
- Kalkulasi prorata upgrade resmi dari backend.
- Endpoint mutasi (pay & topup-session) wajib signed inter-service auth dan tunduk
  pada SAAS_BILLING_STAGE3_HOLD=true.
- Pelunasan webhook SaaS Billing hanya diizinkan melalui single ingress
  app/routes/xendit.py -> fn_settle_saas_billing_webhook.
"""

import hashlib
import time
import logging
import uuid
from typing import Any, Dict, Optional
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.billing_pricing_ssot import TOPUP_PACKAGE_CATALOG_SSOT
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


@billing_router.post(
    "/prorate-upgrade",
    response_model=ProrationResult,
    status_code=status.HTTP_200_OK,
    summary="Calculate Prorated Upgrade Billing (Read-Only Preview)",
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
        # Strict SSOT Read-Only Preview: tidak membuat invoice & tidak menulis payment_intents
        result = await billing_service.calculate_upgrade_proration(
            tenant_id_or_slug=payload.tenant_id,
            new_tier=payload.new_tier,
            override_days_remaining=None,
            override_current_tier=None,
            read_only_preview=True,
        )
        return result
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
    new_tier: str = Query(..., description="Tier target baru"),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
):
    enforce_tenant_boundary(
        authenticated_tenant_id=authenticated_tenant,
        target_tenant_id=tenant_id,
        context_desc="billing_prorate_upgrade_get",
    )
    try:
        result = await billing_service.calculate_upgrade_proration(
            tenant_id_or_slug=tenant_id,
            new_tier=new_tier,
            override_days_remaining=None,
            override_current_tier=None,
            read_only_preview=True,
        )
        return result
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
    status_code=status.HTTP_200_OK,
    summary="Create Official Xendit Invoice for AI Session Quota Top-Up",
)
async def topup_session_endpoint(
    payload: TopupSessionRequest = Body(...),
    authenticated_tenant: str = Depends(verify_inter_service_tenant_boundary),
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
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

    clean_tenant_id = str(payload.tenant_id or "").strip().lower()
    try:
        uuid.UUID(clean_tenant_id)
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": "INVALID_TENANT_ID", "message": "tenant_id harus berupa UUID valid."},
        )

    enforce_tenant_boundary(
        authenticated_tenant_id=authenticated_tenant,
        target_tenant_id=clean_tenant_id,
        context_desc="billing_topup_session",
    )

    # Server-authoritative catalog only (no client price/sessions override)
    pkg_spec = TOPUP_PACKAGE_CATALOG_SSOT.get(payload.package_id)
    if not pkg_spec:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Paket top-up '{payload.package_id}' tidak terdaftar di katalog SSOT.",
        )
    sessions = pkg_spec["sessions"]
    amount = pkg_spec["amount"]

    supabase = get_supabase()
    if not supabase:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "BILLING_DB_UNAVAILABLE", "message": "Database billing tidak tersedia (fail-closed)."},
        )

    try:
        res = (
            supabase.table("tenants")
            .select("id, name, slug, metadata")
            .eq("id", clean_tenant_id)
            .maybe_single()
            .execute()
        )
    except Exception as db_err:
        logger.error(f"[TOPUP_TENANT_DB_ERROR] {db_err}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "BILLING_DB_UNAVAILABLE", "message": f"Gagal memverifikasi tenant: {db_err}"},
        )

    if not res or not res.data:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": "TENANT_NOT_FOUND", "message": f"Tenant '{clean_tenant_id}' tidak ditemukan."},
        )

    clean_slug = str(res.data.get("slug") or "").strip().lower()
    if payload.tenant_slug and payload.tenant_slug.strip().lower() != clean_slug:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "TENANT_BOUNDARY_MISMATCH",
                "message": "tenant_slug tidak cocok dengan slug milik tenant_id terverifikasi.",
            },
        )

    tenant_name = res.data.get("name") or clean_slug
    meta = res.data.get("metadata") or {}
    customer_phone = payload.customer_phone or meta.get("whatsapp_number") or meta.get("phone")
    customer_email = payload.customer_email or meta.get("email")

    effective_idemp_key = str(idempotency_key_header or payload.idempotency_key or "").strip()
    if effective_idemp_key:
        idemp_digest = hashlib.sha256(
            f"{clean_tenant_id}:{payload.package_id}:{effective_idemp_key}".encode("utf-8")
        ).hexdigest()[:16]
        external_id = f"TOPUP-{clean_slug}-{sessions}-{idemp_digest}"
    else:
        external_id = f"TOPUP-{clean_slug}-{sessions}-{int(time.time())}"

    def _build_topup_response(row: Dict[str, Any], *, idempotent: bool) -> Dict[str, Any]:
        return {
            "status": "success",
            "invoice_id": row.get("xendit_invoice_id") or row.get("invoice_id") or row.get("external_id") or external_id,
            "invoice_url": row.get("invoice_url"),
            "external_id": row.get("external_id") or external_id,
            "sessions": sessions,
            "amount": amount,
            "package_id": payload.package_id,
            "tenant_id": clean_tenant_id,
            "tenant_slug": clean_slug,
            "idempotency_key": effective_idemp_key or None,
            "idempotent": idempotent,
            "message": f"Invoice Xendit untuk +{sessions} sesi AI berhasil diterbitkan.",
        }

    # Durable & Atomic DB Idempotency Claim (zero in-memory cache)
    if effective_idemp_key:
        try:
            existing = (
                supabase.table("saas_billing_invoices")
                .select("external_id, xendit_invoice_id, invoice_url, status, target_code")
                .eq("tenant_id", clean_tenant_id)
                .eq("idempotency_key", effective_idemp_key)
                .limit(1)
                .execute()
            )
            if existing and existing.data:
                return _build_topup_response(existing.data[0], idempotent=True)
        except Exception as lookup_err:
            logger.error(f"[TOPUP_IDEMPOTENCY_LOOKUP_ERROR] {lookup_err}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error": "BILLING_DB_UNAVAILABLE", "message": "Gagal memeriksa idempotency top-up."},
            )

        try:
            supabase.table("saas_billing_invoices").insert({
                "tenant_id": clean_tenant_id,
                "idempotency_key": effective_idemp_key,
                "external_id": external_id,
                "target_type": "TOPUP",
                "target_code": payload.package_id,
                "gross_amount": amount,
                "status": "PENDING_PROVIDER",
            }).execute()
        except Exception as claim_err:
            err_txt = str(claim_err).lower()
            if "23505" in err_txt or "duplicate" in err_txt or "unique" in err_txt:
                existing_race = (
                    supabase.table("saas_billing_invoices")
                    .select("external_id, xendit_invoice_id, invoice_url, status, target_code")
                    .eq("tenant_id", clean_tenant_id)
                    .eq("idempotency_key", effective_idemp_key)
                    .limit(1)
                    .execute()
                )
                if existing_race and existing_race.data:
                    return _build_topup_response(existing_race.data[0], idempotent=True)
            logger.error(f"[TOPUP_IDEMPOTENCY_CLAIM_ERROR] {claim_err}")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={"error": "BILLING_DB_UNAVAILABLE", "message": "Gagal mengklaim idempotency top-up."},
            )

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

    if effective_idemp_key:
        try:
            supabase.table("saas_billing_invoices").update({
                "xendit_invoice_id": invoice_id,
                "invoice_url": invoice_url,
                "status": "PENDING",
            }).eq("tenant_id", clean_tenant_id).eq("idempotency_key", effective_idemp_key).execute()
        except Exception as upd_err:
            logger.warning(f"[TOPUP_IDEMPOTENCY_UPDATE_WARN] {upd_err}")

    return _build_topup_response(
        {"external_id": external_id, "xendit_invoice_id": invoice_id, "invoice_url": invoice_url},
        idempotent=False,
    )
