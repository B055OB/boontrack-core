"""
app/routes/whatsapp_gateway_routes.py
FastAPI Router for WhatsApp Growth Engine (Scan QR / BoonTrack WhatsApp Engine & Evolution API Adapter).

Handles:
1. Session connection & QR generation (/sessions/{tenant_slug}/connect).
2. Inbound message processing (/inbound-process) routed to AI Knowledge Base & Commerce AI Engine.
3. Evolution API / BoonTrack WhatsApp Engine webhook listener (/webhook/evolution/{tenant_slug}).
"""

import os
import re
import base64
import asyncio
import logging
import time
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any, List
from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
import httpx

from app.services.storage import upload_media_to_r2

from app.services.whatsapp_service import (
    normalize_phone_number,
    log_to_supabase_messages,
    generate_fast_track_checkout_response,
    EVOLUTION_BASE_URL,
    get_evolution_headers,
    request_evolution_pairing_code,
    get_or_create_evolution_session,
    get_base64_from_media_message,
    get_supabase,
)
from app.services.whatsapp.evolution import get_evolution_session_status_readonly
from app.services.whatsapp.evolution_security import (
    get_canonical_evolution_instance_name,
    is_valid_tenant_uuid,
    is_whatsapp_non_waba_enabled,
    verify_evolution_webhook_secret,
    verify_internal_or_hmac_caller,
)

from app.services.ai_engine import commerce_ai_engine
from app.services.agent_service import process_incoming_message
from app.services.onboarding_service import onboarding_service
from app.services.whatsapp_menu_flow_service import whatsapp_menu_flow_service
from app.services.unified_conversation_service import unified_conversation_engine

logger = logging.getLogger("WHATSAPP_GROWTH_ROUTER")

router = APIRouter(prefix="/api/v1/whatsapp", tags=["WhatsApp Growth Engine"])

BOONTRACK_WA_WORKER_URL = os.getenv("BOONTRACK_WA_WORKER_URL", os.getenv("BAILEYS_WORKER_URL", "http://127.0.0.1:3001"))
BAILEYS_WORKER_URL = BOONTRACK_WA_WORKER_URL


class InboundPayload(BaseModel):
    tenant_slug: Optional[str] = Field(None, description="Merchant tenant slug")
    sender_phone: str = Field(..., description="Customer phone number without @s.whatsapp.net")
    message_body: str = Field(..., description="Message text extracted from BoonTrack WhatsApp Engine")
    sender_name: Optional[str] = Field("Pelanggan", description="Customer contact name")
    bot_strategy: Optional[str] = Field(None, description="Optional override bot strategy: 'trust_builder', 'balanced', 'hard_selling'")
    conversation_scope: Optional[str] = Field("DIRECT", description="DIRECT or GROUP")
    group_jid: Optional[str] = Field(None, description="Group JID for group conversation")
    participant_jid: Optional[str] = Field(None, description="Participant JID in group")
    reply_to_message_id: Optional[str] = Field(None, description="Message ID being quoted/replied to")
    ctwa_clid: Optional[str] = Field(None, description="CTWA Click ID")
    image_base64: Optional[str] = Field(None, description="Base64 encoded image string (data:image/...;base64,...)")
    mime_type: Optional[str] = Field(None, description="MIME type of the media (e.g. image/jpeg)")
    media_url: Optional[str] = Field(None, description="Public media URL (e.g. from R2)")


# In-Flight Provisioning Locks & 15-second Result Cache
_CONNECT_LOCKS: Dict[str, asyncio.Lock] = {}
_LAST_CONNECT_CACHE: Dict[str, Dict[str, Any]] = {}
CACHE_TTL_SECONDS = 15.0
ERROR_CACHE_TTL = 5.0
LOCK_WAIT_TIMEOUT = 12.0


async def execute_connect_growth_session(
    resolved_tenant: str,
    force_refresh: bool = False,
    tenant_id: Optional[str] = None,
) -> tuple[int, Dict[str, Any]]:
    """
    Eksekusi connect session WhatsApp untuk tenant secara deterministik dan idempoten:
    1. Enforces release gate WHATSAPP_NON_WABA_ENABLED === 'true' (else 503 FEATURE_COMING_SOON).
    2. Menggunakan in-flight lock per resolved_tenant untuk mencegah duplicate delete/create session.
    3. Request paralel dalam 10-15 detik menggunakan hasil cache segar (< 15 detik).
    4. Jika lock sedang ditahan dan timeout (12s), mengembalikan status IN_PROGRESS (202).
    """
    clean_slug = (resolved_tenant or "").strip().lower()
    if not clean_slug:
        return status.HTTP_400_BAD_REQUEST, {
            "success": False,
            "error": "tenant_slug is required"
        }

    if not is_whatsapp_non_waba_enabled():
        return status.HTTP_503_SERVICE_UNAVAILABLE, {
            "success": False,
            "status": "COMING_SOON",
            "code": "FEATURE_COMING_SOON",
            "disconnect_reason": "FEATURE_COMING_SOON",
            "tenant_slug": clean_slug,
            "error": "Fitur WhatsApp Connect (Non-WABA QR) masih berstatus Coming Soon.",
        }

    cache_key = (tenant_id or clean_slug).strip().lower()
    now = time.time()

    # 1. Cek recent cache jika tidak force refresh
    if not force_refresh:
        cached = _LAST_CONNECT_CACHE.get(cache_key)
        if cached:
            ttl = CACHE_TTL_SECONDS if cached.get("success") else ERROR_CACHE_TTL
            if (now - cached.get("timestamp", 0)) < ttl:
                logger.info(f"[WA Gateway] Cache hit untuk tenant '{clean_slug}' ({now - cached['timestamp']:.1f}s lalu)")
                return cached["status_code"], cached["data"]

    # 2. Dapatkan lock per tenant
    if cache_key not in _CONNECT_LOCKS:
        _CONNECT_LOCKS[cache_key] = asyncio.Lock()
    lock = _CONNECT_LOCKS[cache_key]

    lock_acquired = False
    try:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=LOCK_WAIT_TIMEOUT)
            lock_acquired = True
        except asyncio.TimeoutError:
            logger.warning(f"[WA Gateway] In-flight lock timeout (12s) untuk tenant '{clean_slug}'. Mengembalikan IN_PROGRESS.")
            return status.HTTP_202_ACCEPTED, {
                "success": True,
                "tenant_slug": clean_slug,
                "status": "IN_PROGRESS",
                "message": "Sesi WhatsApp sedang disiapkan atau dipulihkan. Silakan tunggu beberapa detik."
            }

        # 3. Double-check cache setelah lock berhasil didapatkan
        now_after_lock = time.time()
        if not force_refresh:
            cached = _LAST_CONNECT_CACHE.get(cache_key)
            if cached:
                ttl = CACHE_TTL_SECONDS if cached.get("success") else ERROR_CACHE_TTL
                if (now_after_lock - cached.get("timestamp", 0)) < ttl:
                    logger.info(f"[WA Gateway] Post-lock cache hit untuk tenant '{clean_slug}'")
                    return cached["status_code"], cached["data"]

        # 4. Panggil get_or_create_evolution_session
        try:
            from app.services.whatsapp_service import get_or_create_evolution_session
            try:
                evo_data = await get_or_create_evolution_session(
                    clean_slug,
                    tenant_id=tenant_id,
                    force_refresh=force_refresh,
                )
            except TypeError:
                evo_data = await get_or_create_evolution_session(clean_slug)
            if isinstance(evo_data, dict) and evo_data.get("success"):
                res_data = {
                    "success": True,
                    "tenant_id": evo_data.get("tenant_id") or tenant_id,
                    "tenant_slug": evo_data.get("tenant_slug") or clean_slug,
                    "provider": evo_data.get("provider") or "EVOLUTION",
                    "mode": evo_data.get("mode") or "DEDICATED",
                    "instance_name": evo_data.get("instance_name"),
                    "qr_expires_at": evo_data.get("qr_expires_at"),
                    "base64": evo_data.get("base64") or evo_data.get("qr_image"),
                    "code": evo_data.get("code") or evo_data.get("qr_raw"),
                    "qr_raw": evo_data.get("qr_raw") or evo_data.get("code"),
                    "qr_image": evo_data.get("qr_image") or evo_data.get("base64"),
                    "status": evo_data.get("status"),
                    "phone_number": evo_data.get("phone_number"),
                    "message": "Sesi QR WhatsApp terhubung melalui BoonTrack WhatsApp Engine (BoonTrack Gateway)."
                }
                status_code = status.HTTP_200_OK
                success_flag = True
            else:
                err_msg = (evo_data.get("error") if isinstance(evo_data, dict) else None) or "Gagal membuat atau menghubungkan sesi di BoonTrack Gateway."
                disc_reason = (evo_data.get("disconnect_reason") if isinstance(evo_data, dict) else None) or (evo_data.get("code") if isinstance(evo_data, dict) else None) or "GATEWAY_SESSION_PENDING"
                explicit_status = evo_data.get("status_code") if isinstance(evo_data, dict) else None
                res_data = {
                    "success": False,
                    "tenant_slug": clean_slug,
                    "status": (evo_data.get("status") if isinstance(evo_data, dict) and evo_data.get("status") else "DEGRADED"),
                    "code": (evo_data.get("code") if isinstance(evo_data, dict) else None),
                    "error": err_msg,
                    "disconnect_reason": disc_reason,
                    "detail": evo_data
                }
                status_code = int(explicit_status) if explicit_status else status.HTTP_502_BAD_GATEWAY
                success_flag = False
        except Exception as evo_err:
            logger.error(f"[Evolution Connect Error] {evo_err}")
            res_data = {
                "success": False,
                "tenant_slug": clean_slug,
                "status": "DEGRADED",
                "disconnect_reason": "GATEWAY_UNREACHABLE",
                "error": f"BoonTrack Gateway tidak dapat dihubungi: {str(evo_err)}"
            }
            status_code = status.HTTP_502_BAD_GATEWAY
            success_flag = False

        # 5. Simpan ke cache
        _LAST_CONNECT_CACHE[cache_key] = {
            "timestamp": time.time(),
            "status_code": status_code,
            "success": success_flag,
            "data": res_data
        }
        return status_code, res_data

    finally:
        if lock_acquired:
            lock.release()


@router.get("/sessions/{tenant_slug}/connect", summary="Connect WhatsApp Growth Session (Canonical GET)")
@router.post("/sessions/{tenant_slug}/connect", summary="Connect WhatsApp Growth Session (Canonical POST)")
@router.get("/connect", summary="Connect WhatsApp Growth Session (Scoped Alias GET)")
@router.post("/connect", summary="Connect WhatsApp Growth Session (Scoped Alias POST)")
async def connect_growth_session(
    request: Request,
    tenant_slug: Optional[str] = None,
    tenant: Optional[str] = None,
    slug: Optional[str] = None,
):
    """
    Meminta QR code live socket Evolution API v2 (fail-closed auth + tenant UUID + release gate).
    Mutasi force=true dilarang menggunakan GET (wajib POST/DELETE).
    """
    raw_body = await request.body()
    body = {}
    if raw_body:
        try:
            import json as _json
            body = _json.loads(raw_body.decode("utf-8"))
        except Exception:
            body = {}

    resolved_tenant = (
        tenant_slug
        or tenant
        or slug
        or (body.get("tenant_slug") if isinstance(body, dict) else None)
        or (body.get("tenant") if isinstance(body, dict) else None)
        or (body.get("slug") if isinstance(body, dict) else None)
        or (body.get("tenant_id") if isinstance(body, dict) else None)
        or ""
    ).strip().lower()

    if not resolved_tenant:
        raise HTTPException(status_code=400, detail="tenant_slug is required")

    force = False
    mutating_action = False
    if request:
        qp = request.query_params
        force = (
            qp.get("force", "").lower() in ("1", "true")
            or qp.get("force_refresh", "").lower() in ("1", "true")
            or qp.get("reload", "").lower() in ("1", "true")
        )
        mutating_action = qp.get("action", "").strip().lower() in (
            "reload",
            "logout",
            "disconnect",
            "connect",
            "create",
            "reconnect",
            "reset",
            "delete",
        )
    if isinstance(body, dict) and not force:
        force = bool(body.get("force") or body.get("force_refresh"))

    if request.method.upper() == "GET" and (force or mutating_action):
        return JSONResponse(
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            content={
                "success": False,
                "code": "METHOD_NOT_ALLOWED",
                "error": "Operasi mutasi (force/reload/action) dilarang via GET. Gunakan POST atau DELETE.",
            },
        )

    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=resolved_tenant,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})

    verified_tenant_uuid = str(tenant_record["id"]).strip().lower()
    verified_slug = str(tenant_record.get("slug") or resolved_tenant).strip().lower()

    if not is_whatsapp_non_waba_enabled():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "success": False,
                "status": "COMING_SOON",
                "code": "FEATURE_COMING_SOON",
                "disconnect_reason": "FEATURE_COMING_SOON",
                "error": "Fitur WhatsApp Connect (Non-WABA QR) masih berstatus Coming Soon.",
            },
        )

    # B06: GET is strictly read-only -- NEVER create/restart instances or mutate DB on GET.
    if request.method.upper() == "GET":
        ro_data = await get_evolution_session_status_readonly(
            tenant_slug=verified_slug,
            tenant_id=verified_tenant_uuid,
        )
        ro_status = int(ro_data.get("status_code") or (200 if ro_data.get("success") else 502))
        if ro_status == status.HTTP_200_OK:
            return ro_data
        return JSONResponse(status_code=ro_status, content=ro_data)

    status_code, response_data = await execute_connect_growth_session(
        verified_slug,
        force_refresh=force,
        tenant_id=verified_tenant_uuid,
    )
    if status_code == status.HTTP_200_OK:
        return response_data
    return JSONResponse(status_code=status_code, content=response_data)


@router.post("/sessions/{tenant_slug}/disconnect", summary="Disconnect WhatsApp Growth Session (POST)")
@router.delete("/sessions/{tenant_slug}/disconnect", summary="Disconnect WhatsApp Growth Session (DELETE)")
@router.delete("/sessions/{tenant_slug}/connect", summary="Disconnect WhatsApp Growth Session (DELETE)")
async def disconnect_growth_session(request: Request, tenant_slug: str):
    """Memutuskan & logout sesi Evolution API secara aman (terautentikasi + terikat tenant UUID)."""
    raw_body = await request.body()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=tenant_slug,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})

    if not is_whatsapp_non_waba_enabled():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"},
        )

    verified_uuid = str(tenant_record["id"]).strip().lower()
    verified_slug = str(tenant_record.get("slug") or tenant_slug).strip().lower()
    canonical_instance = get_canonical_evolution_instance_name(verified_uuid)

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.delete(
                f"{EVOLUTION_BASE_URL}/instance/logout/{canonical_instance}",
                headers=get_evolution_headers(),
            )
    except Exception as logout_err:
        logger.warning(f"[WA Disconnect] Evolution logout note for '{canonical_instance}': {logout_err}")

    try:
        sb = get_supabase()
        if sb:
            sb.table("whatsapp_connections").update({
                "status": "DISCONNECTED",
                "is_connected": False,
                "qr_expires_at": None,
                "cleanup_lease_until": None,
                "cleanup_lease_owner": None,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("tenant_id", verified_uuid).eq("provider", "EVOLUTION").execute()
    except Exception as db_err:
        logger.warning(f"[WA Disconnect] DB update note: {db_err}")

    return {
        "success": True,
        "status": "DISCONNECTED",
        "is_connected": False,
        "tenant_id": verified_uuid,
        "tenant_slug": verified_slug,
        "instance_name": canonical_instance,
    }


class PairingCodePayload(BaseModel):
    model_config = {"extra": "allow"}
    phone: str = Field(..., description="Nomor WhatsApp aktif pelanggan/merchant (awali 62)")
    tenant: Optional[str] = Field(None, description="Slug tenant")
    tenant_slug: Optional[str] = Field(None, description="Slug tenant alias")


@router.post("/sessions/{tenant_slug}/pairing-code", summary="Request 8-digit WhatsApp Pairing Code")
@router.post("/pairing-code", summary="Request 8-digit WhatsApp Pairing Code Generic")
async def get_whatsapp_pairing_code_endpoint(
    request: Request,
    payload: PairingCodePayload,
    tenant_slug: Optional[str] = None,
):
    """
    Menghasilkan kode pairing 8 digit resmi WhatsApp via Evolution API v2 (authenticated + release gated).
    """
    slug = (tenant_slug or payload.tenant or payload.tenant_slug or "").strip().lower()
    if not slug:
        return JSONResponse(status_code=400, content={"success": False, "error": "tenant_slug is required"})

    raw_body = await request.body()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=slug,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})

    if not is_whatsapp_non_waba_enabled():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"},
        )

    res = await request_evolution_pairing_code(
        str(tenant_record.get("slug") or slug),
        payload.phone,
        tenant_id=str(tenant_record["id"]),
    )
    if not res.get("success"):
        return JSONResponse(
            status_code=res.get("status_code") or status.HTTP_502_BAD_GATEWAY,
            content=res
        )
    return res


