"""app/routes/tenant_routes.py
Tenant Backpanel CMS CRUD Routes for Merchant Store Configuration.

Endpoints:
- GET /api/v1/tenants/{slug}/settings: Returns store settings, trust badges, persona, payout, products, and FAQ.
- PUT /api/v1/tenants/{slug}/settings: Updates store metadata, public description, bot persona, and auto-delivery URL.
- POST /api/v1/tenants/{slug}/products: Adds or updates products in catalog.
- GET /api/v1/tenants/{slug}/ads-config: Returns tracking & ads conversion configuration.
"""

import logging
from typing import Optional, Dict, Any, List
from fastapi import APIRouter, HTTPException, status, Body
from pydantic import BaseModel, Field

from app.services.onboarding_service import onboarding_service
from app.schemas.context import resolve_tenant_context, SurfaceType, ActorType
from app.core.security_context import assert_tenant_integrity

logger = logging.getLogger("TENANT_CMS_ROUTES")

tenant_router = APIRouter(prefix="/api/v1/tenants", tags=["Tenant Backpanel CMS"])


class TenantSettingsUpdateRequest(BaseModel):
    """Payload for updating store settings and AI configuration."""
    model_config = {"extra": "allow"}

    name: Optional[str] = Field(None, description="Updated store / brand name")
    public_description: Optional[str] = Field(None, description="Public store tagline or bio")
    trust_badges: Optional[List[str]] = Field(None, description="List of trust badges")
    delivery_url: Optional[str] = Field(None, description="Default digital asset delivery URL")
    qris_image_url: Optional[str] = Field(None, description="Public URL of tenant QRIS image")
    qris_url: Optional[str] = Field(None, description="Alias for QRIS image URL")
    qris_string: Optional[str] = Field(None, description="Static or Dynamic QRIS payload string")
    logo_url: Optional[str] = Field(None, description="Store logo URL")
    avatar_url: Optional[str] = Field(None, description="Store avatar URL")
    banner_url: Optional[str] = Field(None, description="Store banner URL")
    persona: Optional[Dict[str, Any]] = Field(None, description="Bot persona (tone, welcome_message, system_prompt, assistant_name)")
    ai_knowledge: Optional[Dict[str, Any]] = Field(None, description="AI Knowledge & Persona settings (ai_name, tone, system_prompt)")
    system_prompt: Optional[str] = Field(None, description="Direct system prompt override")
    assistant_name: Optional[str] = Field(None, description="Direct assistant name override")
    ai_name: Optional[str] = Field(None, description="Direct assistant name override alias")
    bot_strategy: Optional[str] = Field(
        None,
        description="Bot response strategy enum: 'trust_builder', 'balanced', 'hard_selling'"
    )
    faq: Optional[List[Dict[str, str]]] = Field(None, description="Frequently asked questions")
    payout: Optional[Dict[str, Any]] = Field(None, description="Payout & bank account details")
    payment_methods: Optional[List[str]] = Field(None, description="Supported payment methods")
    bank_accounts: Optional[List[Dict[str, Any]]] = Field(None, description="Bank account numbers and details")
    auto_replies: Optional[List[Dict[str, Any]]] = Field(None, description="Custom auto-reply keyword rules")


class TenantProductUpsertRequest(BaseModel):
    """Payload for adding or updating a store product."""
    model_config = {"extra": "allow"}

    id: Optional[str] = Field(None, description="Existing product ID to update")
    title: str = Field(..., description="Product title / course name")
    slug: Optional[str] = Field(None, description="Custom or updated product URL slug")
    category: Optional[str] = Field("Digital Course", description="Product category: Digital Course, E-Book, Template, Merchandise, Membership")
    price: float = Field(..., gt=0, description="Standard price in IDR")
    promo_price: Optional[float] = Field(None, description="Optional discounted promotional price")
    description: Optional[str] = Field("", description="Product description, syllabus, or specs")
    product_type: Optional[str] = Field("DIGITAL_COURSE", description="Product type key")
    delivery_url: Optional[str] = Field(None, description="Direct download / Google Drive delivery link")
    asset_reference: Optional[str] = Field(None, description="Asset reference key")
    image: Optional[str] = Field(None, description="Primary product image URL")
    images: Optional[List[str]] = Field(None, description="Gallery images")
    stock: Optional[int] = Field(None, description="Product stock quantity")
    is_active: bool = Field(True, description="Active flag")
    is_available: bool = Field(True, description="Availability flag")


