import logging
import os
import re
from datetime import datetime, timedelta
from aiohttp import web
from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import Optional
from app.services.whatsapp_service import get_supabase
from app.services.subscription_service import create_subscription_invoice, process_successful_subscription

logger = logging.getLogger("SHOP_SUBSCRIPTION_ROUTER")

# Router Aiohttp
shop_subscription_aiohttp_routes = web.RouteTableDef()

# Router FastAPI
shop_subscription_fastapi_router = APIRouter(prefix="/api/v1/shop/subscriptions", tags=["Shop Subscriptions"])
subscription_fastapi_router = APIRouter(prefix="/api/v1/subscription", tags=["Subscriptions"])


# --- Helper Sanitasi Slug ---
def sanitize_slug(slug: str) -> str:
    cleaned = re.sub(r'[^a-zA-Z0-9-]', '-', slug.strip().lower())
    return re.sub(r'-+', '-', cleaned).strip('-')


# --- Shared Check Slug Logic (Anti-Squatting Check) ---
async def check_slug_availability_logic(slug: str):
    clean_slug = sanitize_slug(slug)
    if not clean_slug or len(clean_slug) < 3:
        return {"available": False, "slug": "", "message": "Format slug toko minimal 3 karakter alfanumerik."}, 400

    supabase = get_supabase()
    if not supabase:
        return {"available": True, "slug": clean_slug, "message": "Nama toko siap digunakan."}, 200

    try:
        # 1. Cek di tabel utama merchants
        m_existing = supabase.table("merchants").select("id").eq("slug", clean_slug).execute()
        if m_existing.data and len(m_existing.data) > 0:
            return {
                "available": False,
                "slug": clean_slug,
                "message": f"Nama toko '{clean_slug}' sudah terdaftar, silakan pilih nama lain."
            }, 200

        # 2. Cek di tabel slug_reservations yang belum expired
        now_iso = datetime.utcnow().isoformat()
        r_existing = supabase.table("slug_reservations")\
            .select("id")\
            .eq("slug", clean_slug)\
            .eq("status", "RESERVED")\
            .gt("expires_at", now_iso)\
            .execute()

        if r_existing.data and len(r_existing.data) > 0:
            return {
                "available": False,
                "slug": clean_slug,
                "message": f"Nama toko '{clean_slug}' sedang direservasi calon merchant lain."
            }, 200

        return {
            "available": True,
            "slug": clean_slug,
            "message": "Nama toko tersedia! Silakan lanjutkan registrasi & pembayaran."
        }, 200
    except Exception as e:
        logger.error(f"[CHECK SLUG ERROR] {e}")
        return {"available": True, "slug": clean_slug, "message": "Nama toko siap digunakan."}, 200


# --- Shared Preview Upgrade Logic ---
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
        **res_dict
    }


# --- Shared Webhook Logic ---
async def handle_xendit_subscription_webhook_logic(payload: dict) -> tuple[dict, int]:
    """P1 Stage 3 Step 2B.2 (CTO Decision #2): SaaS subscription webhooks are strictly locked."""
    logger.warning("[SAAS_BILLING_HOLD] Inbound Xendit subscription callback rejected under Stage 3 lockdown.")
    return {
        "status": "error",
        "error_code": "SAAS_BILLING_WEBHOOK_STAGE3_HOLD",
        "detail": "SaaS subscription and top-up webhooks are strictly locked under Stage 3 (CTO Decision #2).",
    }, 403


# --- Pydantic Payload Schema ---
class CreateSubPayload(BaseModel):
    tenant_slug: str
    plan_tier: str = "solo"
    amount: Optional[int] = None
    business_category: Optional[str] = "general"
    merchant_name: Optional[str] = "Owner"
    merchant_phone: Optional[str] = ""
    customer_email: Optional[str] = "merchant@boontrack.com"
    referral_code: Optional[str] = None
    affiliate_id: Optional[str] = None
    am_id: Optional[str] = None
    is_upgrade: Optional[bool] = False


