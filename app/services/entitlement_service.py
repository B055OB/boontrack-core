"""
app/services/entitlement_service.py
====================================
BoonTrack Entitlement Engine & Reverse Trial Resolver.

Menghasilkan runtime context per-tenant:
  - plan (SOLO_TRIAL / FREE / SOLO / ADS_PERF / TEAM_SCALE)
  - capabilities (dict boolean fitur)
  - limits (order_quota, ai_conversations)

Sumber data: tabel `tenant_entitlements` & `plan_entitlements` di Supabase.
Fallback ke FREE jika tenant belum memiliki record entitlement.
"""

import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Literal, Mapping, Optional, Sequence

from pydantic import BaseModel

from app.schemas.saas_billing import (
    ProductAccessReason,
    ProductAccessState,
    ProductAccessStatus,
    TenantProductQuota,
)

logger = logging.getLogger("ENTITLEMENT_SERVICE")

DEFAULT_FREE_FOREVER_PRODUCT_LIMIT = 5


def get_free_forever_product_limit(environ: Optional[Mapping[str, str]] = None) -> int:
    """Authoritative SSOT Free Forever active product limit (default 5)."""
    env = environ if environ is not None else os.environ
    for key in ("SHOP_FREE_FOREVER_PRODUCT_LIMIT", "FREE_FOREVER_PRODUCT_LIMIT"):
        raw = str(env.get(key, "")).strip()
        if raw:
            try:
                val = int(raw)
                if val >= 0:
                    return val
            except ValueError:
                logger.warning(f"Invalid {key}='{raw}'; using default {DEFAULT_FREE_FOREVER_PRODUCT_LIMIT}")
    return DEFAULT_FREE_FOREVER_PRODUCT_LIMIT

# ---------------------------------------------------------------------------
# Pydantic Schemas (runtime output)
# ---------------------------------------------------------------------------

BusinessType = Literal["DIGITAL", "PHYSICAL", "FIELD_SERVICE"]
PlanId = Literal["CHECKOUT_LITE", "SOLO_TRIAL", "FREE", "SHOP_FREE_FOREVER", "SOLO", "ADS_PERF", "TEAM_SCALE"]


# Granular nested capability schemas for structured entitlement checking
class StorefrontCaps(BaseModel):
    single_page: bool = True

class ProductsCaps(BaseModel):
    max_active: int = 3

class OrdersCaps(BaseModel):
    basic: bool = True

class PaymentCaps(BaseModel):
    qris: bool = True

class CheckoutCaps(BaseModel):
    digital: bool = True
    physical: bool = True

class ShippingCaps(BaseModel):
    basic: bool = True
    max_providers: int = 1

class TrackingCaps(BaseModel):
    meta: bool = True
    capi: bool = False

class AnalyticsCaps(BaseModel):
    advanced: bool = False


class TenantCapabilities(BaseModel):
    catalog: bool = True
    orders: bool = True
    qris: bool = True
    ai_bot: bool = False
    shipping: bool = False
    meta_capi: bool = False
    multi_cs: bool = False
    powertools: bool = False
    affiliate: bool = False

    # Granular capability attributes
    single_page: bool = True
    shipping_basic: bool = True
    meta_pixel: bool = True
    analytics_advanced: bool = False
    multi_user: bool = False
    broadcast: bool = False

    # Nested namespaces for structured entitlement queries
    storefront: StorefrontCaps = StorefrontCaps()
    products: ProductsCaps = ProductsCaps()
    orders_detail: OrdersCaps = OrdersCaps()
    payment: PaymentCaps = PaymentCaps()
    checkout: CheckoutCaps = CheckoutCaps()
    shipping_detail: ShippingCaps = ShippingCaps()
    tracking: TrackingCaps = TrackingCaps()
    analytics: AnalyticsCaps = AnalyticsCaps()


class TenantLimits(BaseModel):
    order_quota: int = 50          # 0 = unlimited
    ai_conversations: int = 0      # 0 = disabled
    max_active_products: int = 0   # 0 = unlimited, 3 for CHECKOUT_LITE
    shipping_providers_max: int = 0 # 0 = unlimited, 1 for CHECKOUT_LITE


class TenantRuntimeContext(BaseModel):
    tenant_id: str
    business_type: BusinessType = "PHYSICAL"
    plan: PlanId = "FREE"
    status: str = "FREE"          # TRIALING | ACTIVE | EXPIRED | FREE
    trial_ends_at: Optional[str] = None
    capabilities: TenantCapabilities = TenantCapabilities()
    limits: TenantLimits = TenantLimits()


# ---------------------------------------------------------------------------
# Static Fallback Definitions
# (dipakai jika DB tidak tersedia / cold-start tanpa tabel entitlement)
# ---------------------------------------------------------------------------

