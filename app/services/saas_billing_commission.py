"""Core SaaS Billing Affiliate & Account Manager Commission Calculator (D-09).

Rules:
- Commission is calculated strictly on net catalog price (excluding PPN/tax and gateway fees).
- Only paid Shop Tiers (Starter, Ads Performance, Team Scale) earn commission;
  Add-Ons, Templates, and Free Tier always earn 0%.
- Split models:
  * AM direct sale: 0% Affiliate + 30% AM (30% total)
  * Affiliate recruited by AM: 25% Affiliate + 5% AM rollover (30% total)
  * Independent Affiliate: 25% Affiliate + 0% AM (25% total)
- Ratified D-09 sub-decisions:
  * holding_period_days = 14 calendar days from SETTLED (`PENDING_HOLD` -> `HOLD_CLEARED`
    only after `settled_at + 14 days` without refund/chargeback).
  * final_am_attribution_lock = True (AM attribution & Affiliate->AM relation locked
    immutably from the purchase snapshot).
  * payout_eligible = False (hard fail-closed lock with
    payout_blocked_reason = "STAGE_3_BILLING_HOLD_AND_GATE_DE_NOT_AUTHORIZED").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import os
from typing import Any, Mapping

DEFAULT_HOLDING_PERIOD_DAYS = 14
DEFAULT_FINAL_AM_ATTRIBUTION_LOCK = True
PAYOUT_BLOCKED_REASON = "STAGE_3_BILLING_HOLD_AND_GATE_DE_NOT_AUTHORIZED"

COMMISSION_ELIGIBLE_TIER_SKUS: frozenset[str] = frozenset(
    {
        "SHOP-TIER-STARTER-M30",
        "SHOP-TIER-ADS-PERFORMANCE-M30",
        "SHOP-TIER-TEAM-SCALE-M30",
        "SHOP-TIER-STARTER-A12",
        "SHOP-TIER-ADS-PERFORMANCE-A12",
        "SHOP-TIER-TEAM-SCALE-A12",
    }
)


class SaaSCommissionPayoutLockedError(PermissionError):
    def __init__(self, code: str = "BILLING_COMMISSION_PAYOUT_LOCKED"):
        self.code = code
        super().__init__(code)


def _quantize_idr(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def get_holding_period_config(environ: Mapping[str, str] | None = None) -> tuple[int, bool]:
    """Return (holding_period_days, final_am_attribution_lock).

    Ratified D-09 defaults: (14, True).
    """
    env = environ if environ is not None else os.environ
    raw_days = str(env.get("SAAS_BILLING_COMMISSION_HOLDING_DAYS", "")).strip()
    holding_days = DEFAULT_HOLDING_PERIOD_DAYS
    if raw_days:
        try:
            parsed = int(raw_days)
            if parsed > 0:
                holding_days = parsed
        except ValueError:
            holding_days = DEFAULT_HOLDING_PERIOD_DAYS
    raw_lock = env.get("SAAS_BILLING_AM_ATTRIBUTION_LOCKED")
    if raw_lock is None or not str(raw_lock).strip():
        am_locked = DEFAULT_FINAL_AM_ATTRIBUTION_LOCK
    else:
        am_locked = str(raw_lock).strip().lower() == "true"
    return holding_days, am_locked


@dataclass(frozen=True)
class SaaSCommissionSnapshot:
    sku: str
    net_catalog_amount_idr: int
    commission_model: str
    affiliate_id: str | None
    am_id: str | None
    affiliate_rate_bps: int
    am_rate_bps: int
    affiliate_amount_idr: int
    am_amount_idr: int
    platform_net_idr: int
    hold_status: str
    holding_period_days: int
    final_am_attribution_locked: bool
    payout_eligible: bool
    payout_blocked_reason: str = PAYOUT_BLOCKED_REASON

    @property
    def final_am_attribution_lock(self) -> bool:
        return self.final_am_attribution_locked

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku": self.sku,
            "net_catalog_amount_idr": self.net_catalog_amount_idr,
            "commission_model": self.commission_model,
            "affiliate_id": self.affiliate_id,
            "am_id": self.am_id,
            "affiliate_rate_bps": self.affiliate_rate_bps,
            "am_rate_bps": self.am_rate_bps,
            "affiliate_amount_idr": self.affiliate_amount_idr,
            "am_amount_idr": self.am_amount_idr,
            "platform_net_idr": self.platform_net_idr,
            "hold_status": self.hold_status,
            "holding_period_days": self.holding_period_days,
            "final_am_attribution_locked": self.final_am_attribution_locked,
            "final_am_attribution_lock": self.final_am_attribution_locked,
            "payout_eligible": self.payout_eligible,
            "payout_blocked_reason": self.payout_blocked_reason,
        }


def calculate_saas_commission(
    *,
    sku: str,
    net_catalog_amount_idr: int,
    affiliate_id: str | None = None,
    am_id: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> SaaSCommissionSnapshot:
    """Calculate immutable D-09 commission snapshot strictly on net catalog price."""
    normalized_sku = str(sku or "").strip().upper()
    if isinstance(net_catalog_amount_idr, bool) or not isinstance(net_catalog_amount_idr, int) or net_catalog_amount_idr < 0:
        raise ValueError("BILLING_COMMISSION_AMOUNT_INVALID")

    clean_affiliate = str(affiliate_id or "").strip() or None
    clean_am = str(am_id or "").strip() or None
    holding_days, am_locked = get_holding_period_config(environ)

    if normalized_sku not in COMMISSION_ELIGIBLE_TIER_SKUS or net_catalog_amount_idr == 0:
        model = "NON_TIER_ZERO_COMMISSION"
        aff_bps = 0
        am_bps = 0
    elif clean_am and not clean_affiliate:
        model = "AM_DIRECT_SALE"
        aff_bps = 0
        am_bps = 3000
    elif clean_affiliate and clean_am:
        model = "AFFILIATE_RECRUITED_BY_AM"
        aff_bps = 2500
        am_bps = 500
    elif clean_affiliate:
        model = "AFFILIATE_INDEPENDENT"
        aff_bps = 2500
        am_bps = 0
    else:
        model = "ORGANIC_NO_COMMISSION"
        aff_bps = 0
        am_bps = 0

    base = Decimal(net_catalog_amount_idr)
    affiliate_amount = _quantize_idr(base * Decimal(aff_bps) / Decimal(10000))
    am_amount = _quantize_idr(base * Decimal(am_bps) / Decimal(10000))
    platform_net = net_catalog_amount_idr - affiliate_amount - am_amount

    # Fail-closed: payouts remain hard-locked during Stage 3 & Gate D/E.
    payout_eligible = False

    return SaaSCommissionSnapshot(
        sku=normalized_sku,
        net_catalog_amount_idr=net_catalog_amount_idr,
        commission_model=model,
        affiliate_id=clean_affiliate if aff_bps > 0 else None,
        am_id=clean_am if am_bps > 0 else None,
        affiliate_rate_bps=aff_bps,
        am_rate_bps=am_bps,
        affiliate_amount_idr=affiliate_amount,
        am_amount_idr=am_amount,
        platform_net_idr=platform_net,
        hold_status="PENDING_HOLD",
        holding_period_days=holding_days,
        final_am_attribution_locked=am_locked,
        payout_eligible=payout_eligible,
        payout_blocked_reason=PAYOUT_BLOCKED_REASON,
    )


def evaluate_commission_hold_status(
    *,
    settled_at: datetime,
    now_utc: datetime | None = None,
    refunded_or_chargeback: bool = False,
    holding_period_days: int = DEFAULT_HOLDING_PERIOD_DAYS,
    final_am_attribution_lock: bool = DEFAULT_FINAL_AM_ATTRIBUTION_LOCK,
) -> dict[str, Any]:
    """Evaluate 14-day calendar hold transition (`PENDING_HOLD` -> `HOLD_CLEARED`) while keeping payout locked."""
    if isinstance(holding_period_days, bool) or not isinstance(holding_period_days, int) or holding_period_days <= 0:
        raise ValueError("BILLING_COMMISSION_HOLDING_PERIOD_INVALID")
    settled = settled_at.replace(tzinfo=timezone.utc) if settled_at.tzinfo is None else settled_at.astimezone(timezone.utc)
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    hold_cleared_at = settled + timedelta(days=holding_period_days)

    if refunded_or_chargeback:
        hold_status = "REVERSED"
    elif now >= hold_cleared_at:
        hold_status = "HOLD_CLEARED"
    else:
        hold_status = "PENDING_HOLD"

    return {
        "hold_status": hold_status,
        "holding_period_days": holding_period_days,
        "final_am_attribution_lock": bool(final_am_attribution_lock),
        "final_am_attribution_locked": bool(final_am_attribution_lock),
        "settled_at": settled.isoformat(),
        "hold_cleared_at": hold_cleared_at.isoformat(),
        "payout_eligible": False,
        "payout_blocked_reason": PAYOUT_BLOCKED_REASON,
    }


def assert_commission_payout_eligible(commission: Mapping[str, Any] | SaaSCommissionSnapshot) -> None:
    """Fail-closed guard preventing payout while PENDING_HOLD or Stage 3 / Gate D/E is locked."""
    data = commission.to_dict() if isinstance(commission, SaaSCommissionSnapshot) else dict(commission)
    am_locked = bool(
        data.get("final_am_attribution_locked", data.get("final_am_attribution_lock", False))
    )
    if (
        not bool(data.get("payout_eligible", False))
        or str(data.get("hold_status", "")).upper() != "HOLD_CLEARED"
        or data.get("holding_period_days") is None
        or not am_locked
    ):
        raise SaaSCommissionPayoutLockedError("BILLING_COMMISSION_PAYOUT_LOCKED")
