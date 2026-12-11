"""app/routes/shop_subscription_routes.py

BoonTrack Core - Authoritative Shop Subscription Routes (Gate 2 - Opsi 2).

- POST /api/v1/shop/subscriptions/create:
  Requires signed inter-service HMAC authentication (Inbox -> Core), enforces
  SAAS_BILLING_STAGE3_HOLD=true fail-closed, ignores client-supplied amount,
  and delegates exclusively to app.services.saas_billing_service.create_saas_billing_invoice.
- POST /api/v1/shop/subscriptions/recover-pending:
  Requires signed inter-service HMAC authentication and reconciles stuck
  PENDING_PROVIDER invoices without creating duplicate Xendit invoices.
- Legacy POST /webhook/xendit:
  Blocked under Stage 3 hold (403 SAAS_BILLING_WEBHOOK_STAGE3_HOLD) and retired
  (410 SAAS_BILLING_LEGACY_WEBHOOK_RETIRED) once hold is lifted; single Xendit
  webhook ingress is strictly app/routes/xendit.py (/api/v1/webhooks/xendit).
"""

import json
import logging
import re
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from aiohttp import web
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from app.core.security.inter_service_auth import (
    ReplayGuardUnavailableError,
    enforce_tenant_boundary,
    replay_guard,
    verify_inter_service_signature,
    verify_inter_service_tenant_boundary,
)
from app.services.saas_billing_service import (
    SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
    SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE,
    STAGE3_BILLING_HOLD_ERROR_CODE,
    STAGE3_BILLING_HOLD_MESSAGE,
    create_saas_billing_invoice,
    is_stage3_billing_hold_active,
    recover_pending_provider_invoice,
)
from app.services.whatsapp_service import get_supabase
from app.services.subscription_service import create_subscription_invoice, process_successful_subscription

logger = logging.getLogger("SHOP_SUBSCRIPTION_ROUTER")

# Router Aiohttp
shop_subscription_aiohttp_routes = web.RouteTableDef()

# Router FastAPI
shop_subscription_fastapi_router = APIRouter(prefix="/api/v1/shop/subscriptions", tags=["Shop Subscriptions"])
subscription_fastapi_router = APIRouter(prefix="/api/v1/subscription", tags=["Subscriptions"])


def sanitize_slug(slug: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9-]", "-", str(slug or "").strip().lower())
    return re.sub(r"-+", "-", cleaned).strip("-")


async def check_slug_availability_logic(slug: str):
    clean_slug = sanitize_slug(slug)
    if not clean_slug or len(clean_slug) < 3:
        return {"available": False, "slug": "", "message": "Format slug toko minimal 3 karakter alfanumerik."}, 400

    supabase = get_supabase()
    if not supabase:
        return {"available": True, "slug": clean_slug, "message": "Nama toko siap digunakan."}, 200

    try:
        m_existing = supabase.table("merchants").select("id").eq("slug", clean_slug).execute()
        if m_existing.data and len(m_existing.data) > 0:
            return {
                "available": False,
                "slug": clean_slug,
                "message": f"Nama toko '{clean_slug}' sudah terdaftar, silakan pilih nama lain.",
            }, 200

        now_iso = datetime.utcnow().isoformat()
        r_existing = (
            supabase.table("slug_reservations")
            .select("id")
            .eq("slug", clean_slug)
            .eq("status", "RESERVED")
            .gt("expires_at", now_iso)
            .execute()
        )
        if r_existing.data and len(r_existing.data) > 0:
            return {
                "available": False,
                "slug": clean_slug,
                "message": f"Nama toko '{clean_slug}' sedang direservasi calon merchant lain.",
            }, 200

        return {
            "available": True,
            "slug": clean_slug,
            "message": "Nama toko tersedia! Silakan lanjutkan registrasi & pembayaran.",
        }, 200
    except Exception as err:
        logger.error(f"[CHECK SLUG ERROR] {err}")
        return {"available": True, "slug": clean_slug, "message": "Nama toko siap digunakan."}, 200


async def preview_upgrade_logic(target_tier: str = "PRO_SCALE", tenant_id: Optional[str] = None):
    """Menghitung preview prorata upgrade paket untuk toko."""
    from app.services.subscription_service import calculate_upgrade_proration

    clean_tenant = str(tenant_id or "onlineboost").strip()
    proration = calculate_upgrade_proration(clean_tenant, target_tier)
    res_dict = dict(proration)
    return {
        "status": "success",
        "tenant_id": clean_tenant,
        "data": res_dict,
        **res_dict,
    }


