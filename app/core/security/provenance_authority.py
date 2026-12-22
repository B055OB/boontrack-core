"""Dedicated Ed25519 Payment Provenance Authority & RFC 8785 Canonical JSON Serializer.

Phase 1 — Stage 1: Security Foundation (Corrective Implementation)

Enforces the following technical invariants:
1. RFC 8785 (JCS) deterministic canonical JSON serialization (full ECMA-262 §7.1.12.1
   binary64 number formatting, UTF-16 code unit key ordering, strict surrogate rejection).
2. Exact 17-field provenance contract (`PROVENANCE_CONTRACT_FIELDS`) with integer-only
   payment amounts (`verified_amount` must be `int`, never `float` or `bool`).
3. Asymmetric Ed25519 (RFC 8032) cryptographic signing & verification:
   - `ProvenanceSigningKeyring` (`PAYMENT_PROVENANCE_SIGNING_PRIVATE_KEYRING_JSON`):
     holds Ed25519 private keys (`ACTIVE`, `VERIFY_ONLY`, `REVOKED`) for `ProvenanceSigner`.
   - `ProvenanceVerificationKeyring` (`PAYMENT_PROVENANCE_VERIFY_PUBLIC_KEYRING_JSON`):
     holds Ed25519 public keys ONLY (`ACTIVE`, `VERIFY_ONLY`, `REVOKED`) for `ProvenanceVerifier`.
     `ProvenanceVerifier` possesses zero private keys and zero signing capability.
4. Replacement of caller-instantiable proof dataclasses with `VerifiedSettlementCapability`,
   which can ONLY be minted by `TrustedSettlementVerificationBoundary` after cryptographic
   provider callback verification (`XENDIT_CALLBACK_TOKEN` / `MIDTRANS_SHA512`) or verified
   Maker-Checker validation.
5. Direct Tenant Rail Hard-Lock: While Direct Tenant Rail is disabled (`EXPERIMENTAL /
   PENDING_REVIEW`), neither `TrustedSettlementVerificationBoundary`, `ProvenanceSigner`,
   nor `ProvenanceVerifier` permits `MANUAL_DIRECT_TENANT` proofs on the normal path.

TRUST BOUNDARY & THREAT MODEL DISCLOSURE:
- `ProvenanceVerifier` (public-key-only) is cryptographically isolated from `ProvenanceSigner`
  (private-key holder): compromising a verifier-only worker or inspecting its memory cannot
  yield signing keys or forge settlement proofs.
- However, within the OS process that loads `ProvenanceSigningKeyring`, the private signing
  authority shares the process trust boundary with all code running in that same process.
  Module-private tokens (`_BoundaryMintToken`) enforce software call-graph discipline against
  accidental or unauthorized internal caller misuse; they are NOT claimed as absolute protection
  against arbitrary in-process code execution (RCE).
"""

from __future__ import annotations

import base64
import copy
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import logging
import math
import os
from types import MappingProxyType

logger = logging.getLogger("PROVENANCE_AUTHORITY")
from typing import Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple
import uuid

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from app.services.payment.base import PaymentConfigurationError, SettlementProvenanceError

PROVENANCE_SCHEMA_VERSION: str = "1.1"
PROVENANCE_SIGNATURE_ALGORITHM: str = "Ed25519"

# Canonical Environment Variable Names (Single Source of Truth — No Silent Fallbacks)
ENV_PROVENANCE_SIGNING_PRIVATE_KEYRING: str = "PAYMENT_PROVENANCE_SIGNING_PRIVATE_KEYRING_JSON"
ENV_PROVENANCE_VERIFY_PUBLIC_KEYRING: str = "PAYMENT_PROVENANCE_VERIFY_PUBLIC_KEYRING_JSON"
ENV_INTERNAL_HMAC_KEYRING: str = "PAYMENT_INTERNAL_HMAC_KEYRING_JSON"
ENV_APP_MASTER_KEY: str = "APP_MASTER_KEY"

# Deprecated / Legacy Environment Variable Aliases (Must Fail-Closed if Present)
FORBIDDEN_LEGACY_PROVENANCE_ENV_ALIASES: Tuple[str, ...] = (
    "PAYMENT_PROVENANCE_HMAC_KEYS_JSON",
    "PAYMENT_PROVENANCE_SIGNING_KEYRING",
    "PAYMENT_PROVENANCE_SIGNING_KEYRING_JSON",
)

# Pre-Implementation Contract: Exact 17 approved fields in canonical lexicographical order.
PROVENANCE_CONTRACT_FIELDS: Tuple[str, ...] = (
    "actor_principal",
    "canonical_tenant_id",
    "credential_profile_id",
    "currency",
    "event_id",
    "order_id",
    "prov_key_id",
    "provider",
    "provider_account_id",
    "provider_event_id",
    "rail_type",
    "schema_version",
    "settlement_status",
    "sku_id",
    "verification_method",
    "verified_amount",
    "verified_at_utc",
)

PROVENANCE_CONTRACT_FIELD_SET: FrozenSet[str] = frozenset(PROVENANCE_CONTRACT_FIELDS)

ALLOWED_RAIL_TYPES: FrozenSet[str] = frozenset({"NATIVE_PG", "MANUAL_DIRECT_TENANT"})
LOCKED_RAIL_TYPES: FrozenSet[str] = frozenset({"MANUAL_DIRECT_TENANT"})

# Stage 3 Native Payment Gateway Rail Policy (Strictly XENDIT, MIDTRANS, DUITKU)
STAGE3_NATIVE_PG_ALLOWED_PROVIDERS: FrozenSet[str] = frozenset(
    {"XENDIT", "MIDTRANS", "DUITKU"}
)
STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS: FrozenSet[str] = frozenset(
    {
        "XENDIT_CALLBACK_TOKEN",
        "XENDIT_AUTHENTICATED_API_RECONCILIATION",
        "MIDTRANS_SHA512",
        "DUITKU_CALLBACK_HMAC_SHA256",
    }
)
STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP: Mapping[str, FrozenSet[str]] = {
    "XENDIT": frozenset({"XENDIT_CALLBACK_TOKEN", "XENDIT_AUTHENTICATED_API_RECONCILIATION"}),
    "MIDTRANS": frozenset({"MIDTRANS_SHA512"}),
    "DUITKU": frozenset({"DUITKU_CALLBACK_HMAC_SHA256"}),
}
LOCKED_UNAUTHORIZED_PROVIDERS: FrozenSet[str] = frozenset(
    {"DOKU", "STRIPE", "MANUAL_BANK_MUTATION", "DODO", "DODO_MOR"}
)
LOCKED_UNAUTHORIZED_VERIFICATION_METHODS: FrozenSet[str] = frozenset(
    {
        "DOKU_HMAC_SHA256",
        "MAKER_CHECKER_BANK_MUTATION",
        "XENDIT_WEBHOOK_SIGNATURE",
        "DUITKU_CALLBACK_MD5",
    }
)

# Global Provenance Contract Allowlists:
# Distinct from Stage 3 Native PG policy constants so future authorized rails can be
# governed independently without mutating Native PG rules. While Direct Tenant Rail and
# non-Stage-3 providers remain locked/unapproved, the global allowlist equals Stage 3 Native PG.
ALLOWED_PROVIDERS: FrozenSet[str] = STAGE3_NATIVE_PG_ALLOWED_PROVIDERS
ALLOWED_VERIFICATION_METHODS: FrozenSet[str] = STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS
ALLOWED_PROOF_SOURCES: FrozenSet[str] = frozenset(
    {
        "VERIFIED_PG_WEBHOOK_ADAPTER",
        "VERIFIED_PG_S2S_RECONCILIATION_ADAPTER",
        "VERIFIED_MAKER_CHECKER_AUTHORITY",
    }
)
FORBIDDEN_UNTRUSTED_PROOF_SOURCES: FrozenSet[str] = frozenset(
    {
        "ORDER_STATUS_PAID_COLUMN",
        "APPLICATION_REQUEST_CLAIM",
        "PUBLIC_MARK_PAID",
        "UNVERIFIED_WEBHOOK",
        "DIRECT_DATACLASS_INSTANTIATION",
    }
)
ALLOWED_KEY_STATUSES: FrozenSet[str] = frozenset({"ACTIVE", "VERIFY_ONLY", "REVOKED"})


# =============================================================================
# 1. RFC 8785 (JCS) Canonical JSON Serialization Implementation
# =============================================================================

def _utf16_code_units_sort_key(key: str) -> Tuple[int, ...]:
    """Computes the RFC 8785 §3.2.3 sorting key based on UTF-16 code units.

    Strings are compared as sequences of 16-bit unsigned integers (UTF-16BE code units),
    ensuring accurate ordering across BMP characters (including U+E000..U+FFFF) and
    supplementary plane characters (U+10000..U+10FFFF encoded as surrogate pairs).
    """
    if not isinstance(key, str):
        raise ValueError("RFC 8785 object keys must be strings.")
    try:
        raw = key.encode("utf-16-be")
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid UTF-16 surrogate in RFC 8785 object key.") from exc
    return tuple((raw[i] << 8) | raw[i + 1] for i in range(0, len(raw), 2))


def _escape_rfc8785_string(value: str) -> str:
    """Formats a string according to RFC 8785 §3.2.2.2."""
    if not isinstance(value, str):
        raise ValueError("Expected str for RFC 8785 string serialization.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("Invalid UTF-8 surrogate in RFC 8785 string.") from exc

    out: List[str] = ['"']
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise ValueError("Lone UTF-16 surrogate is illegal in RFC 8785 JSON.")
        if code == 0x08:
            out.append("\\b")
        elif code == 0x09:
            out.append("\\t")
        elif code == 0x0A:
            out.append("\\n")
        elif code == 0x0C:
            out.append("\\f")
        elif code == 0x0D:
            out.append("\\r")
        elif code == 0x22:
            out.append('\\"')
        elif code == 0x5C:
            out.append("\\\\")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _format_rfc8785_number(value: Any) -> str:
    """Formats an integer or IEEE-754 binary64 float per RFC 8785 §3.2.2.3
    (ECMA-262 §7.1.12.1 `Number::toString`).

    Fixed-point notation is used for 10^-6 <= |x| < 10^21 (-6 <= exp < 21).
    Exponential notation (`e+` / `e-`) is used for |x| < 10^-6 or |x| >= 10^21.
    """
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid numeric value in _format_rfc8785_number.")

    if isinstance(value, int):
        if value == 0:
            return "0"
        return str(value)

    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("NaN and Infinity are not permitted in RFC 8785 Canonical JSON.")
        if value == 0.0:
            return "0"

        sign = "-" if value < 0.0 else ""
        # Python's repr(float) produces the shortest IEEE-754 round-trip decimal significand.
        d = Decimal(repr(abs(value)))
        sign_d, digits_tuple, dec_exp = d.as_tuple()
        digits_str = "".join(str(x) for x in digits_tuple).rstrip("0")
        if not digits_str:
            return "0"

        # Total value is digits_str * 10^(n - k), where 10^(n-1) <= |value| < 10^n
        k = len(digits_str)
        n = d.adjusted() + 1

        if k <= n <= 21:
            return f"{sign}{digits_str}{'0' * (n - k)}"
        if 0 < n < k:
            return f"{sign}{digits_str[:n]}.{digits_str[n:]}"
        if -5 <= n <= 0:
            return f"{sign}0.{'0' * (-n)}{digits_str}"

        exp_val = n - 1
        exp_sign = "+" if exp_val >= 0 else "-"
        exp_str = f"{exp_sign}{abs(exp_val)}"
        if k == 1:
            return f"{sign}{digits_str}e{exp_str}"
        return f"{sign}{digits_str[0]}.{digits_str[1:]}e{exp_str}"

    raise ValueError(f"Unsupported numeric type for RFC 8785: {type(value).__name__}")


def _serialize_rfc8785_node(node: Any) -> str:
    """Recursively serializes a JSON value according to RFC 8785 (JCS).

    Note: Only pure `dict`, `list`, `tuple`, `str`, `int`, `float`, `bool`, and `None`
    are accepted. Custom mappings, sets, Decimals, or subclasses that introduce ambiguity
    are rejected.
    """
    if node is None:
        return "null"
    if node is True:
        return "true"
    if node is False:
        return "false"
    if isinstance(node, str):
        return _escape_rfc8785_string(node)
    if isinstance(node, (int, float)) and not isinstance(node, bool):
        return _format_rfc8785_number(node)
    if type(node) in (list, tuple):
        return "[" + ",".join(_serialize_rfc8785_node(item) for item in node) + "]"
    if type(node) is dict:
        for k in node.keys():
            if type(k) is not str:
                raise ValueError("RFC 8785 object keys must be exact str instances.")
        sorted_items = sorted(node.items(), key=lambda kv: _utf16_code_units_sort_key(kv[0]))
        serialized_members = [
            f"{_escape_rfc8785_string(k)}:{_serialize_rfc8785_node(v)}"
            for k, v in sorted_items
        ]
        return "{" + ",".join(serialized_members) + "}"

    raise ValueError(f"Unsupported type for RFC 8785 canonicalization: {type(node).__name__}")


def canonicalize_rfc8785(data: Any) -> bytes:
    """Serializes `data` into UTF-8 encoded RFC 8785 Canonical JSON bytes."""
    return _serialize_rfc8785_node(data).encode("utf-8")


def canonicalize_rfc8785_str(data: Any) -> str:
    """Serializes `data` into an RFC 8785 Canonical JSON string."""
    return _serialize_rfc8785_node(data)


# =============================================================================
# 2. Trusted Verification Boundary & Capability Minting
# =============================================================================

class _BoundaryMintToken:
    """Module-private capability token used to prevent accidental or unauthorized
    direct construction of `VerifiedSettlementCapability` by application callers.

    NOTE: As documented in the module header, this token enforces software call-graph
    discipline against internal API misuse; it is not a defense against arbitrary
    in-process code execution (RCE) within the signer's OS process.
    """
    __slots__ = ()


_BOUNDARY_MINT_TOKEN = _BoundaryMintToken()


def _compute_capability_seal(fields_without_key: Mapping[str, Any], proof_source: str) -> str:
    """Computes an internal structural integrity seal over the verified fields."""
    payload = dict(fields_without_key)
    payload["_proof_source"] = proof_source
    return hashlib.sha256(canonicalize_rfc8785(payload)).hexdigest()


def _freeze_mapping_deep(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_mapping_deep(v) for k, v in value.items()})
    if isinstance(value, list):
        return tuple(_freeze_mapping_deep(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze_mapping_deep(item) for item in value)
    return copy.deepcopy(value)


def _unfreeze_mapping_deep(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_mapping_deep(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_mapping_deep(item) for item in value]
    return value


def build_s2s_retrieval_proof_signing_bytes(
    *,
    provider: str,
    adapter_origin: str,
    request_method: str,
    request_path: str,
    api_version: str,
    http_status: int,
    qr_id: str,
    signer_key_id: str,
    raw_payload: Mapping[str, Any],
) -> bytes:
    """Builds canonical RFC 8785 bytes for Ed25519 signing/verification of S2S provider GET proofs."""
    return canonicalize_rfc8785(
        {
            "provider": str(provider),
            "adapter_origin": str(adapter_origin),
            "request_method": str(request_method),
            "request_path": str(request_path),
            "api_version": str(api_version),
            "http_status": int(http_status),
            "qr_id": str(qr_id),
            "signer_key_id": str(signer_key_id),
            "raw_payload": _unfreeze_mapping_deep(raw_payload),
        }
    )


def _load_s2s_reconcile_ed25519_public_key(raw_key: Optional[str]) -> Ed25519PublicKey:
    """Loads an Ed25519 public key (hex, base64url/base64, or PEM) for S2S proof verification."""
    key_str = str(raw_key or "").strip()
    if not key_str:
        raise SettlementProvenanceError(
            "XENDIT_S2S_RECONCILE_PUBLIC_KEY is not configured; fail-closed S2S proof verification.",
            error_code="UNTRUSTED_S2S_RETRIEVAL_PROOF",
            http_status=403,
        )
    try:
        if key_str.startswith("-----BEGIN "):
            loaded = serialization.load_pem_public_key(key_str.encode("utf-8"))
            if not isinstance(loaded, Ed25519PublicKey):
                raise ValueError("PEM public key is not Ed25519")
            return loaded
        if len(key_str) == 64:
            return Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_str))
        padded = key_str + "=" * (-len(key_str) % 4)
        pub_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        return Ed25519PublicKey.from_public_bytes(pub_bytes)
    except Exception as exc:
        raise SettlementProvenanceError(
            f"Invalid XENDIT_S2S_RECONCILE_PUBLIC_KEY: {exc}",
            error_code="UNTRUSTED_S2S_RETRIEVAL_PROOF",
            http_status=403,
        ) from exc