_PLAN_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "CHECKOUT_LITE": {
        "capabilities": {
            "catalog": True,
            "orders": True,
            "qris": True,
            "ai_bot": False,
            "shipping": True,
            "shipping_basic": True,
            "meta_capi": False,
            "multi_cs": False,
            "powertools": False,
            "affiliate": False,
            "single_page": True,
            "meta_pixel": True,
            "analytics_advanced": False,
            "multi_user": False,
            "broadcast": False,
            "storefront": {"single_page": True},
            "products": {"max_active": 3},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 1},
            "tracking": {"meta": True, "capi": False},
            "analytics": {"advanced": False},
        },
        "limits": {
            "order_quota": 0,
            "ai_conversations": 0,
            "max_active_products": 3,
            "shipping_providers_max": 1,
        },
    },
    "SOLO_TRIAL": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": False,
            "powertools": True, "affiliate": False,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": False, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 30, "ai_conversations": 50, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "FREE": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": False, "shipping": False,
            "meta_capi": False, "multi_cs": False,
            "powertools": False, "affiliate": False,
            "single_page": False, "shipping_basic": False, "meta_pixel": False,
            "analytics_advanced": False, "multi_user": False, "broadcast": False,
            "storefront": {"single_page": False},
            "products": {"max_active": DEFAULT_FREE_FOREVER_PRODUCT_LIMIT},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": False, "physical": False},
            "shipping_detail": {"basic": False, "max_providers": 0},
            "tracking": {"meta": False, "capi": False},
            "analytics": {"advanced": False},
        },
        "limits": {"order_quota": 50, "ai_conversations": 0, "max_active_products": DEFAULT_FREE_FOREVER_PRODUCT_LIMIT, "shipping_providers_max": 0},
    },
    "SHOP_FREE_FOREVER": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": False, "shipping": False,
            "meta_capi": False, "multi_cs": False,
            "powertools": False, "affiliate": False,
            "single_page": False, "shipping_basic": False, "meta_pixel": False,
            "analytics_advanced": False, "multi_user": False, "broadcast": False,
            "storefront": {"single_page": False},
            "products": {"max_active": DEFAULT_FREE_FOREVER_PRODUCT_LIMIT},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": False, "physical": False},
            "shipping_detail": {"basic": False, "max_providers": 0},
            "tracking": {"meta": False, "capi": False},
            "analytics": {"advanced": False},
        },
        "limits": {"order_quota": 50, "ai_conversations": 0, "max_active_products": DEFAULT_FREE_FOREVER_PRODUCT_LIMIT, "shipping_providers_max": 0},
    },
    "SOLO": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": False, "multi_cs": False,
            "powertools": False, "affiliate": False,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": False, "multi_user": False, "broadcast": False,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": False},
            "analytics": {"advanced": False},
        },
        "limits": {"order_quota": 0, "ai_conversations": 250, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "PRO_SCALE": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": True,
            "powertools": True, "affiliate": True,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": True, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 0, "ai_conversations": 500, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "ADS_PERFORMANCE": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": True,
            "powertools": True, "affiliate": True,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": True, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 0, "ai_conversations": 500, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "ENTERPRISE": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": True,
            "powertools": True, "affiliate": True,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": True, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 0, "ai_conversations": 0, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "ADS_PERF": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": False,
            "powertools": True, "affiliate": False,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": False, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 0, "ai_conversations": 500, "max_active_products": 0, "shipping_providers_max": 0},
    },
    "TEAM_SCALE": {
        "capabilities": {
            "catalog": True, "orders": True, "qris": True,
            "ai_bot": True, "shipping": True,
            "meta_capi": True, "multi_cs": True,
            "powertools": True, "affiliate": True,
            "single_page": True, "shipping_basic": True, "meta_pixel": True,
            "analytics_advanced": True, "multi_user": True, "broadcast": True,
            "storefront": {"single_page": True},
            "products": {"max_active": 0},
            "orders_detail": {"basic": True},
            "payment": {"qris": True},
            "checkout": {"digital": True, "physical": True},
            "shipping_detail": {"basic": True, "max_providers": 0},
            "tracking": {"meta": True, "capi": True},
            "analytics": {"advanced": True},
        },
        "limits": {"order_quota": 0, "ai_conversations": 1000, "max_active_products": 0, "shipping_providers_max": 0},
    },
}

_TENANT_PLAN_OVERRIDES: Dict[str, str] = {
    "onlineboost": "ADS_PERF",
    "growthplus": "ADS_PERF",
    "proscale": "ADS_PERF",
    "boontrack-career": "TEAM_SCALE",
}


