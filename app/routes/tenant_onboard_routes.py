"""app/routes/tenant_onboard_routes.py
End-to-end data intake routes for tenant onboarding pilot requests and superadmin leads review.

Endpoints:
- POST /api/v1/tenant/onboard: Validates intake payload, stores in control_plane.tenant_prospects,
                               and schedules asynchronous Meta CAPI Lead dispatch.
- GET /api/v1/superadmin/leads: Returns list of onboarding prospects sorted by created_at DESC.
- PATCH /api/v1/superadmin/leads/{id}/status: Updates a lead's status.
"""

import json
import asyncio
import logging
from typing import Any, Dict, Optional
from aiohttp import web
from fastapi import APIRouter, HTTPException, status, Body, BackgroundTasks, Depends, Request
from pydantic import BaseModel, Field

from app.core.jwt_secret import verify_jwt_token_strict
from app.schemas.tenant_prospect_schema import (
    TenantOnboardIntakeRequest,
    TenantOnboardIntakeResponse,
    TenantProspectItem,
    SuperadminLeadsResponse,
)
from app.services.prospect_service import prospect_service
from app.services.lead_capi_service import dispatch_meta_lead_event
from app.core.security.trusted_proxy import get_trusted_client_ip

logger = logging.getLogger("TENANT_ONBOARD_ROUTES")

# ============================================================================
# 1. FASTAPI ROUTER DEFINITION
# ============================================================================

tenant_intake_router = APIRouter(tags=["Tenant Onboarding Intake & Superadmin Leads"])


class UpdateLeadStatusRequest(BaseModel):
    status: str = Field(..., min_length=2, max_length=50, description="Status baru prospect")


def _extract_bearer_token(request: Any) -> Optional[str]:
    """Extract raw Bearer token strictly from the Authorization header."""
    headers = getattr(request, "headers", {}) or {}
    auth_header = headers.get("Authorization") or headers.get("authorization")
    if not auth_header or not isinstance(auth_header, str):
        return None
    clean = auth_header.strip()
    if not clean.lower().startswith("bearer "):
        return None
    token = clean[7:].strip()
    return token or None


def require_superadmin(request: Request) -> Dict[str, Any]:
    """Server-authoritative SUPERADMIN JWT guard (strict realm separation; never trusts user_metadata)."""
    token = _extract_bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "AUTHENTICATION_REQUIRED",
                "message": "Token Bearer SUPERADMIN diperlukan.",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    verified_claims: Optional[Dict[str, Any]] = None
    resolved_realm: Optional[str] = None

    try:
        verified_claims = verify_jwt_token_strict(token, realm="core")
        resolved_realm = "core"
    except Exception:
        verified_claims = None

    if verified_claims is None:
        try:
            verified_claims = verify_jwt_token_strict(token, realm="supabase")
            resolved_realm = "supabase"
        except Exception:
            verified_claims = None

    if verified_claims is None or resolved_realm is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "INVALID_OR_EXPIRED_TOKEN",
                "message": "Token autentikasi tidak valid atau telah kedaluwarsa.",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    subject = verified_claims.get("sub") or verified_claims.get("user_id")
    if not subject or not str(subject).strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={
                "error": "MISSING_TOKEN_SUBJECT",
                "message": "Klaim identitas subjek tidak ditemukan pada token.",
            },
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Server-set role only: Core top-level claim OR Supabase app_metadata.role (never user_metadata.role).
    if resolved_realm == "core":
        role = str(verified_claims.get("role") or "").strip().upper()
    else:
        app_meta = verified_claims.get("app_metadata")
        role = str((app_meta if isinstance(app_meta, dict) else {}).get("role") or "").strip().upper()

    if role != "SUPERADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "FORBIDDEN_SUPERADMIN_REQUIRED",
                "message": "Akses ditolak: endpoint ini hanya untuk SUPERADMIN.",
            },
        )

    return {
        "subject": str(subject).strip(),
        "role": role,
        "realm": resolved_realm,
        "claims": verified_claims,
    }


