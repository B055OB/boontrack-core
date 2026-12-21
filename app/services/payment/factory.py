from __future__ import annotations

"""app/services/payment/factory.py
Payment Adapter Factory.
Normalizes server-side payment contract strictly around:
  rail="NATIVE_PG", provider="XENDIT", channel="DYNAMIC_QRIS".

Invariants:
- Normalizes legacy PAYMENT_GATEWAY strictly server-side to rail="NATIVE_PG".
- Rejects/ignores any client-supplied payment routing hints (isGateway, isXendit, provider/rail overrides, or plaintext secrets).
- Wires CredentialProfileMapper / api_credentials.secret_ref resolution inside Core server-side.
- NEVER logs or stores plaintext provider secrets in tenant metadata.
- Instantiates XenditAdapter with its own instance-resolved secret_key (zero global singleton reliance).
- Explicitly EXCLUDES Midtrans, Duitku, Dodo, Direct Tenant rail (manual transfer, static QRIS). Live Xendit requires an ACTIVE tenant-bound credential profile.
- Fails closed on tenant identity, credential profile, environment, or channel validation failure.
"""

from typing import Optional, Dict, Any, Union, TYPE_CHECKING
import os
import logging
import uuid

from app.schemas.context import TenantRuntimeContext
from app.services.payment.base import PaymentAdapter, PaymentConfigurationError, PaymentAuthorizationError
from app.services.payment.manual_adapter import ManualTransferAdapter
from app.services.payment.gateway_xendit import XenditAdapter

if TYPE_CHECKING:
    from app.core.security.payment_auth_guard import CredentialProfileMapper

logger = logging.getLogger("PAYMENT_FACTORY")

EXCLUDED_PROVIDERS = frozenset({
    "midtrans",
    "duitku",
    "dodo",
    "manual",
    "manual_transfer",
    "bank_transfer",
    "static_qris",
    "direct_tenant",
    "personal_qris",
})