class TenantProductPatchRequest(BaseModel):
    """Partial payload for patching/archiving/activating a store product."""
    model_config = {"extra": "allow"}

    id: Optional[str] = Field(None, description="Existing product ID")
    title: Optional[str] = Field(None, description="Product title / course name")
    slug: Optional[str] = Field(None, description="Custom or updated product URL slug")
    category: Optional[str] = Field(None, description="Product category")
    price: Optional[float] = Field(None, gt=0, description="Standard price in IDR")
    promo_price: Optional[float] = Field(None, description="Optional discounted promotional price")
    description: Optional[str] = Field(None, description="Product description")
    product_type: Optional[str] = Field(None, description="Product type key")
    delivery_url: Optional[str] = Field(None, description="Direct download link")
    asset_reference: Optional[str] = Field(None, description="Asset reference key")
    image: Optional[str] = Field(None, description="Primary product image URL")
    images: Optional[List[str]] = Field(None, description="Gallery images")
    stock: Optional[int] = Field(None, description="Product stock quantity")
    is_active: Optional[bool] = Field(None, description="Active flag (false to archive/deactivate)")
    status: Optional[str] = Field(None, description="Optional product status (e.g. ARCHIVED)")
    is_available: Optional[bool] = Field(None, description="Availability flag")


@tenant_router.get("/{slug}/settings", summary="Get Tenant CMS Store Settings")
async def get_tenant_settings_endpoint(slug: str):
    """Retrieves full tenant settings, trust badges, persona, payout, catalog, and FAQ."""
    settings = onboarding_service.get_tenant_settings(slug)
    if not settings:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with identifier '{slug}' not found",
        )
    
    # Enrich with real-time subscription status (§1 P1 Sprint)
    from app.core.subscription_guard import get_tenant_subscription_state
    resolved_slug = settings.get("slug") or slug
    sub_state = get_tenant_subscription_state(resolved_slug)
    if isinstance(settings, dict):
        settings["is_suspended"] = sub_state.get("is_suspended", False)
        settings["subscription_status"] = sub_state.get("subscription_status", "active")
        settings["suspension_reason"] = sub_state.get("reason")
        settings["tier"] = sub_state.get("tier")
        if "settings" in settings and isinstance(settings["settings"], dict):
            settings["settings"]["is_suspended"] = settings["is_suspended"]
            settings["settings"]["subscription_status"] = settings["subscription_status"]
            settings["settings"]["suspension_reason"] = settings["suspension_reason"]
            settings["settings"]["tier"] = settings["tier"]
            settings["settings"]["gateway_config"] = settings.get("gateway_config")
    return settings


