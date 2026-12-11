"""app/services/whatsapp/transaction_dispatcher.py
Universal Transaction Dispatcher for WhatsApp Commerce:
1. Universal Webhook Dispatch (ORDER_PENDING / INVOICE_CREATED) across Unofficial (Evolution) & Official (Meta WABA).
2. Meta Conversions API (CAPI) Dispatch with SHA-256 privacy hashing.
3. Robust customer name extraction and sanitization (anti 'Hello hijau' bug).
"""

import os
import re
import json
import uuid
import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Tuple
import httpx

logger = logging.getLogger("TRANSACTION_DISPATCHER")


def hash_sha256(value: Optional[str]) -> Optional[str]:
    """Menghasilkan hash SHA-256 lowercase untuk data privasi (CTO Zero-PII Leakage Policy)."""
    if not value:
        return None
    clean = str(value).strip().lower()
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def normalize_phone_for_capi(phone: Optional[str]) -> str:
    """Format nomor telepon internasional E.164 tanpa tanda '+' atau spasi (contoh: '628123456789')."""
    if not phone:
        return ""
    digits = re.sub(r"\D", "", str(phone))
    if digits.startswith("08"):
        digits = "62" + digits[1:]
    elif digits.startswith("8"):
        digits = "62" + digits
    return digits


def extract_customer_name(text: str, fallback: str = "Kakak") -> str:
    """
    Ekstraksi nama pembeli secara cerdas & tangguh dari isi pesan percakapan.
    Mendukung variasi: 'Nama Lengkap: Aldi', 'Nama Asli: Aldi', 'Nama: Aldi', 'Full Name: Aldi'.
    Menghilangkan bug pushName WhatsApp (seperti 'hijau', 'admin', 'user') agar tidak disapa salah.
    """
    clean_text = str(text or "")
    pattern = re.compile(
        r"(?:nama\s+lengkap|nama\s+asli|nama\s+saya|full\s*name|nama|name)\s*[:=\-]?\s*([a-zA-Z\s\.'\-]+?)(?:[\n,;.]|\s+email|\s+no|\s+hp|\s+wa|$)",
        re.IGNORECASE
    )
    m = pattern.search(clean_text)
    if m:
        val = m.group(1).strip().strip(".,;:-").strip()
        if val and len(val) >= 2 and val.lower() not in ("lengkap", "asli", "saya", "kamu", "anda", "toko", "admin"):
            return val.title()

    fb = str(fallback or "").strip()
    if not fb or fb.lower() in ("pelanggan", "kakak", "hijau", "merah", "biru", "user", "guest", "test", "tester", "admin", "owner", "customer"):
        return "Kakak"
    if re.match(r"^[\d\+\s\-]+$", fb):
        return "Kakak"
    return fb


def derive_canonical_order_uuid(tenant_uuid: str, invoice_reference: str) -> str:
    """Stable UUIDv5 derived only from canonical tenant UUID and invoice reference."""
    canonical_tenant = str(uuid.UUID(str(tenant_uuid).strip()))
    reference = str(invoice_reference or "").strip()
    if not reference or len(reference) > 160:
        raise ValueError("A stable invoice_reference (1..160 chars) is required for order identity.")
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"boontrack:order:{canonical_tenant}:{reference}"))


