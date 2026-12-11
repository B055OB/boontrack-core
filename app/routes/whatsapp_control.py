import os
import logging
from typing import Optional, Dict, Any
from aiohttp import web
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel
from app.services.whatsapp_service import get_or_create_evolution_session
from app.services.whatsapp.evolution import get_evolution_session_status_readonly
from app.services.whatsapp.evolution_security import (
    is_whatsapp_non_waba_enabled,
    verify_internal_or_hmac_caller,
)

logger = logging.getLogger(__name__)

# Unified router under /api/v1/whatsapp/config
router = APIRouter(prefix="/api/v1/whatsapp/config", tags=["WhatsApp Infrastructure Control"])

# =====================================================================
# Pydantic Schemas
# =====================================================================
class GatewayCapabilities(BaseModel):
    qr_pairing: bool = True
    pairing_code: bool = True
    multi_agent: bool = True

class GatewayStatusResponse(BaseModel):
    success: bool
    plan_tier: str = "Pro Scale"
    gateway_type: str = "QR_SESSION"
    status: str = "CONNECTED"
    phone_number: Optional[str] = None
    last_heartbeat: Optional[str] = None
    pending_messages: int = 0
    disconnect_reason: Optional[str] = None
    qr_raw: Optional[str] = None
    qr_image: Optional[str] = None
    capabilities: GatewayCapabilities = GatewayCapabilities()

# Context Auth Helper (Fail-Closed: NO hardcoded tenant fallback)
async def get_authenticated_tenant_context(request: Request) -> dict:
    target_tenant = (
        request.query_params.get("tenant")
        or request.query_params.get("tenant_slug")
        or request.query_params.get("tenant_id")
        or ""
    ).strip().lower()
    body_bytes = await request.body()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=target_tenant or None,
        body_bytes=body_bytes,
    )
    if not ok or not tenant_record:
        raise HTTPException(status_code=http_status, detail={"code": code, "error": msg})
    if not is_whatsapp_non_waba_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "success": False,
                "code": "FEATURE_COMING_SOON",
                "status": "COMING_SOON",
                "error": "Fitur WhatsApp Connect (Non-WABA QR) masih berstatus Coming Soon.",
            },
        )
    return {
        "tenant_id": str(tenant_record["id"]),
        "tenant_slug": str(tenant_record.get("slug") or ""),
        "plan_tier": str(tenant_record.get("tier") or "PRO_SCALE"),
    }

# =====================================================================
# FastAPI Endpoints
# =====================================================================
_MUTATING_GET_ACTIONS = {"reload", "logout", "disconnect", "connect", "create", "reconnect", "reset", "delete"}


def _has_mutating_query_params(query_params: Any) -> bool:
    action = str(query_params.get("action") or "").strip().lower()
    if action in _MUTATING_GET_ACTIONS:
        return True
    for flag_key in ("force", "force_refresh", "reload"):
        if str(query_params.get(flag_key) or "").strip().lower() in ("1", "true"):
            return True
    return False


@router.get("/status", response_model=GatewayStatusResponse)
async def get_tenant_whatsapp_status(
    request: Request,
    auth_context: dict = Depends(get_authenticated_tenant_context),
):
    if _has_mutating_query_params(request.query_params):
        raise HTTPException(
            status_code=status.HTTP_405_METHOD_NOT_ALLOWED,
            detail={"code": "METHOD_NOT_ALLOWED", "error": "Operasi mutasi dilarang melalui GET. Gunakan POST."},
        )
    tenant_id = auth_context["tenant_id"]
    plan_tier = auth_context.get("plan_tier", "PRO_SCALE")

    try:
        session_data = await get_evolution_session_status_readonly(tenant_id=tenant_id)
        return {
            "success": True,
            "plan_tier": plan_tier,
            "gateway_type": "QR_SESSION",
            "pending_messages": 0,
            **session_data,
            "capabilities": GatewayCapabilities(
                qr_pairing=True,
                pairing_code=True,
                multi_agent=True
            )
        }
    except Exception as e:
        logger.error(f"[FastAPI WA Status Error] {e}")
        return {
            "success": False,
            "plan_tier": plan_tier,
            "gateway_type": "QR_SESSION",
            "status": "DEGRADED",
            "pending_messages": 0,
            "disconnect_reason": "GATEWAY_UNREACHABLE",
            "capabilities": GatewayCapabilities(
                qr_pairing=True,
                pairing_code=True,
                multi_agent=True
            )
        }

