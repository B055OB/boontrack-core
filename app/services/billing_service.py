"""app/services/billing_service.py
Core Billing & Prorata Engine.

Architectural Authority:
1. Prorata Calculation Authority: Hitung tagihan upgrade berbasis sisa hari dalam siklus 30 hari.
   Formula: tagihan = max(0, round((sisa_hari / 30) * (harga_tier_baru - harga_tier_lama)))
2. Preserved Billing Cycle: Tanggal renewal TIDAK BERUBAH saat upgrade prorata.
3. Invoice Generation: Menghasilkan invoice berstatus 'pending' dengan invoice_type 'UPGRADE_PRORATION'.
4. Internal Official API Endpoint support for BoonPilot and clients (No LLM manual math).
5. Event Hook on Payment:
   - Update tier tenant seketika di database.
   - Trigger pencatatan komisi affiliate ke ledger dengan status 'HOLDING'.
"""

import uuid
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, Tuple
from pydantic import BaseModel, Field

from app.core.billing_pricing_ssot import CANONICAL_TIER_MONTHLY_PRICING_IDR
from app.services.saas_billing_service import is_stage3_billing_hold_active
from app.services.whatsapp_service import get_supabase
from app.services.affiliate_service import affiliate_service

logger = logging.getLogger("BILLING_SERVICE")


class BillingDatabaseUnavailableError(RuntimeError):
    """Raised fail-closed when billing database is unavailable."""


class BillingTenantNotFoundError(LookupError):
    """Raised fail-closed when target tenant does not exist in DB."""


class BillingStage3HoldError(PermissionError):
    """Raised fail-closed when billing mutation is attempted under Stage 3 Hold."""

# Standar Harga Tier Resmi Bulanan (Rupiah) - SSOT Terpusat
TIER_MONTHLY_PRICING: Dict[str, int] = CANONICAL_TIER_MONTHLY_PRICING_IDR


class ProrationResult(BaseModel):
    tenant_id: str
    tenant_slug: str
    current_tier: str
    new_tier: str
    current_tier_price: int
    new_tier_price: int
    days_remaining: int
    total_cycle_days: int = 30
    prorated_amount: int
    renewal_date: Optional[str]
    invoice_id: str
    invoice_type: str = "UPGRADE_PRORATION"
    billing_mode: str = "UPGRADE_PRORATION"
    status: str = "pending"
    summary_message: str
    gross_amount: int = 0
    ssot_amount_idr: int = 0
    proration_credit_idr: int = 0
    unique_code: int = 0
    invoice_amount: int = 0
    payable_amount_idr: int = 0
    duration_months: int = 1
    is_upgrade: bool = False
    is_renewal: bool = False