def _static_context(
    tenant_id: str,
    plan_id: str,
    status: str = "FREE",
    business_type: BusinessType = "PHYSICAL",
    trial_ends_at: Optional[str] = None,
) -> TenantRuntimeContext:
    """Bangun TenantRuntimeContext dari preset statis (fallback)."""
    clean_plan = plan_id.upper().replace("-", "_")
    safe_plan = clean_plan if clean_plan in _PLAN_DEFAULTS else "FREE"
    defaults = _PLAN_DEFAULTS[safe_plan]
    return TenantRuntimeContext(
        tenant_id=tenant_id,
        business_type=business_type,
        plan=safe_plan,  # type: ignore[arg-type]
        status=status,
        trial_ends_at=trial_ends_at,
        capabilities=TenantCapabilities(**defaults["capabilities"]),
        limits=TenantLimits(**defaults["limits"]),
    )


# ---------------------------------------------------------------------------
# TenantContextResolver
# ---------------------------------------------------------------------------

class TenantContextResolver:
    """
    Resolver utama entitlement engine BoonTrack.

    Usage:
        ctx = await TenantContextResolver.resolve("toko-abc")
        if ctx.capabilities.ai_bot:
            # boleh pakai BoonPilot AI
    """

    @classmethod
    def register_plan_override(cls, tenant_slug: str, plan_id: str):
        """Registrasi plan override sementara (berguna untuk testing)."""
        _TENANT_PLAN_OVERRIDES[str(tenant_slug).strip().lower()] = plan_id.upper()

    @classmethod
    def clear_plan_overrides(cls):
        """Reset plan override kembali ke baseline default."""
        _TENANT_PLAN_OVERRIDES.clear()
        _TENANT_PLAN_OVERRIDES.update({
            "onlineboost": "ADS_PERF",
            "growthplus": "ADS_PERF",
            "proscale": "ADS_PERF",
            "boontrack-career": "TEAM_SCALE",
        })

    @staticmethod
    async def resolve(
        tenant_slug: str,
        supabase_client=None,
    ) -> TenantRuntimeContext:
        """
        Resolve runtime context untuk tenant_slug.

        1. Jika slug terdaftar di _TENANT_PLAN_OVERRIDES atau nama slug mengandung 'checkout_lite'/'checkout-lite',
           gunakan preset plan tersebut.
        2. Jika supabase_client tersedia, baca dari tabel `tenant_entitlements`
           + join `plan_entitlements` untuk capabilities.
        3. Fallback ke preset statis (FREE) jika record tidak ditemukan.
        """
        clean_slug = str(tenant_slug or "").strip().lower()
        if not clean_slug:
            logger.warning("[ENTITLEMENT] Empty tenant_slug -> fallback FREE")
            return _static_context("unknown", "FREE")

        # In-memory overrides & pattern matching
        if clean_slug in _TENANT_PLAN_OVERRIDES:
            return _static_context(clean_slug, _TENANT_PLAN_OVERRIDES[clean_slug])
        if "checkout_lite" in clean_slug or "checkout-lite" in clean_slug:
            return _static_context(clean_slug, "CHECKOUT_LITE")

        # Resolve supabase_client jika belum disediakan
        if supabase_client is None:
            try:
                from app.services.whatsapp_service import get_supabase
                supabase_client = get_supabase()
            except Exception:
                pass

        # Path 1: Single Source of Truth: Baca langsung dari tabel `tenants` di Supabase
        if supabase_client is not None:
            try:
                t_row = (
                    supabase_client
                    .from_("tenants")
                    .select("slug, tier, category, metadata")
                    .eq("slug", clean_slug)
                    .maybe_single()
                    .execute()
                )
                t_data = t_row.data if t_row else None
                if t_data:
                    raw_tier = str(t_data.get("tier") or (t_data.get("metadata") or {}).get("tier") or "FREE").strip().upper()
                    if raw_tier in ("CHECKOUT_LITE", "LITE"):
                        plan_id = "CHECKOUT_LITE"
                    elif raw_tier in ("SOLO_TRIAL", "TRIAL"):
                        plan_id = "SOLO_TRIAL"
                    elif raw_tier in ("SOLO", "STARTER"):
                        plan_id = "SOLO"
                    elif raw_tier in ("PRO_SCALE", "PRO"):
                        plan_id = "PRO_SCALE"
                    elif raw_tier in ("ADS_PERF", "ADS_PERFORMANCE"):
                        plan_id = "ADS_PERF"
                    elif raw_tier in ("TEAM_SCALE", "TEAM", "ENTERPRISE"):
                        plan_id = "TEAM_SCALE"
                    else:
                        plan_id = raw_tier if raw_tier in _PLAN_DEFAULTS else "FREE"

                    safe_plan = plan_id if plan_id in _PLAN_DEFAULTS else "FREE"
                    merged_caps = dict(_PLAN_DEFAULTS[safe_plan]["capabilities"])
                    meta_dict = t_data.get("metadata") or {}
                    is_bot_active_flag = meta_dict.get("is_bot_active", True)
                    if safe_plan != "CHECKOUT_LITE" and (is_bot_active_flag or safe_plan in ("PRO_SCALE", "SOLO", "ADS_PERF", "TEAM_SCALE", "SOLO_TRIAL")):
                        merged_caps["ai_bot"] = True

                    return TenantRuntimeContext(
                        tenant_id=clean_slug,
                        business_type="PHYSICAL",
                        plan=safe_plan,  # type: ignore[arg-type]
                        status="ACTIVE" if safe_plan != "FREE" else "FREE",
                        capabilities=TenantCapabilities(**merged_caps),
                        limits=TenantLimits(**_PLAN_DEFAULTS[safe_plan]["limits"]),
                    )
            except Exception as exc:
                logger.error(f"[ENTITLEMENT] DB error tenants untuk {clean_slug}: {exc}")

            try:
                row = (
                    supabase_client
                    .from_("tenant_entitlements")
                    .select(
                        "tenant_slug, plan_id, status, business_type, "
                        "trial_ends_at, order_quota_used, ai_conversations_used"
                    )
                    .eq("tenant_slug", clean_slug)
                    .maybe_single()
                    .execute()
                )
                data = row.data if row else None

                if data:
                    plan_id: str = data.get("plan_id", "FREE").upper()
                    status: str = data.get("status", "FREE")
                    business_type: BusinessType = data.get("business_type", "PHYSICAL")  # type: ignore
                    trial_ends_at: Optional[str] = data.get("trial_ends_at")

                    # Cek trial expired
                    if status == "TRIALING" and trial_ends_at:
                        try:
                            ends = datetime.fromisoformat(trial_ends_at.replace("Z", "+00:00"))
                            if ends < datetime.now(tz=timezone.utc):
                                status = "EXPIRED"
                                plan_id = "FREE"
                        except Exception:
                            pass

                    # Baca capabilities dari plan_entitlements
                    caps_row = (
                        supabase_client
                        .from_("plan_entitlements")
                        .select("feature_key, is_enabled")
                        .eq("plan_id", plan_id)
                        .execute()
                    )
                    caps_data = caps_row.data if caps_row else []

                    caps_dict: Dict[str, bool] = {}
                    for item in (caps_data or []):
                        caps_dict[item["feature_key"]] = bool(item.get("is_enabled", False))

                    # Merge dengan default agar field tidak hilang jika DB belum lengkap
                    safe_plan = plan_id if plan_id in _PLAN_DEFAULTS else "FREE"
                    merged_caps = {**_PLAN_DEFAULTS[safe_plan]["capabilities"], **caps_dict}
                    merged_limits = dict(_PLAN_DEFAULTS[safe_plan]["limits"])

                    return TenantRuntimeContext(
                        tenant_id=clean_slug,
                        business_type=business_type,
                        plan=safe_plan,  # type: ignore[arg-type]
                        status=status,
                        trial_ends_at=trial_ends_at,
                        capabilities=TenantCapabilities(**merged_caps),
                        limits=TenantLimits(**merged_limits),
                    )

            except Exception as exc:
                logger.error(f"[ENTITLEMENT] DB error untuk {clean_slug}: {exc} -> fallback statis")

        # Path 2: Fallback statis
        logger.info(f"[ENTITLEMENT] Fallback statis FREE untuk tenant: {clean_slug}")
        return _static_context(clean_slug, "FREE")

    @staticmethod
    def resolve_sync(
        tenant_slug: str,
        raw_data: Optional[Dict[str, Any]] = None,
    ) -> TenantRuntimeContext:
        """
        Versi synchronous (untuk konteks non-async seperti aiohttp middleware).
        Hanya menggunakan raw_data yang sudah diambil sebelumnya, atau fallback statis.
        """
        clean_slug = str(tenant_slug or "").strip().lower()

        if clean_slug in _TENANT_PLAN_OVERRIDES:
            return _static_context(clean_slug, _TENANT_PLAN_OVERRIDES[clean_slug])
        if "checkout_lite" in clean_slug or "checkout-lite" in clean_slug:
            return _static_context(clean_slug, "CHECKOUT_LITE")

        if raw_data:
            plan_id = str(raw_data.get("plan_id", "FREE")).upper()
            status = str(raw_data.get("status", "FREE"))
            business_type: BusinessType = raw_data.get("business_type", "PHYSICAL")  # type: ignore
            trial_ends_at = raw_data.get("trial_ends_at")
            return _static_context(clean_slug, plan_id, status, business_type, trial_ends_at)

        return _static_context(clean_slug, "FREE")

    @staticmethod
    def can_use(context: TenantRuntimeContext, feature_key: str) -> bool:
        """
        Guard helper: apakah tenant boleh menggunakan fitur ini?
        Mendukung flat key ('broadcast', 'ai_bot') dan dot-notation ('tracking.capi', 'analytics.advanced', 'storefront.single_page').
        """
        clean_key = str(feature_key or "").strip().lower()

        # Direct mapped checks for known features
        if clean_key == "broadcast":
            return bool(context.capabilities.broadcast)
        if clean_key in ("multi_user", "multi-user"):
            return bool(context.capabilities.multi_user)
        if clean_key in ("analytics.advanced", "analytics_advanced"):
            return bool(context.capabilities.analytics_advanced or (hasattr(context.capabilities, "analytics") and getattr(context.capabilities.analytics, "advanced", False)))
        if clean_key in ("tracking.capi", "meta_capi"):
            return bool(context.capabilities.meta_capi and (hasattr(context.capabilities, "tracking") and getattr(context.capabilities.tracking, "capi", False)))
        if clean_key in ("tracking.meta", "meta_pixel", "tracking.pixel"):
            return bool(context.capabilities.meta_pixel or (hasattr(context.capabilities, "tracking") and getattr(context.capabilities.tracking, "meta", False)))
        if clean_key in ("storefront.single_page", "single_page"):
            return bool(context.capabilities.single_page or (hasattr(context.capabilities, "storefront") and getattr(context.capabilities.storefront, "single_page", False)))
        if clean_key in ("shipping.basic", "shipping_basic"):
            return bool(context.capabilities.shipping_basic or (hasattr(context.capabilities, "shipping_detail") and getattr(context.capabilities.shipping_detail, "basic", False)))
        if clean_key in ("payment.qris", "qris"):
            return bool(context.capabilities.qris or (hasattr(context.capabilities, "payment") and getattr(context.capabilities.payment, "qris", False)))
        if clean_key == "checkout.digital":
            return bool(hasattr(context.capabilities, "checkout") and getattr(context.capabilities.checkout, "digital", False))
        if clean_key == "checkout.physical":
            return bool(hasattr(context.capabilities, "checkout") and getattr(context.capabilities.checkout, "physical", False))
        if clean_key == "orders.basic":
            return bool(context.capabilities.orders or (hasattr(context.capabilities, "orders_detail") and getattr(context.capabilities.orders_detail, "basic", False)))

        # Generic dot notation traversal
        if "." in feature_key:
            parts = feature_key.split(".")
            current: Any = context.capabilities
            for part in parts:
                if hasattr(current, part):
                    current = getattr(current, part)
                elif isinstance(current, dict) and part in current:
                    current = current[part]
                else:
                    return False
            return bool(current)

        return bool(getattr(context.capabilities, feature_key, False))

    @staticmethod
    def is_trial_active(context: TenantRuntimeContext) -> bool:
        """True jika tenant sedang dalam masa trial yang belum expired."""
        if context.status != "TRIALING":
            return False
        if not context.trial_ends_at:
            return True
        try:
            ends = datetime.fromisoformat(context.trial_ends_at.replace("Z", "+00:00"))
            return ends > datetime.now(tz=timezone.utc)
        except Exception:
            return False

    @staticmethod
    def is_quota_exceeded(context: TenantRuntimeContext, quota_type: str, used: int) -> bool:
        """
        Cek apakah kuota sudah habis.
        quota_type: 'order_quota' | 'ai_conversations'
        Kuota 0 = unlimited.
        """
        limit = getattr(context.limits, quota_type, 0)
        if limit == 0:
            return False  # unlimited
        return used >= limit


