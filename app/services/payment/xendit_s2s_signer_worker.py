"""app/services/payment/xendit_s2s_signer_worker.py
Dedicated Remote HTTP/ASGI Ed25519 S2S Reconciliation Signer Service.

Designed to run in a separate container/service (e.g. Railway private service via
`uvicorn app.services.payment.xendit_s2s_signer_worker:app`) so the API process
NEVER holds `XENDIT_S2S_SIGNER_PRIVATE_KEY` or `XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE`.

Security Invariants:
1. Mandatory S2S HMAC-SHA256 + timestamp (+-60s) + nonce authentication using
   `XENDIT_S2S_SIGNER_AUTH_TOKEN` before touching Xendit or the Ed25519 private key.
2. Strict request schema (`{"qr_id": "..."}` only, `extra="forbid"`, regex-validated
   `qr_id`) — rejects `api_url`, `url`, `secret_key`, or any extra fields (Anti-SSRF).
3. Exclusive internal Xendit configuration (`XENDIT_API_URL`, `XENDIT_SECRET_KEY`,
   `XENDIT_S2S_SIGNER_PRIVATE_KEY` / `_FILE`) validated against `https://api.xendit.co`
   (or loopback `127.0.0.1`/`localhost` only when `XENDIT_S2S_SIGNER_ALLOW_LOCAL_TEST_URL=1`).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any, Dict, Optional

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.security.provenance_authority import build_s2s_retrieval_proof_signing_bytes

logger = logging.getLogger("XENDIT_S2S_SIGNER")

SIGNER_RECONCILE_PATH = "/v1/reconcile/xendit/qr"
_QR_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_MAX_CLOCK_SKEW_SECONDS = 60
_MIN_NONCE_TTL_SECONDS = 180


class NonceReplayStoreError(RuntimeError):
    """Raised when the Redis nonce replay store is configured but unreachable (fail-closed)."""


class AtomicNonceReplayGuard:
    """Thread-safe / Redis-backed atomic single-use nonce replay guard."""

    def __init__(self, redis_url: Optional[str] = None, require_redis: Optional[bool] = None) -> None:
        self._redis_url = (redis_url if redis_url is not None else os.getenv("REDIS_URL", "")).strip()
        self._require_redis = _resolve_require_redis(require_redis)
        self._lock = threading.Lock()
        self._entries: Dict[str, float] = {}
        self._redis_client: Any = None

    def _get_redis_client(self) -> Any:
        if not self._redis_url:
            return None
        if self._redis_client is None:
            import redis

            self._redis_client = redis.Redis.from_url(
                self._redis_url,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
                decode_responses=True,
            )
        return self._redis_client

    def validate_startup_connection(self) -> None:
        """Validates Redis connectivity at startup when Redis is mandatory."""
        if not self._require_redis:
            return
        if not self._redis_url:
            raise RuntimeError("SIGNER_REDIS_REQUIRED_UNAVAILABLE")
        try:
            client = self._get_redis_client()
            if not client.ping():
                raise RuntimeError("SIGNER_REDIS_REQUIRED_UNAVAILABLE")
        except Exception as exc:
            logger.error("[S2S_SIGNER] Startup Redis PING failed (fail-closed): %s", type(exc).__name__)
            raise RuntimeError("SIGNER_REDIS_REQUIRED_UNAVAILABLE") from exc

    def consume_once(self, nonce: str, ttl_seconds: int = _MIN_NONCE_TTL_SECONDS) -> bool:
        """Atomically consumes `nonce` for at least `_MIN_NONCE_TTL_SECONDS` (180s).
        Returns True if first use, False if replayed. Fails closed on Redis outage or missing Redis when required.
        """
        clean_nonce = str(nonce or "").strip()
        if not _NONCE_PATTERN.fullmatch(clean_nonce):
            return False
        effective_ttl = max(int(ttl_seconds), _MIN_NONCE_TTL_SECONDS)

        if self._require_redis and not self._redis_url:
            logger.error("[S2S_SIGNER] REDIS_URL missing while Redis replay store is mandatory (fail-closed)")
            raise NonceReplayStoreError("SIGNER_REPLAY_STORE_UNAVAILABLE")

        if self._redis_url or self._require_redis:
            try:
                client = self._get_redis_client()
                acquired = client.set(f"signer:nonce:{clean_nonce}", "1", ex=effective_ttl, nx=True)
                return bool(acquired)
            except Exception as exc:
                logger.error("[S2S_SIGNER] Redis nonce replay store unavailable (fail-closed): %s", type(exc).__name__)
                raise NonceReplayStoreError("SIGNER_REPLAY_STORE_UNAVAILABLE") from exc

        with self._lock:
            now_mono = time.monotonic()
            expired_keys = [k for k, exp in self._entries.items() if exp <= now_mono]
            for k in expired_keys:
                del self._entries[k]
            if clean_nonce in self._entries:
                return False
            self._entries[clean_nonce] = now_mono + effective_ttl
            return True


def _resolve_require_redis(explicit: Optional[bool] = None) -> bool:
    if explicit is not None:
        return bool(explicit)
    raw_req = os.getenv("XENDIT_S2S_SIGNER_REQUIRE_REDIS", "").strip().lower()
    if raw_req in ("1", "true", "yes"):
        return True
    if raw_req in ("0", "false", "no"):
        x_env = os.getenv("XENDIT_ENV", "").strip().lower()
        app_env = os.getenv("APP_ENV", "").strip().lower()
        if x_env in ("staging", "production") or app_env in ("staging", "production"):
            return True
        return False
    x_env = os.getenv("XENDIT_ENV", "").strip().lower()
    app_env = os.getenv("APP_ENV", "").strip().lower()
    if x_env in ("staging", "production") or app_env in ("staging", "production"):
        return True
    return "pytest" not in sys.modules


@dataclass(frozen=True)
class SignerServiceConfig:
    """Isolated runtime configuration for the dedicated S2S signer service."""

    xendit_api_url: Optional[str] = None
    xendit_secret_key: Optional[str] = None
    auth_token: Optional[str] = None
    private_key_raw: Optional[str] = None
    private_key_file: Optional[str] = None
    signer_key_id: Optional[str] = None
    allow_local_test_url: Optional[bool] = None
    redis_url: Optional[str] = None
    require_redis: Optional[bool] = None


class ReconcileQRRequest(BaseModel):
    """Strict Anti-SSRF request payload: accepts ONLY `qr_id`."""

    model_config = ConfigDict(extra="forbid")

    qr_id: str = Field(..., min_length=3, max_length=128)

    @field_validator("qr_id")
    @classmethod
    def _validate_qr_id(cls, val: str) -> str:
        clean = val.strip()
        if not _QR_ID_PATTERN.fullmatch(clean):
            raise ValueError("qr_id must match ^[A-Za-z0-9_-]{3,128}$")
        return clean


def _resolve_internal_xendit_api_url(config: Optional[SignerServiceConfig]) -> str:
    raw_url = (
        config.xendit_api_url
        if config and config.xendit_api_url is not None
        else os.getenv("XENDIT_API_URL", "https://api.xendit.co")
    ).strip().rstrip("/")
    parsed = urllib.parse.urlparse(raw_url)
    if raw_url == "https://api.xendit.co":
        return raw_url
    allow_local = (
        config.allow_local_test_url
        if config and config.allow_local_test_url is not None
        else os.getenv("XENDIT_S2S_SIGNER_ALLOW_LOCAL_TEST_URL", "").strip() == "1"
    )
    if allow_local and parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost"):
        return raw_url
    raise RuntimeError(
        f"INVALID_SIGNER_XENDIT_API_URL: '{raw_url}' is not permitted; must be https://api.xendit.co."
    )


def _load_private_key(config: Optional[SignerServiceConfig]) -> Ed25519PrivateKey:
    raw = (
        config.private_key_raw
        if config and config.private_key_raw is not None
        else os.getenv("XENDIT_S2S_SIGNER_PRIVATE_KEY", "")
    ).strip()
    if not raw:
        key_file = (
            config.private_key_file
            if config and config.private_key_file is not None
            else os.getenv("XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE", "")
        ).strip()
        if key_file:
            raw = Path(key_file).read_text(encoding="utf-8").strip()
    if not raw:
        raise RuntimeError("XENDIT_S2S_SIGNER_PRIVATE_KEY is not configured in signer service")

    if raw.startswith("-----BEGIN "):
        loaded = serialization.load_pem_private_key(raw.encode("utf-8"), password=None)
        if not isinstance(loaded, Ed25519PrivateKey):
            raise RuntimeError("PEM private key is not Ed25519")
        return loaded
    if len(raw) == 64:
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(raw))
    padded = raw + "=" * (-len(raw) % 4)
    return Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(padded.encode("ascii")))


def _build_basic_auth_header(secret_key: str) -> str:
    clean_secret = secret_key.strip()
    if not clean_secret:
        raise RuntimeError("XENDIT_SECRET_KEY is not configured in signer service")
    encoded = base64.b64encode(f"{clean_secret}:".encode("utf-8")).decode("utf-8")
    return f"Basic {encoded}"


def _verify_s2s_hmac_headers(
    *,
    headers: Any,
    method: str,
    path: str,
    canonical_body: str,
    expected_auth_token: str,
    replay_guard: AtomicNonceReplayGuard,
) -> None:
    if not expected_auth_token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="XENDIT_S2S_SIGNER_AUTH_TOKEN is not configured",
        )

    ts_raw = str(headers.get("x-signer-timestamp") or "").strip()
    nonce = str(headers.get("x-signer-nonce") or "").strip()
    sig = str(headers.get("x-signer-signature") or "").strip().lower()

    if not ts_raw or not nonce or not sig:
        logger.warning("[S2S_SIGNER] Rejected request: missing S2S authentication headers")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing required S2S authentication headers",
        )
    if not _NONCE_PATTERN.fullmatch(nonce):
        logger.warning("[S2S_SIGNER] Rejected request: invalid X-Signer-Nonce format")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="INVALID_SIGNER_NONCE",
        )
    try:
        ts_val = int(ts_raw)
    except ValueError as exc:
        logger.warning("[S2S_SIGNER] Rejected request: non-integer X-Signer-Timestamp")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid X-Signer-Timestamp header",
        ) from exc

    if abs(int(time.time()) - ts_val) > _MAX_CLOCK_SKEW_SECONDS:
        logger.warning("[S2S_SIGNER] Rejected request: expired X-Signer-Timestamp")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Expired X-Signer-Timestamp",
        )

    signing_input = f"{ts_val}.{nonce}.{method.upper()}.{path}.{canonical_body}".encode("utf-8")
    expected_sig = hmac.new(
        expected_auth_token.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).hexdigest().lower()

    if not hmac.compare_digest(sig, expected_sig):
        logger.warning("[S2S_SIGNER] Rejected request: invalid X-Signer-Signature")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid X-Signer-Signature",
        )

    try:
        accepted = replay_guard.consume_once(nonce, ttl_seconds=_MIN_NONCE_TTL_SECONDS)
    except NonceReplayStoreError as store_err:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(store_err),
        ) from store_err

    if not accepted:
        logger.warning("[S2S_SIGNER] Rejected replayed X-Signer-Nonce")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="REPLAYED_SIGNER_NONCE",
        )


def execute_and_sign_qr_lookup(
    *,
    qr_id: str,
    config: Optional[SignerServiceConfig] = None,
) -> Dict[str, Any]:
    clean_qr_id = str(qr_id or "").strip()
    if not _QR_ID_PATTERN.fullmatch(clean_qr_id):
        raise ValueError("Invalid qr_id format")

    resolved_api_url = _resolve_internal_xendit_api_url(config)
    resolved_secret = (
        config.xendit_secret_key
        if config and config.xendit_secret_key is not None
        else os.getenv("XENDIT_SECRET_KEY", "")
    )
    resolved_key_id = (
        config.signer_key_id
        if config and config.signer_key_id is not None
        else os.getenv("XENDIT_S2S_SIGNER_KEY_ID", "xendit-s2s-signer-v1")
    ).strip()

    priv_key = _load_private_key(config)
    auth_header = _build_basic_auth_header(resolved_secret)

    request_path = f"/qr_codes/{urllib.parse.quote(clean_qr_id)}"
    endpoint = f"{resolved_api_url}{request_path}"
    headers = {
        "Authorization": auth_header,
        "api-version": "2022-07-31",
    }

    with httpx.Client(timeout=15.0) as client:
        resp = client.get(endpoint, headers=headers)

    if resp.status_code == 404:
        return {
            "http_status": 404,
            "found": False,
            "qr_id": clean_qr_id,
        }

    if resp.status_code != 200:
        return {
            "http_status": resp.status_code,
            "found": False,
            "error": resp.text,
            "qr_id": clean_qr_id,
        }

    body = resp.json()
    if not isinstance(body, dict):
        return {
            "http_status": 502,
            "found": False,
            "error": "Unexpected non-object JSON payload from Xendit QR retrieval",
            "qr_id": clean_qr_id,
        }

    raw_payload: Dict[str, Any]
    if isinstance(body.get("data"), list):
        if len(body["data"]) == 0:
            return {"http_status": 404, "found": False, "qr_id": clean_qr_id}
        if len(body["data"]) > 1 or not isinstance(body["data"][0], dict):
            return {
                "http_status": 502,
                "found": False,
                "error": f"Ambiguous data list length ({len(body['data'])}) from Xendit",
                "qr_id": clean_qr_id,
            }
        raw_payload = body["data"][0]
    else:
        raw_payload = body

    resolved_qr_id = str(raw_payload.get("id") or raw_payload.get("qr_id") or clean_qr_id).strip()
    signed_request_path = f"/qr_codes/{resolved_qr_id}"
    signing_bytes = build_s2s_retrieval_proof_signing_bytes(
        provider="XENDIT",
        adapter_origin="xendit_s2s_signer_worker",
        request_method="GET",
        request_path=signed_request_path,
        api_version="2022-07-31",
        http_status=200,
        qr_id=resolved_qr_id,
        signer_key_id=resolved_key_id,
        raw_payload=raw_payload,
    )
    sig_b64 = base64.urlsafe_b64encode(priv_key.sign(signing_bytes)).decode("ascii").rstrip("=")

    return {
        "http_status": 200,
        "found": True,
        "provider": "XENDIT",
        "adapter_origin": "xendit_s2s_signer_worker",
        "request_method": "GET",
        "request_path": signed_request_path,
        "api_version": "2022-07-31",
        "qr_id": resolved_qr_id,
        "signer_key_id": resolved_key_id,
        "signature": sig_b64,
        "raw_payload": raw_payload,
    }


def create_signer_app(config: Optional[SignerServiceConfig] = None) -> FastAPI:
    """Creates an isolated FastAPI/ASGI application for the Xendit S2S signer service."""
    replay_guard = AtomicNonceReplayGuard(
        redis_url=(config.redis_url if config and config.redis_url is not None else None),
        require_redis=(config.require_redis if config and config.require_redis is not None else None),
    )

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        replay_guard.validate_startup_connection()
        yield

    signer_app = FastAPI(
        title="BoonTrack Xendit S2S Reconciliation Signer",
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
    )

    @signer_app.post(SIGNER_RECONCILE_PATH)
    async def reconcile_xendit_qr(request: Request) -> Dict[str, Any]:
        raw_body = await request.body()
        try:
            body_obj = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid JSON body",
            ) from exc
        if not isinstance(body_obj, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="JSON body must be an object",
            )

        canonical_body = json.dumps(body_obj, sort_keys=True, separators=(",", ":"))
        expected_auth_token = (
            config.auth_token
            if config and config.auth_token is not None
            else os.getenv("XENDIT_S2S_SIGNER_AUTH_TOKEN", "")
        ).strip()

        await asyncio.to_thread(
            _verify_s2s_hmac_headers,
            headers=request.headers,
            method=request.method,
            path=SIGNER_RECONCILE_PATH,
            canonical_body=canonical_body,
            expected_auth_token=expected_auth_token,
            replay_guard=replay_guard,
        )

        try:
            parsed_req = ReconcileQRRequest.model_validate(body_obj)
        except Exception as val_err:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid reconcile request payload: {val_err}",
            ) from val_err

        return await asyncio.to_thread(execute_and_sign_qr_lookup, qr_id=parsed_req.qr_id, config=config)

    return signer_app


app = create_signer_app()
