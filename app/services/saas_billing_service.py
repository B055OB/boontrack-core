"""app/services/saas_billing_service.py

BoonTrack Core - Single Financial Authority for SaaS Billing (Gate 2 - Opsi 2).

Responsibilities:
- Authoritative SSOT catalog pricing (gross_amount), D-06/D-07 proration, and explicit
  separation of invoice_amount vs unique_code. Client-supplied amount is NEVER trusted.
- Fail-closed Class 1 affiliate identity verification (G2-02): NULL/missing record,
  unverified bank (is_bank_verified is not True), or non-approved screening_status NEVER
  resolves to VERIFIED_CLASS1. Strictly ZERO commission accrual / ZERO payout writes.
- Durable pre-provider invoice reservation (PENDING_PROVIDER) prior to Xendit /v2/invoices,
  with safe PENDING_PROVIDER reconciliation/recovery without duplicate invoice creation.
- Constant-time Xendit webhook verification (x-callback-token or HMAC-SHA256) and atomic
  idempotent settlement exclusively via Postgres RPC `fn_settle_saas_billing_webhook`.
- Non-2xx fail-closed response on DB/RPC failures so Xendit retries without losing events.
- Stage 3 Billing Hold guard (fail-closed by default whenever SAAS_BILLING_STAGE3_HOLD != 'false').
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from typing import Any, Callable, Dict, Optional, Tuple
from urllib.parse import quote

import httpx

logger = logging.getLogger("SAAS_BILLING_SERVICE")

WIB_TZ = timezone(timedelta(hours=7))

STAGE3_BILLING_HOLD_ERROR_CODE = "BILLING_STAGE3_HOLD"
SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE = "SAAS_BILLING_WEBHOOK_STAGE3_HOLD"
SAAS_BILLING_LEGACY_WEBHOOK_RETIRED_CODE = "SAAS_BILLING_LEGACY_WEBHOOK_RETIRED"
STAGE3_BILLING_HOLD_MESSAGE = (
    "Transaksi dan aktivasi billing SaaS saat ini sedang ditahan (Stage 3 Billing Hold). "
    "Pembayaran otomatis belum diaktifkan."
)

UUID_REGEX = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

SEMIANNUAL_DISCOUNT_MULTIPLIER = 0.9

TIER_RANK: Dict[str, int] = {
    "CHECKOUT_LITE": 0,
    "FREE_FOREVER": 0,
    "STARTER": 1,
    "PRO_SCALE": 2,
    "ENTERPRISE": 3,
}

SETTLED_WEBHOOK_STATUSES = frozenset({
    "PAID",
    "SETTLED",
    "SETTLEMENT",
    "SUCCEEDED",
    "SUCCESS",
    "COMPLETED",
})

NON_SETTLED_WEBHOOK_STATUSES = frozenset({
    "PENDING",
    "UNPAID",
    "EXPIRED",
    "FAILED",
    "CANCELLED",
    "CANCELED",
    "VOID",
})

SAAS_EXTERNAL_ID_PREFIXES = ("SUB-", "SAAS-", "INV-SAAS-", "BT-SAAS-", "ADDON-")

# G2-02 Strict Fail-Closed Allowlists
ALLOWED_ACTIVE_AFFILIATE_STATUSES = frozenset({"active", "approved"})
ALLOWED_CLASS1_SCREENING_STATUSES = frozenset({"APPROVED", "VERIFIED", "PASSED", "CLEAR"})
REJECTED_SCREENING_STATUSES = frozenset({"REJECTED", "SUSPENDED", "FAILED", "BLOCKED"})


def is_stage3_billing_hold_active() -> bool:
    """Fail-closed Stage 3 Billing Hold guard (active unless explicitly set to 'false')."""
    return str(os.environ.get("SAAS_BILLING_STAGE3_HOLD", "")).strip().lower() != "false"


def is_non_waba_enabled() -> bool:
    """Fail-closed Non-WABA release gate (disabled unless explicitly 'true')."""
    return str(os.environ.get("WHATSAPP_NON_WABA_ENABLED", "")).strip().lower() == "true"


def is_valid_uuid(raw: Any) -> bool:
    return isinstance(raw, str) and bool(UUID_REGEX.match(raw.strip()))


def format_wib_iso(dt: Optional[datetime] = None) -> str:
    cur = dt or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)
    return cur.astimezone(WIB_TZ).isoformat()


def _sanitize_code_token(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[^a-z0-9_-]", "", raw.strip().lower())
    if 2 <= len(cleaned) <= 64:
        return cleaned
    return None


def _resolve_duration_months(duration_months: Optional[int], billing_cycle: Optional[str]) -> int:
    norm_cycle = str(billing_cycle or "").strip().lower()
    if duration_months == 12 or norm_cycle in ("annual", "yearly"):
        return 12
    if duration_months == 6 or norm_cycle == "semiannual":
        return 6
    return 1


def _format_xendit_phone(raw_phone: Optional[str]) -> Optional[str]:
    clean = re.sub(r"[^0-9]", "", str(raw_phone or ""))
    if not clean:
        return None
    if clean.startswith("62"):
        return f"+{clean}"
    if clean.startswith("0"):
        return f"+62{clean[1:]}"
    return f"+{clean}"


def _extract_qr_string_from_xendit_response(xendit_data: Dict[str, Any]) -> Optional[str]:
    if not isinstance(xendit_data, dict):
        return None
    nested = xendit_data.get("data") if isinstance(xendit_data.get("data"), dict) else {}
    for candidate in (
        xendit_data.get("qr_string"),
        xendit_data.get("qr_content"),
        nested.get("qr_string"),
        nested.get("qr_content"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()

    qr_codes = xendit_data.get("available_qr_codes")
    if isinstance(qr_codes, list):
        for entry in qr_codes:
            if not isinstance(entry, dict):
                continue
            for field in ("qr_string", "qr_content"):
                val = entry.get(field)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


@dataclass(frozen=True)
class TierCatalogEntry:
    shop_plan_id: str
    canonical_tier: str
    display_name: str
    monthly_idr: int
    semiannual_idr: int
    annual_idr: int
    commission_eligible: bool


@dataclass(frozen=True)
class AddonCatalogEntry:
    ui_sku: str
    canonical_sku: str
    display_name: str
    price_idr: int
    duration_months: int
    sellable: bool
    commission_eligible: bool = False
    inclusive_ppn: bool = False


_FREE_TIER = TierCatalogEntry(
    shop_plan_id="FREE_FOREVER",
    canonical_tier="CHECKOUT_LITE",
    display_name="Paket Free Tier",
    monthly_idr=0,
    semiannual_idr=0,
    annual_idr=0,
    commission_eligible=False,
)
_STARTER_TIER = TierCatalogEntry(
    shop_plan_id="STARTER",
    canonical_tier="STARTER",
    display_name="Starter",
    monthly_idr=99000,
    semiannual_idr=round(99000 * 6 * SEMIANNUAL_DISCOUNT_MULTIPLIER),
    annual_idr=990000,
    commission_eligible=True,
)
_ADS_PERFORMANCE_TIER = TierCatalogEntry(
    shop_plan_id="ADS_PERFORMANCE",
    canonical_tier="PRO_SCALE",
    display_name="Ads Performance",
    monthly_idr=299000,
    semiannual_idr=round(299000 * 6 * SEMIANNUAL_DISCOUNT_MULTIPLIER),
    annual_idr=2990000,
    commission_eligible=True,
)
_TEAM_SCALE_TIER = TierCatalogEntry(
    shop_plan_id="TEAM_SCALE",
    canonical_tier="ENTERPRISE",
    display_name="Team Scale",
    monthly_idr=499000,
    semiannual_idr=round(499000 * 6 * SEMIANNUAL_DISCOUNT_MULTIPLIER),
    annual_idr=4990000,
    commission_eligible=True,
)

BILLING_TIER_CATALOG_SSOT: Dict[str, TierCatalogEntry] = {
    "FREE": _FREE_TIER,
    "FREE_FOREVER": _FREE_TIER,
    "CHECKOUT_LITE": _FREE_TIER,
    "STARTER": _STARTER_TIER,
    "SOLO": _STARTER_TIER,
    "SOLO_TRIAL": _STARTER_TIER,
    "GROWTH": _STARTER_TIER,
    "PRO_SCALE": _ADS_PERFORMANCE_TIER,
    "ADS_PERFORMANCE": _ADS_PERFORMANCE_TIER,
    "GROWTH_PLUS": _ADS_PERFORMANCE_TIER,
    "PRO_ADS": _ADS_PERFORMANCE_TIER,
    "PROSCALE": _ADS_PERFORMANCE_TIER,
    "ENTERPRISE": _TEAM_SCALE_TIER,
    "TEAM_SCALE": _TEAM_SCALE_TIER,
    "SCALE": _TEAM_SCALE_TIER,
}

_ADDON_DYNAMIC_QRIS = AddonCatalogEntry(
    ui_sku="SHOP-DYNAMIC-QRIS",
    canonical_sku="SHOP-ADDON-DYNAMIC-QRIS-M30",
    display_name="Dynamic QRIS",
    price_idr=39000,
    duration_months=1,
    sellable=True,
)
_ADDON_BOT_STATIS = AddonCatalogEntry(
    ui_sku="SHOP-BOT-STATIC",
    canonical_sku="SHOP-ADDON-BOT-STATIC-M30",
    display_name="Bot Statis",
    price_idr=49000,
    duration_months=1,
    sellable=True,
)
_ADDON_BOT_HYBRID = AddonCatalogEntry(
    ui_sku="SHOP-AI-AUTOREPLY-300",
    canonical_sku="SHOP-ADDON-BOT-HYBRID-M30",
    display_name="Bot AI Hybrid",
    price_idr=99000,
    duration_months=1,
    sellable=True,
)
_ADDON_SMART_CHATBOX = AddonCatalogEntry(
    ui_sku="SHOP-SMARTCHATBOX-7CH",
    canonical_sku="SHOP-SMARTCHATBOX-7CH",
    display_name="Smart Chatbox Base",
    price_idr=149000,
    duration_months=1,
    sellable=True,
)
_ADDON_WABA = AddonCatalogEntry(
    ui_sku="SHOP-WABA-OFFICIAL",
    canonical_sku="SHOP-ADDON-WABA-BROADCAST-M30",
    display_name="WhatsApp Cloud API (WABA) + Broadcast",
    price_idr=149000,
    duration_months=1,
    sellable=True,
)
_ADDON_BOOKING_PRO = AddonCatalogEntry(
    ui_sku="SHOP-BOOKING-PRO",
    canonical_sku="SHOP-ADDON-BOOKING-PRO-M30",
    display_name="Booking Pro (DP)",
    price_idr=79000,
    duration_months=1,
    sellable=True,
)
_ADDON_GO_AND_BACK = AddonCatalogEntry(
    ui_sku="SHOP-GOBACK-PP",
    canonical_sku="SHOP-ADDON-GOBACK-PP-M30",
    display_name="Go & Back (Pengiriman PP 2x)",
    price_idr=79000,
    duration_months=1,
    sellable=True,
)
_ADDON_INTERNAL_COURIER = AddonCatalogEntry(
    ui_sku="SHOP-INTERNAL-COURIER",
    canonical_sku="SHOP-ADDON-INTERNAL-COURIER-M30",
    display_name="Kurir Internal Toko (Tarif Jarak)",
    price_idr=49000,
    duration_months=1,
    sellable=True,
)
_ADDON_EXTRA_RESELLER = AddonCatalogEntry(
    ui_sku="SHOP-RESELLER-EXTRA-50",
    canonical_sku="SHOP-ADDON-RESELLER-50-M30",
    display_name="Ekstra Kuota Reseller +50",
    price_idr=49000,
    duration_months=1,
    sellable=True,
)
_ADDON_CUSTOM_DOMAIN = AddonCatalogEntry(
    ui_sku="SHOP-AFFILIATE-DOMAIN",
    canonical_sku="SHOP-ADDON-DOMAIN-WL-365",
    display_name="Custom Domain + SSL & White-Label Footer",
    price_idr=149000,
    duration_months=12,
    sellable=True,
)
_ADDON_TEMPLATE_PREMIUM = AddonCatalogEntry(
    ui_sku="SHOP-TEMPLATE-PREMIUM-99K",
    canonical_sku="SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
    display_name="Template Frontpage Premium",
    price_idr=99000,
    duration_months=12,
    sellable=True,
    inclusive_ppn=True,
)
_ADDON_WA_NONWABA = AddonCatalogEntry(
    ui_sku="SHOP-WA-NONWABA-ENGINE",
    canonical_sku="SHOP-WA-NONWABA-ENGINE",
    display_name="WA Non-WABA (WhatsApp Connect)",
    price_idr=59000,
    duration_months=1,
    sellable=False,
)

BILLING_ADDON_CATALOG_SSOT: Dict[str, AddonCatalogEntry] = {
    "SHOP-DYNAMIC-QRIS": _ADDON_DYNAMIC_QRIS,
    "SHOP-ADDON-DYNAMIC-QRIS-M30": _ADDON_DYNAMIC_QRIS,
    "SHOP-BOT-STATIC": _ADDON_BOT_STATIS,
    "SHOP-ADDON-BOT-STATIC-M30": _ADDON_BOT_STATIS,
    "SHOP-AI-AUTOREPLY-300": _ADDON_BOT_HYBRID,
    "SHOP-ADDON-BOT-HYBRID-M30": _ADDON_BOT_HYBRID,
    "SHOP-SMARTCHATBOX-7CH": _ADDON_SMART_CHATBOX,
    "SHOP-WA-NONWABA-ENGINE": _ADDON_WA_NONWABA,
    "SHOP-WABA-OFFICIAL": _ADDON_WABA,
    "SHOP-ADDON-WABA-BROADCAST-M30": _ADDON_WABA,
    "SHOP-BOOKING-PRO": _ADDON_BOOKING_PRO,
    "SHOP-ADDON-BOOKING-PRO-M30": _ADDON_BOOKING_PRO,
    "SHOP-GOBACK-PP": _ADDON_GO_AND_BACK,
    "SHOP-ADDON-GOBACK-PP-M30": _ADDON_GO_AND_BACK,
    "SHOP-INTERNAL-COURIER": _ADDON_INTERNAL_COURIER,
    "SHOP-ADDON-INTERNAL-COURIER-M30": _ADDON_INTERNAL_COURIER,
    "SHOP-RESELLER-EXTRA-50": _ADDON_EXTRA_RESELLER,
    "SHOP-ADDON-RESELLER-50-M30": _ADDON_EXTRA_RESELLER,
    "SHOP-AFFILIATE-DOMAIN": _ADDON_CUSTOM_DOMAIN,
    "SHOP-ADDON-DOMAIN-WL-365": _ADDON_CUSTOM_DOMAIN,
    "SHOP-TEMPLATE-PREMIUM-99K": _ADDON_TEMPLATE_PREMIUM,
    "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT": _ADDON_TEMPLATE_PREMIUM,
    "SHOP-TEMPLATE-PREMIUM": _ADDON_TEMPLATE_PREMIUM,
    "SHOP-TEMPLATE-ECOMMERCE": _ADDON_TEMPLATE_PREMIUM,
    "SHOP-TEMPLATE-MICROSITE": _ADDON_TEMPLATE_PREMIUM,
    "SHOP-TEMPLATE-WEBPROFILE": _ADDON_TEMPLATE_PREMIUM,
}


def evaluate_billing_commission_eligibility(
    purchase_type: str, target_sku: str
) -> Tuple[bool, str]:
    """Metadata-only eligibility snapshot (ZERO commission accrual or balance writes)."""
    if purchase_type == "ADDON":
        return False, "ADDON_NOT_COMMISSIONABLE"
    clean_tier = re.sub(r"[-\s]+", "_", str(target_sku or "").strip().upper())
    entry = BILLING_TIER_CATALOG_SSOT.get(clean_tier)
    if not entry or not entry.commission_eligible:
        return False, "FREE_OR_UNRECOGNIZED_TIER_NOT_COMMISSIONABLE"
    return True, f"ELIGIBLE_SHOP_PLAN_{entry.shop_plan_id}"


def resolve_canonical_billing_target(
    plan_tier: Optional[str] = None,
    addon_sku: Optional[str] = None,
    billing_cycle: Optional[str] = None,
    duration_months: Optional[int] = None,
) -> Dict[str, Any]:
    """Single authoritative SSOT target & gross_amount resolver. Ignores client amount."""
    clean_addon = str(addon_sku or "").strip().upper()
    clean_tier = re.sub(r"[-\s]+", "_", str(plan_tier or "").strip().upper())

    if clean_addon and clean_tier:
        raise ValueError("MIXED_TIER_AND_ADDON_PAYLOAD")

    if clean_addon:
        addon_spec = BILLING_ADDON_CATALOG_SSOT.get(clean_addon)
        if not addon_spec:
            raise ValueError(f"UNSUPPORTED_ADDON_SKU:{clean_addon}")
        if not addon_spec.sellable or (
            addon_spec.canonical_sku == "SHOP-WA-NONWABA-ENGINE" and not is_non_waba_enabled()
        ):
            raise PermissionError("ADDON_NOT_AVAILABLE")
        eligible, reason = evaluate_billing_commission_eligibility("ADDON", addon_spec.canonical_sku)
        return {
            "purchase_type": "ADDON",
            "target_sku": addon_spec.canonical_sku,
            "ui_sku": addon_spec.ui_sku,
            "display_name": addon_spec.display_name,
            "canonical_tier": None,
            "monthly_price_idr": addon_spec.price_idr,
            "gross_amount": addon_spec.price_idr,
            "ssot_amount_idr": addon_spec.price_idr,
            "duration_months": addon_spec.duration_months,
            "commission_eligible": eligible,
            "eligibility_reason": reason,
            "inclusive_ppn": addon_spec.inclusive_ppn,
        }

    if not clean_tier:
        raise ValueError("PURCHASE_TARGET_REQUIRED")

    if clean_tier.startswith("SHOP_") or clean_tier.startswith("SHOP-"):
        raise ValueError(f"INVALID_PLAN_TIER:{plan_tier or ''}")

    tier_spec = BILLING_TIER_CATALOG_SSOT.get(clean_tier)
    if not tier_spec or tier_spec.canonical_tier == "CHECKOUT_LITE":
        raise ValueError(f"INVALID_PLAN_TIER:{plan_tier or ''}")

    duration = _resolve_duration_months(duration_months, billing_cycle)
    if duration == 12:
        gross_amount = tier_spec.annual_idr
    elif duration == 6:
        gross_amount = tier_spec.semiannual_idr
    else:
        gross_amount = tier_spec.monthly_idr

    eligible, reason = evaluate_billing_commission_eligibility("TIER", tier_spec.canonical_tier)
    return {
        "purchase_type": "TIER",
        "target_sku": tier_spec.canonical_tier,
        "ui_sku": None,
        "display_name": tier_spec.display_name,
        "canonical_tier": tier_spec.canonical_tier,
        "monthly_price_idr": tier_spec.monthly_idr,
        "gross_amount": gross_amount,
        "ssot_amount_idr": gross_amount,
        "duration_months": duration,
        "commission_eligible": eligible,
        "eligibility_reason": reason,
        "inclusive_ppn": False,
    }


def _parse_iso_datetime(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def compute_tier_lifecycle_pricing(
    *,
    current_tier_raw: Optional[str],
    current_status_raw: Optional[str],
    current_expires_at: Any,
    is_trial: bool,
    target: Dict[str, Any],
    unique_code: int = 0,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Authoritative D-06/D-07 pricing engine separating gross_amount, proration_credit_idr,
    unique_code, and invoice_amount (payable_amount_idr).
    """
    cur_now = now or datetime.now(timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=timezone.utc)

    if isinstance(unique_code, bool) or not isinstance(unique_code, int) or unique_code < 0 or unique_code > 999:
        raise ValueError("INVALID_UNIQUE_CODE")

    gross_amount = int(target["gross_amount"])
    norm_current = re.sub(r"[-\s]+", "_", str(current_tier_raw or "").strip().upper())
    current_spec = BILLING_TIER_CATALOG_SSOT.get(norm_current, _FREE_TIER)
    current_status = str(current_status_raw or "").strip().upper()
    is_expired_status = current_status in ("EXPIRED", "SUSPENDED", "CANCELED", "CANCELLED")

    parsed_expiry = _parse_iso_datetime(current_expires_at)
    has_future_active_expiry = (
        not is_trial
        and not is_expired_status
        and current_spec.monthly_idr > 0
        and parsed_expiry is not None
        and parsed_expiry > cur_now
    )

    target_tier = target.get("canonical_tier")
    if not target_tier or not has_future_active_expiry or parsed_expiry is None:
        invoice_amount = gross_amount + unique_code
        return {
            "is_renewal": False,
            "is_upgrade": False,
            "gross_amount": gross_amount,
            "proration_credit_idr": 0,
            "unique_code": unique_code,
            "invoice_amount": invoice_amount,
            "payable_amount_idr": invoice_amount,
            "anchor_date": cur_now,
        }

    current_rank = TIER_RANK.get(current_spec.canonical_tier, 0)
    target_rank = TIER_RANK.get(target_tier, 0)

    if current_rank == target_rank:
        invoice_amount = gross_amount + unique_code
        return {
            "is_renewal": True,
            "is_upgrade": False,
            "gross_amount": gross_amount,
            "proration_credit_idr": 0,
            "unique_code": unique_code,
            "invoice_amount": invoice_amount,
            "payable_amount_idr": invoice_amount,
            "anchor_date": parsed_expiry,
        }

    if target_rank > current_rank:
        remaining_seconds = max(0.0, (parsed_expiry - cur_now).total_seconds())
        remaining_days = min(30, max(0, math.ceil(remaining_seconds / 86400.0)))
        proration_credit_idr = int(round((remaining_days / 30.0) * current_spec.monthly_idr))
        net_after_proration = max(0, gross_amount - proration_credit_idr)
        invoice_amount = net_after_proration + unique_code
        return {
            "is_renewal": False,
            "is_upgrade": True,
            "gross_amount": gross_amount,
            "proration_credit_idr": proration_credit_idr,
            "unique_code": unique_code,
            "invoice_amount": invoice_amount,
            "payable_amount_idr": invoice_amount,
            "anchor_date": cur_now,
        }

    invoice_amount = gross_amount + unique_code
    return {
        "is_renewal": False,
        "is_upgrade": False,
        "gross_amount": gross_amount,
        "proration_credit_idr": 0,
        "unique_code": unique_code,
        "invoice_amount": invoice_amount,
        "payable_amount_idr": invoice_amount,
        "anchor_date": cur_now,
    }