@tenant_intake_router.post(
    "/api/v1/tenant/onboard",
    status_code=status.HTTP_201_CREATED,
    summary="Submit Tenant Onboarding Pilot Request Intake or Onboard Tenant",
)
async def submit_tenant_onboard_endpoint(
    request: Request,
    background_tasks: BackgroundTasks,
    payload: dict = Body(..., description="Payload data intake calon tenant atau tenant create"),
):
    """Menerima dan memvalidasi intake calon merchant atau tenant creation baru."""
    # Jika payload adalah TenantCreateRequest (memiliki slug atau business_category)
    if "slug" in payload or "business_category" in payload:
        from app.api.v1.endpoints.tenant_onboarding import onboard_tenant_endpoint
        return await onboard_tenant_endpoint(
            request=request,
            background_tasks=background_tasks,
            payload=payload,
        )

    try:
        intake_payload = TenantOnboardIntakeRequest.model_validate(payload)
        # 1. Simpan ke database
        prospect = prospect_service.create_prospect(intake_payload)

        # 2. Extract metadata request untuk Meta CAPI (User-Agent, Client IP)
        client_ip = get_trusted_client_ip(request)
        client_user_agent = request.headers.get("user-agent")

        # 3. Schedule Asynchronous Meta CAPI Lead Dispatch (Non-blocking)
        background_tasks.add_task(
            dispatch_meta_lead_event,
            prospect_id=str(prospect["id"]),
            brand_name=intake_payload.brand_name,
            industry=intake_payload.industry,
            pic_name=intake_payload.pic_name,
            whatsapp=intake_payload.whatsapp,
            client_ip=client_ip,
            client_user_agent=client_user_agent,
        )

        return TenantOnboardIntakeResponse(
            status="success",
            message=f"Pendaftaran pilot untuk '{intake_payload.brand_name}' berhasil diterima.",
            prospect=TenantProspectItem(**prospect),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Onboard Intake Error] {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal memproses pendaftaran onboarding: {str(e)}",
        )


@tenant_intake_router.get(
    "/api/v1/superadmin/leads",
    response_model=SuperadminLeadsResponse,
    status_code=status.HTTP_200_OK,
    summary="Get All Onboarding Leads for Superadmin",
    dependencies=[Depends(require_superadmin)],
)
async def get_superadmin_leads_endpoint(
    limit: int = 100,
    offset: int = 0,
):
    """Mengembalikan daftar leads calon tenant terurut dari yang terbaru (created_at DESC)."""
    try:
        leads_raw = prospect_service.list_prospects(limit=limit, offset=offset)
        items = [TenantProspectItem(**item) for item in leads_raw]
        return SuperadminLeadsResponse(
            status="success",
            count=len(items),
            data=items,
        )
    except Exception as e:
        logger.error(f"[Superadmin Leads Error] {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal mengambil daftar leads: {str(e)}",
        )


@tenant_intake_router.patch(
    "/api/v1/superadmin/leads/{lead_id}/status",
    summary="Update Lead Status by Superadmin",
    dependencies=[Depends(require_superadmin)],
)
async def update_lead_status_endpoint(
    lead_id: str,
    payload: UpdateLeadStatusRequest = Body(...),
):
    """Memperbarui status prospek tenant (misal: FOLLOWED_UP, ONBOARDED, CLOSED)."""
    try:
        updated = prospect_service.update_status(lead_id, payload.status)
        if not updated:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Lead dengan id '{lead_id}' tidak ditemukan",
            )
        return {
            "status": "success",
            "message": f"Status lead '{lead_id}' berhasil diubah ke '{payload.status}'",
            "data": updated,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Update Lead Status Error] {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Gagal memperbarui status lead: {str(e)}",
        )


# ============================================================================
# 2. AIOHTTP RUNNER ADAPTERS & CORS HANDLERS
# ============================================================================

def _aiohttp_cors_json_response(data: dict, status_code: int = 200) -> web.Response:
    return web.json_response(
        data,
        status=status_code,
        dumps=lambda obj: json.dumps(obj, default=str),
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PATCH, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With",
        },
    )


async def aiohttp_options_onboard(request: web.Request) -> web.Response:
    return web.Response(
        status=204,
        headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, POST, PATCH, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type, Authorization, X-Requested-With",
        },
    )


