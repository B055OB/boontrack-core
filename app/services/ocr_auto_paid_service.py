"""Authoritative BoonTrack Core settlement service for OCR Vision Auto-PAID.

Pairs with `boontrack-inbox` (`POST /api/v1/payments/ocr-auto-paid/settle`,
`lib/payments/ocr-auto-paid-gate.ts::requestCoreOcrAutoPaidSettlement()`, and
SQL RPC `public.fn_settle_ocr_vision_auto_paid`).

Security invariants:
- Strictly zero Xendit / NATIVE_PG rail interaction.
- Caller-supplied opt-in, risk caps, and `settled_at` clock are NEVER trusted as
  settlement authority; `public.fn_settle_ocr_vision_auto_paid` runs under
  transaction-scoped `SET LOCAL ROLE service_role` using Core's authoritative UTC clock.
- Never leaks secrets, raw SQL errors, or stack traces in HTTP responses.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import math
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
import uuid

from psycopg2.extensions import TRANSACTION_STATUS_INTRANS
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

logger = logging.getLogger("OCR_AUTO_PAID_SETTLE")

OCR_AUTO_PAID_SETTLE_PATH: str = "/api/v1/payments/ocr-auto-paid/settle"
OCR_PAYMENT_SOURCE: str = "OCR_VISION_AUTO_PAID"

_ORDER_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SAFE_CODE_RE = re.compile(r"^[A-Z0-9_]{2,64}$")

SETTLE_OCR_RPC_SQL: str = """
    SELECT public.fn_settle_ocr_vision_auto_paid(
        p_idempotency_key := %s,
        p_order_id := %s,
        p_tenant_id := %s::uuid,
        p_tenant_slug := %s,
        p_evidence_id := %s::uuid,
        p_expected_amount_idr := %s::numeric,
        p_proof_sha256 := %s,
        p_reference_number := %s,
        p_sender_bank := %s,
        p_model_used := %s,
        p_fallback_triggered := %s::boolean,
        p_confidence_score := %s::numeric,
        p_client_ip := %s,
        p_user_agent := %s,
        p_now := %s::timestamptz
    ) AS result;