# Singleton instance
tenant_context_resolver = TenantContextResolver()


# ---------------------------------------------------------------------------
# Contract D: Free Forever Quota (5 Products) & ProductAccessState Evaluator
# ---------------------------------------------------------------------------

_FREE_QUOTA_PLANS = frozenset({"FREE", "SHOP_FREE_FOREVER", "FREE_FOREVER", "FREE_FOREVER_FALLBACK"})
_LITE_QUOTA_PLANS = frozenset({"CHECKOUT_LITE", "LITE"})


def get_plan_product_limit(
    plan_code: Optional[str],
    *,
    environ: Optional[Mapping[str, str]] = None,
) -> Optional[int]:
    """Return authoritative active product limit for a plan code, or None if unlimited."""
    clean = str(plan_code or "").strip().upper().replace("-", "_").replace(" ", "_")
    if not clean or clean in _FREE_QUOTA_PLANS:
        return get_free_forever_product_limit(environ)
    if clean in _LITE_QUOTA_PLANS:
        return 3
    return None


def is_product_persisted_active(product: Mapping[str, Any]) -> bool:
    """Return True if persisted product row counts as active (is_active = true)."""
    if product.get("is_active") is False:
        return False
    if product.get("archived") is True:
        return False
    if str(product.get("status") or "").strip().upper() == "ARCHIVED":
        return False
    return True


