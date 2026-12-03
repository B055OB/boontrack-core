"""Trusted Ingress Edge Verifier for SaaS Xendit webhooks (Code Patch #2).

Architecture:
- Validates inbound Xendit Layer 1 `x-callback-token` in constant time against
  `SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN` (`SaaSXenditSandboxProfile.from_env()`).
- Rejects or strips any externally supplied Layer 2 headers (`x-webhook-key-id`,
  `x-webhook-timestamp`, `x-webhook-signature`) so external callers can never
  spoof or inject Layer 2 envelopes.
- Signs the exact untouched `raw_body` bytes using the trusted Ed25519 private key
  (`v1.{timestamp}.{key_id}.{raw_body}`) matching `SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON`.
- Forwards internally over ASGI or loopback HTTP to Core's
  `POST /api/v1/saas-billing/webhooks/xendit`, which keeps `verify_two_layer_saas_webhook()`
  mandatory with zero bypass or weakening.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
import time
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx

from app.services.saas_billing_webhook_security import (
    ENV_WEBHOOK_ED25519_PUBLIC_KEYRING,
    Ed25519WebhookPublicKeyring,
    SaaSWebhookSecurityError,
    build_403_diagnostic_bundle,
    build_ed25519_webhook_signing_message,
)
from app.services.saas_billing_xendit import (
    SaaSXenditProfileError,
    SaaSXenditProvider,
    SaaSXenditSandboxProfile,
)

logger = logging.getLogger("SAAS_BILLING_EDGE_VERIFIER")

ENV_WEBHOOK_ED25519_PRIVATE_KEY_PEM = "SAAS_WEBHOOK_ED25519_PRIVATE_KEY_PEM"
ENV_WEBHOOK_ED25519_PRIVATE_KEY_HEX = "SAAS_WEBHOOK_ED25519_PRIVATE_KEY_HEX"
ENV_WEBHOOK_ED25519_TEST_PRIVATE_KEY_HEX = "SAAS_WEBHOOK_ED25519_TEST_PRIVATE_KEY_HEX"
ENV_WEBHOOK_ED25519_KEY_ID = "SAAS_WEBHOOK_ED25519_KEY_ID"
ENV_SAAS_EDGE_CORE_WEBHOOK_URL = "SAAS_EDGE_CORE_WEBHOOK_URL"

DEFAULT_CORE_INTERNAL_WEBHOOK_URL = "http://127.0.0.1:8000/api/v1/saas-billing/webhooks/xendit"

LAYER2_WEBHOOK_HEADER_NAMES = frozenset(
    {
        "x-webhook-key-id",
        "x-webhook-timestamp",
        "x-webhook-signature",
    }
)


class SaaSWebhookEdgeError(PermissionError):
    def __init__(
        self,
        code: str,
        *,
        http_status: int = 403,
        failed_layer: str = "EDGE_VERIFIER",
        diagnostic_bundle: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.http_status = http_status
        self.failed_layer = failed_layer
        self.diagnostic_bundle = diagnostic_bundle
        super().__init__(code)


def _is_production_context(env: Mapping[str, str]) -> bool:
    return any(
        str(env.get(key, "")).strip().lower() in {"production", "prod", "live"}
        for key in (
            "APP_ENV",
            "ENV",
            "ENVIRONMENT",
            "BOONTRACK_ENV",
            "NODE_ENV",
            "RAILWAY_ENVIRONMENT",
        )
    )


def _load_ed25519_private_key(env: Mapping[str, str]) -> Ed25519PrivateKey:
    pem_raw = str(env.get(ENV_WEBHOOK_ED25519_PRIVATE_KEY_PEM, "")).strip()
    if pem_raw:
        pem_normalized = pem_raw.replace("\\n", "\n").encode("utf-8")
        try:
            loaded = serialization.load_pem_private_key(pem_normalized, password=None)
        except Exception as exc:
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_SIGNER_KEY_INVALID",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            ) from exc
        if not isinstance(loaded, Ed25519PrivateKey):
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_SIGNER_KEY_INVALID",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            )
        return loaded

    hex_raw = str(
        env.get(ENV_WEBHOOK_ED25519_PRIVATE_KEY_HEX)
        or env.get(ENV_WEBHOOK_ED25519_TEST_PRIVATE_KEY_HEX)
        or ""
    ).strip()
    if hex_raw:
        try:
            key_bytes = bytes.fromhex(hex_raw)
            if len(key_bytes) != 32:
                raise ValueError("Ed25519 private key hex must be 32 bytes")
            return Ed25519PrivateKey.from_private_bytes(key_bytes)
        except Exception as exc:
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_SIGNER_KEY_INVALID",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            ) from exc

    raise SaaSWebhookEdgeError(
        "BILLING_EDGE_SIGNER_UNAVAILABLE",
        http_status=503,
        failed_layer="EDGE_LAYER_2_SIGNER",
    )


def strip_layer2_webhook_headers(headers: Mapping[str, Any] | None) -> dict[str, str]:
    """Return lowercase header dict with all external Layer 2 headers removed."""
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in (headers or {}).items():
        if raw_k is None:
            continue
        key = str(raw_k).strip().lower()
        if not key or key in LAYER2_WEBHOOK_HEADER_NAMES:
            continue
        cleaned[key] = str(raw_v if raw_v is not None else "").strip()
    return cleaned


@dataclass(frozen=True)
class Ed25519WebhookEdgeSigner:
    key_id: str
    private_key: Ed25519PrivateKey

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Ed25519WebhookEdgeSigner":
        env = environ if environ is not None else os.environ
        if _is_production_context(env):
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_PRODUCTION_CONTEXT_FORBIDDEN",
                http_status=403,
                failed_layer="EDGE_LAYER_2_SIGNER",
            )
        raw_keyring = str(env.get(ENV_WEBHOOK_ED25519_PUBLIC_KEYRING, "")).strip()
        if not raw_keyring:
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_PUBLIC_KEYRING_UNAVAILABLE",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            )
        try:
            parsed_keyring = json.loads(raw_keyring)
            public_keyring = Ed25519WebhookPublicKeyring.from_json(raw_keyring)
        except SaaSWebhookSecurityError as exc:
            raise SaaSWebhookEdgeError(
                exc.code,
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            ) from exc
        except (TypeError, ValueError) as exc:
            raise SaaSWebhookEdgeError(
                "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            ) from exc

        private_key = _load_ed25519_private_key(env)
        derived_pub_bytes = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )

        configured_key_id = str(env.get(ENV_WEBHOOK_ED25519_KEY_ID, "")).strip()
        if configured_key_id:
            try:
                entry = public_keyring.get_key(configured_key_id)
            except SaaSWebhookSecurityError as exc:
                raise SaaSWebhookEdgeError(
                    "BILLING_EDGE_SIGNER_KEY_MISMATCH",
                    http_status=503,
                    failed_layer="EDGE_LAYER_2_SIGNER",
                ) from exc
            if entry.status != "ACTIVE" or entry.public_key_bytes != derived_pub_bytes:
                raise SaaSWebhookEdgeError(
                    "BILLING_EDGE_SIGNER_KEY_MISMATCH",
                    http_status=503,
                    failed_layer="EDGE_LAYER_2_SIGNER",
                )
            return cls(key_id=entry.key_id, private_key=private_key)

        matching_active_ids: list[str] = []
        if isinstance(parsed_keyring, Mapping):
            for candidate_id in parsed_keyring:
                clean_id = str(candidate_id or "").strip()
                if not clean_id:
                    continue
                try:
                    entry = public_keyring.get_key(clean_id)
                except SaaSWebhookSecurityError:
                    continue
                if entry.status == "ACTIVE" and entry.public_key_bytes == derived_pub_bytes:
                    matching_active_ids.append(entry.key_id)

        if len(matching_active_ids) != 1:
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_SIGNER_KEY_MISMATCH",
                http_status=503,
                failed_layer="EDGE_LAYER_2_SIGNER",
            )
        return cls(key_id=matching_active_ids[0], private_key=private_key)

    def sign_raw_body(self, raw_body: bytes, *, timestamp: int | str | None = None) -> dict[str, str]:
        if not isinstance(raw_body, (bytes, bytearray)) or not raw_body:
            raise SaaSWebhookEdgeError(
                "BILLING_WEBHOOK_PAYLOAD_INVALID",
                http_status=422,
                failed_layer="EDGE_LAYER_2_SIGNER",
            )
        ts_str = str(int(time.time()) if timestamp is None else timestamp).strip()
        message = build_ed25519_webhook_signing_message(
            raw_body=bytes(raw_body),
            key_id=self.key_id,
            timestamp=ts_str,
        )
        sig_hex = self.private_key.sign(message).hex()
        return {
            "x-webhook-key-id": self.key_id,
            "x-webhook-timestamp": ts_str,
            "x-webhook-signature": sig_hex,
        }


def _validate_core_webhook_url(raw_url: str, *, allow_insecure_local: bool = True) -> str:
    clean = str(raw_url or "").strip()
    parsed = urlparse(clean)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme == "https" and bool(host):
        return clean
    if allow_insecure_local and parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return clean
    raise SaaSWebhookEdgeError(
        "BILLING_EDGE_TARGET_URL_INVALID",
        http_status=503,
        failed_layer="EDGE_FORWARDING",
    )


class SaaSWebhookEdgeVerifier:
    """Trusted Ingress Edge Gateway: validates L1 token, blocks spoofed L2 headers, signs raw_body."""

    def __init__(
        self,
        *,
        provider: SaaSXenditProvider | None = None,
        signer: Ed25519WebhookEdgeSigner | None = None,
        core_webhook_url: str | None = None,
        core_asgi_app: Any | None = None,
        reject_external_l2_headers: bool = True,
        environ: Mapping[str, str] | None = None,
        now_fn: Callable[[], int] | None = None,
    ) -> None:
        self._env = environ if environ is not None else os.environ
        if provider is not None:
            self._provider = provider
        else:
            profile = SaaSXenditSandboxProfile.from_env(self._env)
            self._provider = SaaSXenditProvider(profile=profile)
        self._signer = signer or Ed25519WebhookEdgeSigner.from_env(self._env)
        self._core_asgi_app = core_asgi_app
        resolved_url = core_webhook_url or str(
            self._env.get(ENV_SAAS_EDGE_CORE_WEBHOOK_URL, DEFAULT_CORE_INTERNAL_WEBHOOK_URL)
        ).strip()
        self._core_webhook_url = (
            "/api/v1/saas-billing/webhooks/xendit"
            if core_asgi_app is not None and not core_webhook_url
            else _validate_core_webhook_url(resolved_url)
        )
        self._reject_external_l2_headers = reject_external_l2_headers
        self._now_fn = now_fn or (lambda: int(time.time()))

    def verify_and_sign_forward_request(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, Any],
    ) -> tuple[bytes, dict[str, str]]:
        """Validate L1 x-callback-token, block/strip spoofed L2 headers, and sign exact raw_body."""
        norm_headers = {
            str(k).strip().lower(): str(v if v is not None else "").strip()
            for k, v in (headers or {}).items()
            if k is not None
        }
        supplied_token = norm_headers.get("x-callback-token", "")
        if not supplied_token:
            bundle = build_403_diagnostic_bundle(
                raw_body=raw_body,
                headers=headers,
                failed_layer="EDGE_LAYER_1_PROVIDER_AUTH",
                error_code="BILLING_EDGE_CALLBACK_TOKEN_REQUIRED",
                environ=self._env,
            )
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_CALLBACK_TOKEN_REQUIRED",
                http_status=401,
                failed_layer="EDGE_LAYER_1_PROVIDER_AUTH",
                diagnostic_bundle=bundle,
            )
        if not self._provider.verify_callback_token(supplied_token):
            bundle = build_403_diagnostic_bundle(
                raw_body=raw_body,
                headers=headers,
                failed_layer="EDGE_LAYER_1_PROVIDER_AUTH",
                error_code="BILLING_EDGE_CALLBACK_TOKEN_INVALID",
                environ=self._env,
            )
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_CALLBACK_TOKEN_INVALID",
                http_status=403,
                failed_layer="EDGE_LAYER_1_PROVIDER_AUTH",
                diagnostic_bundle=bundle,
            )

        external_l2_present = [h for h in LAYER2_WEBHOOK_HEADER_NAMES if norm_headers.get(h)]
        if self._reject_external_l2_headers and external_l2_present:
            bundle = build_403_diagnostic_bundle(
                raw_body=raw_body,
                headers=headers,
                failed_layer="EDGE_SPOOFED_L2_HEADERS",
                error_code="BILLING_EDGE_SPOOFED_L2_HEADERS_FORBIDDEN",
                environ=self._env,
            )
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_SPOOFED_L2_HEADERS_FORBIDDEN",
                http_status=403,
                failed_layer="EDGE_SPOOFED_L2_HEADERS",
                diagnostic_bundle=bundle,
            )

        body_bytes = bytes(raw_body) if isinstance(raw_body, (bytes, bytearray)) else b""
        if not body_bytes:
            raise SaaSWebhookEdgeError(
                "BILLING_WEBHOOK_PAYLOAD_INVALID",
                http_status=422,
                failed_layer="EDGE_PAYLOAD_VALIDATION",
            )

        sanitized = strip_layer2_webhook_headers(norm_headers)
        l2_headers = self._signer.sign_raw_body(body_bytes, timestamp=self._now_fn())

        forward_headers: dict[str, str] = {
            "content-type": sanitized.get("content-type") or "application/json",
            "x-callback-token": self._provider.profile.callback_token,
            **l2_headers,
        }
        if sanitized.get("x-request-id"):
            forward_headers["x-request-id"] = sanitized["x-request-id"]
        return body_bytes, forward_headers

    async def forward_verified_webhook(
        self,
        *,
        raw_body: bytes,
        headers: Mapping[str, Any],
        timeout_seconds: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        body_bytes, forward_headers = self.verify_and_sign_forward_request(
            raw_body=raw_body,
            headers=headers,
        )
        try:
            if self._core_asgi_app is not None:
                transport = httpx.ASGITransport(app=self._core_asgi_app)
                async with httpx.AsyncClient(
                    transport=transport,
                    base_url="http://127.0.0.1",
                    timeout=timeout_seconds,
                ) as client:
                    resp = await client.post(
                        self._core_webhook_url,
                        content=body_bytes,
                        headers=forward_headers,
                    )
            else:
                async with httpx.AsyncClient(timeout=timeout_seconds) as client:
                    resp = await client.post(
                        self._core_webhook_url,
                        content=body_bytes,
                        headers=forward_headers,
                    )
        except Exception as exc:
            logger.warning("SAAS_EDGE_UPSTREAM_FORWARD_FAILED: %s", type(exc).__name__)
            raise SaaSWebhookEdgeError(
                "BILLING_EDGE_UPSTREAM_UNAVAILABLE",
                http_status=502,
                failed_layer="EDGE_FORWARDING",
            ) from exc

        try:
            parsed_body = resp.json()
            if not isinstance(parsed_body, dict):
                parsed_body = {"detail": parsed_body}
        except Exception:
            parsed_body = {
                "error": {
                    "code": "BILLING_EDGE_UPSTREAM_INVALID_RESPONSE",
                    "message": "BILLING_EDGE_UPSTREAM_INVALID_RESPONSE",
                    "retryable": resp.status_code >= 500,
                }
            }
        return resp.status_code, parsed_body


def _edge_error(code: str, status_code: int, *, retryable: bool = False) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "code": code,
                "message": code,
                "request_id": None,
                "retryable": retryable,
            }
        },
    )


def create_saas_webhook_edge_app(
    *,
    verifier_factory: Callable[[], SaaSWebhookEdgeVerifier] | None = None,
    core_asgi_app: Any | None = None,
    core_webhook_url: str | None = None,
    reject_external_l2_headers: bool = True,
) -> FastAPI:
    """Create a standalone FastAPI ASGI Edge Verifier gateway app."""
    edge = FastAPI(title="BoonTrack SaaS Webhook Edge Verifier", docs_url=None, redoc_url=None)

    def _build_verifier() -> SaaSWebhookEdgeVerifier:
        if verifier_factory is not None:
            return verifier_factory()
        return SaaSWebhookEdgeVerifier(
            core_asgi_app=core_asgi_app,
            core_webhook_url=core_webhook_url,
            reject_external_l2_headers=reject_external_l2_headers,
        )

    @edge.get("/health")
    async def edge_health() -> JSONResponse:
        try:
            verifier = _build_verifier()
            return JSONResponse(
                content={
                    "status": "ok",
                    "service": "saas-webhook-edge-verifier",
                    "environment": verifier._provider.profile.environment,
                    "profile_id": verifier._provider.profile.profile_id,
                    "l2_key_id": verifier._signer.key_id,
                    "reject_external_l2_headers": verifier._reject_external_l2_headers,
                }
            )
        except (SaaSWebhookEdgeError, SaaSXenditProfileError) as exc:
            code = getattr(exc, "code", str(exc) or "BILLING_EDGE_UNAVAILABLE")
            return _edge_error(code, 503, retryable=True)

    async def _handle_edge_webhook(request: Request) -> JSONResponse:
        raw_body = await request.body()
        try:
            verifier = _build_verifier()
        except SaaSXenditProfileError:
            return _edge_error("BILLING_PROVIDER_PROFILE_UNAVAILABLE", 503, retryable=True)
        except SaaSWebhookEdgeError as exc:
            return _edge_error(exc.code, exc.http_status, retryable=exc.http_status >= 500)

        try:
            status_code, content = await verifier.forward_verified_webhook(
                raw_body=raw_body,
                headers=request.headers,
            )
            return JSONResponse(status_code=status_code, content=content)
        except SaaSWebhookEdgeError as exc:
            return _edge_error(exc.code, exc.http_status, retryable=exc.http_status >= 500)

    edge.add_api_route(
        "/api/v1/saas-billing/edge/webhooks/xendit",
        _handle_edge_webhook,
        methods=["POST"],
    )
    edge.add_api_route(
        "/webhooks/xendit",
        _handle_edge_webhook,
        methods=["POST"],
    )
    return edge


def get_default_edge_app() -> FastAPI:
    from app.main import app as core_app

    return create_saas_webhook_edge_app(core_asgi_app=core_app)