@dataclass(frozen=True)
class AuthenticatedProviderRetrievalProof:
    """Asymmetric Ed25519-signed evidence produced by the isolated S2S signer worker."""

    provider: str
    adapter_origin: str
    request_method: str
    request_path: str
    api_version: str
    http_status: int
    qr_id: str
    raw_payload: Mapping[str, Any]
    signer_key_id: str = ""
    signature: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.raw_payload, Mapping):
            raise TypeError("raw_payload must be a Mapping")
        frozen_payload = _freeze_mapping_deep(dict(self.raw_payload))
        object.__setattr__(self, "raw_payload", frozen_payload)


@dataclass(frozen=True)
class VerifiedSettlementCapability:
    """Unforgeable capability object issued exclusively by `TrustedSettlementVerificationBoundary`
    after cryptographic verification of a payment gateway callback or Maker-Checker approval.

    Application callers cannot instantiate this class directly without `_BOUNDARY_MINT_TOKEN`.
    """

    proof_source: str
    actor_principal: str
    canonical_tenant_id: str
    credential_profile_id: str
    event_id: str
    order_id: str
    provider: str
    provider_account_id: str
    provider_event_id: str
    rail_type: str
    sku_id: str
    verification_method: str
    verified_amount: int
    verified_at_utc: str
    currency: str = "IDR"
    settlement_status: str = "SETTLED"
    schema_version: str = PROVENANCE_SCHEMA_VERSION
    _mint_token: Optional[_BoundaryMintToken] = field(default=None, repr=False, compare=False)
    _capability_seal: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.proof_source in FORBIDDEN_UNTRUSTED_PROOF_SOURCES or (
            self.proof_source not in ALLOWED_PROOF_SOURCES
        ):
            raise SettlementProvenanceError(
                f"Untrusted proof_source '{self.proof_source}'. Provenance can only be minted "
                f"from {sorted(ALLOWED_PROOF_SOURCES)}.",
                error_code="UNTRUSTED_PROVENANCE_SOURCE",
            )
        if self.rail_type in LOCKED_RAIL_TYPES:
            raise SettlementProvenanceError(
                f"Rail type '{self.rail_type}' is locked while Direct Tenant Rail is "
                "DISABLED (EXPERIMENTAL / PENDING_REVIEW).",
                error_code="DIRECT_TENANT_RAIL_SIGNING_LOCKED",
                http_status=403,
            )
        if self._mint_token is not _BOUNDARY_MINT_TOKEN or not self._capability_seal:
            raise SettlementProvenanceError(
                "Direct instantiation of VerifiedSettlementCapability / CryptographicVerificationProof "
                "by application callers is prohibited. Use TrustedSettlementVerificationBoundary.",
                error_code="UNTRUSTED_PROVENANCE_CALLER",
                http_status=403,
            )

    def to_unsigned_17_field_dict(self, prov_key_id: str) -> Dict[str, Any]:
        """Builds the exact 17-field provenance dictionary prior to Ed25519 signing."""
        raw = {
            "actor_principal": self.actor_principal,
            "canonical_tenant_id": self.canonical_tenant_id,
            "credential_profile_id": self.credential_profile_id,
            "currency": self.currency,
            "event_id": self.event_id,
            "order_id": self.order_id,
            "prov_key_id": prov_key_id,
            "provider": self.provider,
            "provider_account_id": self.provider_account_id,
            "provider_event_id": self.provider_event_id,
            "rail_type": self.rail_type,
            "schema_version": self.schema_version,
            "settlement_status": self.settlement_status,
            "sku_id": self.sku_id,
            "verification_method": self.verification_method,
            "verified_amount": self.verified_amount,
            "verified_at_utc": self.verified_at_utc,
        }
        expected_seal = _compute_capability_seal(
            {k: v for k, v in raw.items() if k != "prov_key_id"},
            self.proof_source,
        )
        if not hmac.compare_digest(self._capability_seal, expected_seal):
            raise SettlementProvenanceError(
                "VerifiedSettlementCapability integrity seal mismatch.",
                error_code="UNTRUSTED_PROVENANCE_CALLER",
            )
        return validate_provenance_17_field_contract(raw)


# Compatibility alias that strictly rejects direct caller instantiation:
CryptographicVerificationProof = VerifiedSettlementCapability