def _parse_product_sort_timestamp(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
    if val:
        try:
            s = str(val).strip()
            if s.endswith("Z"):
                s = s[:-1] + "+00:00"
            parsed = datetime.fromisoformat(s)
            return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
        except Exception:
            pass
    return datetime.max.replace(tzinfo=timezone.utc)


def _format_iso_utc(val: Any) -> Optional[str]:
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val.replace(tzinfo=timezone.utc) if val.tzinfo is None else val.astimezone(timezone.utc)
        return dt.isoformat()
    s = str(val).strip()
    return s or None


def evaluate_tenant_product_quota(
    *,
    tenant_slug: str,
    plan_code: str,
    products: Sequence[Mapping[str, Any]],
    canonical_tenant_id: Optional[str] = None,
    subscription_status: str = "ACTIVE",
    entitlement_source: str = "FREE_DEFAULT",
    now: Optional[datetime] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> TenantProductQuota:
    """Pure, strictly read-only Contract D evaluator (Zero Auto-Mutation).

    Deterministic order: created_at ASC, id ASC.
    Oldest N active products (N=5 for Free Forever) are projected ACTIVE (WITHIN_QUOTA);
    any excess active products are projected PAUSED (OVER_FREE_FOREVER_QUOTA).
    """
    current_utc = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    clean_slug = str(tenant_slug or "").strip().lower()
    clean_plan = str(plan_code or "SHOP_FREE_FOREVER").strip().upper()
    if clean_plan in ("FREE", "FREE_FOREVER", "FREE_FOREVER_FALLBACK"):
        normalized_plan = "SHOP_FREE_FOREVER"
    else:
        normalized_plan = clean_plan

    limit = get_plan_product_limit(normalized_plan, environ=environ)

    active_rows = [dict(p) for p in products if isinstance(p, Mapping) and is_product_persisted_active(p)]
    active_rows.sort(
        key=lambda row: (
            _parse_product_sort_timestamp(row.get("created_at")),
            str(row.get("id") or ""),
        )
    )

    persisted_count = len(active_rows)
    if limit is None:
        effective_count = persisted_count
        remaining_slots: Optional[int] = None
        can_create = True
        is_over = False
    else:
        effective_count = min(persisted_count, limit)
        remaining_slots = max(0, limit - persisted_count)
        can_create = remaining_slots > 0
        is_over = persisted_count > limit

    over_reason = (
        ProductAccessReason.OVER_FREE_FOREVER_QUOTA
        if normalized_plan == "SHOP_FREE_FOREVER"
        else ProductAccessReason.OVER_PLAN_QUOTA
    )

    items: List[ProductAccessState] = []
    for idx, row in enumerate(active_rows):
        within_quota = (limit is None) or (idx < limit)
        items.append(
            ProductAccessState(
                product_id=str(row.get("id") or row.get("slug") or f"idx-{idx + 1}"),
                slug=str(row.get("slug")) if row.get("slug") is not None else None,
                title=str(row.get("title") or row.get("name")) if (row.get("title") or row.get("name")) is not None else None,
                created_at=_format_iso_utc(row.get("created_at")),
                persisted_is_active=True,
                access_status=ProductAccessStatus.ACTIVE if within_quota else ProductAccessStatus.PAUSED,
                reason=ProductAccessReason.WITHIN_QUOTA if within_quota else over_reason,
                rank=idx + 1,
                can_edit=within_quota,
                can_mutate_stock=within_quota,
                can_archive_or_delete=True,
            )
        )

    return TenantProductQuota(
        canonical_tenant_id=canonical_tenant_id,
        tenant_slug=clean_slug,
        plan_code=normalized_plan,
        subscription_status=subscription_status,
        entitlement_source=entitlement_source,
        product_limit=limit,
        persisted_active_product_count=persisted_count,
        effective_active_product_count=effective_count,
        remaining_product_slots=remaining_slots,
        can_create_product=can_create,
        is_over_quota=is_over,
        effective_at=current_utc.isoformat(),
        items=items,
    )


def _load_products_for_quota(
    tenant_slug: str,
    *,
    canonical_tenant_id: Optional[str] = None,
    repository: Optional[Any] = None,
    supabase_client: Optional[Any] = None,
    allow_synthetic_fallback: bool = True,
) -> List[Dict[str, Any]]:
    """Read-only product loader across PostgreSQL, Supabase, and in-memory test registry.

    With ``allow_synthetic_fallback=False`` the in-memory registry (which may hold synthetic,
    process-local tenants) is never consulted; an unreachable authoritative source raises.
    """
    clean_slug = str(tenant_slug or "").strip().lower()

    # 1. PostgreSQL SaaSBillingRepository when available
    if supabase_client is None or repository is not None:
        try:
            if repository is None:
                from app.services.saas_billing_repository import SaaSBillingRepository
                repo = SaaSBillingRepository()
            else:
                repo = repository
            if hasattr(repo, "list_tenant_products_for_quota"):
                rows = repo.list_tenant_products_for_quota(
                    tenant_slug_or_id=clean_slug,
                    canonical_tenant_id=canonical_tenant_id,
                )
                if rows is not None:
                    return list(rows)
        except Exception as pg_exc:
            logger.warning(f"[QUOTA] PostgreSQL product lookup unavailable for '{clean_slug}': {pg_exc}")

    # 2. Supabase client
    sb = supabase_client
    if sb is None:
        try:
            from app.services.whatsapp_service import get_supabase
            sb = get_supabase()
        except Exception:
            sb = None

    if sb is not None:
        try:
            target_tid = canonical_tenant_id
            if not target_tid:
                t_res = sb.table("tenants").select("id").eq("slug", clean_slug).limit(1).execute()
                if t_res and t_res.data:
                    target_tid = str(t_res.data[0].get("id") or "")
            if target_tid:
                p_res = (
                    sb.table("products")
                    .select("id, slug, title, name, is_active, is_available, status, created_at")
                    .eq("tenant_id", target_tid)
                    .execute()
                )
                if p_res and p_res.data is not None:
                    return [dict(r) for r in p_res.data]
        except Exception as sb_exc:
            logger.debug(f"[QUOTA] Supabase product lookup note for '{clean_slug}': {sb_exc}")

    if not allow_synthetic_fallback:
        raise RuntimeError("BILLING_PRODUCT_LOOKUP_UNAVAILABLE")

    # 3. In-memory onboarding_service fallback (test fixtures & local runtime)
    try:
        from app.services.onboarding_service import onboarding_service
        prods = onboarding_service.get_tenant_products(clean_slug)
        if prods is not None:
            return [dict(p) for p in prods if isinstance(p, Mapping)]
    except Exception as mem_exc:
        logger.debug(f"[QUOTA] In-memory product lookup note for '{clean_slug}': {mem_exc}")

    return []


def get_tenant_product_quota(
    tenant_slug: str,
    *,
    now: Optional[datetime] = None,
    repository: Optional[Any] = None,
    supabase_client: Optional[Any] = None,
    products_override: Optional[Sequence[Mapping[str, Any]]] = None,
    subscription_state_override: Optional[Mapping[str, Any]] = None,
    allow_synthetic_fallback: bool = True,
) -> TenantProductQuota:
    """Authoritative read-only Contract D evaluator for a tenant's product quota & access states."""
    from app.core.subscription_guard import get_tenant_subscription_state

    sub_state = (
        dict(subscription_state_override)
        if subscription_state_override is not None
        else get_tenant_subscription_state(
            tenant_slug,
            now=now,
            repository=repository,
            supabase_client=supabase_client,
            allow_synthetic_fallback=allow_synthetic_fallback,
        )
    )
    resolved_slug = str(sub_state.get("tenant_slug") or sub_state.get("slug") or tenant_slug).strip().lower()
    canonical_tid = sub_state.get("canonical_tenant_id") or sub_state.get("tenant_id")
    effective_plan = str(sub_state.get("effective_plan_code") or "SHOP_FREE_FOREVER")

    if products_override is not None:
        products = list(products_override)
    else:
        products = _load_products_for_quota(
            resolved_slug,
            canonical_tenant_id=str(canonical_tid) if canonical_tid else None,
            repository=repository,
            supabase_client=supabase_client,
            allow_synthetic_fallback=allow_synthetic_fallback,
        )

    return evaluate_tenant_product_quota(
        tenant_slug=resolved_slug,
        plan_code=effective_plan,
        products=products,
        canonical_tenant_id=str(canonical_tid) if canonical_tid else None,
        subscription_status=str(sub_state.get("subscription_status") or "ACTIVE"),
        entitlement_source=str(sub_state.get("entitlement_source") or "FREE_DEFAULT"),
        now=now,
    )


_CONTENT_OR_STOCK_MUTATION_KEYS = frozenset({
    "title",
    "name",
    "slug",
    "price",
    "promo_price",
    "category",
    "description",
    "delivery_url",
    "asset_reference",
    "image",
    "images",
    "stock",
    "is_available",
    "product_type",
})


def is_archive_or_deactivate_only_mutation(updates: Optional[Mapping[str, Any]]) -> bool:
    """Return True if the mutation ONLY archives/deactivates a product (is_active=False)."""
    if not updates:
        return False
    is_deactivating = (
        updates.get("is_active") is False
        or str(updates.get("status") or "").strip().upper() == "ARCHIVED"
        or updates.get("archived") is True
    )
    if not is_deactivating:
        return False
    for key in _CONTENT_OR_STOCK_MUTATION_KEYS:
        if key in updates and updates[key] is not None:
            return False
    return True


def assert_product_mutation_allowed(
    tenant_slug: str,
    *,
    action: Literal["create", "update", "activate", "deduct_stock", "archive", "delete"],
    product_id: Optional[str] = None,
    updates: Optional[Mapping[str, Any]] = None,
    existing_product: Optional[Mapping[str, Any]] = None,
    now: Optional[datetime] = None,
    repository: Optional[Any] = None,
    supabase_client: Optional[Any] = None,
) -> TenantProductQuota:
    """Enforce Contract C + Contract D rules on product mutations.

    - Explicitly suspended/disabled tenants fail closed with HTTP 403 SUBSCRIPTION_REQUIRED.
    - Explicit delete or archive/deactivation (is_active=false) is ALWAYS allowed, even when
      over-quota on a PAUSED product, so merchants can reduce active products to <= 5.
    - Creating a new active product or activating an inactive product when remaining_product_slots == 0
      is rejected with HTTP 403 PRODUCT_QUOTA_EXCEEDED.
    - Editing content/price/slug or mutating stock on a PAUSED product while is_over_quota is
      rejected with HTTP 403 PRODUCT_PAUSED_BY_QUOTA.
    """
    from fastapi import HTTPException, status
    from app.core.subscription_guard import assert_tenant_mutation_allowed

    sub_state = assert_tenant_mutation_allowed(tenant_slug)
    quota = get_tenant_product_quota(
        tenant_slug,
        now=now,
        repository=repository,
        supabase_client=supabase_client,
        subscription_state_override=sub_state,
    )

    if action in ("archive", "delete"):
        return quota

    if action == "update" and is_archive_or_deactivate_only_mutation(updates):
        return quota

    if action == "create":
        if updates and updates.get("is_active") is False:
            return quota
        if not quota.can_create_product:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "PRODUCT_QUOTA_EXCEEDED",
                    "code": "PRODUCT_QUOTA_EXCEEDED",
                    "message": (
                        f"Batas produk aktif paket {quota.plan_code} ({quota.product_limit}) telah tercapai. "
                        "Hapus atau arsipkan produk aktif, atau upgrade paket untuk menambah produk baru."
                    ),
                    "plan_code": quota.plan_code,
                    "product_limit": quota.product_limit,
                    "persisted_active_product_count": quota.persisted_active_product_count,
                    "remaining_product_slots": quota.remaining_product_slots,
                },
            )
        return quota

    # Activation check: existing product was inactive and payload sets is_active=True
    if action == "activate" or (
        action == "update"
        and existing_product is not None
        and not is_product_persisted_active(existing_product)
        and bool(updates and updates.get("is_active") is True)
    ):
        if not quota.can_create_product:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "PRODUCT_QUOTA_EXCEEDED",
                    "code": "PRODUCT_QUOTA_EXCEEDED",
                    "message": (
                        f"Tidak dapat mengaktifkan produk karena batas paket {quota.plan_code} "
                        f"({quota.product_limit} produk aktif) telah penuh."
                    ),
                    "plan_code": quota.plan_code,
                    "product_limit": quota.product_limit,
                    "persisted_active_product_count": quota.persisted_active_product_count,
                    "remaining_product_slots": quota.remaining_product_slots,
                },
            )
        return quota

    # Update / stock mutation check on PAUSED product
    if product_id and quota.is_over_quota:
        clean_pid = str(product_id).strip()
        matched_item = next(
            (
                item
                for item in quota.items
                if item.product_id == clean_pid or (item.slug and item.slug == clean_pid)
            ),
            None,
        )
        if matched_item is not None and matched_item.access_status == ProductAccessStatus.PAUSED:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": "PRODUCT_PAUSED_BY_QUOTA",
                    "code": "PRODUCT_PAUSED_BY_QUOTA",
                    "message": (
                        "Produk ini berstatus PAUSED karena melebihi batas kuota Free Forever (5 produk aktif). "
                        "Mutasi konten, harga, aktivasi, dan stok ditolak. Anda dapat membaca, mengekspor, "
                        "mengarsipkan (is_active=false), menghapus produk, atau melakukan upgrade paket."
                    ),
                    "product_id": matched_item.product_id,
                    "access_status": matched_item.access_status.value,
                    "reason": matched_item.reason.value,
                    "plan_code": quota.plan_code,
                    "product_limit": quota.product_limit,
                },
            )

    return quota