@tenant_router.get("/{slug}/storefront", summary="Get Public Storefront Data with Suspension Status")
async def get_tenant_storefront_endpoint(slug: str):
    """Public Storefront Gateway endpoint with suspension status flag and sanitized public settings."""
    settings = onboarding_service.get_tenant_settings(slug)
    if not settings:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    from app.core.subscription_guard import get_tenant_subscription_state
    sub_state = get_tenant_subscription_state(slug)
    
    meta = settings.get("metadata") or {} if isinstance(settings, dict) else {}
    products = settings.get("products") or meta.get("products") or []

    # Column Least Privilege: Strip sensitive internal fields (payout, bank accounts, secrets)
    safe_settings = {
        "id": settings.get("id"),
        "slug": slug,
        "name": settings.get("name") if isinstance(settings, dict) else slug,
        "tier": sub_state.get("tier") or settings.get("tier"),
        "is_active": settings.get("is_active", True),
        "status": settings.get("status", "ACTIVE"),
        "region_config": settings.get("region_config", {}),
        "public_description": settings.get("public_description") or meta.get("public_description", ""),
        "trust_badges": settings.get("trust_badges") or meta.get("trust_badges", []),
        "qris_image_url": settings.get("qris_image_url") or meta.get("qris_image_url"),
        "logo_url": settings.get("logo_url") or meta.get("logo_url"),
        "avatar_url": settings.get("avatar_url") or meta.get("avatar_url"),
        "banner_url": settings.get("banner_url") or meta.get("banner_url"),
    }

    return {
        "success": True,
        "slug": slug,
        "name": safe_settings["name"],
        "is_suspended": sub_state.get("is_suspended", False),
        "subscription_status": sub_state.get("subscription_status", "active"),
        "suspension_reason": sub_state.get("reason"),
        "tier": safe_settings["tier"],
        "settings": safe_settings,
        "products": products,
        "theme": meta.get("theme", {}),
    }


@tenant_router.put("/{slug}/settings", summary="Update Tenant CMS Store Settings (PUT)")
@tenant_router.post("/{slug}/settings", summary="Update Tenant CMS Store Settings (POST)")
@tenant_router.patch("/{slug}/settings", summary="Update Tenant CMS Store Settings (PATCH)")
@tenant_router.put("/{slug}", summary="Update Tenant CMS Store Settings Direct (PUT)")
@tenant_router.patch("/{slug}", summary="Update Tenant CMS Store Settings Direct (PATCH)")
async def update_tenant_settings_endpoint(
    slug: str,
    payload: TenantSettingsUpdateRequest = Body(...),
):
    """Updates tenant store settings, public description, persona bot, and auto-delivery URL."""
    from app.core.subscription_guard import assert_tenant_mutation_allowed
    assert_tenant_mutation_allowed(slug)

    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    updated = onboarding_service.update_tenant_settings(slug, updates)
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Settings for tenant '{slug}' successfully updated",
        "settings": updated,
    }


class AutoRepliesPayload(BaseModel):
    auto_replies: List[Dict[str, Any]] = Field(default_factory=list)


@tenant_router.get("/{slug}/auto-replies", summary="Get Tenant Auto-Reply Rules")
async def get_tenant_auto_replies_endpoint(slug: str):
    """Retrieves custom keyword auto-reply rules for a tenant."""
    settings = onboarding_service.get_tenant_settings(slug)
    if not settings:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    meta = settings.get("metadata") or settings
    rules = meta.get("auto_replies") or []
    return {
        "status": "success",
        "tenant_slug": slug,
        "auto_replies": rules,
    }


@tenant_router.put("/{slug}/auto-replies", summary="Update Tenant Auto-Reply Rules")
@tenant_router.post("/{slug}/auto-replies", summary="Update Tenant Auto-Reply Rules Alias")
async def update_tenant_auto_replies_endpoint(slug: str, payload: AutoRepliesPayload):
    """Updates custom keyword auto-reply rules in tenant metadata."""
    from app.core.subscription_guard import assert_tenant_mutation_allowed
    assert_tenant_mutation_allowed(slug)

    updated = onboarding_service.update_tenant_settings(slug, {"auto_replies": payload.auto_replies})
    if not updated:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Auto-reply rules for tenant '{slug}' successfully updated",
        "tenant_slug": slug,
        "auto_replies": payload.auto_replies,
    }


from fastapi import UploadFile, File, Request
from app.routes.media_routes import _fastapi_handle_upload