class BillingService:
    """Authority Mutlak Backend untuk Billing & Prorata Upgrade."""

    def __init__(self):
        # In-memory invoice store {invoice_id: {...}}
        self._invoices: Dict[str, Dict[str, Any]] = {}

    def get_tier_price(self, tier_name: str) -> int:
        """Mendapatkan harga bulanan resmi untuk tier tertentu."""
        clean = (tier_name or "FREE").strip().upper()
        return TIER_MONTHLY_PRICING.get(clean, 0)

    def calculate_proration(
        self,
        current_tier: str,
        new_tier: str,
        days_remaining: int,
    ) -> Tuple[int, int, int]:
        """
        Kalkulasi murni formula prorata:
        tagihan = (sisa_hari / 30) * (harga_tier_baru - harga_tier_lama)
        Returns: (old_price, new_price, prorated_amount)
        """
        old_price = self.get_tier_price(current_tier)
        new_price = self.get_tier_price(new_tier)
        
        diff = new_price - old_price
        if diff <= 0 or days_remaining <= 0:
            return old_price, new_price, 0

        clamped_days = min(30, max(0, days_remaining))
        prorated = round((clamped_days / 30.0) * diff)
        return old_price, new_price, int(prorated)

    async def calculate_upgrade_proration(
        self,
        tenant_id_or_slug: str,
        new_tier: str,
        override_days_remaining: Optional[int] = None,
        override_current_tier: Optional[str] = None,
        read_only_preview: bool = False,
    ) -> ProrationResult:
        """
        Hitung tagihan upgrade berbasis sisa hari dalam siklus 30 hari.
        Tanggal renewal TIDAK BERUBAH.
        - Jika read_only_preview=True: murni menghitung & mengembalikan angka prorata tanpa membuat invoice/payment_intents.
        - Jika read_only_preview=False: wajib lolos SAAS_BILLING_STAGE3_HOLD sebelum menerbitkan invoice/payment_intent.
        """
        if not read_only_preview and is_stage3_billing_hold_active():
            raise BillingStage3HoldError(
                "BILLING_STAGE3_HOLD: Pembuatan invoice/payment intent ditolak saat Stage 3 Hold aktif."
            )

        clean_target_tier = (new_tier or "PRO_SCALE").strip().upper()
        clean_key = str(tenant_id_or_slug or "").strip().lower()

        tenant_id = clean_key
        tenant_slug = clean_key
        renewal_date_iso = None
        tenant_status_db = ""
        meta: Dict[str, Any] = {}

        if override_current_tier is not None and override_days_remaining is not None:
            current_tier = override_current_tier.strip().upper()
            days_remaining = int(override_days_remaining)
        else:
            supabase = get_supabase()
            if not supabase:
                raise BillingDatabaseUnavailableError(
                    "BILLING_DB_UNAVAILABLE: Koneksi database billing tidak tersedia."
                )

            try:
                is_uuid = False
                try:
                    uuid.UUID(clean_key)
                    is_uuid = True
                except (ValueError, AttributeError):
                    is_uuid = False

                query = supabase.table("tenants").select(
                    "id, slug, tier, status, subscription_ends_at, trial_ends_at, metadata"
                )
                if is_uuid:
                    t_res = query.eq("id", clean_key).maybe_single().execute()
                else:
                    t_res = query.eq("slug", clean_key).maybe_single().execute()
            except Exception as db_err:
                logger.error(f"[BillingService] Tenant lookup DB failure: {db_err}")
                raise BillingDatabaseUnavailableError(
                    f"BILLING_DB_UNAVAILABLE: Gagal membaca data tenant: {db_err}"
                ) from db_err

            if not t_res or not t_res.data:
                raise BillingTenantNotFoundError(
                    f"TENANT_NOT_FOUND: Tenant '{clean_key}' tidak ditemukan."
                )

            t_data = t_res.data
            tenant_id = t_data.get("id") or clean_key
            tenant_slug = t_data.get("slug") or clean_key
            tenant_status_db = str(t_data.get("status") or "").strip().lower()
            meta = t_data.get("metadata") if isinstance(t_data.get("metadata"), dict) else {}
            current_tier = (override_current_tier or t_data.get("tier") or "CHECKOUT_LITE").strip().upper()

            if override_days_remaining is not None:
                days_remaining = int(override_days_remaining)
            else:
                days_remaining = 0
                end_str = t_data.get("subscription_ends_at") or t_data.get("trial_ends_at")
                if end_str:
                    renewal_date_iso = end_str
                    try:
                        end_dt = datetime.fromisoformat(str(end_str).replace("Z", "+00:00"))
                        if end_dt.tzinfo is None:
                            end_dt = end_dt.replace(tzinfo=timezone.utc)
                        now_dt = datetime.now(timezone.utc)
                        delta = end_dt - now_dt
                        days_remaining = max(0, delta.days)
                    except Exception as parse_err:
                        logger.debug(f"[BillingService] Date parse note: {parse_err}")
                        days_remaining = 0

        if not renewal_date_iso:
            renewal_date_iso = (datetime.now(timezone.utc) + timedelta(days=days_remaining)).isoformat()

        # 2. Penentuan Mode Transaksi Otoritatif di Core (jangan percaya flag client/Inbox)
        meta_sub_status = str(meta.get("subscription_status") or "").strip().lower()
        is_trial_tenant = (
            tenant_status_db == "trial"
            or meta_sub_status == "trial"
            or bool(meta.get("is_trial"))
            or current_tier in ("FREE", "TRIAL")
        )
        old_price = self.get_tier_price(current_tier)
        new_price = self.get_tier_price(clean_target_tier)

        is_free_tier_tenant = (
            not is_trial_tenant
            and (
                current_tier in ("CHECKOUT_LITE", "FREE_FOREVER", "LITE", "ENTRY")
                or old_price == 0
            )
        )

        if is_trial_tenant and new_price > 0:
            billing_mode = "TRIAL_CONVERSION"
            prorated_amount = int(new_price)
        elif is_free_tier_tenant and new_price > 0:
            billing_mode = "FREE_TIER_CONVERSION"
            prorated_amount = int(new_price)
        elif current_tier == clean_target_tier and new_price > 0:
            billing_mode = "SAME_TIER_RENEWAL"
            prorated_amount = int(new_price)
        else:
            billing_mode = "UPGRADE_PRORATION"
            old_price, new_price, prorated_amount = self.calculate_proration(
                current_tier=current_tier,
                new_tier=clean_target_tier,
                days_remaining=days_remaining,
            )

        if read_only_preview:
            summary = (
                f"Preview {billing_mode} dari {current_tier} ke {clean_target_tier} (Sisa {days_remaining} hari). "
                f"Estimasi Tagihan: Rp {prorated_amount:,.0f}. Tanggal perpanjangan tetap: {renewal_date_iso[:10]}."
            )
            return ProrationResult(
                tenant_id=str(tenant_id),
                tenant_slug=tenant_slug,
                current_tier=current_tier,
                new_tier=clean_target_tier,
                current_tier_price=old_price,
                new_tier_price=new_price,
                days_remaining=days_remaining,
                total_cycle_days=30,
                prorated_amount=prorated_amount,
                renewal_date=renewal_date_iso,
                invoice_id="",
                invoice_type=f"{billing_mode}_PREVIEW" if billing_mode != "UPGRADE_PRORATION" else "UPGRADE_PRORATION_PREVIEW",
                billing_mode=billing_mode,
                status="preview",
                summary_message=summary,
            )

        invoice_id = f"INV-UPG-{clean_target_tier[:3]}-{uuid.uuid4().hex[:6].upper()}"
        summary = (
            f"Upgrade dari {current_tier} ke {clean_target_tier} (Sisa {days_remaining} hari). "
            f"Tagihan Prorata: Rp {prorated_amount:,.0f}. Tanggal perpanjangan tetap: {renewal_date_iso[:10]}."
        )

        invoice_record = {
            "id": invoice_id,
            "invoice_id": invoice_id,
            "tenant_id": str(tenant_id),
            "tenant_slug": tenant_slug,
            "current_tier": current_tier,
            "new_tier": clean_target_tier,
            "current_tier_price": old_price,
            "new_tier_price": new_price,
            "days_remaining": days_remaining,
            "amount": prorated_amount,
            "amount_due": prorated_amount,
            "amount_paid": 0,
            "renewal_date": renewal_date_iso,
            "status": "pending",
            "invoice_type": billing_mode,
            "billing_mode": billing_mode,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }

        # Simpan ke cache internal
        self._invoices[invoice_id] = invoice_record

        # Simpan ke Supabase tabel payment_intents / invoices jika tersedia
        supabase_write = get_supabase()
        if supabase_write:
            try:
                supabase_write.table("payment_intents").upsert({
                    "tenant_id": str(tenant_id),
                    "order_id": invoice_id,
                    "amount": prorated_amount,
                    "unique_code": 0,
                    "total_amount": prorated_amount,
                    "qr_string": f"PRORATE_UPGRADE_{invoice_id}",
                    "status": "PENDING",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                }, on_conflict="tenant_id, order_id").execute()
            except Exception as sb_inv_err:
                logger.debug(f"[BillingService] Supabase intent sync note: {sb_inv_err}")

        logger.info(f"[BillingService] Generated Proration Invoice '{invoice_id}': Rp {prorated_amount:,.0f} for '{tenant_slug}'")

        return ProrationResult(
            tenant_id=str(tenant_id),
            tenant_slug=tenant_slug,
            current_tier=current_tier,
            new_tier=clean_target_tier,
            current_tier_price=old_price,
            new_tier_price=new_price,
            days_remaining=days_remaining,
            total_cycle_days=30,
            prorated_amount=prorated_amount,
            renewal_date=renewal_date_iso,
            invoice_id=invoice_id,
            invoice_type=billing_mode,
            billing_mode=billing_mode,
            status="pending",
            summary_message=summary,
        )

    async def mark_invoice_paid(
        self,
        invoice_id: str,
        payment_ref: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Event Hook saat pembayaran terkonfirmasi (misal dari webhook gateway):
        1. Update status invoice menjadi 'paid'.
        2. Update tier tenant seketika di database.
        3. Trigger pencatatan komisi affiliate ke ledger.
        """
        invoice = self._invoices.get(invoice_id)
        if not invoice:
            raise ValueError(f"Invoice '{invoice_id}' tidak ditemukan.")

        if invoice.get("status") == "paid":
            logger.info(f"[BillingService] Invoice '{invoice_id}' already marked paid.")
            return {"status": "already_paid", "invoice": invoice}

        tenant_id = invoice["tenant_id"]
        tenant_slug = invoice.get("tenant_slug", tenant_id)
        new_tier = invoice["new_tier"]
        remaining_days = invoice["days_remaining"]
        amount_paid = float(invoice["amount"])

        # 1. Update status invoice
        invoice["status"] = "paid"
        invoice["amount_paid"] = amount_paid
        invoice["payment_ref"] = payment_ref or f"PAY-{uuid.uuid4().hex[:8].upper()}"
        invoice["paid_at"] = datetime.now(timezone.utc).isoformat()

        # 2. Update Tier Tenant Seketika di Database Supabase
        supabase = get_supabase()
        if supabase:
            try:
                is_uuid = False
                try:
                    uuid.UUID(str(tenant_id))
                    is_uuid = True
                except (ValueError, AttributeError):
                    is_uuid = False

                t_query = supabase.table("tenants").update({
                    "tier": new_tier,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                })
                if is_uuid:
                    t_query.eq("id", str(tenant_id)).execute()
                else:
                    t_query.eq("slug", tenant_slug).execute()

                logger.info(f"[BillingService] Updated tenant '{tenant_slug}' tier to '{new_tier}'")

                # Update payment intent
                supabase.table("payment_intents").update({
                    "status": "SETTLED"
                }).eq("order_id", invoice_id).execute()
            except Exception as e:
                logger.error(f"[BillingService] Failed to update tenant tier in DB: {e}")

        # 3. Trigger Pencatatan Komisi Affiliate
        commission_entry = await affiliate_service.record_prorated_upgrade_commission(
            tenant_id=tenant_id,
            new_tier=new_tier,
            remaining_days=remaining_days,
            amount_paid=amount_paid,
            invoice_id=invoice_id,
        )

        return {
            "success": True,
            "status": "paid",
            "invoice_id": invoice_id,
            "tenant_id": tenant_id,
            "tenant_slug": tenant_slug,
            "new_tier": new_tier,
            "amount_paid": amount_paid,
            "commission_entry": commission_entry,
        }

    def get_invoice(self, invoice_id: str) -> Optional[Dict[str, Any]]:
        """Mengambil data invoice berdasarkan invoice_id."""
        return self._invoices.get(invoice_id)


billing_service = BillingService()