async def handle_xendit_subscription_webhook_logic(payload: dict) -> Tuple[dict, int]:
    """Legacy subscription webhook route - locked under Stage 3 Hold and retired in favor of
    single-ingress app/routes/xendit.py (/api/v1/webhooks/xendit).
    """
    if is_stage3_billing_hold_active():
        logger.warning("[SAAS_BILLING_HOLD] Inbound Xendit subscription callback rejected under Stage 3 lockdown.")
        return {
            "status": "error",
            "error_code": SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE,
            "detail": "SaaS subscription and top-up webhooks are strictly locked under Stage 3 (CTO Decision #2).",
        }, 403

    logger.warning("[SAAS_BILLING_WEBHOOK] Legacy subscription webhook endpoint retired; route Xendit callbacks to /api/v1/webhooks/xendit.")
    return {
        "status": "error",
        "error": SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
        "error_code": SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE,
        "detail": "Legacy subscription webhook is retired. Single authoritative Xendit ingress is /api/v1/webhooks/xendit.",
    }, 410


class CreateSubPayload(BaseModel):
    tenant_id: Optional[str] = None
    tenant_slug: str
    plan_tier: Optional[str] = None
    addon_sku: Optional[str] = None
    billing_cycle: Optional[str] = None
    duration_months: Optional[int] = None
    unique_code: Optional[int] = 0
    amount: Optional[int] = None  # Ignored server-side (SSOT authority only)
    business_category: Optional[str] = "general"
    merchant_name: Optional[str] = "Owner"
    merchant_phone: Optional[str] = ""
    customer_email: Optional[str] = "merchant@boontrack.com"
    referral_code: Optional[str] = None
    requested_referral_code: Optional[str] = None
    affiliate_id: Optional[str] = None
    requested_affiliate_id: Optional[str] = None
    cookie_referral_code: Optional[str] = None
    invoice_id: Optional[str] = None
    idempotency_key: Optional[str] = None
    am_id: Optional[str] = None
    is_upgrade: Optional[bool] = False


class RecoverPendingPayload(BaseModel):
    tenant_id: Optional[str] = None
    invoice_id: str


async def create_subscription_logic(
    payload: CreateSubPayload,
    authenticated_tenant_id: Optional[str] = None,
    header_idempotency_key: Optional[str] = None,
) -> Tuple[Dict[str, Any], int]:
    """Authoritative Core SaaS Billing invoice creation (never trusts client amount)."""
    if is_stage3_billing_hold_active():
        return {
            "success": False,
            "fail_closed": True,
            "billing_hold": True,
            "stage3_hold": True,
            "status": "stage3_hold",
            "error": STAGE3_BILLING_HOLD_ERROR_CODE,
            "message": STAGE3_BILLING_HOLD_MESSAGE,
        }, 403

    clean_slug = sanitize_slug(payload.tenant_slug)
    effective_tenant_id = str(payload.tenant_id or authenticated_tenant_id or "").strip()

    if authenticated_tenant_id:
        enforce_tenant_boundary(
            authenticated_tenant_id=authenticated_tenant_id,
            target_tenant_id=effective_tenant_id or clean_slug,
            context_desc="shop_subscription_create",
        )

    res = await create_saas_billing_invoice(
        tenant_id=effective_tenant_id,
        tenant_slug=clean_slug,
        plan_tier=payload.plan_tier,
        addon_sku=payload.addon_sku,
        billing_cycle=payload.billing_cycle,
        duration_months=payload.duration_months,
        unique_code=0,
        idempotency_key=(payload.idempotency_key or header_idempotency_key),
        requested_referral_code=payload.requested_referral_code or payload.referral_code,
        requested_affiliate_id=payload.requested_affiliate_id or payload.affiliate_id,
        cookie_referral_code=payload.cookie_referral_code,
        invoice_id=payload.invoice_id,
        merchant_name=payload.merchant_name,
        merchant_phone=payload.merchant_phone,
        customer_email=payload.customer_email,
        enforce_stage3_hold=True,
    )
    status_code = int(res.get("status_code") or (200 if res.get("success") else 500))
    return res, status_code