async def aiohttp_submit_tenant_onboard(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        payload = TenantOnboardIntakeRequest(**data)
        prospect = prospect_service.create_prospect(payload)

        # Ekstraksi client metadata untuk Meta CAPI
        client_ip = get_trusted_client_ip(request)
        client_user_agent = request.headers.get("user-agent")

        # Non-blocking CAPI background task
        asyncio.create_task(
            asyncio.to_thread(
                dispatch_meta_lead_event,
                prospect_id=str(prospect["id"]),
                brand_name=payload.brand_name,
                industry=payload.industry,
                pic_name=payload.pic_name,
                whatsapp=payload.whatsapp,
                client_ip=client_ip,
                client_user_agent=client_user_agent,
            )
        )

        return _aiohttp_cors_json_response(
            {
                "status": "success",
                "message": f"Pendaftaran pilot untuk '{payload.brand_name}' berhasil diterima.",
                "prospect": prospect,
            },
            status_code=201,
        )
    except Exception as e:
        logger.error(f"[aiohttp Onboard Intake Error] {e}", exc_info=True)
        return _aiohttp_cors_json_response({"detail": str(e)}, status_code=400)


async def aiohttp_get_superadmin_leads(request: web.Request) -> web.Response:
    try:
        require_superadmin(request)  # type: ignore[arg-type]
    except HTTPException as auth_exc:
        return _aiohttp_cors_json_response({"detail": auth_exc.detail}, status_code=auth_exc.status_code)

    try:
        limit = int(request.query.get("limit", 100))
        offset = int(request.query.get("offset", 0))
        leads_raw = prospect_service.list_prospects(limit=limit, offset=offset)
        return _aiohttp_cors_json_response(
            {
                "status": "success",
                "count": len(leads_raw),
                "data": leads_raw,
            },
            status_code=200,
        )
    except Exception as e:
        logger.error(f"[aiohttp Superadmin Leads Error] {e}", exc_info=True)
        return _aiohttp_cors_json_response({"detail": str(e)}, status_code=500)


async def aiohttp_update_lead_status(request: web.Request) -> web.Response:
    try:
        require_superadmin(request)  # type: ignore[arg-type]
    except HTTPException as auth_exc:
        return _aiohttp_cors_json_response({"detail": auth_exc.detail}, status_code=auth_exc.status_code)

    try:
        lead_id = request.match_info.get("lead_id")
        data = await request.json()
        new_status = data.get("status")
        if not new_status:
            return _aiohttp_cors_json_response({"detail": "Field 'status' wajib diisi"}, status_code=400)

        updated = prospect_service.update_status(lead_id, new_status)
        if not updated:
            return _aiohttp_cors_json_response({"detail": f"Lead '{lead_id}' tidak ditemukan"}, status_code=404)

        return _aiohttp_cors_json_response(
            {
                "status": "success",
                "message": f"Status lead '{lead_id}' berhasil diubah ke '{new_status}'",
                "data": updated,
            },
            status_code=200,
        )
    except Exception as e:
        logger.error(f"[aiohttp Update Lead Status Error] {e}", exc_info=True)
        return _aiohttp_cors_json_response({"detail": str(e)}, status_code=500)


def register_tenant_onboard_routes(app: web.Application):
    """Mendaftarkan endpoint Onboarding Intake dan Superadmin Leads ke aiohttp web.Application."""
    routes_to_add = [
        ("POST", "/api/v1/tenant/onboard", aiohttp_submit_tenant_onboard),
        ("OPTIONS", "/api/v1/tenant/onboard", aiohttp_options_onboard),
        ("GET", "/api/v1/superadmin/leads", aiohttp_get_superadmin_leads),
        ("OPTIONS", "/api/v1/superadmin/leads", aiohttp_options_onboard),
        ("PATCH", "/api/v1/superadmin/leads/{lead_id}/status", aiohttp_update_lead_status),
        ("OPTIONS", "/api/v1/superadmin/leads/{lead_id}/status", aiohttp_options_onboard),
    ]

    existing_routes = set()
    for r in app.router.routes():
        try:
            canonical = getattr(getattr(r, "resource", None), "canonical", None)
            method = getattr(r, "method", None)
            if canonical and method:
                existing_routes.add((method.upper(), canonical.rstrip("/")))
        except Exception:
            pass

    for method, path, handler in routes_to_add:
        norm_path = path.rstrip("/")
        if (method, norm_path) not in existing_routes:
            if method == "POST":
                app.router.add_post(path, handler)
            elif method == "GET":
                app.router.add_get(path, handler)
            elif method == "PATCH":
                app.router.add_patch(path, handler)
            elif method == "OPTIONS":
                app.router.add_options(path, handler)