def evaluate_affiliate_identity_and_self_referral(
    *,
    aff_row: Optional[Dict[str, Any]],
    buyer_tenant_id: Optional[str],
    buyer_tenant_slug: str,
) -> Dict[str, Any]:
    """Fail-closed Class 1 affiliate evaluation (G2-02).

    - Missing / None record NEVER resolves to VERIFIED_CLASS1.
    - Self-referral (UUID or slug match) -> FAILED_SELF_REFERRAL.
    - Non-active status -> FAILED_INACTIVE_AFFILIATE.
    - screening_status MUST be explicitly in ALLOWED_CLASS1_SCREENING_STATUSES;
      NULL, empty, PENDING, or unrecognized -> PENDING_CLASS1_VERIFICATION (NEVER VERIFIED_CLASS1).
    - is_bank_verified MUST be strictly True (Python bool True);
      NULL, False, missing, or non-bool -> PENDING_CLASS1_VERIFICATION (NEVER VERIFIED_CLASS1).
    """
    if not aff_row or not isinstance(aff_row, dict):
        return {
            "valid": False,
            "affiliate_id": None,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "FAILED_CLASS1_IDENTITY",
            "reason": "AFFILIATE_RECORD_NOT_FOUND",
        }

    aff_id = str(aff_row.get("id") or "").strip()
    aff_status = str(aff_row.get("status") or "").strip().lower()
    aff_tenant_raw = str(aff_row.get("tenant_id") or "").strip()
    aff_code = _sanitize_code_token(aff_row.get("referral_code"))
    clean_buyer_slug = str(buyer_tenant_slug or "").strip().lower()

    same_tenant_uuid = bool(
        buyer_tenant_id
        and is_valid_uuid(buyer_tenant_id)
        and is_valid_uuid(aff_tenant_raw)
        and buyer_tenant_id.strip().lower() == aff_tenant_raw.lower()
    )
    same_tenant_slug = bool(
        clean_buyer_slug
        and (
            (aff_code and aff_code == clean_buyer_slug)
            or (aff_tenant_raw and aff_tenant_raw.lower() == clean_buyer_slug)
        )
    )
    if same_tenant_uuid or same_tenant_slug:
        return {
            "valid": False,
            "affiliate_id": None,
            "is_self_referral": True,
            "is_inactive": False,
            "validation_status": "FAILED_SELF_REFERRAL",
            "reason": "ANTI_SELF_REFERRAL_UUID_MATCH" if same_tenant_uuid else "ANTI_SELF_REFERRAL_SLUG_MATCH",
        }

    if aff_status not in ALLOWED_ACTIVE_AFFILIATE_STATUSES:
        return {
            "valid": False,
            "affiliate_id": None,
            "is_self_referral": False,
            "is_inactive": True,
            "validation_status": "FAILED_INACTIVE_AFFILIATE",
            "reason": f"AFFILIATE_STATUS_{(aff_status or 'MISSING').upper()}",
        }

    if not is_valid_uuid(aff_id):
        return {
            "valid": False,
            "affiliate_id": None,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "FAILED_CLASS1_IDENTITY",
            "reason": "AFFILIATE_ID_NOT_UUID",
        }

    raw_screening = aff_row.get("screening_status")
    screening = str(raw_screening).strip().upper() if isinstance(raw_screening, str) else ""
    if screening in REJECTED_SCREENING_STATUSES:
        return {
            "valid": False,
            "affiliate_id": None,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "FAILED_CLASS1_IDENTITY",
            "reason": f"AFFILIATE_SCREENING_{screening}",
        }

    if not is_valid_uuid(aff_tenant_raw):
        return {
            "valid": True,
            "affiliate_id": aff_id,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "PENDING_CLASS1_VERIFICATION",
            "reason": "AFFILIATE_TENANT_ID_NOT_UUID",
        }

    if not screening or screening not in ALLOWED_CLASS1_SCREENING_STATUSES:
        return {
            "valid": True,
            "affiliate_id": aff_id,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "PENDING_CLASS1_VERIFICATION",
            "reason": (
                "AFFILIATE_SCREENING_MISSING_OR_NULL"
                if not screening
                else f"AFFILIATE_SCREENING_{screening}"
            ),
        }

    if aff_row.get("is_bank_verified") is not True:
        return {
            "valid": True,
            "affiliate_id": aff_id,
            "is_self_referral": False,
            "is_inactive": False,
            "validation_status": "PENDING_CLASS1_VERIFICATION",
            "reason": "AFFILIATE_BANK_UNVERIFIED",
        }

    return {
        "valid": True,
        "affiliate_id": aff_id,
        "is_self_referral": False,
        "is_inactive": False,
        "validation_status": "VERIFIED_CLASS1",
        "reason": "CLASS1_UUID_VERIFIED",
    }