async def recover_pending_subscription_logic(
    payload: RecoverPendingPayload,
    authenticated_tenant_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], int]:
    """Authoritative Core PENDING_PROVIDER recovery endpoint."""
    if is_stage3_billing_hold_active():
        return {
            "success": False,
            "fail_closed": True,
            "billing_hold": True,
            "stage3_hold": True,
            "status": "stage3_hold",
            "error": STAGE3_BILLING_HOLD_ERROR_CODE,
            "message": STAGE3_BILLING_HOLD_MESSAGE,
        }, 403

    effective_tenant_id = str(payload.tenant_id or authenticated_tenant_id or "").strip()
    if authenticated_tenant_id:
        enforce_tenant_boundary(
            authenticated_tenant_id=authenticated_tenant_id,
            target_tenant_id=effective_tenant_id,
            context_desc="shop_subscription_recover_pending",
        )

    res = await recover_pending_provider_invoice(
        invoice_id=payload.invoice_id,
        tenant_id=effective_tenant_id,
    )
    status_code = int(res.get("status_code") or (200 if res.get("success") else 500))
    return res, status_code


async def _verify_aiohttp_inter_service_request(request: web.Request) -> Tuple[Optional[str], Optional[bytes], Optional[web.Response]]:
    """Fail-closed HMAC + anti-replay + tenant boundary guard for aiohttp routes."""
    signature = request.headers.get("X-Boontrack-Signature")
    timestamp = request.headers.get("X-Boontrack-Timestamp")
    authenticated_tenant_id = request.headers.get("X-Boontrack-Tenant-Id")
    request_id = request.headers.get("X-Boontrack-Request-Id") or request.headers.get("X-Boontrack-Nonce")
    service_name = request.headers.get("X-Boontrack-Service") or request.headers.get("X-Boontrack-Origin-Service") or "inbox"

    if not signature or not timestamp or not authenticated_tenant_id:
        return None, None, web.json_response(
            {
                "success": False,
                "fail_closed": True,
                "error": "MISSING_INTER_SERVICE_AUTH_HEADERS",
                "message": "Headers 'X-Boontrack-Signature', 'X-Boontrack-Timestamp', and 'X-Boontrack-Tenant-Id' are mandatory.",
            },
            status=401,
        )

    if not request_id or not str(request_id).strip():
        return None, None, web.json_response(
            {
                "success": False,
                "fail_closed": True,
                "error": "MISSING_NONCE",
                "message": "Header 'X-Boontrack-Request-Id' is mandatory.",
            },
            status=401,
        )

    body_bytes = await request.read()
    try:
        is_valid, reason = verify_inter_service_signature(
            signature=signature,
            timestamp=timestamp,
            authenticated_tenant_id=authenticated_tenant_id,
            body=body_bytes,
            request_id=request_id,
        )
    except ValueError as cfg_err:
        return None, None, web.json_response(
            {"success": False, "fail_closed": True, "error": "HMAC_SECRET_MISCONFIGURED", "message": str(cfg_err)},
            status=503,
        )

    if not is_valid:
        return None, None, web.json_response(
            {"success": False, "fail_closed": True, "error": "INVALID_INTER_SERVICE_SIGNATURE", "reason": reason},
            status=401,
        )

    try:
        acquired = replay_guard.acquire_nonce(
            request_id=request_id,
            tenant_id=authenticated_tenant_id,
            service_name=service_name,
        )
    except ReplayGuardUnavailableError as rge:
        return None, None, web.json_response(
            {"success": False, "fail_closed": True, "error": "REPLAY_GUARD_UNAVAILABLE", "reason": str(rge)},
            status=503,
        )

    if not acquired:
        return None, None, web.json_response(
            {"success": False, "fail_closed": True, "error": "REPLAY_REJECTED"},
            status=401,
        )

    return authenticated_tenant_id, body_bytes, None


# --- Aiohttp Endpoints ---

@shop_subscription_aiohttp_routes.get("/api/v1/subscription/preview-upgrade")
@shop_subscription_aiohttp_routes.get("/api/v1/shop/subscriptions/preview-upgrade")
async def aiohttp_preview_upgrade(request: web.Request) -> web.Response:
    target_tier = request.query.get("target_tier", "PRO_SCALE")
    tenant_id = (
        request.query.get("tenant_id")
        or request.query.get("tenant")
        or request.query.get("tenant_slug")
        or request.headers.get("x-tenant-id")
        or request.headers.get("x-tenant-slug")
    )
    res = await preview_upgrade_logic(target_tier=target_tier, tenant_id=tenant_id)
    return web.json_response(res, status=200)


@shop_subscription_aiohttp_routes.get("/api/v1/shop/subscriptions/check-slug/{slug}")
async def aiohttp_check_slug(request: web.Request) -> web.Response:
    slug = request.match_info.get("slug", "")
    res, status_code = await check_slug_availability_logic(slug)
    return web.json_response(res, status=status_code)