"""

RPC_ERROR_HTTP_STATUS: Dict[str, int] = {
    "MISSING_REQUIRED_PARAMETERS": 422,
    "AMOUNT_EXACT_MATCH_FAILED": 422,
    "ORDER_NOT_FOUND": 404,
    "TENANT_NOT_FOUND": 404,
    "TENANT_BINDING_MISMATCH": 403,
    "NON_MANUAL_OR_SUBSCRIPTION_ORDER": 403,
    "OCR_OPT_IN_DISABLED": 403,
    "RISK_CAP_EXCEEDED": 409,
    "DAILY_RISK_CAP_EXCEEDED": 409,
    "DUPLICATE_PROOF_SHA256": 409,
    "DUPLICATE_REFERENCE_NUMBER": 409,
    "CONCURRENT_STATUS_CONFLICT": 409,
    "INVOICE_EXPIRED": 409,
    "ALREADY_PAID": 409,
}

_SAFE_NUMERIC_EXTRA_FIELDS: Tuple[str, ...] = (
    "daily_used_idr",
    "daily_used_after_idr",
    "daily_cap_idr",
)


def _canonical_uuid(raw: Any, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a UUID string.")
    cleaned = raw.strip()
    try:
        return str(uuid.UUID(cleaned))
    except Exception as exc:
        raise ValueError(f"{field_name} must be a valid canonical UUID.") from exc


def _strict_positive_int(raw: Any, field_name: str) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"{field_name} must be a positive integer.")
    if raw <= 0:
        raise ValueError(f"{field_name} must be greater than 0.")
    return raw


def _sanitize_error_code(raw: Any, default: str = "CORE_SETTLEMENT_REJECTED") -> str:
    candidate = str(raw or "").strip().upper()
    if _SAFE_CODE_RE.fullmatch(candidate):
        return candidate
    return default


def extract_validated_order_id(raw_json: Mapping[str, Any]) -> str:
    raw_order_id = raw_json.get("order_id")
    if not isinstance(raw_order_id, str):
        raise ValueError("order_id must be a non-empty string.")
    cleaned = raw_order_id.strip()
    if not _ORDER_ID_RE.fullmatch(cleaned):
        raise ValueError("order_id contains invalid characters or exceeds 128 bytes.")
    return cleaned


class OcrAutoPaidSettleRequest(BaseModel):
    """Strict payload schema aligned with `boontrack-inbox` `requestCoreOcrAutoPaidSettlement()`."""

    model_config = ConfigDict(extra="ignore")

    idempotency_key: str = Field(..., min_length=1, max_length=255)
    order_id: str = Field(..., min_length=1, max_length=128)
    tenant_id: str
    tenant_slug: str = Field(..., min_length=1, max_length=128)
    evidence_id: str
    expected_amount_idr: Optional[int] = None
    amount_idr: Optional[int] = None
    payment_source: Optional[str] = OCR_PAYMENT_SOURCE
    proof_sha256: str
    reference_number: str = Field(..., min_length=1, max_length=128)
    sender_bank: Optional[str] = Field(None, max_length=64)
    model_used: Optional[str] = Field(None, max_length=128)
    fallback_triggered: bool = False
    confidence_score: float = 0.0
    tamper_signals: List[str] = Field(default_factory=list)
    transfer_status: Optional[str] = Field(None, max_length=128)
    transfer_timestamp: Optional[str] = Field(None, max_length=128)
    destination_account: Optional[str] = Field(None, max_length=128)
    destination_name: Optional[str] = Field(None, max_length=160)
    settled_at: Optional[str] = Field(None, max_length=64)
    client_ip: Optional[str] = Field(None, max_length=128)
    user_agent: Optional[str] = Field(None, max_length=512)
    metadata: Optional[Dict[str, Any]] = None

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def _validate_idempotency_key(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("idempotency_key must be a string.")
        cleaned = v.strip()
        if not cleaned or len(cleaned) > 255 or any(ord(ch) < 0x20 for ch in cleaned):
            raise ValueError("idempotency_key must be a non-empty printable string (<=255 chars).")
        return cleaned

    @field_validator("order_id", mode="before")
    @classmethod
    def _validate_order_id(cls, v: Any) -> str:
        return extract_validated_order_id({"order_id": v})

    @field_validator("tenant_id", mode="before")
    @classmethod
    def _validate_tenant_id(cls, v: Any) -> str:
        return _canonical_uuid(v, "tenant_id")

    @field_validator("evidence_id", mode="before")
    @classmethod
    def _validate_evidence_id(cls, v: Any) -> str:
        return _canonical_uuid(v, "evidence_id")

    @field_validator("tenant_slug", mode="before")
    @classmethod
    def _validate_tenant_slug(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("tenant_slug must be a string.")
        cleaned = v.strip().lower()
        if not cleaned or len(cleaned) > 128 or any(ord(ch) <= 0x20 for ch in cleaned):
            raise ValueError("tenant_slug must be a non-empty slug without whitespace.")
        return cleaned

    @field_validator("expected_amount_idr", "amount_idr", mode="before")
    @classmethod
    def _validate_amounts(cls, v: Any, info) -> Optional[int]:
        if v is None:
            return None
        return _strict_positive_int(v, info.field_name)

    @field_validator("payment_source", mode="before")
    @classmethod
    def _validate_payment_source(cls, v: Any) -> str:
        if v is None:
            return OCR_PAYMENT_SOURCE
        if not isinstance(v, str) or v.strip().upper() != OCR_PAYMENT_SOURCE:
            raise ValueError(f"payment_source must be '{OCR_PAYMENT_SOURCE}'.")
        return OCR_PAYMENT_SOURCE

    @field_validator("proof_sha256", mode="before")
    @classmethod
    def _validate_proof_sha256(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("proof_sha256 must be a 64-character hex string.")
        cleaned = v.strip().lower()
        if not _SHA256_RE.fullmatch(cleaned):
            raise ValueError("proof_sha256 must be a 64-character hex SHA-256 digest.")
        return cleaned

    @field_validator("reference_number", mode="before")
    @classmethod
    def _validate_reference_number(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("reference_number must be a string.")
        cleaned = v.strip().upper()
        if not cleaned or len(cleaned) > 128 or any(ord(ch) < 0x20 for ch in cleaned):
            raise ValueError("reference_number must be a non-empty printable string (<=128 chars).")
        return cleaned

    @field_validator("fallback_triggered", mode="before")
    @classmethod
    def _validate_fallback_triggered(cls, v: Any) -> bool:
        if not isinstance(v, bool):
            raise ValueError("fallback_triggered must be a boolean.")
        return v

    @field_validator("confidence_score", mode="before")
    @classmethod
    def _validate_confidence_score(cls, v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError("confidence_score must be a finite number between 0 and 1.")
        score = float(v)
        if not math.isfinite(score) or score < 0.0 or score > 1.0:
            raise ValueError("confidence_score must be between 0.0 and 1.0.")
        return score

    @field_validator("tamper_signals", mode="before")
    @classmethod
    def _validate_tamper_signals(cls, v: Any) -> List[str]:
        if v is None:
            return []
        if not isinstance(v, list):
            raise ValueError("tamper_signals must be a list of strings.")
        for item in v:
            if not isinstance(item, str):
                raise ValueError("tamper_signals entries must be strings.")
        if len(v) > 0:
            raise ValueError("TAMPER_SIGNALS_PRESENT")
        return []

    @field_validator("settled_at", mode="before")
    @classmethod
    def _validate_settled_at(cls, v: Any) -> Optional[str]:
        if v is None or v == "":
            return None
        if not isinstance(v, str):
            raise ValueError("settled_at must be an ISO-8601 timestamp string.")
        cleaned = v.strip()
        try:
            parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("settled_at must be a valid ISO-8601 timestamp.") from exc
        if parsed.tzinfo is None:
            raise ValueError("settled_at must include timezone offset.")
        return cleaned

    @model_validator(mode="after")
    def _validate_amount_pair(self) -> "OcrAutoPaidSettleRequest":
        if self.expected_amount_idr is None and self.amount_idr is None:
            raise ValueError("expected_amount_idr (or amount_idr) is required.")
        if (
            self.expected_amount_idr is not None
            and self.amount_idr is not None
            and self.expected_amount_idr != self.amount_idr
        ):
            raise ValueError("expected_amount_idr and amount_idr must match when both are provided.")
        return self

    @property
    def resolved_amount_idr(self) -> int:
        val = self.expected_amount_idr if self.expected_amount_idr is not None else self.amount_idr
        assert val is not None
        return val


def map_ocr_rpc_result_to_http(rpc_data: Any) -> Tuple[int, Dict[str, Any]]:
    """Maps `public.fn_settle_ocr_vision_auto_paid` JSONB response to `(http_status, body)`.

    Aligned 100% with `requestCoreOcrAutoPaidSettlement()` in `boontrack-inbox`:
    - Success (`ok=true` and `settled=true`): HTTP 200 with top-level `ok`, `settled`,
      `paid_only_metered`, `settlement_event_id`, `ledger_entry_id`, `outbox_event_id`,
      `access_url`, `instructions`, and optional `order` / `idempotent_replay` / `status`.
    - Rejection: non-2xx with top-level `ok: false`, `settled: false`, `error`, and `code`.
    """
    if not isinstance(rpc_data, dict):
        return 503, {
            "ok": False,
            "settled": False,
            "error": "SETTLEMENT_RPC_INVALID_RESPONSE",
            "code": "SETTLEMENT_RPC_INVALID_RESPONSE",
        }

    is_ok = rpc_data.get("ok") is True
    is_settled = rpc_data.get("settled") is True

    if is_ok and is_settled:
        response: Dict[str, Any] = {
            "ok": True,
            "settled": True,
            "idempotent_replay": rpc_data.get("idempotent_replay") is True,
            "paid_only_metered": rpc_data.get("paid_only_metered") is True,
        }
        if isinstance(rpc_data.get("status"), str) and rpc_data["status"].strip():
            response["status"] = _sanitize_error_code(rpc_data["status"], default="SETTLED")
        for key in (
            "settlement_event_id",
            "ledger_entry_id",
            "outbox_event_id",
            "access_url",
            "instructions",
            "day_wib",
        ):
            val = rpc_data.get(key)
            if val is not None:
                response[key] = str(val)
        for num_key in _SAFE_NUMERIC_EXTRA_FIELDS:
            num_val = rpc_data.get(num_key)
            if isinstance(num_val, (int, float)) and not isinstance(num_val, bool) and math.isfinite(num_val):
                response[num_key] = num_val
        if isinstance(rpc_data.get("order"), dict):
            response["order"] = rpc_data["order"]
        return 200, response

    error_code = _sanitize_error_code(
        rpc_data.get("error") or rpc_data.get("code"),
        default="CORE_SETTLEMENT_REJECTED",
    )
    http_status = RPC_ERROR_HTTP_STATUS.get(error_code, 409)
    err_body: Dict[str, Any] = {
        "ok": False,
        "settled": False,
        "error": error_code,
        "code": error_code,
    }
    if isinstance(rpc_data.get("day_wib"), str) and rpc_data["day_wib"].strip():
        err_body["day_wib"] = rpc_data["day_wib"].strip()[:32]
    for num_key in _SAFE_NUMERIC_EXTRA_FIELDS:
        num_val = rpc_data.get(num_key)
        if isinstance(num_val, (int, float)) and not isinstance(num_val, bool) and math.isfinite(num_val):
            err_body[num_key] = num_val
    return http_status, err_body


def _decode_rpc_json_result(raw_val: Any) -> Any:
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str):
        try:
            return json.loads(raw_val)
        except Exception:
            return None
    return None


def invoke_fn_settle_ocr_vision_auto_paid(
    *,
    payload: OcrAutoPaidSettleRequest,
    canonical_tenant_id: str,
    canonical_tenant_slug: str,
    db_conn_factory: Callable[[], Any],
    now_utc: Optional[datetime] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Executes `public.fn_settle_ocr_vision_auto_paid` atomically under `service_role`.

    Enforces strict transaction-pooler hygiene:
    - Requires `autocommit=False` and confirmed active transaction before `SET LOCAL ROLE service_role`.
    - Rolls back on any error and resets role/session state before closing.
    - Uses Core's server-authoritative UTC timestamp (`now_utc` override strictly for tests).
    """
    authoritative_now = now_utc or datetime.now(timezone.utc)
    if authoritative_now.tzinfo is None:
        authoritative_now = authoritative_now.replace(tzinfo=timezone.utc)

    conn = None
    cur = None
    try:
        conn = db_conn_factory()
        if getattr(conn, "autocommit", None) is not False:
            raise RuntimeError("OCR_SETTLE_REQUIRES_AUTOCOMMIT_FALSE")
        conn.autocommit = False
        if conn.autocommit is not False:
            raise RuntimeError("OCR_SETTLE_REQUIRES_AUTOCOMMIT_FALSE")

        cur = conn.cursor()
        cur.execute("BEGIN;")
        get_tx_status = getattr(conn, "get_transaction_status", None)
        if not callable(get_tx_status) or get_tx_status() != TRANSACTION_STATUS_INTRANS:
            raise RuntimeError("OCR_SETTLE_REQUIRES_ACTIVE_TRANSACTION")

        cur.execute("SET LOCAL ROLE service_role;")
        cur.execute(
            SETTLE_OCR_RPC_SQL,
            (
                payload.idempotency_key,
                payload.order_id,
                canonical_tenant_id,
                canonical_tenant_slug,
                payload.evidence_id,
                payload.resolved_amount_idr,
                payload.proof_sha256,
                payload.reference_number,
                payload.sender_bank,
                payload.model_used,
                payload.fallback_triggered,
                payload.confidence_score,
                payload.client_ip,
                payload.user_agent,
                authoritative_now.isoformat(),
            ),
        )
        row = cur.fetchone()
        raw_result = None
        if row is not None:
            if isinstance(row, Mapping):
                raw_result = row.get("result")
            else:
                raw_result = row[0]
        rpc_data = _decode_rpc_json_result(raw_result)
        http_status, body = map_ocr_rpc_result_to_http(rpc_data)
        if http_status == 200:
            conn.commit()
        else:
            conn.rollback()
        return http_status, body
    except Exception:
        if conn is not None and not getattr(conn, "closed", True):
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error("[OCR_AUTO_PAID_SETTLE] Authoritative RPC execution failed", exc_info=True)
        return 503, {
            "ok": False,
            "settled": False,
            "error": "SETTLEMENT_RPC_UNAVAILABLE",
            "code": "SETTLEMENT_RPC_UNAVAILABLE",
        }
    finally:
        if cur is not None:
            try:
                cur.close()
            except Exception:
                pass
        if conn is not None and not getattr(conn, "closed", True):
            try:
                conn.rollback()
                with conn.cursor() as reset_cur:
                    reset_cur.execute("RESET ROLE; RESET ALL;")
                conn.commit()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass
