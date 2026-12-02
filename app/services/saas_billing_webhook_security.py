"""Two-Layer SaaS Webhook Security Verification & Redacted 403 Diagnostics (D-10 & D-11).

Architecture:
- Layer 1: Dedicated SaaS provider webhook authentication (x-callback-token constant-time).
- Layer 2: Ed25519 cryptographic signature verification over raw body bytes + key_id
  key rotation (ACTIVE / VERIFY_ONLY / REVOKED) + max 5-minute (300s) replay window.
- Passing one layer never bypasses or substitutes the other.
- Every HTTP 403 rejection emits a redacted diagnostic bundle containing raw_body_sha256,
  redacted_headers, provider_event_id, and deployment_sha.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Mapping

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

logger = logging.getLogger("SAAS_BILLING_WEBHOOK_SECURITY")

ENV_WEBHOOK_ED25519_PUBLIC_KEYRING = "SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON"
MAX_WEBHOOK_REPLAY_WINDOW_SECONDS = 300
ALLOWED_VERIFY_KEY_STATUSES = frozenset({"ACTIVE", "VERIFY_ONLY"})

_SENSITIVE_HEADER_NAMES = frozenset(
    {
        "x-callback-token",
        "x-webhook-signature",
        "x-payment-internal-signature",
        "authorization",
        "x-api-key",
        "x-master-key",
        "cookie",
        "set-cookie",
    }
)
_SENSITIVE_HEADER_TOKENS = ("secret", "token", "signature", "password", "credential", "auth")


class SaaSWebhookSecurityError(PermissionError):
    def __init__(
        self,
        code: str,
        *,
        http_status: int = 403,
        failed_layer: str = "LAYER_1_PROVIDER_AUTH",
        diagnostic_bundle: dict[str, Any] | None = None,
    ) -> None:
        self.code = code
        self.http_status = http_status
        self.failed_layer = failed_layer
        self.diagnostic_bundle = diagnostic_bundle
        super().__init__(code)


@dataclass(frozen=True)
class Ed25519VerifyKeyEntry:
    key_id: str
    public_key_bytes: bytes
    status: str


class Ed25519WebhookPublicKeyring:
    """Public-key-only verification keyring supporting key_id rotation."""

    def __init__(self, keys: Mapping[str, Ed25519VerifyKeyEntry]) -> None:
        self._keys = dict(keys)

    @classmethod
    def from_json(cls, raw_json: str) -> "Ed25519WebhookPublicKeyring":
        try:
            parsed = json.loads(raw_json)
        except (TypeError, ValueError) as exc:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                http_status=503,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            ) from exc
        if not isinstance(parsed, Mapping) or not parsed:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                http_status=503,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        entries: dict[str, Ed25519VerifyKeyEntry] = {}
        for key_id, raw_entry in parsed.items():
            clean_id = str(key_id or "").strip()
            if not clean_id or not isinstance(raw_entry, Mapping):
                raise SaaSWebhookSecurityError(
                    "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                    http_status=503,
                    failed_layer="LAYER_2_ED25519_SIGNATURE",
                )
            status = str(raw_entry.get("status") or "").strip().upper()
            if status not in {"ACTIVE", "VERIFY_ONLY", "REVOKED"}:
                raise SaaSWebhookSecurityError(
                    "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                    http_status=503,
                    failed_layer="LAYER_2_ED25519_SIGNATURE",
                )
            pub_hex = str(raw_entry.get("public_key_hex") or "").strip()
            pub_b64 = str(raw_entry.get("public_key_b64") or "").strip()
            try:
                if pub_hex:
                    pub_bytes = bytes.fromhex(pub_hex)
                elif pub_b64:
                    pub_bytes = base64.b64decode(pub_b64, validate=True)
                else:
                    raise ValueError("missing public key")
                Ed25519PublicKey.from_public_bytes(pub_bytes)
            except Exception as exc:
                raise SaaSWebhookSecurityError(
                    "BILLING_WEBHOOK_L2_KEYRING_INVALID",
                    http_status=503,
                    failed_layer="LAYER_2_ED25519_SIGNATURE",
                ) from exc
            entries[clean_id] = Ed25519VerifyKeyEntry(
                key_id=clean_id,
                public_key_bytes=pub_bytes,
                status=status,
            )
        return cls(entries)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "Ed25519WebhookPublicKeyring":
        env = environ if environ is not None else os.environ
        raw = str(env.get(ENV_WEBHOOK_ED25519_PUBLIC_KEYRING, "")).strip()
        if not raw:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEYRING_UNAVAILABLE",
                http_status=503,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        return cls.from_json(raw)

    def get_key(self, key_id: str) -> Ed25519VerifyKeyEntry:
        clean_id = str(key_id or "").strip()
        entry = self._keys.get(clean_id)
        if entry is None:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEY_UNKNOWN",
                http_status=403,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        if entry.status not in ALLOWED_VERIFY_KEY_STATUSES:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEY_REVOKED",
                http_status=403,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        return entry


class WebhookReplayWindowCache:
    """Thread-safe bounded replay cache for Ed25519 webhook signatures (5-minute window)."""

    def __init__(self, ttl_seconds: int = MAX_WEBHOOK_REPLAY_WINDOW_SECONDS) -> None:
        self._ttl_seconds = ttl_seconds
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()

    def check_and_record(self, *, key_id: str, signature_digest: str, now_ts: int) -> None:
        token = f"{key_id}:{signature_digest}"
        with self._lock:
            expired = [k for k, ts in self._seen.items() if now_ts - ts > self._ttl_seconds]
            for k in expired:
                self._seen.pop(k, None)
            if token in self._seen:
                raise SaaSWebhookSecurityError(
                    "BILLING_WEBHOOK_L2_REPLAY_DETECTED",
                    http_status=403,
                    failed_layer="LAYER_2_ED25519_SIGNATURE",
                )
            self._seen[token] = now_ts

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()


_DEFAULT_REPLAY_CACHE = WebhookReplayWindowCache()


def build_ed25519_webhook_signing_message(
    *,
    raw_body: bytes,
    key_id: str,
    timestamp: int | str,
) -> bytes:
    """Build canonical Ed25519 signed message binding timestamp, key_id, and exact raw_body."""
    if not isinstance(raw_body, (bytes, bytearray)):
        raise ValueError("raw_body must be bytes")
    ts_str = str(timestamp).strip()
    clean_key_id = str(key_id).strip()
    return f"v1.{ts_str}.{clean_key_id}.".encode("utf-8") + bytes(raw_body)


def sign_saas_webhook_ed25519(
    *,
    raw_body: bytes,
    key_id: str,
    timestamp: int | str,
    private_key_hex: str,
) -> str:
    """Sign raw webhook bytes with an Ed25519 private key (returns hex signature)."""
    priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
    message = build_ed25519_webhook_signing_message(
        raw_body=raw_body,
        key_id=key_id,
        timestamp=timestamp,
    )
    return priv.sign(message).hex()


def extract_public_key_hex(private_key_hex: str) -> str:
    priv = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
    return priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()


def redact_webhook_headers(headers: Mapping[str, Any]) -> dict[str, str]:
    """Redact sensitive authentication/signature headers for 403 diagnostic bundles."""
    redacted: dict[str, str] = {}
    for raw_k, raw_v in (headers or {}).items():
        if raw_k is None:
            continue
        key = str(raw_k).strip().lower()
        val = str(raw_v if raw_v is not None else "")
        if key in _SENSITIVE_HEADER_NAMES or (
            key != "x-webhook-key-id" and any(tok in key for tok in _SENSITIVE_HEADER_TOKENS)
        ):
            redacted[key] = "[REDACTED]"
        else:
            redacted[key] = val[:256]
    return redacted


def extract_provider_event_id(payload: Any) -> str:
    if isinstance(payload, Mapping):
        raw_data = payload.get("data")
        data: Mapping[str, Any] = raw_data if isinstance(raw_data, Mapping) else payload
        explicit = str(payload.get("event_id") or data.get("event_id") or "").strip()
        if explicit:
            return explicit[:180]
        invoice_id = str(data.get("id") or payload.get("id") or "").strip()
        status = str(data.get("status") or payload.get("status") or "").strip().upper()
        if invoice_id and status:
            return f"{invoice_id}:{status}"[:180]
        if invoice_id:
            return invoice_id[:180]
    return "UNKNOWN"


def build_403_diagnostic_bundle(
    *,
    raw_body: bytes,
    headers: Mapping[str, Any],
    payload: Any = None,
    failed_layer: str,
    error_code: str,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build and log a redacted diagnostic bundle for every 403 webhook rejection (D-11)."""
    env = environ if environ is not None else os.environ
    body_bytes = bytes(raw_body) if isinstance(raw_body, (bytes, bytearray)) else b""
    if payload is None and body_bytes:
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            payload = None

    deployment_sha = (
        str(
            env.get("RAILWAY_GIT_COMMIT_SHA")
            or env.get("GITHUB_SHA")
            or env.get("DEPLOYMENT_SHA")
            or "unknown"
        ).strip()
        or "unknown"
    )
    bundle = {
        "http_status": 403,
        "failed_layer": failed_layer,
        "error_code": error_code,
        "raw_body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        "redacted_headers": redact_webhook_headers(headers),
        "provider_event_id": extract_provider_event_id(payload),
        "deployment_sha": deployment_sha,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    logger.warning("SAAS_WEBHOOK_403_DIAGNOSTIC %s", json.dumps(bundle, sort_keys=True))
    return bundle


def _parse_timestamp(raw_ts: str) -> int:
    clean = str(raw_ts or "").strip()
    if not clean:
        raise SaaSWebhookSecurityError(
            "BILLING_WEBHOOK_L2_TIMESTAMP_REQUIRED",
            http_status=403,
            failed_layer="LAYER_2_ED25519_SIGNATURE",
        )
    if clean.isdigit():
        return int(clean)
    try:
        dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception as exc:
        raise SaaSWebhookSecurityError(
            "BILLING_WEBHOOK_L2_TIMESTAMP_INVALID",
            http_status=403,
            failed_layer="LAYER_2_ED25519_SIGNATURE",
        ) from exc


def _decode_signature(raw_sig: str) -> bytes:
    clean = str(raw_sig or "").strip()
    if not clean:
        raise SaaSWebhookSecurityError(
            "BILLING_WEBHOOK_L2_SIGNATURE_REQUIRED",
            http_status=403,
            failed_layer="LAYER_2_ED25519_SIGNATURE",
        )
    try:
        if len(clean) == 128 and all(c in "0123456789abcdefABCDEF" for c in clean):
            sig = bytes.fromhex(clean)
        else:
            sig = base64.b64decode(clean, validate=True)
        if len(sig) != 64:
            raise ValueError("Ed25519 signature must be 64 bytes")
        return sig
    except Exception as exc:
        raise SaaSWebhookSecurityError(
            "BILLING_WEBHOOK_L2_SIGNATURE_INVALID",
            http_status=403,
            failed_layer="LAYER_2_ED25519_SIGNATURE",
        ) from exc


def verify_webhook_layer1_provider_auth(
    *,
    provider: Any,
    headers: Mapping[str, Any],
    raw_body: bytes,
    payload: Any = None,
    environ: Mapping[str, str] | None = None,
) -> None:
    """Layer 1: Dedicated provider callback token verification (never satisfies Layer 2)."""
    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items()}
    supplied = norm_headers.get("x-callback-token", "")
    if not provider.verify_callback_token(supplied):
        bundle = build_403_diagnostic_bundle(
            raw_body=raw_body,
            headers=headers,
            payload=payload,
            failed_layer="LAYER_1_PROVIDER_AUTH",
            error_code="BILLING_PROVIDER_CALLBACK_UNAUTHORIZED",
            environ=environ,
        )
        raise SaaSWebhookSecurityError(
            "BILLING_PROVIDER_CALLBACK_UNAUTHORIZED",
            http_status=403,
            failed_layer="LAYER_1_PROVIDER_AUTH",
            diagnostic_bundle=bundle,
        )