@router.post("/reconnect")
async def trigger_whatsapp_reconnect(
    auth_context: dict = Depends(get_authenticated_tenant_context)
):
    tenant_id = auth_context["tenant_id"]
    try:
        session_data = await get_or_create_evolution_session(tenant_id=tenant_id)
        if not session_data.get("success"):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Gagal memicu reconnect gateway session. Cluster tidak merespons."
            )
        return {"success": True, "message": "Perintah reconnect berhasil dikirim ke gateway.", "data": session_data}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# =====================================================================
# aiohttp Handlers & Registration (Runner Aktif Server Railway)
# =====================================================================
async def aiohttp_get_whatsapp_status(request: web.Request):
    if _has_mutating_query_params(request.query):
        return web.json_response(
            {"success": False, "code": "METHOD_NOT_ALLOWED", "error": "Operasi mutasi dilarang melalui GET. Gunakan POST."},
            status=405,
        )
    target_tenant = (
        request.query.get("tenant")
        or request.query.get("tenant_slug")
        or request.query.get("tenant_id")
        or ""
    ).strip().lower()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=target_tenant or None,
    )
    if not ok or not tenant_record:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    if not is_whatsapp_non_waba_enabled():
        return web.json_response(
            {"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON", "error": "Feature locked."},
            status=503,
        )

    tenant_id = str(tenant_record["id"])
    plan_tier = str(tenant_record.get("tier") or "PRO_SCALE")

    try:
        session_data = await get_evolution_session_status_readonly(tenant_id=tenant_id)
        if not session_data.get("success") and session_data.get("status_code"):
            return web.json_response(session_data, status=int(session_data["status_code"]))
        return web.json_response({
            "success": True,
            "plan_tier": plan_tier,
            "gateway_type": "QR_SESSION",
            "pending_messages": 0,
            **session_data,
            "capabilities": {
                "qr_pairing": True,
                "pairing_code": True,
                "multi_agent": True
            }
        })
    except Exception as e:
        logger.error(f"[aiohttp WA Status Error] {e}")
        return web.json_response({
            "success": False,
            "plan_tier": plan_tier,
            "gateway_type": "QR_SESSION",
            "status": "DEGRADED",
            "pending_messages": 0,
            "disconnect_reason": "GATEWAY_UNREACHABLE",
            "capabilities": {
                "qr_pairing": True,
                "pairing_code": True,
                "multi_agent": True
            }
        }, status=502)

async def aiohttp_trigger_reconnect(request: web.Request):
    target_tenant = (
        request.query.get("tenant")
        or request.query.get("tenant_slug")
        or request.query.get("tenant_id")
        or ""
    ).strip().lower()
    raw_body = await request.read()
    ok, http_status, code, msg, tenant_record = verify_internal_or_hmac_caller(
        headers=request.headers,
        target_tenant_identifier=target_tenant or None,
        body_bytes=raw_body,
    )
    if not ok or not tenant_record:
        return web.json_response({"success": False, "code": code, "error": msg}, status=http_status)
    if not is_whatsapp_non_waba_enabled():
        return web.json_response(
            {"success": False, "code": "FEATURE_COMING_SOON", "status": "COMING_SOON", "error": "Feature locked."},
            status=503,
        )

    tenant_id = str(tenant_record["id"])
    try:
        session_data = await get_or_create_evolution_session(tenant_id=tenant_id)
        if not session_data.get("success"):
            return web.json_response(
                session_data,
                status=int(session_data.get("status_code") or 503),
            )
        return web.json_response({"success": True, "message": "Perintah reconnect berhasil dikirim ke gateway.", "data": session_data})
    except Exception as e:
        return web.json_response({"success": False, "detail": str(e)}, status=503)

def register_whatsapp_control_routes(app: web.Application):
    # Register aiohttp routes under the unified path
    app.router.add_get("/api/v1/whatsapp/config/status", aiohttp_get_whatsapp_status)
    app.router.add_post("/api/v1/whatsapp/config/reconnect", aiohttp_trigger_reconnect)
    # Legacy aliases for backward compatibility
    app.router.add_get("/tenant/whatsapp/status", aiohttp_get_whatsapp_status)
    app.router.add_get("/api/v1/tenant/whatsapp/status", aiohttp_get_whatsapp_status)
    app.router.add_post("/tenant/whatsapp/reconnect", aiohttp_trigger_reconnect)
    app.router.add_post("/api/v1/tenant/whatsapp/reconnect", aiohttp_trigger_reconnect)
    logger.info("[ROUTER] WhatsApp Control routes registered under /api/v1/whatsapp/config (with legacy aliases).")