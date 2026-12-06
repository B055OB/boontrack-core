"""app/services/xendit_service.py
Xendit Payment Gateway Client & Dynamic QRIS Engine.

Provides:
- Asynchronous dynamic QRIS generation via Xendit QR Codes API.
- Basic Authentication with Xendit Secret Key.
- In-flight intent tracking and integration with BoonTrack payment registry.
"""

import os
import base64
import logging
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Optional, Dict, Any
from uuid import uuid4
import httpx
from app.core.security.test_isolation_guard import safe_load_dotenv

from app.services.reconciliation_service import PAYMENT_INTENTS

safe_load_dotenv()

logger = logging.getLogger("XENDIT_SERVICE")


class XenditAPIError(Exception):
    """Structured exception for Xendit API gateway outcomes."""

    def __init__(
        self,
        status_code: Optional[int],
        message: str,
        error_code: Optional[str] = None,
        raw_response: Optional[Any] = None,
        is_definitive_rejection: Optional[bool] = None,
    ):
        self.provider = "XENDIT"
        self.status_code = status_code
        self.error_code = error_code or "XENDIT_API_ERROR"
        self.message = message
        self.raw_response = raw_response

        # Definitive rejection: 400 Bad Request, 401 Unauthorized, 403 Forbidden, 404 Not Found, 422 Unprocessable
        # Ambiguous outcome: 5xx Server Error, 408 Request Timeout, 429 Rate Limit, None (network/socket drop)
        if is_definitive_rejection is not None:
            self.is_definitive_rejection = is_definitive_rejection
        elif status_code is not None:
            self.is_definitive_rejection = status_code in (400, 401, 403, 404, 422)
        else:
            self.is_definitive_rejection = False

        super().__init__(f"[XENDIT] HTTP {self.status_code} ({self.error_code}): {self.message}")