def _extract_single_row(exec_res: Any) -> Optional[Dict[str, Any]]:
    data = getattr(exec_res, "data", None)
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data:
        first = data[0]
        return first if isinstance(first, dict) else None
    return None


def resolve_authoritative_billing_attribution(
    *,
    supabase: Any,
    tenant: Optional[Dict[str, Any]],
    tenant_slug: str,
    requested_referral_code: Optional[str] = None,
    requested_affiliate_id: Optional[str] = None,
    cookie_referral_code: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolves server-side locked billing attribution strictly fail-closed (G2-02).

    - Never promotes locked metadata or missing affiliate records to VERIFIED_CLASS1.
    - Lookup failures raise RuntimeError (fail-closed) rather than silently passing.
    - Contains ZERO commission or payout accrual.
    """
    tenant_row = tenant or {}
    meta = tenant_row.get("metadata") if isinstance(tenant_row.get("metadata"), dict) else {}
    billing_attr_meta = meta.get("billing_attribution") if isinstance(meta.get("billing_attribution"), dict) else {}

    raw_tenant_id = str(tenant_row.get("id") or "").strip()
    tenant_id = raw_tenant_id if is_valid_uuid(raw_tenant_id) else None
    clean_slug = str(tenant_row.get("slug") or tenant_slug or "").strip().lower()

    locked_code = (
        _sanitize_code_token(billing_attr_meta.get("referral_code"))
        or _sanitize_code_token(meta.get("affiliate_code"))
        or _sanitize_code_token(meta.get("referral_code"))
        or _sanitize_code_token(meta.get("referred_by"))
    )
    raw_locked_aff_id = (
        str(billing_attr_meta.get("affiliate_id") or "").strip()
        or str(meta.get("affiliate_id") or "").strip()
        or None
    )
    locked_affiliate_id = raw_locked_aff_id if is_valid_uuid(raw_locked_aff_id) else None
    attribution_source = "tenant_metadata_locked" if locked_code else "none"

    if supabase is not None and not locked_code:
        referral_row = None
        if tenant_id:
            try:
                res = (
                    supabase.table("affiliate_referrals")
                    .select("affiliate_id, referral_code")
                    .eq("referred_tenant_id", tenant_id)
                    .limit(1)
                    .maybe_single()
                    .execute()
                )
                referral_row = _extract_single_row(res)
            except Exception as err:
                raise RuntimeError(f"ATTRIBUTION_REFERRAL_LOOKUP_FAILED:{err}") from err
        if not referral_row and clean_slug:
            try:
                res = (
                    supabase.table("affiliate_referrals")
                    .select("affiliate_id, referral_code")
                    .eq("referred_tenant_slug", clean_slug)
                    .limit(1)
                    .maybe_single()
                    .execute()
                )
                referral_row = _extract_single_row(res)
            except Exception as err:
                raise RuntimeError(f"ATTRIBUTION_REFERRAL_LOOKUP_FAILED:{err}") from err

        if referral_row and referral_row.get("referral_code"):
            db_code = _sanitize_code_token(referral_row.get("referral_code"))
            if db_code and db_code != clean_slug:
                locked_code = db_code
                raw_ref_aff = str(referral_row.get("affiliate_id") or "").strip()
                if is_valid_uuid(raw_ref_aff):
                    locked_affiliate_id = raw_ref_aff
                attribution_source = "affiliate_referrals_locked"

    requested_code = _sanitize_code_token(requested_referral_code)
    requested_aff_id = str(requested_affiliate_id or "").strip() or None

    if locked_code:
        if supabase is None:
            return {
                "referral_code": locked_code,
                "affiliate_id": None,
                "attribution_locked": True,
                "attribution_source": attribution_source,
                "attribution_validation_status": "PENDING_CLASS1_VERIFICATION",
                "attribution_reason": "AFFILIATE_LOOKUP_DB_UNAVAILABLE",
                "spoof_rejected": bool(
                    (requested_code and requested_code != locked_code)
                    or (requested_aff_id and locked_affiliate_id and requested_aff_id != locked_affiliate_id)
                ),
            }

        try:
            res = (
                supabase.table("affiliates")
                .select("id, referral_code, status, tenant_id, screening_status, is_bank_verified")
                .eq("referral_code", locked_code)
                .maybe_single()
                .execute()
            )
            locked_aff_row = _extract_single_row(res)
        except Exception as err:
            raise RuntimeError(f"ATTRIBUTION_AFFILIATE_LOOKUP_FAILED:{err}") from err

        if not locked_aff_row:
            return {
                "referral_code": locked_code,
                "affiliate_id": None,
                "attribution_locked": True,
                "attribution_source": attribution_source,
                "attribution_validation_status": "FAILED_CLASS1_IDENTITY",
                "attribution_reason": "LOCKED_AFFILIATE_RECORD_NOT_FOUND",
                "spoof_rejected": bool(requested_code and requested_code != locked_code),
            }

        eval_res = evaluate_affiliate_identity_and_self_referral(
            aff_row=locked_aff_row,
            buyer_tenant_id=tenant_id,
            buyer_tenant_slug=clean_slug,
        )
        if eval_res["is_self_referral"]:
            return {
                "referral_code": None,
                "affiliate_id": None,
                "attribution_locked": False,
                "attribution_source": "self_referral_rejected",
                "attribution_validation_status": "FAILED_SELF_REFERRAL",
                "attribution_reason": eval_res["reason"],
                "spoof_rejected": True,
            }

        resolved_aff_id = eval_res["affiliate_id"]
        spoof_attempted = bool(
            (requested_code and requested_code != locked_code)
            or (requested_aff_id and resolved_aff_id and requested_aff_id != resolved_aff_id)
            or (raw_locked_aff_id and not is_valid_uuid(raw_locked_aff_id) and not resolved_aff_id)
        )
        return {
            "referral_code": locked_code,
            "affiliate_id": resolved_aff_id,
            "attribution_locked": True,
            "attribution_source": attribution_source,
            "attribution_validation_status": eval_res["validation_status"],
            "attribution_reason": eval_res["reason"],
            "spoof_rejected": spoof_attempted,
        }

    candidate_code = _sanitize_code_token(cookie_referral_code) or requested_code
    if not candidate_code:
        return {
            "referral_code": None,
            "affiliate_id": None,
            "attribution_locked": False,
            "attribution_source": "none",
            "attribution_validation_status": "UNATTRIBUTED",
            "attribution_reason": "NO_REFERRAL_CODE",
            "spoof_rejected": False,
        }

    if candidate_code == clean_slug:
        return {
            "referral_code": None,
            "affiliate_id": None,
            "attribution_locked": False,
            "attribution_source": "self_referral_rejected",
            "attribution_validation_status": "FAILED_SELF_REFERRAL",
            "attribution_reason": "ANTI_SELF_REFERRAL_CODE_MATCHES_SLUG",
            "spoof_rejected": True,
        }

    if supabase is not None:
        try:
            res = (
                supabase.table("affiliates")
                .select("id, referral_code, status, tenant_id, screening_status, is_bank_verified")
                .eq("referral_code", candidate_code)
                .maybe_single()
                .execute()
            )
            aff_row = _extract_single_row(res)
        except Exception as err:
            raise RuntimeError(f"ATTRIBUTION_AFFILIATE_LOOKUP_FAILED:{err}") from err

        if aff_row:
            eval_res = evaluate_affiliate_identity_and_self_referral(
                aff_row=aff_row,
                buyer_tenant_id=tenant_id,
                buyer_tenant_slug=clean_slug,
            )
            if eval_res["valid"] and eval_res["affiliate_id"]:
                return {
                    "referral_code": _sanitize_code_token(aff_row.get("referral_code")) or candidate_code,
                    "affiliate_id": eval_res["affiliate_id"],
                    "attribution_locked": True,
                    "attribution_source": (
                        "server_cookie_verified" if cookie_referral_code else "affiliates_table_verified"
                    ),
                    "attribution_validation_status": eval_res["validation_status"],
                    "attribution_reason": eval_res["reason"],
                    "spoof_rejected": bool(requested_aff_id and requested_aff_id != eval_res["affiliate_id"]),
                }
            return {
                "referral_code": None,
                "affiliate_id": None,
                "attribution_locked": False,
                "attribution_source": (
                    "self_referral_rejected"
                    if eval_res["is_self_referral"]
                    else "inactive_affiliate_rejected"
                    if eval_res["is_inactive"]
                    else "class1_identity_rejected"
                ),
                "attribution_validation_status": eval_res["validation_status"],
                "attribution_reason": eval_res["reason"],
                "spoof_rejected": True,
            }

    return {
        "referral_code": None,
        "affiliate_id": None,
        "attribution_locked": False,
        "attribution_source": "unverified_referral_rejected",
        "attribution_validation_status": "FAILED_CLASS1_IDENTITY",
        "attribution_reason": "AFFILIATE_NOT_FOUND",
        "spoof_rejected": True,
    }


def _default_supabase_getter():
    from app.services.whatsapp_service import get_supabase
    return get_supabase()


async def _default_xendit_http_post(
    url: str, headers: Dict[str, str], payload: Dict[str, Any]
) -> Tuple[int, Optional[Dict[str, Any]]]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        try:
            body = resp.json()
        except Exception:
            body = None
        return resp.status_code, body if isinstance(body, dict) else None


async def _default_xendit_qris_http_post(
    url: str, headers: Dict[str, str], payload: Dict[str, Any]
) -> Tuple[int, Optional[Dict[str, Any]]]:
    if os.environ.get("PYTEST_CURRENT_TEST") and url.startswith("https://api.xendit.co"):
        raise ConnectionError("Blocked unmocked live Xendit /qr_codes call during pytest")
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(url, headers=headers, json=payload)
        try:
            body = resp.json()
        except Exception:
            body = None
        return resp.status_code, body if isinstance(body, dict) else None


async def _default_xendit_http_get(
    url: str, headers: Dict[str, str]
) -> Tuple[int, Any]:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers=headers)
        try:
            body = resp.json()
        except Exception:
            body = None
        return resp.status_code, body


def _empty_attribution() -> Dict[str, Any]:
    return {
        "referral_code": None,
        "affiliate_id": None,
        "attribution_locked": False,
        "attribution_source": "none",
        "attribution_validation_status": "UNATTRIBUTED",
        "attribution_reason": "UNINITIALIZED",
        "spoof_rejected": False,
    }


RECOVERABLE_PROVIDER_STATUSES = frozenset({"PENDING_PROVIDER", "PROVIDER_UNKNOWN"})


def _build_idempotency_request_fingerprint(
    purchase_type: Any,
    target_sku: Any,
    duration_months: Any,
) -> str:
    p_type = str(purchase_type or "").strip().upper()
    t_sku = str(target_sku or "").strip().upper()
    try:
        dur = int(duration_months or 1)
    except (TypeError, ValueError):
        dur = 1
    return f"{p_type}|{t_sku}|{dur}"


def _build_existing_invoice_response(
    inv: Dict[str, Any],
    *,
    target: Dict[str, Any],
    attribution: Dict[str, Any],
    is_upgrade: bool,
    is_renewal: bool,
    idempotent_replay: bool = True,
    recovered_from: Optional[str] = None,
) -> Dict[str, Any]:
    inv_status = str(inv.get("status") or "PENDING").strip().upper()
    inv_amount = int(inv.get("invoice_amount") or inv.get("payable_amount_idr") or 0)
    inv_meta = inv.get("metadata") if isinstance(inv.get("metadata"), dict) else {}
    resolved_external_id = inv.get("xendit_external_id") or inv.get("invoice_id")
    resolved_qr_id = inv.get("qr_id") or inv_meta.get("qr_id")
    resolved_reference_id = inv.get("reference_id") or inv_meta.get("reference_id") or resolved_external_id
    resolved_expires_at = inv.get("expires_at") or inv_meta.get("expires_at")
    resp: Dict[str, Any] = {
        "success": True,
        "status_code": 200,
        "idempotent_replay": idempotent_replay,
        "invoice": inv,
        "invoice_id": inv.get("invoice_id"),
        "provider_invoice_id": inv.get("xendit_invoice_id"),
        "external_id": resolved_external_id,
        "reference_id": resolved_reference_id,
        "invoice_url": inv.get("invoice_url"),
        "qr_string": inv.get("qr_string"),
        "qr_id": resolved_qr_id,
        "expires_at": resolved_expires_at,
        "gross_amount": int(inv.get("gross_amount") or inv.get("ssot_amount_idr") or 0),
        "ssot_amount_idr": int(inv.get("ssot_amount_idr") or inv_amount),
        "proration_credit_idr": int(inv.get("proration_credit_idr") or 0),
        "unique_code": int(inv.get("unique_code") or 0),
        "invoice_amount": inv_amount,
        "payable_amount_idr": int(inv.get("payable_amount_idr") or inv_amount),
        "amount": inv_amount,
        "purchase_type": inv.get("purchase_type") or target["purchase_type"],
        "target_sku": inv.get("target_sku") or target["target_sku"],
        "plan_tier": target["canonical_tier"],
        "addon_sku": target["ui_sku"] or (target["target_sku"] if target["purchase_type"] == "ADDON" else None),
        "duration_months": int(inv.get("duration_months") or target["duration_months"]),
        "commission_eligible": bool(inv.get("commission_eligible", target["commission_eligible"])),
        "eligibility_reason": inv.get("eligibility_reason") or target["eligibility_reason"],
        "inclusive_ppn": target["inclusive_ppn"],
        "attribution": attribution,
        "is_upgrade": is_upgrade,
        "is_renewal": is_renewal,
        "payment_rail": inv.get("payment_rail") or "XENDIT",
        "status": inv_status,
    }
    if recovered_from:
        resp["recovered_from"] = recovered_from
    return resp


async def create_saas_billing_invoice(
    *,
    tenant_id: str,
    tenant_slug: str,
    plan_tier: Optional[str] = None,
    addon_sku: Optional[str] = None,
    billing_cycle: Optional[str] = None,
    duration_months: Optional[int] = None,
    unique_code: int = 0,
    requested_referral_code: Optional[str] = None,
    requested_affiliate_id: Optional[str] = None,
    cookie_referral_code: Optional[str] = None,
    invoice_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    merchant_name: Optional[str] = None,
    merchant_phone: Optional[str] = None,
    customer_email: Optional[str] = None,
    xendit_api_key: Optional[str] = None,
    now: Optional[datetime] = None,
    supabase: Any = None,
    http_post: Optional[Callable] = None,
    qris_http_post: Optional[Callable] = None,
    http_get: Optional[Callable] = None,
    enforce_stage3_hold: bool = True,
) -> Dict[str, Any]:
    """Creates a real Xendit Invoice (/v2/invoices) exclusively in BoonTrack Core."""
    empty_attr = _empty_attribution()

    if enforce_stage3_hold and is_stage3_billing_hold_active():
        return {
            "success": False,
            "status_code": 403,
            "fail_closed": True,
            "billing_hold": True,
            "stage3_hold": True,
            "status": "stage3_hold",
            "error": STAGE3_BILLING_HOLD_ERROR_CODE,
            "message": STAGE3_BILLING_HOLD_MESSAGE,
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    if not is_valid_uuid(tenant_id):
        return {
            "success": False,
            "status_code": 400,
            "fail_closed": True,
            "error": "INVALID_TENANT_UUID",
            "message": "Identitas tenant (UUID) wajib valid.",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    db = supabase if supabase is not None else _default_supabase_getter()
    if db is None:
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": "SERVICE_UNAVAILABLE",
            "message": "Database Core tidak tersedia (fail-closed).",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    try:
        t_res = (
            db.table("tenants")
            .select(
                "id, slug, name, tier, status, subscription_tier, subscription_status, "
                "subscription_ends_at, trial_ends_at, metadata"
            )
            .eq("id", tenant_id.strip())
            .maybe_single()
            .execute()
        )
        tenant = _extract_single_row(t_res)
    except Exception as err:
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": f"TENANT_LOOKUP_FAILED:{err}",
            "message": "Gagal memverifikasi tenant di database Core (fail-closed).",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    if not tenant or str(tenant.get("slug") or "").strip().lower() != str(tenant_slug or "").strip().lower():
        return {
            "success": False,
            "status_code": 404,
            "fail_closed": True,
            "error": "TENANT_NOT_FOUND_OR_MISMATCH",
            "message": "Tenant tidak ditemukan atau slug tidak cocok dengan UUID otoritatif.",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    try:
        target = resolve_canonical_billing_target(
            plan_tier=plan_tier,
            addon_sku=addon_sku,
            billing_cycle=billing_cycle,
            duration_months=duration_months,
        )
    except PermissionError as perm_err:
        return {
            "success": False,
            "status_code": 403,
            "fail_closed": True,
            "error": str(perm_err) or "ADDON_NOT_AVAILABLE",
            "message": "Add-on atau paket belum tersedia untuk pembelian.",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }
    except ValueError as val_err:
        return {
            "success": False,
            "status_code": 400,
            "fail_closed": True,
            "error": str(val_err) or "INVALID_BILLING_TARGET",
            "message": "Target paket atau add-on tidak valid.",
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    cur_now = now or datetime.now(timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=timezone.utc)

    t_meta = tenant.get("metadata") if isinstance(tenant.get("metadata"), dict) else {}
    is_trial = (
        "TRIAL" in str(tenant.get("tier") or "").upper()
        or str(tenant.get("subscription_status") or "").strip().lower() == "trial"
    )

    # Observasi G2-01: Core authoritatively locks unique_code = 0 for SaaS Xendit invoices
    # and NEVER accepts unique_code overrides from Inbox/client payloads.
    authoritative_unique_code = 0
    try:
        if target["purchase_type"] == "TIER":
            lifecycle = compute_tier_lifecycle_pricing(
                current_tier_raw=tenant.get("subscription_tier") or tenant.get("tier"),
                current_status_raw=tenant.get("subscription_status") or tenant.get("status"),
                current_expires_at=tenant.get("subscription_ends_at") or t_meta.get("subscription_ends_at"),
                is_trial=is_trial,
                target=target,
                unique_code=authoritative_unique_code,
                now=cur_now,
            )
        else:
            gross_amount = int(target["gross_amount"])
            invoice_amount = gross_amount + authoritative_unique_code
            lifecycle = {
                "is_renewal": False,
                "is_upgrade": False,
                "gross_amount": gross_amount,
                "proration_credit_idr": 0,
                "unique_code": authoritative_unique_code,
                "invoice_amount": invoice_amount,
                "payable_amount_idr": invoice_amount,
                "anchor_date": cur_now,
            }
    except ValueError as err:
        return {
            "success": False,
            "status_code": 400,
            "fail_closed": True,
            "error": str(err),
            "attribution": empty_attr,
            "is_upgrade": False,
            "is_renewal": False,
        }

    try:
        attribution = resolve_authoritative_billing_attribution(
            supabase=db,
            tenant=tenant,
            tenant_slug=str(tenant.get("slug") or tenant_slug),
            requested_referral_code=requested_referral_code,
            requested_affiliate_id=requested_affiliate_id,
            cookie_referral_code=cookie_referral_code,
        )
    except Exception as attr_err:
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": str(attr_err),
            "message": "Gagal memverifikasi atribusi affiliate di database Core (fail-closed).",
            "attribution": empty_attr,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    if lifecycle["invoice_amount"] <= 0:
        return {
            "success": False,
            "status_code": 400,
            "fail_closed": True,
            "error": "INVALID_PAYABLE_AMOUNT",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    xendit_key = str(
        xendit_api_key
        if xendit_api_key is not None
        else (os.environ.get("XENDIT_SECRET_KEY") or os.environ.get("XENDIT_API_KEY") or "")
    ).strip()
    if not xendit_key:
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": "BILLING_SERVICE_UNAVAILABLE",
            "message": "Konfigurasi gateway pembayaran Xendit belum tersedia di Core (fail-closed).",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    clean_slug = str(tenant.get("slug") or tenant_slug).strip().lower()
    clean_idempotency_key = str(idempotency_key or "").strip() or None
    if clean_idempotency_key and len(clean_idempotency_key) > 128:
        clean_idempotency_key = clean_idempotency_key[:128]

    request_fingerprint = _build_idempotency_request_fingerprint(
        target["purchase_type"],
        target["target_sku"],
        target["duration_months"],
    )

    async def _handle_existing_idempotent_invoice(existing_inv: Dict[str, Any]) -> Dict[str, Any]:
        existing_status = str(existing_inv.get("status") or "").strip().upper()
        existing_meta = existing_inv.get("metadata") if isinstance(existing_inv.get("metadata"), dict) else {}
        existing_fp = str(existing_meta.get("request_fingerprint") or "").strip() or _build_idempotency_request_fingerprint(
            existing_inv.get("purchase_type"),
            existing_inv.get("target_sku"),
            existing_inv.get("duration_months"),
        )
        if existing_fp != request_fingerprint:
            return {
                "success": False,
                "status_code": 409,
                "fail_closed": True,
                "idempotent_replay": True,
                "invoice_id": existing_inv.get("invoice_id"),
                "status": existing_status,
                "error": "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_REQUEST",
                "message": "Kunci idempotensi sudah digunakan untuk target paket/add-on atau durasi yang berbeda.",
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }
        if existing_status in ("PENDING", "SETTLED"):
            return _build_existing_invoice_response(
                existing_inv,
                target=target,
                attribution=attribution,
                is_upgrade=lifecycle["is_upgrade"],
                is_renewal=lifecycle["is_renewal"],
                idempotent_replay=True,
            )

        if existing_status in RECOVERABLE_PROVIDER_STATUSES:
            rec_res = await recover_pending_provider_invoice(
                invoice_id=str(existing_inv.get("invoice_id") or ""),
                tenant_id=tenant["id"],
                xendit_api_key=xendit_key,
                supabase=db,
                http_get=http_get,
            )
            if not rec_res.get("success"):
                return {
                    **rec_res,
                    "fail_closed": True,
                    "idempotent_replay": True,
                    "invoice_id": existing_inv.get("invoice_id"),
                    "status": existing_status,
                    "attribution": attribution,
                    "is_upgrade": lifecycle["is_upgrade"],
                    "is_renewal": lifecycle["is_renewal"],
                }

            rec_inv = rec_res.get("invoice") if isinstance(rec_res.get("invoice"), dict) else existing_inv
            rec_status = str(rec_inv.get("status") or "").strip().upper()
            if rec_status in ("PENDING", "SETTLED"):
                return _build_existing_invoice_response(
                    rec_inv,
                    target=target,
                    attribution=attribution,
                    is_upgrade=lifecycle["is_upgrade"],
                    is_renewal=lifecycle["is_renewal"],
                    idempotent_replay=True,
                    recovered_from=existing_status,
                )

            return {
                "success": False,
                "status_code": 502,
                "fail_closed": True,
                "idempotent_replay": True,
                "recovered_from": existing_status,
                "invoice": rec_inv,
                "invoice_id": rec_inv.get("invoice_id"),
                "status": rec_status or "PROVIDER_FAILED",
                "error": str(rec_res.get("outcome") or "PROVIDER_FAILED"),
                "message": "Percobaan invoice sebelumnya tidak tersedia atau gagal di Xendit. Silakan buat sesi checkout baru.",
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }

        return {
            "success": False,
            "status_code": 409,
            "fail_closed": True,
            "idempotent_replay": True,
            "invoice": existing_inv,
            "invoice_id": existing_inv.get("invoice_id"),
            "status": existing_status,
            "error": f"IDEMPOTENCY_KEY_TERMINAL_{existing_status}",
            "message": f"Sesi pembayaran dengan kunci idempotensi ini sudah berstatus {existing_status}.",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    if clean_idempotency_key:
        try:
            idem_res = (
                db.table("saas_billing_invoices")
                .select("*")
                .eq("tenant_id", tenant["id"])
                .eq("idempotency_key", clean_idempotency_key)
                .maybe_single()
                .execute()
            )
            existing_idem_inv = _extract_single_row(idem_res)
        except Exception as idem_err:
            return {
                "success": False,
                "status_code": 503,
                "fail_closed": True,
                "error": f"IDEMPOTENCY_LOOKUP_FAILED:{idem_err}",
                "message": "Gagal memeriksa idempotensi invoice di database Core (fail-closed).",
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }
        if existing_idem_inv:
            return await _handle_existing_idempotent_invoice(existing_idem_inv)

    generated_invoice_id = (
        invoice_id
        or f"SUB-{clean_slug}-{target['target_sku']}-{target['duration_months']}-{int(cur_now.timestamp() * 1000)}-{uuid.uuid4().hex[:6]}"
    )
    xendit_external_id = generated_invoice_id
    now_wib_iso = format_wib_iso(cur_now)

    reserved_metadata: Dict[str, Any] = {
        "billing_domain": "SAAS_BILLING",
        "is_renewal": lifecycle["is_renewal"],
        "is_upgrade": lifecycle["is_upgrade"],
        "anchor_date": lifecycle["anchor_date"].isoformat(),
        "spoof_rejected": attribution["spoof_rejected"],
        "external_id": xendit_external_id,
        "gross_amount": lifecycle["gross_amount"],
        "invoice_amount": lifecycle["invoice_amount"],
        "unique_code": lifecycle["unique_code"],
        "idempotency_key": clean_idempotency_key,
        "request_fingerprint": request_fingerprint,
    }

    reserved_record: Dict[str, Any] = {
        "invoice_id": generated_invoice_id,
        "idempotency_key": clean_idempotency_key,
        "xendit_invoice_id": None,
        "xendit_external_id": xendit_external_id,
        "invoice_url": None,
        "tenant_id": tenant["id"],
        "tenant_slug": clean_slug,
        "purchase_type": target["purchase_type"],
        "target_sku": target["target_sku"],
        "duration_months": target["duration_months"],
        "gross_amount": lifecycle["gross_amount"],
        "ssot_amount_idr": target["ssot_amount_idr"],
        "proration_credit_idr": lifecycle["proration_credit_idr"],
        "unique_code": lifecycle["unique_code"],
        "invoice_amount": lifecycle["invoice_amount"],
        "payable_amount_idr": lifecycle["payable_amount_idr"],
        "currency": "IDR",
        "status": "PENDING_PROVIDER",
        "payment_rail": "XENDIT",
        "qr_string": None,
        "referral_code": attribution["referral_code"],
        "affiliate_id": attribution["affiliate_id"],
        "attribution_locked": attribution["attribution_locked"],
        "attribution_source": attribution["attribution_source"],
        "attribution_validation_status": attribution["attribution_validation_status"],
        "attribution_reason": attribution["attribution_reason"],
        "commission_eligible": target["commission_eligible"],
        "eligibility_reason": target["eligibility_reason"],
        "metadata": reserved_metadata,
        "created_at": now_wib_iso,
        "updated_at": now_wib_iso,
    }

    try:
        reserve_res = db.table("saas_billing_invoices").insert(reserved_record).execute()
        reserved_row = _extract_single_row(reserve_res)
    except Exception as reserve_err:
        err_text = str(reserve_err).lower()
        if clean_idempotency_key and ("23505" in err_text or "duplicate" in err_text or "unique" in err_text or "idempotency" in err_text):
            try:
                reread = (
                    db.table("saas_billing_invoices")
                    .select("*")
                    .eq("tenant_id", tenant["id"])
                    .eq("idempotency_key", clean_idempotency_key)
                    .maybe_single()
                    .execute()
                )
                winner = _extract_single_row(reread)
                if winner:
                    return await _handle_existing_idempotent_invoice(winner)
            except Exception as reread_err:
                logger.error("[SAAS_BILLING] Idempotency conflict reread failed: %s", reread_err)
        logger.error("[SAAS_BILLING] Pre-provider reservation failed: %s", reserve_err)
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": str(reserve_err) or "INVOICE_RESERVATION_FAILED",
            "message": "Gagal memesan invoice lokal sebelum menghubungi Xendit (fail-closed).",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    if not reserved_row:
        return {
            "success": False,
            "status_code": 503,
            "fail_closed": True,
            "error": "INVOICE_RESERVATION_FAILED",
            "message": "Gagal memesan invoice lokal sebelum menghubungi Xendit (fail-closed).",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    def _reread_invoice_authoritative() -> Optional[Dict[str, Any]]:
        try:
            rr = (
                db.table("saas_billing_invoices")
                .select("*")
                .eq("invoice_id", generated_invoice_id)
                .maybe_single()
                .execute()
            )
            return _extract_single_row(rr)
        except Exception as rr_err:
            logger.error("[SAAS_BILLING] Authoritative invoice reread failed for %s: %s", generated_invoice_id, rr_err)
            return None

    def _mark_provider_outcome(
        target_status: str,
        err_code: str,
        err_msg: str,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        """CAS-protected status transition from PENDING_PROVIDER only (P1-B monotonic SETTLED guard)."""
        try:
            upd_res = (
                db.table("saas_billing_invoices")
                .update({
                    "status": target_status,
                    "metadata": {
                        **reserved_metadata,
                        "provider_error": err_code,
                        "provider_error_message": err_msg,
                        **(extra or {}),
                    },
                    "updated_at": format_wib_iso(),
                })
                .eq("invoice_id", generated_invoice_id)
                .eq("status", "PENDING_PROVIDER")
                .execute()
            )
            if _extract_single_row(upd_res) is not None:
                return None
            actual = _reread_invoice_authoritative()
            if actual is not None:
                logger.warning(
                    "[SAAS_BILLING] CAS preserved authoritative state=%s for %s (blocked downgrade to %s)",
                    actual.get("status"),
                    generated_invoice_id,
                    target_status,
                )
            return actual
        except Exception as mark_err:
            logger.error("[SAAS_BILLING] Failed marking %s for %s: %s", target_status, generated_invoice_id, mark_err)
            return None

    xendit_api_url = (os.environ.get("XENDIT_API_URL") or "https://api.xendit.co").rstrip("/")
    basic_token = base64.b64encode(f"{xendit_key}:".encode("utf-8")).decode("ascii")
    xendit_headers = {
        "Authorization": f"Basic {basic_token}",
        "Content-Type": "application/json",
    }
    xendit_payload: Dict[str, Any] = {
        "external_id": xendit_external_id,
        "amount": lifecycle["invoice_amount"],
        "currency": "IDR",
        "invoice_duration": 86400,
        "description": (
            f"{'Add-On' if target['purchase_type'] == 'ADDON' else 'Paket'} "
            f"{target['display_name']} ({target['duration_months']} bln) - {tenant.get('name') or clean_slug}"
        ),
        "available_qr_codes": [{"qr_code_type": "QRIS"}],
        "items": [
            {
                "name": target["display_name"],
                "quantity": 1,
                "price": lifecycle["invoice_amount"],
                "category": "SAAS_ADDON" if target["purchase_type"] == "ADDON" else "SAAS_SUBSCRIPTION",
            }
        ],
        "metadata": {
            "billing_domain": "SAAS_BILLING",
            "tenant_id": tenant["id"],
            "tenant_slug": clean_slug,
            "purchase_type": target["purchase_type"],
            "target_sku": target["target_sku"],
            "duration_months": target["duration_months"],
            "invoice_id": generated_invoice_id,
            "gross_amount": lifecycle["gross_amount"],
            "ssot_amount_idr": target["ssot_amount_idr"],
            "proration_credit_idr": lifecycle["proration_credit_idr"],
            "unique_code": lifecycle["unique_code"],
            "invoice_amount": lifecycle["invoice_amount"],
            "commission_eligible": target["commission_eligible"],
        },
    }

    formatted_phone = _format_xendit_phone(merchant_phone or t_meta.get("whatsapp"))
    effective_email = str(customer_email or t_meta.get("email") or "").strip()
    if formatted_phone:
        customer_obj: Dict[str, Any] = {
            "given_names": merchant_name or tenant.get("name") or clean_slug,
            "mobile_number": formatted_phone,
        }
        if effective_email:
            customer_obj["email"] = effective_email
        xendit_payload["customer"] = customer_obj
    if effective_email:
        xendit_payload["payer_email"] = effective_email

    # 1. Primary Direct Dynamic QRIS via Xendit /qr_codes (OnlineBoost pattern)
    app_domain = (os.environ.get("APP_DOMAIN") or "https://api.boontrack.com").rstrip("/")
    qris_callback_url = f"{app_domain}/api/v1/payments/xendit/callback"
    qris_headers = {
        "Authorization": f"Basic {basic_token}",
        "Content-Type": "application/json",
        "api-version": "2022-07-31",
        "Idempotency-Key": f"qris:{clean_idempotency_key}" if clean_idempotency_key else xendit_external_id,
    }
    qris_payload: Dict[str, Any] = {
        "reference_id": xendit_external_id,
        "external_id": xendit_external_id,
        "type": "DYNAMIC",
        "currency": "IDR",
        "amount": int(lifecycle["invoice_amount"]),
        "callback_url": qris_callback_url,
    }

    direct_qr_string: Optional[str] = None
    direct_qr_id: Optional[str] = None
    direct_reference_id: Optional[str] = None
    direct_expires_at: Optional[str] = None
    qris_error_note: Optional[str] = None

    should_attempt_direct_qris = qris_http_post is not None or http_post is None
    if should_attempt_direct_qris:
        qris_poster = qris_http_post or _default_xendit_qris_http_post
        try:
            q_status, q_data = await qris_poster(f"{xendit_api_url}/qr_codes", qris_headers, qris_payload)
            if 200 <= q_status < 300 and isinstance(q_data, dict):
                cand_qr = str(q_data.get("qr_string") or "").strip()
                if cand_qr:
                    direct_qr_string = cand_qr
                    direct_qr_id = str(q_data.get("id") or q_data.get("qr_id") or "").strip() or None
                    direct_reference_id = str(
                        q_data.get("reference_id") or q_data.get("external_id") or xendit_external_id
                    ).strip()
                    direct_expires_at = str(
                        q_data.get("expires_at") or q_data.get("expired_at") or ""
                    ).strip() or None
                else:
                    qris_error_note = "XENDIT_QRIS_MISSING_QR_STRING"
            else:
                qris_error_note = f"XENDIT_QRIS_HTTP_{q_status}"
        except Exception as qris_err:
            qris_error_note = str(qris_err)
            logger.warning(
                "[SAAS_BILLING] Direct Dynamic QRIS (/qr_codes) failed for %s (%s); falling back to /v2/invoices.",
                generated_invoice_id,
                qris_err,
            )

    # 2. Fallback / Complementary Xendit Invoice (/v2/invoices)
    poster = http_post or _default_xendit_http_post
    x_status: int = 0
    x_data: Optional[Dict[str, Any]] = None
    invoice_call_error: Optional[str] = None
    invoice_call_status_code: int = 502
    invoice_err_code: str = "XENDIT_INVOICE_FAILED"
    invoice_err_msg: str = "Gagal menerbitkan invoice Xendit."
    invoice_is_definitive_4xx: bool = False

    try:
        x_status, x_data = await poster(f"{xendit_api_url}/v2/invoices", xendit_headers, xendit_payload)
    except Exception as fetch_err:
        invoice_call_error = str(fetch_err)
        invoice_err_code = "XENDIT_INVOICE_UNREACHABLE"
        invoice_err_msg = (
            "Status penerbitan invoice di Xendit belum terkonfirmasi (timeout/jaringan). "
            "Gunakan retry dengan idempotency key yang sama atau jalur recovery."
        )
        if direct_qr_string:
            logger.warning(
                "[SAAS_BILLING] Fallback /v2/invoices failed for %s (%s), continuing with primary Dynamic QRIS.",
                generated_invoice_id,
                fetch_err,
            )
        else:
            # G2-06 & P1-B: CAS-protected PROVIDER_UNKNOWN; never downgrade concurrent SETTLED
            concurrent_row = _mark_provider_outcome(
                "PROVIDER_UNKNOWN",
                "XENDIT_INVOICE_UNREACHABLE",
                str(fetch_err),
                {"provider_outcome": "AMBIGUOUS_NETWORK_OR_TIMEOUT", "qris_error": qris_error_note},
            )
            if concurrent_row and str(concurrent_row.get("status") or "").strip().upper() in ("SETTLED", "PENDING"):
                return _build_existing_invoice_response(
                    concurrent_row,
                    target=target,
                    attribution=attribution,
                    is_upgrade=lifecycle["is_upgrade"],
                    is_renewal=lifecycle["is_renewal"],
                    idempotent_replay=False,
                )
            return {
                "success": False,
                "status_code": 502,
                "fail_closed": True,
                "status": "PROVIDER_UNKNOWN",
                "recoverable": True,
                "invoice_id": generated_invoice_id,
                "external_id": xendit_external_id,
                "error": "XENDIT_INVOICE_UNREACHABLE",
                "message": invoice_err_msg,
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }

    if invoice_call_error is None and (x_status < 200 or x_status >= 300 or not isinstance(x_data, dict)):
        invoice_err_code = str((x_data or {}).get("error_code") or (x_data or {}).get("error") or "XENDIT_INVOICE_FAILED")
        invoice_err_msg = str((x_data or {}).get("message") or "Gagal menerbitkan invoice Xendit.")
        invoice_is_definitive_4xx = (400 <= x_status < 500) and (x_status not in (408, 429))
        invoice_call_status_code = 403 if x_status == 403 else 502
        invoice_call_error = f"HTTP_{x_status}:{invoice_err_code}"
        if direct_qr_string:
            logger.warning(
                "[SAAS_BILLING] Fallback /v2/invoices returned HTTP %s for %s, continuing with primary Dynamic QRIS.",
                x_status,
                generated_invoice_id,
            )
        else:
            local_err_status = "PROVIDER_FAILED" if invoice_is_definitive_4xx else "PROVIDER_UNKNOWN"
            concurrent_row = _mark_provider_outcome(
                local_err_status,
                invoice_err_code,
                invoice_err_msg,
                {
                    "provider_http_status": x_status,
                    "provider_outcome": "DEFINITIVE_4XX" if invoice_is_definitive_4xx else "AMBIGUOUS_PROVIDER_ERROR",
                    "qris_error": qris_error_note,
                },
            )
            if concurrent_row and str(concurrent_row.get("status") or "").strip().upper() in ("SETTLED", "PENDING"):
                return _build_existing_invoice_response(
                    concurrent_row,
                    target=target,
                    attribution=attribution,
                    is_upgrade=lifecycle["is_upgrade"],
                    is_renewal=lifecycle["is_renewal"],
                    idempotent_replay=False,
                )
            return {
                "success": False,
                "status_code": invoice_call_status_code,
                "fail_closed": True,
                "status": local_err_status,
                "recoverable": not invoice_is_definitive_4xx,
                "invoice_id": generated_invoice_id,
                "external_id": xendit_external_id,
                "error": invoice_err_code,
                "message": invoice_err_msg,
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }

    inv_data_dict = x_data if (invoice_call_error is None and isinstance(x_data, dict)) else {}
    provider_invoice_id = str(inv_data_dict.get("id") or direct_qr_id or "").strip()
    external_id = str(
        inv_data_dict.get("external_id") or direct_reference_id or xendit_external_id
    ).strip()
    invoice_url = str(inv_data_dict.get("invoice_url") or inv_data_dict.get("web_pay_url") or "").strip() or None
    invoice_qr_string = _extract_qr_string_from_xendit_response(inv_data_dict) if inv_data_dict else None
    qr_string = direct_qr_string or invoice_qr_string
    resolved_reference_id = direct_reference_id or external_id
    resolved_expires_at = direct_expires_at or (
        str(inv_data_dict.get("expiry_date") or "").strip() or None
    )

    if not provider_invoice_id:
        concurrent_row = _mark_provider_outcome(
            "PROVIDER_UNKNOWN",
            "XENDIT_INVALID_INVOICE_RESPONSE",
            "Respons gateway Xendit tidak menyertakan provider invoice ID.",
            {"provider_http_status": x_status, "provider_outcome": "AMBIGUOUS_2XX_MISSING_ID"},
        )
        if concurrent_row and str(concurrent_row.get("status") or "").strip().upper() in ("SETTLED", "PENDING"):
            return _build_existing_invoice_response(
                concurrent_row,
                target=target,
                attribution=attribution,
                is_upgrade=lifecycle["is_upgrade"],
                is_renewal=lifecycle["is_renewal"],
                idempotent_replay=False,
            )
        return {
            "success": False,
            "status_code": 502,
            "fail_closed": True,
            "status": "PROVIDER_UNKNOWN",
            "recoverable": True,
            "invoice_id": generated_invoice_id,
            "external_id": xendit_external_id,
            "error": "XENDIT_INVALID_INVOICE_RESPONSE",
            "message": "Respons gateway Xendit tidak menyertakan provider invoice ID.",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    if not invoice_url and not qr_string:
        concurrent_row = _mark_provider_outcome(
            "PROVIDER_UNKNOWN",
            "CHECKOUT_URL_UNAVAILABLE",
            "Respons gateway Xendit tidak menyertakan invoice_url maupun qr_string.",
            {
                "provider_http_status": x_status,
                "provider_invoice_id": provider_invoice_id,
                "provider_outcome": "AMBIGUOUS_2XX_MISSING_CHECKOUT",
            },
        )
        if concurrent_row and str(concurrent_row.get("status") or "").strip().upper() in ("SETTLED", "PENDING"):
            return _build_existing_invoice_response(
                concurrent_row,
                target=target,
                attribution=attribution,
                is_upgrade=lifecycle["is_upgrade"],
                is_renewal=lifecycle["is_renewal"],
                idempotent_replay=False,
            )
        return {
            "success": False,
            "status_code": 502,
            "fail_closed": True,
            "status": "PROVIDER_UNKNOWN",
            "recoverable": True,
            "invoice_id": generated_invoice_id,
            "external_id": external_id,
            "error": "CHECKOUT_URL_UNAVAILABLE",
            "message": "Respons gateway Xendit tidak menyertakan invoice_url maupun qr_string.",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    qris_info = (
        inv_data_dict.get("available_qr_codes")
        if isinstance(inv_data_dict.get("available_qr_codes"), list)
        else ([{"qr_code_type": "QRIS", "qr_string": qr_string, "qr_id": direct_qr_id}] if qr_string else None)
    )

    try:
        upd_res = (
            db.table("saas_billing_invoices")
            .update({
                "xendit_invoice_id": provider_invoice_id,
                "xendit_external_id": external_id,
                "invoice_url": invoice_url,
                "qr_string": qr_string,
                "status": "PENDING",
                "metadata": {
                    **reserved_metadata,
                    "provider_invoice_id": provider_invoice_id,
                    "external_id": external_id,
                    "reference_id": resolved_reference_id,
                    "invoice_url": invoice_url,
                    "qr_id": direct_qr_id,
                    "expires_at": resolved_expires_at,
                    "qris_info": qris_info,
                    **({"qris_error": qris_error_note} if qris_error_note else {}),
                    **({"invoice_fallback_error": invoice_call_error} if invoice_call_error else {}),
                },
                "updated_at": format_wib_iso(),
            })
            .eq("invoice_id", generated_invoice_id)
            .eq("status", "PENDING_PROVIDER")
            .execute()
        )
        updated_row = _extract_single_row(upd_res)
    except Exception as upd_err:
        logger.error(
            "[SAAS_BILLING] CRITICAL: Invoice UPDATE failed after Xendit /v2/invoices succeeded "
            "(pre-reserved PENDING_PROVIDER remains recoverable by xendit_external_id=%s): %s",
            external_id,
            upd_err,
        )
        return {
            "success": False,
            "status_code": 500,
            "fail_closed": True,
            "invoice_id": generated_invoice_id,
            "provider_invoice_id": provider_invoice_id,
            "external_id": external_id,
            "error": str(upd_err) or "INVOICE_UPDATE_FAILED",
            "message": "Invoice Xendit terbuat namun gagal sinkronisasi status lokal; gunakan jalur recovery PENDING_PROVIDER.",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    if not updated_row:
        actual_row = _reread_invoice_authoritative()
        if actual_row:
            actual_status = str(actual_row.get("status") or "").strip().upper()
            if actual_status in ("SETTLED", "PENDING"):
                logger.info(
                    "[SAAS_BILLING] Post-Xendit CAS skipped overwrite; returning authoritative status=%s for %s",
                    actual_status,
                    generated_invoice_id,
                )
                return _build_existing_invoice_response(
                    actual_row,
                    target=target,
                    attribution=attribution,
                    is_upgrade=lifecycle["is_upgrade"],
                    is_renewal=lifecycle["is_renewal"],
                    idempotent_replay=False,
                )
            return {
                "success": False,
                "status_code": 409,
                "fail_closed": True,
                "invoice": actual_row,
                "invoice_id": generated_invoice_id,
                "provider_invoice_id": provider_invoice_id,
                "external_id": external_id,
                "status": actual_status,
                "error": f"INVOICE_STATUS_CONFLICT_{actual_status}",
                "attribution": attribution,
                "is_upgrade": lifecycle["is_upgrade"],
                "is_renewal": lifecycle["is_renewal"],
            }
        return {
            "success": False,
            "status_code": 500,
            "fail_closed": True,
            "invoice_id": generated_invoice_id,
            "provider_invoice_id": provider_invoice_id,
            "external_id": external_id,
            "error": "INVOICE_UPDATE_FAILED",
            "attribution": attribution,
            "is_upgrade": lifecycle["is_upgrade"],
            "is_renewal": lifecycle["is_renewal"],
        }

    return {
        "success": True,
        "status_code": 200,
        "invoice": updated_row,
        "invoice_id": generated_invoice_id,
        "provider_invoice_id": provider_invoice_id,
        "external_id": external_id,
        "reference_id": resolved_reference_id,
        "invoice_url": invoice_url,
        "qr_string": qr_string,
        "qr_id": direct_qr_id,
        "expires_at": resolved_expires_at,
        "gross_amount": lifecycle["gross_amount"],
        "ssot_amount_idr": target["ssot_amount_idr"],
        "proration_credit_idr": lifecycle["proration_credit_idr"],
        "unique_code": lifecycle["unique_code"],
        "invoice_amount": lifecycle["invoice_amount"],
        "payable_amount_idr": lifecycle["payable_amount_idr"],
        "amount": lifecycle["invoice_amount"],
        "purchase_type": target["purchase_type"],
        "target_sku": target["target_sku"],
        "plan_tier": target["canonical_tier"],
        "addon_sku": target["ui_sku"] or (target["target_sku"] if target["purchase_type"] == "ADDON" else None),
        "duration_months": target["duration_months"],
        "commission_eligible": target["commission_eligible"],
        "eligibility_reason": target["eligibility_reason"],
        "inclusive_ppn": target["inclusive_ppn"],
        "attribution": attribution,
        "is_upgrade": lifecycle["is_upgrade"],
        "is_renewal": lifecycle["is_renewal"],
        "payment_rail": "XENDIT",
        "status": "PENDING",
    }


async def recover_pending_provider_invoice(
    *,
    invoice_id: str,
    tenant_id: str,
    xendit_api_key: Optional[str] = None,
    supabase: Any = None,
    http_get: Optional[Callable] = None,
) -> Dict[str, Any]:
    """Reconciles a stuck PENDING_PROVIDER or PROVIDER_UNKNOWN invoice against Xendit GET /v2/invoices?external_id=..."""
    if not is_valid_uuid(tenant_id):
        return {"success": False, "status_code": 400, "outcome": "INVALID_TENANT_UUID", "error": "INVALID_TENANT_UUID"}

    db = supabase if supabase is not None else _default_supabase_getter()
    if db is None:
        return {"success": False, "status_code": 503, "outcome": "DB_UNAVAILABLE", "error": "DB_UNAVAILABLE"}

    try:
        inv_res = (
            db.table("saas_billing_invoices")
            .select("*")
            .eq("invoice_id", str(invoice_id or "").strip())
            .maybe_single()
            .execute()
        )
        inv = _extract_single_row(inv_res)
    except Exception as err:
        return {"success": False, "status_code": 503, "outcome": "DB_LOOKUP_FAILED", "error": str(err)}

    if not inv:
        return {"success": False, "status_code": 404, "outcome": "INVOICE_NOT_FOUND", "error": "INVOICE_NOT_FOUND"}

    if str(inv.get("tenant_id") or "").strip().lower() != tenant_id.strip().lower():
        return {"success": False, "status_code": 403, "outcome": "CROSS_TENANT_MISMATCH", "error": "TENANT_MISMATCH"}

    cur_status = str(inv.get("status") or "").strip().upper()
    if cur_status == "SETTLED":
        return {"success": True, "status_code": 200, "outcome": "ALREADY_SETTLED", "invoice": inv}
    if cur_status not in RECOVERABLE_PROVIDER_STATUSES:
        return {"success": True, "status_code": 200, "outcome": f"NO_RECOVERY_NEEDED_{cur_status}", "invoice": inv}

    xendit_key = str(
        xendit_api_key
        if xendit_api_key is not None
        else (os.environ.get("XENDIT_SECRET_KEY") or os.environ.get("XENDIT_API_KEY") or "")
    ).strip()
    if not xendit_key:
        return {"success": False, "status_code": 503, "outcome": "BILLING_SERVICE_UNAVAILABLE", "error": "BILLING_SERVICE_UNAVAILABLE"}

    external_id = str(inv.get("xendit_external_id") or inv.get("invoice_id") or "").strip()
    xendit_api_url = (os.environ.get("XENDIT_API_URL") or "https://api.xendit.co").rstrip("/")
    basic_token = base64.b64encode(f"{xendit_key}:".encode("utf-8")).decode("ascii")
    headers = {"Authorization": f"Basic {basic_token}"}
    getter = http_get or _default_xendit_http_get

    try:
        x_status, x_body = await getter(
            f"{xendit_api_url}/v2/invoices?external_id={quote(external_id, safe='')}",
            headers,
        )
    except Exception as err:
        return {"success": False, "status_code": 502, "outcome": "PROVIDER_LOOKUP_UNREACHABLE", "error": str(err)}

    if x_status < 200 or x_status >= 300:
        return {"success": False, "status_code": 502, "outcome": "PROVIDER_LOOKUP_FAILED", "error": f"HTTP_{x_status}"}

    records = x_body if isinstance(x_body, list) else ([x_body] if isinstance(x_body, dict) and x_body.get("id") else [])
    if not records:
        try:
            upd = (
                db.table("saas_billing_invoices")
                .update({
                    "status": "PROVIDER_FAILED",
                    "metadata": {
                        **(inv.get("metadata") if isinstance(inv.get("metadata"), dict) else {}),
                        "recovered_from": cur_status,
                        "recovery_result": "PROVIDER_RECORD_NOT_FOUND",
                    },
                    "updated_at": format_wib_iso(),
                })
                .eq("invoice_id", inv["invoice_id"])
                .eq("status", cur_status)
                .execute()
            )
            updated_rec = _extract_single_row(upd)
            if updated_rec is None:
                rr = (
                    db.table("saas_billing_invoices")
                    .select("*")
                    .eq("invoice_id", inv["invoice_id"])
                    .maybe_single()
                    .execute()
                )
                actual_rec = _extract_single_row(rr)
                if actual_rec and str(actual_rec.get("status") or "").strip().upper() == "SETTLED":
                    return {"success": True, "status_code": 200, "outcome": "ALREADY_SETTLED", "invoice": actual_rec}
                if actual_rec:
                    actual_st = str(actual_rec.get("status") or "").strip().upper()
                    return {"success": True, "status_code": 200, "outcome": f"NO_RECOVERY_NEEDED_{actual_st}", "invoice": actual_rec}
            return {
                "success": True,
                "status_code": 200,
                "outcome": "RECOVERED_AS_PROVIDER_FAILED",
                "invoice": updated_rec or {**inv, "status": "PROVIDER_FAILED"},
            }
        except Exception as err:
            return {"success": False, "status_code": 503, "outcome": "RECOVERY_UPDATE_FAILED", "error": str(err)}

    prov = records[0]
    prov_id = str(prov.get("id") or "").strip()
    prov_status = str(prov.get("status") or "PENDING").strip().upper()
    invoice_url = str(prov.get("invoice_url") or prov.get("web_pay_url") or "").strip() or None
    qr_string = _extract_qr_string_from_xendit_response(prov)

    if prov_status in SETTLED_WEBHOOK_STATUSES:
        raw_paid = prov.get("paid_amount", prov.get("amount"))
        settle_res = await settle_saas_billing_webhook(
            raw_body=json.dumps(prov, sort_keys=True),
            payload={
                **prov,
                "external_id": external_id,
                "id": prov_id,
                "status": prov_status,
                "paid_amount": raw_paid,
                "currency": prov.get("currency", "IDR"),
                "event_id": f"recover:{prov_id}:{prov_status}",
            },
            require_signature=False,
            supabase=db,
            enforce_stage3_hold=False,
        )
        return {
            **settle_res,
            "recovered_from": cur_status,
        }

    next_status = "EXPIRED" if prov_status == "EXPIRED" else ("FAILED" if prov_status in ("FAILED", "VOID", "CANCELLED") else "PENDING")
    try:
        upd = (
            db.table("saas_billing_invoices")
            .update({
                "xendit_invoice_id": prov_id or inv.get("xendit_invoice_id"),
                "invoice_url": invoice_url,
                "qr_string": qr_string,
                "status": next_status,
                "metadata": {
                    **(inv.get("metadata") if isinstance(inv.get("metadata"), dict) else {}),
                    "recovered_from": cur_status,
                    "provider_invoice_id": prov_id,
                },
                "updated_at": format_wib_iso(),
            })
            .eq("invoice_id", inv["invoice_id"])
            .eq("status", cur_status)
            .execute()
        )
        updated_rec = _extract_single_row(upd)
        if updated_rec is None:
            rr = (
                db.table("saas_billing_invoices")
                .select("*")
                .eq("invoice_id", inv["invoice_id"])
                .maybe_single()
                .execute()
            )
            actual_rec = _extract_single_row(rr)
            if actual_rec and str(actual_rec.get("status") or "").strip().upper() == "SETTLED":
                return {"success": True, "status_code": 200, "outcome": "ALREADY_SETTLED", "invoice": actual_rec}
            if actual_rec:
                actual_st = str(actual_rec.get("status") or "").strip().upper()
                return {"success": True, "status_code": 200, "outcome": f"NO_RECOVERY_NEEDED_{actual_st}", "invoice": actual_rec}
        return {
            "success": True,
            "status_code": 200,
            "outcome": f"RECOVERED_TO_{next_status}",
            "recovered_from": cur_status,
            "invoice": updated_rec or {**inv, "status": next_status, "xendit_invoice_id": prov_id},
        }
    except Exception as err:
        return {"success": False, "status_code": 503, "outcome": "RECOVERY_UPDATE_FAILED", "error": str(err)}


def is_saas_billing_reference_in_db(reference_id: str, supabase: Any = None) -> bool:
    """Checks whether reference_id / external_id belongs to a persisted saas_billing_invoices record."""
    clean_ref = str(reference_id or "").strip()
    if not clean_ref:
        return False
    db = supabase if supabase is not None else _default_supabase_getter()
    if db is None:
        return False
    try:
        for col in ("xendit_external_id", "invoice_id", "xendit_invoice_id"):
            res = db.table("saas_billing_invoices").select("invoice_id").eq(col, clean_ref).limit(1).execute()
            if getattr(res, "data", None):
                return True
    except Exception as err:
        logger.debug("[SAAS_BILLING] is_saas_billing_reference_in_db check error for %s: %s", clean_ref, err)
    return False


def is_saas_billing_webhook_payload(payload: Dict[str, Any], external_id: str = "") -> bool:
    """Identifies whether an inbound Xendit webhook payload belongs to SaaS Billing."""
    if not isinstance(payload, dict):
        return False
    data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    ext = str(
        external_id
        or data_obj.get("external_id")
        or data_obj.get("reference_id")
        or payload.get("external_id")
        or payload.get("invoice_id")
        or ""
    ).strip().upper()
    if any(ext.startswith(prefix) for prefix in SAAS_EXTERNAL_ID_PREFIXES):
        return True

    for meta_candidate in (payload.get("metadata"), data_obj.get("metadata")):
        if isinstance(meta_candidate, dict):
            if str(meta_candidate.get("billing_domain") or "").strip().upper() == "SAAS_BILLING":
                return True
            if str(meta_candidate.get("purchase_type") or "").strip().upper() in ("TIER", "ADDON"):
                return True
    return False


def verify_xendit_saas_webhook_signature(
    *,
    raw_body: str,
    callback_token_header: Optional[str] = None,
    hmac_signature_header: Optional[str] = None,
    secret: Optional[str] = None,
) -> bool:
    """Constant-time verification of Xendit x-callback-token or x-webhook-signature."""
    expected_secret = str(
        secret
        if secret is not None
        else (
            os.environ.get("XENDIT_WEBHOOK_VERIFICATION_TOKEN")
            or os.environ.get("XENDIT_CALLBACK_TOKEN")
            or ""
        )
    ).strip()
    if not expected_secret:
        return False

    provided_token = str(callback_token_header or "").strip()
    if provided_token:
        a = hashlib.sha256(provided_token.encode("utf-8")).digest()
        b = hashlib.sha256(expected_secret.encode("utf-8")).digest()
        return hmac.compare_digest(a, b)

    provided_hmac = str(hmac_signature_header or "").strip().lower()
    if provided_hmac.startswith("sha256="):
        provided_hmac = provided_hmac[len("sha256="):]
    if provided_hmac:
        expected_hmac = hmac.new(
            expected_secret.encode("utf-8"),
            (raw_body or "").encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().lower()
        a = hashlib.sha256(provided_hmac.encode("utf-8")).digest()
        b = hashlib.sha256(expected_hmac.encode("utf-8")).digest()
        return hmac.compare_digest(a, b)

    return False


async def settle_saas_billing_webhook(
    *,
    raw_body: str,
    payload: Dict[str, Any],
    callback_token_header: Optional[str] = None,
    hmac_signature_header: Optional[str] = None,
    webhook_secret: Optional[str] = None,
    require_signature: bool = True,
    now: Optional[datetime] = None,
    supabase: Any = None,
    enforce_stage3_hold: bool = True,
) -> Dict[str, Any]:
    """Authoritative SaaS Billing webhook settlement executor (Core single ingress)."""
    if enforce_stage3_hold and is_stage3_billing_hold_active():
        return {
            "success": False,
            "status_code": 403,
            "outcome": SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE,
            "error": SAAS_BILLING_WEBHOOK_STAGE3_HOLD_CODE,
            "detail": STAGE3_BILLING_HOLD_MESSAGE,
        }

    if require_signature:
        if not verify_xendit_saas_webhook_signature(
            raw_body=raw_body,
            callback_token_header=callback_token_header,
            hmac_signature_header=hmac_signature_header,
            secret=webhook_secret,
        ):
            return {
                "success": False,
                "status_code": 401,
                "outcome": "INVALID_WEBHOOK_SIGNATURE",
                "error": "INVALID_WEBHOOK_SIGNATURE",
            }

    db = supabase if supabase is not None else _default_supabase_getter()
    if db is None:
        return {
            "success": False,
            "status_code": 503,
            "outcome": "DB_UNAVAILABLE",
            "error": "DB_UNAVAILABLE",
        }

    body = payload if isinstance(payload, dict) else {}
    cur_now = now or datetime.now(timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=timezone.utc)
    data_obj = body.get("data") if isinstance(body.get("data"), dict) else {}

    invoice_lookup_id = str(
        body.get("external_id")
        or data_obj.get("external_id")
        or data_obj.get("reference_id")
        or body.get("invoice_id")
        or body.get("id")
        or data_obj.get("id")
        or ""
    ).strip()
    xendit_id = str(body.get("id") or data_obj.get("id") or body.get("xendit_invoice_id") or "").strip()

    if not invoice_lookup_id and not xendit_id:
        return {
            "success": False,
            "status_code": 400,
            "outcome": "INVOICE_IDENTIFIER_REQUIRED",
            "error": "INVOICE_IDENTIFIER_REQUIRED",
        }

    raw_status = str(
        body.get("status")
        or data_obj.get("status")
        or body.get("payment_status")
        or body.get("transaction_status")
        or ""
    ).strip().upper()
    is_settled = raw_status in SETTLED_WEBHOOK_STATUSES
    is_non_settled = raw_status in NON_SETTLED_WEBHOOK_STATUSES

    if not is_settled and not is_non_settled:
        return {
            "success": False,
            "status_code": 400,
            "outcome": "UNRECOGNIZED_WEBHOOK_STATUS",
            "error": "UNRECOGNIZED_WEBHOOK_STATUS",
        }

    raw_currency = ""
    if isinstance(body.get("currency"), str):
        raw_currency = body["currency"].strip().upper()
    elif isinstance(data_obj.get("currency"), str):
        raw_currency = data_obj["currency"].strip().upper()

    raw_paid_amount = body.get("paid_amount")
    if raw_paid_amount is None:
        raw_paid_amount = data_obj.get("paid_amount")
    is_qr_payment_event = str(body.get("event") or "").strip().lower() == "qr.payment"
    if raw_paid_amount is None and (is_qr_payment_event or data_obj.get("qr_id") or data_obj.get("reference_id")):
        raw_paid_amount = data_obj.get("amount") if data_obj.get("amount") is not None else body.get("amount")

    parsed_paid_amount: Optional[int] = None
    if is_settled:
        if raw_currency != "IDR":
            return {
                "success": False,
                "status_code": 400,
                "outcome": "INVALID_CURRENCY",
                "error": "CURRENCY_NOT_IDR",
            }
        if isinstance(raw_paid_amount, bool) or not isinstance(raw_paid_amount, (int, float)):
            return {
                "success": False,
                "status_code": 400,
                "outcome": "INVALID_PAID_AMOUNT",
                "error": "PAID_AMOUNT_REQUIRED",
            }
        if not math.isfinite(raw_paid_amount) or raw_paid_amount < 0:
            return {
                "success": False,
                "status_code": 400,
                "outcome": "INVALID_PAID_AMOUNT",
                "error": "PAID_AMOUNT_REQUIRED",
            }
        if isinstance(raw_paid_amount, float) and not raw_paid_amount.is_integer():
            return {
                "success": False,
                "status_code": 422,
                "outcome": "INVALID_IDR_AMOUNT",
                "error": "INVALID_IDR_AMOUNT",
            }
        parsed_paid_amount = int(raw_paid_amount)

    meta_top = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    meta_data = data_obj.get("metadata") if isinstance(data_obj.get("metadata"), dict) else {}
    payload_tenant_id_raw = body.get("tenant_id") or meta_top.get("tenant_id") or meta_data.get("tenant_id")
    payload_tenant_id: Optional[str] = None
    if payload_tenant_id_raw is not None and str(payload_tenant_id_raw).strip() != "":
        trimmed_tid = str(payload_tenant_id_raw).strip()
        if not is_valid_uuid(trimmed_tid):
            return {
                "success": False,
                "status_code": 403,
                "outcome": "CROSS_TENANT_MISMATCH",
                "error": "TENANT_MISMATCH",
            }
        payload_tenant_id = trimmed_tid

    payload_tenant_slug_raw = body.get("tenant_slug") or meta_top.get("tenant_slug") or meta_data.get("tenant_slug")
    payload_tenant_slug = (
        str(payload_tenant_slug_raw).strip().lower()
        if payload_tenant_slug_raw is not None and str(payload_tenant_slug_raw).strip()
        else None
    )

    event_id = str(
        body.get("event_id")
        or body.get("callback_id")
        or (f"{xendit_id}:{raw_status}" if (xendit_id and raw_status) else f"{invoice_lookup_id}:{raw_status}")
    ).strip()

    digest_source = raw_body if raw_body else json.dumps(body, sort_keys=True, separators=(",", ":"))
    payload_digest = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()

    event_ts_raw = (
        body.get("paid_at")
        or body.get("updated")
        or data_obj.get("updated")
        or data_obj.get("created")
        or body.get("created")
        or body.get("created_at")
        or cur_now.isoformat()
    )
    parsed_event_ts = _parse_iso_datetime(event_ts_raw) or cur_now

    rpc_fn = getattr(db, "rpc", None)
    if not callable(rpc_fn):
        return {
            "success": False,
            "status_code": 503,
            "outcome": "SETTLEMENT_RPC_UNAVAILABLE",
            "error": "SETTLEMENT_RPC_UNAVAILABLE",
        }

    try:
        rpc_exec = rpc_fn(
            "fn_settle_saas_billing_webhook",
            {
                "p_provider_event_id": event_id,
                "p_invoice_lookup_id": invoice_lookup_id or None,
                "p_xendit_invoice_id": xendit_id or None,
                "p_event_status": raw_status or "UNKNOWN",
                "p_paid_amount": parsed_paid_amount if is_settled else None,
                "p_currency": raw_currency or ("" if is_settled else "IDR"),
                "p_event_timestamp": parsed_event_ts.isoformat(),
                "p_payload_digest": payload_digest,
                "p_payload_tenant_id": payload_tenant_id,
                "p_payload_tenant_slug": payload_tenant_slug,
            },
        ).execute()
        rpc_data = getattr(rpc_exec, "data", None)
    except Exception as rpc_err:
        logger.error("[SAAS_BILLING_WEBHOOK] RPC fn_settle_saas_billing_webhook failed: %s", rpc_err)
        return {
            "success": False,
            "status_code": 503,
            "outcome": "SETTLEMENT_RPC_FAILED",
            "error": "SETTLEMENT_RPC_FAILED",
        }

    if not isinstance(rpc_data, dict):
        return {
            "success": False,
            "status_code": 500,
            "outcome": "SETTLEMENT_RPC_INVALID_RESPONSE",
            "error": "SETTLEMENT_RPC_INVALID_RESPONSE",
        }

    success = bool(rpc_data.get("success"))
    raw_code = rpc_data.get("status_code")
    status_code = raw_code if isinstance(raw_code, int) and 200 <= raw_code < 600 else (200 if success else 500)

    result: Dict[str, Any] = {
        "success": success,
        "status_code": status_code,
        "outcome": str(rpc_data.get("outcome") or "UNKNOWN"),
    }
    if rpc_data.get("is_duplicate"):
        result["is_duplicate"] = True
    if rpc_data.get("ignored_out_of_order"):
        result["ignored_out_of_order"] = True
    if rpc_data.get("invoice") is not None:
        result["invoice"] = rpc_data["invoice"]
    if rpc_data.get("subscription") is not None:
        result["subscription"] = rpc_data["subscription"]
    if rpc_data.get("error"):
        result["error"] = str(rpc_data["error"])
    return result
