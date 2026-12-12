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
import inspect
import time
import logging
import uuid
from typing import Any, Dict, Optional
import httpx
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
    request_fingerprint = hashlib.sha256(
        f"{clean_tenant_id}:{payload.package_id}:{amount}:{sessions}".encode("utf-8")
    ).hexdigest()
    if effective_idemp_key:
        idemp_digest = hashlib.sha256(
            f"{clean_tenant_id}:{effective_idemp_key}".encode("utf-8")
        ).hexdigest()[:16]
        external_id = f"TOPUP-{clean_slug}-{sessions}-{idemp_digest}"
    else:
        external_id = f"TOPUP-{clean_slug}-{sessions}-{int(time.time())}"

    def _has_valid_payment_instrument(row: Dict[str, Any]) -> bool:
        return bool(str(row.get("invoice_url") or "").strip() or str(row.get("qr_string") or "").strip())

    def _assert_fingerprint_matches(row: Dict[str, Any]) -> None:
        row_meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        stored_fp = row.get("request_fingerprint") or row_meta.get("request_fingerprint")
        stored_pkg = row.get("target_code") or row_meta.get("package_id")
        stored_amount = row.get("gross_amount")
        if (
            (stored_fp and str(stored_fp) != request_fingerprint)
            or (stored_pkg and str(stored_pkg) != str(payload.package_id))
            or (stored_amount is not None and int(stored_amount) != int(amount))
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST",
                    "message": "Idempotency-Key sudah digunakan untuk permintaan/paket berbeda.",
                },
            )

    def _build_topup_response(row: Dict[str, Any], *, idempotent: bool) -> Dict[str, Any]:
        if not _has_valid_payment_instrument(row):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "TOPUP_PAYMENT_INSTRUMENT_MISSING",
                    "status": str(row.get("status") or "UNKNOWN").upper(),
                    "message": "Instrumen pembayaran belum tersedia (fail-closed).",
                },
            )
        row_meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        row_pkg = str(row.get("target_code") or row_meta.get("package_id") or "")
        row_pkg_info = TOPUP_PACKAGE_CATALOG_SSOT.get(row_pkg) or {}
        row_sessions = int(
            row.get("sessions")
            or row_meta.get("sessions")
            or row_pkg_info.get("sessions")
            or 0
        )
        row_amount = int(
            row.get("gross_amount")
            if row.get("gross_amount") is not None
            else (row.get("amount") if row.get("amount") is not None else row_pkg_info.get("amount") or 0)
        )
        row_invoice_id = row.get("xendit_invoice_id") or row.get("invoice_id") or row.get("external_id")
        row_invoice_url = row.get("invoice_url")
        row_external_id = row.get("external_id") or external_id
        row_status = str(row.get("status") or "PENDING").strip().upper()
        return {
            "status": "success",
            "invoice_status": row_status,
            "invoice_id": row_invoice_id,
            "invoice_url": row_invoice_url,
            "qr_string": row.get("qr_string"),
            "external_id": row_external_id,
            "sessions": row_sessions,
            "amount": row_amount,
            "package_id": row_pkg,
            "tenant_id": clean_tenant_id,
            "tenant_slug": clean_slug,
            "idempotency_key": effective_idemp_key or None,
            "idempotent": idempotent,
            "message": f"Invoice Xendit untuk +{row_sessions} sesi AI berhasil diterbitkan.",
        }

    def _mark_provider_unknown(target_external_id: str, err_code: str, err_msg: str) -> None:
        if not effective_idemp_key:
            return
        try:
            supabase.table("saas_billing_invoices").update({
                "status": "PROVIDER_UNKNOWN",
                "metadata": {
                    "request_fingerprint": request_fingerprint,
                    "package_id": payload.package_id,
                    "sessions": sessions,
                    "provider_error": err_code,
                    "provider_error_message": str(err_msg)[:500],
                },
            }).eq("tenant_id", clean_tenant_id).eq("idempotency_key", effective_idemp_key).execute()
        except Exception as mark_err:
            logger.error(f"[TOPUP_MARK_PROVIDER_UNKNOWN_ERROR] {target_external_id}: {mark_err}")

    async def _reconcile_xendit_by_external_id(target_external_id: str) -> Optional[Dict[str, Any]]:
        lookup_fn = getattr(xendit_service, "get_invoice_by_external_id", None)
        if callable(lookup_fn):
            res_lookup = lookup_fn(target_external_id)
            if inspect.isawaitable(res_lookup):
                res_lookup = await res_lookup
            return res_lookup if isinstance(res_lookup, dict) else None

        api_url = getattr(xendit_service, "api_url", None)
        get_auth_header = getattr(xendit_service, "get_auth_header", None)
        if api_url and callable(get_auth_header):
            headers = {"Authorization": get_auth_header()}
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(
                    f"{api_url}/v2/invoices",
                    params={"external_id": target_external_id},
                    headers=headers,
                )
            if resp.status_code == 404:
                return None
            if resp.status_code >= 400:
                raise RuntimeError(f"Xendit reconciliation HTTP {resp.status_code}: {resp.text}")
            items = resp.json()
            if isinstance(items, list) and items:
                return items[0]
            if isinstance(items, dict) and items.get("id"):
                return items
            return None
        return None

    async def _handle_existing_topup_row(row: Dict[str, Any]) -> Dict[str, Any]:
        _assert_fingerprint_matches(row)
        row_status = str(row.get("status") or "").strip().upper()
        row_external_id = str(row.get("external_id") or external_id)

        if row_status == "PENDING_PROVIDER":
            if _has_valid_payment_instrument(row):
                return _build_topup_response(row, idempotent=True)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": "TOPUP_IN_PROGRESS_PENDING_PROVIDER",
                    "status": "PENDING_PROVIDER",
                    "external_id": row_external_id,
                    "message": "Pembuatan invoice sedang diproses oleh provider dan belum memiliki instrumen pembayaran valid.",
                },
            )

        if row_status == "PROVIDER_UNKNOWN":
            try:
                existing_provider_inv = await _reconcile_xendit_by_external_id(row_external_id)
            except Exception as rec_err:
                logger.error(f"[TOPUP_RECONCILE_ERROR] {row_external_id}: {rec_err}")
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={
                        "error": "TOPUP_PROVIDER_UNKNOWN_RECOVERY_FAILED",
                        "status": "PROVIDER_UNKNOWN",
                        "external_id": row_external_id,
                        "message": f"Gagal melakukan rekonsiliasi provider berdasarkan external_id: {rec_err}",
                    },
                )

            if existing_provider_inv and (
                existing_provider_inv.get("invoice_url")
                or existing_provider_inv.get("web_pay_url")
                or existing_provider_inv.get("qr_string")
            ):
                rec_url = existing_provider_inv.get("invoice_url") or existing_provider_inv.get("web_pay_url")
                rec_qr = existing_provider_inv.get("qr_string")
                rec_inv_id = existing_provider_inv.get("id") or row_external_id
                prov_st = str(existing_provider_inv.get("status") or "PENDING").strip().upper()
                mapped_status = "SETTLED" if prov_st in ("PAID", "SETTLED") else "PENDING"
                try:
                    supabase.table("saas_billing_invoices").update({
                        "xendit_invoice_id": rec_inv_id,
                        "invoice_url": rec_url,
                        "qr_string": rec_qr,
                        "status": mapped_status,
                    }).eq("tenant_id", clean_tenant_id).eq("idempotency_key", effective_idemp_key).execute()
                except Exception as rec_upd_err:
                    logger.error(f"[TOPUP_RECONCILE_PERSIST_ERROR] {row_external_id}: {rec_upd_err}")
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail={
                            "error": "TOPUP_PERSISTENCE_FAILED_AFTER_PROVIDER",
                            "external_id": row_external_id,
                            "message": f"Rekonsiliasi provider berhasil namun gagal menyimpan ke DB: {rec_upd_err}",
                        },
                    )
                merged = {
                    **row,
                    "xendit_invoice_id": rec_inv_id,
                    "invoice_url": rec_url,
                    "qr_string": rec_qr,
                    "status": mapped_status,
                }
                return _build_topup_response(merged, idempotent=True)

            # Provider confirmed no invoice exists for row_external_id -> safe to re-issue using stored DB values
            row_meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            row_pkg = str(row.get("target_code") or row_meta.get("package_id") or payload.package_id)
            row_pkg_info = TOPUP_PACKAGE_CATALOG_SSOT.get(row_pkg) or {}
            row_sessions = int(row.get("sessions") or row_meta.get("sessions") or row_pkg_info.get("sessions") or sessions)
            row_amount = int(row.get("gross_amount") if row.get("gross_amount") is not None else amount)
            try:
                reissued = await xendit_service.create_invoice(
                    external_id=row_external_id,
                    amount=row_amount,
                    product_name=f"Top-Up Kuota Sesi AI (+{row_sessions} Sesi) - {tenant_name}",
                    customer_phone=customer_phone,
                    customer_email=customer_email,
                    tenant_id=clean_slug,
                )
            except Exception as reissue_err:
                _mark_provider_unknown(row_external_id, "XENDIT_REISSUE_FAILED", str(reissue_err))
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={
                        "error": "TOPUP_PROVIDER_UNKNOWN",
                        "status": "PROVIDER_UNKNOWN",
                        "external_id": row_external_id,
                        "message": f"Gagal menerbitkan ulang invoice Xendit saat recovery: {reissue_err}",
                    },
                )

            re_url = reissued.get("invoice_url") or reissued.get("web_pay_url")
            re_qr = reissued.get("qr_string")
            re_inv_id = reissued.get("id") or row_external_id
            if not (str(re_url or "").strip() or str(re_qr or "").strip()):
                _mark_provider_unknown(row_external_id, "INVALID_PROVIDER_RESPONSE", "Missing payment instrument")
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail={
                        "error": "TOPUP_INVALID_PROVIDER_RESPONSE",
                        "status": "PROVIDER_UNKNOWN",
                        "external_id": row_external_id,
                        "message": "Provider tidak mengembalikan instrumen pembayaran valid.",
                    },
                )
            try:
                supabase.table("saas_billing_invoices").update({
                    "xendit_invoice_id": re_inv_id,
                    "invoice_url": re_url,
                    "qr_string": re_qr,
                    "status": "PENDING",
                }).eq("tenant_id", clean_tenant_id).eq("idempotency_key", effective_idemp_key).execute()
            except Exception as re_upd_err:
                logger.error(f"[TOPUP_REISSUE_PERSIST_ERROR] {row_external_id}: {re_upd_err}")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail={
                        "error": "TOPUP_PERSISTENCE_FAILED_AFTER_PROVIDER",
                        "external_id": row_external_id,
                        "message": f"Gagal menyimpan instrumen pembayaran hasil recovery ke DB: {re_upd_err}",
                    },
                )
            merged = {
                **row,
                "xendit_invoice_id": re_inv_id,
                "invoice_url": re_url,
                "qr_string": re_qr,
                "status": "PENDING",
            }
            return _build_topup_response(merged, idempotent=True)

        if row_status in ("PENDING", "PAID", "SETTLED"):
            return _build_topup_response(row, idempotent=True)

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "error": f"TOPUP_INVOICE_{row_status or 'TERMINAL'}",
                "status": row_status or "UNKNOWN",
                "external_id": row_external_id,
                "message": f"Invoice dengan idempotency key ini berstatus {row_status}.",
            },
        )

    # Durable & Atomic DB Idempotency Claim (zero in-memory cache)
    if effective_idemp_key:
        try:
            existing = (
                supabase.table("saas_billing_invoices")
                .select("*")
                .eq("tenant_id", clean_tenant_id)
                .eq("idempotency_key", effective_idemp_key)
                .limit(1)
                .execute()
            )
            if existing and existing.data:
                return await _handle_existing_topup_row(existing.data[0])
        except HTTPException:
            raise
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
                "request_fingerprint": request_fingerprint,
                "external_id": external_id,
                "target_type": "TOPUP",
                "target_code": payload.package_id,
                "gross_amount": amount,
                "status": "PENDING_PROVIDER",
                "metadata": {
                    "request_fingerprint": request_fingerprint,
                    "package_id": payload.package_id,
                    "sessions": sessions,
                },
            }).execute()
        except Exception as claim_err:
            err_txt = str(claim_err).lower()
            if "23505" in err_txt or "duplicate" in err_txt or "unique" in err_txt:
                existing_race = (
                    supabase.table("saas_billing_invoices")
                    .select("*")
                    .eq("tenant_id", clean_tenant_id)
                    .eq("idempotency_key", effective_idemp_key)
                    .limit(1)
                    .execute()
                )
                if existing_race and existing_race.data:
                    return await _handle_existing_topup_row(existing_race.data[0])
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
        _mark_provider_unknown(external_id, "XENDIT_CREATE_ERROR", str(xerr))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "TOPUP_PROVIDER_UNKNOWN",
                "status": "PROVIDER_UNKNOWN",
                "external_id": external_id,
                "message": f"Gagal menerbitkan invoice Xendit (ditandai PROVIDER_UNKNOWN untuk recovery): {str(xerr)}",
            },
        )

    invoice_url = inv_res.get("invoice_url") or inv_res.get("web_pay_url")
    qr_string = inv_res.get("qr_string")
    invoice_id = inv_res.get("id") or external_id

    if not (str(invoice_url or "").strip() or str(qr_string or "").strip()):
        _mark_provider_unknown(external_id, "INVALID_PROVIDER_RESPONSE", "Missing invoice_url and qr_string")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "error": "TOPUP_INVALID_PROVIDER_RESPONSE",
                "status": "PROVIDER_UNKNOWN",
                "external_id": external_id,
                "message": "Provider Xendit tidak mengembalikan instrumen pembayaran valid.",
            },
        )

    if effective_idemp_key:
        try:
            supabase.table("saas_billing_invoices").update({
                "xendit_invoice_id": invoice_id,
                "invoice_url": invoice_url,
                "qr_string": qr_string,
                "status": "PENDING",
            }).eq("tenant_id", clean_tenant_id).eq("idempotency_key", effective_idemp_key).execute()
        except Exception as upd_err:
            logger.error(f"[TOPUP_IDEMPOTENCY_UPDATE_ERROR] {upd_err}")
            _mark_provider_unknown(external_id, "DB_PERSIST_AFTER_XENDIT_FAILED", str(upd_err))
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail={
                    "error": "TOPUP_PERSISTENCE_FAILED_AFTER_PROVIDER",
                    "external_id": external_id,
                    "message": f"Gagal menyimpan instrumen pembayaran ke database setelah Xendit sukses: {upd_err}",
                },
            )

    return _build_topup_response(
        {
            "external_id": external_id,
            "xendit_invoice_id": invoice_id,
            "invoice_url": invoice_url,
            "qr_string": qr_string,
            "target_code": payload.package_id,
            "gross_amount": amount,
            "sessions": sessions,
            "status": "PENDING",
        },
        idempotent=False,
    )