@router.post("/evolution/test", summary="Test Evolution API pairing & connect live")
async def test_evolution_pairing_endpoint(request: Request, phone: Optional[str] = "6281237450222", session: Optional[str] = None):
    if not session:
        return JSONResponse(status_code=400, content={"success": False, "error": "session parameter is required"})
    raw_body = await request.body()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=session,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})
    if not is_whatsapp_non_waba_enabled():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"},
        )
    return await request_evolution_pairing_code(str(tenant_record.get("slug") or session), phone or "", tenant_id=str(tenant_record["id"]))


@router.get("/instance/connectionState/{instance}", summary="Get Evolution API instance connection state")
@router.get("/sessions/{instance}/connection-state", summary="Get instance connection state alias")
async def get_evolution_instance_connection_state(request: Request, instance: str):
    """
    Validasi status koneksi socket instance WhatsApp di Evolution API v2 (authenticated + tenant UUID scoped).
    """
    lookup = instance.strip().lower()
    if lookup.startswith("bt_"):
        lookup = lookup[3:]
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=lookup,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})

    clean_instance = get_canonical_evolution_instance_name(str(tenant_record["id"]))

    headers = get_evolution_headers()
    url = f"{EVOLUTION_BASE_URL}/instance/connectionState/{clean_instance}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                state = data.get("instance", {}).get("state") or data.get("state") or "unknown"
                return {
                    "success": True,
                    "instance": clean_instance,
                    "state": state,
                    "raw": data
                }
            else:
                return JSONResponse(
                    status_code=resp.status_code,
                    content={
                        "success": False,
                        "instance": clean_instance,
                        "status_code": resp.status_code,
                        "error": resp.text[:300]
                    }
                )
    except Exception as exc:
        logger.error(f"[Evolution connectionState Error] {clean_instance}: {exc}")
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "success": False,
                "instance": clean_instance,
                "error": f"Tidak dapat terhubung ke BoonTrack Gateway: {str(exc)}"
            }
        )



tenant_reconnect_router = APIRouter(tags=["Tenant WhatsApp Reconnect Legacy"])


@tenant_reconnect_router.post("/tenant/whatsapp/reconnect", summary="Tenant WhatsApp Reconnect & Pairing Fallback")
async def tenant_whatsapp_reconnect_legacy(request: Request):
    """
    Legacy reconnect endpoint compatibility (authenticated + release gated).
    """
    raw_body = await request.body()
    body = {}
    try:
        import json as _json
        body = _json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        body = {}

    tenant = (body.get("tenant") or body.get("tenant_slug") or "").strip().lower()
    if not tenant:
        return JSONResponse(status_code=400, content={"success": False, "error": "tenant parameter is required"})

    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=tenant,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})
    if not is_whatsapp_non_waba_enabled():
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"},
        )

    verified_uuid = str(tenant_record["id"]).strip().lower()
    verified_slug = str(tenant_record.get("slug") or tenant).strip().lower()
    phone = body.get("phone") or body.get("phone_number") or body.get("phoneNumber")

    if phone:
        return await request_evolution_pairing_code(verified_slug, str(phone), tenant_id=verified_uuid)

    evo_data = await get_or_create_evolution_session(verified_slug, tenant_id=verified_uuid)
    return {"success": bool(evo_data.get("success")), "tenant": verified_slug, **(evo_data or {})}


@tenant_reconnect_router.get("/sessions/{tenant_slug}/connect", summary="Connect WhatsApp Growth Session Legacy Alias (GET)")
@tenant_reconnect_router.post("/sessions/{tenant_slug}/connect", summary="Connect WhatsApp Growth Session Legacy Alias (POST)")
@tenant_reconnect_router.get("/connect", summary="Connect WhatsApp Growth Session Legacy Root Alias (GET)")
@tenant_reconnect_router.post("/connect", summary="Connect WhatsApp Growth Session Legacy Root Alias (POST)")
async def connect_growth_session_legacy_alias(
    request: Request,
    tenant_slug: Optional[str] = None,
    tenant: Optional[str] = None,
    slug: Optional[str] = None,
):
    """Legacy alias endpoint for WhatsApp Growth connect without /api/v1/whatsapp prefix."""
    return await connect_growth_session(
        tenant_slug=tenant_slug,
        tenant=tenant,
        slug=slug,
        request=request,
    )


async def aiohttp_pairing_code_handler(request):
    from aiohttp import web
    raw_body = await request.read()
    try:
        import json as _json
        body = _json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        body = {}
    tenant_slug = (
        request.match_info.get("tenant_slug")
        or (body.get("tenant") if isinstance(body, dict) else None)
        or (body.get("tenant_slug") if isinstance(body, dict) else None)
        or ""
    ).strip().lower()
    if not tenant_slug:
        return web.json_response({"success": False, "error": "tenant_slug is required"}, status=400)

    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=tenant_slug,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    if not is_whatsapp_non_waba_enabled():
        return web.json_response({"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"}, status=503)

    phone = (body.get("phone") or body.get("phone_number") or body.get("phoneNumber") if isinstance(body, dict) else None) or request.query.get("phone") or ""
    result = await request_evolution_pairing_code(
        str(tenant_record.get("slug") or tenant_slug),
        str(phone),
        tenant_id=str(tenant_record["id"]),
    )
    return web.json_response(result, status=int(result.get("status_code") or (200 if result.get("success") else 502)))


async def aiohttp_tenant_reconnect_handler(request):
    from aiohttp import web
    raw_body = await request.read()
    try:
        import json as _json
        body = _json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception:
        body = {}
    tenant = (
        (body.get("tenant") if isinstance(body, dict) else None)
        or (body.get("tenant_slug") if isinstance(body, dict) else None)
        or ""
    ).strip().lower()
    if not tenant:
        return web.json_response({"success": False, "error": "tenant parameter is required"}, status=400)

    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=tenant,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    if not is_whatsapp_non_waba_enabled():
        return web.json_response({"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"}, status=503)

    verified_uuid = str(tenant_record["id"]).strip().lower()
    verified_slug = str(tenant_record.get("slug") or tenant).strip().lower()
    phone = body.get("phone") or body.get("phone_number") or body.get("phoneNumber") if isinstance(body, dict) else None
    if phone:
        res = await request_evolution_pairing_code(verified_slug, str(phone), tenant_id=verified_uuid)
        return web.json_response(res, status=int(res.get("status_code") or (200 if res.get("success") else 502)))
    evo_data = await get_or_create_evolution_session(verified_slug, tenant_id=verified_uuid)
    return web.json_response({"success": bool(evo_data.get("success")), "tenant": verified_slug, **(evo_data or {})})


async def aiohttp_connection_state_handler(request):
    try:
        from aiohttp import web
        instance = (request.match_info.get("instance") or "").strip()
        if not instance:
            return web.json_response({"success": False, "error": "instance parameter is required"}, status=400)
        lookup = instance.lower()
        if lookup.startswith("bt_"):
            lookup = lookup[3:]
        ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
            headers=request.headers,
            target_tenant_identifier=lookup,
        )
        if not ok or not tenant_record:
            return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
        clean_instance = get_canonical_evolution_instance_name(str(tenant_record["id"]))
        headers = get_evolution_headers()
        url = f"{EVOLUTION_BASE_URL}/instance/connectionState/{clean_instance}"
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                state = data.get("instance", {}).get("state") or data.get("state") or "unknown"
                return web.json_response({"success": True, "instance": clean_instance, "state": state, "raw": data})
            else:
                return web.json_response({"success": False, "instance": clean_instance, "error": resp.text[:300]}, status=resp.status_code)
    except Exception as exc:
        from aiohttp import web
        return web.json_response({"success": False, "error": str(exc)}, status=502)


async def aiohttp_connect_growth_session_handler(request):
    """
    aiohttp handler untuk WhatsApp Growth Session Connect (authenticated + release gated + UUID bound).
    """
    try:
        from aiohttp import web
        raw_body = await request.read()
        body = {}
        if raw_body:
            try:
                import json as _json
                body = _json.loads(raw_body.decode("utf-8"))
            except Exception:
                body = {}

        tenant_slug = (
            request.match_info.get("tenant_slug")
            or request.query.get("tenant_slug")
            or request.query.get("tenant")
            or request.query.get("slug")
            or (body.get("tenant_slug") if isinstance(body, dict) else None)
            or (body.get("tenant") if isinstance(body, dict) else None)
            or (body.get("slug") if isinstance(body, dict) else None)
            or (body.get("tenant_id") if isinstance(body, dict) else None)
            or ""
        ).strip().lower()

        if not tenant_slug:
            return web.json_response({"success": False, "error": "tenant_slug is required"}, status=400)

        force = (
            request.query.get("force", "").lower() in ("1", "true")
            or request.query.get("force_refresh", "").lower() in ("1", "true")
            or request.query.get("reload", "").lower() in ("1", "true")
            or (bool(body.get("force") or body.get("force_refresh")) if isinstance(body, dict) else False)
        )
        mutating_action = request.query.get("action", "").strip().lower() in (
            "reload",
            "logout",
            "disconnect",
            "connect",
            "create",
            "reconnect",
            "reset",
            "delete",
        )

        if request.method.upper() == "GET" and (force or mutating_action):
            return web.json_response(
                {"success": False, "code": "METHOD_NOT_ALLOWED", "error": "Operasi mutasi (force/reload/action) dilarang via GET."},
                status=405,
            )

        ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
            headers=request.headers,
            target_tenant_identifier=tenant_slug,
            body_bytes=raw_body,
        )
        if not ok or not tenant_record:
            return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)

        if not is_whatsapp_non_waba_enabled():
            return web.json_response(
                {"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON", "disconnect_reason": "FEATURE_COMING_SOON"},
                status=503,
            )

        verified_uuid = str(tenant_record["id"]).strip().lower()
        verified_slug = str(tenant_record.get("slug") or tenant_slug).strip().lower()
        if request.method.upper() == "GET":
            ro_data = await get_evolution_session_status_readonly(
                tenant_slug=verified_slug,
                tenant_id=verified_uuid,
            )
            ro_status = int(ro_data.get("status_code") or (200 if ro_data.get("success") else 502))
            return web.json_response(ro_data, status=ro_status)

        status_code, data = await execute_connect_growth_session(
            verified_slug,
            force_refresh=force,
            tenant_id=verified_uuid,
        )
        return web.json_response(data, status=status_code)
    except Exception as exc:
        from aiohttp import web
        logger.error(f"[aiohttp connect_growth_session Error] {exc}")
        return web.json_response({"success": False, "error": str(exc)}, status=500)