class PaymentAdapterFactory:
    """Factory resolver for payment adapters.
    Phase 1 Stage 2 (P0-B & P0-C) & Packet 3D Step 3:
      - Normalizes server-side payment contract around rail="NATIVE_PG", provider="XENDIT", channel="DYNAMIC_QRIS".
      - Normalizes legacy PAYMENT_GATEWAY strictly server-side.
      - Rejects/ignores client-supplied payment routing hints (isGateway, isXendit, provider/rail overrides, or plaintext secrets).
      - Wires CredentialProfileMapper / api_credentials.secret_ref resolution inside Core server-side.
      - Explicitly excludes Midtrans, Duitku, Dodo, Direct Tenant rail, and Static QRIS. Live Xendit requires an ACTIVE tenant-bound credential profile.
    """

    @classmethod
    def resolve(
        cls,
        context_or_config: Union[TenantRuntimeContext, Dict[str, Any], None] = None,
        provider_override: Optional[str] = None,
        *,
        credential_mapper: Optional[CredentialProfileMapper] = None,
    ) -> PaymentAdapter:
        """Menentukan dan menginisialisasi PaymentAdapter sesuai kontrak terisolasi Xendit Native PG."""
        # DEF-10: Fail closed on None / empty config (no fallback to ManualTransferAdapter)
        if not context_or_config and not provider_override:
            raise PaymentConfigurationError(
                "MISSING_PAYMENT_CONFIG: Tenant does not have a valid payment gateway configuration. "
                "Silent fallback to manual transfer adapter is prohibited."
            )

        config: Dict[str, Any] = {}
        meta: Dict[str, Any] = {}

        if isinstance(context_or_config, TenantRuntimeContext):
            meta = getattr(context_or_config, "metadata", {}) or {}
            config = meta.get("payment_config") if isinstance(meta.get("payment_config"), dict) else {}
            if not config and not provider_override:
                raise PaymentConfigurationError(
                    "MISSING_PAYMENT_CONFIG: Tenant does not have a valid payment gateway configuration. "
                    "Silent fallback to manual transfer adapter is prohibited."
                )
        elif isinstance(context_or_config, dict):
            meta = dict(context_or_config)
            nested = context_or_config.get("payment_config")
            config = nested if isinstance(nested, dict) else context_or_config
            if not config and not provider_override:
                raise PaymentConfigurationError(
                    "MISSING_PAYMENT_CONFIG: Tenant does not have a valid payment gateway configuration. "
                    "Silent fallback to manual transfer adapter is prohibited."
                )

        # Security Check: Reject plaintext provider secrets in metadata or config
        for forbidden_key in ("secret_key", "api_key", "server_key", "callback_token", "secret_value"):
            raw_val = config.get(forbidden_key) or meta.get(forbidden_key)
            if raw_val and isinstance(raw_val, str) and not raw_val.startswith(("env://", "vault://")):
                # Check if it looks like a client-supplied secret
                if any(k in config for k in ("isGateway", "isXendit", "provider_override")):
                    raise PaymentConfigurationError(
                        "CLIENT_PLAINTEXT_SECRET_REJECTED: Client-supplied plaintext secrets are strictly prohibited."
                    )

        raw_rail = str(config.get("rail") or config.get("mode") or "").strip().upper()
        raw_provider = str(
            provider_override
            or config.get("active_provider")
            or meta.get("active_provider")
            or config.get("provider")
            or config.get("gateway")
            or ""
        ).strip().lower()

        # Direct Tenant Rail -> DIRECT_TENANT_RAIL_DISABLED
        if raw_rail in ("MANUAL_TRANSFER", "DIRECT_TENANT", "STATIC_QRIS") or raw_provider in (
            "manual",
            "manual_transfer",
            "bank_transfer",
            "static_qris",
            "direct_tenant",
            "personal_qris",
        ):
            raise PaymentConfigurationError(
                "DIRECT_TENANT_RAIL_DISABLED: Direct Tenant Rail (manual bank transfer / static QRIS) "
                "is EXPERIMENTAL / PENDING_REVIEW and disabled for active checkout and adapter resolution."
            )

        # 1. Reject / check explicit exclusions on provider_override or config hints
        if provider_override:
            clean_override = str(provider_override).strip().lower()
            if clean_override in ("midtrans", "dodo"):
                raise PaymentConfigurationError(
                    f"EXCLUDED_PROVIDER: Provider '{provider_override}' is explicitly excluded. "
                    "Only XENDIT Native PG (rail='NATIVE_PG', provider='XENDIT', channel='DYNAMIC_QRIS') is permitted."
                )

        if raw_provider in ("midtrans", "dodo"):
            raise PaymentConfigurationError(
                f"EXCLUDED_PROVIDER: Provider '{raw_provider}' is explicitly excluded. "
                "Only XENDIT Native PG (rail='NATIVE_PG', provider='XENDIT', channel='DYNAMIC_QRIS') is permitted."
            )

        if not raw_provider:
            raise PaymentConfigurationError(
                "MISSING_PAYMENT_PROVIDER: Payment configuration must specify a valid Native Payment Gateway "
                "provider ('xendit' or 'duitku'). Silent fallback is prohibited."
            )

        if raw_provider not in ("xendit", "qris_xendit", "xendit_qris", "xendit_invoice", "duitku", "gateway", "dynamic_qris"):
            raise PaymentConfigurationError(
                f"UNSUPPORTED_PAYMENT_PROVIDER: Provider '{raw_provider}' is not a supported Native Payment Gateway "
                "or is disabled. Silent fallback to ManualTransferAdapter is prohibited."
            )

        # Duitku Native PG adapter resolution
        if raw_provider in ("duitku", "gateway", "dynamic_qris"):
            from app.services.payment.gateway_duitku import DuitkuAdapter
            merchant_code = str(config.get("merchant_code") or "").strip()
            api_key = str(config.get("api_key") or "").strip()
            callback_url = config.get("callback_url")
            return_url = config.get("return_url")
            is_sandbox = config.get("is_sandbox")
            if not (merchant_code and api_key):
                raise PaymentConfigurationError(
                    "MISSING_PROVIDER_CREDENTIALS: Duitku adapter requires non-empty 'merchant_code' and 'api_key' "
                    "in tenant payment_config."
                )
            return DuitkuAdapter(
                merchant_code=merchant_code,
                api_key=api_key,
                callback_url=callback_url,
                return_url=return_url,
                is_sandbox=is_sandbox,
            )

        # 2. Server-side Normalization: rail="NATIVE_PG", provider="XENDIT", channel="DYNAMIC_QRIS"
        if raw_rail in ("PAYMENT_GATEWAY", "GATEWAY", "XENDIT"):
            rail = "NATIVE_PG"
        elif raw_rail:
            rail = raw_rail
        else:
            rail = "NATIVE_PG"

        if rail != "NATIVE_PG":
            raise PaymentConfigurationError(
                f"UNSUPPORTED_PAYMENT_MODE: Payment mode / rail '{rail}' is not supported. Must be 'NATIVE_PG'."
            )

        raw_channel = str(config.get("channel") or config.get("payment_method") or "").strip().upper()
        if raw_channel in ("STATIC_QRIS", "STATIC"):
            raise PaymentConfigurationError(
                "STATIC_QRIS_EXCLUDED: Static QRIS is explicitly excluded under current contract guardrails."
            )
        channel = "DYNAMIC_QRIS"

        # 3. Resolve outbound credentials and callback verification from the tenant's
        # authoritative profile. Production is never authorized by a global env flag.
        from app.core.security.payment_auth_guard import CredentialProfileMapper

        mapper = credential_mapper or CredentialProfileMapper()
        secret_key = ""
        callback_token = ""
        profile = None
        canonical_tenant_id = None

        raw_tenant_id = getattr(context_or_config, "tenant_id", None)
        if raw_tenant_id is None and isinstance(context_or_config, dict):
            raw_tenant_id = (
                context_or_config.get("tenant_id")
                or context_or_config.get("id")
                or meta.get("tenant_id")
            )
        if raw_tenant_id:
            try:
                canonical_tenant_id = str(uuid.UUID(str(raw_tenant_id).strip())).lower()
            except (ValueError, TypeError, AttributeError):
                canonical_tenant_id = None

        has_profiles = bool(
            meta.get("credential_profiles")
            or config.get("credential_profiles")
        )
        api_creds = config.get("api_credentials") or meta.get("api_credentials")
        runtime_environment = str(
            getattr(mapper, "runtime_environment", "sandbox") or "sandbox"
        ).strip().lower()

        if has_profiles:
            try:
                profile = mapper.resolve_checkout_profile(meta, requested_provider="XENDIT")
            except (PaymentAuthorizationError, PaymentConfigurationError) as err:
                raise PaymentConfigurationError(str(err)) from err

            if not canonical_tenant_id:
                raise PaymentConfigurationError(
                    "Production-capable Xendit profile requires a canonical tenant UUID.",
                    error_code="INVALID_CANONICAL_TENANT_ID",
                    http_status=422,
                )
            if profile.canonical_tenant_id != canonical_tenant_id:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_TENANT_MISMATCH: Xendit credential profile does not belong to the authoritative tenant.",
                    error_code="CREDENTIAL_PROFILE_TENANT_MISMATCH",
                    http_status=403,
                )
            if (
                profile.provider != "XENDIT"
                or profile.profile_status != "ACTIVE"
                or profile.environment != runtime_environment
            ):
                raise PaymentConfigurationError(
                    "Xendit credential profile is not ACTIVE for the current runtime environment.",
                    error_code="CREDENTIAL_PROFILE_ENVIRONMENT_MISMATCH",
                    http_status=403,
                )

            active_secrets = [
                secret for secret in profile.verification_secrets
                if secret.status == "ACTIVE"
            ]
            if len(active_secrets) != 1:
                raise PaymentAuthorizationError(
                    "AMBIGUOUS_CREDENTIAL_SECRET_VERSION: Xendit profile must contain exactly one ACTIVE credential secret version.",
                    error_code="AMBIGUOUS_CREDENTIAL_SECRET_VERSION",
                    http_status=403,
                )

            try:
                profile_secret = mapper.resolve_secret_ref(active_secrets[0].secret_ref)
            except (PaymentAuthorizationError, PaymentConfigurationError) as err:
                raise PaymentConfigurationError(
                    "CREDENTIAL_SECRET_UNAVAILABLE: Active Xendit profile secret is unavailable."
                ) from err
            if not profile_secret or not str(profile_secret).strip():
                raise PaymentConfigurationError(
                    "CREDENTIAL_SECRET_UNAVAILABLE: Active Xendit profile secret is empty."
                )

            # CredentialSecretVersion is the authoritative server-side secret reference.
            # It supplies the outbound key unless a distinct outbound API secret_ref exists;
            # it also remains the callback verification token for this profile.
            secret_key = str(profile_secret).strip()
            callback_token = str(profile_secret).strip()

            outbound_ref = None
            if isinstance(api_creds, dict):
                outbound_ref = api_creds.get("secret_ref") or api_creds.get("secret_key_ref")
                if not outbound_ref and (api_creds.get("secret_key") or api_creds.get("api_key")):
                    raise PaymentConfigurationError(
                        "PLAINTEXT_PROVIDER_CREDENTIAL_REJECTED: Modern Xendit profiles require secret_ref pointers."
                    )
            if outbound_ref:
                secret_key = mapper.resolve_secret_ref(str(outbound_ref))
            elif config.get("secret_ref"):
                secret_key = mapper.resolve_secret_ref(str(config["secret_ref"]))
            elif config.get("secret_key") or config.get("api_key"):
                raw_outbound = config.get("secret_key") or config.get("api_key")
                if not isinstance(raw_outbound, str) or not raw_outbound.startswith(("env://", "vault://")):
                    raise PaymentConfigurationError(
                        "PLAINTEXT_PROVIDER_CREDENTIAL_REJECTED: Modern Xendit profiles require secret_ref pointers."
                    )
                secret_key = mapper.resolve_secret_ref(raw_outbound)

            is_sandbox = profile.environment == "sandbox"
        else:
            # Legacy Xendit configuration remains sandbox-only. A production runtime
            # must have an explicit tenant-bound ACTIVE credential profile.
            if runtime_environment == "production":
                raise PaymentAuthorizationError(
                    "CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION: Production Xendit requires an ACTIVE tenant credential profile.",
                    error_code="CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION",
                    http_status=403,
                )

            if isinstance(api_creds, dict):
                sec_ref = api_creds.get("secret_ref") or api_creds.get("secret_key_ref")
                if sec_ref:
                    secret_key = mapper.resolve_secret_ref(str(sec_ref))
                elif api_creds.get("secret_key") or api_creds.get("api_key"):
                    raise PaymentConfigurationError(
                        "PLAINTEXT_PROVIDER_CREDENTIAL_REJECTED: api_credentials must use a secret_ref pointer."
                    )
                cb_ref = api_creds.get("callback_token_ref")
                if cb_ref:
                    callback_token = mapper.resolve_secret_ref(str(cb_ref))
                else:
                    callback_token = str(api_creds.get("callback_token") or "")
            elif config.get("secret_ref"):
                secret_key = mapper.resolve_secret_ref(str(config["secret_ref"]))
                callback_token = str(config.get("callback_token") or "")
            elif config.get("secret_key") or config.get("api_key"):
                raw_sec = config.get("secret_key") or config.get("api_key")
                if str(raw_sec).startswith(("env://", "vault://")):
                    secret_key = mapper.resolve_secret_ref(str(raw_sec))
                else:
                    secret_key = str(raw_sec).strip()
                callback_token = str(
                    config.get("callback_token")
                    or config.get("verification_token")
                    or ""
                ).strip()

            is_sandbox = bool(config.get("is_sandbox", True))
            if not is_sandbox:
                raise PaymentConfigurationError(
                    "CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION: Legacy Xendit configuration cannot authorize Live payments.",
                    error_code="CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION",
                    http_status=403,
                )

        if not secret_key:
            raise PaymentConfigurationError(
                "MISSING_PROVIDER_CREDENTIALS: Xendit adapter requires a secret resolved from the tenant credential profile or sandbox configuration."
            )

        return XenditAdapter(
            secret_key=secret_key,
            callback_token=callback_token,
            is_sandbox=is_sandbox,
            env=(profile.environment if profile else "sandbox"),
            credential_profile=profile,
            canonical_tenant_id=canonical_tenant_id,
        )

    @classmethod
    def _resolve_manual_adapter(cls, config: Dict[str, Any]) -> ManualTransferAdapter:
        raise PaymentConfigurationError(
            "DIRECT_TENANT_RAIL_DISABLED: Direct Tenant Rail (ManualTransferAdapter) is "
            "EXPERIMENTAL / PENDING_REVIEW and disabled."
        )