def verify_webhook_layer2_ed25519(
    *,
    raw_body: bytes,
    headers: Mapping[str, Any],
    payload: Any = None,
    keyring: Ed25519WebhookPublicKeyring | None = None,
    replay_cache: WebhookReplayWindowCache | None = None,
    now_ts: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Layer 2: Ed25519 raw-body verification + key_id rotation + max 5-minute replay window.

    Never replaces Layer 1 provider authentication.
    """
    norm_headers = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items()}
    active_keyring = keyring or Ed25519WebhookPublicKeyring.from_env(environ)
    cache = replay_cache if replay_cache is not None else _DEFAULT_REPLAY_CACHE
    current_ts = int(now_ts if now_ts is not None else time.time())

    try:
        key_id = norm_headers.get("x-webhook-key-id", "")
        if not key_id:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_KEY_ID_REQUIRED",
                http_status=403,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        raw_ts = norm_headers.get("x-webhook-timestamp", "")
        ts = _parse_timestamp(raw_ts)
        if abs(current_ts - ts) > MAX_WEBHOOK_REPLAY_WINDOW_SECONDS:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_REPLAY_WINDOW_EXPIRED",
                http_status=403,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            )
        signature_bytes = _decode_signature(norm_headers.get("x-webhook-signature", ""))
        entry = active_keyring.get_key(key_id)

        message = build_ed25519_webhook_signing_message(
            raw_body=raw_body,
            key_id=key_id,
            timestamp=raw_ts,
        )
        pub_key = Ed25519PublicKey.from_public_bytes(entry.public_key_bytes)
        try:
            pub_key.verify(signature_bytes, message)
        except InvalidSignature as exc:
            raise SaaSWebhookSecurityError(
                "BILLING_WEBHOOK_L2_SIGNATURE_INVALID",
                http_status=403,
                failed_layer="LAYER_2_ED25519_SIGNATURE",
            ) from exc

        sig_digest = hashlib.sha256(signature_bytes).hexdigest()
        cache.check_and_record(key_id=key_id, signature_digest=sig_digest, now_ts=current_ts)
        return {
            "layer": "LAYER_2_ED25519_SIGNATURE",
            "verified": True,
            "key_id": entry.key_id,
            "key_status": entry.status,
            "timestamp": ts,
        }
    except SaaSWebhookSecurityError as exc:
        if exc.http_status == 403 and exc.diagnostic_bundle is None:
            bundle = build_403_diagnostic_bundle(
                raw_body=raw_body,
                headers=headers,
                payload=payload,
                failed_layer=exc.failed_layer,
                error_code=exc.code,
                environ=environ,
            )
            raise SaaSWebhookSecurityError(
                exc.code,
                http_status=403,
                failed_layer=exc.failed_layer,
                diagnostic_bundle=bundle,
            ) from exc
        raise


def verify_two_layer_saas_webhook(
    *,
    provider: Any,
    raw_body: bytes,
    headers: Mapping[str, Any],
    payload: Any = None,
    keyring: Ed25519WebhookPublicKeyring | None = None,
    replay_cache: WebhookReplayWindowCache | None = None,
    now_ts: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Enforce BOTH Layer 1 (provider auth) AND Layer 2 (Ed25519 + 5-min replay)."""
    verify_webhook_layer1_provider_auth(
        provider=provider,
        headers=headers,
        raw_body=raw_body,
        payload=payload,
        environ=environ,
    )
    layer2 = verify_webhook_layer2_ed25519(
        raw_body=raw_body,
        headers=headers,
        payload=payload,
        keyring=keyring,
        replay_cache=replay_cache,
        now_ts=now_ts,
        environ=environ,
    )
    return {
        "layer1_verified": True,
        "layer2_verified": True,
        "key_id": layer2["key_id"],
        "key_status": layer2["key_status"],
        "timestamp": layer2["timestamp"],
    }
