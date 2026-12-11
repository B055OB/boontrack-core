"""app/core/billing_pricing_ssot.py
Centralized Single Source of Truth (SSOT) for SaaS Billing Pricing & Top-Up Catalogs.

Used by:
- app.services.subscription_service (PLAN_PRICING / TIER_PRICING)
- app.services.billing_service (TIER_MONTHLY_PRICING)
- app.routes.billing_routes (TOPUP_PACKAGE_CATALOG_SSOT)
"""

from typing import Dict, TypedDict


class TopupPackageSpec(TypedDict):
    sessions: int
    amount: int


CANONICAL_TIER_MONTHLY_PRICING_IDR: Dict[str, int] = {
    "FREE": 0,
    "TRIAL": 0,
    "SOLO_TRIAL": 0,
    "FREE_FOREVER": 0,
    "CHECKOUT_LITE": 0,
    "CHECKOUTLITE": 0,
    "LITE": 0,
    "STARTER": 99000,
    "SOLO": 99000,
    "GROWTH": 99000,
    "PRO_SCALE": 299000,
    "PROSCALE": 299000,
    "ADS_PERFORMANCE": 299000,
    "ADS_PERF": 299000,
    "GROWTH_TRACKING": 299000,
    "TEAM_SCALE": 499000,
    "ENTERPRISE": 499000,
    "SCALE": 499000,
}

PLAN_PRICING_LOWER: Dict[str, int] = {
    k.lower(): v for k, v in CANONICAL_TIER_MONTHLY_PRICING_IDR.items()
}

TOPUP_PACKAGE_CATALOG_SSOT: Dict[str, TopupPackageSpec] = {
    "topup_100": {"sessions": 100, "amount": 49000},
    "topup_250": {"sessions": 250, "amount": 99000},
}
