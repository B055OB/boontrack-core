"""app/services/saas_billing_xendit_adapter.py

Thin Xendit Invoice adapter boundary exclusively for BoonTrack Shop SaaS Billing.

Design goals (Wave 1):
- Keeps legacy Xendit `/v2/invoices` HTTP endpoint/payload details isolated behind a
  single service boundary so future migration to Xendit Payment Sessions (`/sessions`)
  does not leak into business logic or routes.
- Enforces single-instrument `/v2/invoices` ONLY (zero `/qr_codes` calls, zero
  `payment_methods` / `available_qr_codes` restriction so QRIS & VA incl. BRI VA stay open).
- Strictly validates `invoice_url` (non-empty `https://` URL with host; zero synthetic URLs)
  and provider `expiry_date` / `expires_at` (`>= 24h` minus small clock-skew tolerance `<= 60s`).
- Never extends expired/short invoices locally.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

MIN_SAAS_INVOICE_DURATION_SECONDS = 86400
EXPIRY_CLOCK_SKEW_TOLERANCE_SECONDS = 60

_CONTROL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")


@dataclass(frozen=True)
class XenditInvoiceCreateResult:
    """Normalized outcome from creating a single Xendit SaaS Billing invoice."""

    ok: bool
    http_status: int
    local_status: str
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    provider_outcome: Optional[str] = None
    provider_invoice_id: Optional[str] = None
    external_id: Optional[str] = None
    invoice_url: Optional[str] = None
    expires_at: Optional[str] = None
    qr_string: Optional[str] = None
    qris_info: Optional[List[Dict[str, Any]]] = None
    is_definitive_4xx: bool = False


def get_xendit_api_url() -> str:
    return (os.environ.get("XENDIT_API_URL") or "https://api.xendit.co").rstrip("/")


def build_xendit_basic_auth_headers(api_key: str, *, include_json_content_type: bool = True) -> Dict[str, str]:
    basic_token = base64.b64encode(f"{api_key}:".encode("utf-8")).decode("ascii")
    headers: Dict[str, str] = {"Authorization": f"Basic {basic_token}"}
    if include_json_content_type:
        headers["Content-Type"] = "application/json"
    return headers


def validate_https_invoice_url(raw_url: Any) -> str:
    """Validates that provider invoice_url is a non-empty strict https:// URL with netloc."""
    if not isinstance(raw_url, str):
        raise ValueError("INVALID_INVOICE_URL")
    cleaned = raw_url.strip()
    if not cleaned or _CONTROL_OR_WS_RE.search(cleaned):
        raise ValueError("INVALID_INVOICE_URL")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc or not parsed.hostname:
        raise ValueError("INVALID_INVOICE_URL")
    return cleaned


def _parse_tz_aware_iso(raw: Any) -> Optional[datetime]:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def validate_provider_expires_at(
    raw_expiry: Any,
    *,
    reference_now: datetime,
    min_duration_seconds: int = MIN_SAAS_INVOICE_DURATION_SECONDS,
    clock_skew_tolerance_seconds: int = EXPIRY_CLOCK_SKEW_TOLERANCE_SECONDS,
) -> str:
    """Validates original provider expiry timestamp is >= 24h (within <=60s clock skew)."""
    if clock_skew_tolerance_seconds < 0 or clock_skew_tolerance_seconds > 60:
        raise ValueError("INVALID_CLOCK_SKEW_TOLERANCE")
    parsed_expiry = _parse_tz_aware_iso(raw_expiry)
    if parsed_expiry is None:
        raise ValueError("INVALID_INVOICE_EXPIRY")
    ref_utc = reference_now.replace(tzinfo=timezone.utc) if reference_now.tzinfo is None else reference_now.astimezone(timezone.utc)
    remaining_seconds = (parsed_expiry - ref_utc).total_seconds()
    min_required = max(MIN_SAAS_INVOICE_DURATION_SECONDS, int(min_duration_seconds)) - clock_skew_tolerance_seconds
    if remaining_seconds < min_required:
        raise ValueError("INVOICE_EXPIRY_TOO_SHORT")
    return str(raw_expiry).strip()