@tenant_router.post("/{slug}/qris/upload", summary="Upload QRIS image for tenant")
@tenant_router.post("/{slug}/upload-qris", summary="Upload QRIS image for tenant alias")
@tenant_router.post("/{slug}/upload", summary="Upload general image for tenant")
async def tenant_upload_media_endpoint(
    slug: str,
    request: Request,
    file: Optional[UploadFile] = File(None),
    image: Optional[UploadFile] = File(None),
    qris: Optional[UploadFile] = File(None),
    qris_image: Optional[UploadFile] = File(None),
):
    """Menerima upload gambar QRIS atau media untuk tenant dengan verifikasi otorisasi merchant."""
    from app.routes.media_routes import authorize_tenant_upload, _fastapi_handle_upload
    session = authorize_tenant_upload(request, expected_slug=slug)

    path_lower = request.url.path.lower()
    is_qris = "qris" in path_lower or qris is not None or qris_image is not None
    folder = "qris" if is_qris else "media"
    return await _fastapi_handle_upload(
        request,
        file=file,
        image=image,
        qris=qris,
        qris_image=qris_image,
        is_qris=is_qris,
        folder=folder,
        slug=slug,
        verified_session=session,
    )


@tenant_router.post("/{slug}/products", summary="Add or Update Tenant Product")
async def upsert_tenant_product_endpoint(
    slug: str,
    payload: TenantProductUpsertRequest = Body(...),
):
    """Creates a new product or updates an existing one in the tenant's catalog."""
    from app.services.entitlement_service import assert_product_mutation_allowed

    raw_data = payload.model_dump()
    existing_products = onboarding_service.get_tenant_products(slug) or []
    existing_prod = (
        next(
            (p for p in existing_products if str(p.get("id")) == str(payload.id) or str(p.get("slug")) == str(payload.id)),
            None,
        )
        if payload.id
        else None
    )
    action = "update" if existing_prod is not None else "create"
    assert_product_mutation_allowed(
        slug,
        action=action,
        product_id=str(existing_prod.get("id")) if existing_prod else payload.id,
        updates=raw_data,
        existing_product=existing_prod,
    )

    product = onboarding_service.upsert_tenant_product(slug, raw_data)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Product '{payload.title}' successfully saved for tenant '{slug}'",
        "product": product,
    }


@tenant_router.put("/{slug}/products/{id}", summary="Update Tenant Product via PUT")
async def update_tenant_product_by_id_endpoint(
    slug: str,
    id: str,
    payload: TenantProductUpsertRequest = Body(...),
):
    """Memperbarui produk tenant berdasarkan ID termasuk custom/updated URL slug."""
    from app.services.entitlement_service import assert_product_mutation_allowed

    data = payload.model_dump()
    data["id"] = id
    existing_products = onboarding_service.get_tenant_products(slug) or []
    existing_prod = next(
        (p for p in existing_products if str(p.get("id")) == str(id) or str(p.get("slug")) == str(id)),
        None,
    )
    assert_product_mutation_allowed(
        slug,
        action="update",
        product_id=id,
        updates=data,
        existing_product=existing_prod,
    )

    product = onboarding_service.upsert_tenant_product(slug, data)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Product '{product.get('title')}' successfully updated for tenant '{slug}'",
        "product": product,
    }


@tenant_router.patch("/{slug}/products/{id}", summary="Patch/Archive Tenant Product via PATCH")
async def patch_tenant_product_by_id_endpoint(
    slug: str,
    id: str,
    payload: TenantProductPatchRequest = Body(...),
):
    """Partial update / archive / activate for a tenant product with Contract D enforcement."""
    from app.services.entitlement_service import (
        assert_product_mutation_allowed,
        is_archive_or_deactivate_only_mutation,
    )

    updates = {k: v for k, v in payload.model_dump().items() if v is not None}
    existing_products = onboarding_service.get_tenant_products(slug) or []
    existing_prod = next(
        (p for p in existing_products if str(p.get("id")) == str(id) or str(p.get("slug")) == str(id)),
        None,
    )
    assert_product_mutation_allowed(
        slug,
        action="update",
        product_id=id,
        updates=updates,
        existing_product=existing_prod,
    )

    if is_archive_or_deactivate_only_mutation(updates):
        archived = onboarding_service.archive_tenant_product(slug, id)
        if not archived:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Product '{id}' for tenant '{slug}' not found",
            )
        return {
            "status": "success",
            "message": f"Product '{archived.get('title')}' archived successfully for tenant '{slug}'",
            "product": archived,
        }

    merged = {**(existing_prod or {}), **updates, "id": id}
    product = onboarding_service.upsert_tenant_product(slug, merged)
    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Product '{product.get('title')}' successfully updated for tenant '{slug}'",
        "product": product,
    }