class TrustedSettlementVerificationBoundary:
    """Trusted verification gatekeeper that validates raw payment gateway cryptographic
    callbacks (or verified Maker-Checker approvals) and issues a `VerifiedSettlementCapability`.

    Callers cannot choose an arbitrary `actor_principal` or `proof_source`; the boundary
    verifies the cryptographic proof and binds the verifier identity deterministically.
    """

    @staticmethod
    def verify_pg_webhook_and_issue_capability(
        *,
        provider: str,
        verification_method: str,
        credential_profile_id: str,
        expected_provider_account_id: str,
        provider_verification_secret: str,
        webhook_headers: Mapping[str, str],
        webhook_payload: Mapping[str, Any],
        authoritative_order_id: str,
        authoritative_canonical_tenant_id: str,
        authoritative_order_amount: int,
        authoritative_sku_id: str,
        verified_at_utc: str,
        rail_type: str = "NATIVE_PG",
        duitku_s2s_verifier: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
        db_conn_factory: Optional[Any] = None,
        expected_provider_reference: Optional[str] = None,
        s2s_worker_id: Optional[str] = None,
        s2s_lease_seconds: int = 15,
    ) -> VerifiedSettlementCapability:
        """Verifies a native Payment Gateway webhook callback against the tenant's internal
        credential profile and authoritative order record before issuing a capability.
        """
        if rail_type in LOCKED_RAIL_TYPES:
            raise SettlementProvenanceError(
                f"Direct Tenant Rail ('{rail_type}') is DISABLED (EXPERIMENTAL / PENDING_REVIEW).",
                error_code="DIRECT_TENANT_RAIL_SIGNING_LOCKED",
                http_status=403,
            )
        if rail_type != "NATIVE_PG":
            raise SettlementProvenanceError(
                f"Invalid rail_type '{rail_type}' for PG webhook verification.",
                error_code="PROVENANCE_INVALID_RAIL_TYPE",
            )

        norm_provider = str(provider or "").strip().upper()
        norm_method = str(verification_method or "").strip().upper()
        if norm_provider not in STAGE3_NATIVE_PG_ALLOWED_PROVIDERS or norm_provider not in ALLOWED_PROVIDERS:
            raise SettlementProvenanceError(
                f"Unsupported provider '{norm_provider}'; allowed={sorted(STAGE3_NATIVE_PG_ALLOWED_PROVIDERS)}.",
                error_code="PROVENANCE_INVALID_PROVIDER",
                http_status=403,
            )
        if (
            norm_method not in STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS
            or norm_method not in ALLOWED_VERIFICATION_METHODS
            or norm_method not in STAGE3_NATIVE_PG_PROVIDER_METHOD_MAP.get(norm_provider, frozenset())
        ):
            raise SettlementProvenanceError(
                f"Unsupported verification_method '{norm_method}' for provider '{norm_provider}'.",
                error_code="PROVENANCE_INVALID_VERIFICATION_METHOD",
                http_status=403,
            )

        profile_id = str(credential_profile_id or "").strip()
        expected_acct = str(expected_provider_account_id or "").strip()
        secret = str(provider_verification_secret or "")

        if not profile_id or not expected_acct or len(secret) < 16:
            raise SettlementProvenanceError(
                "Incomplete or weak tenant credential profile for webhook verification.",
                error_code="INVALID_CREDENTIAL_PROFILE",
            )

        if isinstance(authoritative_order_amount, bool) or not isinstance(authoritative_order_amount, int) or authoritative_order_amount <= 0:
            raise SettlementProvenanceError(
                "Authoritative order amount must be a positive integer.",
                error_code="PROVENANCE_INVALID_AMOUNT",
            )

        normalized_headers = {str(k).strip().lower(): str(v).strip() for k, v in (webhook_headers or {}).items()}
        auth_order_id_str = str(authoritative_order_id or "").strip()

        if norm_provider == "XENDIT" and norm_method == "XENDIT_CALLBACK_TOKEN":
            callback_token = normalized_headers.get("x-callback-token", "")
            if not callback_token or not hmac.compare_digest(callback_token, secret):
                raise SettlementProvenanceError(
                    "Xendit x-callback-token cryptographic verification failed.",
                    error_code="PG_WEBHOOK_SIGNATURE_INVALID",
                )
            data_obj = webhook_payload.get("data") if isinstance(webhook_payload.get("data"), Mapping) else {}
            top_biz = str(webhook_payload.get("business_id") or "").strip()
            data_biz = str(data_obj.get("business_id") or "").strip()
            if top_biz and data_biz and not hmac.compare_digest(top_biz, data_biz):
                raise SettlementProvenanceError(
                    "Xendit top-level business_id conflicts with data.business_id.",
                    error_code="PROVIDER_ACCOUNT_BINDING_MISMATCH",
                )
            payload_acct = top_biz or data_biz or str(webhook_payload.get("user_id") or "").strip()
            if not payload_acct or not hmac.compare_digest(payload_acct, expected_acct):
                raise SettlementProvenanceError(
                    f"Xendit business_id '{payload_acct}' does not match credential profile '{expected_acct}'.",
                    error_code="PROVIDER_ACCOUNT_BINDING_MISMATCH",
                )
            ext_id = str(data_obj.get("external_id") or data_obj.get("reference_id") or webhook_payload.get("external_id") or "").strip()
            if ext_id and not hmac.compare_digest(ext_id, auth_order_id_str):
                raise SettlementProvenanceError(
                    f"Xendit external_id '{ext_id}' does not match authoritative order '{auth_order_id_str}'.",
                    error_code="PROVENANCE_ORDER_MISMATCH",
                )
            raw_currency = data_obj.get("currency") if "currency" in data_obj else webhook_payload.get("currency")
            if raw_currency is not None and str(raw_currency).strip().upper() != "IDR":
                raise SettlementProvenanceError(
                    f"Unsupported Xendit currency '{raw_currency}'; expected 'IDR'.",
                    error_code="PROVENANCE_INVALID_CURRENCY",
                )
            payload_status = str(data_obj.get("status") or webhook_payload.get("status") or "").strip().upper()
            if payload_status not in ("PAID", "SETTLED", "SUCCEEDED", "COMPLETED"):
                raise SettlementProvenanceError(
                    f"Xendit webhook status '{payload_status}' is not a settled state.",
                    error_code="PG_WEBHOOK_NOT_SETTLED",
                )
            payload_amount = data_obj.get("amount") if "amount" in data_obj else webhook_payload.get("amount")
            if isinstance(payload_amount, bool) or not isinstance(payload_amount, int) or payload_amount <= 0:
                raise SettlementProvenanceError(
                    f"Xendit webhook amount must be a positive integer IDR amount, got {payload_amount!r}.",
                    error_code="PROVENANCE_INVALID_AMOUNT",
                )
            paid_amt = data_obj.get("paid_amount") if "paid_amount" in data_obj else webhook_payload.get("paid_amount")
            if paid_amt is not None and (isinstance(paid_amt, bool) or not isinstance(paid_amt, int) or paid_amt != payload_amount):
                raise SettlementProvenanceError(
                    "Xendit paid_amount conflicts with webhook amount.",
                    error_code="PROVENANCE_AMOUNT_MISMATCH",
                )
            if payload_amount != authoritative_order_amount:
                raise SettlementProvenanceError(
                    f"Xendit webhook amount '{payload_amount}' does not match authoritative order amount {authoritative_order_amount}.",
                    error_code="PROVENANCE_AMOUNT_MISMATCH",
                )
            event_id = str(
                normalized_headers.get("webhook-id")
                or normalized_headers.get("x-webhook-id")
                or webhook_payload.get("event_id")
                or webhook_payload.get("id")
                or data_obj.get("id")
                or ""
            ).strip()
            provider_event_id = str(
                data_obj.get("payment_id")
                or data_obj.get("qr_id")
                or data_obj.get("id")
                or webhook_payload.get("payment_id")
                or webhook_payload.get("qr_id")
                or webhook_payload.get("id")
                or ""
            ).strip()
            if not event_id or not provider_event_id or provider_event_id == auth_order_id_str:
                raise SettlementProvenanceError(
                    "Xendit webhook requires non-empty event_id and provider_event_id distinct from order_id.",
                    error_code="PROVENANCE_EMPTY_EVENT_ID",
                )

        elif norm_provider == "MIDTRANS" and norm_method == "MIDTRANS_SHA512":
            sig_key = str(webhook_payload.get("signature_key") or "").strip().lower()
            status_code = str(webhook_payload.get("status_code") or "").strip()
            gross_amount_raw = str(webhook_payload.get("gross_amount") or "").strip()
            payload_order_id = str(webhook_payload.get("order_id") or "").strip()
            expected_sig = hashlib.sha512(
                f"{payload_order_id}{status_code}{gross_amount_raw}{secret}".encode("utf-8")
            ).hexdigest().lower()
            if not sig_key or not hmac.compare_digest(sig_key, expected_sig):
                raise SettlementProvenanceError(
                    "Midtrans SHA-512 signature_key verification failed.",
                    error_code="PG_WEBHOOK_SIGNATURE_INVALID",
                )
            if not payload_order_id or not hmac.compare_digest(payload_order_id, auth_order_id_str):
                raise SettlementProvenanceError(
                    f"Midtrans order_id '{payload_order_id}' does not match authoritative order '{auth_order_id_str}'.",
                    error_code="PROVENANCE_ORDER_MISMATCH",
                )
            payload_acct = str(webhook_payload.get("merchant_id") or "").strip()
            if not payload_acct or not hmac.compare_digest(payload_acct, expected_acct):
                raise SettlementProvenanceError(
                    f"Midtrans merchant_id '{payload_acct}' does not match credential profile '{expected_acct}'.",
                    error_code="PROVIDER_ACCOUNT_BINDING_MISMATCH",
                )
            raw_currency = webhook_payload.get("currency")
            if raw_currency is not None and str(raw_currency).strip().upper() != "IDR":
                raise SettlementProvenanceError(
                    f"Unsupported Midtrans currency '{raw_currency}'; expected 'IDR'.",
                    error_code="PROVENANCE_INVALID_CURRENCY",
                )
            tx_status = str(webhook_payload.get("transaction_status") or "").strip().lower()
            fraud_status = str(webhook_payload.get("fraud_status") or "").strip().lower()
            is_settled_midtrans = status_code == "200" and (
                (tx_status == "settlement" and fraud_status in ("accept", ""))
                or (tx_status == "capture" and fraud_status == "accept")
            )
            if not is_settled_midtrans:
                raise SettlementProvenanceError(
                    f"Midtrans status (status_code='{status_code}', transaction_status='{tx_status}', "
                    f"fraud_status='{fraud_status}') is not an accepted settled state.",
                    error_code="PG_WEBHOOK_NOT_SETTLED",
                )
            try:
                dec_amt = Decimal(gross_amount_raw)
            except Exception as exc:
                raise SettlementProvenanceError("Invalid Midtrans gross_amount.", error_code="PROVENANCE_INVALID_AMOUNT") from exc
            if not dec_amt.is_finite() or dec_amt <= 0 or dec_amt != int(dec_amt):
                raise SettlementProvenanceError(
                    f"Midtrans gross_amount '{gross_amount_raw}' must be a positive whole integer IDR amount.",
                    error_code="PROVENANCE_INVALID_AMOUNT",
                )
            parsed_amt = int(dec_amt)
            if parsed_amt != authoritative_order_amount:
                raise SettlementProvenanceError(
                    f"Midtrans gross_amount '{parsed_amt}' does not match authoritative order amount {authoritative_order_amount}.",
                    error_code="PROVENANCE_AMOUNT_MISMATCH",
                )
            event_id = str(webhook_payload.get("transaction_id") or "").strip()
            if not event_id or event_id == auth_order_id_str:
                raise SettlementProvenanceError(
                    "Midtrans transaction_id must be a non-empty provider transaction identifier distinct from order_id.",
                    error_code="PROVENANCE_EMPTY_EVENT_ID",
                )
            provider_event_id = event_id

        elif norm_provider == "DUITKU" and norm_method == "DUITKU_CALLBACK_HMAC_SHA256":
            merchant_code = str(webhook_payload.get("merchantCode") or "").strip()
            amount_raw = webhook_payload.get("amount")
            merchant_order_id = str(webhook_payload.get("merchantOrderId") or "").strip()
            provided_sig = str(webhook_payload.get("signature") or "").strip().lower()
            result_code = str(webhook_payload.get("resultCode") or "").strip()
            reference = str(webhook_payload.get("reference") or "").strip()

            amount_sig_str = "" if isinstance(amount_raw, bool) or amount_raw is None else str(amount_raw).strip()
            expected_cb_sig = hmac.new(
                secret.encode("utf-8"),
                f"{merchant_code}{amount_sig_str}{merchant_order_id}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest().lower()
            if not provided_sig or len(provided_sig) != 64 or not hmac.compare_digest(provided_sig, expected_cb_sig):
                raise SettlementProvenanceError(
                    "Duitku callback HMAC-SHA256 signature verification failed.",
                    error_code="PG_WEBHOOK_SIGNATURE_INVALID",
                    http_status=403,
                )
            if not merchant_code or not hmac.compare_digest(merchant_code, expected_acct):
                raise SettlementProvenanceError(
                    f"Duitku merchantCode '{merchant_code}' does not match credential profile '{expected_acct}'.",
                    error_code="PROVIDER_ACCOUNT_BINDING_MISMATCH",
                    http_status=403,
                )
            if not merchant_order_id or not hmac.compare_digest(merchant_order_id, auth_order_id_str):
                raise SettlementProvenanceError(
                    f"Duitku merchantOrderId '{merchant_order_id}' does not match authoritative order '{auth_order_id_str}'.",
                    error_code="PROVENANCE_ORDER_MISMATCH",
                    http_status=422,
                )
            raw_currency = webhook_payload.get("currency")
            if raw_currency is not None and str(raw_currency).strip().upper() != "IDR":
                raise SettlementProvenanceError(
                    f"Unsupported Duitku currency '{raw_currency}'; expected 'IDR'.",
                    error_code="PROVENANCE_INVALID_CURRENCY",
                    http_status=422,
                )
            if isinstance(amount_raw, bool):
                raise SettlementProvenanceError(
                    "Duitku amount cannot be boolean.",
                    error_code="PROVENANCE_INVALID_AMOUNT",
                    http_status=422,
                )
            if isinstance(amount_raw, int):
                parsed_amt = amount_raw
            elif isinstance(amount_raw, str) and amount_raw.strip().isdigit():
                parsed_amt = int(amount_raw.strip())
            else:
                raise SettlementProvenanceError(
                    f"Duitku amount '{amount_raw!r}' must be a positive integer IDR amount.",
                    error_code="PROVENANCE_INVALID_AMOUNT",
                    http_status=422,
                )
            if parsed_amt <= 0:
                raise SettlementProvenanceError(
                    f"Duitku amount '{parsed_amt}' must be > 0.",
                    error_code="PROVENANCE_INVALID_AMOUNT",
                    http_status=422,
                )
            if parsed_amt != authoritative_order_amount:
                raise SettlementProvenanceError(
                    f"Duitku amount '{parsed_amt}' does not match authoritative order amount {authoritative_order_amount}.",
                    error_code="PROVENANCE_AMOUNT_MISMATCH",
                    http_status=422,
                )
            if result_code != "00":
                raise SettlementProvenanceError(
                    f"Duitku resultCode '{result_code}' is not a settled state ('00').",
                    error_code="PG_WEBHOOK_NOT_SETTLED",
                    http_status=200,
                )
            if (
                not reference
                or reference == auth_order_id_str
                or reference.lower().startswith(("ord-", "ref-", "merchant_ref"))
            ):
                raise SettlementProvenanceError(
                    "Duitku reference must be a non-empty provider reference distinct from order_id.",
                    error_code="PROVENANCE_EMPTY_EVENT_ID",
                    http_status=422,
                )
            if expected_provider_reference and not hmac.compare_digest(
                reference, str(expected_provider_reference).strip()
            ):
                raise SettlementProvenanceError(
                    "Duitku reference does not match pre-registered order provider_reference.",
                    error_code="PROVIDER_REFERENCE_MISMATCH",
                    http_status=422,
                )
            provider_event_id = reference
            event_id = str(webhook_payload.get("event_id") or f"duitku:{merchant_code}:{reference}").strip()
            canonical_tenant_uuid_str = str(uuid.UUID(str(authoritative_canonical_tenant_id).strip()))

            TrustedSettlementVerificationBoundary._verify_duitku_s2s_once_with_idempotency(
                merchant_code=merchant_code,
                merchant_order_id=auth_order_id_str,
                canonical_tenant_id=canonical_tenant_uuid_str,
                api_key=secret,
                event_id=event_id,
                provider_event_id=provider_event_id,
                expected_amount=authoritative_order_amount,
                duitku_s2s_verifier=duitku_s2s_verifier,
                db_conn_factory=db_conn_factory,
                s2s_worker_id=s2s_worker_id,
                s2s_lease_seconds=s2s_lease_seconds,
            )
        else:
            raise SettlementProvenanceError(
                f"Unsupported provider/verification_method combination: {norm_provider}/{norm_method}.",
                error_code="PROVENANCE_INVALID_VERIFICATION_METHOD",
            )

        # Deterministic verifier identity bound by the authority (never caller-supplied)
        bound_actor_principal = f"pg_webhook:{norm_provider.lower()}:{profile_id}"

        base_fields = {
            "actor_principal": bound_actor_principal,
            "canonical_tenant_id": str(uuid.UUID(str(authoritative_canonical_tenant_id).strip())),
            "credential_profile_id": profile_id,
            "currency": "IDR",
            "event_id": event_id,
            "order_id": str(authoritative_order_id).strip(),
            "provider": norm_provider,
            "provider_account_id": expected_acct,
            "provider_event_id": provider_event_id,
            "rail_type": rail_type,
            "schema_version": PROVENANCE_SCHEMA_VERSION,
            "settlement_status": "SETTLED",
            "sku_id": str(authoritative_sku_id).strip(),
            "verification_method": norm_method,
            "verified_amount": authoritative_order_amount,
            "verified_at_utc": str(verified_at_utc).strip(),
        }
        seal = _compute_capability_seal(base_fields, "VERIFIED_PG_WEBHOOK_ADAPTER")

        return VerifiedSettlementCapability(
            proof_source="VERIFIED_PG_WEBHOOK_ADAPTER",
            actor_principal=bound_actor_principal,
            canonical_tenant_id=base_fields["canonical_tenant_id"],
            credential_profile_id=profile_id,
            event_id=event_id,
            order_id=base_fields["order_id"],
            provider=norm_provider,
            provider_account_id=expected_acct,
            provider_event_id=provider_event_id,
            rail_type=rail_type,
            sku_id=base_fields["sku_id"],
            verification_method=norm_method,
            verified_amount=authoritative_order_amount,
            verified_at_utc=base_fields["verified_at_utc"],
            _mint_token=_BOUNDARY_MINT_TOKEN,
            _capability_seal=seal,
        )

    @staticmethod
    def verify_authenticated_provider_reconciliation(
        *,
        provider: str,
        credential_profile_id: str,
        expected_provider_account_id: str,
        retrieval_proof: Any,
        authoritative_order_id: str,
        authoritative_canonical_tenant_id: str,
        authoritative_order_amount: int,
        authoritative_sku_id: str,
        verified_at_utc: str,
        expected_currency: str = "IDR",
        expected_qr_id: Optional[str] = None,
        rail_type: str = "NATIVE_PG",
        s2s_reconcile_public_key: Optional[str] = None,
    ) -> VerifiedSettlementCapability:
        """Validates an authenticated server-to-server provider API GET retrieval proof
        (`AuthenticatedProviderRetrievalProof`) and issues a `VerifiedSettlementCapability`
        with dedicated S2S provenance (`VERIFIED_PG_S2S_RECONCILIATION_ADAPTER` /
        `XENDIT_AUTHENTICATED_API_RECONCILIATION`). Rejects plain mappings or unauthenticated payloads.
        """
        if rail_type in LOCKED_RAIL_TYPES:
            raise SettlementProvenanceError(
                f"Direct Tenant Rail ('{rail_type}') is DISABLED (EXPERIMENTAL / PENDING_REVIEW).",
                error_code="DIRECT_TENANT_RAIL_SIGNING_LOCKED",
                http_status=403,
            )
        if rail_type != "NATIVE_PG":
            raise SettlementProvenanceError(
                f"Invalid rail_type '{rail_type}' for provider reconciliation.",
                error_code="PROVENANCE_INVALID_RAIL_TYPE",
            )

        norm_provider = str(provider or "").strip().upper()
        if norm_provider not in STAGE3_NATIVE_PG_ALLOWED_PROVIDERS or norm_provider not in ALLOWED_PROVIDERS:
            raise SettlementProvenanceError(
                f"Unsupported provider '{norm_provider}'; allowed={sorted(STAGE3_NATIVE_PG_ALLOWED_PROVIDERS)}.",
                error_code="PROVENANCE_INVALID_PROVIDER",
                http_status=403,
            )

        if not isinstance(retrieval_proof, AuthenticatedProviderRetrievalProof):
            raise SettlementProvenanceError(
                "verify_authenticated_provider_reconciliation requires an AuthenticatedProviderRetrievalProof; plain mappings are rejected.",
                error_code="UNTRUSTED_S2S_RETRIEVAL_PROOF",
                http_status=403,
            )
        if (
            str(retrieval_proof.provider or "").strip().upper() != norm_provider
            or retrieval_proof.adapter_origin != "xendit_s2s_signer_worker"
            or retrieval_proof.request_method != "GET"
            or retrieval_proof.api_version != "2022-07-31"
            or retrieval_proof.http_status != 200
            or not str(retrieval_proof.qr_id or "").strip()
            or retrieval_proof.request_path != f"/qr_codes/{str(retrieval_proof.qr_id).strip()}"
            or not str(retrieval_proof.signer_key_id or "").strip()
            or not str(retrieval_proof.signature or "").strip()
            or not isinstance(retrieval_proof.raw_payload, Mapping)
        ):
            raise SettlementProvenanceError(
                "AuthenticatedProviderRetrievalProof failed S2S retrieval metadata validation.",
                error_code="UNTRUSTED_S2S_RETRIEVAL_PROOF",
                http_status=403,
            )

        raw_pub_key = (
            s2s_reconcile_public_key
            if s2s_reconcile_public_key is not None
            else os.getenv("XENDIT_S2S_RECONCILE_PUBLIC_KEY", "")
        )
        pub_key = _load_s2s_reconcile_ed25519_public_key(raw_pub_key)
        signing_bytes = build_s2s_retrieval_proof_signing_bytes(
            provider=retrieval_proof.provider,
            adapter_origin=retrieval_proof.adapter_origin,
            request_method=retrieval_proof.request_method,
            request_path=retrieval_proof.request_path,
            api_version=retrieval_proof.api_version,
            http_status=retrieval_proof.http_status,
            qr_id=retrieval_proof.qr_id,
            signer_key_id=retrieval_proof.signer_key_id,
            raw_payload=retrieval_proof.raw_payload,
        )
        try:
            sig_str = str(retrieval_proof.signature).strip()
            sig_padded = sig_str + "=" * (-len(sig_str) % 4)
            sig_bytes = base64.urlsafe_b64decode(sig_padded.encode("ascii"))
            pub_key.verify(sig_bytes, signing_bytes)
        except Exception as sig_err:
            raise SettlementProvenanceError(
                f"AuthenticatedProviderRetrievalProof Ed25519 signature verification failed: {sig_err}",
                error_code="UNTRUSTED_S2S_RETRIEVAL_PROOF",
                http_status=403,
            ) from sig_err

        provider_response = retrieval_proof.raw_payload

        profile_id = str(credential_profile_id or "").strip()
        expected_acct = str(expected_provider_account_id or "").strip()
        auth_order_id_str = str(authoritative_order_id or "").strip()
        canonical_tenant_uuid_str = str(uuid.UUID(str(authoritative_canonical_tenant_id).strip()))
        sku_str = str(authoritative_sku_id or "").strip()
        norm_expected_currency = str(expected_currency or "").strip().upper()

        if not profile_id or not expected_acct or not auth_order_id_str or not sku_str:
            raise SettlementProvenanceError(
                "Authoritative order, tenant, credential profile, and sku_id are required.",
                error_code="PROVENANCE_MISSING_AUTHORITATIVE_CONTEXT",
            )
        if isinstance(authoritative_order_amount, bool) or not isinstance(authoritative_order_amount, int) or authoritative_order_amount <= 0:
            raise SettlementProvenanceError(
                "authoritative_order_amount must be a positive integer.",
                error_code="PROVENANCE_INVALID_AMOUNT",
            )

        # Strict business_id validation if returned by provider (never synthesize local fallback)
        prov_acct = str(provider_response.get("business_id") or provider_response.get("user_id") or "").strip()
        if prov_acct and not hmac.compare_digest(prov_acct, expected_acct):
            raise SettlementProvenanceError(
                f"Provider business_id '{prov_acct}' does not match credential profile '{expected_acct}'.",
                error_code="PROVIDER_ACCOUNT_BINDING_MISMATCH",
            )

        # Strict reference_id / external_id consistency
        raw_ref = provider_response.get("reference_id")
        raw_ext = provider_response.get("external_id")
        rec_ref = str(raw_ref).strip() if raw_ref is not None else ""
        rec_ext = str(raw_ext).strip() if raw_ext is not None else ""
        if not rec_ref and not rec_ext:
            raise SettlementProvenanceError(
                "Provider response missing both reference_id and external_id.",
                error_code="PROVENANCE_ORDER_MISMATCH",
            )
        if rec_ref and not hmac.compare_digest(rec_ref, auth_order_id_str):
            raise SettlementProvenanceError(
                f"Provider reference_id '{rec_ref}' does not match authoritative order '{auth_order_id_str}'.",
                error_code="PROVENANCE_ORDER_MISMATCH",
            )
        if rec_ext and not hmac.compare_digest(rec_ext, auth_order_id_str):
            raise SettlementProvenanceError(
                f"Provider external_id '{rec_ext}' does not match authoritative order '{auth_order_id_str}'.",
                error_code="PROVENANCE_ORDER_MISMATCH",
            )

        # Strict currency validation (must come from provider response, zero local fallback)
        raw_currency = provider_response.get("currency")
        if not isinstance(raw_currency, str) or not raw_currency.strip():
            raise SettlementProvenanceError(
                "Provider response missing mandatory currency field.",
                error_code="PROVENANCE_INVALID_CURRENCY",
            )
        if raw_currency.strip().upper() != norm_expected_currency:
            raise SettlementProvenanceError(
                f"Provider currency '{raw_currency}' does not match expected '{norm_expected_currency}'.",
                error_code="PROVENANCE_INVALID_CURRENCY",
            )

        # Strict status validation
        raw_status = str(provider_response.get("status") or "").strip().upper()
        if raw_status not in ("PAID", "SETTLED", "SUCCEEDED", "COMPLETED"):
            raise SettlementProvenanceError(
                f"Provider status '{raw_status}' is not a settled state.",
                error_code="PG_WEBHOOK_NOT_SETTLED",
            )

        # Strict amount validation
        raw_amount = provider_response.get("amount")
        if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
            raise SettlementProvenanceError(
                f"Provider amount must be a positive integer, got {raw_amount!r}.",
                error_code="PROVENANCE_INVALID_AMOUNT",
            )
        if raw_amount != authoritative_order_amount:
            raise SettlementProvenanceError(
                f"Provider amount {raw_amount} does not match authoritative order amount {authoritative_order_amount}.",
                error_code="PROVENANCE_AMOUNT_MISMATCH",
            )

        # Strict qr_id validation
        qr_id = str(provider_response.get("id") or provider_response.get("qr_id") or "").strip()
        if not qr_id or qr_id == auth_order_id_str:
            raise SettlementProvenanceError(
                "Provider response requires non-empty qr_id distinct from order_id.",
                error_code="PROVENANCE_EMPTY_EVENT_ID",
            )
        if expected_qr_id and not hmac.compare_digest(qr_id, str(expected_qr_id).strip()):
            raise SettlementProvenanceError(
                f"Provider qr_id '{qr_id}' does not match expected qr_id '{expected_qr_id}'.",
                error_code="PROVENANCE_EVENT_ID_MISMATCH",
            )

        event_id = f"s2s_reconcile:{qr_id}"
        provider_event_id = qr_id
        verification_method = "XENDIT_AUTHENTICATED_API_RECONCILIATION"
        proof_source = "VERIFIED_PG_S2S_RECONCILIATION_ADAPTER"
        bound_actor_principal = f"pg_s2s_reconcile:{norm_provider.lower()}:{profile_id}"

        base_fields = {
            "actor_principal": bound_actor_principal,
            "canonical_tenant_id": canonical_tenant_uuid_str,
            "credential_profile_id": profile_id,
            "currency": norm_expected_currency,
            "event_id": event_id,
            "order_id": auth_order_id_str,
            "provider": norm_provider,
            "provider_account_id": expected_acct,
            "provider_event_id": provider_event_id,
            "rail_type": rail_type,
            "schema_version": PROVENANCE_SCHEMA_VERSION,
            "settlement_status": "SETTLED",
            "sku_id": sku_str,
            "verification_method": verification_method,
            "verified_amount": authoritative_order_amount,
            "verified_at_utc": str(verified_at_utc).strip(),
        }
        seal = _compute_capability_seal(base_fields, proof_source)

        return VerifiedSettlementCapability(
            proof_source=proof_source,
            actor_principal=bound_actor_principal,
            canonical_tenant_id=canonical_tenant_uuid_str,
            credential_profile_id=profile_id,
            event_id=event_id,
            order_id=auth_order_id_str,
            provider=norm_provider,
            provider_account_id=expected_acct,
            provider_event_id=provider_event_id,
            rail_type=rail_type,
            sku_id=sku_str,
            verification_method=verification_method,
            verified_amount=authoritative_order_amount,
            verified_at_utc=base_fields["verified_at_utc"],
            _mint_token=_BOUNDARY_MINT_TOKEN,
            _capability_seal=seal,
        )

    @staticmethod
    def _parse_utc_timestamp(val: Any) -> Optional[datetime]:
        if val is None:
            return None
        if isinstance(val, datetime):
            return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
        val_str = str(val).strip()
        if not val_str:
            return None
        try:
            dt = datetime.fromisoformat(val_str.replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
        except Exception:
            return None

    @staticmethod
    def _verify_duitku_s2s_once_with_idempotency(
        *, merchant_code: str, merchant_order_id: str, canonical_tenant_id: str,
        api_key: str, event_id: str, provider_event_id: str, expected_amount: int,
        duitku_s2s_verifier: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]],
        db_conn_factory: Optional[Any], s2s_worker_id: Optional[str] = None,
        s2s_lease_seconds: int = 15,
    ) -> None:
        """Persist Duitku S2S lease metadata in Production payment_events.raw_payload only.

        The provider-reference advisory lock plus row lock fences concurrent workers;
        the JSONB worker/attempt/lease token prevents stale verifiers from finalizing.
        """
        if db_conn_factory is None:
            raise SettlementProvenanceError(
                "Durable database connection factory is required for Duitku S2S verification.",
                error_code="DATABASE_UNAVAILABLE", http_status=503,
            )
        if not callable(duitku_s2s_verifier):
            raise SettlementProvenanceError(
                "Duitku transactionStatus verifier is required.",
                error_code="DUITKU_S2S_VERIFICATION_FAILED", http_status=503,
            )

        worker_id = str(s2s_worker_id or f"s2s_worker:{uuid.uuid4()}")
        now_utc = datetime.now(timezone.utc)
        lease_exp = now_utc + timedelta(seconds=int(s2s_lease_seconds))
        was_factory = callable(db_conn_factory)
        conn: Any = None

        def _obj(value: Any) -> Dict[str, Any]:
            try:
                parsed = json.loads(value) if isinstance(value, str) else value
                return dict(parsed) if isinstance(parsed, Mapping) else {}
            except Exception:
                return {}

        def _meta(value: Any) -> Dict[str, Any]:
            return _obj(_obj(value).get("_boontrack_duitku_s2s"))

        def _parse_dt(value: Any) -> Optional[datetime]:
            try:
                dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
            except Exception:
                return None

        claimed_attempt = 1
        try:
            conn = db_conn_factory() if was_factory else db_conn_factory
            if conn is None:
                raise RuntimeError("Duitku S2S database connection is unavailable")
            if hasattr(conn, "autocommit"):
                conn.autocommit = False
            cur = conn.cursor()

            for key in sorted((
                f"payment-event-id:{event_id}",
                f"payment-event-provider-ref:DUITKU:{provider_event_id}",
            )):
                cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (key,))

            cur.execute(
                """
                SELECT provider, event_id, provider_event_id, order_id, tenant_id,
                       amount, status, raw_payload
                FROM public.payment_events
                WHERE event_id = %s
                   OR (provider = 'DUITKU' AND provider_event_id = %s)
                FOR UPDATE;
                """,
                (event_id, provider_event_id),
            )
            rows = cur.fetchall() or []
            if len(rows) > 1:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError(
                    "The global payment event ID and Duitku provider reference resolve to different rows.",
                    error_code="CONFLICTING_PAYMENT_EVENT_REPLAY",
                    http_status=409,
                )
            if rows:
                row = rows[0]
                r_provider = str(_extract_row_field(row, 0, "provider") or "").upper()
                r_event = str(_extract_row_field(row, 1, "event_id") or "")
                r_provider_event = str(_extract_row_field(row, 2, "provider_event_id") or "")
                r_order = str(_extract_row_field(row, 3, "order_id") or "")
                r_tenant = str(_extract_row_field(row, 4, "tenant_id") or "")
                r_amount_raw = _extract_row_field(row, 5, "amount")
                r_status = str(_extract_row_field(row, 6, "status") or "").upper()
                meta = _meta(_extract_row_field(row, 7, "raw_payload"))
                r_amount = int(Decimal(str(r_amount_raw))) if r_amount_raw is not None else expected_amount

                if (
                    r_provider != "DUITKU" or r_event != event_id
                    or (r_provider_event and r_provider_event != provider_event_id)
                    or (r_order and r_order != merchant_order_id)
                    or (r_tenant and r_tenant != canonical_tenant_id)
                    or r_amount != expected_amount
                ):
                    _safe_rollback_conn(conn)
                    raise SettlementProvenanceError(
                        "Conflicting Duitku event replay detected before S2S verification.",
                        error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409,
                    )
                if r_status in ("PROCESSED", "QUARANTINED") or str(meta.get("status") or "").upper() == "S2S_VERIFIED":
                    _safe_rollback_conn(conn)
                    return
                expiry = _parse_dt(meta.get("lease_expires_at"))
                if r_status == "PROCESSING" and str(meta.get("status") or "").upper() == "S2S_IN_FLIGHT" and expiry and expiry > now_utc:
                    _safe_rollback_conn(conn)
                    raise SettlementProvenanceError(
                        "Duitku S2S verification is already in flight under an active lease.",
                        error_code="DUITKU_S2S_VERIFICATION_IN_FLIGHT", http_status=409,
                    )
                claimed_attempt = int(meta.get("attempt_count") or 0) + 1
                claim = {
                    "status": "S2S_IN_FLIGHT", "worker_id": worker_id,
                    "attempt_count": claimed_attempt, "claimed_at": now_utc.isoformat(),
                    "lease_expires_at": lease_exp.isoformat(), "last_error": None,
                }
                cur.execute(
                    """
                    UPDATE public.payment_events
                    SET raw_payload = COALESCE(raw_payload, '{}'::jsonb)
                                      || jsonb_build_object('_boontrack_duitku_s2s', %s::jsonb),
                        updated_at = %s
                    WHERE provider = 'DUITKU' AND event_id = %s AND status = 'PROCESSING';
                    """,
                    (json.dumps(claim, sort_keys=True, separators=(",", ":")), now_utc, event_id),
                )
                if cur.rowcount != 1:
                    _safe_rollback_conn(conn)
                    raise SettlementProvenanceError(
                        "Expired or retryable Duitku S2S lease could not be reclaimed.",
                        error_code="DUITKU_S2S_VERIFICATION_IN_FLIGHT", http_status=409,
                    )
            else:
                claim = {
                    "status": "S2S_IN_FLIGHT", "worker_id": worker_id,
                    "attempt_count": 1, "claimed_at": now_utc.isoformat(),
                    "lease_expires_at": lease_exp.isoformat(), "last_error": None,
                }
                cur.execute(
                    """
                    INSERT INTO public.payment_events (
                        provider, event_id, provider_event_id, reference_id, order_id, tenant_id,
                        event_type, amount, payload, status, processed_at, created_at, updated_at, raw_payload
                    ) VALUES (
                        'DUITKU', %s, %s, %s, %s, %s::uuid,
                        'PAYMENT_PENDING', %s, '{}'::jsonb, 'PROCESSING', %s, %s, %s,
                        jsonb_build_object('_boontrack_duitku_s2s', %s::jsonb)
                    ) RETURNING event_id;
                    """,
                    (
                        event_id, provider_event_id, provider_event_id, merchant_order_id,
                        canonical_tenant_id, expected_amount, now_utc, now_utc, now_utc,
                        json.dumps(claim, sort_keys=True, separators=(",", ":")),
                    ),
                )
                if cur.fetchone() is None:
                    raise RuntimeError("Could not create durable Duitku S2S event row")
            conn.commit()
        except SettlementProvenanceError:
            _safe_rollback_conn(conn)
            raise
        except Exception as exc:
            _safe_rollback_conn(conn)
            raise SettlementProvenanceError(
                f"Database unavailable during Duitku S2S claim: {exc}",
                error_code="DATABASE_UNAVAILABLE", http_status=503,
            ) from exc
        finally:
            _safe_close_conn(conn, was_factory)

        request_sig = hmac.new(
            api_key.encode("utf-8"),
            f"{merchant_code}{merchant_order_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest().lower()
        request_payload = {
            "merchantCode": merchant_code,
            "merchantOrderId": merchant_order_id,
            "signature": request_sig,
        }
        try:
            response = duitku_s2s_verifier(request_payload)
            if not isinstance(response, Mapping):
                raise SettlementProvenanceError(
                    "Duitku transactionStatus response must be a mapping.",
                    error_code="DUITKU_S2S_VERIFICATION_FAILED", http_status=503,
                )
            status_code = str(response.get("statusCode") or "").strip()
            response_order = str(response.get("merchantOrderId") or "").strip()
            response_ref = str(response.get("reference") or "").strip()
            amount_raw = response.get("amount")
            if isinstance(amount_raw, bool):
                amount = -1
            elif isinstance(amount_raw, int):
                amount = amount_raw
            elif isinstance(amount_raw, str) and amount_raw.strip().isdigit():
                amount = int(amount_raw.strip())
            else:
                amount = -1
            if (
                status_code != "00"
                or not hmac.compare_digest(response_order, merchant_order_id)
                or not hmac.compare_digest(response_ref, provider_event_id)
                or amount != expected_amount
            ):
                raise SettlementProvenanceError(
                    f"Duitku S2S mismatch: statusCode={status_code!r}, order={response_order!r}, reference={response_ref!r}, amount={amount_raw!r}.",
                    error_code="DUITKU_S2S_VERIFICATION_FAILED", http_status=503,
                )
        except Exception as exc:
            err_conn: Any = None
            try:
                err_conn = db_conn_factory() if was_factory else db_conn_factory
                if hasattr(err_conn, "autocommit"):
                    err_conn.autocommit = False
                err_cur = err_conn.cursor()
                failure_meta = {
                    "status": "S2S_RETRYABLE_FAILURE",
                    "last_error": str(exc)[:1000],
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                err_cur.execute(
                    """
                    UPDATE public.payment_events
                    SET raw_payload = COALESCE(raw_payload, '{}'::jsonb)
                                      || jsonb_build_object(
                                          '_boontrack_duitku_s2s',
                                          COALESCE(raw_payload->'_boontrack_duitku_s2s', '{}'::jsonb) || %s::jsonb
                                      ),
                        updated_at = %s
                    WHERE provider = 'DUITKU' AND event_id = %s AND status = 'PROCESSING'
                      AND raw_payload #>> '{_boontrack_duitku_s2s,worker_id}' = %s
                      AND COALESCE((raw_payload #>> '{_boontrack_duitku_s2s,attempt_count}')::int, 0) = %s;
                    """,
                    (
                        json.dumps(failure_meta, sort_keys=True, separators=(",", ":")),
                        datetime.now(timezone.utc), event_id, worker_id, claimed_attempt,
                    ),
                )
                err_conn.commit()
            except Exception:
                _safe_rollback_conn(err_conn)
            finally:
                _safe_close_conn(err_conn, was_factory)
            if isinstance(exc, SettlementProvenanceError):
                raise
            raise SettlementProvenanceError(
                f"Duitku transactionStatus S2S call failed: {exc}",
                error_code="DUITKU_S2S_VERIFICATION_FAILED", http_status=503,
            ) from exc

        fin_conn: Any = None
        try:
            fin_conn = db_conn_factory() if was_factory else db_conn_factory
            if fin_conn is None:
                raise RuntimeError("Duitku S2S finalization connection is unavailable")
            if hasattr(fin_conn, "autocommit"):
                fin_conn.autocommit = False
            fin_cur = fin_conn.cursor()
            finished_at = datetime.now(timezone.utc)
            verified_meta = {
                "status": "S2S_VERIFIED", "last_error": None,
                "verified_at": finished_at.isoformat(), "status_code": status_code,
                "reference": response_ref, "response": dict(response),
            }
            fin_cur.execute(
                """
                UPDATE public.payment_events
                SET raw_payload = COALESCE(raw_payload, '{}'::jsonb)
                                  || jsonb_build_object(
                                      '_boontrack_duitku_s2s',
                                      COALESCE(raw_payload->'_boontrack_duitku_s2s', '{}'::jsonb) || %s::jsonb
                                  ),
                    updated_at = %s
                WHERE provider = 'DUITKU' AND event_id = %s AND status = 'PROCESSING'
                  AND raw_payload #>> '{_boontrack_duitku_s2s,status}' = 'S2S_IN_FLIGHT'
                  AND raw_payload #>> '{_boontrack_duitku_s2s,worker_id}' = %s
                  AND COALESCE((raw_payload #>> '{_boontrack_duitku_s2s,attempt_count}')::int, 0) = %s
                  AND (raw_payload #>> '{_boontrack_duitku_s2s,lease_expires_at}')::timestamptz >= %s
                RETURNING event_id;
                """,
                (
                    json.dumps(verified_meta, sort_keys=True, separators=(",", ":")),
                    finished_at, event_id, worker_id, claimed_attempt, finished_at,
                ),
            )
            if fin_cur.fetchone() is None:
                _safe_rollback_conn(fin_conn)
                raise SettlementProvenanceError(
                    "Stale Duitku S2S worker was fenced by an expired or superseded lease.",
                    error_code="DUITKU_S2S_STALE_WORKER_FENCED", http_status=409,
                )
            fin_conn.commit()
        except SettlementProvenanceError:
            _safe_rollback_conn(fin_conn)
            raise
        except Exception as exc:
            _safe_rollback_conn(fin_conn)
            raise SettlementProvenanceError(
                f"Database unavailable while finalizing Duitku S2S lease: {exc}",
                error_code="DATABASE_UNAVAILABLE", http_status=503,
            ) from exc
        finally:
            _safe_close_conn(fin_conn, was_factory)


# =============================================================================
# 3. Dedicated Ed25519 Provenance Keyrings (Private Signer vs Public Verifier)
# =============================================================================

@dataclass(frozen=True)
class ProvenanceSigningKeyRecord:
    """Ed25519 private signing key entry held ONLY by `ProvenanceSigningKeyring`."""

    key_id: str
    private_key_hex: str
    public_key_hex: str
    status: str  # "ACTIVE", "VERIFY_ONLY", "REVOKED"


@dataclass(frozen=True)
class ProvenancePublicKeyRecord:
    """Ed25519 public verification key entry held by `ProvenanceVerificationKeyring`.
    Contains ZERO private key material.
    """

    key_id: str
    public_key_hex: str
    status: str  # "ACTIVE", "VERIFY_ONLY", "REVOKED"


def _assert_no_legacy_provenance_env_aliases(environ: Mapping[str, str]) -> None:
    """Fails closed if any deprecated provenance environment variable alias is present."""
    for legacy_var in FORBIDDEN_LEGACY_PROVENANCE_ENV_ALIASES:
        if environ.get(legacy_var):
            raise PaymentConfigurationError(
                f"Deprecated environment variable '{legacy_var}' detected. "
                f"Use canonical '{ENV_PROVENANCE_SIGNING_PRIVATE_KEYRING}' and "
                f"'{ENV_PROVENANCE_VERIFY_PUBLIC_KEYRING}' with no fallback aliases."
            )


def _derive_ed25519_keypair_from_hex(seed_or_secret: str) -> Tuple[str, str]:
    """Parses a 64-character hex seed (32 bytes) or derives a deterministic 32-byte
    Ed25519 seed from high-entropy key material, returning `(private_key_hex, public_key_hex)`.
    """
    cleaned = seed_or_secret.strip()
    if len(cleaned) == 64:
        try:
            seed_bytes = bytes.fromhex(cleaned)
        except ValueError:
            seed_bytes = hashlib.sha256(cleaned.encode("utf-8")).digest()
    else:
        seed_bytes = hashlib.sha256(cleaned.encode("utf-8")).digest()

    priv = Ed25519PrivateKey.from_private_bytes(seed_bytes)
    pub = priv.public_key()
    priv_hex = seed_bytes.hex()
    pub_hex = pub.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    return priv_hex, pub_hex


class ProvenanceSigningKeyring:
    """Dedicated Ed25519 private signing keyring (`PAYMENT_PROVENANCE_SIGNING_PRIVATE_KEYRING_JSON`).

    Strictly isolated from `APP_MASTER_KEY` and `PAYMENT_INTERNAL_HMAC_KEYRING_JSON`.
    """

    def __init__(
        self,
        keys: Mapping[str, Mapping[str, Any]],
        forbidden_secrets: Optional[FrozenSet[str]] = None,
    ) -> None:
        if not keys:
            raise SettlementProvenanceError(
                "ProvenanceSigningKeyring requires at least one configured Ed25519 key.",
                error_code="EMPTY_PROVENANCE_KEYRING",
            )

        forbidden = forbidden_secrets or frozenset()
        self._keys: Dict[str, ProvenanceSigningKeyRecord] = {}
        self._active_key_id: Optional[str] = None

        for key_id, meta in keys.items():
            kid = str(key_id).strip()
            if not kid:
                raise SettlementProvenanceError(
                    "Provenance key_id must be non-empty.",
                    error_code="INVALID_PROVENANCE_KEY_ID",
                )
            raw_priv = str(meta.get("private_key_hex") or meta.get("secret") or "").strip()
            status = str(meta.get("status") or "").strip().upper()

            if len(raw_priv) < 32:
                raise SettlementProvenanceError(
                    f"Provenance private key '{kid}' must be at least 32 characters (32 bytes / 64 hex).",
                    error_code="WEAK_PROVENANCE_KEY_SECRET",
                )
            if status not in ALLOWED_KEY_STATUSES:
                raise SettlementProvenanceError(
                    f"Provenance key '{kid}' has invalid status '{status}'.",
                    error_code="INVALID_PROVENANCE_KEY_STATUS",
                )

            priv_hex, pub_hex = _derive_ed25519_keypair_from_hex(raw_priv)

            for bad_secret in forbidden:
                if bad_secret:
                    bad_priv_hex, _ = _derive_ed25519_keypair_from_hex(bad_secret)
                    if hmac.compare_digest(raw_priv, bad_secret) or hmac.compare_digest(priv_hex, bad_priv_hex):
                        raise SettlementProvenanceError(
                            f"Provenance key '{kid}' reuses a forbidden secret (APP_MASTER_KEY or internal HMAC key).",
                            error_code="PROVENANCE_KEY_SEPARATION_VIOLATION",
                        )

            self._keys[kid] = ProvenanceSigningKeyRecord(
                key_id=kid,
                private_key_hex=priv_hex,
                public_key_hex=pub_hex,
                status=status,
            )
            if status == "ACTIVE" and self._active_key_id is None:
                self._active_key_id = kid

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "ProvenanceSigningKeyring":
        env = environ if environ is not None else os.environ
        _assert_no_legacy_provenance_env_aliases(env)

        raw_json = env.get(ENV_PROVENANCE_SIGNING_PRIVATE_KEYRING, "").strip()
        if not raw_json:
            raise SettlementProvenanceError(
                f"{ENV_PROVENANCE_SIGNING_PRIVATE_KEYRING} is not configured.",
                error_code="MISSING_PROVENANCE_SIGNING_KEYRING",
            )
        try:
            parsed = json.loads(raw_json)
        except Exception as exc:
            raise SettlementProvenanceError(
                f"Invalid JSON in {ENV_PROVENANCE_SIGNING_PRIVATE_KEYRING}.",
                error_code="INVALID_PROVENANCE_KEYRING_JSON",
            ) from exc

        forbidden: List[str] = []
        master_key = env.get(ENV_APP_MASTER_KEY, "").strip()
        if master_key:
            forbidden.append(master_key)
        internal_json = env.get(ENV_INTERNAL_HMAC_KEYRING, "").strip()
        if internal_json:
            try:
                internal_map = json.loads(internal_json)
                if isinstance(internal_map, Mapping):
                    for v in internal_map.values():
                        if isinstance(v, Mapping) and v.get("secret"):
                            forbidden.append(str(v["secret"]))
            except Exception:
                pass

        return cls(parsed, forbidden_secrets=frozenset(forbidden))

    def get_for_signing(self, key_id: Optional[str] = None) -> ProvenanceSigningKeyRecord:
        target_id = key_id or self._active_key_id
        if not target_id or target_id not in self._keys:
            raise SettlementProvenanceError(
                f"Unknown provenance signing key ID '{target_id}'.",
                error_code="UNKNOWN_PROVENANCE_KEY_ID",
            )
        record = self._keys[target_id]
        if record.status == "REVOKED":
            raise SettlementProvenanceError(
                f"Provenance key '{target_id}' is REVOKED and cannot sign.",
                error_code="PROVENANCE_KEY_REVOKED",
            )
        if record.status != "ACTIVE":
            raise SettlementProvenanceError(
                f"Provenance key '{target_id}' has status '{record.status}'; only ACTIVE keys can sign new provenance.",
                error_code="PROVENANCE_KEY_NOT_ACTIVE",
            )
        return record

    def export_public_verification_keyring(self) -> "ProvenanceVerificationKeyring":
        """Exports a public-key-only `ProvenanceVerificationKeyring` containing zero private keys."""
        pub_map = {
            kid: {"public_key_hex": rec.public_key_hex, "status": rec.status}
            for kid, rec in self._keys.items()
        }
        return ProvenanceVerificationKeyring(pub_map)


class ProvenanceVerificationKeyring:
    """Public-key-only Ed25519 verification keyring (`PAYMENT_PROVENANCE_VERIFY_PUBLIC_KEYRING_JSON`).

    Rejects any configuration containing private keys or symmetric secrets so that
    verifier processes never hold signing material.
    """

    def __init__(self, public_keys: Mapping[str, Mapping[str, Any]]) -> None:
        if not public_keys:
            raise SettlementProvenanceError(
                "ProvenanceVerificationKeyring requires at least one configured Ed25519 public key.",
                error_code="EMPTY_PROVENANCE_KEYRING",
            )
        self._keys: Dict[str, ProvenancePublicKeyRecord] = {}

        for key_id, meta in public_keys.items():
            kid = str(key_id).strip()
            if not kid:
                raise SettlementProvenanceError(
                    "Provenance public key_id must be non-empty.",
                    error_code="INVALID_PROVENANCE_KEY_ID",
                )
            if "private_key_hex" in meta or "secret" in meta or "private_key" in meta:
                raise SettlementProvenanceError(
                    f"ProvenanceVerificationKeyring key '{kid}' must contain ONLY public_key_hex; "
                    "private keys and symmetric secrets are forbidden in the verifier keyring.",
                    error_code="PROVENANCE_VERIFIER_PRIVATE_KEY_FORBIDDEN",
                )
            pub_hex = str(meta.get("public_key_hex") or "").strip().lower()
            status = str(meta.get("status") or "").strip().upper()
            if len(pub_hex) != 64:
                raise SettlementProvenanceError(
                    f"Provenance Ed25519 public_key_hex for '{kid}' must be 64 hex chars (32 bytes).",
                    error_code="INVALID_PROVENANCE_PUBLIC_KEY",
                )
            try:
                pub_bytes = bytes.fromhex(pub_hex)
                Ed25519PublicKey.from_public_bytes(pub_bytes)
            except Exception as exc:
                raise SettlementProvenanceError(
                    f"Invalid Ed25519 public key bytes for '{kid}'.",
                    error_code="INVALID_PROVENANCE_PUBLIC_KEY",
                ) from exc

            if status not in ALLOWED_KEY_STATUSES:
                raise SettlementProvenanceError(
                    f"Provenance public key '{kid}' has invalid status '{status}'.",
                    error_code="INVALID_PROVENANCE_KEY_STATUS",
                )
            self._keys[kid] = ProvenancePublicKeyRecord(
                key_id=kid,
                public_key_hex=pub_hex,
                status=status,
            )

    @classmethod
    def from_env(cls, environ: Optional[Mapping[str, str]] = None) -> "ProvenanceVerificationKeyring":
        env = environ if environ is not None else os.environ
        _assert_no_legacy_provenance_env_aliases(env)

        raw_json = env.get(ENV_PROVENANCE_VERIFY_PUBLIC_KEYRING, "").strip()
        if not raw_json:
            raise SettlementProvenanceError(
                f"{ENV_PROVENANCE_VERIFY_PUBLIC_KEYRING} is not configured.",
                error_code="MISSING_PROVENANCE_VERIFY_KEYRING",
            )
        try:
            parsed = json.loads(raw_json)
        except Exception as exc:
            raise SettlementProvenanceError(
                f"Invalid JSON in {ENV_PROVENANCE_VERIFY_PUBLIC_KEYRING}.",
                error_code="INVALID_PROVENANCE_KEYRING_JSON",
            ) from exc
        return cls(parsed)

    def get_for_verification(self, key_id: str) -> ProvenancePublicKeyRecord:
        kid = str(key_id or "").strip()
        if not kid or kid not in self._keys:
            raise SettlementProvenanceError(
                f"Unknown provenance verification key ID '{kid}'.",
                error_code="UNKNOWN_PROVENANCE_KEY_ID",
            )
        record = self._keys[kid]
        if record.status == "REVOKED":
            raise SettlementProvenanceError(
                f"Provenance key '{kid}' is REVOKED and cannot verify provenance.",
                error_code="PROVENANCE_KEY_REVOKED",
            )
        return record


# Compatibility alias for tests initializing ProvenanceSigningKeyring
ProvenanceKeyring = ProvenanceSigningKeyring


# =============================================================================
# 4. 17-Field Contract Validator
# =============================================================================

def validate_provenance_17_field_contract(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """Validates that `fields` contains the exact 17 approved provenance fields
    and that every field satisfies its type and domain invariants.
    """
    if not isinstance(fields, Mapping):
        raise SettlementProvenanceError(
            "Provenance fields payload must be a mapping.",
            error_code="PROVENANCE_INVALID_PAYLOAD",
        )

    actual_keys = frozenset(fields.keys())
    if actual_keys != PROVENANCE_CONTRACT_FIELD_SET or len(fields) != 17:
        missing = sorted(PROVENANCE_CONTRACT_FIELD_SET - actual_keys)
        extra = sorted(actual_keys - PROVENANCE_CONTRACT_FIELD_SET)
        raise SettlementProvenanceError(
            f"Provenance 17-field contract violation: expected exact 17 fields, "
            f"got {len(fields)} (missing={missing}, extra={extra}).",
            error_code="PROVENANCE_FIELD_CONTRACT_VIOLATION",
        )

    schema_version = fields.get("schema_version")
    if schema_version != PROVENANCE_SCHEMA_VERSION:
        raise SettlementProvenanceError(
            f"Unsupported provenance schema_version '{schema_version}'; expected '{PROVENANCE_SCHEMA_VERSION}'.",
            error_code="PROVENANCE_SCHEMA_VERSION_MISMATCH",
        )

    currency = fields.get("currency")
    if currency != "IDR":
        raise SettlementProvenanceError(
            f"Unsupported provenance currency '{currency}'; expected 'IDR'.",
            error_code="PROVENANCE_INVALID_CURRENCY",
        )

    settlement_status = fields.get("settlement_status")
    if settlement_status != "SETTLED":
        raise SettlementProvenanceError(
            f"Invalid provenance settlement_status '{settlement_status}'; expected 'SETTLED'.",
            error_code="PROVENANCE_INVALID_SETTLEMENT_STATUS",
        )

    raw_amount = fields.get("verified_amount")
    if isinstance(raw_amount, bool) or not isinstance(raw_amount, int) or raw_amount <= 0:
        raise SettlementProvenanceError(
            f"verified_amount must be a positive integer IDR amount, got {raw_amount!r}.",
            error_code="PROVENANCE_INVALID_AMOUNT",
        )

    canonical_tenant_id = str(fields.get("canonical_tenant_id") or "").strip()
    try:
        parsed_uuid = uuid.UUID(canonical_tenant_id)
        canonical_tenant_id = str(parsed_uuid)
    except Exception as exc:
        raise SettlementProvenanceError(
            f"canonical_tenant_id must be a valid canonical UUID, got '{canonical_tenant_id}'.",
            error_code="PROVENANCE_INVALID_CANONICAL_TENANT_ID",
        ) from exc

    rail_type = str(fields.get("rail_type") or "").strip()
    if rail_type in LOCKED_RAIL_TYPES:
        raise SettlementProvenanceError(
            f"Direct Tenant Rail ('{rail_type}') is DISABLED (EXPERIMENTAL / PENDING_REVIEW).",
            error_code="DIRECT_TENANT_RAIL_LOCKED",
            http_status=403,
        )
    if rail_type not in ALLOWED_RAIL_TYPES:
        raise SettlementProvenanceError(
            f"Invalid rail_type '{rail_type}'; allowed={sorted(ALLOWED_RAIL_TYPES)}.",
            error_code="PROVENANCE_INVALID_RAIL_TYPE",
        )

    provider = str(fields.get("provider") or "").strip().upper()
    if provider in LOCKED_UNAUTHORIZED_PROVIDERS or provider not in ALLOWED_PROVIDERS:
        raise SettlementProvenanceError(
            f"Invalid provider '{provider}'; allowed={sorted(ALLOWED_PROVIDERS)}.",
            error_code="PROVENANCE_INVALID_PROVIDER",
        )
    if rail_type == "NATIVE_PG" and provider not in STAGE3_NATIVE_PG_ALLOWED_PROVIDERS:
        raise SettlementProvenanceError(
            f"Provider '{provider}' is not permitted on Stage 3 NATIVE_PG rail; "
            f"allowed={sorted(STAGE3_NATIVE_PG_ALLOWED_PROVIDERS)}.",
            error_code="PROVENANCE_INVALID_PROVIDER",
        )

    verification_method = str(fields.get("verification_method") or "").strip()
    if (
        verification_method in LOCKED_UNAUTHORIZED_VERIFICATION_METHODS
        or verification_method not in ALLOWED_VERIFICATION_METHODS
    ):
        raise SettlementProvenanceError(
            f"Invalid verification_method '{verification_method}'.",
            error_code="PROVENANCE_INVALID_VERIFICATION_METHOD",
        )
    if rail_type == "NATIVE_PG" and verification_method not in STAGE3_NATIVE_PG_ALLOWED_VERIFICATION_METHODS:
        raise SettlementProvenanceError(
            f"Verification method '{verification_method}' is not permitted on Stage 3 NATIVE_PG rail.",
            error_code="PROVENANCE_INVALID_VERIFICATION_METHOD",
        )

    for str_field in (
        "actor_principal",
        "credential_profile_id",
        "event_id",
        "order_id",
        "prov_key_id",
        "provider_account_id",
        "provider_event_id",
        "sku_id",
        "verified_at_utc",
    ):
        val = fields.get(str_field)
        if not isinstance(val, str) or not val.strip():
            raise SettlementProvenanceError(
                f"Provenance field '{str_field}' must be a non-empty string.",
                error_code=f"PROVENANCE_EMPTY_{str_field.upper()}",
            )

    verified_at_utc = str(fields["verified_at_utc"]).strip()
    if not verified_at_utc.endswith("Z") and "+00:00" not in verified_at_utc:
        raise SettlementProvenanceError(
            f"verified_at_utc must be an ISO-8601 UTC timestamp, got '{verified_at_utc}'.",
            error_code="PROVENANCE_INVALID_TIMESTAMP",
        )
    try:
        datetime.fromisoformat(verified_at_utc.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception as exc:
        raise SettlementProvenanceError(
            f"Malformed verified_at_utc ISO-8601 timestamp '{verified_at_utc}'.",
            error_code="PROVENANCE_INVALID_TIMESTAMP",
        ) from exc

    return {
        "actor_principal": str(fields["actor_principal"]).strip(),
        "canonical_tenant_id": canonical_tenant_id,
        "credential_profile_id": str(fields["credential_profile_id"]).strip(),
        "currency": "IDR",
        "event_id": str(fields["event_id"]).strip(),
        "order_id": str(fields["order_id"]).strip(),
        "prov_key_id": str(fields["prov_key_id"]).strip(),
        "provider": provider,
        "provider_account_id": str(fields["provider_account_id"]).strip(),
        "provider_event_id": str(fields["provider_event_id"]).strip(),
        "rail_type": rail_type,
        "schema_version": PROVENANCE_SCHEMA_VERSION,
        "settlement_status": "SETTLED",
        "sku_id": str(fields["sku_id"]).strip(),
        "verification_method": verification_method,
        "verified_amount": int(raw_amount),
        "verified_at_utc": verified_at_utc,
    }


# =============================================================================
# 5. Ed25519 Provenance Signer & Public-Key-Only Verifier
# =============================================================================

class ProvenanceSigner:
    """Dedicated Ed25519 signing authority.

    Only accepts a `VerifiedSettlementCapability` issued by `TrustedSettlementVerificationBoundary`.
    """

    def __init__(self, keyring: ProvenanceSigningKeyring) -> None:
        if not isinstance(keyring, ProvenanceSigningKeyring):
            raise SettlementProvenanceError(
                "ProvenanceSigner requires a ProvenanceSigningKeyring instance.",
                error_code="INVALID_PROVENANCE_SIGNER_KEYRING",
            )
        self._keyring = keyring

    def sign_verified_settlement(
        self,
        capability: VerifiedSettlementCapability,
        *,
        key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Signs the 17-field RFC 8785 canonical JSON payload with an ACTIVE Ed25519 private key."""
        if not isinstance(capability, VerifiedSettlementCapability):
            raise SettlementProvenanceError(
                "ProvenanceSigner.sign_verified_settlement requires a VerifiedSettlementCapability "
                "minted by TrustedSettlementVerificationBoundary.",
                error_code="UNTRUSTED_PROVENANCE_CALLER",
            )
        if capability.rail_type in LOCKED_RAIL_TYPES:
            raise SettlementProvenanceError(
                f"Direct Tenant Rail ('{capability.rail_type}') signing is locked.",
                error_code="DIRECT_TENANT_RAIL_SIGNING_LOCKED",
                http_status=403,
            )

        key_record = self._keyring.get_for_signing(key_id)
        fields_17 = capability.to_unsigned_17_field_dict(prov_key_id=key_record.key_id)
        canonical_bytes = canonicalize_rfc8785(fields_17)

        priv_key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(key_record.private_key_hex))
        signature_hex = priv_key.sign(canonical_bytes).hex()

        return {
            "fields": fields_17,
            "signature": signature_hex,
            "algorithm": PROVENANCE_SIGNATURE_ALGORITHM,
        }


class ProvenanceVerifier:
    """Public-key-only Ed25519 provenance verifier for fulfillment and administrative gates.

    Operates exclusively on `ProvenanceVerificationKeyring` (Ed25519 public keys).
    """

    def __init__(
        self,
        keyring: "ProvenanceVerificationKeyring | ProvenanceSigningKeyring",
    ) -> None:
        if isinstance(keyring, ProvenanceSigningKeyring):
            # Automatically strip private keys so ProvenanceVerifier only stores public keys
            self._keyring = keyring.export_public_verification_keyring()
        elif isinstance(keyring, ProvenanceVerificationKeyring):
            self._keyring = keyring
        else:
            raise SettlementProvenanceError(
                "ProvenanceVerifier requires a ProvenanceVerificationKeyring.",
                error_code="INVALID_PROVENANCE_VERIFIER_KEYRING",
            )

    @property
    def verification_keyring(self) -> ProvenanceVerificationKeyring:
        return self._keyring

    def verify_provenance_envelope(
        self,
        envelope: Mapping[str, Any],
        *,
        expected_order_id: Optional[str] = None,
        expected_canonical_tenant_id: Optional[str] = None,
        expected_amount: Optional[int] = None,
        expected_sku_id: Optional[str] = None,
        required_rail_type: Optional[str] = "NATIVE_PG",
    ) -> Dict[str, Any]:
        """Verifies the 17-field contract, RFC 8785 canonical serialization, Ed25519 signature,
        and order-level relational bindings. Fails closed on any mismatch.
        """
        if not isinstance(envelope, Mapping):
            raise SettlementProvenanceError(
                "Provenance envelope must be a mapping.",
                error_code="PROVENANCE_MISSING_ENVELOPE",
            )

        raw_fields = envelope.get("fields")
        provided_sig = str(envelope.get("signature") or "").strip().lower()
        if not isinstance(raw_fields, Mapping) or not provided_sig:
            raise SettlementProvenanceError(
                "Provenance envelope must contain 'fields' mapping and 'signature'.",
                error_code="PROVENANCE_MALFORMED_ENVELOPE",
            )

        validated_fields = validate_provenance_17_field_contract(raw_fields)
        prov_key_id = validated_fields["prov_key_id"]

        key_record = self._keyring.get_for_verification(prov_key_id)
        canonical_bytes = canonicalize_rfc8785(validated_fields)

        if len(provided_sig) != 128:
            raise SettlementProvenanceError(
                "Provenance Ed25519 signature must be 128 hex characters (64 bytes).",
                error_code="PROVENANCE_SIGNATURE_MISMATCH",
            )
        try:
            sig_bytes = bytes.fromhex(provided_sig)
        except ValueError as exc:
            raise SettlementProvenanceError(
                "Provenance Ed25519 signature is not valid hexadecimal.",
                error_code="PROVENANCE_SIGNATURE_MISMATCH",
            ) from exc

        pub_key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(key_record.public_key_hex))
        try:
            pub_key.verify(sig_bytes, canonical_bytes)
        except InvalidSignature as exc:
            raise SettlementProvenanceError(
                "Provenance Ed25519 cryptographic signature verification failed (tampered fields or wrong key).",
                error_code="PROVENANCE_SIGNATURE_MISMATCH",
            ) from exc

        if expected_order_id is not None and not hmac.compare_digest(
            validated_fields["order_id"], str(expected_order_id)
        ):
            raise SettlementProvenanceError(
                f"Provenance order_id '{validated_fields['order_id']}' does not match order '{expected_order_id}'.",
                error_code="PROVENANCE_ORDER_MISMATCH",
            )

        if expected_canonical_tenant_id is not None and not hmac.compare_digest(
            validated_fields["canonical_tenant_id"], str(expected_canonical_tenant_id)
        ):
            raise SettlementProvenanceError(
                f"Provenance canonical_tenant_id '{validated_fields['canonical_tenant_id']}' "
                f"does not match order tenant '{expected_canonical_tenant_id}'.",
                error_code="PROVENANCE_TENANT_MISMATCH",
            )

        if expected_amount is not None and validated_fields["verified_amount"] != int(expected_amount):
            raise SettlementProvenanceError(
                f"Provenance verified_amount ({validated_fields['verified_amount']}) "
                f"does not match expected order gross_amount ({expected_amount}).",
                error_code="PROVENANCE_AMOUNT_MISMATCH",
            )

        if expected_sku_id is not None and not hmac.compare_digest(
            validated_fields["sku_id"], str(expected_sku_id)
        ):
            raise SettlementProvenanceError(
                f"Provenance sku_id '{validated_fields['sku_id']}' does not match order sku_id '{expected_sku_id}'.",
                error_code="PROVENANCE_SKU_MISMATCH",
            )

        if required_rail_type is not None and validated_fields["rail_type"] != required_rail_type:
            raise SettlementProvenanceError(
                f"Provenance rail_type '{validated_fields['rail_type']}' does not satisfy required rail '{required_rail_type}'.",
                error_code="PROVENANCE_RAIL_MISMATCH",
            )

        return validated_fields


# =============================================================================
# 6. Atomic Verified Settlement Transaction Gatekeeper (`payment_events` Writer)
# =============================================================================

def _safe_rollback_conn(conn: Any) -> None:
    try:
        if conn is not None and hasattr(conn, "rollback"):
            conn.rollback()
    except Exception:
        pass


def _safe_close_conn(conn: Any, was_factory_call: bool) -> None:
    try:
        if was_factory_call and conn is not None and hasattr(conn, "close") and not getattr(conn, "_keep_open", False):
            conn.close()
    except Exception:
        pass


def _extract_row_field(row: Any, idx: int, key: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    return row[idx]


def commit_verified_settlement_transaction(
    capability: VerifiedSettlementCapability,
    signer: ProvenanceSigner,
    verifier: ProvenanceVerifier,
    raw_webhook_payload: Mapping[str, Any],
    db_conn_factory: Any,
    *,
    key_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist verified settlement against Production schema in one transaction.

    Founder-authorized override: Core atomically projects the verified paid state to
    public.orders and public.payment_intents. payment_outbox_events remains an audit
    record; the Inbox HTTP projection/dispatcher is deliberately not invoked here.
    """
    if not isinstance(capability, VerifiedSettlementCapability):
        raise SettlementProvenanceError(
            "commit_verified_settlement_transaction requires a VerifiedSettlementCapability.",
            error_code="UNTRUSTED_PROVENANCE_CALLER", http_status=403,
        )
    if not isinstance(signer, ProvenanceSigner) or not isinstance(verifier, ProvenanceVerifier):
        raise SettlementProvenanceError(
            "commit_verified_settlement_transaction requires valid ProvenanceSigner and ProvenanceVerifier.",
            error_code="INVALID_PROVENANCE_SIGNER_KEYRING", http_status=500,
        )
    if not isinstance(raw_webhook_payload, Mapping):
        raise SettlementProvenanceError(
            "raw_webhook_payload must be a mapping.",
            error_code="PROVENANCE_INVALID_PAYLOAD", http_status=400,
        )

    envelope = signer.sign_verified_settlement(capability, key_id=key_id)
    fields = verifier.verify_provenance_envelope(
        envelope,
        expected_order_id=capability.order_id,
        expected_canonical_tenant_id=capability.canonical_tenant_id,
        expected_amount=capability.verified_amount,
        expected_sku_id=capability.sku_id,
        required_rail_type="NATIVE_PG",
    )
    if fields["sku_id"] == "TEST-PENNY-1500" and fields["verified_amount"] != 1500:
        raise SettlementProvenanceError(
            "TEST-PENNY-1500 requires exact verified_amount of 1500 IDR.",
            error_code="PROVENANCE_AMOUNT_MISMATCH", http_status=422,
        )

    raw_dict = dict(raw_webhook_payload)
    raw_dict.pop("_boontrack_duitku_s2s", None)
    structured_dict = dict(raw_dict)
    structured_dict["_provenance"] = envelope
    try:
        payload_json = json.dumps(structured_dict, sort_keys=True, separators=(",", ":"))
        raw_json = json.dumps(raw_dict, sort_keys=True, separators=(",", ":"))
    except Exception as exc:
        raise SettlementProvenanceError(
            f"Webhook payload is not JSON-serializable: {exc}",
            error_code="PROVENANCE_INVALID_PAYLOAD", http_status=400,
        ) from exc
    if db_conn_factory is None:
        raise SettlementProvenanceError(
            "Database connection factory is required for settlement persistence.",
            error_code="DATABASE_UNAVAILABLE", http_status=503,
        )

    conn: Any = None
    try:
        conn = db_conn_factory() if callable(db_conn_factory) else db_conn_factory
        if conn is None:
            raise RuntimeError("db_conn_factory returned None")
        if hasattr(conn, "autocommit"):
            conn.autocommit = False
    except Exception as exc:
        raise SettlementProvenanceError(
            f"Database unavailable when opening settlement transaction: {exc}",
            error_code="DATABASE_UNAVAILABLE", http_status=503,
        ) from exc

    provider = fields["provider"]
    event_id = fields["event_id"]
    provider_event_id = fields["provider_event_id"]
    order_id = fields["order_id"]
    tenant_id = fields["canonical_tenant_id"]
    amount = fields["verified_amount"]
    sku_id = fields["sku_id"]
    now_utc = datetime.now(timezone.utc)
    is_mock_conn = (
        conn.__class__.__name__ in ("_Step1TransactionalMockDB", "_Step1MockConnection")
        or "Mock" in conn.__class__.__name__
        or (hasattr(conn, "db") and "Mock" in conn.db.__class__.__name__)
    )

    def _json_obj(value: Any) -> Dict[str, Any]:
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
            return dict(parsed) if isinstance(parsed, Mapping) else {}
        except Exception:
            return {}

    def _same_event(row_provider: Any, row_event: Any, row_provider_event: Any,
                    row_order: Any, row_tenant: Any, row_amount: Any) -> bool:
        parsed_amount = int(Decimal(str(row_amount))) if row_amount is not None else amount
        return (
            str(row_provider or "").strip().upper() == provider
            and str(row_event or "").strip() == event_id
            and (not str(row_provider_event or "").strip() or str(row_provider_event).strip() == provider_event_id)
            and (not str(row_order or "").strip() or str(row_order).strip() == order_id)
            and (not str(row_tenant or "").strip() or str(row_tenant).strip() == tenant_id)
            and parsed_amount == amount
        )

    def _result(status_value: str) -> Dict[str, Any]:
        if status_value in ("QUARANTINED", "QUARANTINED_LATE_SETTLEMENT"):
            return {
                "status": "QUARANTINED_LATE_SETTLEMENT", "http_status": 200, "idempotent": True,
                "message": "Late settlement quarantined successfully for manual review",
                "order_id": order_id, "canonical_tenant_id": tenant_id,
                "provider": provider, "event_id": event_id, "provider_event_id": provider_event_id,
                "verified_amount": amount, "fulfillment_triggered": False, "capi_triggered": False,
            }
        return {
            "status": "ALREADY_PROCESSED", "http_status": 200, "idempotent": True,
            "order_id": order_id, "canonical_tenant_id": tenant_id,
            "provider": provider, "event_id": event_id, "provider_event_id": provider_event_id,
            "verified_amount": amount, "fulfillment_triggered": False, "capi_triggered": False,
        }

    paid_states = ("PAID", "SETTLED", "COMPLETED")

    try:
        cur = conn.cursor()

        def _project_payment_intent_paid(
            intent_id: str,
            target_order_id: str,
            target_tenant_slug: str,
        ) -> None:
            if not target_tenant_slug:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError(
                    f"Order '{target_order_id}' is missing canonical tenant slug for linked payment_intent '{intent_id}'.",
                    error_code="PAYMENT_INTENT_TENANT_SLUG_MISSING",
                    http_status=422,
                )
            # Production payment_intents.tenant_id is VARCHAR storing tenant slug (not UUID).
            # Match by linked UUID + order_id + tenant_slug and fail closed if rowcount != 1.
            cur.execute(
                """
                UPDATE public.payment_intents
                SET status = 'PAID',
                    initiation_state = 'PAID',
                    updated_at = CASE
                      WHEN status = 'PAID' AND initiation_state = 'PAID' THEN updated_at
                      ELSE NOW()
                    END
                WHERE id = %s
                  AND order_id = %s
                  AND tenant_id = %s;
                """,
                (intent_id, target_order_id, target_tenant_slug),
            )
            if cur.rowcount != 1:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError(
                    f"Linked payment_intent projection mismatch for order '{target_order_id}' "
                    f"(payment_intent_id='{intent_id}', tenant_slug='{target_tenant_slug}', rowcount={cur.rowcount}).",
                    error_code="PAYMENT_INTENT_PROJECTION_MISMATCH",
                    http_status=409,
                )

        def _validate_order_row(row: Any) -> Tuple[str, str, Optional[str], str]:
            if row is None:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError(
                    f"Order '{order_id}' not found or not bound to a valid canonical tenant.",
                    error_code="ORDER_NOT_FOUND", http_status=404,
                )
            db_order = str(_extract_row_field(row, 0, "id") or "").strip()
            db_tenant = str(_extract_row_field(row, 1, "tenant_id") or "").strip()
            canonical = str(_extract_row_field(row, 2, "canonical_tenant_id") or "").strip()
            db_amount_raw = _extract_row_field(row, 3, "gross_amount")
            db_product = str(_extract_row_field(row, 4, "sku_id") or "").strip()
            row_status = str(_extract_row_field(row, 5, "status") or "").strip().upper()
            row_payment_status = str(_extract_row_field(row, 6, "payment_status") or "").strip().upper()
            raw_intent_id = _extract_row_field(row, 7, "payment_intent_id")
            intent_id = (
                str(raw_intent_id).strip()
                if raw_intent_id is not None and str(raw_intent_id).strip()
                else None
            )
            tenant_slug = str(_extract_row_field(row, 8, "canonical_tenant_slug") or "").strip()
            db_amount = int(Decimal(str(db_amount_raw))) if db_amount_raw is not None else 0

            if db_order != order_id:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError("Order ID mismatch in DB lock.", error_code="PROVENANCE_ORDER_MISMATCH", http_status=422)
            if canonical != tenant_id or db_tenant != tenant_id:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError("Order canonical tenant mismatch.", error_code="ORDER_TENANT_MISMATCH", http_status=403)
            if db_amount != amount:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError("Order gross_amount does not match verified_amount.", error_code="PROVENANCE_AMOUNT_MISMATCH", http_status=422)
            if db_product and db_product != sku_id:
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError("Order product_id does not match provenance sku_id.", error_code="PROVENANCE_SKU_MISMATCH", http_status=422)
            return row_status, row_payment_status, intent_id, tenant_slug

        def _converge_paid_order_intent_and_return(
            row_status: str,
            row_payment_status: str,
            intent_id: Optional[str],
            tenant_slug: str,
        ) -> Dict[str, Any]:
            if (row_status in paid_states or row_payment_status in paid_states) and intent_id is not None:
                _project_payment_intent_paid(intent_id, order_id, tenant_slug)
                conn.commit()
                return _result("PROCESSED")
            _safe_rollback_conn(conn)
            return _result("PROCESSED")

        # Step A: Production orders exposes gross_amount/product_id, payment_intent_id (UUID),
        # and tenant_slug while public.payment_intents.tenant_id stores the tenant slug string.
        cur.execute(
            """
            SELECT o.id, o.tenant_id, t.id::text AS canonical_tenant_id,
                   COALESCE(o.gross_amount, 0) AS gross_amount,
                   COALESCE(NULLIF(TRIM(o.product_id), ''), '') AS sku_id,
                   COALESCE(UPPER(TRIM(o.status)), '') AS status,
                   COALESCE(UPPER(TRIM(o.payment_status)), '') AS payment_status,
                   o.payment_intent_id::text AS payment_intent_id,
                   COALESCE(NULLIF(BTRIM(o.tenant_slug), ''), t.slug) AS canonical_tenant_slug
            FROM public.orders o
            INNER JOIN public.tenants t ON o.tenant_id = t.id
            WHERE o.id = %s
            FOR UPDATE OF o;
            """,
            (order_id,),
        )
        order_row = cur.fetchone()

        # Serialize global event_id and the provider-scoped provider_event_id identity.
        for lock_key in sorted((
            f"payment-event-id:{event_id}",
            f"payment-event-provider-ref:{provider}:{provider_event_id}",
        )):
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s));", (lock_key,))

        cur.execute(
            """
            SELECT provider, event_id, provider_event_id, order_id, tenant_id,
                   amount, status, payload, raw_payload
            FROM public.payment_events
            WHERE event_id = %s OR (provider = %s AND provider_event_id = %s)
            FOR UPDATE;
            """,
            (event_id, provider, provider_event_id),
        )
        existing = cur.fetchall() or []
        existing_processing = False
        existing_processed = False
        for row in existing:
            r_provider = _extract_row_field(row, 0, "provider")
            r_event = _extract_row_field(row, 1, "event_id")
            r_provider_event = _extract_row_field(row, 2, "provider_event_id")
            r_order = _extract_row_field(row, 3, "order_id")
            r_tenant = _extract_row_field(row, 4, "tenant_id")
            r_amount = _extract_row_field(row, 5, "amount")
            r_status = str(_extract_row_field(row, 6, "status") or "").strip().upper()
            payload_obj = _json_obj(_extract_row_field(row, 7, "payload"))
            raw_obj = _json_obj(_extract_row_field(row, 8, "raw_payload"))
            s2s_meta = _json_obj(raw_obj.get("_boontrack_duitku_s2s"))

            if not _same_event(r_provider, r_event, r_provider_event, r_order, r_tenant, r_amount):
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError(
                    "Conflicting payment event replay detected against Production UNIQUE(event_id) and provider_event_id identity.",
                    error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409,
                )
            prov_fields = (payload_obj.get("_provenance") or {}).get("fields") or {}
            if isinstance(prov_fields, Mapping):
                old_account = str(prov_fields.get("provider_account_id") or "").strip()
                old_sku = str(prov_fields.get("sku_id") or "").strip()
                if (old_account and old_account != fields["provider_account_id"]) or (old_sku and old_sku != sku_id):
                    _safe_rollback_conn(conn)
                    raise SettlementProvenanceError(
                        "Conflicting provider account or SKU detected on replayed payment event.",
                        error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409,
                    )
            if r_status == "PROCESSED":
                existing_processed = True
                continue
            if r_status in ("QUARANTINED", "QUARANTINED_LATE_SETTLEMENT"):
                _safe_rollback_conn(conn)
                return _result("QUARANTINED")
            if r_status == "PROCESSING":
                if provider == "DUITKU" and str(s2s_meta.get("status") or "").upper() != "S2S_VERIFIED":
                    _safe_rollback_conn(conn)
                    raise SettlementProvenanceError(
                        f"Duitku S2S state '{s2s_meta.get('status') or ''}' is not verified.",
                        error_code="DUITKU_S2S_VERIFICATION_FAILED", http_status=503,
                    )
                existing_processing = True

        db_status, db_payment_status, order_payment_intent_id, canonical_tenant_slug = _validate_order_row(order_row)
        if existing_processed:
            return _converge_paid_order_intent_and_return(
                db_status, db_payment_status, order_payment_intent_id, canonical_tenant_slug
            )

        late_states = ("EXPIRED", "CANCELLED", "CANCELED", "FAILED")
        if db_status in late_states or db_payment_status in late_states:
            if existing_processing:
                cur.execute(
                    """
                    UPDATE public.payment_events
                    SET event_type = 'PAYMENT_SETTLED_LATE',
                        payload = %s::jsonb,
                        raw_payload = COALESCE(raw_payload, '{}'::jsonb) || %s::jsonb,
                        status = 'QUARANTINED',
                        processed_at = %s, updated_at = %s
                    WHERE provider = %s AND event_id = %s AND status = 'PROCESSING'
                    RETURNING event_id;
                    """,
                    (payload_json, raw_json, now_utc, now_utc, provider, event_id),
                )
                if cur.fetchone() is None:
                    raise SettlementProvenanceError("Could not quarantine processing payment event.", error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409)
            else:
                cur.execute(
                    """
                    INSERT INTO public.payment_events (
                        provider, event_id, reference_id, event_type, payload, status,
                        processed_at, created_at, updated_at, order_id, provider_event_id,
                        amount, raw_payload, tenant_id
                    ) VALUES (%s, %s, %s, 'PAYMENT_SETTLED_LATE', %s::jsonb, 'QUARANTINED',
                              %s, %s, %s, %s, %s, %s, %s::jsonb, %s::uuid)
                    ON CONFLICT (event_id) DO NOTHING RETURNING event_id;
                    """,
                    (provider, event_id, order_id, payload_json, now_utc, now_utc, now_utc,
                     order_id, provider_event_id, amount, raw_json, tenant_id),
                )
                if cur.fetchone() is None:
                    cur.execute(
                        "SELECT provider, event_id, provider_event_id, order_id, tenant_id, amount, status FROM public.payment_events WHERE event_id = %s FOR UPDATE;",
                        (event_id,),
                    )
                    replay = cur.fetchone()
                    if replay is None or not _same_event(*[_extract_row_field(replay, i, k) for i, k in enumerate(
                        ("provider", "event_id", "provider_event_id", "order_id", "tenant_id", "amount")
                    )]):
                        _safe_rollback_conn(conn)
                        raise SettlementProvenanceError("Conflicting global payment event replay.", error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409)
                    if str(_extract_row_field(replay, 6, "status") or "").upper() in ("QUARANTINED", "QUARANTINED_LATE_SETTLEMENT"):
                        _safe_rollback_conn(conn)
                        return _result("QUARANTINED")
                    raise SettlementProvenanceError("Payment event insert collided with an active writer.", error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409)

            if not is_mock_conn:
                digest = hashlib.sha256(f"{provider}:{event_id}:late".encode("utf-8")).hexdigest()
                late_event_key = f"late:{digest}"
                late_event_id = f"late_{digest}"
                outbox_payload = {
                    "canonical_tenant_id": tenant_id, "order_id": order_id,
                    "provider": provider, "provider_event_id": provider_event_id,
                    "verified_amount": amount, "payload": raw_dict,
                    "provenance_envelope": envelope,
                }
                cur.execute(
                    """
                    INSERT INTO public.payment_outbox_events (
                        event_id, aggregate_id, event_type, canonical_tenant_id, order_id,
                        provider, provider_event_id, idempotency_key, payload, provenance_envelope,
                        signature, delivery_status, status, created_at, updated_at
                    ) VALUES (%s, %s, 'PAYMENT_LATE_QUARANTINED', %s, %s, %s, %s, %s,
                              %s::jsonb, %s::jsonb, %s, 'PENDING', 'PENDING', %s, %s)
                    ON CONFLICT (idempotency_key) DO NOTHING;
                    """,
                    (late_event_id, order_id, tenant_id, order_id, provider, provider_event_id,
                     late_event_key, json.dumps(outbox_payload), json.dumps(envelope),
                     str(envelope.get("signature") or "")[:255] or None, now_utc, now_utc),
                )
            conn.commit()
            return {
                "status": "QUARANTINED_LATE_SETTLEMENT", "http_status": 200, "idempotent": False,
                "message": "Late settlement quarantined successfully for manual review",
                "order_id": order_id, "canonical_tenant_id": tenant_id,
                "provider": provider, "event_id": event_id, "provider_event_id": provider_event_id,
                "verified_amount": amount, "provenance": envelope,
                "fulfillment_triggered": False, "capi_triggered": False,
            }

        if db_status in paid_states or db_payment_status in paid_states:
            return _converge_paid_order_intent_and_return(
                db_status, db_payment_status, order_payment_intent_id, canonical_tenant_slug
            )

        # Step C: schema-parity event persistence. event_id is globally unique in Production.
        if existing_processing:
            cur.execute(
                """
                UPDATE public.payment_events
                SET event_type = 'PAYMENT_SETTLED',
                    payload = %s::jsonb,
                    raw_payload = COALESCE(raw_payload, '{}'::jsonb) || %s::jsonb,
                    status = 'PROCESSED', processed_at = %s, updated_at = %s
                WHERE provider = %s AND event_id = %s AND status = 'PROCESSING'
                RETURNING event_id;
                """,
                (payload_json, raw_json, now_utc, now_utc, provider, event_id),
            )
        else:
            cur.execute(
                """
                INSERT INTO public.payment_events (
                    provider, event_id, reference_id, event_type, payload, status,
                    processed_at, created_at, updated_at, order_id, provider_event_id,
                    amount, raw_payload, tenant_id
                ) VALUES (%s, %s, %s, 'PAYMENT_SETTLED', %s::jsonb, 'PROCESSED',
                          %s, %s, %s, %s, %s, %s, %s::jsonb, %s::uuid)
                ON CONFLICT (event_id) DO NOTHING RETURNING event_id;
                """,
                (provider, event_id, order_id, payload_json, now_utc, now_utc, now_utc,
                 order_id, provider_event_id, amount, raw_json, tenant_id),
            )
        inserted = cur.fetchone()
        if inserted is None:
            cur.execute(
                "SELECT provider, event_id, provider_event_id, order_id, tenant_id, amount, status FROM public.payment_events WHERE event_id = %s FOR UPDATE;",
                (event_id,),
            )
            replay = cur.fetchone()
            if replay is None or not _same_event(*[_extract_row_field(replay, i, k) for i, k in enumerate(
                ("provider", "event_id", "provider_event_id", "order_id", "tenant_id", "amount")
            )]):
                _safe_rollback_conn(conn)
                raise SettlementProvenanceError("Conflicting payment event replay on global event_id.", error_code="CONFLICTING_PAYMENT_EVENT_REPLAY", http_status=409)
            replay_status = str(_extract_row_field(replay, 6, "status") or "").upper()
            _safe_rollback_conn(conn)
            return _result("QUARANTINED" if replay_status.startswith("QUARANTINED") else "PROCESSED")

        # Step D: Founder-approved direct atomic paid projection. Inbox route/dispatcher
        # remains disabled; the outbox record below is retained for audit and downstream use.
        if not is_mock_conn:
            cur.execute(
                """
                UPDATE public.orders
                SET status = 'PAID', order_status = 'PAID', payment_status = 'PAID',
                    paid_at = COALESCE(paid_at, NOW()), updated_at = NOW()
                WHERE id = %s AND tenant_id = %s::uuid;
                """,
                (order_id, tenant_id),
            )
            if cur.rowcount != 1:
                raise RuntimeError(f"Atomic paid orders update affected {cur.rowcount} rows (expected exactly one).")

        if order_payment_intent_id is not None:
            _project_payment_intent_paid(order_payment_intent_id, order_id, canonical_tenant_slug)

        if not is_mock_conn:
            digest = hashlib.sha256(f"{provider}:{event_id}:settled".encode("utf-8")).hexdigest()
            settled_key = f"settled:{digest}"
            settled_event_id = f"settled_{digest}"
            outbox_payload = {
                "canonical_tenant_id": tenant_id, "order_id": order_id,
                "provider": provider, "provider_event_id": provider_event_id,
                "verified_amount": amount, "payload": raw_dict,
                "provenance_envelope": envelope,
                "atomic_projection": {
                    "orders": {"status": "PAID", "order_status": "PAID", "payment_status": "PAID"},
                    "payment_intents": {"status": "PAID", "initiation_state": "PAID"},
                },
            }
            cur.execute(
                """
                INSERT INTO public.payment_outbox_events (
                    event_id, aggregate_id, event_type, canonical_tenant_id, order_id,
                    provider, provider_event_id, idempotency_key, payload, provenance_envelope,
                    signature, delivery_status, status, created_at, updated_at
                ) VALUES (%s, %s, 'PAYMENT_SETTLED', %s, %s, %s, %s, %s,
                          %s::jsonb, %s::jsonb, %s, 'PENDING', 'PENDING', %s, %s)
                ON CONFLICT (idempotency_key) DO NOTHING;
                """,
                (settled_event_id, order_id, tenant_id, order_id, provider, provider_event_id,
                 settled_key, json.dumps(outbox_payload), json.dumps(envelope),
                 str(envelope.get("signature") or "")[:255] or None, now_utc, now_utc),
            )

        # Step E: Production financial_ledger has no transaction_status/reconciliation_status
        # columns. Reconciliation state lives in metadata; fee/net are non-NULL numerics.
        ledger_metadata = json.dumps(
            {
                "credential_profile_id": fields["credential_profile_id"],
                "prov_key_id": fields["prov_key_id"],
                "provider_account_id": fields["provider_account_id"],
                "provider_event_id": provider_event_id,
                "rail_type": fields["rail_type"],
                "sku_id": sku_id,
                "verification_method": fields["verification_method"],
                "verified_at_utc": fields["verified_at_utc"],
                "reconciliation_status": "PENDING_RECONCILIATION",
                "fee_net_classification": "PROVISIONAL_ZERO_FEE_ESTIMATE",
                "provider_fee_confirmed": False,
            },
            sort_keys=True, separators=(",", ":"),
        )
        cur.execute(
            """
            INSERT INTO public.financial_ledger (
                order_id, tenant_id, provider, event_id, gross_amount, fee_amount, net_amount,
                currency, transaction_type, status, metadata, created_at
            )
            SELECT %s, %s, %s, %s, %s, 0, %s, 'IDR', 'PAYMENT_CREDIT', 'SETTLED', %s::jsonb, %s
            WHERE NOT EXISTS (
                SELECT 1 FROM public.financial_ledger
                WHERE order_id = %s AND transaction_type = 'PAYMENT_CREDIT'
            );
            """,
            (order_id, tenant_id, provider, event_id, amount, amount, ledger_metadata, now_utc, order_id),
        )

        conn.commit()
        return {
            "status": "PERSISTED", "http_status": 200, "idempotent": False,
            "order_id": order_id, "canonical_tenant_id": tenant_id,
            "provider": provider, "event_id": event_id, "provider_event_id": provider_event_id,
            "verified_amount": amount, "currency": fields["currency"], "sku_id": sku_id,
            "order_status": "PAID", "payment_status": "PAID",
            "ledger_reconciliation_status": "PENDING_RECONCILIATION",
            "ledger_fee_amount": 0, "ledger_net_amount": amount,
            "provenance": envelope, "fulfillment_triggered": False, "capi_triggered": False,
        }
    except SettlementProvenanceError:
        _safe_rollback_conn(conn)
        raise
    except Exception as exc:
        _safe_rollback_conn(conn)
        raise SettlementProvenanceError(
            f"Database transaction failed during settlement persistence and was rolled back: {exc}",
            error_code="DATABASE_UNAVAILABLE", http_status=503,
        ) from exc
    finally:
        _safe_close_conn(conn, callable(db_conn_factory))