def _extract_qr_string(xendit_data: Dict[str, Any]) -> Optional[str]:
    for candidate in (
        xendit_data.get("qr_string"),
        xendit_data.get("qr_content"),
        xendit_data.get("qr_code"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    qr_codes = xendit_data.get("available_qr_codes")
    if isinstance(qr_codes, list):
        for entry in qr_codes:
            if not isinstance(entry, dict):
                continue
            for field in ("qr_string", "qr_content"):
                val = entry.get(field)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    return None


def build_single_invoice_payload(
    *,
    external_id: str,
    amount: int,
    invoice_duration_seconds: int,
    description: str,
    item_name: str,
    item_category: str,
    metadata: Dict[str, Any],
    customer_name: Optional[str] = None,
    formatted_phone: Optional[str] = None,
    customer_email: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds the Xendit /v2/invoices payload without restricting payment channels."""
    duration = max(MIN_SAAS_INVOICE_DURATION_SECONDS, int(invoice_duration_seconds))
    payload: Dict[str, Any] = {
        "external_id": external_id,
        "amount": int(amount),
        "currency": "IDR",
        "invoice_duration": duration,
        "description": description,
        "items": [
            {
                "name": item_name,
                "quantity": 1,
                "price": int(amount),
                "category": item_category,
            }
        ],
        "metadata": metadata,
    }
    if formatted_phone:
        customer_obj: Dict[str, Any] = {
            "given_names": customer_name or "Merchant",
            "mobile_number": formatted_phone,
        }
        if customer_email:
            customer_obj["email"] = customer_email
        payload["customer"] = customer_obj
    if customer_email:
        payload["payer_email"] = customer_email
    return payload


async def create_saas_xendit_invoice(
    *,
    api_key: str,
    payload: Dict[str, Any],
    expected_external_id: str,
    reference_now: datetime,
    min_duration_seconds: int = MIN_SAAS_INVOICE_DURATION_SECONDS,
    http_post: Callable[[str, Dict[str, str], Dict[str, Any]], Any],
) -> XenditInvoiceCreateResult:
    """Executes single POST /v2/invoices call and validates ID, HTTPS invoice_url, and expiry >= 24h."""
    endpoint = f"{get_xendit_api_url()}/v2/invoices"
    headers = build_xendit_basic_auth_headers(api_key, include_json_content_type=True)

    try:
        x_status, x_data = await http_post(endpoint, headers, payload)
    except Exception as fetch_err:
        return XenditInvoiceCreateResult(
            ok=False,
            http_status=0,
            local_status="PROVIDER_UNKNOWN",
            error_code="XENDIT_INVOICE_UNREACHABLE",
            error_message=str(fetch_err),
            provider_outcome="AMBIGUOUS_NETWORK_OR_TIMEOUT",
        )

    if x_status < 200 or x_status >= 300 or not isinstance(x_data, dict):
        err_code = str((x_data or {}).get("error_code") or (x_data or {}).get("error") or "XENDIT_INVOICE_FAILED")
        err_msg = str((x_data or {}).get("message") or "Gagal menerbitkan invoice Xendit.")
        is_definitive_4xx = (400 <= x_status < 500) and (x_status not in (408, 429))
        return XenditInvoiceCreateResult(
            ok=False,
            http_status=x_status,
            local_status="PROVIDER_FAILED" if is_definitive_4xx else "PROVIDER_UNKNOWN",
            error_code=err_code,
            error_message=err_msg,
            provider_outcome="DEFINITIVE_4XX" if is_definitive_4xx else "AMBIGUOUS_PROVIDER_ERROR",
            is_definitive_4xx=is_definitive_4xx,
        )

    provider_invoice_id = str(x_data.get("id") or "").strip()
    external_id = str(x_data.get("external_id") or expected_external_id).strip()
    if not provider_invoice_id:
        return XenditInvoiceCreateResult(
            ok=False,
            http_status=x_status,
            local_status="PROVIDER_UNKNOWN",
            error_code="XENDIT_INVALID_INVOICE_RESPONSE",
            error_message="Respons gateway Xendit tidak menyertakan provider invoice ID.",
            provider_outcome="AMBIGUOUS_2XX_MISSING_ID",
            external_id=external_id,
        )

    raw_invoice_url = x_data.get("invoice_url") if x_data.get("invoice_url") is not None else x_data.get("web_pay_url")
    try:
        invoice_url = validate_https_invoice_url(raw_invoice_url)
    except ValueError:
        return XenditInvoiceCreateResult(
            ok=False,
            http_status=x_status,
            local_status="PROVIDER_UNKNOWN",
            error_code="INVALID_INVOICE_URL",
            error_message="Respons gateway Xendit tidak menyertakan invoice_url HTTPS yang valid.",
            provider_outcome="AMBIGUOUS_2XX_INVALID_URL",
            provider_invoice_id=provider_invoice_id,
            external_id=external_id,
        )

    raw_expiry = x_data.get("expiry_date") if x_data.get("expiry_date") is not None else x_data.get("expires_at")
    try:
        expires_at = validate_provider_expires_at(
            raw_expiry,
            reference_now=reference_now,
            min_duration_seconds=min_duration_seconds,
        )
    except ValueError as exp_err:
        return XenditInvoiceCreateResult(
            ok=False,
            http_status=x_status,
            local_status="PROVIDER_UNKNOWN",
            error_code=str(exp_err) or "INVALID_INVOICE_EXPIRY",
            error_message="Waktu kedaluwarsa invoice dari Xendit tidak valid atau kurang dari 24 jam.",
            provider_outcome="AMBIGUOUS_2XX_INVALID_EXPIRY",
            provider_invoice_id=provider_invoice_id,
            external_id=external_id,
        )

    qris_info = x_data.get("available_qr_codes") if isinstance(x_data.get("available_qr_codes"), list) else None
    return XenditInvoiceCreateResult(
        ok=True,
        http_status=x_status,
        local_status="PENDING",
        provider_invoice_id=provider_invoice_id,
        external_id=external_id,
        invoice_url=invoice_url,
        expires_at=expires_at,
        qr_string=_extract_qr_string(x_data),
        qris_info=qris_info,
    )


async def lookup_saas_xendit_invoices_by_external_id(
    *,
    api_key: str,
    external_id: str,
    http_get: Callable[[str, Dict[str, str]], Any],
) -> Tuple[int, List[Dict[str, Any]], Optional[str]]:
    """Queries Xendit GET /v2/invoices?external_id=... for stuck invoice recovery."""
    endpoint = f"{get_xendit_api_url()}/v2/invoices?external_id={quote(external_id, safe='')}"
    headers = build_xendit_basic_auth_headers(api_key, include_json_content_type=False)
    try:
        x_status, x_body = await http_get(endpoint, headers)
    except Exception as err:
        return 0, [], str(err)
    if x_status < 200 or x_status >= 300:
        return x_status, [], f"HTTP_{x_status}"
    records = (
        x_body
        if isinstance(x_body, list)
        else ([x_body] if isinstance(x_body, dict) and x_body.get("id") else [])
    )
    return x_status, [r for r in records if isinstance(r, dict)], None
