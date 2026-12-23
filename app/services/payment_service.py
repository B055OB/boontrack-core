import os
import logging
from datetime import datetime, timedelta
from typing import Dict, Any, Optional

from app.utils.qris_generator import (
    generate_dynamic_qris_payload,
    render_qris_bytes,
    generate_unique_code,
    get_quickchart_qr_url
)
from app.services.cv_state_engine import GLOBAL_USER_STATES
from app.services.reconciliation_service import PAYMENT_INTENTS

logger = logging.getLogger("PAYMENT_SERVICE")

# Provider & Midtrans Configuration
PAYMENT_GATEWAY_PROVIDER = os.getenv("PAYMENT_GATEWAY_PROVIDER", "midtrans" if os.getenv("MIDTRANS_SERVER_KEY") else "xendit").strip().lower()
MIDTRANS_SERVER_KEY = os.getenv("MIDTRANS_SERVER_KEY", "").strip()
MIDTRANS_CLIENT_KEY = os.getenv("MIDTRANS_CLIENT_KEY", "").strip()
MIDTRANS_IS_PRODUCTION = os.getenv("MIDTRANS_IS_PRODUCTION", "false").strip().lower() in ("true", "1", "yes")


def get_supabase():
    url = os.getenv("SUPABASE_URL", "").strip()
    key = (os.getenv("SUPABASE_ANON_KEY") or os.getenv("SUPABASE_KEY", "")).strip()
    if url and key:
        try:
            from supabase import create_client
            return create_client(url, key)
        except Exception:
            return None
    return None


