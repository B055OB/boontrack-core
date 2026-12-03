"""SaaS-only thin wrapper around Core's existing XenditAdapter.

This module reuses provider connectivity but isolates credentials and callback
verification from OnlineBoost/merchant payment profiles. It does not settle,
write ledger entries, activate entitlements, or fulfill products.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import logging
import os
from dataclasses import dataclass
from typing import Any, Mapping

from app.services.payment.base import TransactionRequest
from app.services.payment.gateway_xendit import XenditAdapter

logger = logging.getLogger("SAAS_BILLING_XENDIT")
DEFAULT_QRIS_EXPIRY_SECONDS = 900
APPROVED_SHARED_SANDBOX_BUSINESS_ID = "6a927de9995fb713cea5018a"


def _allows_shared_sandbox_verification_token(
    *,
    environment: str,
    business_id: str,
    secret_key: str,
    callback_token: str,
    env: Mapping[str, str],
) -> bool:
    """Allow shared Xendit Webhook Verification Token ONLY when all 6 strict invariants hold."""
    if environment != "sandbox":
        return False
    if business_id != APPROVED_SHARED_SANDBOX_BUSINESS_ID:
        return False
    if not str(env.get("SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN", "")).strip():
        return False
    if str(env.get("SAAS_BILLING_LIVE_ENABLED", "")).strip().lower() == "true":
        return False
    xendit_env = str(env.get("XENDIT_ENV", "sandbox")).strip().lower()
    if xendit_env and xendit_env != "sandbox":
        return False
    if secret_key.lower().startswith("xnd_production_"):
        return False
    onlineboost_secret = str(env.get("XENDIT_SECRET_KEY", "")).strip()
    if onlineboost_secret and hmac.compare_digest(secret_key, onlineboost_secret):
        return False
    live_token = str(env.get("XENDIT_LIVE_CALLBACK_TOKEN", "")).strip()
    if live_token and hmac.compare_digest(callback_token, live_token):
        return False
    return True


def redact_qr_string(qr_string: str | None) -> str:
    """Redact raw EMVCo qr_string for safe logging; never log plaintext QR payload."""
    clean = str(qr_string or "").strip()
    if not clean:
        return "[EMPTY]"
    digest = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:12]
    return f"[REDACTED_QR:sha256={digest}:len={len(clean)}]"


class SaaSXenditProfileError(RuntimeError):
    pass


@dataclass(frozen=True)
class SaaSXenditSandboxProfile:
    profile_id: str
    secret_key: str
    callback_token: str
    business_id: str
    api_url: str
    webhook_url: str
    environment: str = "sandbox"

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "SaaSXenditSandboxProfile":
        env = environ if environ is not None else os.environ
        environment = str(env.get("SAAS_XENDIT_ENV", "")).strip().lower()
        if environment != "sandbox":
            raise SaaSXenditProfileError("BILLING_XENDIT_SANDBOX_ONLY")
        if str(env.get("SAAS_BILLING_LIVE_ENABLED", "")).strip().lower() == "true":
            raise SaaSXenditProfileError("BILLING_XENDIT_SANDBOX_ONLY")
        if any(
            str(env.get(key, "")).strip().lower() in {"production", "prod", "live"}
            for key in ("APP_ENV", "ENV", "ENVIRONMENT", "BOONTRACK_ENV", "NODE_ENV", "RAILWAY_ENVIRONMENT")
        ):
            raise SaaSXenditProfileError("BILLING_XENDIT_PRODUCTION_CONTEXT_FORBIDDEN")

        profile_id = str(env.get("SAAS_XENDIT_SANDBOX_PROFILE_ID", "")).strip()
        secret_key = str(env.get("SAAS_XENDIT_SANDBOX_SECRET_KEY", "")).strip()
        callback_token = str(env.get("SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN", "")).strip()
        business_id = str(env.get("SAAS_XENDIT_SANDBOX_BUSINESS_ID", "")).strip()
        api_url = str(env.get("SAAS_XENDIT_SANDBOX_API_URL", "https://api.xendit.co")).strip().rstrip("/")
        webhook_url = str(env.get("SAAS_XENDIT_SANDBOX_WEBHOOK_URL", "")).strip()
        if not all((profile_id, secret_key, callback_token, business_id, webhook_url)):
            raise SaaSXenditProfileError("BILLING_PROVIDER_PROFILE_UNAVAILABLE")
        if len(secret_key) < 16 or len(callback_token) < 16:
            raise SaaSXenditProfileError("BILLING_PROVIDER_PROFILE_INVALID")
        if secret_key.lower().startswith("xnd_production_"):
            raise SaaSXenditProfileError("BILLING_XENDIT_LIVE_CREDENTIAL_FORBIDDEN")
        onlineboost_secret_key = str(env.get("XENDIT_SECRET_KEY", "")).strip()
        live_secret_keys = {
            str(env.get(k, "")).strip()
            for k in ("XENDIT_LIVE_SECRET_KEY", "XENDIT_PRODUCTION_SECRET_KEY")
            if str(env.get(k, "")).strip()
        }
        if (onlineboost_secret_key and secret_key == onlineboost_secret_key) or (secret_key in live_secret_keys):
            raise SaaSXenditProfileError("BILLING_ONLINEBOOST_CREDENTIAL_REUSE_FORBIDDEN")
        onlineboost_callback_token = str(env.get("XENDIT_CALLBACK_TOKEN", "")).strip()
        if onlineboost_callback_token and hmac.compare_digest(callback_token, onlineboost_callback_token):
            if not _allows_shared_sandbox_verification_token(
                environment=environment,
                business_id=business_id,
                secret_key=secret_key,
                callback_token=callback_token,
                env=env,
            ):
                raise SaaSXenditProfileError("BILLING_ONLINEBOOST_CALLBACK_REUSE_FORBIDDEN")
        live_callback_token = str(env.get("XENDIT_LIVE_CALLBACK_TOKEN", "")).strip()
        if live_callback_token and hmac.compare_digest(callback_token, live_callback_token):
            raise SaaSXenditProfileError("BILLING_ONLINEBOOST_CALLBACK_REUSE_FORBIDDEN")
        local_test = str(env.get("APP_ENV", "")).strip().lower() == "test"
        if not (api_url.startswith("https://") or (api_url.startswith("http://127.0.0.1") and local_test)):
            raise SaaSXenditProfileError("BILLING_PROVIDER_API_URL_INVALID")
        if not (webhook_url.startswith("https://") or (webhook_url.startswith("http://127.0.0.1") and local_test)):
            raise SaaSXenditProfileError("BILLING_PROVIDER_WEBHOOK_URL_INVALID")
        return cls(
            profile_id=profile_id,
            secret_key=secret_key,
            callback_token=callback_token,
            business_id=business_id,
            api_url=api_url,
            webhook_url=webhook_url,
        )


class SaaSXenditProvider:
    """Creates Xendit sandbox checkout using the existing Core adapter."""

    def __init__(
        self,
        profile: SaaSXenditSandboxProfile | None = None,
        adapter_factory: Any = XenditAdapter,
    ) -> None:
        self.profile = profile or SaaSXenditSandboxProfile.from_env()
        self.adapter = adapter_factory(
            secret_key=self.profile.secret_key,
            callback_token=self.profile.callback_token,
            env="sandbox",
        )
        # The Core adapter reads this from process environment by default. Override
        # the instance only with the explicitly selected SaaS sandbox profile URL.
        self.adapter.api_url = self.profile.api_url

    async def create_invoice(
        self,
        *,
        purchase_reference: str,
        amount_idr: int,
        description: str,
    ) -> dict[str, Any]:
        if not purchase_reference.strip() or isinstance(amount_idr, bool) or amount_idr <= 0:
            raise ValueError("BILLING_PROVIDER_REQUEST_INVALID")
        result = await self.adapter.create_transaction(
            TransactionRequest(
                order_id=purchase_reference,
                amount=amount_idr,
                customer_name="BoonTrack SaaS",
                customer_phone="",
                customer_email=None,
                description=description,
                payment_method="INVOICE",
                metadata={
                    "billing_domain": "BOONTRACK_SAAS",
                    "credential_profile_id": self.profile.profile_id,
                    "provider_business_id": self.profile.business_id,
                },
            )
        )
        raw = result.raw_response or {}
        provider_reference = str(raw.get("external_id") or "").strip()
        currency = str(raw.get("currency") or "IDR").strip().upper()
        if (result.amount != amount_idr or not result.transaction_id or not result.payment_url
                or provider_reference != purchase_reference or currency != "IDR"):
            raise SaaSXenditProfileError("BILLING_PROVIDER_RESPONSE_MISMATCH")
        return {
            "provider": "XENDIT",
            "environment": "sandbox",
            "profile_id": self.profile.profile_id,
            "provider_invoice_id": result.transaction_id,
            "checkout_url": result.payment_url,
            "amount_idr": result.amount,
            "status": result.status,
        }

    async def create_dynamic_qris(
        self,
        *,
        purchase_reference: str,
        amount_idr: int,
        description: str,
        expires_at: str | None = None,
    ) -> dict[str, Any]:
        if not purchase_reference.strip() or isinstance(amount_idr, bool) or amount_idr <= 0:
            raise ValueError("BILLING_PROVIDER_REQUEST_INVALID")
        resolved_expires_at = (
            str(expires_at).strip()
            if expires_at is not None and str(expires_at).strip()
            else (datetime.now(timezone.utc) + timedelta(seconds=DEFAULT_QRIS_EXPIRY_SECONDS)).isoformat()
        )
        result = await self.adapter.create_transaction(
            TransactionRequest(
                order_id=purchase_reference,
                amount=amount_idr,
                customer_name="BoonTrack SaaS",
                customer_phone="",
                customer_email=None,
                description=description,
                payment_method="DYNAMIC_QRIS",
                metadata={
                    "billing_domain": "BOONTRACK_SAAS",
                    "credential_profile_id": self.profile.profile_id,
                    "provider_business_id": self.profile.business_id,
                    "callback_url": self.profile.webhook_url,
                    "expires_at": resolved_expires_at,
                },
            )
        )
        raw = result.raw_response or {}
        provider_reference = str(raw.get("external_id") or raw.get("reference_id") or "").strip()
        currency = str(raw.get("currency") or "IDR").strip().upper()
        if (
            result.amount != amount_idr
            or not result.transaction_id
            or not result.qr_string
            or provider_reference != purchase_reference
            or currency != "IDR"
        ):
            raise SaaSXenditProfileError("BILLING_PROVIDER_RESPONSE_MISMATCH")
        provider_expires_at = str(raw.get("expires_at") or raw.get("expired_at") or resolved_expires_at).strip()
        logger.info(
            "[SAAS_XENDIT] Dynamic QRIS issued purchase=%s amount=%s qr=%s expires_at=%s",
            purchase_reference,
            result.amount,
            redact_qr_string(result.qr_string),
            provider_expires_at,
        )
        # qr_string is display-only and must never be treated as settlement proof.
        return {
            "provider": "XENDIT",
            "environment": "sandbox",
            "profile_id": self.profile.profile_id,
            "provider_qr_id": result.transaction_id,
            "qr_string": result.qr_string,
            "expires_at": provider_expires_at,
            "amount_idr": result.amount,
            "status": result.status,
        }
    def verify_callback_token(self, supplied_token: str) -> bool:
        token = str(supplied_token or "").strip()
        return bool(token) and hmac.compare_digest(token, self.profile.callback_token)