# --- Shared Create Subscription & Merchant Persistence Logic ---
async def create_subscription_logic(payload: CreateSubPayload):
    hold_enabled = str(os.getenv("SAAS_BILLING_STAGE3_HOLD", "true")).strip().lower() not in {"0", "false", "off"}
    if hold_enabled:
        return {"status": "error", "error": {"code": "BILLING_STAGE3_HOLD", "http_status": 403}}
    clean_slug = sanitize_slug(payload.tenant_slug)
    supabase = get_supabase()

    # Hitung nilai prorata jika mode upgrade
    proration_info = None
    if payload.is_upgrade:
        from app.services.subscription_service import calculate_upgrade_proration
        proration_info = calculate_upgrade_proration(clean_slug, payload.plan_tier)
        invoice_amount = payload.amount or proration_info.get("final_upgrade_amount")
    else:
        invoice_amount = payload.amount

    if supabase:
        try:
            # 1. Kunci reservasi slug selama 24 jam
            supabase.table("slug_reservations").upsert({
                "slug": clean_slug,
                "reserved_by_phone": payload.merchant_phone or "",
                "status": "RESERVED",
                "expires_at": (datetime.utcnow() + timedelta(hours=24)).isoformat()
            }, on_conflict="slug").execute()

            # Petakan ke 3 tier resmi sesuai ARCHITECTURE.md: STARTER, PRO_SCALE, ENTERPRISE
            raw_tier = str(payload.plan_tier or "STARTER").strip().upper().replace("-", "_").replace(" ", "_")
            if any(k in raw_tier for k in ("TEAM", "ENTERPRISE", "SCALE")):
                canonical_db_tier = "ENTERPRISE"
            elif any(k in raw_tier for k in ("ADS", "PERFORMANCE", "PRO")):
                canonical_db_tier = "PRO_SCALE"
            else:
                canonical_db_tier = "STARTER"

            # 2. Catat / Update data calon merchant ke database
            supabase.table("merchants").upsert({
                "slug": clean_slug,
                "store_name": payload.merchant_name or clean_slug,
                "business_category": payload.business_category or "general",
                "owner_name": payload.merchant_name or "Owner",
                "owner_whatsapp": payload.merchant_phone or "",
                "owner_email": payload.customer_email or "merchant@boontrack.com",
                "status": "PENDING_PAYMENT",
                "plan_tier": canonical_db_tier,
                "referral_code": payload.referral_code or payload.affiliate_id,
                "is_otp_verified": True
            }, on_conflict="slug").execute()

            # Tepat setelah proses insert/commit merchant ke database berhasil, kirim email onboarding
            user_email = payload.customer_email
            user_name = payload.merchant_name or "Owner"
            if user_email and user_email != "merchant@boontrack.com" and not payload.is_upgrade:
                try:
                    from app.services.email_service import email_service
                    await email_service.send_merchant_welcome_email(
                        to_email=user_email,
                        merchant_name=user_name,
                        dashboard_url=os.getenv("FRONTEND_URL", "https://shop.boontrack.com/login")
                    )
                except Exception as mail_err:
                    logger.warning(f"[Subscription Welcome Email Error] Gagal mengirim email onboarding: {mail_err}")
        except Exception as e:
            logger.error(f"[MERCHANT REGISTRATION ERROR] Gagal menyimpan data merchant: {e}")

    # 3. Terbitkan invoice Xendit
    return await create_subscription_invoice(
        tenant_slug=clean_slug,
        plan_tier=payload.plan_tier,
        customer_email=payload.customer_email or "merchant@boontrack.com",
        affiliate_id=payload.referral_code or payload.affiliate_id,
        am_id=payload.am_id,
        amount=invoice_amount,
        is_upgrade=bool(payload.is_upgrade),
        proration_data=dict(proration_info) if proration_info else None
    )


# --- Aiohttp Endpoints ---

@shop_subscription_aiohttp_routes.get("/api/v1/subscription/preview-upgrade")
@shop_subscription_aiohttp_routes.get("/api/v1/shop/subscriptions/preview-upgrade")
async def aiohttp_preview_upgrade(request: web.Request) -> web.Response:
    target_tier = request.query.get("target_tier", "PRO_SCALE")
    tenant_id = (
        request.query.get("tenant_id") or
        request.query.get("tenant") or
        request.query.get("tenant_slug") or
        request.headers.get("x-tenant-id") or
        request.headers.get("x-tenant-slug")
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
    try:
        body = await request.json()
        payload = CreateSubPayload(**body)
        res = await create_subscription_logic(payload)
        status_code = int((res.get("error") or {}).get("http_status", 200)) if isinstance(res, dict) else 200
        return web.json_response(res, status=status_code)
    except Exception as e:
        logger.error(f"[CREATE SUB ERROR] {e}")
        return web.json_response({"error": str(e)}, status=500)


@shop_subscription_aiohttp_routes.post("/api/v1/shop/subscriptions/webhook/xendit")
async def aiohttp_xendit_sub_webhook(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        res, status = await handle_xendit_subscription_webhook_logic(data)
        return web.json_response(res, status=status)
    except Exception as e:
        logger.error(f"[XENDIT SUB WEBHOOK ERROR] {e}")
        return web.json_response({"error": str(e)}, status=500)


def register_shop_subscription_routes(app: web.Application):
    app.add_routes(shop_subscription_aiohttp_routes)
    logger.info("[ROUTER] Shop Subscription & Commission routes registered (Aiohttp).")


# --- FastAPI Endpoints ---

@subscription_fastapi_router.get("/preview-upgrade")
async def fastapi_subscription_preview_upgrade(
    target_tier: str = "PRO_SCALE",
    tenant: Optional[str] = None,
    tenant_id: Optional[str] = None,
    tenant_slug: Optional[str] = None
):
    selected = tenant_id or tenant or tenant_slug
    return await preview_upgrade_logic(target_tier=target_tier, tenant_id=selected)


@shop_subscription_fastapi_router.get("/preview-upgrade")
async def fastapi_shop_preview_upgrade(
    target_tier: str = "PRO_SCALE",
    tenant: Optional[str] = None,
    tenant_id: Optional[str] = None,
    tenant_slug: Optional[str] = None
):
    selected = tenant_id or tenant or tenant_slug
    return await preview_upgrade_logic(target_tier=target_tier, tenant_id=selected)


@shop_subscription_fastapi_router.get("/check-slug/{slug}")
async def fastapi_check_slug(slug: str):
    res, _ = await check_slug_availability_logic(slug)
    return res


@shop_subscription_fastapi_router.post("/create")
async def fastapi_create_sub(payload: CreateSubPayload):
    result = await create_subscription_logic(payload)
    if isinstance(result, dict) and result.get("status") == "error":
        error = result.get("error") or {}
        status_code = int(error.get("http_status", 503))
        return JSONResponse(status_code=status_code, content=result)
    return result


@shop_subscription_fastapi_router.post("/webhook/xendit")
@shop_subscription_fastapi_router.post("/api/v1/shop/subscriptions/webhook/xendit")
async def fastapi_xendit_sub_webhook(payload: dict):
    res, status_code = await handle_xendit_subscription_webhook_logic(payload)
    if status_code != 200:
        raise HTTPException(status_code=status_code, detail=res)
    return res