class PaymentService:
    """Service manajemen pesanan & Dynamic QRIS 3-digit kode unik acak."""

    @classmethod
    def create_qris_order(
        cls,
        user_id: str,
        base_amount: int,
        order_id: Optional[str] = None,
        tenant_id: str = "boontrack-career",
        meta: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Membuat pesanan baru dan merender Dynamic QRIS dengan 3-digit kode unik acak.
        
        Args:
            user_id: Phone / WA ID / ID pengguna.
            base_amount: Nominal dasar produk (misal Rp25.000 atau Rp10.000).
            order_id: ID invoice opsional. Jika None, digenerate otomatis (BT-...).
            tenant_id: Tenant ID pengelola produk.
            meta: Metadata opsional.
            
        Returns:
            Dict berisi detail order, dynamic_payload, qr_bytes / qr_image_bytes (PNG), dan status 'PENDING'.
        """
        # 1. Ambil master static string resmi dari tenant config / meta
        master_static = (meta or {}).get("static_qris_payload") or ""
        if not master_static:
            try:
                from app.services.tenant_context_resolver import tenant_context_resolver
                ctx = tenant_context_resolver.get_cached(tenant_id)
                if ctx and ctx.metadata:
                    pcfg = ctx.metadata.get("payment_config") or {}
                    master_static = pcfg.get("static_qris_payload") or ""
            except Exception:
                pass

        if not master_static and tenant_id in ("boontrack", "boontrack-career", "platform"):
            master_static = os.getenv("BOONTRACK_STATIC_QRIS", "").strip()

        if not master_static:
            raise ValueError(f"MERCHANT_QRIS_NOT_CONFIGURED for tenant '{tenant_id}'")

        # 2. Generate 3-digit unik acak (rentang 100 - 999)
        unique_code = generate_unique_code(100, 999)
        total_amount = int(base_amount) + unique_code

        # 3. Bentuk invoice / order_id jika belum ada
        if not order_id:
            ts = int(datetime.now().timestamp())
            order_id = f"BT-{ts}-{unique_code}"

        # 4. Generate dynamic payload QRIS dengan Tag 54 dan Tag 01=010212
        dynamic_payload = generate_dynamic_qris_payload(master_static, total_amount)

        # 5. Render matriks QR murni ke in-memory byte buffer (PNG)
        qr_image_bytes = render_qris_bytes(dynamic_payload)

        # 6. Simpan order ke in-memory PAYMENT_INTENTS
        now_dt = datetime.now()
        PAYMENT_INTENTS[order_id] = {
            "invoice_id": order_id,
            "order_id": order_id,
            "user_id": str(user_id),
            "base_amount": base_amount,
            "unique_code": unique_code,
            "total_amount": total_amount,
            "amount": total_amount,
            "dynamic_payload": dynamic_payload,
            "tenant_id": tenant_id,
            "status": "PENDING",
            "created_at": now_dt,
            "expires_at": now_dt + timedelta(minutes=30),
            "meta": meta or {}
        }

        # 7. Simpan active_payment ke GLOBAL_USER_STATES
        user_str_id = str(user_id)
        user_session = GLOBAL_USER_STATES.setdefault(user_str_id, {"step": 0, "mode": "menu", "data": {}})
        user_session["active_payment"] = {
            "order_id": order_id,
            "invoice_id": order_id,
            "base_amount": base_amount,
            "unique_code": unique_code,
            "total_amount": total_amount,
            "amount": total_amount,
            "status": "PENDING",
            "created_at": now_dt.isoformat()
        }

        qr_url = get_quickchart_qr_url(dynamic_payload)

        # 8. Simpan ke database Supabase: tabel orders (untuk log) & tabel document_jobs (untuk payment matching)
        supabase = get_supabase()
        if supabase:
            # 8a. Upsert ke tabel orders (opsional, bisa tidak ada)
            try:
                supabase.table("orders").upsert({
                    "id": order_id,
                    "order_id": order_id,
                    "user_id": user_str_id,
                    "tenant_id": tenant_id,
                    "tenant_slug": tenant_id,
                    "base_amount": base_amount,
                    "total_amount": total_amount,
                    "amount": total_amount,
                    "status": "PENDING",
                    "qris_payload": dynamic_payload,
                    "qr_string": dynamic_payload,
                    "qr_code_url": qr_url,
                    "payment_gateway": PAYMENT_GATEWAY_PROVIDER,
                    "created_at": now_dt.isoformat()
                }).execute()
            except Exception as e:
                logger.debug(f"[PAYMENT SERVICE] Supabase order upsert note: {e}")

            # 8b. INSERT record WAJIB ke tabel document_jobs agar payment matcher bisa menemukan order
            # ini dilakukan TERLEPAS dari apakah file asli dokumen tersedia / valid
            import uuid
            job_uuid = str(uuid.uuid4())
            job_db_record = {
                "id": job_uuid,
                "job_id": job_uuid,
                "tenant_id": tenant_id,
                "user_id": user_str_id,
                "source_channel": "whatsapp",
                "original_filename": (meta or {}).get("filename", "order.docx"),
                "mime_type": "application/pdf",
                "file_size": 0,
                "storage_key": f"inbox/{job_uuid}",
                "task_type": (meta or {}).get("product", "PAYMENT_ORDER"),
                "status": "WAITING_PAYMENT",
                "payment_status": "UNPAID",
                "price_amount": total_amount,      # field utama untuk payment matching
            }
            try:
                supabase.table("document_jobs").insert(job_db_record).execute()
                logger.info(
                    f"[PAYMENT SERVICE] document_jobs record inserted: id={job_uuid} "
                    f"price_amount={total_amount} user={user_str_id} status=UNPAID"
                )
            except Exception as e:
                logger.error(f"[PAYMENT SERVICE] CRITICAL: document_jobs insert failed: {e}")

        logger.info(
            f"[PAYMENT ORDER CREATED] Order {order_id} | User {user_id} | "
            f"Base: Rp{base_amount:,} + Code: {unique_code} -> Total: Rp{total_amount:,}"
        )

        return {
            "order_id": order_id,
            "invoice_id": order_id,
            "user_id": user_str_id,
            "base_amount": base_amount,
            "unique_code": unique_code,
            "total_amount": total_amount,
            "amount": total_amount,
            "dynamic_payload": dynamic_payload,
            "qr_string": dynamic_payload,
            "qr_code_url": qr_url,
            "qr_image_bytes": qr_image_bytes,
            "qr_bytes": qr_image_bytes,
            "status": "PENDING",
            "payment_gateway": PAYMENT_GATEWAY_PROVIDER
        }

    @classmethod
    def create_dynamic_order(
        cls,
        user_id: str,
        base_amount: int,
        order_id: Optional[str] = None,
        tenant_id: str = "boontrack-career",
        meta: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Alias untuk create_qris_order."""
        return cls.create_qris_order(
            user_id=user_id,
            base_amount=base_amount,
            order_id=order_id,
            tenant_id=tenant_id,
            meta=meta
        )

    @classmethod
    async def create_midtrans_qris_order(
        cls,
        order_id: str,
        amount: int,
        customer_name: Optional[str] = "Customer",
        customer_phone: Optional[str] = None,
        tenant_id: str = "boontrack-store",
        meta: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Membuat order QRIS langsung melalui Midtrans Core API (POST /v2/charge)."""
        from app.services.midtrans_service import midtrans_service
        return await midtrans_service.create_qris_charge(
            order_id=order_id,
            amount=amount,
            customer_name=customer_name,
            customer_phone=customer_phone,
            tenant_id=tenant_id,
            metadata=meta
        )

    @classmethod
    async def create_dynamic_qris(
        cls,
        order_id: str,
        amount: int,
        tenant_id: str = "boontrack-store",
        customer_name: Optional[str] = "Customer",
        customer_phone: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Adapter serbaguna yang otomatis memilih Midtrans jika PAYMENT_GATEWAY_PROVIDER == 'midtrans'."""
        if PAYMENT_GATEWAY_PROVIDER == "midtrans" or (not os.getenv("PAYMENT_GATEWAY_PROVIDER") and MIDTRANS_SERVER_KEY):
            from app.services.midtrans_service import midtrans_service
            return await midtrans_service.create_qris_charge(
                order_id=order_id,
                amount=amount,
                customer_name=customer_name,
                customer_phone=customer_phone,
                tenant_id=tenant_id,
                metadata=metadata
            )
        else:
            from app.core.security.xendit_first_party_allowlist import enforce_direct_xendit_qris_allowlist
            enforce_direct_xendit_qris_allowlist(
                checkout_purpose=None,
                resolved_canonical_tenant_id=None,
                credential_profile=None,
                caller="payment_service.PaymentService.create_dynamic_qris",
            )
            from app.services.xendit_service import xendit_service
            return await xendit_service.create_dynamic_qris(
                external_id=order_id,
                amount=amount,
                tenant_id=tenant_id,
                customer_phone=customer_phone,
                metadata=metadata
            )


payment_service = PaymentService()