@tenant_router.post("/{slug}/products/{id}/archive", summary="Archive Tenant Product")
@tenant_router.patch("/{slug}/products/{id}/archive", summary="Archive Tenant Product Alias")
async def archive_tenant_product_endpoint(slug: str, id: str):
    """Explicitly archives/deactivates a product (is_active=False), always allowed under Contract D."""
    from app.services.entitlement_service import assert_product_mutation_allowed

    assert_product_mutation_allowed(slug, action="archive", product_id=id)
    archived = onboarding_service.archive_tenant_product(slug, id)
    if not archived:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Product '{id}' for tenant '{slug}' not found",
        )
    return {
        "status": "success",
        "message": f"Product '{archived.get('title')}' archived successfully for tenant '{slug}'",
        "product": archived,
    }


@tenant_router.delete("/{slug}/products/{id}", summary="Delete Tenant Product by ID")
@tenant_router.delete("/{slug}/products", summary="Delete Tenant Product with query ID")
async def delete_tenant_product_endpoint(
    slug: str,
    id: Optional[str] = None,
    product_id: Optional[str] = None,
):
    """Deletes a product from tenant catalog; explicitly permitted even when over-quota / PAUSED."""
    target_id = id or product_id
    if not target_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Product ID is required for deletion.",
        )

    from app.services.entitlement_service import assert_product_mutation_allowed
    assert_product_mutation_allowed(slug, action="delete", product_id=target_id)

    deleted_res = onboarding_service.delete_tenant_product(slug, target_id)
    if deleted_res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant with slug '{slug}' not found",
        )
    remaining = deleted_res["remaining"]

    return {
        "status": "success",
        "message": f"Product with ID '{target_id}' deleted successfully for tenant '{slug}'",
        "remaining_count": len(remaining),
        "products": remaining,
    }


from app.services.whatsapp_service import get_tenant_products_from_db


@tenant_router.get("/{slug}/products", summary="Get All Tenant Products")
async def get_tenant_products_endpoint(slug: str):
    """Returns the full product catalog for a tenant directly from Supabase / DB."""
    store_name, products = get_tenant_products_from_db(slug)
    if not products:
        products = onboarding_service.get_tenant_products(slug) or []

    return {
        "slug": slug,
        "name": store_name,
        "count": len(products),
        "products": products,
    }


@tenant_router.get("/{slug}/ads-config", summary="Get Tenant Ads & Conversion Tracking Config")
async def get_tenant_ads_config_endpoint(slug: str):
    """
    Returns tracking config for Meta CAPI, TikTok Pixel, and Google Tag.
    Prevents storefront HTTP 404/500 errors when ads_tracking is enabled.
    """
    settings = onboarding_service.get_tenant_settings(slug) or {}
    meta = settings.get("metadata", {}) if isinstance(settings, dict) else {}
    features = meta.get("features", {}) if isinstance(meta, dict) else {}

    return {
        "status": "success",
        "tenant_slug": slug,
        "ads_tracking_enabled": features.get("ads_tracking", True),
        "has_capi": features.get("has_capi", True),
        "meta_pixel_id": meta.get("meta_pixel_id") or meta.get("fb_pixel_id"),
        "google_tag_id": meta.get("google_tag_id") or meta.get("gtm_id"),
        "tiktok_pixel_id": meta.get("tiktok_pixel_id"),
        "conversion_events": ["PageView", "ViewContent", "Contact", "Lead", "InitiateCheckout", "Purchase"],
    }


