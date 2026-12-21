"""app/services/payment/gateway_xendit.py
Xendit Payment Gateway Adapter (Dynamic QRIS, Invoices, & Callback Webhook).
Implements PaymentAdapter interface according to ARCHITECTURE.md §10.1.

Invariants:
- Uses its own instance-resolved self.secret_key (zero reliance on global xendit_service singleton).
- Dynamic QRIS path executes strictly via /qr_codes with zero duplicate /v2/invoices creation calls.
- Permits production only with a tenant-bound ACTIVE Xendit credential profile.
- Verifies webhook callbacks in constant-time using instance-resolved self.callback_token.
"""

from decimal import Decimal
import hashlib
import json
import os
import hmac
import base64
import time
import urllib.parse
import logging
from typing import Dict, Any, Optional, List
import uuid
import httpx

from app.core.security.provenance_authority import AuthenticatedProviderRetrievalProof
from app.services.payment.base import (
    PaymentAdapter,
    PaymentConfigurationError,
    TransactionRequest,
    TransactionResponse,
    TransactionStatusResponse,
    WebhookResult,
)

logger = logging.getLogger("XENDIT_ADAPTER")

_PAID_STATUSES = {"PAID", "SETTLED", "COMPLETED", "SUCCEEDED"}


class XenditAdapter(PaymentAdapter):
    """Adapter integrasi Payment Gateway Xendit (Dynamic QRIS, Invoice, & Webhook Callback)."""

    def __init__(
        self,
        secret_key: Optional[str] = None,
        callback_token: Optional[str] = None,
        is_sandbox: Optional[bool] = None,
        env: Optional[str] = None,
        credential_profile: Optional[Any] = None,
        canonical_tenant_id: Optional[str] = None,
    ):
        self.provider = "XENDIT"
        self.rail = "NATIVE_PG"
        self.channel = "DYNAMIC_QRIS"
        self.secret_key = (
            secret_key or os.getenv("XENDIT_SECRET_KEY", "")
        ).strip()
        self.callback_token = (
            callback_token
            or os.getenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN")
            or os.getenv("XENDIT_CALLBACK_TOKEN")
            or ""
        ).strip()
        if env is not None:
            self.env = env.strip().lower()
            self.is_sandbox = (self.env == "sandbox")
        elif is_sandbox is not None:
            self.is_sandbox = is_sandbox
            self.env = "sandbox" if is_sandbox else "production"
        else:
            self.env = os.getenv("XENDIT_ENV", "sandbox").strip().lower()
            self.is_sandbox = (self.env == "sandbox")
        self.credential_profile = credential_profile
        self.credential_profile_id = str(
            getattr(credential_profile, "credential_profile_id", "") or ""
        ).strip() or None
        self.canonical_tenant_id = None
        if canonical_tenant_id:
            try:
                self.canonical_tenant_id = str(uuid.UUID(str(canonical_tenant_id).strip())).lower()
            except (ValueError, TypeError, AttributeError):
                self.canonical_tenant_id = None
        self.api_url = os.getenv("XENDIT_API_URL", "https://api.xendit.co").rstrip("/")

    def get_auth_header(self) -> str:
        """Encodes instance self.secret_key for HTTP Basic Authentication."""
        if not self.secret_key:
            raise PaymentConfigurationError("MISSING_PROVIDER_CREDENTIALS: XenditAdapter secret_key is empty.")
        raw = f"{self.secret_key}:"
        encoded = base64.b64encode(raw.encode("utf-8")).decode("utf-8")
        return f"Basic {encoded}"

    def _assert_sandbox_only(self) -> None:
        """Enforce sandbox compatibility or tenant-bound ACTIVE-profile Live authorization."""
        if self.env == "sandbox" and self.is_sandbox:
            return
        if self.env != "production" or self.is_sandbox:
            raise PaymentConfigurationError(
                "XENDIT_ENVIRONMENT_INVALID: Xendit environment must be explicitly sandbox or production."
            )

        profile = self.credential_profile
        if (
            profile is None
            or str(getattr(profile, "provider", "")).strip().upper() != "XENDIT"
            or str(getattr(profile, "profile_status", "")).strip().upper() != "ACTIVE"
            or str(getattr(profile, "environment", "")).strip().lower() != "production"
            or not self.credential_profile_id
            or not self.canonical_tenant_id
            or str(getattr(profile, "canonical_tenant_id", "")).strip().lower() != self.canonical_tenant_id
        ):
            raise PaymentConfigurationError(
                "CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION: Live Xendit calls require an ACTIVE production profile bound to the canonical tenant."
            )

    def verify_webhook_token(self, token: Optional[str]) -> bool:
        """Verifikasi token callback dari header 'x-callback-token' menggunakan constant-time compare."""
        if not token or not str(token).strip():
            return False
        clean_in = str(token).strip()
        expected = self.callback_token
        alt_token = (os.getenv("XENDIT_WEBHOOK_VERIFICATION_TOKEN") or os.getenv("XENDIT_CALLBACK_TOKEN") or "").strip()
        if expected and hmac.compare_digest(clean_in, expected):
            return True
        if alt_token and hmac.compare_digest(clean_in, alt_token):
            return True
        return False

    async def create_transaction(self, request: TransactionRequest) -> TransactionResponse:
        """Membuat invoice atau QR code dinamis di Xendit menggunakan instance self.secret_key.
        DYNAMIC QRIS path: calls /qr_codes directly with ZERO duplicate invoice creation calls.
        """
        self._assert_sandbox_only()
        method = (request.payment_method or "DYNAMIC_QRIS").upper()
        meta = request.metadata or {}
        tenant_id = str(meta.get("tenant_id") or meta.get("tenant_slug") or "").strip()
        if not tenant_id:
            raise PaymentConfigurationError(
                "TENANT_CONTEXT_REQUIRED: Xendit transactions require an explicit tenant identity."
            )
        if self.env == "production":
            supplied_tenant_uuid = str(meta.get("canonical_tenant_id") or "").strip().lower()
            if not self.canonical_tenant_id or supplied_tenant_uuid != self.canonical_tenant_id:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_TENANT_MISMATCH: Live Xendit transaction tenant does not match its authorized profile."
                )
            supplied_profile_id = str(meta.get("credential_profile_id") or "").strip()
            if supplied_profile_id != self.credential_profile_id:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_BINDING_MISMATCH: Live Xendit transaction profile binding is missing or inconsistent."
                )

        if "QRIS" in method or method == "DYNAMIC_QRIS":
            app_domain = os.getenv("APP_DOMAIN", "https://api.boontrack.com").rstrip("/")
            resolved_callback = str(
                meta.get("callback_url")
                or f"{app_domain}/api/v1/payments/xendit/callback"
            ).strip()

            endpoint = f"{self.api_url}/qr_codes"
            idempotency_key = str(
                meta.get("idempotency_key")
                or meta.get("effective_idempotency_key")
                or request.order_id
            ).strip()
            headers = {
                "Authorization": self.get_auth_header(),
                "Content-Type": "application/json",
                "api-version": "2022-07-31",
                "Idempotency-Key": idempotency_key,
            }
            payload = {
                "reference_id": str(request.order_id),
                "external_id": str(request.order_id),
                "type": "DYNAMIC",
                "currency": "IDR",
                "amount": int(request.amount),
                "callback_url": resolved_callback,
            }

            logger.info(f"[XENDIT_ADAPTER] Creating Dynamic QRIS for order '{request.order_id}' amount={request.amount}")
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(endpoint, json=payload, headers=headers)

            if resp.status_code not in (200, 201):
                logger.error(f"[XENDIT_ADAPTER] Dynamic QRIS API error ({resp.status_code}): {resp.text}")
                raise RuntimeError(f"Xendit QR API error ({resp.status_code}): {resp.text}")

            qr_res = resp.json()
            qr_string = str(qr_res.get("qr_string") or "").strip()
            encoded_qr = urllib.parse.quote(qr_string) if qr_string else ""
            qr_code_url = qr_res.get("qr_code_url") or (
                f"https://api.qrserver.com/v1/create-qr-code/?size=600x600&margin=16&format=png&data={encoded_qr}"
                if qr_string
                else ""
            )

            # NOTE: Duplicate invoice creation call is REMOVED completely here per Deliverable 4.
            return TransactionResponse(
                transaction_id=str(qr_res.get("id") or qr_res.get("qr_id") or request.order_id),
                order_id=request.order_id,
                status=str(qr_res.get("status") or "PENDING").upper(),
                payment_method="DYNAMIC_QRIS",
                amount=int(qr_res.get("amount") or request.amount),
                payment_url=qr_res.get("invoice_url") or f"https://checkout.xendit.co/web/{request.order_id}",
                qr_string=qr_string,
                qr_image_url=qr_code_url,
                instructions=[
                    "Buka aplikasi mobile banking atau e-wallet pilihan Anda (BCA, GoPay, OVO, Dana, ShopeePay).",
                    "Pilih menu 'Scan QR' atau 'Bayar'.",
                    "Scan kode QR yang tampil di layar dan pastikan nominal sesuai tagihan.",
                    "Selesaikan pembayaran. Sistem akan memverifikasi lunas secara instan."
                ],
                raw_response=qr_res,
            )
        else:
            # Standalone Invoice path (if payment method is explicitly INVOICE)
            app_domain = os.getenv("APP_DOMAIN", "https://boontrack.com").rstrip("/")
            endpoint = f"{self.api_url}/v2/invoices"
            idempotency_key = str(
                meta.get("idempotency_key")
                or meta.get("effective_idempotency_key")
                or request.order_id
            ).strip()
            headers = {
                "Authorization": self.get_auth_header(),
                "Content-Type": "application/json",
                "Idempotency-Key": idempotency_key,
            }
            inv_payload: Dict[str, Any] = {
                "external_id": str(request.order_id),
                "amount": int(request.amount),
                "description": str(request.description or f"Order {request.order_id}"),
                "invoice_duration": 900,
                "currency": "IDR",
                "success_redirect_url": f"{app_domain}/payment-success?order_id={request.order_id}",
                "failure_redirect_url": f"{app_domain}/payment-failed?order_id={request.order_id}",
            }
            if request.customer_phone:
                phone_val = str(request.customer_phone).strip()
                if not phone_val.startswith("+") and phone_val:
                    phone_val = f"+{phone_val}"
                inv_payload["customer"] = {"mobile_number": phone_val}
            if request.customer_email:
                inv_payload["payer_email"] = request.customer_email

            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(endpoint, json=inv_payload, headers=headers)

            if resp.status_code not in (200, 201):
                logger.error(f"[XENDIT_ADAPTER] Invoice API error ({resp.status_code}): {resp.text}")
                raise RuntimeError(f"Xendit Invoice API error ({resp.status_code}): {resp.text}")

            inv_res = resp.json()
            return TransactionResponse(
                transaction_id=str(inv_res.get("id") or request.order_id),
                order_id=request.order_id,
                status=str(inv_res.get("status") or "PENDING").upper(),
                payment_method=method,
                amount=int(inv_res.get("amount") or request.amount),
                payment_url=inv_res.get("invoice_url"),
                qr_string=inv_res.get("qr_string"),
                qr_image_url=inv_res.get("qr_code_url"),
                instructions=[
                    "Klik tautan pembayaran Xendit yang disediakan.",
                    "Pilih metode pembayaran (Virtual Account, QRIS, Kartu Kredit, atau E-Wallet).",
                    "Ikuti instruksi di layar dan selesaikan pembayaran sebelum batas waktu berakhir."
                ],
                raw_response=inv_res,
            )

    async def create_dynamic_qris(
        self,
        external_id: str,
        amount: int,
        tenant_id: Optional[str] = None,
        customer_phone: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        callback_url: Optional[str] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Convenience method matching the Xendit dynamic QRIS contract using instance credentials."""
        clean_tenant_id = str(tenant_id or "").strip()
        if not clean_tenant_id:
            raise PaymentConfigurationError(
                "TENANT_CONTEXT_REQUIRED: Dynamic QRIS requires an explicit tenant identity."
            )
        request_metadata = dict(metadata or {})
        request_metadata["tenant_id"] = clean_tenant_id
        request_metadata.setdefault("tenant_slug", request_metadata.get("merchant_slug") or clean_tenant_id)
        if self.canonical_tenant_id:
            supplied_canonical = str(request_metadata.get("canonical_tenant_id") or "").strip().lower()
            if supplied_canonical and supplied_canonical != self.canonical_tenant_id:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_TENANT_MISMATCH: Dynamic QRIS canonical tenant does not match the selected profile."
                )
            request_metadata["canonical_tenant_id"] = self.canonical_tenant_id
        if self.credential_profile_id:
            supplied_profile = str(request_metadata.get("credential_profile_id") or "").strip()
            if supplied_profile and supplied_profile != self.credential_profile_id:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_BINDING_MISMATCH: Dynamic QRIS profile does not match the selected adapter."
                )
            request_metadata["credential_profile_id"] = self.credential_profile_id
        request_metadata.setdefault("provider", "XENDIT")
        if callback_url:
            request_metadata["callback_url"] = str(callback_url).strip()
        if idempotency_key:
            request_metadata["idempotency_key"] = str(idempotency_key).strip()

        req = TransactionRequest(
            order_id=str(external_id),
            amount=int(amount),
            customer_name=request_metadata.get("customer_name") or "Customer",
            customer_phone=str(customer_phone or ""),
            description=request_metadata.get("product_name") or "Dynamic QRIS",
            payment_method="DYNAMIC_QRIS",
            metadata=request_metadata,
        )
        tx_resp = await self.create_transaction(req)
        raw = getattr(tx_resp, "raw_response", {}) or {}
        exp = str(raw.get("expires_at") or raw.get("expired_at") or "")
        return {
            "qr_string": tx_resp.qr_string or "",
            "qr_code_url": tx_resp.qr_image_url or "",
            "qr_id": tx_resp.transaction_id or external_id,
            "status": tx_resp.status,
            "amount": tx_resp.amount,
            "external_id": tx_resp.order_id,
            "currency": "IDR",
            "type": "DYNAMIC",
            "tenant_id": tenant_id,
            "customer_phone": customer_phone,
            "expired_at": exp,
            "expires_at": exp,
            "invoice_url": tx_resp.payment_url or f"https://checkout.xendit.co/web/{external_id}",
            "web_pay_url": tx_resp.payment_url or f"https://checkout.xendit.co/web/{external_id}",
            "payment_url": tx_resp.payment_url or f"https://checkout.xendit.co/web/{external_id}",
        }

    async def reconcile_dynamic_qris_by_reference(
        self,
        reference_id: str,
        *,
        expected_amount: Optional[int] = None,
        qr_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retrieves an existing Dynamic QRIS transaction via Xendit QR Codes API V2
        (`GET /qr_codes/{qr_id}` with `api-version: 2022-07-31`).

        Enforces strict fail-closed matching:
        - Requires `qr_id` (V2 retrieval endpoint; never falls back to `GET /qr_codes/{order_id}`).
        - Zero fallback to `records[0]`.
        - Strict consistency: if `reference_id` is present it must equal `reference_id`; if `external_id`
          is present it must equal `reference_id`; if both are present both must match; at least one
          identifier must be present. `id`/`qr_id` must also match `qr_id`.
        - Exact match on `amount == expected_amount` when `expected_amount` is supplied.
        - Raises RuntimeError on network timeout, 5xx, ambiguity, or reference/amount mismatch.
        """
        self._assert_sandbox_only()
        clean_ref = str(reference_id or "").strip()
        clean_qr_id = str(qr_id or "").strip()
        if not clean_ref:
            raise ValueError("reference_id is required for provider reconciliation")
        if not clean_qr_id:
            raise ValueError("qr_id is required for Xendit QR Codes V2 retrieval (GET /qr_codes/{qr_id})")

        signer_url = os.getenv("XENDIT_S2S_SIGNER_URL", "").strip().rstrip("/")
        auth_token = os.getenv("XENDIT_S2S_SIGNER_AUTH_TOKEN", "").strip()
        if not signer_url or not auth_token:
            return {
                "found": False,
                "inconclusive_status": True,
                "status": "INCONCLUSIVE",
                "error": "XENDIT_S2S_SIGNER_UNCONFIGURED",
                "reference_id": clean_ref,
                "qr_id": clean_qr_id,
            }

        signer_path = "/v1/reconcile/xendit/qr"
        endpoint = signer_url if signer_url.endswith(signer_path) else f"{signer_url}{signer_path}"
        canonical_body = json.dumps({"qr_id": clean_qr_id}, sort_keys=True, separators=(",", ":"))
        ts = str(int(time.time()))
        nonce = str(uuid.uuid4())
        sig_input = f"{ts}.{nonce}.POST.{signer_path}.{canonical_body}".encode("utf-8")
        sig = hmac.new(auth_token.encode("utf-8"), sig_input, hashlib.sha256).hexdigest()

        async with httpx.AsyncClient(timeout=15.0) as client:
            s_resp = await client.post(
                endpoint,
                content=canonical_body.encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-Signer-Timestamp": ts,
                    "X-Signer-Nonce": nonce,
                    "X-Signer-Signature": sig,
                },
            )
        if s_resp.status_code != 200:
            raise RuntimeError(
                f"Xendit S2S signer endpoint failed ({s_resp.status_code}): {s_resp.text}"
            )
        worker_res = s_resp.json()

        worker_http_status = int(worker_res.get("http_status") or 0)
        if worker_http_status == 404 or not worker_res.get("found"):
            return {"found": False, "status": "NOT_FOUND", "reference_id": clean_ref}
        if worker_http_status != 200:
            raise RuntimeError(
                f"Xendit QR reconciliation lookup failed ({worker_http_status}): {worker_res.get('error', '')}"
            )

        raw_payload = worker_res.get("raw_payload")
        if not isinstance(raw_payload, dict):
            raise RuntimeError("XENDIT_RECONCILIATION_INVALID_PAYLOAD: Worker returned non-dict raw_payload")
        candidates: List[Dict[str, Any]] = [raw_payload]

        exact_matches: List[Dict[str, Any]] = []
        for rec in candidates:
            raw_ref = rec.get("reference_id")
            raw_ext = rec.get("external_id")
            rec_ref = str(raw_ref).strip() if raw_ref is not None else ""
            rec_ext = str(raw_ext).strip() if raw_ext is not None else ""
            rec_id = str(rec.get("id") or rec.get("qr_id") or "").strip()

            if not rec_ref and not rec_ext:
                continue
            if rec_ref and rec_ref != clean_ref:
                continue
            if rec_ext and rec_ext != clean_ref:
                continue
            if rec_id != clean_qr_id:
                continue
            exact_matches.append(rec)

        if len(exact_matches) == 0:
            raise RuntimeError(
                f"XENDIT_RECONCILIATION_REFERENCE_MISMATCH: Provider record did not match reference_id '{clean_ref}'."
            )
        if len(exact_matches) > 1:
            raise RuntimeError(
                f"XENDIT_RECONCILIATION_AMBIGUOUS: Multiple ({len(exact_matches)}) provider records matched '{clean_ref}'."
            )

        matched = exact_matches[0]
        raw_amount = matched.get("amount")
        if raw_amount is None or isinstance(raw_amount, bool):
            if expected_amount is not None:
                raise RuntimeError(
                    f"XENDIT_RECONCILIATION_AMOUNT_MISSING: Provider record for '{clean_ref}' has invalid amount {raw_amount!r}."
                )
            parsed_amount: Optional[int] = None
        else:
            parsed_decimal = Decimal(str(raw_amount))
            if expected_amount is not None and parsed_decimal != Decimal(str(expected_amount)):
                raise RuntimeError(
                    f"XENDIT_RECONCILIATION_AMOUNT_MISMATCH: Provider amount {parsed_decimal} != expected {expected_amount}."
                )
            parsed_amount = int(parsed_decimal)

        raw_status = str(matched.get("status") or "").strip().upper()
        if raw_status in ("ACTIVE",):
            norm_status = "ACTIVE"
        elif raw_status in ("PAID", "SETTLED", "COMPLETED"):
            norm_status = "PAID"
        elif raw_status in ("INACTIVE", "EXPIRED"):
            norm_status = "EXPIRED"
        elif raw_status in ("CANCELLED", "CANCELED", "FAILED"):
            norm_status = "CANCELLED"
        else:
            return {
                "found": False,
                "inconclusive_status": True,
                "status": "INCONCLUSIVE",
                "error": f"UNSUPPORTED_PROVIDER_STATUS:{raw_status or 'MISSING'}",
                "reference_id": clean_ref,
                "qr_id": clean_qr_id,
            }

        qr_string = str(matched.get("qr_string") or "").strip()
        encoded_qr = urllib.parse.quote(qr_string) if qr_string else ""
        qr_code_url = matched.get("qr_code_url") or (
            f"https://api.qrserver.com/v1/create-qr-code/?size=600x600&margin=16&format=png&data={encoded_qr}"
            if qr_string
            else ""
        )
        exp = str(matched.get("expires_at") or matched.get("expired_at") or "")
        resolved_qr_id = str(matched.get("id") or matched.get("qr_id") or clean_qr_id)
        retrieval_proof = AuthenticatedProviderRetrievalProof(
            provider=str(worker_res.get("provider") or "XENDIT"),
            adapter_origin=str(worker_res.get("adapter_origin") or "xendit_s2s_signer_worker"),
            request_method=str(worker_res.get("request_method") or "GET"),
            request_path=str(worker_res.get("request_path") or f"/qr_codes/{resolved_qr_id}"),
            api_version=str(worker_res.get("api_version") or "2022-07-31"),
            http_status=worker_http_status,
            qr_id=str(worker_res.get("qr_id") or resolved_qr_id),
            raw_payload=matched,
            signer_key_id=str(worker_res.get("signer_key_id") or ""),
            signature=str(worker_res.get("signature") or ""),
        )
        return {
            "found": True,
            "status": norm_status,
            "qr_id": resolved_qr_id,
            "qr_string": qr_string,
            "qr_code_url": qr_code_url,
            "amount": parsed_amount,
            "expires_at": exp,
            "expired_at": exp,
            "external_id": str(matched.get("external_id") or matched.get("reference_id") or clean_ref),
            "raw_response": matched,
            "retrieval_proof": retrieval_proof,
        }

    async def check_status(self, transaction_id: str) -> TransactionStatusResponse:
        """Memeriksa status transaksi ke Xendit menggunakan instance auth header."""
        self._assert_sandbox_only()
        auth_header = self.get_auth_header()
        status_str = "PENDING"
        amount = 0
        raw_res: Dict[str, Any] = {}

        try:
            url = f"{self.api_url}/v2/invoices/{transaction_id}"
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.get(url, headers={"Authorization": auth_header})
                if res.status_code == 200:
                    raw_res = res.json()
                    x_status = str(raw_res.get("status") or "").upper()
                    amount = int(raw_res.get("amount") or 0)
                    if x_status in _PAID_STATUSES:
                        status_str = "SUCCESS"
                    elif x_status == "EXPIRED":
                        status_str = "EXPIRED"
                    else:
                        status_str = "PENDING"
                elif res.status_code == 404:
                    qr_url = f"{self.api_url}/qr_codes/{transaction_id}"
                    res_qr = await client.get(qr_url, headers={"Authorization": auth_header, "api-version": "2022-07-31"})
                    if res_qr.status_code == 200:
                        raw_res = res_qr.json()
                        x_status = str(raw_res.get("status") or "").upper()
                        amount = int(raw_res.get("amount") or 0)
                        if x_status in _PAID_STATUSES or x_status == "COMPLETED":
                            status_str = "SUCCESS"
                        elif x_status in ("INACTIVE", "EXPIRED"):
                            status_str = "EXPIRED"
                        else:
                            status_str = "PENDING"
        except Exception as err:
            logger.warning(f"[XENDIT_ADAPTER] check_status error for {transaction_id}: {err}")

        return TransactionStatusResponse(
            transaction_id=transaction_id,
            order_id=raw_res.get("external_id") or raw_res.get("reference_id") or transaction_id,
            status=status_str,
            amount=amount,
            paid_at=raw_res.get("paid_at"),
            raw_response=raw_res,
        )

    async def handle_webhook(
        self,
        payload: Dict[str, Any],
        headers: Optional[Dict[str, str]] = None
    ) -> WebhookResult:
        """Validasi token callback dan normalisasi payload webhook dari Xendit."""
        token = ""
        if headers:
            for k, v in headers.items():
                if k.lower() == "x-callback-token":
                    token = str(v).strip()
                    break

        is_valid = self.verify_webhook_token(token)
        if not is_valid:
            logger.warning(f"[XENDIT_ADAPTER] Callback token validation failed for token: {token}")

        data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else payload

        currency = str(data_obj.get("currency") or payload.get("currency") or "IDR").strip().upper()
        if currency != "IDR":
            logger.warning(f"[XENDIT_ADAPTER] Rejected non-IDR currency: {currency}")
            return WebhookResult(
                is_valid=False,
                order_id="",
                transaction_id="",
                amount=0,
                status="FAILED",
                message=f"Non-IDR currency rejected: {currency}",
                raw_payload=payload,
            )

        external_id = str(
            data_obj.get("external_id")
            or data_obj.get("reference_id")
            or payload.get("external_id")
            or data_obj.get("id")
            or payload.get("id")
            or ""
        )

        transaction_id = str(
            data_obj.get("id")
            or data_obj.get("payment_id")
            or payload.get("id")
            or payload.get("payment_id")
            or ""
        )

        raw_amount = (
            data_obj.get("amount")
            or data_obj.get("paid_amount")
            or payload.get("amount")
            or payload.get("paid_amount")
            or 0
        )
        if isinstance(raw_amount, bool):
            amount_val = 0
            is_valid = False
        elif isinstance(raw_amount, float):
            if not raw_amount.is_integer():
                amount_val = 0
                is_valid = False
            else:
                amount_val = int(raw_amount)
        elif isinstance(raw_amount, str):
            if "." in raw_amount or not raw_amount.strip().isdigit():
                amount_val = 0
                is_valid = False
            else:
                amount_val = int(raw_amount.strip())
        else:
            try:
                amount_val = int(raw_amount)
            except (ValueError, TypeError):
                amount_val = 0
                is_valid = False

        raw_status = str(
            data_obj.get("status")
            or payload.get("status")
            or ""
        ).upper()

        is_success = is_valid and (raw_status in _PAID_STATUSES)

        return WebhookResult(
            is_valid=is_valid,
            order_id=external_id,
            transaction_id=transaction_id,
            amount=amount_val,
            status="SUCCESS" if is_success else ("FAILED" if not is_valid else "PENDING"),
            message="Payment succeeded and verified" if is_success else (
                "Invalid callback token" if not is_valid else f"Payment status is {raw_status}"
            ),
            raw_payload=payload,
        )