def _require_contract_integer(value: Any, field_name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{field_name} must be an integer >= {minimum}.")
    return value


def build_canonical_inbox_order_payload(
    tenant_slug: str,
    tenant_uuid: str,
    invoice: Dict[str, Any],
    buyer_name: str,
    buyer_phone: Optional[str],
    gateway_channel: str,
) -> Dict[str, Any]:
    """Build schema_version=1 payload from canonical invoice/product identity only."""
    clean_slug = str(tenant_slug or "").strip().lower()
    canonical_tenant = str(uuid.UUID(str(tenant_uuid).strip()))
    invoice_reference = str(invoice.get("external_id") or invoice.get("order_id") or "").strip()
    order_id = derive_canonical_order_uuid(canonical_tenant, invoice_reference)

    raw_provider = str(invoice.get("provider") or "").strip().lower()
    if raw_provider in ("seller_native_qris", "native_qris"):
        provider = "native_qris"
    elif raw_provider == "xendit":
        provider = "xendit"
    elif raw_provider == "dana_bisnis":
        raise ValueError("PAYMENT_PROVIDER_NOT_ALLOWED: DANA_BISNIS is outside the approved Option A contract.")
    else:
        raise ValueError(f"PAYMENT_PROVIDER_NOT_ALLOWED: Unsupported provider '{raw_provider or 'missing'}'.")

    channel = str(gateway_channel or "").strip()
    if not clean_slug or not channel:
        raise ValueError("Canonical tenant_slug and payment channel are required.")

    invoice_amount = _require_contract_integer(invoice.get("amount"), "invoice.amount", minimum=1)
    unique_code = _require_contract_integer(invoice.get("unique_code", 0), "invoice.unique_code", minimum=0)
    payment_status = str(invoice.get("status") or "PENDING").upper()
    if payment_status != "PENDING":
        raise ValueError("Only PENDING invoices can be forwarded to the order-ingress endpoint.")
    if provider == "xendit" and unique_code != 0:
        raise ValueError("XENDIT contract requires unique_code=0.")

    product_id = str(invoice.get("product_id") or "").strip()
    raw_items = invoice.get("items")
    has_product_id = bool(product_id)
    has_items = isinstance(raw_items, list) and len(raw_items) > 0
    if has_product_id == has_items:
        raise ValueError("Exactly one canonical product_id or non-empty items[] must be supplied by commerce.py.")

    payload: Dict[str, Any] = {
        "schema_version": "1",
        "tenant_slug": clean_slug,
        "tenant_id": canonical_tenant,
        "order_id": order_id,
        "buyer": {
            "name": str(buyer_name or "Pelanggan").strip() or "Pelanggan",
            "phone": str(buyer_phone or "").strip(),
        },
        "payment": {
            "provider": provider,
            "channel": channel,
            "currency": "IDR",
            "invoice_amount": invoice_amount,
            "unique_code": unique_code,
            "invoice_reference": invoice_reference,
            "status": payment_status,
        },
    }
    if has_product_id:
        payload["product_id"] = product_id
    else:
        normalized_items = []
        for item in raw_items:
            if not isinstance(item, dict):
                raise ValueError("Each canonical invoice item must be an object.")
            item_product_id = str(item.get("product_id") or item.get("productId") or "").strip()
            if not item_product_id:
                raise ValueError("Each invoice item must carry the authoritative product row id.")
            normalized = {
                "product_id": item_product_id,
                "quantity": _require_contract_integer(item.get("quantity", 1), "items[].quantity", minimum=1),
            }
            variant_id = item.get("variant_id") or item.get("variantId")
            if variant_id:
                normalized["variant_id"] = str(variant_id)
            normalized_items.append(normalized)
        payload["items"] = normalized_items

    return payload


async def forward_canonical_order_to_inbox(
    tenant_slug: str,
    tenant_uuid: str,
    payload: Dict[str, Any],
    invoice_reference: str,
) -> Dict[str, Any]:
    """Sign and send identical raw JSON bytes; each network attempt gets a fresh Request-ID."""
    inbox_base_url = (
        os.getenv("BOONTRACK_INBOX_INTERNAL_URL")
        or os.getenv("BOONTRACK_INBOX_PUBLIC_URL")
        or ""
    ).strip().rstrip("/")
    if not inbox_base_url.startswith("https://") and not inbox_base_url.startswith("http://"):
        raise RuntimeError("BOONTRACK_INBOX_INTERNAL_URL/PUBLIC_URL is missing or invalid; Inbox dispatch fails closed.")

    from app.core.security.inter_service_auth import create_inter_service_signed_headers

    raw_body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    idempotency_key = f"core-order:{tenant_uuid}:{invoice_reference}"
    if len(idempotency_key) > 255:
        raise ValueError("Idempotency-Key exceeds public.orders.idempotency_key limit (255).")

    last_error: Optional[Exception] = None
    async with httpx.AsyncClient(timeout=8.0) as client:
        for attempt in range(2):
            request_id = str(uuid.uuid4())
            signed_headers = create_inter_service_signed_headers(
                authenticated_tenant_id=tenant_uuid,
                body=raw_body,
                request_id=request_id,
            )
            signed_headers["Idempotency-Key"] = idempotency_key

            try:
                response = await client.post(
                    f"{inbox_base_url}/api/v1/tenants/{tenant_slug}/orders",
                    headers=signed_headers,
                    content=raw_body,
                )
            except httpx.RequestError as exc:
                last_error = exc
                logger.warning("[SINGLE-WRITER INBOX FORWARD] Network failure on attempt %s/2: %s", attempt + 1, exc)
                if attempt == 0:
                    continue
                raise RuntimeError("INBOX_DISPATCH_NETWORK_FAILURE") from exc

            if response.status_code in (200, 201):
                try:
                    response_body = response.json()
                except Exception as exc:
                    raise RuntimeError("INBOX_DISPATCH_INVALID_RESPONSE_JSON") from exc
                if not isinstance(response_body, dict):
                    raise RuntimeError("INBOX_DISPATCH_INVALID_ACK_CONTRACT: response must be a JSON object")
                if response_body.get("success") is not True:
                    raise RuntimeError("INBOX_DISPATCH_INVALID_ACK_CONTRACT: response.success must be true")
                if str(response_body.get("status") or "").strip().upper() != "PENDING":
                    raise RuntimeError(
                        f"INBOX_DISPATCH_INVALID_ACK_CONTRACT: response.status must be PENDING, got {response_body.get('status')!r}"
                    )
                if (
                    str(response_body.get("tenant_id") or "") != tenant_uuid
                    or str(response_body.get("order_id") or "") != str(payload["order_id"])
                ):
                    raise RuntimeError("INBOX_DISPATCH_RESPONSE_IDENTITY_MISMATCH")
                return response_body

            if 500 <= response.status_code <= 599 and attempt == 0:
                last_error = RuntimeError(f"Inbox returned HTTP {response.status_code}")
                continue
            raise RuntimeError(f"INBOX_DISPATCH_HTTP_{response.status_code}: {response.text[:300]}")

    raise RuntimeError("INBOX_DISPATCH_FAILED") from last_error


async def dispatch_universal_transaction_webhook(
    tenant_slug: str,
    invoice: Dict[str, Any],
    buyer_name: str,
    buyer_email: Optional[str] = None,
    buyer_phone: Optional[str] = None,
    gateway_channel: str = "unofficial_evolution",
) -> Dict[str, Any]:
    """Forward transaction creation exclusively to Inbox; never write public.orders from Core."""
    clean_slug = str(tenant_slug or "").strip().lower()
    if not clean_slug:
        raise ValueError("TENANT_SLUG_REQUIRED")

    from app.services.whatsapp.evolution_security import resolve_canonical_tenant_record

    tenant_record = resolve_canonical_tenant_record(clean_slug)
    if not tenant_record or not tenant_record.get("id"):
        raise RuntimeError("CANONICAL_TENANT_RESOLUTION_FAILED")
    tenant_uuid = str(uuid.UUID(str(tenant_record["id"])))
    canonical_slug = str(tenant_record.get("slug") or clean_slug).strip().lower()
    if not canonical_slug:
        raise RuntimeError("CANONICAL_TENANT_SLUG_MISSING")

    payload = build_canonical_inbox_order_payload(
        tenant_slug=canonical_slug,
        tenant_uuid=tenant_uuid,
        invoice=invoice,
        buyer_name=buyer_name,
        buyer_phone=buyer_phone,
        gateway_channel=gateway_channel,
    )
    invoice_reference = str(payload["payment"]["invoice_reference"])

    logger.info(
        "[SINGLE-WRITER INBOX FORWARD] tenant=%s order_id=%s invoice_reference=%s provider=%s channel=%s",
        canonical_slug,
        payload["order_id"],
        invoice_reference,
        payload["payment"]["provider"],
        gateway_channel,
    )
    inbox_result = await forward_canonical_order_to_inbox(
        tenant_slug=canonical_slug,
        tenant_uuid=tenant_uuid,
        payload=payload,
        invoice_reference=invoice_reference,
    )

    # A tenant custom webhook may receive a copy only after Inbox has acknowledged the order.
    try:
        from app.services.onboarding_service import onboarding_service
        tenant_details = onboarding_service.get_tenant_details_by_slug(canonical_slug) or {}
        tenant_meta = tenant_details.get("metadata") or (tenant_details.get("tenant", {}) or {}).get("metadata") or {}
        custom_hook = (
            tenant_meta.get("webhook_url")
            or (tenant_meta.get("payment_settings", {}) or {}).get("webhook_url")
        )
        if custom_hook and custom_hook.startswith("http"):
            custom_payload = {
                "event": "ORDER_PENDING",
                "event_type": "INVOICE_CREATED",
                "tenant_slug": canonical_slug,
                "tenant_id": tenant_uuid,
                "order_id": payload["order_id"],
                "invoice_reference": invoice_reference,
                "product_name": str(invoice.get("product_name") or "Produk Digital"),
                "total_amount": int(invoice.get("amount") or 0),
                "base_amount": int(invoice.get("base_amount") or invoice.get("amount") or 0),
                "unique_code": int(invoice.get("unique_code") or 0),
                "buyer_name": buyer_name or "Pelanggan",
                "buyer_email": buyer_email or "",
                "buyer_phone": buyer_phone or "",
                "gateway_channel": gateway_channel,
                "status": "PENDING",
                "currency": "IDR",
                "qr_string": invoice.get("qr_string") or "",
                "qr_code_url": invoice.get("qr_code_url") or "",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            async with httpx.AsyncClient(timeout=10.0) as client:
                custom_response = await client.post(custom_hook, json=custom_payload)
                logger.info("[TENANT CUSTOM WEBHOOK] Dispatched: %s", custom_response.status_code)
    except Exception as hook_err:
        logger.warning("[TENANT CUSTOM WEBHOOK ERROR] %s", hook_err)

    return inbox_result


async def dispatch_meta_capi_checkout_initiated(
    tenant_slug: str,
    invoice: Dict[str, Any],
    buyer_name: str,
    buyer_email: Optional[str] = None,
    buyer_phone: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Mengirimkan event 'InitiateCheckout' ke Meta Conversions API (CAPI)
    saat QRIS Dinamis berhasil diterbitkan ke pembeli.
    Menggunakan hashing SHA-256 untuk Nama, Email, dan Nomor WhatsApp.
    """
    clean_slug = str(tenant_slug or "").strip().lower()
    order_id = str(invoice.get("external_id") or invoice.get("order_id") or f"ORD-{uuid.uuid4().hex[:8].upper()}")
    total_amount = float(invoice.get("amount") or 0)
    product_name = str(invoice.get("product_name") or "Produk Digital")

    # 1. Resolusi Kredensial Pixel & CAPI Token dari profil tenant / metadata
    pixel_id = None
    access_token = None
    try:
        from app.services.onboarding_service import onboarding_service
        tenant_details = onboarding_service.get_tenant_details_by_slug(clean_slug) or {}
        tenant_meta = tenant_details.get("metadata") or (tenant_details.get("tenant", {}) or {}).get("metadata") or {}

        pixel_id = (
            tenant_meta.get("pixel_id")
            or tenant_meta.get("meta_pixel_id")
            or (tenant_meta.get("tracking") or {}).get("pixel_id")
            or (tenant_meta.get("meta_config") or {}).get("pixel_id")
        )
        access_token = (
            tenant_meta.get("capi_token")
            or tenant_meta.get("meta_capi_token")
            or (tenant_meta.get("meta_config") or {}).get("access_token")
            or (tenant_meta.get("tracking") or {}).get("capi_token")
        )
    except Exception as cred_err:
        logger.debug(f"[CAPI CREDENTIAL RESOLVE NOTE] {cred_err}")

    # Fallback ke env default jika tenant belum mengisi kredensial khusus
    if not pixel_id:
        pixel_id = os.getenv("META_PIXEL_ID") or os.getenv("META_DATASET_ID") or "mock_pixel_boontrack"
    if not access_token:
        access_token = os.getenv("META_CAPI_TOKEN") or os.getenv("WHATSAPP_TOKEN") or "mock_token"

    # 2. Hashing data privasi pembeli (Zero PII Leakage)
    clean_phone_capi = normalize_phone_for_capi(buyer_phone)
    hashed_phone = hash_sha256(clean_phone_capi) if clean_phone_capi else None
    hashed_email = hash_sha256(buyer_email) if buyer_email else None

    hashed_fn = None
    if buyer_name and buyer_name.lower() != "kakak":
        first_word = buyer_name.strip().split()[0]
        hashed_fn = hash_sha256(first_word)

    event_id = f"INIT_{order_id}"
    event_time = int(datetime.now(timezone.utc).timestamp())

    user_data = {}
    if hashed_phone:
        user_data["ph"] = [hashed_phone]
    if hashed_email:
        user_data["em"] = [hashed_email]
    if hashed_fn:
        user_data["fn"] = [hashed_fn]

    custom_data = {
        "currency": "IDR",
        "value": total_amount,
        "content_name": product_name,
        "content_ids": [order_id],
        "content_type": "product",
        "status": "pending",
    }

    capi_body = {
        "data": [
            {
                "event_name": "InitiateCheckout",
                "event_time": event_time,
                "event_id": event_id,
                "action_source": "business_messaging",
                "user_data": user_data,
                "custom_data": custom_data,
            }
        ]
    }

    delivery_status = "PENDING"
    resp_text = None

    if str(pixel_id).startswith("mock_") or str(access_token).startswith("mock_"):
        logger.info(
            f"[META CAPI MOCK] InitiateCheckout for '{clean_slug}' | order_id='{order_id}' | "
            f"value=Rp{total_amount:,.0f} | pixel='{pixel_id}'"
        )
        delivery_status = "MOCK_SENT"
    else:
        url = f"https://graph.facebook.com/v21.0/{pixel_id}/events"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, json=capi_body, params={"access_token": access_token})
                resp_text = res.text
                if res.status_code in (200, 201):
                    delivery_status = "SENT"
                    logger.info(f"[META CAPI SUCCESS] InitiateCheckout dispatched for '{clean_slug}' -> Pixel {pixel_id}: {res.status_code}")
                else:
                    delivery_status = "FAILED"
                    logger.warning(f"[META CAPI WARN] Failed ({res.status_code}): {res.text[:200]}")
        except Exception as capi_err:
            delivery_status = "FAILED"
            resp_text = str(capi_err)
            logger.error(f"[META CAPI EXCEPTION] {capi_err}")

    # 3. Catat ke event_ledger database jika ada tabelnya
    try:
        from app.core.database import get_db_connection
        conn = get_db_connection()
        if conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO event_ledger (event_id, tenant_id, event_name, occurred_at, payload, delivery_status, response_payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (event_id) DO NOTHING;
                    """,
                    (
                        event_id,
                        clean_slug,
                        "InitiateCheckout",
                        datetime.now(timezone.utc),
                        json.dumps(capi_body),
                        delivery_status,
                        resp_text,
                    )
                )
            conn.commit()
            conn.close()
    except Exception:
        pass

    return {
        "status": delivery_status,
        "event_id": event_id,
        "pixel_id": pixel_id,
        "value": total_amount,
    }


async def dispatch_checkout_events(
    tenant_slug: str,
    invoice: Dict[str, Any],
    buyer_name: str,
    buyer_email: Optional[str] = None,
    buyer_phone: Optional[str] = None,
    gateway_channel: str = "unofficial_evolution",
):
    """
    Fungsi orkestrator yang memicu Universal Webhook Dispatch dan Meta Conversions API
    secara bersamaan di latar belakang tanpa memblokir respon percakapan WhatsApp.
    """
    webhook_error: Optional[Exception] = None
    try:
        await dispatch_universal_transaction_webhook(
            tenant_slug=tenant_slug,
            invoice=invoice,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer_phone=buyer_phone,
            gateway_channel=gateway_channel,
        )
    except Exception as wh_err:
        webhook_error = wh_err
        logger.error(f"[CHECKOUT EVENTS WEBHOOK ERROR] {wh_err}")

    try:
        await dispatch_meta_capi_checkout_initiated(
            tenant_slug=tenant_slug,
            invoice=invoice,
            buyer_name=buyer_name,
            buyer_email=buyer_email,
            buyer_phone=buyer_phone,
        )
    except Exception as capi_err:
        logger.error(f"[CHECKOUT EVENTS CAPI ERROR] {capi_err}")

    if webhook_error is not None:
        raise webhook_error
# ==============================================================================
# B01-R1: Durable Order Dispatch Outbox (SQLite WAL) & Background Retry Worker
# ==============================================================================
import asyncio
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

_OUTBOX_DEFAULT_DB = str(Path(tempfile.gettempdir()) / "boontrack_core_order_outbox.sqlite3")
_outbox_worker_task: Optional[asyncio.Task] = None


def _is_test_runtime_env() -> bool:
    return bool(
        os.getenv("PYTEST_CURRENT_TEST")
        or os.getenv("TEST_IN_DOCKER_INTERNAL_NET") == "1"
        or str(os.getenv("ENVIRONMENT") or os.getenv("APP_ENV") or "").strip().lower() in ("test", "testing")
    )


def _is_ephemeral_db_path(raw_path: str) -> bool:
    clean = str(raw_path or "").strip()
    if not clean or clean == ":memory:" or clean.startswith("file::memory:"):
        return True
    normalized = clean.replace("\\", "/").lower()
    if normalized.startswith("/tmp/") or normalized == "/tmp" or normalized.startswith("/var/tmp/"):
        return True
    try:
        resolved = Path(clean).resolve()
        temp_root = Path(tempfile.gettempdir()).resolve()
        if resolved == temp_root or temp_root in resolved.parents:
            return True
    except Exception:
        pass
    return False


def validate_order_outbox_durability_config(
    db_path: Optional[str] = None,
    *,
    require_persistent: Optional[bool] = None,
) -> str:
    # B01-R1: Enforce configured persistent storage path outside ephemeral /tmp in non-test runtime.
    enforce = (not _is_test_runtime_env()) if require_persistent is None else bool(require_persistent)
    configured = (db_path if db_path is not None else os.getenv("BOONTRACK_ORDER_OUTBOX_DB") or "").strip()

    if enforce:
        if not configured:
            raise RuntimeError(
                "ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED: BOONTRACK_ORDER_OUTBOX_DB must be configured to a persistent volume path."
            )
        if _is_ephemeral_db_path(configured):
            raise RuntimeError(
                f"ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED: '{configured}' points to ephemeral/in-memory storage."
            )
        resolved_path = configured
    else:
        resolved_path = configured or _OUTBOX_DEFAULT_DB

    try:
        parent_dir = Path(resolved_path).parent
        parent_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        raise RuntimeError(
            f"ORDER_OUTBOX_PERSISTENT_STORAGE_REQUIRED: cannot access persistent directory for '{resolved_path}': {exc}"
        ) from exc

    return resolved_path


def get_order_outbox_db_path() -> str:
    return validate_order_outbox_durability_config()


class OrderDispatchOutbox:
    """Durable SQLite WAL outbox guaranteeing at-least-once delivery to Inbox across restarts."""

    def __init__(self, db_path: Optional[str] = None):
        self.db_path = db_path or get_order_outbox_db_path()
        self._lock = threading.Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS order_dispatch_outbox (
                        idempotency_key TEXT PRIMARY KEY,
                        order_id TEXT NOT NULL,
                        tenant_slug TEXT NOT NULL,
                        tenant_uuid TEXT NOT NULL,
                        invoice_reference TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at REAL NOT NULL DEFAULT 0,
                        lease_until REAL NOT NULL DEFAULT 0,
                        last_error TEXT,
                        response_json TEXT,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_order_outbox_due
                    ON order_dispatch_outbox (status, next_attempt_at, lease_until);
                    """
                )
            finally:
                conn.close()

    def enqueue(
        self,
        *,
        tenant_slug: str,
        tenant_uuid: str,
        payload: Dict[str, Any],
        invoice_reference: str,
    ) -> Dict[str, Any]:
        idempotency_key = f"core-order:{tenant_uuid}:{invoice_reference}"
        if len(idempotency_key) > 255:
            raise ValueError("Idempotency-Key exceeds public.orders.idempotency_key limit (255).")
        payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute(
                    "SELECT * FROM order_dispatch_outbox WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    conn.execute("COMMIT;")
                    return dict(existing)
                conn.execute(
                    """
                    INSERT INTO order_dispatch_outbox (
                        idempotency_key, order_id, tenant_slug, tenant_uuid,
                        invoice_reference, payload_json, status, attempts,
                        next_attempt_at, lease_until, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, 0, ?, ?)
                    """,
                    (
                        idempotency_key,
                        str(payload["order_id"]),
                        tenant_slug,
                        tenant_uuid,
                        invoice_reference,
                        payload_json,
                        now,
                        now,
                        now,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM order_dispatch_outbox WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                conn.execute("COMMIT;")
                return dict(row)
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def claim_due(self, *, limit: int = 10, lease_seconds: float = 30.0, now: Optional[float] = None) -> List[Dict[str, Any]]:
        ts = now if now is not None else time.time()
        lease_until = ts + lease_seconds
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                rows = conn.execute(
                    """
                    SELECT * FROM order_dispatch_outbox
                    WHERE status = 'PENDING'
                      AND next_attempt_at <= ?
                      AND lease_until <= ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (ts, ts, limit),
                ).fetchall()
                claimed: List[Dict[str, Any]] = []
                for row in rows:
                    conn.execute(
                        "UPDATE order_dispatch_outbox SET lease_until = ?, updated_at = ? WHERE idempotency_key = ?",
                        (lease_until, ts, row["idempotency_key"]),
                    )
                    item = dict(row)
                    item["lease_until"] = lease_until
                    claimed.append(item)
                conn.execute("COMMIT;")
                return claimed
            except Exception:
                conn.execute("ROLLBACK;")
                raise
            finally:
                conn.close()

    def mark_delivered(self, idempotency_key: str, response_body: Dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE order_dispatch_outbox
                    SET status = 'DELIVERED',
                        attempts = attempts + 1,
                        lease_until = 0,
                        last_error = NULL,
                        response_json = ?,
                        updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (json.dumps(response_body, ensure_ascii=False), now, idempotency_key),
                )
            finally:
                conn.close()

    def mark_retry(self, idempotency_key: str, error_msg: str, *, backoff_seconds: Optional[float] = None) -> None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT attempts FROM order_dispatch_outbox WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                attempts = int(row["attempts"]) + 1 if row else 1
                delay = backoff_seconds if backoff_seconds is not None else min(300.0, float(2 ** min(attempts, 8)))
                conn.execute(
                    """
                    UPDATE order_dispatch_outbox
                    SET status = 'PENDING',
                        attempts = ?,
                        next_attempt_at = ?,
                        lease_until = 0,
                        last_error = ?,
                        updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (attempts, now + delay, error_msg[:500], now, idempotency_key),
                )
            finally:
                conn.close()

    def mark_dead_letter(self, idempotency_key: str, error_msg: str) -> None:
        now = time.time()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    UPDATE order_dispatch_outbox
                    SET status = 'DEAD_LETTER',
                        attempts = attempts + 1,
                        lease_until = 0,
                        last_error = ?,
                        updated_at = ?
                    WHERE idempotency_key = ?
                    """,
                    (error_msg[:500], now, idempotency_key),
                )
            finally:
                conn.close()

    def get(self, idempotency_key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM order_dispatch_outbox WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                return dict(row) if row else None
            finally:
                conn.close()


def _is_permanent_4xx_error(err: Exception) -> bool:
    msg = str(err)
    for code in ("INBOX_DISPATCH_HTTP_400", "INBOX_DISPATCH_HTTP_401", "INBOX_DISPATCH_HTTP_403", "INBOX_DISPATCH_HTTP_404", "INBOX_DISPATCH_HTTP_409", "INBOX_DISPATCH_HTTP_422"):
        if code in msg:
            return True
    return False


async def deliver_outbox_entry(
    outbox: OrderDispatchOutbox,
    entry: Dict[str, Any],
    *,
    retry_backoff_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """Attempt delivery of a single durable outbox entry to Inbox."""
    if entry.get("status") == "DELIVERED" and entry.get("response_json"):
        return {"acknowledged": True, "inbox_result": json.loads(entry["response_json"]), "idempotency_key": entry["idempotency_key"]}

    payload = json.loads(entry["payload_json"])
    try:
        inbox_result = await forward_canonical_order_to_inbox(
            tenant_slug=entry["tenant_slug"],
            tenant_uuid=entry["tenant_uuid"],
            payload=payload,
            invoice_reference=entry["invoice_reference"],
        )
        outbox.mark_delivered(entry["idempotency_key"], inbox_result)
        return {"acknowledged": True, "inbox_result": inbox_result, "idempotency_key": entry["idempotency_key"]}
    except Exception as exc:
        if _is_permanent_4xx_error(exc):
            outbox.mark_dead_letter(entry["idempotency_key"], str(exc))
            return {"acknowledged": False, "queued": False, "dead_letter": True, "error": str(exc), "idempotency_key": entry["idempotency_key"]}
        outbox.mark_retry(entry["idempotency_key"], str(exc), backoff_seconds=retry_backoff_seconds)
        return {"acknowledged": False, "queued": True, "dead_letter": False, "error": str(exc), "idempotency_key": entry["idempotency_key"]}


async def process_order_outbox_once(
    *,
    db_path: Optional[str] = None,
    limit: int = 10,
    now: Optional[float] = None,
    retry_backoff_seconds: Optional[float] = None,
) -> Dict[str, int]:
    outbox = OrderDispatchOutbox(db_path=db_path)
    due = outbox.claim_due(limit=limit, now=now)
    delivered = 0
    retried = 0
    dead_lettered = 0
    for entry in due:
        res = await deliver_outbox_entry(outbox, entry, retry_backoff_seconds=retry_backoff_seconds)
        if res.get("acknowledged"):
            delivered += 1
        elif res.get("dead_letter"):
            dead_lettered += 1
        else:
            retried += 1
    return {"claimed": len(due), "delivered": delivered, "retried": retried, "dead_lettered": dead_lettered}


async def dispatch_order_durable(
    *,
    tenant_slug: str,
    invoice: Dict[str, Any],
    buyer_name: str,
    buyer_email: Optional[str] = None,
    buyer_phone: Optional[str] = None,
    gateway_channel: str = "unofficial_evolution",
    db_path: Optional[str] = None,
    retry_backoff_seconds: Optional[float] = None,
) -> Dict[str, Any]:
    """
    B01-R1 Durable Order Dispatch:
    1. Validates canonical tenant & Option A contract (fail-closed on DANA_BISNIS / invalid product).
    2. Persists exact payload to SQLite WAL outbox BEFORE attempting network delivery.
    3. Attempts immediate synchronous delivery to Inbox; returns acknowledged=True ONLY on Inbox 200/201.
    """
    clean_slug = str(tenant_slug or "").strip().lower()
    if not clean_slug:
        raise ValueError("TENANT_SLUG_REQUIRED")

    from app.services.whatsapp.evolution_security import resolve_canonical_tenant_record

    tenant_record = resolve_canonical_tenant_record(clean_slug)
    if not tenant_record or not tenant_record.get("id"):
        raise RuntimeError("CANONICAL_TENANT_RESOLUTION_FAILED")
    tenant_uuid = str(uuid.UUID(str(tenant_record["id"])))
    canonical_slug = str(tenant_record.get("slug") or clean_slug).strip().lower()

    payload = build_canonical_inbox_order_payload(
        tenant_slug=canonical_slug,
        tenant_uuid=tenant_uuid,
        invoice=invoice,
        buyer_name=buyer_name,
        buyer_phone=buyer_phone,
        gateway_channel=gateway_channel,
    )
    invoice_reference = str(payload["payment"]["invoice_reference"])

    outbox = OrderDispatchOutbox(db_path=db_path)
    entry = outbox.enqueue(
        tenant_slug=canonical_slug,
        tenant_uuid=tenant_uuid,
        payload=payload,
        invoice_reference=invoice_reference,
    )
    result = await deliver_outbox_entry(outbox, entry, retry_backoff_seconds=retry_backoff_seconds)
    return result


def start_order_outbox_worker(interval_seconds: int = 15) -> Optional[asyncio.Task]:
    """Starts the durable periodic order outbox retry worker after validating persistent storage."""
    global _outbox_worker_task
    # B01-R1: Fail startup immediately if durable outbox storage configuration is invalid
    resolved_db = validate_order_outbox_durability_config()
    OrderDispatchOutbox(db_path=resolved_db)
    if _outbox_worker_task is not None and not _outbox_worker_task.done():
        return _outbox_worker_task

    async def _loop():
        while True:
            try:
                await process_order_outbox_once()
            except Exception as err:
                logger.warning("[ORDER OUTBOX WORKER] cycle error: %s", err)
            await asyncio.sleep(max(5, int(interval_seconds)))

    try:
        loop = asyncio.get_running_loop()
        _outbox_worker_task = loop.create_task(_loop())
        logger.info("[ORDER OUTBOX WORKER] Started durable retry worker (interval=%ss)", interval_seconds)
        return _outbox_worker_task
    except RuntimeError:
        return None