# Singular /api/v1/tenant route alias
tenant_singular_router = APIRouter(prefix="/api/v1/tenant", tags=["Tenant Backpanel CMS Singular"])
tenant_singular_router.add_api_route("/{slug}/products", get_tenant_products_endpoint, methods=["GET"])
tenant_singular_router.add_api_route("/{slug}/ads-config", get_tenant_ads_config_endpoint, methods=["GET"])

# Commerce products endpoint alias
commerce_products_router = APIRouter(prefix="/api/v1/commerce", tags=["Commerce Products"])


@commerce_products_router.get("/products", summary="Get Commerce Products")
async def get_commerce_products(tenant_slug: str = "onlineboost"):
    return await get_tenant_products_endpoint(tenant_slug)


# Direct /api/tenants legacy route alias (Storefront Direct Compatibility)
legacy_tenant_router = APIRouter(prefix="/api/tenants", tags=["Tenant Legacy Compatibility"])
legacy_tenant_router.add_api_route("/{slug}/products", get_tenant_products_endpoint, methods=["GET"])
legacy_tenant_router.add_api_route("/{slug}/ads-config", get_tenant_ads_config_endpoint, methods=["GET"])
storefront_router = APIRouter(prefix="/api/v1/storefront", tags=["Public Storefront"])

@storefront_router.get("/{slug}", summary="Public Storefront Status Gateway")
async def get_public_storefront_endpoint(slug: str):
    return await get_tenant_storefront_endpoint(slug)


SAFE_PUBLIC_TENANT_COLUMNS = ["id", "slug", "name", "tier", "is_active", "status", "region_config"]


@tenant_router.get("/directory/list", summary="Public Active Storefront Directory")
@tenant_router.get("/directory", summary="Public Active Storefront Directory Alias")
@storefront_router.get("/directory/list", summary="Public Active Storefront Directory Alias 2")
@storefront_router.get("/directory", summary="Public Active Storefront Directory Alias 3")
async def get_public_store_directory(limit: int = 50, offset: int = 0):
    """Public Store Directory Endpoint (Column Least Privilege).
    
    Guarantees:
    1. Returns ONLY safe public columns: id, slug, name, tier, is_active, status, region_config.
    2. Zero internal metadata, credentials, secrets, or bank accounts exposed.
    3. Respects PostgreSQL RLS (only active stores visible).
    """
    from app.core.database import get_db_connection
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cur:
            cur.execute("""
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'tenants';
            """)
            existing_cols = {row[0] for row in cur.fetchall()}

            tier_expr = "tier" if "tier" in existing_cols else "'STARTER' AS tier"
            status_expr = "status" if "status" in existing_cols else "'ACTIVE' AS status"
            region_expr = "region_config" if "region_config" in existing_cols else "'{}'::jsonb AS region_config"
            is_active_filter = "WHERE is_active = true" if "is_active" in existing_cols else ""

            query = f"""
                SELECT id, slug, name, {tier_expr}, is_active, {status_expr}, {region_expr}
                FROM public.tenants
                {is_active_filter}
                ORDER BY name ASC
                LIMIT %s OFFSET %s;
            """
            cur.execute(query, (min(limit, 100), max(offset, 0)))
            rows = cur.fetchall()
            stores = []
            for r in rows:
                stores.append({
                    "id": str(r[0]),
                    "slug": str(r[1]),
                    "name": str(r[2]),
                    "tier": str(r[3]),
                    "is_active": bool(r[4]),
                    "status": str(r[5]),
                    "region_config": r[6] if isinstance(r[6], dict) else {},
                })
            return {
                "success": True,
                "count": len(stores),
                "stores": stores,
            }
    except Exception as exc:
        logger.error(f"[DIRECTORY] Error fetching public store directory: {exc}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Error retrieving public store directory",
        )
    finally:
        if conn and not conn.closed:
            conn.close()