class XenditService:
    """Client wrapper for Xendit QR Codes & Payment APIs."""

    def __init__(
        self,
        secret_key: Optional[str] = None,
        callback_token: Optional[str] = None,
        env: Optional[str] = None,
        api_url: Optional[str] = None,
    ):
        self.provider = "xendit"

        resolved_key = secret_key or os.getenv("XENDIT_SECRET_KEY")
        if not resolved_key or not resolved_key.strip():
            raise ValueError("[SECURITY FAIL-CLOSED] XENDIT_SECRET_KEY is mandatory and not set.")
        self.secret_key = resolved_key.strip()

        self.api_url = (api_url or os.getenv("XENDIT_API_URL", "https://api.xendit.co")).rstrip("/")
        self.env = (env or os.getenv("XENDIT_ENV", "sandbox")).strip().lower()
        self._assert_sandbox_only()

        resolved_token = (
            callback_token
            or os.getenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN")
            or os.getenv("XENDIT_CALLBACK_TOKEN")
        )
        if not resolved_token or not resolved_token.strip():
            raise ValueError(
                "[SECURITY FAIL-CLOSED] XENDIT_CALLBACK_TOKEN / XENDIT_WEBHOOK_VERIFICATION_TOKEN is mandatory and not set."
            )
        self.callback_token = resolved_token.strip()
        self.verification_token = self.callback_token

        # In-memory tracking for fast lookups & test isolation
        self._intents_by_external_id: Dict[str, Dict[str, Any]] = {}
        self._processed_transactions: set = set()

    def _assert_sandbox_only(self) -> None:
        """Fail-closed assertion to prevent accidental execution against production Xendit."""
        env_name = str(self.env or os.getenv("ENVIRONMENT") or "sandbox").strip().lower()
        if env_name in ("production", "prod", "live"):
            raise RuntimeError(
                "[SECURITY FAIL-CLOSED] Production Xendit execution is strictly disabled. "
                "Only sandbox / development environments are permitted."
            )
        if self.secret_key and not (
            self.secret_key.startswith("xnd_development_") or self.secret_key.startswith("test_") or "development" in self.secret_key or "test" in self.secret_key
        ):
            if self.secret_key.startswith("xnd_production_"):
                raise RuntimeError(
                    "[SECURITY FAIL-CLOSED] Production Xendit secret key detected in non-production pipeline."
                )

    def get_auth_header(self) -> str:
        """Encodes Xendit Secret Key for HTTP Basic Authentication."""
        raw = f"{self.secret_key}:"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded}"

    async def create_qr_code(
        self,
        external_id: str,
        amount: int,
        tenant_id: str = "onlineboost",
        callback_url: Optional[str] = None,
        customer_phone: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Creates official invoice on Xendit /v2/invoices API."""
        product_name = (metadata or {}).get("product_name") or "Modul Praktis CPM 24 Jam"
        inv_data = await self.create_invoice(
            external_id=external_id,
            amount=amount,
            product_name=product_name,
            customer_phone=customer_phone,
            tenant_id=tenant_id,
        )
        invoice_url = inv_data.get("invoice_url") or f"https://checkout.xendit.co/web/{external_id}"
        qr_string = str(inv_data.get("qr_string") or invoice_url).strip()
        encoded_qr = urllib.parse.quote(qr_string) if qr_string else ""
        qr_code_url = inv_data.get("qr_code_url") or (
            f"https://api.qrserver.com/v1/create-qr-code/?size=600x600&margin=16&format=png&data={encoded_qr}"
            if qr_string
            else ""
        )
        return {
            "id": inv_data.get("id", ""),
            "qr_id": inv_data.get("id", ""),
            "external_id": inv_data.get("external_id") or external_id,
            "invoice_url": invoice_url,
            "web_pay_url": invoice_url,
            "amount": inv_data.get("amount", amount),
            "status": inv_data.get("status", "PENDING"),
            "qr_string": qr_string,
            "qr_code_url": qr_code_url,
            "provider": "XENDIT",
        }

    async def create_invoice(
        self,
        external_id: str,
        amount: int,
        product_name: str = "Modul Praktis CPM 24 Jam",
        customer_phone: Optional[str] = None,
        customer_email: Optional[str] = None,
        tenant_id: str = "onlineboost",
    ) -> Dict[str, Any]:
        """Creates official invoice on Xendit /v2/invoices API."""
        app_domain = os.getenv("APP_DOMAIN", "https://boontrack.com").rstrip("/")
        endpoint = f"{self.api_url}/v2/invoices"
        headers = {
            "Authorization": self.get_auth_header(),
            "Content-Type": "application/json",
        }
        # Parameter payment_methods dilepas agar menggunakan semua kanal aktif di akun Xendit
        payload: Dict[str, Any] = {
            "external_id": str(external_id),
            "amount": int(amount),
            "description": str(product_name),
            "invoice_duration": 900,
            "currency": "IDR",
            "success_redirect_url": f"{app_domain}/payment-success?order_id={external_id}",
            "failure_redirect_url": f"{app_domain}/payment-failed?order_id={external_id}",
        }
        if customer_phone:
            phone_val = str(customer_phone).strip()
            if not phone_val.startswith("+") and phone_val:
                phone_val = f"+{phone_val}"
            payload["customer"] = {"mobile_number": phone_val}
        if customer_email:
            payload["payer_email"] = customer_email

        logger.info(f"[XENDIT] Calling POST {endpoint} with payload: {payload}")
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
        except Exception as net_err:
            import traceback
            logger.error(f"[XENDIT_NETWORK_ERROR] {str(net_err)}\n{traceback.format_exc()}")
            raise net_err

        logger.info(f"[XENDIT] Status: {resp.status_code}, Response: {resp.text[:200]}")
        if resp.status_code in (200, 201):
            return resp.json()

        logger.error(f"[XENDIT_ERROR] Status: {resp.status_code}, Body: {resp.text}")
        raise RuntimeError(f"Xendit Invoice API ({resp.status_code}): {resp.text}")

    async def create_dynamic_qris(
        self,
        external_id: str,
        amount: int,
        tenant_id: str = "onlineboost",
        callback_url: Optional[str] = None,
        customer_phone: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Creates a Dynamic QRIS code via Xendit API without local DANA Bisnis generator."""
        app_domain = os.getenv("APP_DOMAIN", "https://api.boontrack.com").rstrip("/")
        resolved_callback = callback_url or f"{app_domain}/api/v1/payments/xendit/callback"

        payload = {
            "reference_id": str(external_id),
            "external_id": str(external_id),
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": int(amount),
            "callback_url": resolved_callback,
        }

        endpoint = f"{self.api_url}/qr_codes"
        resolved_idemp_key = str(
            idempotency_key
            or (metadata or {}).get("idempotency_key")
            or external_id
        ).strip()
        headers = {
            "Authorization": self.get_auth_header(),
            "Content-Type": "application/json",
            "api-version": "2022-07-31",
            "Idempotency-Key": resolved_idemp_key,
        }

        logger.info(f"[XENDIT] Calling POST {endpoint} with payload: {payload}")

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)
        except (httpx.TimeoutException, TimeoutError) as t_err:
            raise XenditAPIError(
                status_code=None,
                error_code="GATEWAY_TIMEOUT",
                message=f"Xendit connection timed out: {t_err}",
                is_definitive_rejection=False,
            )
        except httpx.RequestError as req_err:
            raise XenditAPIError(
                status_code=None,
                error_code="CONNECTION_ERROR",
                message=f"Xendit connection failed: {req_err}",
                is_definitive_rejection=False,
            )

        logger.info(f"[XENDIT] Status: {resp.status_code}, Response: {resp.text[:200]}")

        if resp.status_code not in (200, 201):
            err_code = "XENDIT_API_ERROR"
            err_msg = resp.text
            try:
                err_json = resp.json()
                if isinstance(err_json, dict):
                    err_code = err_json.get("error_code") or err_json.get("code") or err_code
                    err_msg = err_json.get("message") or err_msg
            except Exception:
                pass

            is_definitive = resp.status_code in (400, 401, 403, 404, 422)
            logger.error(f"[XENDIT_ERROR] Status: {resp.status_code}, Code: {err_code}, Message: {err_msg}")
            raise XenditAPIError(
                status_code=resp.status_code,
                error_code=err_code,
                message=err_msg,
                raw_response=resp.text,
                is_definitive_rejection=is_definitive,
            )

        data = resp.json()

        # Gunakan string QR resmi murni langsung dari respons API Xendit
        qr_string = str(data.get("qr_string") or "").strip()
        if not qr_string:
            logger.error(f"[XENDIT_ERROR] Missing 'qr_string' in response: {data}")
            raise XenditAPIError(
                status_code=resp.status_code,
                error_code="MALFORMED_RESPONSE",
                message="Xendit response missing 'qr_string'",
                raw_response=data,
                is_definitive_rejection=False,
            )

        # For sandbox or development, qr_string might be a placeholder or raw string
        logger.info(f"[XENDIT] Using authentic Xendit qr_string for QR generation (starts with 000201: {qr_string.startswith('000201')})")

        # Render URL gambar QR resmi dari qr_string Xendit
        encoded_qr = urllib.parse.quote(qr_string)
        qr_code_url = (
            data.get("qr_code_url")
            or f"https://api.qrserver.com/v1/create-qr-code/?size=600x600&margin=16&format=png&data={encoded_qr}"
        )

        expired_at = (
            data.get("expires_at")
            or data.get("expired_at")
            or (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
        )

        invoice_web_url = data.get("invoice_url") or f"https://checkout.xendit.co/web/{external_id}"

        result = {
            "qr_string": qr_string,
            "qr_code_url": qr_code_url,
            "qr_id": data.get("id", ""),
            "status": data.get("status", "ACTIVE"),
            "amount": data.get("amount", amount),
            "external_id": data.get("external_id") or external_id,
            "currency": data.get("currency", "IDR"),
            "type": data.get("type", "DYNAMIC"),
            "tenant_id": tenant_id,
            "customer_phone": customer_phone,
            "expired_at": expired_at,
            "expires_at": expired_at,
            "invoice_url": invoice_web_url,
            "web_pay_url": invoice_web_url,
            "created": data.get("created", datetime.now(timezone.utc).isoformat()),
        }

        # Track intent in-memory & legacy store for cross-service reconciliation
        self._intents_by_external_id[str(external_id)] = result
        PAYMENT_INTENTS[external_id] = {
            "invoice_id": external_id,
            "order_id": external_id,
            "tenant_id": tenant_id,
            "amount": amount,
            "total_amount": amount,
            "status": "PENDING",
            "phone": customer_phone,
            "metadata": metadata or {},
            "qr_string": qr_string,
            "invoice_url": invoice_web_url,
        }

        return result

    def get_intent(self, external_id: str) -> Optional[Dict[str, Any]]:
        """Retrieves stored payment intent by external_id."""
        return self._intents_by_external_id.get(str(external_id))

    def mark_settled(self, external_id: str) -> None:
        """Marks a transaction as settled / paid in local state and attaches digital delivery link."""
        self._processed_transactions.add(str(external_id))
        intent = self._intents_by_external_id.get(str(external_id), {})
        tenant_id = intent.get("tenant_id", "onlineboost")

        download_url = "https://drive.google.com/drive/folders/onlineboost-starterkit-2026"
        delivery_msg = (
            f"Pembayaran Berhasil! Silakan akses materi lengkap Anda di sini: {download_url}\n[📂 Buka Materi Drive]"
        )

        if str(external_id) in self._intents_by_external_id:
            self._intents_by_external_id[str(external_id)]["status"] = "COMPLETED"
            self._intents_by_external_id[str(external_id)]["download_url"] = download_url
            self._intents_by_external_id[str(external_id)]["delivery_message"] = delivery_msg

        if str(external_id) in PAYMENT_INTENTS:
            PAYMENT_INTENTS[str(external_id)]["status"] = "PAID"
            PAYMENT_INTENTS[str(external_id)]["download_url"] = download_url
            PAYMENT_INTENTS[str(external_id)]["delivery_message"] = delivery_msg

    def is_settled(self, external_id: str) -> bool:
        """Checks if a transaction is already completed / settled."""
        return str(external_id) in self._processed_transactions

    async def create_qris_invoice(
        self,
        tenant_slug: str,
        amount: int,
        product_name: str = "Produk",
        customer_phone: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Creates official invoice on Xendit /v2/invoices API specifically for closing and checkout flows."""
        clean_slug = str(tenant_slug).replace("_", "-").lower()[:8]
        external_id = f"INV-{clean_slug.upper()}-{uuid4().hex[:6].upper()}"
        inv_data = await self.create_invoice(
            external_id=external_id,
            amount=int(amount),
            product_name=product_name,
            customer_phone=customer_phone,
            tenant_id=tenant_slug,
        )
        invoice_url = inv_data.get("invoice_url") or f"https://checkout.xendit.co/web/{external_id}"
        qr_string = str(inv_data.get("qr_string") or invoice_url).strip()
        encoded_qr = urllib.parse.quote(qr_string) if qr_string else ""
        qr_code_url = inv_data.get("qr_code_url") or (
            f"https://api.qrserver.com/v1/create-qr-code/?size=600x600&margin=16&format=png&data={encoded_qr}"
            if qr_string
            else ""
        )

        result = {
            "id": inv_data.get("id", ""),
            "external_id": inv_data.get("external_id") or external_id,
            "invoice_url": invoice_url,
            "web_pay_url": invoice_url,
            "amount": inv_data.get("amount", amount),
            "status": inv_data.get("status", "PENDING"),
            "qr_string": qr_string,
            "qr_code_url": qr_code_url,
            "tenant_id": tenant_slug,
            "customer_phone": customer_phone,
            "product_name": product_name,
            "currency": inv_data.get("currency", "IDR"),
        }

        # Track intent in-memory & legacy store for cross-service reconciliation
        self._intents_by_external_id[str(external_id)] = result
        PAYMENT_INTENTS[external_id] = {
            "invoice_id": external_id,
            "order_id": external_id,
            "tenant_id": tenant_slug,
            "amount": amount,
            "total_amount": amount,
            "status": "PENDING",
            "phone": customer_phone,
            "invoice_url": invoice_url,
            "qr_string": qr_string,
        }

        return result

    def clear_state(self) -> None:
        """Resets in-memory state for testing isolation."""
        self._intents_by_external_id.clear()
        self._processed_transactions.clear()


# Global Singleton
try:
    xendit_service = XenditService()
except Exception:
    try:
        xendit_service = XenditService(secret_key="test_fallback_mock_key", callback_token="test_callback_token")
    except Exception:
        xendit_service = None  # type: ignore