@shop_subscription_aiohttp_routes.post("/api/v1/shop/subscriptions/create")
async def aiohttp_create_sub(request: web.Request) -> web.Response:
    auth_tenant, body_bytes, err_resp = await _verify_aiohttp_inter_service_request(request)
    if err_resp is not None:
        return err_resp
    try:
        body = json.loads((body_bytes or b"{}").decode("utf-8"))
        payload = CreateSubPayload(**body)
        hdr_idem = request.headers.get("Idempotency-Key")
        res, status_code = await create_subscription_logic(
            payload,
            authenticated_tenant_id=auth_tenant,
            header_idempotency_key=hdr_idem,
        )
        return web.json_response(res, status=status_code)
    except HTTPException as http_err:
        return web.json_response(
            http_err.detail if isinstance(http_err.detail, dict) else {"error": str(http_err.detail)},
            status=http_err.status_code,
        )
    except Exception as err:
        logger.error(f"[CREATE SUB ERROR] {err}")
        return web.json_response({"success": False, "fail_closed": True, "error": str(err)}, status=400)


@shop_subscription_aiohttp_routes.post("/api/v1/shop/subscriptions/recover-pending")
async def aiohttp_recover_pending(request: web.Request) -> web.Response:
    auth_tenant, body_bytes, err_resp = await _verify_aiohttp_inter_service_request(request)
    if err_resp is not None:
        return err_resp
    try:
        body = json.loads((body_bytes or b"{}").decode("utf-8"))
        payload = RecoverPendingPayload(**body)
        res, status_code = await recover_pending_subscription_logic(payload, authenticated_tenant_id=auth_tenant)
        return web.json_response(res, status=status_code)
    except HTTPException as http_err:
        return web.json_response(
            http_err.detail if isinstance(http_err.detail, dict) else {"error": str(http_err.detail)},
            status=http_err.status_code,
        )
    except Exception as err:
        logger.error(f"[RECOVER PENDING SUB ERROR] {err}")
        return web.json_response({"success": False, "fail_closed": True, "error": str(err)}, status=400)


@shop_subscription_aiohttp_routes.post("/api/v1/shop/subscriptions/webhook/xendit")
async def aiohttp_xendit_sub_webhook(request: web.Request) -> web.Response:
    res, status_code = await handle_xendit_subscription_webhook_logic({})
    return web.json_response(res, status=status_code)


def register_shop_subscription_routes(app: web.Application):
    app.add_routes(shop_subscription_aiohttp_routes)
    logger.info("[ROUTER] Shop Subscription & Commission routes registered (Aiohttp).")


# --- FastAPI Endpoints ---

@subscription_fastapi_router.get("/preview-upgrade")
async def fastapi_subscription_preview_upgrade(
    target_tier: str = "PRO_SCALE",
    tenant: Optional[str] = None,
    tenant_id: Optional[str] = None,
    tenant_slug: Optional[str] = None,
):
    selected = tenant_id or tenant or tenant_slug
    return await preview_upgrade_logic(target_tier=target_tier, tenant_id=selected)


@shop_subscription_fastapi_router.get("/preview-upgrade")
async def fastapi_shop_preview_upgrade(
    target_tier: str = "PRO_SCALE",
    tenant: Optional[str] = None,
    tenant_id: Optional[str] = None,
    tenant_slug: Optional[str] = None,
):
    selected = tenant_id or tenant or tenant_slug
    return await preview_upgrade_logic(target_tier=target_tier, tenant_id=selected)


@shop_subscription_fastapi_router.get("/check-slug/{slug}")
async def fastapi_check_slug(slug: str):
    res, _ = await check_slug_availability_logic(slug)
    return res


@shop_subscription_fastapi_router.post("/create")
async def fastapi_create_sub(
    payload: CreateSubPayload,
    authenticated_tenant_id: str = Depends(verify_inter_service_tenant_boundary),
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    res, status_code = await create_subscription_logic(
        payload,
        authenticated_tenant_id=authenticated_tenant_id,
        header_idempotency_key=idempotency_key_header,
    )
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=res)
    return res


@shop_subscription_fastapi_router.post("/recover-pending")
async def fastapi_recover_pending_sub(
    payload: RecoverPendingPayload,
    authenticated_tenant_id: str = Depends(verify_inter_service_tenant_boundary),
):
    res, status_code = await recover_pending_subscription_logic(payload, authenticated_tenant_id=authenticated_tenant_id)
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=res)
    return res


@shop_subscription_fastapi_router.post("/webhook/xendit")
async def fastapi_xendit_sub_webhook(payload: Optional[dict] = None):
    res, status_code = await handle_xendit_subscription_webhook_logic(payload or {})
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=res)
    return res
