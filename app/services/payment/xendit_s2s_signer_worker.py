"""app/services/payment/xendit_s2s_signer_worker.py
Process-isolated Ed25519 S2S Reconciliation Signer Worker.

Runs in a separate OS process (`python -m app.services.payment.xendit_s2s_signer_worker`)
so the API process NEVER holds `XENDIT_S2S_SIGNER_PRIVATE_KEY` in memory.

Responsibilities:
1. Load `XENDIT_S2S_SIGNER_PRIVATE_KEY` (or `XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE`) inside
   this isolated worker process only.
2. Execute authenticated `GET /qr_codes/{qr_id}` (`api-version: 2022-07-31`) directly against
   Xendit using `XENDIT_SECRET_KEY`.
3. On HTTP 200, sign the canonical RFC 8785 retrieval metadata + raw provider payload with
   Ed25519 and emit the signed proof JSON on stdout.
"""

from __future__ import annotations

import base64
import json
import os
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.security.provenance_authority import build_s2s_retrieval_proof_signing_bytes


def _load_private_key() -> Ed25519PrivateKey:
    raw = os.getenv("XENDIT_S2S_SIGNER_PRIVATE_KEY", "").strip()
    if not raw:
        key_file = os.getenv("XENDIT_S2S_SIGNER_PRIVATE_KEY_FILE", "").strip()
        if key_file:
            raw = Path(key_file).read_text(encoding="utf-8").strip()
    if not raw:
        raise RuntimeError("XENDIT_S2S_SIGNER_PRIVATE_KEY is not configured in signer worker")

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
        raise RuntimeError("XENDIT_SECRET_KEY is not configured in signer worker")
    encoded = base64.b64encode(f"{clean_secret}:".encode("utf-8")).decode("utf-8")
    return f"Basic {encoded}"


def execute_and_sign_qr_lookup(
    *,
    qr_id: str,
    api_url: Optional[str] = None,
    secret_key: Optional[str] = None,
    signer_key_id: Optional[str] = None,
) -> Dict[str, Any]:
    clean_qr_id = str(qr_id or "").strip()
    if not clean_qr_id:
        raise ValueError("qr_id is required")

    resolved_api_url = (api_url or os.getenv("XENDIT_API_URL", "https://api.xendit.co")).rstrip("/")
    resolved_secret = secret_key or os.getenv("XENDIT_SECRET_KEY", "")
    resolved_key_id = (signer_key_id or os.getenv("XENDIT_S2S_SIGNER_KEY_ID", "xendit-s2s-signer-v1")).strip()

    priv_key = _load_private_key()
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

    # Sign the exact raw payload returned by Xendit (if wrapped in single-item data list, sign matched dict)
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


def main() -> int:
    try:
        raw_stdin = sys.stdin.read().strip()
        req = json.loads(raw_stdin) if raw_stdin else {}
        result = execute_and_sign_qr_lookup(
            qr_id=str(req.get("qr_id") or ""),
            api_url=req.get("api_url"),
            secret_key=req.get("secret_key"),
            signer_key_id=req.get("signer_key_id"),
        )
        sys.stdout.write(json.dumps(result))
        return 0
    except Exception as exc:
        sys.stderr.write(str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