async def aiohttp_disconnect_growth_session_handler(request):
    from aiohttp import web
    raw_body = await request.read()
    tenant_slug = (request.match_info.get("tenant_slug") or request.query.get("tenant_slug") or "").strip().lower()
    if not tenant_slug:
        return web.json_response({"success": False, "error": "tenant_slug is required"}, status=400)
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=tenant_slug,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    if not is_whatsapp_non_waba_enabled():
        return web.json_response({"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON"}, status=503)

    verified_uuid = str(tenant_record["id"]).strip().lower()
    canonical_instance = get_canonical_evolution_instance_name(verified_uuid)
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            await client.delete(f"{EVOLUTION_BASE_URL}/instance/logout/{canonical_instance}", headers=get_evolution_headers())
    except Exception:
        pass
    try:
        sb = get_supabase()
        if sb:
            sb.table("whatsapp_connections").update({
                "status": "DISCONNECTED",
                "is_connected": False,
                "qr_expires_at": None,
                "cleanup_lease_until": None,
                "cleanup_lease_owner": None,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("tenant_id", verified_uuid).eq("provider", "EVOLUTION").execute()
    except Exception:
        pass
    return web.json_response({"success": True, "status": "DISCONNECTED", "tenant_id": verified_uuid, "instance_name": canonical_instance})


def register_whatsapp_gateway_routes(app):
    """Mendaftarkan seluruh route WhatsApp gateway (pairing, reconnect, Evolution webhook, status) ke server aiohttp."""
    existing_routes = {
        (getattr(r, "method", "").upper(), getattr(getattr(r, "resource", None), "canonical", None))
        for r in app.router.routes()
    }

    def _safe_add_route(method: str, path: str, handler):
        if (method.upper(), path) not in existing_routes:
            try:
                if method.upper() == "POST":
                    app.router.add_post(path, handler)
                elif method.upper() == "GET":
                    app.router.add_get(path, handler)
                elif method.upper() == "DELETE":
                    app.router.add_delete(path, handler)
                existing_routes.add((method.upper(), path))
            except Exception as e:
                logger.warning(f"[register_whatsapp_gateway_routes] Skip {method} {path}: {e}")

    # WhatsApp Growth Session Connect / Disconnect Routes
    _safe_add_route("GET", "/api/v1/whatsapp/sessions/{tenant_slug}/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/sessions/{tenant_slug}/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/sessions/{tenant_slug}/disconnect", aiohttp_disconnect_growth_session_handler)
    _safe_add_route("DELETE", "/api/v1/whatsapp/sessions/{tenant_slug}/disconnect", aiohttp_disconnect_growth_session_handler)
    _safe_add_route("DELETE", "/api/v1/whatsapp/sessions/{tenant_slug}/connect", aiohttp_disconnect_growth_session_handler)
    _safe_add_route("GET", "/api/v1/whatsapp/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("GET", "/sessions/{tenant_slug}/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("POST", "/sessions/{tenant_slug}/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("GET", "/connect", aiohttp_connect_growth_session_handler)
    _safe_add_route("POST", "/connect", aiohttp_connect_growth_session_handler)

    _safe_add_route("POST", "/tenant/whatsapp/reconnect", aiohttp_tenant_reconnect_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/sessions/{tenant_slug}/pairing-code", aiohttp_pairing_code_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/pairing-code", aiohttp_pairing_code_handler)

    # Evolution API Connection State Endpoints
    _safe_add_route("GET", "/instance/connectionState/{instance}", aiohttp_connection_state_handler)
    _safe_add_route("GET", "/api/v1/whatsapp/instance/connectionState/{instance}", aiohttp_connection_state_handler)

    # Evolution API Webhook Endpoints
    _safe_add_route("POST", "/api/v1/whatsapp/webhook/evolution/{tenant_slug}", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/webhook/evolution/{tenant_slug}/messages-upsert", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/webhook/evolution", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/evolution/webhook", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/whatsapp/webhook/evolution/{tenant_slug}", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/whatsapp/webhook/evolution/{tenant_slug}/messages-upsert", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/whatsapp/webhook/evolution", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/webhook/evolution/{tenant_slug}", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/webhook/evolution", aiohttp_evolution_webhook_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/inbound-process", aiohttp_inbound_process_handler)
    _safe_add_route("POST", "/api/v1/whatsapp/sync-gateway-webhook", aiohttp_sync_gateway_webhook_handler)
    logger.info("[register_whatsapp_gateway_routes] Evolution API webhook, pairing, and connectionState routes mounted to aiohttp.")



def extract_customer_name(text: str, fallback: str = "Kakak") -> str:
    """
    Ekstraksi nama pembeli secara cerdas & tangguh dari isi pesan percakapan.
    Mendukung variasi: 'Nama Lengkap: Aldi', 'Nama Asli: Aldi', 'Nama: Aldi', 'Full Name: Aldi'.
    Menghilangkan bug pushName WhatsApp (seperti 'hijau', 'admin', 'user') agar tidak disapa salah.
    """
    clean_text = str(text or "")
    pattern = re.compile(
        r"(?:nama\s+lengkap|nama\s+asli|nama\s+saya|full\s*name|nama|name)\s*[:=\-]?\s*([a-zA-Z\s\.'\-]+?)(?:[\n,;.]|\s+email|\s+no|\s+hp|\s+wa|$)",
        re.IGNORECASE
    )
    m = pattern.search(clean_text)
    if m:
        val = m.group(1).strip().strip(".,;:-").strip()
        if val and len(val) >= 2 and val.lower() not in ("lengkap", "asli", "saya", "kamu", "anda", "toko", "admin"):
            return val.title()

    fb = str(fallback or "").strip()
    if not fb or fb.lower() in ("pelanggan", "kakak", "hijau", "merah", "biru", "user", "guest", "test", "tester", "admin", "owner", "customer"):
        return "Kakak"
    if re.match(r"^[\d\+\s\-]+$", fb):
        return "Kakak"
    return fb



async def check_and_handle_session_handover_and_toggle(
    tenant_slug: str,
    sender_phone: str,
    incoming_text: str,
    sender_name: str = "Kakak",
    conversation_scope: str = "DIRECT",
) -> Optional[Dict[str, Any]]:
    """
    Auto-Mute Handover & Toggle Command (Instance 081215567168 & Tenant):
    1. Explicit 'PAUSE' and 'RESUME' (case-insensitive, trimmed) for manual session toggle.
    2. Bot rejection intent (/(bicara dengan|admin|owner|manusia|cs manual)/i) activates:
       - is_paused = True
       - current_state = 'HANDOVER_TO_HUMAN'
       - 24-hour locked duration (paused_until = now() + 24 hours)
    3. Auto-Mute Guard:
       - If session is currently paused/handover, drops auto-reply and holds message for manual CS.

    SAFETY GUARD:
    - Group discussions (conversation_scope == "GROUP") are strictly exempt from handover escalation
      and auto-mute pause guards to prevent group messages or tech/AI discussions from muting the bot
      or locking sessions to HUMAN_ACTIVE.
    """
    if not sender_phone or not incoming_text:
        return None

    # Guard: GROUP conversation scope is strictly exempt from handover and pause locks.
    # Group discussions must never trigger handover to human CS, auto-mute, or lock sessions into HUMAN_ACTIVE.
    if (conversation_scope or "").upper() == "GROUP":
        return None

    clean_digits = normalize_phone_number(sender_phone) or re.sub(r"\D", "", sender_phone)
    raw_clean = incoming_text.strip()
    raw_upper = raw_clean.upper()
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    paused_until_iso = (now_dt + timedelta(hours=24)).isoformat()
    sb = get_supabase()

    # 1. Manual Toggle Command: PAUSE / #PAUSE (Admin Silent Command)
    raw_lower = raw_clean.lower()
    if raw_lower in ("pause", "#pause"):
        logger.info(f"[SESSION_TOGGLE_COMMAND] Manual PAUSE received for '{clean_digits}' on tenant '{tenant_slug}'")
        if sb:
            try:
                sb.table("conversation_sessions").upsert({
                    "tenant_id": tenant_slug,
                    "session_id": f"wa_{tenant_slug}_{clean_digits}",
                    "channel": "WHATSAPP",
                    "user_identifier": clean_digits,
                    "current_state": "HANDOVER_TO_HUMAN",
                    "is_paused": True,
                    "paused_at": now_iso,
                    "paused_by": "admin_command",
                    "paused_until": paused_until_iso,
                    "metadata": {"manual_toggle": "PAUSE", "paused_by": "admin_command", "paused_at": now_iso},
                    "updated_at": now_iso,
                }, on_conflict="tenant_id,user_identifier").execute()
                sb.table("conversations").update({
                    "bot_paused": True,
                    "bot_mode": "HUMAN_ACTIVE",
                    "updated_at": now_iso,
                }).or_(f"tenant_slug.eq.{tenant_slug},tenant_id.eq.{tenant_slug}").eq("phone_number", clean_digits).execute()
            except Exception as _e:
                logger.warning(f"[SESSION_TOGGLE_PAUSE_DB_ERR] {_e}")

        return {
            "handled": True,
            "status": "success",
            "bot_paused": True,
            "action": "MANUAL_PAUSE",
            "is_paused": True,
            "paused_by": "admin_command",
            "paused_at": now_iso,
            "reply_text": None,
            "message": "Session paused by admin command (silent)",
        }

    # 2. Manual Toggle Command: RESUME / #RESUME (Admin Silent Command)
    if raw_lower in ("resume", "#resume"):
        logger.info(f"[SESSION_TOGGLE_COMMAND] Manual RESUME received for '{clean_digits}' on tenant '{tenant_slug}'")
        if sb:
            try:
                sb.table("conversation_sessions").upsert({
                    "tenant_id": tenant_slug,
                    "session_id": f"wa_{tenant_slug}_{clean_digits}",
                    "channel": "WHATSAPP",
                    "user_identifier": clean_digits,
                    "current_state": "ACTIVE",
                    "is_paused": False,
                    "paused_at": None,
                    "paused_by": "admin_command",
                    "paused_until": None,
                    "metadata": {"manual_toggle": "RESUME", "resumed_by": "admin_command", "resumed_at": now_iso},
                    "updated_at": now_iso,
                }, on_conflict="tenant_id,user_identifier").execute()
                sb.table("conversations").update({
                    "bot_paused": False,
                    "bot_mode": "AI_ACTIVE",
                    "updated_at": now_iso,
                }).or_(f"tenant_slug.eq.{tenant_slug},tenant_id.eq.{tenant_slug}").eq("phone_number", clean_digits).execute()
            except Exception as _e:
                logger.warning(f"[SESSION_TOGGLE_RESUME_DB_ERR] {_e}")

        return {
            "handled": True,
            "status": "success",
            "bot_paused": False,
            "action": "MANUAL_RESUME",
            "is_paused": False,
            "paused_by": "admin_command",
            "paused_at": None,
            "reply_text": None,
            "message": "Session resumed by admin command (silent)",
        }

    # 3. Buyer Escalation Intent to Human CS
    from app.services.ai.grounding import is_handover_intent, HANDOVER_TRANSITION_REPLY
    if is_handover_intent(raw_clean):
        logger.info(f"[BUYER_ESCALATION_HANDOVER] Escalation intent detected from '{clean_digits}' on tenant '{tenant_slug}': '{raw_clean[:60]}'")
        if sb:
            try:
                sb.table("conversation_sessions").upsert({
                    "tenant_id": tenant_slug,
                    "session_id": f"wa_{tenant_slug}_{clean_digits}",
                    "channel": "WHATSAPP",
                    "user_identifier": clean_digits,
                    "current_state": "HANDOVER_TO_HUMAN",
                    "is_paused": True,
                    "paused_at": now_iso,
                    "paused_by": "user_request_human",
                    "paused_until": paused_until_iso,
                    "metadata": {"handover_reason": "user_request_human", "paused_by": "user_request_human", "paused_at": now_iso, "trigger_text": raw_clean[:100]},
                    "updated_at": now_iso,
                }, on_conflict="tenant_id,user_identifier").execute()
                sb.table("conversations").update({
                    "bot_paused": True,
                    "bot_mode": "HUMAN_ACTIVE",
                    "status": "unassigned",
                    "updated_at": now_iso,
                }).or_(f"tenant_slug.eq.{tenant_slug},tenant_id.eq.{tenant_slug}").eq("phone_number", clean_digits).execute()
            except Exception as _e:
                logger.warning(f"[BUYER_ESCALATION_DB_ERR] {_e}")

        return {
            "handled": True,
            "status": "success",
            "bot_paused": True,
            "action": "HANDOVER_TO_HUMAN",
            "is_paused": True,
            "paused_by": "user_request_human",
            "paused_at": now_iso,
            "reply_text": HANDOVER_TRANSITION_REPLY,
        }

    # 4. Active Pause Guard (Auto-Mute): if session is currently paused/handover, mute bot
    # Exemption: Core Owner / Tester (+62 812-1556-7168) & Personal contacts testing bot
    if (
        clean_digits in ("6281215567168", "081215567168", "81215567168")
        or clean_digits.endswith("81215567168")
        or clean_digits in ("6282130580323", "082130580323", "82130580323", "6282113914613", "082113914613", "82113914613")
    ):
        return None

    is_paused_active = False
    if sb:
        try:
            s_res = (
                sb.table("conversation_sessions")
                .select("current_state, is_paused, paused_until, paused_at, paused_by")
                .eq("tenant_id", tenant_slug)
                .eq("user_identifier", clean_digits)
                .maybe_single()
                .execute()
            )
            if s_res and s_res.data:
                s_data = s_res.data
                is_state_paused = s_data.get("current_state") in ("HANDOVER_TO_HUMAN", "PAUSED")
                is_flag_paused = bool(s_data.get("is_paused"))
                p_until = s_data.get("paused_until")
                if is_state_paused or is_flag_paused:
                    if p_until:
                        try:
                            p_dt = datetime.fromisoformat(str(p_until).replace("Z", "+00:00"))
                            if p_dt > datetime.now(timezone.utc):
                                is_paused_active = True
                        except Exception:
                            is_paused_active = True
                    else:
                        is_paused_active = True
        except Exception as _chk_err:
            logger.debug(f"[ACTIVE_PAUSE_CHECK_ERR] {_chk_err}")

    if not is_paused_active:
        try:
            from app.services.rotary_routing_service import rotary_routing_service
            if rotary_routing_service.is_bot_paused_for_phone(tenant_slug, clean_digits):
                is_paused_active = True
        except Exception:
            pass

    if is_paused_active:
        logger.info(f"[BOT_MUTED] Session '{clean_digits}' on tenant '{tenant_slug}' is HANDOVER_TO_HUMAN/PAUSED. Auto-reply suppressed.")
        return {
            "handled": True,
            "status": "success",
            "bot_paused": True,
            "action": "DROP_PAUSED",
            "reply_text": None,
            "message": "Sesi dalam status HANDOVER_TO_HUMAN / PAUSED. Balasan otomatis ditahan."
        }

    return None


@router.post("/inbound-process")
async def process_inbound_message(payload: InboundPayload):

    """
    Memproses logika pesan masuk BoonTrack WhatsApp Engine (Growth Plan):
    1. Memetakan session ID / tenant_slug ke toko yang sesuai secara presisi.
    2. Menjalankan pipeline AI Knowledge Base & Commerce Rules.
    3. Mengembalikan reply_text ke worker BoonTrack WhatsApp Engine untuk di-dispatch via sock.sendMessage.
    """
    # 1. Validasi & Normalisasi Tenant Routing (Utamakan tenant_slug sebelum tenant_id)
    clean_phone = normalize_phone_number(payload.sender_phone)
    raw_tenant = str(payload.tenant_slug or "").strip().lower()
    if not raw_tenant or raw_tenant in ("default", "null", "undefined", "none"):
        logger.warning(f"[SECURITY_UNMAPPED_TENANT] No valid tenant_slug provided for {clean_phone}. Dropping immediately.")
        return {
            "status": "error",
            "message": "Tenant tidak dikenali.",
            "reply_text": None,
        }
    if raw_tenant in ("52967979-4760-4cea-b686-cdbdb389c0e1", "app_shop_v1", "app-shop-v1", "app_shop", "app-shop", "boontrack-app-shop", "boontrack_app_shop"):
        tenant_slug = "boon"
    else:
        tenant_slug = raw_tenant
    incoming_text = payload.message_body.strip()
    contact_name = extract_customer_name(incoming_text, fallback=payload.sender_name or "Kakak")
    text_lower = incoming_text.lower()
    conversation_scope = (payload.conversation_scope or "DIRECT").upper()

    # 7-Layer Ingress Protection & Circuit Breaker Guard (§4.2, §8.4, §9.8)
    from app.services.ingress_pipeline import ingress_pipeline
    ingress_decision = await ingress_pipeline.evaluate_ingress(
        tenant_slug=tenant_slug,
        sender_phone=clean_phone,
        incoming_text=incoming_text,
        wa_message_id=getattr(payload, "message_id", None) or getattr(payload, "id", None),
        from_me=getattr(payload, "from_me", False),
        is_waba=False,
        is_transactional=False,
        raw_payload=payload.model_dump() if hasattr(payload, "model_dump") else {},
    )
    if not ingress_decision.allowed:
        return {
            "status": "success" if ("PAUSE" in ingress_decision.action or "RESUME" in ingress_decision.action) else "ignored",
            "action": ingress_decision.action,
            "reason": ingress_decision.reason,
            "reply_text": None,
            "llm_calls": ingress_decision.llm_calls,
            "outbound_calls": ingress_decision.outbound_calls,
        }

    # Log Terminal Detail Poin 3: Saat pesan masuk diterima
    logger.info(
        f"\n========================================================\n"
        f"[GROWTH GATEWAY INBOUND] 📩 Pesan Masuk Diterima dari BoonTrack WhatsApp Engine!\n"
        f"  • Pengirim     : {clean_phone} (raw: {payload.sender_phone})\n"
        f"  • Tenant ID    : {tenant_slug}\n"
        f"  • Scope        : {conversation_scope}\n"
        f"  • Isi Pesan    : \"{incoming_text}\"\n"
        f"========================================================"
    )

    # =========================================================================
    # DEDICATED SALES REPRESENTATIVE & KONSULTAN BISNIS MODE (P0 LOCK)
    # Berlaku untuk tenant 'boon' / instance 'boontrack-app-shop' (081215567168) / GROUP:
    # 1. BYPASS & NONAKTIFKAN alur kartu storefront, template toko Checkout Lite, dan keranjang belanja.
    # 2. Alihkan SEMUA pesan masuk (baik GROUP mention maupun DIRECT DM) LANGSUNG ke
    #    generate_group_boonpilot_reply(text_clean).
    # 3. Kembalikan murni balasan teks Sales Representative tanpa media/kartu banner.
    # =========================================================================
    # Auto-Mute Handover & Toggle Command (Instance 081215567168 & Tenant)
    toggle_res = await check_and_handle_session_handover_and_toggle(
        tenant_slug=tenant_slug,
        sender_phone=clean_phone,
        incoming_text=incoming_text,
        sender_name=contact_name,
        conversation_scope=conversation_scope,
    )
    if toggle_res and toggle_res.get("handled"):
        return {
            "status": "success",
            "tenant_slug": tenant_slug,
            "conversation_scope": conversation_scope,
            "group_jid": payload.group_jid,
            "bot_paused": toggle_res.get("bot_paused", False),
            "reply_text": toggle_res.get("reply_text"),
            "media_url": None,
            "action": toggle_res.get("action"),
        }

    is_boon_sales_rep = (
        tenant_slug == "boon"
        or conversation_scope == "GROUP"
        or "boon" in tenant_slug
        or "app_shop" in tenant_slug
        or "app-shop" in tenant_slug
    )
    if is_boon_sales_rep:
        from app.services.official_support_router import resolve_official_bot_dual_role
        dual_res = await resolve_official_bot_dual_role(
            incoming_text=incoming_text,
            sender_phone=clean_phone,
            contact_name=contact_name,
            conversation_scope=conversation_scope,
            group_jid=payload.group_jid,
            image_base64=payload.image_base64,
            mime_type=payload.mime_type or "image/jpeg",
        )
        return {
            "status": "success",
            "tenant_slug": dual_res.get("tenant_slug", tenant_slug),
            "conversation_scope": conversation_scope,
            "group_jid": payload.group_jid,
            "bot_strategy": dual_res.get("role", "dual_role_official_bot"),
            "reply_text": dual_res.get("reply_text"),
            "media_url": dual_res.get("media_url"),
        }

    reply: Optional[str] = None
    reply_media_url: Optional[str] = None

    # Resolve Bot Strategy for this tenant
    store_details = onboarding_service.get_tenant_details_by_slug(tenant_slug) or {}
    tenant_info = store_details.get("tenant", {})
    resolved_strategy = (
        payload.bot_strategy
        or tenant_info.get("bot_strategy")
        or store_details.get("persona", {}).get("bot_strategy")
        or "trust_builder"
    ).lower().strip()

    # Entitlement / Tier Detection (ARCHITECTURE.md: CHECKOUT_LITE DILARANG menggunakan AI)
    tenant_tier = str(tenant_info.get("tier") or "").strip().upper()
    tenant_meta = tenant_info.get("metadata") or store_details.get("metadata") or {}
    if not isinstance(tenant_meta, dict):
        tenant_meta = {}
    is_bot_active = (
        tenant_info.get("is_bot_active") is True
        or tenant_meta.get("is_bot_active") is True
        or (tenant_info.get("is_bot_active") is None and tenant_meta.get("is_bot_active") is not False)
    )
    is_paid_tier = tenant_tier in ("SOLO", "PRO_SCALE", "ADS_PERFORMANCE", "ADS_PERF", "ENTERPRISE", "TEAM_SCALE", "SOLO_TRIAL")

    is_checkout_lite = (
        tenant_tier in ("CHECKOUT_LITE", "LITE")
        or "checkout_lite" in tenant_slug
        or "checkout-lite" in tenant_slug
    )
    if not is_checkout_lite and not (is_paid_tier and is_bot_active):
        try:
            from app.services.entitlement_service import tenant_context_resolver
            ctx = await tenant_context_resolver.resolve(tenant_slug)
            if ctx.plan in ("CHECKOUT_LITE", "LITE"):
                is_checkout_lite = True
            elif not tenant_context_resolver.can_use(ctx, "ai_bot"):
                if not (is_paid_tier or is_bot_active):
                    is_checkout_lite = True
        except Exception:
            pass

    # Mode Bot Guard: Manual CS vs AI Otomatis (bot_paused)
    is_tenant_bot_paused = bool(tenant_info.get("metadata", {}).get("bot_paused")) or bool(tenant_info.get("bot_paused"))
    is_phone_paused = False
    try:
        from app.services.rotary_routing_service import rotary_routing_service
        is_phone_paused = rotary_routing_service.is_bot_paused_for_phone(tenant_slug, clean_phone)
    except Exception as _b_err:
        pass

    clean_p = "".join(c for c in str(clean_phone or "") if c.isdigit())
    is_core_tester = (
        conversation_scope != "GROUP"
        or clean_p in ("6281215567168", "081215567168", "81215567168")
        or clean_p.endswith("81215567168")
        or clean_p in ("6282130580323", "082130580323", "82130580323", "6282113914613", "082113914613", "82113914613")
    )

    if (is_tenant_bot_paused or is_phone_paused) and not is_core_tester:
        logger.info(f"[GROWTH GATEWAY BOT PAUSED] Bot AI dijeda untuk '{tenant_slug}' (tenant_paused={is_tenant_bot_paused}, phone_paused={is_phone_paused}). CS Manual aktif, menahan balasan otomatis.")
        return {
            "status": "success",
            "tenant": tenant_slug,
            "bot_paused": True,
            "reply_text": None,
            "message": "Pesan masuk dicatat ke Inbox Console. Mode bot dijeda (CS Manual aktif)."
        }

    # 1.5 Custom Keyword Auto-Reply Rules per Tenant
    from app.services.auto_reply_service import find_tenant_auto_reply
    custom_auto_reply = await find_tenant_auto_reply(
        tenant_slug=tenant_slug,
        user_message=incoming_text,
        tenant_metadata=tenant_info.get("metadata") or store_details.get("metadata"),
    )
    if custom_auto_reply:
        logger.info(f"[GROWTH GATEWAY AUTO-REPLY] Matched custom keyword rule for '{tenant_slug}' from '{clean_phone}'")
        reply = custom_auto_reply

    is_group_scope = payload.conversation_scope == "GROUP" and bool(payload.group_jid)
    is_boon_tenant = tenant_slug.lower() in ("boon", "boontrack-app-shop", "boontrack_app_shop", "app_shop", "app-shop")

    if is_group_scope and is_boon_tenant:
        from app.whatsapp.traffic_splitter import generate_group_boonpilot_reply
        text_for_boonpilot = re.sub(r"@[\w.]+", "", incoming_text).strip() or incoming_text.strip()
        group_reply = await generate_group_boonpilot_reply(text_for_boonpilot)
        return {
            "status": "success",
            "tenant_slug": tenant_slug,
            "conversation_scope": "GROUP",
            "group_jid": payload.group_jid,
            "bot_strategy": "boonpilot_group",
            "reply_text": group_reply,
            "media_url": None,
        }

    # Entitlement Guard (ARCHITECTURE.md): CHECKOUT_LITE DILARANG menggunakan Conversational AI / LLM
    if is_checkout_lite:
        logger.warning(
            f"[ENTITLEMENT_PROTECTION_BLOCKED] Tenant '{tenant_slug}' is on tier CHECKOUT_LITE (ai_bot disabled). "
            "Skipping AI pipelines and falling back to dynamic store template."
        )
        if not reply and not is_group_scope:
            # 1. Ganti nama toko dengan tenant_name (ambil 'BoonTrack Official Shop')
            store_name = (
                tenant_info.get("name")
                or tenant_info.get("tenant_name")
                or store_details.get("tenant", {}).get("name")
            )
            if not store_name or "52967979" in str(store_name) or str(store_name).lower() == "boon":
                if tenant_slug == "boon" or str(tenant_info.get("id")) == "52967979-4760-4cea-b686-cdbdb389c0e1":
                    store_name = "BoonTrack Official Shop"
                else:
                    store_name = tenant_slug.replace("-", " ").title()

            from app.whatsapp.traffic_splitter import get_tenant_greeting_message
            reply = get_tenant_greeting_message(
                store_name=store_name,
                tenant_slug=tenant_slug,
                tenant_meta=tenant_meta,
            )
    else:
        engine_res = None
        inbound_history = []
        if not reply:
            # Scope Isolation: if GROUP (non-boon), isolate conversation session key so it never collides with private DM
            conv_sender_id = f"group:{payload.group_jid}" if (is_group_scope) else clean_phone

            # Muat riwayat pesan nyata dari Supabase agar bot tidak amnesia
            if clean_phone and not is_group_scope:
                try:
                    from app.services.conversation_history_service import get_recent_chat_history
                    inbound_history = await get_recent_chat_history(tenant_slug, clean_phone, limit=10)
                except Exception as _ih_err:
                    logger.debug(f"[INBOUND HISTORY NOTE] {_ih_err}")

            engine_res = await unified_conversation_engine.process_chat(
                tenant_slug=tenant_slug,
                message=incoming_text,
                sender_id=conv_sender_id,
                sender_name=contact_name,
                channel="whatsapp",
                history=inbound_history,
                image_base64=payload.image_base64,
                mime_type=payload.mime_type or "image/jpeg",
            )
            if (engine_res.get("action") == "DROP_PAUSED" or (engine_res.get("bot_paused") and not engine_res.get("reply"))) and not is_core_tester:
                logger.info(f"[GROWTH GATEWAY BOT PAUSED] Sesi '{clean_phone}' dijeda (HANDOVER_TO_HUMAN / PAUSED). Menahan respons otomatis.")
                return {
                    "status": "success",
                    "tenant": tenant_slug,
                    "bot_paused": True,
                    "reply_text": None,
                    "message": "Sesi dalam status HANDOVER_TO_HUMAN. Balasan otomatis ditahan."
                }

            # Jika trigger greeting awal, handover manusia, direct payment, CTWA, katalog kosong, atau produk di luar database
            if engine_res and engine_res.get("reply"):
                if (
                    tenant_slug == "onlineboost"
                    or engine_res.get("action") in (
                        "SHOW_MENU", "CS_HANDOVER", "HANDOVER_TO_HUMAN",
                        "DIRECT_PAYMENT_INSTRUCTIONS", "GATEKEEPER_QRIS_ISSUED",
                        "SINGLE_OFFER_PITCH", "WAITING_VERIFICATION", "STATE_TRANSITION"
                    )
                    or engine_res.get("unassigned_triggered")
                ):
                    reply = engine_res.get("reply")
                    if engine_res.get("media_url") or engine_res.get("qr_code_url"):
                        reply_media_url = engine_res.get("media_url") or engine_res.get("qr_code_url")

    # 1.7 APP_SHOP_V1 Interactive Catalog Interceptor — DISABLED (Shop mode bypassed, locked to pure Sales Rep)
    # Alur menu/katalog interaktif toko dinonaktifkan agar tidak mengirim kartu banner paket.

    # 2. Pipeline Numbered Menu Flow: Tanya Produk -> Pilih Nomor -> Testimoni / Beli / Kembali
    # Jika pesan memuat media gambar, lewati menu numbered flow agar diproses multimodal oleh AI
    if not reply and not payload.image_base64:
        menu_reply = await whatsapp_menu_flow_service.process_message(
            tenant_slug=tenant_slug,
            sender_phone=clean_phone,
            incoming_text=incoming_text,
            contact_name=contact_name,
        )
        if menu_reply:
            logger.info(f"[GROWTH GATEWAY MENU] Handled by Numbered Menu Flow for '{clean_phone}'")
            reply = menu_reply

    # 2.5 Native Checkout / Lead Collection State Machine
    # Tangkap data email & nama calon pembeli yang dikirim di chat WhatsApp
    email_match = re.search(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', incoming_text)
    if not reply and email_match:
        extracted_email = email_match.group(0).lower().strip()
        name_match = re.search(r'(?:nama|name)\s*[:=]\s*([^\n,]+)', incoming_text, re.IGNORECASE)
        is_tka = str(tenant_slug or "").strip().lower() in ("tumbuh-kembang-anak", "tumbuhkembanganak", "tumbuh_kembang_anak")
        salutation_lead = "Ayah/Bunda" if is_tka else "Kakak"
        extracted_name = name_match.group(1).strip() if name_match else (contact_name if (contact_name and contact_name != "Kakak") else salutation_lead)
        logger.info(f"[NATIVE LEAD COLLECTION] Captured lead for '{tenant_slug}': name='{extracted_name}', email='{extracted_email}', phone='{clean_phone}'")

        # Persist lead ke Supabase
        try:
            sb = get_supabase()
            if sb:
                lead_data = {
                    "tenant_slug": tenant_slug,
                    "customer_name": extracted_name,
                    "customer_phone": clean_phone,
                    "customer_email": extracted_email,
                    "status": "QUALIFIED",
                    "source": "whatsapp_native_checkout",
                }
                sb.table("leads").insert(lead_data).execute()
        except Exception as _lead_db_err:
            logger.debug(f"[NATIVE LEAD DB WARN] {_lead_db_err}")

        # Dapatkan rincian produk toko
        from app.services.whatsapp.commerce import get_tenant_products_from_db, generate_fast_track_checkout_response
        store_name, products = get_tenant_products_from_db(tenant_slug)
        if is_tka:
            from app.services.unified_conversation_service import resolve_tumbuh_kembang_product
            sel_prod = resolve_tumbuh_kembang_product(incoming_text, history=inbound_history, catalog=products) or {}
        else:
            sel_prod = products[0] if products else {}

        prod_title = sel_prod.get("title") or sel_prod.get("name") or f"Layanan {store_name}"
        prod_price = float(sel_prod.get("promo_price") or sel_prod.get("price") or 0)
        prod_slug = str(sel_prod.get("slug") or sel_prod.get("id") or "").strip()
        if is_tka:
            prod_checkout_url = f"https://konsul.littlebitefeeding.com/p/{prod_slug}" if prod_slug else "https://konsul.littlebitefeeding.com"
        else:
            prod_checkout_url = f"https://shop.boontrack.com/{tenant_slug}/p/{prod_slug}" if prod_slug else f"https://shop.boontrack.com/{tenant_slug}"

        try:
            fast_reply, invoice, _ = await generate_fast_track_checkout_response(
                tenant_slug=tenant_slug,
                from_phone=clean_phone,
                contact_name=extracted_name,
                product_key=prod_slug,
            )
            qris_media_target = invoice.get("media_url") or invoice.get("qr_code_url") or invoice.get("image_url")
            is_seller_qris = invoice.get("provider") in ("SELLER_NATIVE_QRIS", "xendit") or invoice.get("is_manual") is True or bool(qris_media_target)
            if is_tka:
                fast_reply = re.sub(r"\b(Kak|Kakak)\b", "Ayah/Bunda", fast_reply, flags=re.IGNORECASE)

            # B01-R1: Durable order persistence & Inbox acknowledgment BEFORE sending QR/payment instruction
            from app.services.whatsapp.transaction_dispatcher import (
                dispatch_order_durable,
                dispatch_meta_capi_checkout_initiated,
            )
            try:
                order_ack = await dispatch_order_durable(
                    tenant_slug=tenant_slug,
                    invoice=invoice,
                    buyer_name=extracted_name,
                    buyer_email=extracted_email,
                    buyer_phone=clean_phone,
                    gateway_channel="unofficial_evolution",
                )
            except Exception as _ord_err:
                order_ack = {"acknowledged": False, "error": str(_ord_err)}
            if order_ack.get("acknowledged"):
                try:
                    asyncio.create_task(dispatch_meta_capi_checkout_initiated(
                        tenant_slug=tenant_slug,
                        invoice=invoice,
                        buyer_name=extracted_name,
                        buyer_email=extracted_email,
                        buyer_phone=clean_phone,
                    ))
                except Exception as _ev_err:
                    logger.warning(f"[CHECKOUT EVENTS DISPATCH WARN] {_ev_err}")
            if not order_ack.get("acknowledged"):
                logger.error(
                    "[CHECKOUT ORDER NOT ACKNOWLEDGED] tenant=%s err=%s",
                    tenant_slug,
                    order_ack.get("error"),
                )
                reply_media_url = None
                reply = (
                    f"Mohon maaf {salutation_lead} *{extracted_name}*, sistem pencatatan pesanan sedang sinkronisasi. "
                    f"Silakan tunggu sebentar atau klik ulang link toko berikut:\n{prod_checkout_url}"
                )
            elif is_seller_qris:
                reply = (
                    f"Terima kasih {salutation_lead} *{extracted_name}*! 🙏\n\n"
                    f"Data pendaftaran {salutation_lead} telah kami catat:\n"
                    f"• *Nama:* {extracted_name}\n"
                    f"• *Email:* {extracted_email}\n"
                    f"• *Paket:* {prod_title} (Rp{prod_price:,.0f})\n\n"
                    f"{fast_reply}"
                )
                if qris_media_target:
                    reply_media_url = qris_media_target
            else:
                pay_link = invoice.get("invoice_url") or prod_checkout_url
                reply = (
                    f"Terima kasih {salutation_lead} *{extracted_name}*! 🙏\n\n"
                    f"Data pendaftaran {salutation_lead} telah kami catat:\n"
                    f"• *Nama:* {extracted_name}\n"
                    f"• *Email:* {extracted_email}\n"
                    f"• *Paket:* {prod_title} (Rp{prod_price:,.0f})\n\n"
                    f"Silakan selesaikan pembayaran melalui tautan resmi berikut:\n"
                    f"👉 *Link Pembayaran Instan QRIS:*\n{pay_link}\n\n"
                    f"🛒 *Link Storefront / Web Checkout:*\n{prod_checkout_url}\n\n"
                    f"_Setelah pembayaran terverifikasi, link akses materi & member area akan dikirimkan otomatis ke email {salutation_lead}._ ✨"
                )
        except Exception as _inv_err:
            reply = (
                f"Terima kasih {salutation_lead} *{extracted_name}*! 🙏\n\n"
                f"Data pendaftaran {salutation_lead} telah kami catat:\n"
                f"• *Nama:* {extracted_name}\n"
                f"• *Email:* {extracted_email}\n"
                f"• *Paket:* {prod_title} (Rp{prod_price:,.0f})\n\n"
                f"Untuk menyelesaikan transaksi dan pembayaran via QRIS otomatis, silakan klik link resmi kami:\n"
                f"👉 {prod_checkout_url}\n\n"
                f"_Akses materi akan otomatis aktif setelah pembayaran berhasil._ ✨"
            )

    # 2.8 SOP Direct Checkout WhatsApp & Strict Reader Accounts Intent (§14.1 & §15.2)
    # STRICT TENANT GUARD: Hanya aktif jika tenant_slug == 'boontrack' (Nomor resmi platform BoonTrack sendiri)
    # Tenant merchant (solusi-ads, buatinvideo, dll) WAJIB bypass total dan dialirkan langsung ke AI/CS toko masing-masing!
    if not reply and tenant_slug == "boontrack":
        from app.services.ai.grounding import (
            is_setup_toko_intent,
            generate_setup_toko_consultation_reply,
            is_reader_inquiry_intent,
            generate_reader_account_explanation_reply,
            is_capi_or_sync_inquiry_intent,
            generate_capi_and_sync_explanation_reply,
        )
        if is_setup_toko_intent(incoming_text, tenant_slug=tenant_slug):
            logger.info(f"[GROWTH GATEWAY] Matched SOP Direct Checkout WA (Setup Toko / Terima Beres) for '{clean_phone}'")
            reply = generate_setup_toko_consultation_reply(contact_name, tenant_slug=tenant_slug)
        elif is_reader_inquiry_intent(incoming_text, tenant_slug=tenant_slug):
            logger.info(f"[GROWTH GATEWAY] Matched Strict Reader 5 Accounts inquiry for '{clean_phone}'")
            reply = generate_reader_account_explanation_reply(contact_name, tenant_slug=tenant_slug)
        elif is_capi_or_sync_inquiry_intent(incoming_text, tenant_slug=tenant_slug):
            logger.info(f"[GROWTH GATEWAY] Matched CAPI / Customer Sync inquiry for '{clean_phone}'")
            reply = generate_capi_and_sync_explanation_reply(contact_name, tenant_slug=tenant_slug)

    # 3. Pipeline Auto-Reply: Deteksi Checkout & Pembelian Cepat
    if not reply:
        if resolved_strategy == "trust_builder":
            # Mode trust_builder hanya trigger checkout instan jika user eksplisit berniat beli/bayar
            is_buy_intent = any(
                kw in text_lower for kw in [
                    "saya mau beli", "saya mau bayar", "saya mau order", "beli sekarang", "transfer sekarang", "kirim link bayar", "kirim qris"
                ]
            )
        elif resolved_strategy == "hard_selling":
            is_buy_intent = any(
                kw in text_lower for kw in [
                    "beli", "order", "checkout", "bayar", "qris", "ambil promo", "daftar sekarang", "harga"
                ]
            )
        else:  # balanced
            is_buy_intent = any(
                kw in text_lower for kw in [
                    "beli", "order", "checkout", "bayar qris", "qris", "ambil promo", "daftar sekarang"
                ]
            )

        if is_buy_intent:
            logger.info(f"[GROWTH GATEWAY] Deteksi niat beli dari '{clean_phone}' untuk toko '{tenant_slug}' (Strategy: {resolved_strategy})")
            try:
                fast_reply, invoice, _ = await generate_fast_track_checkout_response(
                    tenant_slug=tenant_slug,
                    from_phone=clean_phone,
                    contact_name=contact_name,
                )
                if fast_reply and invoice:
                    from app.services.whatsapp.transaction_dispatcher import (
                        dispatch_order_durable,
                        dispatch_meta_capi_checkout_initiated,
                    )
                    try:
                        order_ack = await dispatch_order_durable(
                            tenant_slug=tenant_slug,
                            invoice=invoice,
                            buyer_name=contact_name,
                            buyer_email="",
                            buyer_phone=clean_phone,
                            gateway_channel="unofficial_evolution",
                        )
                    except Exception as _ord_err:
                        order_ack = {"acknowledged": False, "error": str(_ord_err)}
                    if order_ack.get("acknowledged"):
                        reply = fast_reply
                        if invoice.get("media_url") or invoice.get("qr_code_url"):
                            reply_media_url = invoice.get("media_url") or invoice.get("qr_code_url")
                        try:
                            asyncio.create_task(dispatch_meta_capi_checkout_initiated(
                                tenant_slug=tenant_slug,
                                invoice=invoice,
                                buyer_name=contact_name,
                                buyer_email="",
                                buyer_phone=clean_phone,
                            ))
                        except Exception as _ev_err:
                            logger.warning(f"[CHECKOUT EVENTS DISPATCH WARN] {_ev_err}")
                    else:
                        logger.error(
                            "[GROWTH FAST TRACK ORDER NOT ACKNOWLEDGED] tenant=%s err=%s",
                            tenant_slug,
                            order_ack.get("error"),
                        )
                        reply_media_url = None
                        reply = "Mohon maaf Kak, sistem pencatatan pesanan sedang sinkronisasi. Mohon coba kirim pesan lagi sebentar ya."
                elif fast_reply:
                    reply = fast_reply
            except Exception as ft_err:
                logger.warning(f"[GROWTH FAST TRACK WARN] {ft_err}")

    # 4. Pipeline AI Knowledge Base & Unified Conversation Engine
    if not reply:
        if engine_res and engine_res.get("reply"):
            reply = engine_res.get("reply")
        else:
            logger.info(
                f"[GROWTH GATEWAY AI] 🧠 Mengambil jawaban dari AI Knowledge Base "
                f"(Strategy: '{resolved_strategy}') untuk tenant '{tenant_slug}'..."
            )
            try:
                reply = await commerce_ai_engine.generate_commerce_response(
                    tenant_slug=tenant_slug,
                    user_message=incoming_text,
                    user_phone=clean_phone,
                    user_name=contact_name,
                    button_id=None,
                    history=inbound_history,
                    bot_strategy=resolved_strategy,
                    image_base64=payload.image_base64,
                    mime_type=payload.mime_type or "image/jpeg",
                )
            except Exception as ai_err:
                logger.error(f"[GROWTH AI ERROR] Error in commerce_ai_engine for '{tenant_slug}': {ai_err}", exc_info=True)

    # 5. Fallback ke General Agent / Tenant Persona Handler
    if not reply:
        logger.info(f"[GROWTH GATEWAY FALLBACK] Mencoba general process_incoming_message...")
        try:
            reply = await process_incoming_message(
                tenant_slug=tenant_slug,
                message=incoming_text,
                user_phone=clean_phone,
                user_name=contact_name,
                image_base64=payload.image_base64,
                mime_type=payload.mime_type or "image/jpeg",
            )
        except Exception as proc_err:
            logger.error(f"[GROWTH PROCESS ERROR] Error in process_incoming_message: {proc_err}", exc_info=True)

    # 6. Default welcoming response jika AI tidak merespons
    if not reply:
        # 1. Ganti nama toko dengan tenant_name (ambil 'BoonTrack Official Shop')
        store_name = (
            tenant_info.get("name")
            or tenant_info.get("tenant_name")
            or store_details.get("tenant", {}).get("name")
        )
        if not store_name or "52967979" in str(store_name) or str(store_name).lower() == "boon":
            if tenant_slug == "boon" or str(tenant_info.get("id")) == "52967979-4760-4cea-b686-cdbdb389c0e1":
                store_name = "BoonTrack Official Shop"
            else:
                store_name = tenant_slug.replace("-", " ").title()

        # STRICT GUARD: Jika pesan BUKAN pesan pertama (sudah ada history), DILARANG menempelkan greeting/formulir!
        has_prior_chat = bool(inbound_history and len(inbound_history) > 0)
        if has_prior_chat:
            reply = (
                f"Ada yang bisa kami bantu lagi untuk toko atau layanan *{store_name}*, Kak? 😊\n\n"
                f"Katalog & pemesanan resmi: https://shop.boontrack.com/{tenant_slug}"
            )
        elif not is_group_scope:
            from app.whatsapp.traffic_splitter import get_tenant_greeting_message
            reply = get_tenant_greeting_message(
                store_name=store_name,
                tenant_slug=tenant_slug,
                tenant_meta=tenant_meta,
            )

    # Log Terminal Detail Poin 3: Saat balasan siap dikirim
    logger.info(
        f"[GROWTH GATEWAY REPLY READY] ✅ Balasan Terbentuk untuk {clean_phone} "
        f"(Strategy: {resolved_strategy}, {len(reply)} chars): \"{reply[:80]}...\""
    )

    # Atomic Quota Decrement (24h unique sender window §4.2)
    if reply and not is_boon_sales_rep:
        try:
            from app.services.quota_service import quota_service
            asyncio.create_task(quota_service.decrement_session_quota_if_eligible(
                tenant_slug=tenant_slug,
                sender_phone=clean_phone,
            ))
        except Exception as _q_err:
            logger.debug(f"[QUOTA_DECREMENT_TASK_WARN] {_q_err}")

    # Catat pesan masuk dan keluar ke Supabase secara asinkron
    asyncio.create_task(log_to_supabase_messages(
        sender="user",
        text=incoming_text,
        tenant_id=tenant_slug,
        channel="boontrack_whatsapp_engine",
        user_phone=clean_phone,
        user_name=contact_name,
    ))
    asyncio.create_task(log_to_supabase_messages(
        sender="bot",
        text=reply,
        tenant_id=tenant_slug,
        channel="boontrack_whatsapp_engine",
        user_phone=clean_phone,
        user_name=contact_name,
    ))

    session = whatsapp_menu_flow_service.get_session(tenant_slug, clean_phone)

    return {
        "status": "success",
        "tenant_slug": tenant_slug,
        "bot_strategy": resolved_strategy,
        "current_state": session.current_state,
        "selected_product_id": session.selected_product_id,
        "reply_text": reply,
        "media_url": reply_media_url
    }


# ============================================================================
# BOONTRACK STORE ACTIVATION HANDLER
# ============================================================================

async def handle_store_activation_request(
    token: str,
    sender_phone: str,
    instance_name: str = "boontrack-gateway",
    raw_text: str = ""
) -> Dict[str, Any]:
    """
    Menangani aktivasi pendaftaran toko BoonTrack via WhatsApp:
    1. Parsing token (BT-XXXX) dan nomor HP pengirim (format E.164 / 62xxx).
    2. Mencari record pendaftaran di tabel tenants (atau store_registrations).
    3. Update status verifikasi:
       - status = 'active'
       - is_active = True
       - metadata.wa_verification_status = 'verified'
       - metadata.wa_verified = True
       - metadata.is_verified = True
       - metadata.phone = sender_phone
       - metadata.whatsapp_number = sender_phone
       - metadata.wa_verified_at = timestamp
    4. Mengirimkan balasan konfirmasi via Evolution API:
       'Verifikasi Berhasil! Toko BoonTrack Anda telah aktif. Silakan kembali ke browser untuk melanjutkan ke Dashboard.'
    """
    clean_token = token.upper().strip()
    clean_phone = normalize_phone_number(sender_phone) or re.sub(r"\D", "", sender_phone)

    logger.info(f"[STORE ACTIVATION] Processing activation: token='{clean_token}', phone='{clean_phone}', instance='{instance_name}'")

    supabase = get_supabase()
    matched_tenant = None

    if supabase:
        try:
            # 1. Cari berdasarkan metadata->>wa_verification_token
            res = supabase.table("tenants").select("*").filter("metadata->>wa_verification_token", "eq", clean_token).execute()
            if res and res.data and len(res.data) > 0:
                matched_tenant = res.data[0]
            else:
                # 2. Fallback pencarian fleksibel untuk status pending
                all_pending = supabase.table("tenants").select("*").in_("status", ["pending_wa_verification", "pending", "trial"]).limit(50).execute()
                for t in (all_pending.data or []):
                    t_meta = t.get("metadata") or {}
                    if str(t_meta.get("wa_verification_token") or "").upper().strip() == clean_token:
                        matched_tenant = t
                        break
        except Exception as db_err:
            logger.error(f"[STORE ACTIVATION DB ERROR] {db_err}")

    # Fallback pencarian in-memory registry jika belum/tidak tersinkron di Supabase
    if not matched_tenant:
        try:
            from app.services.onboarding_service import onboarding_service
            for t_slug, t_data in onboarding_service._tenants_by_slug.items():
                t_meta = t_data.get("metadata") or {}
                cand_token = str(t_meta.get("wa_verification_token") or t_data.get("wa_verification_token") or "").upper().strip()
                if cand_token == clean_token:
                    matched_tenant = t_data
                    break
        except Exception as mem_err:
            logger.debug(f"[STORE ACTIVATION IN-MEMORY LOOKUP NOTE] {mem_err}")

    # Balasan pesan konfirmasi
    if matched_tenant:
        tenant_id = matched_tenant.get("id")
        tenant_slug = matched_tenant.get("slug")
        meta = matched_tenant.get("metadata") or {}
        meta["wa_verification_status"] = "verified"
        meta["wa_verified"] = True
        meta["is_verified"] = True
        meta["phone"] = clean_phone
        meta["whatsapp_number"] = clean_phone
        meta["wa_verified_at"] = datetime.now(timezone.utc).isoformat()

        matched_tenant["status"] = "active"
        matched_tenant["is_active"] = True
        matched_tenant["metadata"] = meta

        # Update in-memory registry
        try:
            from app.services.onboarding_service import onboarding_service
            if tenant_slug and tenant_slug in onboarding_service._tenants_by_slug:
                onboarding_service._tenants_by_slug[tenant_slug].update(matched_tenant)
        except Exception:
            pass

        update_payload = {
            "status": "active",
            "is_active": True,
            "metadata": meta,
        }

        if supabase:
            try:
                supabase.table("tenants").update(update_payload).eq("id", tenant_id).execute()
                logger.info(f"[STORE ACTIVATION] Tenant '{tenant_slug}' (ID: {tenant_id}) activated successfully!")
            except Exception as update_err:
                logger.error(f"[STORE ACTIVATION UPDATE ERROR] {update_err}")

        # Sinkronisasi ke store_registrations jika tabel tersedia
        try:
            supabase.table("store_registrations").update({
                "status": "verified",
                "is_verified": True,
                "whatsapp_number": clean_phone,
                "verified_at": datetime.now(timezone.utc).isoformat()
            }).eq("verification_token", clean_token).execute()
        except Exception:
            pass

        success_msg = (
            "Selamat! Nomor WhatsApp Anda berhasil diverifikasi untuk akun BoonTrack. "
            "Silakan lanjutkan pengaturan toko Anda di browser."
        )

        # Kirim balasan konfirmasi resmi via Meta Cloud API (WABA)
        try:
            from app.services.whatsapp.cloud_api import send_whatsapp_text
            await send_whatsapp_text(
                to_phone=clean_phone,
                text=success_msg,
                tenant_id="shop",
            )
            logger.info(f"[STORE ACTIVATION DISPATCH] Sent to {clean_phone} via Meta Cloud API")
        except Exception as send_err:
            logger.error(f"[STORE ACTIVATION DISPATCH ERROR] {send_err}")

        # Catat ke messages & telemetry
        from app.services.telemetry_service import track_whatsapp_message
        track_whatsapp_message("OUTBOUND", tenant_id=tenant_slug or "boontrack-shop", session_id=clean_phone, classification="activation_success")
        asyncio.create_task(log_to_supabase_messages(
            sender="bot",
            text=success_msg,
            tenant_id=tenant_slug or "boontrack-shop",
            channel="whatsapp",
            user_phone=clean_phone,
            user_name="Owner Toko",
        ))

        return {
            "status": "success",
            "action": "store_activation",
            "verified": True,
            "tenant_slug": tenant_slug,
            "token": clean_token,
            "reply": success_msg
        }
    else:
        logger.warning(f"[STORE ACTIVATION] Token '{clean_token}' not found in database.")
        not_found_msg = (
            f"Kode verifikasi {clean_token} tidak ditemukan atau pendaftaran sudah kadaluarsa. "
            f"Silakan periksa kembali tautan verifikasi di browser Anda."
        )
        try:
            from app.services.whatsapp.cloud_api import send_whatsapp_text
            await send_whatsapp_text(
                to_phone=clean_phone,
                text=not_found_msg,
                tenant_id="shop",
            )
            logger.info(f"[STORE ACTIVATION DISPATCH] Error reply sent to {clean_phone} via Meta Cloud API")
        except Exception as send_err:
            logger.error(f"[STORE ACTIVATION DISPATCH ERROR] {send_err}")

        return {
            "status": "not_found",
            "action": "store_activation",
            "verified": False,
            "token": clean_token,
            "reply": not_found_msg
        }


# ============================================================================
# EVOLUTION API WEBHOOK LISTENER (MESSAGES_UPSERT)
# ============================================================================

async def _handle_connection_update_event(
    payload: Dict[str, Any],
    connection: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Menangani event CONNECTION_UPDATE dari Evolution API secara terikat strict ke tenant_id
    hasil resolusi tabel whatsapp_connections (tanpa menebak nama instance/slug).
    """
    instance_name = str(connection.get("instance_name") or payload.get("instance") or "").strip()
    verified_tenant_id = str(connection.get("tenant_id") or "").strip().lower()
    verified_slug = str(connection.get("tenant_slug") or verified_tenant_id).strip().lower()

    if not verified_tenant_id or not instance_name:
        return {"status": "ignored", "reason": "SECURITY_UNMAPPED_WHATSAPP_INSTANCE"}

    data = payload.get("data") or {}
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        data = {}

    state = str(
        data.get("state")
        or data.get("connection")
        or payload.get("state")
        or ""
    ).lower().strip()

    if not state:
        logger.debug(f"[CONNECTION_UPDATE] Ignoring payload without state for instance '{instance_name}'")
        return {"status": "ignored", "reason": "no_state_field"}

    is_connected = state in ("open", "connected")
    if is_connected:
        canonical_status = "CONNECTED"
    elif state in ("close", "closed", "disconnected", "logged_out"):
        canonical_status = "DISCONNECTED"
    elif state == "refused":
        canonical_status = "refused"
    else:
        canonical_status = "CONNECTING"

    now_iso = datetime.now(timezone.utc).isoformat()
    logger.info(
        f"[CONNECTION_UPDATE] Instance '{instance_name}' tenant_id='{verified_tenant_id}' "
        f"state='{state}' -> status='{canonical_status}', is_connected={is_connected}"
    )

    try:
        sb = get_supabase()
        if sb and instance_name:
            update_fields: Dict[str, Any] = {
                "is_connected": is_connected,
                "status": canonical_status,
                "updated_at": now_iso,
            }
            if is_connected:
                update_fields["connected_at"] = now_iso
                update_fields["qr_expires_at"] = None
                update_fields["cleanup_lease_until"] = None
                update_fields["cleanup_lease_owner"] = None
            sb.table("whatsapp_connections").update(update_fields).eq(
                "tenant_id", verified_tenant_id
            ).eq("instance_name", instance_name).execute()
            logger.info(
                f"[CONNECTION_UPDATE] DB updated: instance='{instance_name}' status={canonical_status} is_connected={is_connected}"
            )
    except Exception as db_err:
        logger.error(f"[CONNECTION_UPDATE DB ERROR] {db_err}")

    return {
        "status": "connection_update_processed",
        "instance": instance_name,
        "tenant_id": verified_tenant_id,
        "tenant": verified_slug,
        "connection_status": canonical_status,
        "state": state,
        "is_connected": is_connected,
    }


_CONNECTION_BY_INSTANCE_CACHE: Dict[str, Any] = {}


def get_connection_by_instance(instance_name: str) -> Optional[Dict[str, Any]]:
    """
    P0 ARSITEKTUR HARD BOUNDARY:
    Ambil metadata koneksi secara eksak dari tabel whatsapp_connections.
    DILARANG KERAS menebak prefix nama instance (tenant_<slug>), slug toko, atau fallback default.
    """
    if not instance_name or not str(instance_name).strip():
        return None
    clean_inst = str(instance_name).strip()

    # Drop shared gateway generic names from tenant context resolution
    if clean_inst in ("boontrack-gateway", "boontrack-holding", "default"):
        return None

    now = time.time()
    if clean_inst in _CONNECTION_BY_INSTANCE_CACHE:
        cached_ts, cached_conn = _CONNECTION_BY_INSTANCE_CACHE[clean_inst]
        if (now - cached_ts) < 60.0:
            return cached_conn

    result: Optional[Dict[str, Any]] = None

    try:
        from app.services.whatsapp_service import get_supabase
        sb = get_supabase()
        if sb:
            res = sb.table("whatsapp_connections").select("*").or_(f"instance_name.eq.{clean_inst},tenant_slug.eq.{clean_inst}").limit(1).execute()
            if res.data and len(res.data) > 0:
                result = res.data[0]
                _CONNECTION_BY_INSTANCE_CACHE[clean_inst] = (now, result)
                return result
    except Exception as e:
        logger.error(f"[SECURITY_CONN_LOOKUP_ERROR] Instance '{clean_inst}': {e}")

    # Fallback to direct DB query (bypasses any RLS or client issues)
    try:
        from app.services.rotary_routing_service import rotary_routing_service
        conn = rotary_routing_service._get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, tenant_id, tenant_slug, instance_name, provider, channel_type, phone_number, status, metadata FROM whatsapp_connections WHERE instance_name = %s OR tenant_slug = %s LIMIT 1",
                    (clean_inst, clean_inst)
                )
                row = cur.fetchone()
                if row:
                    result = {
                        "id": str(row[0]),
                        "tenant_id": str(row[1]) if row[1] else None,
                        "tenant_slug": str(row[2]) if row[2] else None,
                        "instance_name": str(row[3]),
                        "provider": str(row[4]) if row[4] else None,
                        "channel_type": str(row[5]) if row[5] else None,
                        "phone_number": str(row[6]) if row[6] else None,
                        "status": str(row[7]) if row[7] else None,
                        "metadata": row[8] if isinstance(row[8], dict) else {},
                    }
                    _CONNECTION_BY_INSTANCE_CACHE[clean_inst] = (now, result)
                    return result
        finally:
            conn.close()
    except Exception as db_err:
        logger.debug(f"[SECURITY_CONN_DB_FALLBACK_ERROR] Instance '{clean_inst}': {db_err}")

    _CONNECTION_BY_INSTANCE_CACHE[clean_inst] = (now, None)
    return None


def get_tenant_by_instance(instance_name: str) -> Optional[str]:
    """
    Mengembalikan tenant_id / tenant_slug hanya jika terdaftar 100% di whatsapp_connections.
    """
    conn = get_connection_by_instance(instance_name)
    if not conn:
        return None
    cand_slug = (conn.get("tenant_id") or conn.get("tenant_slug") or "").strip().lower()
    return cand_slug if cand_slug else None

async def process_evolution_webhook_payload(payload: Dict[str, Any], tenant_slug: Optional[str] = None) -> Dict[str, Any]:
    """
    Core Ingestion Logic untuk webhook Evolution API (Baileys Engine).

    Event yang ditangani:
    - CONNECTION_UPDATE  : Memperbarui status is_connected di database.
    - MESSAGES_UPSERT    : Memproses pesan masuk & mengirim balasan AI Commerce.

    ISOLATION GUARANTEE (tenant webhook):
    - Webhook endpoint /webhook/evolution/{tenant_slug} HANYA memproses pesan
      dalam lingkup tenant tersebut.
    - Endpoint ini TIDAK PERNAH memanggil resolve_dynamic_tenant_for_whatsapp()
      maupun memicu pesan template platform sistem (DEMO_MENU_TEXT, menu sambutan
      platform). Semua routing diselesaikan dari tenant_slug path parameter atau
      nama instance Evolution API.
    """
    event = str(payload.get("event") or "").lower()

    if event and event not in ("connection.update", "connection_update", "messages.upsert", "messages_upsert"):
        return {"status": "ignored", "event": event}

    # =========================================================================
    # INGRESS HARD BOUNDARY (P0 SECURITY MANDATE) & INSTANCE RESOLUTION FIRST
    # Must run BEFORE both CONNECTION_UPDATE and MESSAGES_UPSERT!
    # =========================================================================
    instance_name = str(payload.get("instance") or "").strip()
    if not instance_name:
        logger.warning("[SECURITY_UNMAPPED_WHATSAPP_INSTANCE] Missing instance_name in Evolution webhook payload. Dropping immediately.")
        return {"status": "ignored", "reason": "missing_instance"}

    connection = get_connection_by_instance(instance_name)
    if not connection:
        logger.warning(f"[SECURITY_UNMAPPED_WHATSAPP_INSTANCE] Instance '{instance_name}' is not registered in whatsapp_connections. Dropping immediately.")
        return {"status": "ignored", "reason": "SECURITY_UNMAPPED_WHATSAPP_INSTANCE"}

    conn_slug = str(connection.get("tenant_slug") or "").strip().lower()
    conn_tenant_id = str(connection.get("tenant_id") or "").strip().lower()
    conn_inst = str(connection.get("instance_name") or "").strip().lower()
    valid_conn_identifiers = {conn_tenant_id, conn_slug, conn_inst} - {""}

    if not valid_conn_identifiers or not conn_tenant_id:
        logger.warning(f"[SECURITY_UNMAPPED_WHATSAPP_INSTANCE] Instance '{instance_name}' has empty tenant_id in whatsapp_connections. Dropping immediately.")
        return {"status": "ignored", "reason": "SECURITY_UNMAPPED_WHATSAPP_INSTANCE"}

    # Canonical alias set for App Shop V1 internal tenant (boon / boontrack-app-shop / UUID)
    _APP_SHOP_V1_ALIASES = {
        "52967979-4760-4cea-b686-cdbdb389c0e1",
        "boon",
        "boontrack-app-shop",
        "boontrack_app_shop",
        "boontrack-shop",
        "boontrack_shop",
        "app_shop_v1",
        "app-shop-v1",
        "app_shop",
        "app-shop",
    }

    # URL tenant_slug validation — verifies URL matches tenant UUID, slug, instance_name, or App Shop aliases
    if tenant_slug:
        url_slug_clean = tenant_slug.strip().lower()
        both_are_app_shop = url_slug_clean in _APP_SHOP_V1_ALIASES and bool(_APP_SHOP_V1_ALIASES.intersection(valid_conn_identifiers))
        is_matched = both_are_app_shop or (url_slug_clean in valid_conn_identifiers)
        if not is_matched:
            logger.warning(
                f"[SECURITY_CROSS_LEAK_PREVENTED] URL tenant '{url_slug_clean}' does not match "
                f"connection identifiers {valid_conn_identifiers} (instance: '{instance_name}'). Dropping immediately."
            )
            return {"status": "ignored", "reason": "tenant_mismatch"}

    # --- Handler CONNECTION_UPDATE (resolved from whatsapp_connections first!) ---
    if event in ("connection.update", "connection_update"):
        return await _handle_connection_update_event(payload, connection)

    data = payload.get("data", {})
    if isinstance(data, list) and len(data) > 0:
        data = data[0]
    elif not isinstance(data, dict):
        data = {}

    # Jika payload Baileys membungkus data di dalam list 'messages'
    if "messages" in data and isinstance(data["messages"], list) and len(data["messages"]) > 0:
        data = data["messages"][0]

    key_obj = data.get("key", {}) if isinstance(data.get("key"), dict) else {}
    message_obj = data.get("message", {}) if isinstance(data.get("message"), dict) else {}

    # 3. Utamakan tenant_slug sebelum tenant_id
    resolved_tenant = conn_slug or conn_tenant_id
    if resolved_tenant in _APP_SHOP_V1_ALIASES:
        resolved_tenant = "boon"

    # Validasi DEDICATED vs SHARED GATEWAY:
    conn_mode = str((connection.get("metadata") or {}).get("mode") or connection.get("channel_type") or "DEDICATED").upper()
    if conn_mode == "SHARED":
        logger.warning(f"[SECURITY_SHARED_GATEWAY] Instance '{instance_name}' is SHARED. 2-way AI Commerce not allowed. Dropping.")
        return {"status": "ignored", "reason": "shared_gateway_inbound_not_allowed"}

    # 2A. Filter Broadcast & Meta Ads Privacy LID Resolution
    remote_jid = str(key_obj.get("remoteJid") or payload.get("sender") or "").strip()
    alt_jid = str(key_obj.get("remoteJidAlt") or data.get("remoteJidAlt") or payload.get("remoteJidAlt") or "").strip()
    if "@lid" in remote_jid and alt_jid and ("@s.whatsapp.net" in alt_jid or "@c.us" in alt_jid):
        logger.info(f"[EVOLUTION WEBHOOK] Meta Ads LID detected ({remote_jid}). Prioritizing remoteJidAlt: '{alt_jid}'")
        remote_jid = alt_jid

    if not remote_jid or remote_jid == "status@broadcast" or remote_jid.endswith("@broadcast"):
        logger.info(f"[EVOLUTION WEBHOOK] Ignored broadcast JID: '{remote_jid}'")
        return {"status": "ignored_broadcast"}

    is_group = remote_jid.endswith("@g.us")
    participant_jid = str(key_obj.get("participant") or data.get("participant") or payload.get("participant") or "").strip()
    participant_alt = str(key_obj.get("participantAlt") or data.get("participantAlt") or payload.get("participantAlt") or "").strip()
    if "@lid" in participant_jid and participant_alt and ("@s.whatsapp.net" in participant_alt or "@c.us" in participant_alt):
        participant_jid = participant_alt
    reply_to_message_id = str(key_obj.get("id") or "").strip()

    # 3. Unpack ephemeral / viewOnce wrappers jika ada
    unwrapped_msg = message_obj
    if "ephemeralMessage" in unwrapped_msg:
        unwrapped_msg = unwrapped_msg.get("ephemeralMessage", {}).get("message", {})
    elif "viewOnceMessage" in unwrapped_msg:
        unwrapped_msg = unwrapped_msg.get("viewOnceMessage", {}).get("message", {})
    elif "viewOnceMessageV2" in unwrapped_msg:
        unwrapped_msg = unwrapped_msg.get("viewOnceMessageV2", {}).get("message", {})

    image_obj = unwrapped_msg.get("imageMessage", {})
    message_type = str(data.get("messageType") or payload.get("messageType") or "").lower()
    if not image_obj and message_type in ("imagemessage", "image"):
        image_obj = unwrapped_msg

    is_image_message = bool(image_obj)
    media_url: Optional[str] = None
    image_base64: Optional[str] = None
    image_mime_type: str = "image/jpeg"

    # Ekstraksi teks berjenjang
    caption_text = (image_obj.get("caption") if isinstance(image_obj, dict) else None) or ""
    caption_text = caption_text.strip()
    incoming_text = (
        unwrapped_msg.get("conversation")
        or unwrapped_msg.get("extendedTextMessage", {}).get("text")
        or caption_text
        or unwrapped_msg.get("videoMessage", {}).get("caption")
        or unwrapped_msg.get("buttonsResponseMessage", {}).get("selectedButtonId")
        or unwrapped_msg.get("templateButtonReplyMessage", {}).get("selectedId")
        or unwrapped_msg.get("listResponseMessage", {}).get("singleSelectReply", {}).get("selectedRowId")
        or ""
    ).strip()

    if not incoming_text and is_image_message:
        incoming_text = caption_text or "Tolong analisa gambar ini sesuai konteks toko."

    # 2B. Admin Command Override (fromMe == True)
    # Kunci isolasi granular berbasis pasangan: (tenant_slug, phone_number).
    is_from_me = (
        key_obj.get("fromMe") is True
        or payload.get("fromMe") is True
        or (isinstance(data, dict) and data.get("fromMe") is True)
    )

    # =========================================================================
    # 7-LAYER INGRESS WEBHOOK PROTECTION & CIRCUIT BREAKER (§4.2, §8.4, §9.8)
    # =========================================================================
    raw_sender = (remote_jid or "").replace("@s.whatsapp.net", "").replace("@c.us", "").split("@")[0]
    extracted_sender_phone = normalize_phone_number(raw_sender) or raw_sender
    from app.services.ingress_pipeline import ingress_pipeline
    ingress_decision = await ingress_pipeline.evaluate_ingress(
        tenant_slug=resolved_tenant,
        sender_phone=extracted_sender_phone,
        incoming_text=incoming_text,
        wa_message_id=reply_to_message_id,
        from_me=is_from_me,
        is_waba=False,
        is_transactional=False,
        raw_payload=payload,
    )
    if not ingress_decision.allowed:
        logger.info(f"[7_LAYER_INGRESS_DROP] Action={ingress_decision.action} | Reason={ingress_decision.reason}")
        if is_from_me and extracted_sender_phone and incoming_text and not is_group:
            asyncio.create_task(log_to_supabase_messages(
                sender="admin",
                text=incoming_text,
                tenant_id=resolved_tenant,
                channel="whatsapp",
                user_phone=extracted_sender_phone,
                user_name="Admin",
            ))
        return {
            "status": "success" if ("PAUSE" in ingress_decision.action or "RESUME" in ingress_decision.action) else "ignored",
            "action": ingress_decision.action,
            "reason": ingress_decision.reason,
            "is_paused": ingress_decision.is_paused,
            "llm_calls": ingress_decision.llm_calls,
            "outbound_calls": ingress_decision.outbound_calls,
        }
    if is_from_me:
        raw_cust = (remote_jid or "").replace("@s.whatsapp.net", "").replace("@c.us", "").split("@")[0]
        cust_phone = normalize_phone_number(raw_cust) or re.sub(r"\D", "", raw_cust)
        clean_cmd = incoming_text.strip().lower()

        if not is_group and cust_phone and clean_cmd in ("pause", "#pause"):
            logger.info(f"[ADMIN_COMMAND_OVERRIDE] PAUSE for '{cust_phone}' on tenant '{resolved_tenant}'")
            await check_and_handle_session_handover_and_toggle(
                tenant_slug=resolved_tenant,
                sender_phone=cust_phone,
                incoming_text="pause",
                sender_name="Admin",
            )
            asyncio.create_task(log_to_supabase_messages(
                sender="admin",
                text=incoming_text,
                tenant_id=resolved_tenant,
                channel="whatsapp",
                user_phone=cust_phone,
                user_name="Admin",
            ))
            return {
                "status": "success",
                "action": "admin_command_pause",
                "is_paused": True,
                "paused_by": "admin_command",
                "sender_phone": cust_phone,
                "tenant_slug": resolved_tenant,
                "message": "Session paused by admin command (silent)",
            }
        elif not is_group and cust_phone and clean_cmd in ("resume", "#resume"):
            logger.info(f"[ADMIN_COMMAND_OVERRIDE] RESUME for '{cust_phone}' on tenant '{resolved_tenant}'")
            await check_and_handle_session_handover_and_toggle(
                tenant_slug=resolved_tenant,
                sender_phone=cust_phone,
                incoming_text="resume",
                sender_name="Admin",
            )
            asyncio.create_task(log_to_supabase_messages(
                sender="admin",
                text=incoming_text,
                tenant_id=resolved_tenant,
                channel="whatsapp",
                user_phone=cust_phone,
                user_name="Admin",
            ))
            return {
                "status": "success",
                "action": "admin_command_resume",
                "is_paused": False,
                "paused_by": "admin_command",
                "sender_phone": cust_phone,
                "tenant_slug": resolved_tenant,
                "message": "Session resumed by admin command (silent)",
            }
        else:
            # Pesan admin biasa lainnya -> BYPASS / NO ACTION (Return 200 OK)
            if cust_phone and incoming_text and not is_group:
                asyncio.create_task(log_to_supabase_messages(
                    sender="admin",
                    text=incoming_text,
                    tenant_id=resolved_tenant,
                    channel="whatsapp",
                    user_phone=cust_phone,
                    user_name="Admin",
                ))
            logger.info(f"[EVOLUTION WEBHOOK] Admin message (fromMe=True) bypassed without bot action for '{cust_phone}'")
            return {"status": "dropped", "reason": "admin_bypass"}

    # Ekstraksi Nomor Pengirim Sementara untuk ID Media
    raw_media_sender = (participant_jid if is_group else remote_jid).replace("@s.whatsapp.net", "").replace("@c.us", "").split("@")[0]
    media_sender_phone = normalize_phone_number(raw_media_sender) or re.sub(r"\D", "", raw_media_sender) or "unknown"

    if is_image_message:
        message_id = key_obj.get("id", f"img_{media_sender_phone}")
        if isinstance(image_obj, dict) and image_obj.get("mimetype"):
            image_mime_type = image_obj.get("mimetype")

        # Cek apakah base64 sudah dikirim langsung dalam webhook payload
        raw_b64: Optional[str] = (
            data.get("base64")
            or data.get("mediaBase64")
            or (data.get("media") if isinstance(data.get("media"), str) else None)
            or (data.get("media", {}) if isinstance(data.get("media"), dict) else {}).get("base64")
            or image_obj.get("base64")
            or unwrapped_msg.get("base64")
        )

        # Jika base64 belum ada di webhook payload, unduh dari Evolution API getBase64FromMediaMessage
        if not raw_b64 and instance_name:
            logger.info(f"[EVOLUTION WEBHOOK] Calling getBase64FromMediaMessage for instance '{instance_name}', message_id '{message_id}'...")
            try:
                fetched_b64 = await get_base64_from_media_message(
                    instance_name=instance_name,
                    message_payload={"key": key_obj, "message": unwrapped_msg},
                )
                if fetched_b64:
                    raw_b64 = fetched_b64
                    logger.info(f"[EVOLUTION WEBHOOK] Successfully fetched base64 media from Evolution API for {message_id}")
            except Exception as _fetch_err:
                logger.warning(f"[EVOLUTION WEBHOOK] getBase64FromMediaMessage error: {_fetch_err}")

        # Fallback terakhir ke thumbnail jika tidak ada full media
        if not raw_b64:
            raw_b64 = image_obj.get("jpegThumbnail")

        if raw_b64:
            # Format data:image/jpeg;base64,...
            if isinstance(raw_b64, str):
                if not raw_b64.startswith("data:"):
                    image_base64 = f"data:{image_mime_type};base64,{raw_b64}"
                else:
                    image_base64 = raw_b64
                    if ";" in raw_b64 and ":" in raw_b64:
                        try:
                            image_mime_type = raw_b64.split(";")[0].split(":")[1]
                        except Exception:
                            pass

            try:
                clean_raw_b64 = raw_b64.split(",", 1)[1] if "," in raw_b64 else raw_b64
                media_bytes = base64.b64decode(clean_raw_b64)
                if "png" in image_mime_type:
                    ext = ".png"
                elif "webp" in image_mime_type:
                    ext = ".webp"
                else:
                    ext = ".jpg"

                media_url = upload_media_to_r2(
                    file_bytes=media_bytes,
                    file_name=f"{message_id}{ext}",
                    content_type=image_mime_type,
                )
                logger.info(f"[EVOLUTION WEBHOOK] Image uploaded to R2: {media_url}")
            except Exception as media_err:
                logger.warning(f"[EVOLUTION WEBHOOK] Gagal upload image ke R2: {media_err}")

    if not incoming_text:
        return {"status": "ignored_empty_text"}

    context_info = (
        unwrapped_msg.get("extendedTextMessage", {}).get("contextInfo", {})
        or unwrapped_msg.get("contextInfo", {})
        or (image_obj.get("contextInfo", {}) if isinstance(image_obj, dict) else {})
        or {}
    )

    # =========================================================================
    # GROUP COMMUNITY BOT GUARD (@boontrack)
    # =========================================================================
    bot_phone = str(connection.get("phone_number") or "").strip()
    if is_group:
        # P0 GROUP MENTION GUARD:
        # Hanya Nomor Official (+6281215567168 / instance 'boontrack-shop' / internal node 'boon')
        # yang diizinkan merespons mention @boon di dalam grup.
        # Akun merchant non-official DILARANG KERAS merespons grup dan HANYA boleh aktif di Personal Chat (DM 1-on-1).
        bot_phone_digits = re.sub(r"\D", "", bot_phone)
        is_official_support = (
            bot_phone_digits in ("6281215567168", "081215567168", "81215567168")
            or instance_name.lower() in (
                "boontrack-shop", "boontrack_shop", "boontrack-app-shop", "boontrack_app_shop",
                "app_shop_v1", "app-shop-v1", "app_shop", "app-shop", "boon"
            )
            or resolved_tenant == "boon"
            or conn_slug == "boon"
            or conn_tenant_id == "52967979-4760-4cea-b686-cdbdb389c0e1"
            or bool(_APP_SHOP_V1_ALIASES.intersection(valid_conn_identifiers))
        )

        if not is_official_support:
            logger.info(
                f"[GROUP MENTION GUARD DROP] Non-official merchant instance '{instance_name}' / "
                f"tenant '{resolved_tenant}' (phone: '{bot_phone}') received group message in '{remote_jid}'. "
                f"Merchant accounts are strictly limited to 1-on-1 personal DM chats (@s.whatsapp.net). Dropping immediately."
            )
            return {
                "status": "dropped",
                "reason": "merchant_group_blocked",
                "group_jid": remote_jid,
                "instance": instance_name,
            }

        # a. Bot-Self Ignore: Drop jika participant adalah bot sendiri
        if participant_jid and bot_phone and bot_phone in participant_jid:
            logger.info(f"[GROUP GUARD] Dropped: participant is bot self ({participant_jid})")
            return {"status": "dropped", "reason": "bot_self_participant"}

        # b. Mention & Quoted Reply Guard:
        # HANYA nomor official +6281215567168 yang diizinkan memproses mention @boon di dalam grup.
        # Hanya respon jika pesan memuat metadata mention @boon / @boontrack / @support / nomor bot ATAU
        # me-reply pesan dari bot. Abaikan obrolan umum grup lainnya.
        text_lower_grp = incoming_text.lower()
        bot_phone_clean = re.sub(r"\D", "", str(connection.get("phone_number") or bot_phone or "")).lstrip("0")
        has_mention = bool(
            re.search(r"@boon\b", text_lower_grp)
            or re.search(r"@boontrack\b", text_lower_grp)
            or re.search(r"@boontrackbot\b", text_lower_grp)
            or re.search(r"@support\b", text_lower_grp)
            or re.search(r"@081215567168\b", text_lower_grp)
            or re.search(r"@6281215567168\b", text_lower_grp)
            or ("boontrack" in text_lower_grp and "@" in text_lower_grp)
            or (bot_phone_clean and bot_phone_clean in text_lower_grp)
            or text_lower_grp in ("/id", "!id", "@boon id")
            or text_lower_grp.startswith("@boon id")
            or text_lower_grp.startswith("/id")
            or text_lower_grp.startswith("!id")
        )
        mentioned_jids = [str(j).lower() for j in (context_info.get("mentionedJid") or [])]
        if (
            any("boontrack" in j for j in mentioned_jids)
            or any("boon" in j for j in mentioned_jids)
            or (bot_phone and any(bot_phone in j for j in mentioned_jids))
            or (bot_phone_clean and any(bot_phone_clean in j for j in mentioned_jids))
        ):
            has_mention = True

        quoted_msg = context_info.get("quotedMessage")
        quoted_participant = str(context_info.get("participant") or "").strip().lower()
        quoted_from_me = context_info.get("fromMe") is True
        is_quoted_reply_to_bot = bool(
            quoted_msg and (
                quoted_from_me
                or "boontrack" in quoted_participant
                or (bot_phone and bot_phone in quoted_participant)
                or (instance_name and instance_name.lower() in quoted_participant)
            )
        )

        if not has_mention and not is_quoted_reply_to_bot:
            logger.info(f"[GROUP COMMUNITY BOT GUARD] Ignored general chatter in group '{remote_jid}' (no @boontrack mention or bot reply)")
            return {"status": "ignored_group_general_chatter", "group_jid": remote_jid}

        # d. Rate Limit: Batasi respons maksimal 5 per menit per grup JID
        from app.core.redis import check_and_increment_group_rate
        allowed, retry_after = check_and_increment_group_rate(remote_jid, max_requests=5, window_seconds=60)
        if not allowed:
            logger.warning(f"[GROUP COMMUNITY BOT GUARD] Rate limit exceeded for group {remote_jid} (max 5/min). Dropping message.")
            return {"status": "rate_limited", "group_jid": remote_jid, "retry_after": retry_after}

        # c. Scope Isolation
        conversation_scope = "GROUP"
        group_jid = remote_jid
        raw_sender = participant_jid.replace("@s.whatsapp.net", "").replace("@c.us", "").split("@")[0]
        sender_phone = normalize_phone_number(raw_sender) or re.sub(r"\D", "", raw_sender) or "group_member"
    else:
        conversation_scope = "DIRECT"
        group_jid = None
        participant_jid = None
        raw_sender = remote_jid.replace("@s.whatsapp.net", "").replace("@c.us", "").split("@")[0]
        sender_phone = normalize_phone_number(raw_sender) or re.sub(r"\D", "", raw_sender)
        if not sender_phone:
            logger.warning(f"[EVOLUTION WEBHOOK] Could not extract valid sender phone from JID: {remote_jid}")
            return {"status": "ignored_invalid_phone"}

    # =========================================================================
    # CLICK-TO-WHATSAPP (CTWA) LEAD CAPTURE
    # Tangkap parameter ctwa_clid dari inbound pertama, simpan di tabel/metadata
    # leads sesi terpisah dari order_id dan session_id.
    # =========================================================================
    ctwa_clid = None
    referral_obj = (
        data.get("referral")
        or payload.get("referral")
        or unwrapped_msg.get("referral")
        or context_info.get("externalAdReply", {})
    )
    if isinstance(referral_obj, dict):
        ctwa_clid = referral_obj.get("ctwa_clid") or referral_obj.get("ctwaClid")
        if not ctwa_clid and "sourceUrl" in referral_obj:
            m_url = re.search(r"ctwa_clid=([^&]+)", str(referral_obj["sourceUrl"]))
            if m_url:
                ctwa_clid = m_url.group(1).strip()

    if not ctwa_clid and incoming_text:
        m_txt = re.search(r"ctwa_clid[=:]\s*([a-zA-Z0-9_\-]+)", incoming_text)
        if m_txt:
            ctwa_clid = m_txt.group(1).strip()

    if ctwa_clid:
        logger.info(f"[CTWA CAPTURED] Captured ctwa_clid='{ctwa_clid}' from {sender_phone} on tenant '{resolved_tenant}'")
        try:
            from app.services.session_store import update_user_session_context
            update_user_session_context(sender_phone, {"ctwa_clid": ctwa_clid})
        except Exception as _e_sess:
            logger.debug(f"[CTWA SESSION STORE WARN] {_e_sess}")

        try:
            sb = get_supabase()
            if sb:
                sb.table("leads").insert({
                    "tenant_slug": resolved_tenant,
                    "customer_phone": sender_phone,
                    "source": "ctwa_ad",
                    "status": "QUALIFIED",
                    "metadata": {"ctwa_clid": ctwa_clid, "captured_at": datetime.now(timezone.utc).isoformat()}
                }).execute()
        except Exception as _e_lead:
            logger.debug(f"[CTWA LEADS DB WARN] {_e_lead}")

    # Bind tenant_id ke TenantRuntimeContext
    from app.services.tenant_context_resolver import tenant_context_resolver
    runtime_ctx = await tenant_context_resolver.resolve_context(resolved_tenant)
    if not runtime_ctx and conn_tenant_id and conn_tenant_id != resolved_tenant:
        runtime_ctx = await tenant_context_resolver.resolve_context(conn_tenant_id)
    if not runtime_ctx:
        logger.warning(f"[SECURITY_UNMAPPED_WHATSAPP_INSTANCE] Tenant '{resolved_tenant}' not found in tenants database. Dropping immediately.")
        return {"status": "ignored", "reason": "tenant_not_found"}

    canonical_slug = getattr(runtime_ctx, "slug", None) or getattr(runtime_ctx, "tenant_slug", None) or conn_slug or resolved_tenant
    if canonical_slug in _APP_SHOP_V1_ALIASES:
        canonical_slug = "boon"

    raw_push = str(data.get("pushName") or payload.get("pushName") or "").strip()
    if raw_push.lower() in ("hijau", "user", "guest", "admin", "customer", "pelanggan", "tester", "test") or re.match(r'^[\d\+\s\-]+$', raw_push):
        sender_name = "Kakak"
    elif raw_push:
        sender_name = raw_push
    else:
        sender_name = "Kakak"

    logger.info(f"[EVOLUTION WEBHOOK] Inbound message for tenant '{resolved_tenant}' ({conversation_scope}) from {sender_phone} ({sender_name}): '{incoming_text}'")

    # ------------------------------------------------------------------------
    # STORE ACTIVATION KEYWORD PARSER
    # ------------------------------------------------------------------------
    activation_match = re.search(r'AKTIVASI\s+BT-?([A-Za-z0-9]+)', incoming_text, re.IGNORECASE)
    if activation_match:
        token_suffix = activation_match.group(1).upper().strip()
        token = f"BT-{token_suffix}"
        logger.info(f"[EVOLUTION WEBHOOK] Store activation token '{token}' from {sender_phone} on instance '{instance_name}'")
        activation_res = await handle_store_activation_request(
            token=token,
            sender_phone=sender_phone,
            instance_name=instance_name,
            raw_text=incoming_text
        )
        return activation_res

    # Log pesan masuk ke Supabase & Telemetry (Session ID terisolasi untuk grup)
    session_id_scope = f"group:{group_jid}" if (conversation_scope == "GROUP" and group_jid) else sender_phone
    from app.services.telemetry_service import track_whatsapp_message
    track_whatsapp_message("INBOUND", tenant_id=canonical_slug, session_id=session_id_scope, classification="inbound_gateway")
    conn_id = str(connection.get("id") or "")
    meta_binding = {
        "channel_connection_id": conn_id if conn_id else None,
        "instance_name": instance_name,
        "channel_type": str(connection.get("channel_type") or "BAILEYS").upper(),
        "provider": str(connection.get("provider") or "EVOLUTION").upper(),
    }
    asyncio.create_task(log_to_supabase_messages(
        sender="user",
        text=incoming_text,
        tenant_id=canonical_slug,
        channel="whatsapp",
        user_phone=sender_phone,
        user_name=sender_name,
        media_url=media_url,
        metadata=meta_binding,
    ))

    # Kunci session di memory
    try:
        from app.services.whatsapp.credentials import set_user_session
        set_user_session(session_id_scope, canonical_slug)
    except Exception as _lock_err:
        logger.debug(f"[EVOLUTION WEBHOOK] session lock skipped: {_lock_err}")

    # Jalankan pemrosesan inbound AI (gunakan canonical_slug yang mengutamakan slug 'boon')
    # GROUP MENTION STRIP: untuk pesan grup, bersihkan token @mention dari teks sebelum
    # dikirim ke pipeline AI agar pencarian kata kunci dan LLM menerima pertanyaan bersih.
    message_body_for_processing = incoming_text
    if conversation_scope == "GROUP":
        message_body_for_processing = re.sub(r"@[\w.]+", "", incoming_text).strip() or incoming_text

    is_boon_instance = (
        canonical_slug == "boon"
        or resolved_tenant == "boon"
        or (instance_name and ("boontrack-app-shop" in instance_name.lower() or "boontrack-shop" in instance_name.lower()))
        or (bot_phone and re.sub(r"\D", "", bot_phone) in ("6281215567168", "081215567168", "81215567168"))
        or conversation_scope == "GROUP"
    )

    # Auto-Mute Handover & Toggle Command (Instance 081215567168 & Tenant)
    evo_toggle_res = await check_and_handle_session_handover_and_toggle(
        tenant_slug=canonical_slug,
        sender_phone=sender_phone,
        incoming_text=incoming_text,
        sender_name=sender_name,
        conversation_scope=conversation_scope,
    )
    if evo_toggle_res and evo_toggle_res.get("handled"):
        action = evo_toggle_res.get("action")
        reply_text = evo_toggle_res.get("reply_text")

        # 2C. Buyer Escalation Intent: kirim transisi ramah & HALT AI
        if action == "HANDOVER_TO_HUMAN" and reply_text:
            send_url = f"{EVOLUTION_BASE_URL}/message/sendText/{instance_name}"
            headers = get_evolution_headers()
            send_payload = {
                "number": sender_phone,
                "text": reply_text,
                "textMessage": {"text": reply_text},
                "options": {"delay": 800, "presence": "composing", "linkPreview": False},
            }
            try:
                async with httpx.AsyncClient(timeout=15.0) as client:
                    res_send = await client.post(send_url, headers=headers, json=send_payload)
                    logger.info(f"[BUYER_ESCALATION] Dispatched transition text to {sender_phone}: {res_send.status_code}")
            except Exception as _e_trans:
                logger.error(f"[HANDOVER_TRANSITION_DISPATCH_ERR] {_e_trans}")

            # Simpan pesan transisi bot ke chat_logs / messages
            asyncio.create_task(log_to_supabase_messages(
                sender="bot",
                text=reply_text,
                tenant_id=canonical_slug,
                channel="whatsapp",
                user_phone=sender_phone,
                user_name=sender_name,
                metadata=meta_binding,
            ))

            return {
                "status": "success",
                "tenant_slug": canonical_slug,
                "bot_paused": True,
                "action": "buyer_escalation_handover",
                "reply_text": reply_text,
                "message": "Buyer escalation intent handled. Transition text dispatched and AI halted.",
            }

        # 2D. Active Pause Gate: jika sesi sedang paused / handover
        if evo_toggle_res.get("bot_paused"):
            if not is_group:
                # MANDATE: Chat personal (DM 1-on-1 / @s.whatsapp.net) wajib 100% dijawab oleh bot secara otomatis tanpa jeda manual!
                logger.info(f"[PERSONAL_DM_ALWAYS_ACTIVE] Personal DM from '{sender_phone}' is 100% auto-reply enabled. Proceeding.")
            else:
                return {
                    "status": "success",
                    "tenant_slug": canonical_slug,
                    "bot_paused": True,
                    "action": "DROP_PAUSED",
                    "message": "Sesi dalam status HANDOVER_TO_HUMAN / PAUSED. Balasan otomatis ditahan.",
                }

    if is_boon_instance:
        # =====================================================================
        # DUAL-ROLE ADAPTIVE RESOLVER (081215567168 / boontrack-app-shop)
        # 1. Group / Non-Tenant DM: Sales Representative & Onboarding Concierge
        #    (Dynamic channel_bindings demo & register links / Platform default)
        # 2. Registered Merchant DM: BoonPilot Toko (Business Co-Pilot)
        # =====================================================================
        from app.services.official_support_router import resolve_official_bot_dual_role
        dual_res = await resolve_official_bot_dual_role(
            incoming_text=message_body_for_processing or incoming_text,
            sender_phone=sender_phone,
            contact_name=sender_name,
            conversation_scope=conversation_scope,
            group_jid=group_jid,
            image_base64=image_base64,
            mime_type=image_mime_type,
        )
        reply_text = dual_res.get("reply_text")
        reply_media_to_send = dual_res.get("media_url")
        inbound_res = {
            "status": "success",
            "tenant_slug": dual_res.get("tenant_slug", canonical_slug),
            "conversation_scope": conversation_scope,
            "reply_text": reply_text,
            "media_url": reply_media_to_send,
            "role": dual_res.get("role"),
            "bot_strategy": dual_res.get("role"),
        }
    else:
        inbound_res = await process_inbound_message(InboundPayload(
            tenant_slug=canonical_slug,
            sender_phone=sender_phone,
            message_body=message_body_for_processing,
            sender_name=sender_name,
            conversation_scope=conversation_scope,
            group_jid=group_jid,
            participant_jid=participant_jid,
            reply_to_message_id=reply_to_message_id,
            ctwa_clid=ctwa_clid,
            image_base64=image_base64,
            mime_type=image_mime_type,
            media_url=media_url,
        ))
        reply_text = inbound_res.get("reply_text")
        reply_media_to_send = inbound_res.get("media_url")

    # =========================================================================
    # 3. OUTBOUND OWNERSHIP CHAIN GUARD (P0 SECURITY MANDATE)
    # Validasi rantai kepemilikan sebelum memanggil Evolution API outbound dispatch
    # =========================================================================
    valid_conn_tenants = {
        (connection.get("tenant_slug") or "").strip().lower(),
        (connection.get("tenant_id") or "").strip().lower(),
        resolved_tenant,
        canonical_slug,
    }
    if bool(_APP_SHOP_V1_ALIASES.intersection(valid_conn_identifiers)):
        valid_conn_tenants.update(_APP_SHOP_V1_ALIASES)
    valid_conn_tenants -= {""}

    if not connection or not valid_conn_tenants.intersection({resolved_tenant, canonical_slug}):
        logger.error(f"[SECURITY_OUTBOUND_VIOLATION] Connection tenant {valid_conn_identifiers} != command tenant '{resolved_tenant}'")
        return {"status": "dropped", "reason": "tenant_mismatch"}

    tenant_meta = runtime_ctx.metadata if runtime_ctx and runtime_ctx.metadata else {}
    bot_paused = bool(tenant_meta.get("bot_paused"))
    is_bot_active = bool(tenant_meta.get("is_bot_active", True))

    from app.services.rotary_routing_service import rotary_routing_service
    if (
        not is_group
        or sender_phone in ("6281215567168", "081215567168", "81215567168")
        or str(sender_phone).endswith("81215567168")
        or sender_phone in ("6282130580323", "082130580323", "82130580323", "6282113914613", "082113914613", "82113914613")
    ):
        bot_paused = False
    elif rotary_routing_service.is_bot_paused_for_phone(resolved_tenant, sender_phone):
        bot_paused = True

    if bot_paused or not is_bot_active:
        logger.info(f"[SECURITY_OUTBOUND_GUARD] Bot is paused/inactive for tenant '{resolved_tenant}' (bot_paused={bot_paused}, is_bot_active={is_bot_active}). Zero outbound dispatched.")
        return {"status": "dropped", "reason": "bot_disabled"}

    # Target pengiriman balasan: group JID jika pesan grup, sender_phone jika direct DM
    target_send_recipient = group_jid if (conversation_scope == "GROUP" and group_jid) else sender_phone
    target_send_instance = instance_name

    outbound_options: Dict[str, Any] = {"delay": 1200, "presence": "composing"}
    if is_boon_instance or conversation_scope == "GROUP":
        # Pastikan linkPreview dimatikan agar WhatsApp tidak menampilkan kartu tautan / banner
        outbound_options["linkPreview"] = False
        outbound_options["preview_url"] = False
        outbound_options["link_preview"] = False
        reply_media_to_send = None

    if conversation_scope == "GROUP" and reply_to_message_id:
        outbound_options["quoted"] = {
            "key": {
                "id": reply_to_message_id,
                "remoteJid": group_jid,
                "participant": participant_jid,
            }
        }

    # Kirim balasan via Evolution API (sendMedia jika ada gambar, sendText jika teks)
    if reply_media_to_send:
        track_whatsapp_message("OUTBOUND_MEDIA", tenant_id=resolved_tenant, session_id=session_id_scope, classification="outbound_gateway")
        send_media_url = f"{EVOLUTION_BASE_URL}/message/sendMedia/{target_send_instance}"
        headers = get_evolution_headers()
        is_png = "quickchart.io" in reply_media_to_send.lower() or ".png" in reply_media_to_send.lower() or "qrserver" in reply_media_to_send.lower()
        media_ext = ".png" if is_png else (".webp" if ".webp" in reply_media_to_send.lower() else ".jpg")
        media_mime = "image/png" if is_png else ("image/webp" if media_ext == ".webp" else "image/jpeg")
        send_media_payload = {
            "number": target_send_recipient,
            "mediatype": "image",
            "mimetype": media_mime,
            "caption": reply_text or "",
            "media": reply_media_to_send,
            "fileName": f"qris_dinamis{media_ext}",
            "options": outbound_options
        }
        try:
            async with httpx.AsyncClient(timeout=7.0) as client:
                res = await client.post(send_media_url, headers=headers, json=send_media_payload)
                logger.info(f"[EVOLUTION SEND MEDIA STATUS] Dispatched to {target_send_recipient} via {target_send_instance}: {res.status_code}")
                if res.status_code not in (200, 201):
                    logger.warning(f"[EVOLUTION SEND MEDIA WARNING] Fallback to sendText: {res.text[:200]}")
                    fallback_send_payload = {
                        "number": target_send_recipient,
                        "text": reply_text,
                        "textMessage": {"text": reply_text},
                        "options": outbound_options,
                    }
                    if is_boon_instance or conversation_scope == "GROUP":
                        fallback_send_payload["linkPreview"] = False
                        fallback_send_payload["preview_url"] = False
                        fallback_send_payload["link_preview"] = False
                    await client.post(f"{EVOLUTION_BASE_URL}/message/sendText/{target_send_instance}", headers=headers, json=fallback_send_payload)
        except Exception as media_err:
            logger.error(f"[EVOLUTION SEND MEDIA ERROR] {media_err}")

        # Log balasan bot (QRIS image) ke Supabase untuk Inbox Console
        asyncio.create_task(log_to_supabase_messages(
            sender="bot",
            text=reply_text or "[QRIS Dinamis Dikirim]",
            tenant_id=resolved_tenant,
            channel="whatsapp",
            user_phone=sender_phone,
            user_name=sender_name,
            media_url=reply_media_to_send,
        ))
    elif reply_text:
        track_whatsapp_message("OUTBOUND", tenant_id=resolved_tenant, session_id=session_id_scope, classification="outbound_gateway")
        # Atomic Quota Decrement (24h unique sender window §4.2)
        if not is_boon_instance and conversation_scope != "GROUP":
            try:
                from app.services.quota_service import quota_service
                asyncio.create_task(quota_service.decrement_session_quota_if_eligible(
                    tenant_slug=resolved_tenant,
                    sender_phone=sender_phone,
                ))
            except Exception as _q_err:
                logger.debug(f"[QUOTA_DECREMENT_TASK_WARN] {_q_err}")
        send_url = f"{EVOLUTION_BASE_URL}/message/sendText/{target_send_instance}"
        headers = get_evolution_headers()
        send_payload: Dict[str, Any] = {
            "number": target_send_recipient,
            "text": reply_text,
            "textMessage": {"text": reply_text},
            "options": outbound_options,
        }
        if is_boon_instance or conversation_scope == "GROUP":
            send_payload["linkPreview"] = False
            send_payload["preview_url"] = False
            send_payload["link_preview"] = False
        try:
            async with httpx.AsyncClient(timeout=7.0) as client:
                res = await client.post(send_url, headers=headers, json=send_payload)
                logger.info(f"[EVOLUTION SEND STATUS] Dispatched to {target_send_recipient} via {target_send_instance}: {res.status_code}")
                if res.status_code not in (200, 201):
                    logger.warning(f"[EVOLUTION SEND WARNING] Response body: {res.text[:200]}")

                # Register to Outbound Message Registry (§4.2, §8.4)
                outbound_msg_id = None
                try:
                    res_data = res.json()
                    outbound_msg_id = (res_data.get("key") or {}).get("id") or res_data.get("id")
                except Exception:
                    pass
                if not outbound_msg_id:
                    outbound_msg_id = f"out_{int(datetime.now(timezone.utc).timestamp()*1000)}"

                from app.services.outbound_registry import outbound_registry
                outbound_registry.register_outbound(
                    wa_message_id=outbound_msg_id,
                    tenant_id=resolved_tenant,
                    recipient_jid=target_send_recipient,
                    content=reply_text or "",
                    message_type="text",
                    source="bot",
                )
        except Exception as send_err:
            logger.error(f"[EVOLUTION SEND ERROR] {send_err}")

        # Log balasan bot (teks) ke Supabase untuk Inbox Console
        asyncio.create_task(log_to_supabase_messages(
            sender="bot",
            text=reply_text,
            tenant_id=resolved_tenant,
            channel="whatsapp",
            user_phone=sender_phone,
            user_name=sender_name,
            metadata=meta_binding,
        ))

    return {
        "status": "success",
        "tenant": resolved_tenant,
        "conversation_scope": conversation_scope,
        "reply": reply_text,
        "reply_text": reply_text,
        "media_url": media_url,
        "image_received": bool(image_base64),
    }


# --- FASTAPI WEBHOOK ENDPOINTS ---
@router.post("/webhook/evolution/{tenant_slug}", summary="Evolution API Webhook per Tenant")
@router.post("/webhook/evolution/{tenant_slug}/messages-upsert", summary="Evolution API Webhook byEvent")
@router.post("/webhook/evolution", summary="Evolution API Webhook Default")
@router.post("/evolution/webhook", summary="Evolution API Webhook Alias")
@tenant_reconnect_router.post("/whatsapp/webhook/evolution/{tenant_slug}", summary="Evolution API Webhook Alias Direct")
@tenant_reconnect_router.post("/whatsapp/webhook/evolution/{tenant_slug}/messages-upsert", summary="Evolution API Webhook Alias Direct byEvent")
@tenant_reconnect_router.post("/whatsapp/webhook/evolution", summary="Evolution API Webhook Alias Direct Default")
@tenant_reconnect_router.post("/webhook/evolution/{tenant_slug}", summary="Evolution API Webhook Direct per Tenant")
@tenant_reconnect_router.post("/webhook/evolution", summary="Evolution API Webhook Direct Default")
async def handle_evolution_webhook(request: Request, tenant_slug: Optional[str] = None):
    # B07: Parallel Core Evolution webhook consumer is RETIRED (Inbox is Single Canonical Ingress).
    # Keep fail-closed secret verification first (401/403), then return 410 Gone without processing.
    auth_ok, http_status, code, msg = verify_evolution_webhook_secret(request.headers)
    if not auth_ok:
        return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})
    return JSONResponse(
        status_code=status.HTTP_410_GONE,
        content={
            "success": False,
            "status": "retired",
            "code": "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL",
            "canonical_ingress": "/api/v1/whatsapp/webhook/evolution/{instance}",
            "error": "Core Evolution webhook consumer is retired (B07). Configure Evolution API to target BoonTrack Inbox canonical ingress.",
        },
        headers={
            "Deprecation": "true",
            "X-Boontrack-Canonical-Ingress": "/api/v1/whatsapp/webhook/evolution/{instance}",
        },
    )


# --- INTERACTIVE LIST & BUTTON MENU HELPERS (Evolution API v2) ---
class SendInteractiveListPayload(BaseModel):
    instance_name: str
    to_number: str
    title: str
    description: str
    button_text: str
    sections: List[Dict[str, Any]]

class SendInteractiveButtonsPayload(BaseModel):
    instance_name: str
    to_number: str
    title: str
    description: str
    buttons: List[Dict[str, Any]]
    footer: Optional[str] = "BoonTrack App Shop V1"

class SendAppShopCatalogPayload(BaseModel):
    instance_name: str = "boontrack-app-shop"
    to_number: str

@router.post("/interactive/list", summary="Send Evolution API Interactive List")
async def send_interactive_list_endpoint(payload: SendInteractiveListPayload):
    from app.services.whatsapp.evolution import send_evolution_list
    res = await send_evolution_list(
        instance_name=payload.instance_name,
        to_number=payload.to_number,
        title=payload.title,
        description=payload.description,
        button_text=payload.button_text,
        sections=payload.sections,
    )
    return res

@router.post("/interactive/buttons", summary="Send Evolution API Interactive Buttons")
async def send_interactive_buttons_endpoint(payload: SendInteractiveButtonsPayload):
    from app.services.whatsapp.evolution import send_evolution_buttons
    res = await send_evolution_buttons(
        instance_name=payload.instance_name,
        to_number=payload.to_number,
        title=payload.title,
        description=payload.description,
        buttons=payload.buttons,
        footer=payload.footer or "BoonTrack App Shop V1",
    )
    return res

@router.post("/app-shop/catalog", summary="Send App Shop V1 Internal Package Catalog")
async def send_app_shop_catalog_endpoint(payload: SendAppShopCatalogPayload):
    from app.services.whatsapp.evolution import send_evolution_app_shop_catalog
    res = await send_evolution_app_shop_catalog(
        instance_name=payload.instance_name,
        to_number=payload.to_number,
    )
    return res



# --- AIOHTTP WEBHOOK & INBOUND HANDLERS (Railway Active Runner) ---
async def aiohttp_evolution_webhook_handler(request):
    # B07: Parallel Core Evolution webhook consumer is RETIRED (Inbox is Single Canonical Ingress).
    from aiohttp import web
    auth_ok, http_status, code, msg = verify_evolution_webhook_secret(request.headers)
    if not auth_ok:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    return web.json_response(
        {
            "success": False,
            "status": "retired",
            "code": "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL",
            "canonical_ingress": "/api/v1/whatsapp/webhook/evolution/{instance}",
            "error": "Core Evolution webhook consumer is retired (B07). Configure Evolution API to target BoonTrack Inbox canonical ingress.",
        },
        status=410,
        headers={
            "Deprecation": "true",
            "X-Boontrack-Canonical-Ingress": "/api/v1/whatsapp/webhook/evolution/{instance}",
        },
    )


# ---------------------------------------------------------------------------
# ALIAS: handle_evolution_inbound_webhook
# Dibutuhkan oleh whatsapp_central.py untuk menangani payload Evolution API
# yang masuk melalui jalur /webhook/whatsapp (shared Meta endpoint).
# Tenant slug dalam kasus ini diambil dari payload['instance'].
# ---------------------------------------------------------------------------
handle_evolution_inbound_webhook = aiohttp_evolution_webhook_handler


async def aiohttp_inbound_process_handler(request):
    """aiohttp handler untuk pemrosesan pesan inbound langsung."""
    try:
        from aiohttp import web
        body = await request.json()
        payload = InboundPayload(**body)
        res = await process_inbound_message(payload)
        return web.json_response(res)
    except Exception as e:
        from aiohttp import web
        return web.json_response({"status": "error", "message": str(e)}, status=400)


async def perform_sync_gateway_webhook(public_base_url: Optional[str] = None) -> Dict[str, Any]:
    from app.services.whatsapp.evolution_security import resolve_canonical_evolution_webhook_config

    target_instance = "boontrack-gateway"
    wh_ok, wh_code, wh_err, wh_cfg = resolve_canonical_evolution_webhook_config(target_instance)
    if not wh_ok or not wh_cfg:
        return {
            "success": False,
            "status_code": 503,
            "code": wh_code,
            "error": wh_err,
        }
    webhook_url = wh_cfg["url"]
    headers = get_evolution_headers()

    payload = {"webhook": wh_cfg}

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(f"{EVOLUTION_BASE_URL}/webhook/set/{target_instance}", headers=headers, json=payload)
            success = resp.status_code in (200, 201)
            details = resp.json() if success else resp.text

            # Update whatsapp_connections in Supabase
            try:
                sb = get_supabase()
                if sb:
                    sb.table("whatsapp_connections").upsert({
                        "instance_name": target_instance,
                        "tenant_id": "boontrack-holding",
                        "tenant_slug": target_instance,
                        "provider": "EVOLUTION",
                        "channel_type": "BAILEYS",
                        "status": "open",
                        "is_connected": True,
                        "gateway_node_url": webhook_url,
                        "metadata": {
                            "mode": "SHARED",
                            "purpose": "SHARED_GATEWAY",
                            "webhook_url": webhook_url,
                            "events": ["MESSAGES_UPSERT"]
                        }
                    }, on_conflict="instance_name").execute()
            except Exception as db_err:
                logger.warning(f"[perform_sync_gateway_webhook] Error saving to DB: {db_err}")

            return {
                "success": success,
                "status_code": resp.status_code,
                "instance": target_instance,
                "webhook_url": webhook_url,
                "details": details
            }
    except Exception as e:
        logger.error(f"[perform_sync_gateway_webhook] Exception: {e}")
        return {
            "success": False,
            "error": str(e)
        }


@router.post("/sync-gateway-webhook", summary="Sync Evolution Webhook for boontrack-gateway")
async def sync_gateway_webhook_fastapi(request: Request):
    raw_body = await request.body()
    ok, http_status, code, msg, _ = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier="boontrack-gateway",
        body_bytes=raw_body,
    )
    if not ok:
        # Check direct internal secret without requiring gateway tenant row
        import hmac as _hmac, hashlib as _hashlib
        presented = (request.headers.get("x-internal-secret") or "").strip()
        expected = (os.getenv("INTERNAL_API_SECRET") or os.getenv("ADMIN_INTERNAL_SECRET") or "").strip()
        if not (
            expected
            and len(expected) >= 16
            and presented
            and _hmac.compare_digest(
                _hashlib.sha256(presented.encode("utf-8")).digest(),
                _hashlib.sha256(expected.encode("utf-8")).digest(),
            )
        ):
            return JSONResponse(status_code=http_status, content={"success": False, "code": code, "error": msg})
    base_url = str(request.base_url).rstrip("/")
    res = await perform_sync_gateway_webhook(base_url)
    return res


async def aiohttp_sync_gateway_webhook_handler(request):
    from aiohttp import web
    import hmac as _hmac, hashlib as _hashlib
    presented = (request.headers.get("x-internal-secret") or "").strip()
    expected = (os.getenv("INTERNAL_API_SECRET") or os.getenv("ADMIN_INTERNAL_SECRET") or "").strip()
    if not (
        expected
        and len(expected) >= 16
        and presented
        and _hmac.compare_digest(
            _hashlib.sha256(presented.encode("utf-8")).digest(),
            _hashlib.sha256(expected.encode("utf-8")).digest(),
        )
    ):
        return web.json_response({"success": False, "code": "UNAUTHORIZED", "error": "Unauthorized"}, status=401)
    base_url = str(request.url.origin())
    res = await perform_sync_gateway_webhook(base_url)
    return web.json_response(res)