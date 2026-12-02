"""Core-owned SaaS catalog and deterministic server-side quote calculation.

Synchronized with SSOT 2 Desember 2026 & Canonical SKU Allowlist v1 (D-13).
Implements D-01..D-08 lifecycle, calendar-month Asia/Jakarta validity, Decimal
ROUND_HALF_UP rounding, second-precision proration, Bot Statis -> Bot Hybrid
upgrade, annual AI sub-cycle reset without carry-over, 24h rolling AI window,
hard ban on auto-overage, and D-12 WABA + Broadcast feature gate.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import os
from typing import Iterable, Mapping, Sequence
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.schemas.saas_billing import (
    BillingCadence,
    BillingItemKind,
    CatalogApprovalState,
    SaaSProduct,
    SaaSQuote,
    SaaSQuoteLine,
    SaaSQuoteLineRequest,
)

CATALOG_VERSION = "saas-billing.v1-2026-12-02"
CURRENCY = "IDR"
SAAS_BILLING_LIVE_ENABLED = False
TAX_POLICY_PENDING = "TAX_POLICY_PENDING"
META_TEMPLATE_BROADCAST_ENV_KEY = "META_TEMPLATE_BROADCAST_MODULE"
FEATURE_READY_VALUE = "FEATURE_READY"
JAKARTA_TZ = ZoneInfo("Asia/Jakarta")
ROLLING_AI_SESSION_WINDOW_HOURS = 24
QUOTE_TTL_SECONDS = 900

CANONICAL_SHOP_SKU_ALLOWLIST_V1: frozenset[str] = frozenset(
    {
        "SHOP-TIER-FREE-FOREVER",
        "SHOP-TIER-STARTER-M30",
        "SHOP-TIER-ADS-PERFORMANCE-M30",
        "SHOP-TIER-TEAM-SCALE-M30",
        "SHOP-TIER-STARTER-A12",
        "SHOP-TIER-ADS-PERFORMANCE-A12",
        "SHOP-TIER-TEAM-SCALE-A12",
        "SHOP-ADDON-DYNAMIC-QRIS-M30",
        "SHOP-ADDON-BOOKING-PRO-M30",
        "SHOP-ADDON-WABA-BROADCAST-M30",
        "SHOP-ADDON-BOT-STATIC-M30",
        "SHOP-ADDON-BOT-HYBRID-M30",
        "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
        "SHOP-ADDON-DOMAIN-WL-365",
        "SHOP-ADDON-RESELLER-50-M30",
    }
)


class CatalogError(ValueError):
    """Safe, stable catalog/quote/lifecycle error."""

    def __init__(self, code: str, message: str | None = None):
        self.code = code
        super().__init__(message or code)


def quantize_idr(value: Decimal) -> int:
    """Round monetary amount using Decimal ROUND_HALF_UP to Rp 1."""
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def add_calendar_months_jakarta_utc(start_utc: datetime, months: int) -> datetime:
    """Add N calendar months in Asia/Jakarta timezone and return UTC datetime."""
    if isinstance(months, bool) or not isinstance(months, int) or months < 0:
        raise CatalogError("BILLING_VALIDITY_MONTHS_INVALID")
    utc_dt = _ensure_utc(start_utc)
    jakarta_dt = utc_dt.astimezone(JAKARTA_TZ)
    total_months = (jakarta_dt.year * 12 + (jakarta_dt.month - 1)) + months
    target_year, month_zero = divmod(total_months, 12)
    target_month = month_zero + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    target_day = min(jakarta_dt.day, max_day)
    target_jakarta = jakarta_dt.replace(year=target_year, month=target_month, day=target_day)
    return target_jakarta.astimezone(timezone.utc)


def is_waba_broadcast_feature_ready(environ: Mapping[str, str] | None = None) -> bool:
    """Return True only when META_TEMPLATE_BROADCAST_MODULE == FEATURE_READY (D-12)."""
    env = environ if environ is not None else os.environ
    return str(env.get(META_TEMPLATE_BROADCAST_ENV_KEY, "")).strip().upper() == FEATURE_READY_VALUE


@dataclass(frozen=True)
class CatalogEntry:
    product: SaaSProduct
    sku: str
    display_name: str
    item_kind: BillingItemKind
    approval_state: CatalogApprovalState
    cadence: BillingCadence
    amount_idr: int | None
    entitlement_key: str
    credit_units: int = 0
    credit_validity_months: int | None = None
    sellable: bool = True
    dependency_keys: tuple[str, ...] = ()
    entitlement_validity_days: int | None = None
    validity_months: int | None = None
    ai_session_quota: int = 0
    tier_rank: int | None = None
    is_default_checkout: bool = False
    campaign_key: str | None = None
    included_addon_skus: tuple[str, ...] = ()
    cs_seat_limit: int | None = None
    max_per_account: int | None = None
    feature_gate: str | None = None


@dataclass(frozen=True)
class TaxPolicy:
    """Explicit tax policy. Pending is the safe default when called without policy."""

    status: str = "PENDING"
    mode: str | None = None  # EXCLUSIVE or INCLUSIVE
    rate_bps: int | None = None
    policy_id: str | None = None

    @classmethod
    def pending(cls) -> "TaxPolicy":
        return cls()

    @classmethod
    def default_exempt(cls) -> "TaxPolicy":
        return cls(
            status="APPROVED",
            mode="EXCLUSIVE",
            rate_bps=0,
            policy_id="SAAS-BILLING-TAX-V1-EXEMPT-0BPS",
        )

    def calculate(self, subtotal_idr: int) -> tuple[int | None, int | None]:
        if self.status.upper() != "APPROVED":
            return None, None
        mode = str(self.mode or "").upper()
        if mode not in {"EXCLUSIVE", "INCLUSIVE"}:
            raise CatalogError("BILLING_TAX_POLICY_INVALID")
        if self.rate_bps is None or isinstance(self.rate_bps, bool) or self.rate_bps < 0:
            raise CatalogError("BILLING_TAX_POLICY_INVALID")
        if not self.policy_id:
            raise CatalogError("BILLING_TAX_POLICY_INVALID")

        rate = Decimal(self.rate_bps) / Decimal(10000)
        amount = Decimal(subtotal_idr)
        if mode == "EXCLUSIVE":
            tax = quantize_idr(amount * rate)
            return tax, subtotal_idr + tax

        denominator = Decimal(1) + rate
        tax = quantize_idr(amount * rate / denominator)
        return tax, subtotal_idr


def get_runtime_tax_policy(environ: Mapping[str, str] | None = None) -> TaxPolicy:
    """Resolve active runtime tax policy for SaaS billing endpoints."""
    env = environ if environ is not None else os.environ
    raw_status = str(env.get("SAAS_BILLING_TAX_POLICY_STATUS", "APPROVED")).strip().upper()
    if raw_status == "PENDING":
        return TaxPolicy.pending()
    mode = str(env.get("SAAS_BILLING_TAX_MODE", "EXCLUSIVE")).strip().upper()
    raw_rate = str(env.get("SAAS_BILLING_TAX_RATE_BPS", "0")).strip()
    try:
        rate_bps = int(raw_rate)
    except ValueError as exc:
        raise CatalogError("BILLING_TAX_POLICY_INVALID") from exc
    policy_id = str(env.get("SAAS_BILLING_TAX_POLICY_ID", "SAAS-BILLING-TAX-V1-EXEMPT-0BPS")).strip()
    return TaxPolicy(status=raw_status, mode=mode, rate_bps=rate_bps, policy_id=policy_id)


# SSOT 2 Desember 2026 — Canonical 15-SKU Shop Allowlist v1 (D-13) + Studio Catalog.
CATALOG: tuple[CatalogEntry, ...] = (
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-FREE-FOREVER",
        display_name="Shop Free Forever",
        item_kind=BillingItemKind.BASE_TIER,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.FREE,
        amount_idr=0,
        entitlement_key="SHOP_TIER_FREE_FOREVER",
        ai_session_quota=0,
        tier_rank=0,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-STARTER-M30",
        display_name="Starter (30 Hari)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=99000,
        entitlement_key="SHOP_TIER_STARTER",
        entitlement_validity_days=30,
        ai_session_quota=0,
        tier_rank=1,
        sellable=True,
        included_addon_skus=(),
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-ADS-PERFORMANCE-M30",
        display_name="Ads Performance (30 Hari)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=299000,
        entitlement_key="SHOP_TIER_ADS_PERFORMANCE",
        entitlement_validity_days=30,
        ai_session_quota=300,
        tier_rank=2,
        sellable=True,
        included_addon_skus=("SHOP-ADDON-DYNAMIC-QRIS-M30",),
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-TEAM-SCALE-M30",
        display_name="Team Scale (30 Hari)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=499000,
        entitlement_key="SHOP_TIER_TEAM_SCALE",
        entitlement_validity_days=30,
        ai_session_quota=600,
        tier_rank=3,
        sellable=True,
        included_addon_skus=(
            "SHOP-ADDON-DYNAMIC-QRIS-M30",
            "SHOP-ADDON-BOOKING-PRO-M30",
            "SHOP-ADDON-DOMAIN-WL-365",
            "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
        ),
        cs_seat_limit=10,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-STARTER-A12",
        display_name="Starter (12 Bulan)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=1188000,
        entitlement_key="SHOP_TIER_STARTER",
        validity_months=12,
        ai_session_quota=0,
        tier_rank=1,
        sellable=True,
        included_addon_skus=(),
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-ADS-PERFORMANCE-A12",
        display_name="Ads Performance (12 Bulan)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=3588000,
        entitlement_key="SHOP_TIER_ADS_PERFORMANCE",
        validity_months=12,
        ai_session_quota=300,
        tier_rank=2,
        sellable=True,
        included_addon_skus=("SHOP-ADDON-DYNAMIC-QRIS-M30",),
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TIER-TEAM-SCALE-A12",
        display_name="Team Scale (12 Bulan)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=5988000,
        entitlement_key="SHOP_TIER_TEAM_SCALE",
        validity_months=12,
        ai_session_quota=600,
        tier_rank=3,
        sellable=True,
        included_addon_skus=(
            "SHOP-ADDON-DYNAMIC-QRIS-M30",
            "SHOP-ADDON-BOOKING-PRO-M30",
            "SHOP-ADDON-DOMAIN-WL-365",
            "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
        ),
        cs_seat_limit=10,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-DYNAMIC-QRIS-M30",
        display_name="Dynamic QRIS (30 Hari)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=39000,
        entitlement_key="SHOP_ADDON_DYNAMIC_QRIS",
        entitlement_validity_days=30,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-BOOKING-PRO-M30",
        display_name="Booking Pro (30 Hari)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=79000,
        entitlement_key="SHOP_ADDON_BOOKING_PRO",
        entitlement_validity_days=30,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-WABA-BROADCAST-M30",
        display_name="WABA + Broadcast — Meta fees billed separately",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=149000,
        entitlement_key="SHOP_ADDON_WABA_BROADCAST",
        entitlement_validity_days=30,
        sellable=True,
        dependency_keys=("META_FEES_PASS_THROUGH", "META_TEMPLATE_BROADCAST_MODULE"),
        feature_gate=META_TEMPLATE_BROADCAST_ENV_KEY,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-BOT-STATIC-M30",
        display_name="Bot Statis (30 Hari)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=49000,
        entitlement_key="SHOP_ADDON_BOT_STATIC",
        entitlement_validity_days=30,
        ai_session_quota=0,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-BOT-HYBRID-M30",
        display_name="Bot Hybrid (30 Hari — 100 Sesi AI)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=99000,
        entitlement_key="SHOP_ADDON_BOT_HYBRID",
        entitlement_validity_days=30,
        ai_session_quota=100,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
        display_name="Template Frontpage Premium (Lifetime)",
        item_kind=BillingItemKind.LIFETIME_LICENSE,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.LIFETIME,
        amount_idr=149000,
        entitlement_key="SHOP_TEMPLATE_FRONTPAGE_PREMIUM",
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-DOMAIN-WL-365",
        display_name="Custom Domain White-Label (365 Hari)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=149000,
        entitlement_key="SHOP_ADDON_DOMAIN_WL",
        entitlement_validity_days=365,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.SHOP,
        sku="SHOP-ADDON-RESELLER-50-M30",
        display_name="Extra Reseller +50 (30 Hari, Maks 1/Akun)",
        item_kind=BillingItemKind.STANDALONE_ADDON,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=49000,
        entitlement_key="SHOP_ADDON_RESELLER_50",
        entitlement_validity_days=30,
        max_per_account=1,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.STUDIO,
        sku="STUDIO-MONTHLY-29K",
        display_name="Studio Monthly — 25 credits",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.MONTHLY,
        amount_idr=29000,
        entitlement_key="STUDIO_CREDITS",
        credit_units=25,
        entitlement_validity_days=30,
        sellable=True,
    ),
    CatalogEntry(
        product=SaaSProduct.STUDIO,
        sku="STUDIO-ANNUAL-99K",
        display_name="Studio Annual — 100 credits (default checkout)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=99000,
        entitlement_key="STUDIO_CREDITS",
        credit_units=100,
        entitlement_validity_days=365,
        sellable=True,
        is_default_checkout=True,
    ),
    CatalogEntry(
        product=SaaSProduct.STUDIO,
        sku="STUDIO-ANNUAL-299K",
        display_name="Studio Annual — 500 credits (OnlineBoost Campaign)",
        item_kind=BillingItemKind.SUBSCRIPTION,
        approval_state=CatalogApprovalState.APPROVED,
        cadence=BillingCadence.ANNUAL,
        amount_idr=299000,
        entitlement_key="STUDIO_CREDITS",
        credit_units=500,
        entitlement_validity_days=365,
        sellable=True,
        campaign_key="ONLINEBOOST_CAMPAIGN",
    ),
)

_CATALOG_BY_KEY: Mapping[tuple[SaaSProduct, str], CatalogEntry] = {
    (entry.product, entry.sku): entry for entry in CATALOG
}


def get_catalog(product: SaaSProduct) -> tuple[CatalogEntry, ...]:
    """Return the Core catalog entries for one product; no cross-product rows."""
    return tuple(entry for entry in CATALOG if entry.product == product)


def get_catalog_entry(product: SaaSProduct, sku: str) -> CatalogEntry:
    normalized_sku = str(sku or "").strip().upper()
    if product == SaaSProduct.SHOP and normalized_sku not in CANONICAL_SHOP_SKU_ALLOWLIST_V1:
        raise CatalogError("BILLING_SKU_NOT_FOUND")
    entry = _CATALOG_BY_KEY.get((product, normalized_sku))
    if entry is None:
        raise CatalogError("BILLING_SKU_NOT_FOUND")
    return entry


def compute_entitlement_period(
    entry: CatalogEntry,
    start_utc: datetime,
) -> tuple[datetime, datetime | None]:
    """Compute (valid_from_utc, valid_until_utc) per D-01..D-08."""
    start = _ensure_utc(start_utc)
    if entry.validity_months is not None:
        return start, add_calendar_months_jakarta_utc(start, entry.validity_months)
    if entry.entitlement_validity_days is not None:
        return start, start + timedelta(days=entry.entitlement_validity_days)
    return start, None


def compute_annual_subcycle_windows(
    start_utc: datetime,
    months: int = 12,
) -> list[tuple[int, datetime, datetime]]:
    """Return 12 monthly Asia/Jakarta sub-cycle windows expressed in UTC."""
    start = _ensure_utc(start_utc)
    windows: list[tuple[int, datetime, datetime]] = []
    for index in range(months):
        sub_start = add_calendar_months_jakarta_utc(start, index)
        sub_end = add_calendar_months_jakarta_utc(start, index + 1)
        windows.append((index + 1, sub_start, sub_end))
    return windows


def evaluate_ai_session_quota(
    *,
    cycle_quota: int,
    used_in_current_subcycle: int,
    active_session_started_at: datetime | None = None,
    now_utc: datetime | None = None,
    previous_subcycle_unused: int = 0,
) -> dict[str, object]:
    """Evaluate AI session usage under D-07/D-08 rules.

    - Annual plans reset quota per monthly sub-cycle with zero carry-over.
    - Each session stays open for a rolling 24-hour window.
    - Auto-overage is strictly banned (fail-closed when quota exhausted).
    """
    _ = previous_subcycle_unused  # Carry-over is strictly prohibited (always 0).
    now = _ensure_utc(now_utc or datetime.now(timezone.utc))
    if isinstance(cycle_quota, bool) or not isinstance(cycle_quota, int) or cycle_quota < 0:
        raise CatalogError("BILLING_QUOTA_INVALID")
    if isinstance(used_in_current_subcycle, bool) or not isinstance(used_in_current_subcycle, int) or used_in_current_subcycle < 0:
        raise CatalogError("BILLING_QUOTA_USAGE_INVALID")

    if active_session_started_at is not None:
        started = _ensure_utc(active_session_started_at)
        window_end = started + timedelta(hours=ROLLING_AI_SESSION_WINDOW_HOURS)
        if started <= now < window_end:
            return {
                "allowed": True,
                "consumed_new_session": False,
                "session_window_active": True,
                "session_window_expires_at": window_end.isoformat(),
                "carry_over_applied": 0,
                "remaining_sessions": max(0, cycle_quota - used_in_current_subcycle),
                "auto_overage_allowed": False,
                "overage_charged": False,
            }

    if used_in_current_subcycle >= cycle_quota:
        raise CatalogError("AI_AUTO_OVERAGE_FORBIDDEN")

    new_window_end = now + timedelta(hours=ROLLING_AI_SESSION_WINDOW_HOURS)
    return {
        "allowed": True,
        "consumed_new_session": True,
        "session_window_active": True,
        "session_window_expires_at": new_window_end.isoformat(),
        "carry_over_applied": 0,
        "remaining_sessions": max(0, cycle_quota - (used_in_current_subcycle + 1)),
        "auto_overage_allowed": False,
        "overage_charged": False,
    }


def calculate_shop_upgrade_proration(
    *,
    current_sku: str,
    target_sku: str,
    current_period_start_utc: datetime,
    current_period_end_utc: datetime,
    now_utc: datetime | None = None,
) -> dict[str, object]:
    """Calculate second-precision upgrade proration (D-02..D-06).

    - Rejects cross-cadence transitions with UNSUPPORTED_CADENCE_TRANSITION.
    - Supports M30 -> M30 tier upgrades (preserving period_end).
    - Supports Bot Statis -> Bot Hybrid upgrade (new 30-day cycle with 100 AI sessions,
      second-precision remaining credit from Bot Statis, and atomic closure flag).
    """
    current_entry = get_catalog_entry(SaaSProduct.SHOP, current_sku)
    target_entry = get_catalog_entry(SaaSProduct.SHOP, target_sku)

    if current_entry.cadence != target_entry.cadence:
        raise CatalogError("UNSUPPORTED_CADENCE_TRANSITION")

    now = _ensure_utc(now_utc or datetime.now(timezone.utc))
    start = _ensure_utc(current_period_start_utc)
    end = _ensure_utc(current_period_end_utc)
    if end <= start:
        raise CatalogError("BILLING_CYCLE_BOUNDS_INVALID")

    total_seconds = max(1, int((end - start).total_seconds()))
    remaining_seconds = max(0, int((end - now).total_seconds()))

    if current_entry.sku == "SHOP-ADDON-BOT-STATIC-M30" and target_entry.sku == "SHOP-ADDON-BOT-HYBRID-M30":
        old_price = int(current_entry.amount_idr or 0)
        new_price = int(target_entry.amount_idr or 0)
        credit_idr = quantize_idr(
            Decimal(old_price) * Decimal(remaining_seconds) / Decimal(total_seconds)
        )
        payable_idr = max(0, new_price - credit_idr)
        new_end = now + timedelta(days=30)
        return {
            "upgrade_kind": "BOT_STATIC_TO_HYBRID",
            "current_sku": current_entry.sku,
            "target_sku": target_entry.sku,
            "remaining_seconds": remaining_seconds,
            "total_seconds": total_seconds,
            "credit_idr": credit_idr,
            "new_cycle_price_idr": new_price,
            "payable_idr": payable_idr,
            "new_period_start": now.isoformat(),
            "new_period_end": new_end.isoformat(),
            "ai_session_quota": target_entry.ai_session_quota,
            "close_prior_entitlement_sku": current_entry.sku,
        }

    if (
        current_entry.item_kind != BillingItemKind.SUBSCRIPTION
        or target_entry.item_kind != BillingItemKind.SUBSCRIPTION
        or current_entry.cadence != BillingCadence.MONTHLY
    ):
        raise CatalogError("UNSUPPORTED_UPGRADE_PATH")

    current_rank = current_entry.tier_rank or 0
    target_rank = target_entry.tier_rank or 0
    if target_rank <= current_rank:
        raise CatalogError("BILLING_DOWNGRADE_NOT_SUPPORTED")

    old_price = int(current_entry.amount_idr or 0)
    new_price = int(target_entry.amount_idr or 0)
    credit_idr = quantize_idr(
        Decimal(old_price) * Decimal(remaining_seconds) / Decimal(total_seconds)
    )
    new_cost_idr = quantize_idr(
        Decimal(new_price) * Decimal(remaining_seconds) / Decimal(total_seconds)
    )
    payable_idr = max(0, new_cost_idr - credit_idr)
    return {
        "upgrade_kind": "M30_TIER_UPGRADE",
        "current_sku": current_entry.sku,
        "target_sku": target_entry.sku,
        "remaining_seconds": remaining_seconds,
        "total_seconds": total_seconds,
        "credit_idr": credit_idr,
        "new_tier_prorated_cost_idr": new_cost_idr,
        "payable_idr": payable_idr,
        "new_period_start": now.isoformat(),
        "new_period_end": end.isoformat(),
        "ai_session_quota": target_entry.ai_session_quota,
        "close_prior_entitlement_sku": current_entry.sku,
    }


def quote_catalog_items(
    *,
    product: SaaSProduct,
    items: Sequence[SaaSQuoteLineRequest],
    catalog_version: str | None = None,
    tax_policy: TaxPolicy | None = None,
    environ: Mapping[str, str] | None = None,
    affiliate_id: str | None = None,
    am_id: str | None = None,
) -> SaaSQuote:
    """Create a server-calculated quote. Does not create an intent or contact a PSP."""
    if catalog_version and catalog_version != CATALOG_VERSION:
        raise CatalogError("BILLING_CATALOG_VERSION_UNAVAILABLE")
    if not items:
        raise CatalogError("BILLING_ITEMS_REQUIRED")

    tax_policy = tax_policy or TaxPolicy.pending()
    lines: list[SaaSQuoteLine] = []
    subtotal = 0
    contains_free_base = False
    seen_entitlement_keys: set[str] = set()
    included_skus_in_quote: set[str] = set()
    selected_skus: list[str] = []
    base_tier_count = 0

    for item in items:
        entry = get_catalog_entry(product, item.sku)
        if entry.approval_state != CatalogApprovalState.APPROVED or not entry.sellable:
            raise CatalogError("BILLING_SKU_NOT_SELLABLE")
        if entry.feature_gate == META_TEMPLATE_BROADCAST_ENV_KEY and not is_waba_broadcast_feature_ready(environ):
            raise CatalogError("BILLING_FEATURE_NOT_READY")
        if entry.amount_idr is None:
            raise CatalogError("BILLING_SKU_NOT_SELLABLE")
        if item.quantity < 1 or item.quantity > 20:
            raise CatalogError("BILLING_QUANTITY_INVALID")
        if entry.max_per_account is not None and item.quantity > entry.max_per_account:
            raise CatalogError("BILLING_SKU_MAX_PER_ACCOUNT_EXCEEDED")

        if entry.entitlement_key in seen_entitlement_keys:
            raise CatalogError("BILLING_DUPLICATE_ENTITLEMENT")
        seen_entitlement_keys.add(entry.entitlement_key)

        if product == SaaSProduct.SHOP and entry.item_kind in {
            BillingItemKind.BASE_TIER,
            BillingItemKind.SUBSCRIPTION,
        }:
            base_tier_count += 1
            if base_tier_count > 1:
                raise CatalogError("BILLING_MULTIPLE_BASE_TIERS_FORBIDDEN")

        selected_skus.append(entry.sku)
        included_skus_in_quote.update(entry.included_addon_skus)

        line_amount = entry.amount_idr * item.quantity
        subtotal += line_amount
        contains_free_base = contains_free_base or (
            entry.cadence == BillingCadence.FREE and line_amount == 0
        )
        lines.append(
            SaaSQuoteLine(
                sku=entry.sku,
                item_kind=entry.item_kind,
                cadence=entry.cadence,
                quantity=item.quantity,
                unit_amount_idr=entry.amount_idr,
                line_amount_idr=line_amount,
                entitlement_key=entry.entitlement_key,
                credit_units=entry.credit_units * item.quantity,
                credit_validity_months=entry.credit_validity_months,
                entitlement_validity_days=entry.entitlement_validity_days,
                ai_session_quota=entry.ai_session_quota,
                validity_months=entry.validity_months,
                included_addon_skus=entry.included_addon_skus,
                max_per_account=entry.max_per_account,
            )
        )

    if contains_free_base and len(lines) > 1:
        raise CatalogError("BILLING_FREE_TIER_COMBINATION_FORBIDDEN")

    for sku in selected_skus:
        if sku in included_skus_in_quote:
            raise CatalogError("BILLING_DUPLICATE_INCLUDED_ENTITLEMENT")

    tax_amount, total = tax_policy.calculate(subtotal)
    tax_approved = tax_policy.status.upper() == "APPROVED"
    payment_allowed = subtotal > 0 and tax_approved and not contains_free_base
    quote_status = (
        "FREE_ENTITLEMENT"
        if contains_free_base
        else ("READY_FOR_PAYMENT_INTENT" if payment_allowed else TAX_POLICY_PENDING)
    )
    expires_at = (datetime.now(timezone.utc) + timedelta(seconds=QUOTE_TTL_SECONDS)).isoformat()

    return SaaSQuote(
        quote_id=f"sq_{uuid4().hex}",
        product=product,
        catalog_version=CATALOG_VERSION,
        currency=CURRENCY,
        lines=tuple(lines),
        subtotal_idr=subtotal,
        tax_status="APPROVED" if tax_approved else TAX_POLICY_PENDING,
        tax_amount_idr=tax_amount,
        total_idr=total,
        quote_status=quote_status,
        payment_intent_allowed=payment_allowed,
        tax_policy_id=tax_policy.policy_id if tax_approved else None,
        expires_at=expires_at,
        affiliate_id=affiliate_id,
        am_id=am_id,
    )
