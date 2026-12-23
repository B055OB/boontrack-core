"""tests/test_xendit_first_party_allowlist.py
Comprehensive fail-closed allow/deny matrix for first-party Xendit Dynamic QRIS allowlist.

All identifiers in this test file are synthetic fixtures (zero Production UUIDs/IDs/secrets).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Dict, Optional
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.core.security.test_isolation_guard import bootstrap_isolated_test_env

bootstrap_isolated_test_env(REPO_ROOT)

from fastapi import FastAPI
import httpx
import pytest

from app.core.security.payment_auth_guard import (
    CredentialSecretVersion,
    TenantCredentialProfile,
)
from app.core.security.xendit_first_party_allowlist import (
    ENV_DEPLOYMENT_ENV,
    ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON,
    ERROR_CODE_NOT_AUTHORIZED,
    XenditFirstPartyAllowlistError,
    load_xendit_first_party_allowlist,
    should_enforce_first_party_xendit_allowlist,
    validate_first_party_xendit_dynamic_qris_request,
)
import app.routes.payment as payment_route
from app.schemas.context import TenantRuntimeContext
from app.services.payment.gateway_xendit import XenditAdapter

TEST_TENANT_UUID = "11111111-1111-4111-8111-111111111111"
OTHER_TENANT_UUID = "22222222-2222-4222-8222-222222222222"
TEST_PROFILE_ID = "cred_xendit_fp_test_01"
OTHER_PROFILE_ID = "cred_xendit_fp_other_02"
TEST_ACCOUNT_ID = "xnd_biz_fp_test_01"
OTHER_ACCOUNT_ID = "xnd_biz_fp_other_02"
TEST_PURPOSE = "ONLINEBOOST_FRONT_PAGE_BATCH1"
SAAS_PURPOSE = "SAAS_BILLING_SHOP"
TEST_DISPLAY_NAME = "BoonTrack"


def _make_entry(**overrides: Any) -> Dict[str, Any]:
    entry: Dict[str, Any] = {
        "provider": "XENDIT",
        "purpose": TEST_PURPOSE,
        "channel": "DYNAMIC_QRIS",
        "canonical_tenant_id": TEST_TENANT_UUID,
        "credential_profile_id": TEST_PROFILE_ID,
        "expected_provider_account_id": TEST_ACCOUNT_ID,
        "merchant_display_name": TEST_DISPLAY_NAME,
    }
    entry.update(overrides)
    return entry


def _make_allowlist_dict(
    *,
    schema_version: Any = 1,
    environment: Any = "production",
    entries: Any = None,
) -> Dict[str, Any]:
    return {
        "schema_version": schema_version,
        "environment": environment,
        "entries": [_make_entry()] if entries is None else entries,
    }


def _make_env(
    *,
    deployment_env: Optional[str] = "production",
    allowlist_obj: Any = None,
    raw_json: Optional[str] = None,
    extra: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    env: Dict[str, str] = {}
    if deployment_env is not None:
        env[ENV_DEPLOYMENT_ENV] = deployment_env
    if raw_json is not None:
        env[ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON] = raw_json
    elif allowlist_obj is not None:
        env[ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON] = json.dumps(allowlist_obj)
    else:
        env[ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON] = json.dumps(_make_allowlist_dict())
    if extra:
        env.update(extra)
    return env


def _make_profile(**overrides: Any) -> TenantCredentialProfile:
    base = TenantCredentialProfile(
        credential_profile_id=TEST_PROFILE_ID,
        canonical_tenant_id=TEST_TENANT_UUID,
        provider="XENDIT",
        verification_method="XENDIT_CALLBACK_TOKEN",
        expected_provider_account_id=TEST_ACCOUNT_ID,
        environment="production",
        profile_status="ACTIVE",
        verification_secrets=(
            CredentialSecretVersion(
                secret_version_id="sec_v1",
                secret_ref="vault://tenants/test/xendit/active",
                status="ACTIVE",
                created_at_utc="2026-12-01T00:00:00Z",
            ),
        ),
        updated_at_utc="2026-12-01T00:00:00Z",
    )
    return replace(base, **overrides)


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(payment_route.payment_router)
    return app


def _make_auth_ctx(
    *,
    canonical_tenant_id: str = TEST_TENANT_UUID,
    canonical_tenant_slug: str = "test-first-party",
    checkout_purpose: Any = None,
) -> MagicMock:
    ctx = MagicMock()
    ctx.canonical_tenant_id = canonical_tenant_id
    ctx.canonical_tenant_slug = canonical_tenant_slug
    ctx.checkout_purpose = checkout_purpose
    return ctx


def _make_adapter(
    *,
    provider: str = "XENDIT",
    env: str = "production",
    is_sandbox: bool = False,
    channel: str = "DYNAMIC_QRIS",
    profile: Optional[TenantCredentialProfile] = None,
    canonical_tenant_id: str = TEST_TENANT_UUID,
) -> MagicMock:
    adapter = MagicMock(spec=XenditAdapter)
    adapter.provider = provider
    adapter.env = env
    adapter.is_sandbox = is_sandbox
    adapter.channel = channel
    adapter.credential_profile = profile
    adapter.credential_profile_id = profile.credential_profile_id if profile else None
    adapter.canonical_tenant_id = canonical_tenant_id
    adapter.create_dynamic_qris = AsyncMock(
        return_value={
            "status": "ACTIVE",
            "external_id": "ORD-FP-TEST-001",
            "amount": 249000,
            "qr_string": "000201010212TESTQR",
            "qr_code_url": "https://example.invalid/qr.png",
            "expired_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        }
    )
    return adapter


# =============================================================================
# 1. Validator Unit Matrix — ALLOW
# =============================================================================


def test_validator_allow_exact_production_tuple(caplog):
    env = _make_env()
    profile = _make_profile()
    with caplog.at_level(logging.INFO):
        entry = validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=TEST_PURPOSE,
            resolved_canonical_tenant_id=TEST_TENANT_UUID,
            credential_profile=profile,
            provider="XENDIT",
            channel="DYNAMIC_QRIS",
            environ=env,
        )
    assert entry.purpose == TEST_PURPOSE
    assert entry.canonical_tenant_id == TEST_TENANT_UUID
    assert entry.credential_profile_id == TEST_PROFILE_ID
    assert entry.expected_provider_account_id == TEST_ACCOUNT_ID
    assert entry.merchant_display_name == TEST_DISPLAY_NAME
    assert env[ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON] not in caplog.text


def test_validator_allow_normalizes_uppercase_canonical_uuid():
    env = _make_env(
        allowlist_obj=_make_allowlist_dict(
            entries=[_make_entry(canonical_tenant_id=TEST_TENANT_UUID.upper())]
        )
    )
    entry = validate_first_party_xendit_dynamic_qris_request(
        checkout_purpose=TEST_PURPOSE,
        resolved_canonical_tenant_id=TEST_TENANT_UUID,
        credential_profile=_make_profile(),
        environ=env,
    )
    assert entry.canonical_tenant_id == TEST_TENANT_UUID


# =============================================================================
# 2. Validator Unit Matrix — DENY (Env, JSON, Schema, UUID, Duplicates, Secrets)
# =============================================================================


@pytest.mark.parametrize(
    ("raw_json", "expected_reason"),
    [
        (None, "ALLOWLIST_ENV_MISSING_OR_EMPTY"),
        ("", "ALLOWLIST_ENV_MISSING_OR_EMPTY"),
        ("   \t\n ", "ALLOWLIST_ENV_MISSING_OR_EMPTY"),
        ("{broken-json", "ALLOWLIST_JSON_INVALID"),
        ("[]", "ALLOWLIST_SCHEMA_INVALID"),
        ('"string"', "ALLOWLIST_SCHEMA_INVALID"),
        ("null", "ALLOWLIST_SCHEMA_INVALID"),
        (json.dumps({"schema_version": 2, "environment": "production", "entries": [_make_entry()]}), "ALLOWLIST_SCHEMA_VERSION_INVALID"),
        (json.dumps({"schema_version": "1", "environment": "production", "entries": [_make_entry()]}), "ALLOWLIST_SCHEMA_VERSION_INVALID"),
        (json.dumps({"schema_version": True, "environment": "production", "entries": [_make_entry()]}), "ALLOWLIST_SCHEMA_VERSION_INVALID"),
        (json.dumps({"schema_version": 1.0, "environment": "production", "entries": [_make_entry()]}), "ALLOWLIST_SCHEMA_VERSION_INVALID"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": []}), "ALLOWLIST_ENTRIES_EMPTY_OR_INVALID"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": {}}), "ALLOWLIST_ENTRIES_EMPTY_OR_INVALID"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": ["bad"]}), "INVALID_ALLOWLIST_ENTRY"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": [_make_entry()], "secret_key": "do-not-store"}), "SECRET_FIELD_FORBIDDEN_IN_ALLOWLIST"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": [_make_entry(api_key="do-not-store")]}), "SECRET_FIELD_FORBIDDEN_IN_ALLOWLIST"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": [_make_entry(callback_token="do-not-store")]}), "SECRET_FIELD_FORBIDDEN_IN_ALLOWLIST"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": [_make_entry()], "extra": True}), "ALLOWLIST_SCHEMA_INVALID"),
        (json.dumps({"schema_version": 1, "environment": "production", "entries": [_make_entry(extra="x")]}), "INVALID_ALLOWLIST_ENTRY"),
    ],
)
def test_validator_deny_malformed_env_and_schema(raw_json, expected_reason, caplog):
    env: Dict[str, str] = {ENV_DEPLOYMENT_ENV: "production"}
    if raw_json is not None:
        env[ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON] = raw_json

    with caplog.at_level(logging.DEBUG):
        with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
            load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.error_code == ERROR_CODE_NOT_AUTHORIZED
    assert exc_info.value.http_status == 403
    assert exc_info.value.reason == expected_reason
    assert "do-not-store" not in caplog.text
    assert "do-not-store" not in str(exc_info.value)


@pytest.mark.parametrize(
    "missing_field",
    [
        "provider",
        "purpose",
        "channel",
        "canonical_tenant_id",
        "credential_profile_id",
        "expected_provider_account_id",
        "merchant_display_name",
    ],
)
def test_validator_deny_missing_required_entry_field(missing_field):
    entry = _make_entry()
    entry.pop(missing_field)
    env = _make_env(allowlist_obj=_make_allowlist_dict(entries=[entry]))
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.reason == "INVALID_ALLOWLIST_ENTRY"


@pytest.mark.parametrize(
    "bad_tenant_id",
    [
        "onlineboost",
        "shop",
        "11111111111141118111111111111111",
        "{11111111-1111-4111-8111-111111111111}",
        "urn:uuid:11111111-1111-4111-8111-111111111111",
        f" {TEST_TENANT_UUID}",
        "",
        123,
    ],
)
def test_validator_deny_non_uuid_canonical_tenant_id(bad_tenant_id):
    env = _make_env(
        allowlist_obj=_make_allowlist_dict(entries=[_make_entry(canonical_tenant_id=bad_tenant_id)])
    )
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.reason == "INVALID_CANONICAL_TENANT_ID"


@pytest.mark.parametrize(
    "entries",
    [
        [_make_entry(), _make_entry()],
        [_make_entry(), _make_entry(credential_profile_id=OTHER_PROFILE_ID, expected_provider_account_id=OTHER_ACCOUNT_ID)],
        [_make_entry(), _make_entry(canonical_tenant_id=OTHER_TENANT_UUID, expected_provider_account_id=OTHER_ACCOUNT_ID)],
        [_make_entry(), _make_entry(canonical_tenant_id=OTHER_TENANT_UUID, credential_profile_id=OTHER_PROFILE_ID)],
    ],
)
def test_validator_deny_duplicate_entries_fails_entire_config(entries):
    env = _make_env(allowlist_obj=_make_allowlist_dict(entries=entries))
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.reason == "ALLOWLIST_DUPLICATE_ENTRY"


@pytest.mark.parametrize(
    ("field", "value", "expected_reason"),
    [
        ("provider", "MIDTRANS", "ALLOWLIST_PROVIDER_INVALID"),
        ("provider", "xendit", "ALLOWLIST_PROVIDER_INVALID"),
        ("channel", "STATIC_QRIS", "ALLOWLIST_CHANNEL_INVALID"),
        ("channel", "INVOICE", "ALLOWLIST_CHANNEL_INVALID"),
        ("purpose", "", "INVALID_ALLOWLIST_ENTRY"),
        ("credential_profile_id", "   ", "INVALID_ALLOWLIST_ENTRY"),
        ("expected_provider_account_id", f" {TEST_ACCOUNT_ID} ", "INVALID_ALLOWLIST_ENTRY"),
        ("merchant_display_name", "", "INVALID_ALLOWLIST_ENTRY"),
    ],
)
def test_validator_deny_invalid_entry_values(field, value, expected_reason):
    env = _make_env(allowlist_obj=_make_allowlist_dict(entries=[_make_entry(**{field: value})]))
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.reason == expected_reason


# =============================================================================
# 3. Validator Unit Matrix — DENY (Environment Mismatch & Zero Fallback)
# =============================================================================


@pytest.mark.parametrize(
    ("deployment_env", "json_env", "extra_env"),
    [
        (None, "production", {"NODE_ENV": "production", "APP_ENV": "production"}),
        ("", "production", {"NODE_ENV": "production"}),
        ("   ", "production", {"NODE_ENV": "production"}),
        ("preview", "production", {"NODE_ENV": "production"}),
        ("staging", "production", {"NODE_ENV": "production"}),
        ("sandbox", "production", {}),
        ("Production", "production", {}),
        ("PROD", "production", {}),
        ("production", "Production", {}),
        ("production", "staging", {}),
        ("production", "", {}),
    ],
)
def test_validator_deny_environment_mismatch_without_node_env_fallback(deployment_env, json_env, extra_env):
    env = _make_env(
        deployment_env=deployment_env,
        allowlist_obj=_make_allowlist_dict(environment=json_env),
        extra=extra_env,
    )
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        load_xendit_first_party_allowlist(environ=env)
    assert exc_info.value.error_code == ERROR_CODE_NOT_AUTHORIZED
    assert exc_info.value.http_status == 403


# =============================================================================
# 4. Validator Unit Matrix — DENY (Identity / Profile / Purpose / Channel)
# =============================================================================


@pytest.mark.parametrize(
    ("purpose", "tenant_id", "profile_overrides", "provider", "channel", "expected_reason"),
    [
        (SAAS_PURPOSE, TEST_TENANT_UUID, {}, "XENDIT", "DYNAMIC_QRIS", "ALLOWLIST_TUPLE_NOT_ALLOWED"),
        ("UNKNOWN_PURPOSE", TEST_TENANT_UUID, {}, "XENDIT", "DYNAMIC_QRIS", "ALLOWLIST_TUPLE_NOT_ALLOWED"),
        ("", TEST_TENANT_UUID, {}, "XENDIT", "DYNAMIC_QRIS", "CHECKOUT_PURPOSE_MISSING_OR_INVALID"),
        (None, TEST_TENANT_UUID, {}, "XENDIT", "DYNAMIC_QRIS", "CHECKOUT_PURPOSE_MISSING_OR_INVALID"),
        (TEST_PURPOSE, "onlineboost", {}, "XENDIT", "DYNAMIC_QRIS", "INVALID_CANONICAL_TENANT_ID"),
        (TEST_PURPOSE, OTHER_TENANT_UUID, {"canonical_tenant_id": OTHER_TENANT_UUID}, "XENDIT", "DYNAMIC_QRIS", "ALLOWLIST_TUPLE_NOT_ALLOWED"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"credential_profile_id": OTHER_PROFILE_ID}, "XENDIT", "DYNAMIC_QRIS", "ALLOWLIST_TUPLE_NOT_ALLOWED"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"expected_provider_account_id": OTHER_ACCOUNT_ID}, "XENDIT", "DYNAMIC_QRIS", "ALLOWLIST_TUPLE_NOT_ALLOWED"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"profile_status": "SUSPENDED"}, "XENDIT", "DYNAMIC_QRIS", "CREDENTIAL_PROFILE_NOT_ACTIVE"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"profile_status": "REVOKED"}, "XENDIT", "DYNAMIC_QRIS", "CREDENTIAL_PROFILE_NOT_ACTIVE"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"environment": "sandbox"}, "XENDIT", "DYNAMIC_QRIS", "CREDENTIAL_PROFILE_ENVIRONMENT_MISMATCH"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"provider": "MIDTRANS"}, "XENDIT", "DYNAMIC_QRIS", "CREDENTIAL_PROFILE_PROVIDER_MISMATCH"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {"canonical_tenant_id": OTHER_TENANT_UUID}, "XENDIT", "DYNAMIC_QRIS", "CREDENTIAL_PROFILE_TENANT_MISMATCH"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {}, "XENDIT", "INVOICE", "CHANNEL_NOT_ALLOWED"),
        (TEST_PURPOSE, TEST_TENANT_UUID, {}, "MIDTRANS", "DYNAMIC_QRIS", "PROVIDER_NOT_ALLOWED"),
    ],
)
def test_validator_deny_identity_profile_and_purpose_mismatch(
    purpose,
    tenant_id,
    profile_overrides,
    provider,
    channel,
    expected_reason,
):
    env = _make_env()
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=purpose,
            resolved_canonical_tenant_id=tenant_id,
            credential_profile=_make_profile(**profile_overrides),
            provider=provider,
            channel=channel,
            environ=env,
        )
    assert exc_info.value.error_code == ERROR_CODE_NOT_AUTHORIZED
    assert exc_info.value.http_status == 403
    assert exc_info.value.reason == expected_reason


def test_validator_deny_production_profile_in_staging_env():
    env = _make_env(
        deployment_env="staging",
        allowlist_obj=_make_allowlist_dict(environment="staging"),
    )
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=TEST_PURPOSE,
            resolved_canonical_tenant_id=TEST_TENANT_UUID,
            credential_profile=_make_profile(environment="production"),
            environ=env,
        )
    assert exc_info.value.reason == "CREDENTIAL_PROFILE_ENVIRONMENT_MISMATCH"


def test_validator_deny_missing_db_profile():
    with pytest.raises(XenditFirstPartyAllowlistError) as exc_info:
        validate_first_party_xendit_dynamic_qris_request(
            checkout_purpose=TEST_PURPOSE,
            resolved_canonical_tenant_id=TEST_TENANT_UUID,
            credential_profile=None,
            environ=_make_env(),
        )
    assert exc_info.value.reason == "CREDENTIAL_PROFILE_MISSING"


def test_should_enforce_skips_non_xendit_provider():
    assert should_enforce_first_party_xendit_allowlist(
        provider="DUITKU",
        adapter_env="production",
        adapter_is_sandbox=False,
        checkout_purpose_supplied=True,
        environ=_make_env(),
    ) is False


# =============================================================================
# 5. FastAPI Route-Level Enforcement (0 intent calls & 0 Xendit calls on DENY)
# =============================================================================


@pytest.mark.asyncio
async def test_route_allow_valid_first_party_xendit_tuple_reaches_intent_and_adapter(monkeypatch):
    monkeypatch.setenv(ENV_DEPLOYMENT_ENV, "production")
    monkeypatch.setenv(ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON, json.dumps(_make_allowlist_dict()))

    profile = _make_profile()
    adapter = _make_adapter(profile=profile)
    auth_ctx = _make_auth_ctx()
    tenant_ctx = TenantRuntimeContext(tenant_id=TEST_TENANT_UUID, slug="test-first-party", name="Test")
    fake_conn = MagicMock()
    fake_lifecycle = MagicMock()
    fake_lifecycle.initiate_or_reconcile_intent = MagicMock(
        return_value={"id": "33333333-3333-4333-8333-333333333333", "idempotency_key": "ik-fp-allow", "is_reused": False}
    )
    fake_lifecycle.mark_provider_result = MagicMock(return_value={"id": "33333333-3333-4333-8333-333333333333"})

    with (
        patch.object(payment_route, "get_db_connection", return_value=fake_conn),
        patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=auth_ctx),
        patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", new=AsyncMock(return_value=tenant_ctx)),
        patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
        patch("app.services.payment_intent_lifecycle.PaymentIntentLifecycleService", return_value=fake_lifecycle),
    ):
        transport = httpx.ASGITransport(app=_make_test_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": "ik-fp-allow"},
                json={
                    "tenant_slug": "test-first-party",
                    "external_id": "ORD-FP-TEST-001",
                    "amount": 249000,
                    "product_name": "OB-BATCH1-249K",
                    "checkout_purpose": TEST_PURPOSE,
                },
            )

    assert resp.status_code == 200, resp.text
    assert fake_lifecycle.initiate_or_reconcile_intent.call_count == 1
    assert adapter.create_dynamic_qris.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_name", "deployment_env", "allowlist_json", "body_override", "headers_extra", "profile_overrides", "auth_tenant_id", "ctx_tenant_id", "expected_code"),
    [
        ("saas_billing_shop_denied_in_prod", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": SAAS_PURPOSE}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("saas_billing_shop_denied_in_staging", "staging", json.dumps(_make_allowlist_dict(environment="staging")), {"checkout_purpose": SAAS_PURPOSE}, {}, {"environment": "sandbox"}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("missing_purpose_denied_in_prod", "production", json.dumps(_make_allowlist_dict()), {}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("missing_allowlist_env_denied", "production", None, {"checkout_purpose": TEST_PURPOSE}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("invalid_json_env_denied", "production", "{bad", {"checkout_purpose": TEST_PURPOSE}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("env_mismatch_preview_denied", "preview", json.dumps(_make_allowlist_dict(environment="production")), {"checkout_purpose": TEST_PURPOSE}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("other_active_tenant_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {}, {"canonical_tenant_id": OTHER_TENANT_UUID}, OTHER_TENANT_UUID, OTHER_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("different_profile_id_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {}, {"credential_profile_id": OTHER_PROFILE_ID}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("different_account_id_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {}, {"expected_provider_account_id": OTHER_ACCOUNT_ID}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("inactive_profile_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {}, {"profile_status": "SUSPENDED"}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("non_dynamic_qris_channel_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE, "metadata": {"channel": "INVOICE"}}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("unsigned_purpose_header_denied", "production", json.dumps(_make_allowlist_dict()), {}, {"X-Checkout-Purpose": TEST_PURPOSE}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("conflicting_purpose_header_denied", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {"X-Checkout-Purpose": SAAS_PURPOSE}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("conflicting_payload_and_meta_purpose", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE, "metadata": {"checkout_purpose": SAAS_PURPOSE}}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
        ("spoofed_profile_id_in_metadata", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE, "metadata": {"credential_profile_id": TEST_PROFILE_ID}}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN"),
        ("spoofed_account_id_in_metadata", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE, "metadata": {"expected_provider_account_id": TEST_ACCOUNT_ID}}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN"),
        ("spoofed_canonical_tenant_in_metadata", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE, "metadata": {"canonical_tenant_id": OTHER_TENANT_UUID}}, {}, {}, TEST_TENANT_UUID, TEST_TENANT_UUID, "CLIENT_ACCOUNT_OVERRIDE_FORBIDDEN"),
        ("tenant_ctx_mismatch_auth_ctx", "production", json.dumps(_make_allowlist_dict()), {"checkout_purpose": TEST_PURPOSE}, {}, {}, TEST_TENANT_UUID, OTHER_TENANT_UUID, ERROR_CODE_NOT_AUTHORIZED),
    ],
)
async def test_route_deny_matrix_zero_intent_and_zero_xendit_calls(
    monkeypatch,
    case_name,
    deployment_env,
    allowlist_json,
    body_override,
    headers_extra,
    profile_overrides,
    auth_tenant_id,
    ctx_tenant_id,
    expected_code,
):
    if deployment_env is None:
        monkeypatch.delenv(ENV_DEPLOYMENT_ENV, raising=False)
    else:
        monkeypatch.setenv(ENV_DEPLOYMENT_ENV, deployment_env)
    if allowlist_json is None:
        monkeypatch.delenv(ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON, raising=False)
    else:
        monkeypatch.setenv(ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON, allowlist_json)

    profile = _make_profile(**profile_overrides)
    adapter = _make_adapter(profile=profile, canonical_tenant_id=auth_tenant_id)
    auth_ctx = _make_auth_ctx(canonical_tenant_id=auth_tenant_id)
    tenant_ctx = TenantRuntimeContext(tenant_id=ctx_tenant_id, slug="test-first-party", name="Test")
    fake_conn = MagicMock()
    fake_lifecycle = MagicMock()
    fake_lifecycle.initiate_or_reconcile_intent = MagicMock()

    body: Dict[str, Any] = {
        "tenant_slug": "test-first-party",
        "external_id": "ORD-FP-DENY-001",
        "amount": 249000,
        "product_name": "OB-BATCH1-249K",
    }
    body.update(body_override)
    headers = {"Idempotency-Key": f"ik-deny-{case_name}", **headers_extra}

    with (
        patch.object(payment_route, "get_db_connection", return_value=fake_conn),
        patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=auth_ctx),
        patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", new=AsyncMock(return_value=tenant_ctx)),
        patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
        patch("app.services.payment_intent_lifecycle.PaymentIntentLifecycleService", return_value=fake_lifecycle),
    ):
        transport = httpx.ASGITransport(app=_make_test_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post("/api/v1/payments/qris/create", headers=headers, json=body)

    assert resp.status_code == 403, f"{case_name}: expected 403, got {resp.status_code} ({resp.text})"
    assert resp.json()["detail"]["error_code"] == expected_code, case_name
    assert fake_lifecycle.initiate_or_reconcile_intent.call_count == 0, f"{case_name}: intent must not be created"
    assert adapter.create_dynamic_qris.await_count == 0, f"{case_name}: Xendit must not be called"


@pytest.mark.asyncio
async def test_route_non_xendit_provider_not_blocked_by_xendit_allowlist(monkeypatch):
    monkeypatch.setenv(ENV_DEPLOYMENT_ENV, "production")
    monkeypatch.delenv(ENV_XENDIT_FIRST_PARTY_ALLOWLIST_JSON, raising=False)

    adapter = MagicMock()
    adapter.provider = "DUITKU"
    adapter.env = "production"
    adapter.is_sandbox = False
    adapter.credential_profile = None
    adapter.credential_profile_id = None
    adapter.canonical_tenant_id = OTHER_TENANT_UUID
    adapter.create_dynamic_qris = AsyncMock(
        return_value={
            "status": "ACTIVE",
            "external_id": "ORD-DK-001",
            "amount": 100000,
            "qr_string": "000201DUITKU",
            "qr_code_url": "https://example.invalid/dk.png",
            "expired_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat(),
        }
    )
    auth_ctx = _make_auth_ctx(canonical_tenant_id=OTHER_TENANT_UUID, canonical_tenant_slug="merchant-duitku")
    tenant_ctx = TenantRuntimeContext(tenant_id=OTHER_TENANT_UUID, slug="merchant-duitku", name="Merchant Duitku")
    fake_conn = MagicMock()
    fake_lifecycle = MagicMock()
    fake_lifecycle.initiate_or_reconcile_intent = MagicMock(
        return_value={"id": "44444444-4444-4444-8444-444444444444", "idempotency_key": "ik-dk-001", "is_reused": False}
    )
    fake_lifecycle.mark_provider_result = MagicMock(return_value={"id": "44444444-4444-4444-8444-444444444444"})

    with (
        patch.object(payment_route, "get_db_connection", return_value=fake_conn),
        patch("app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request", return_value=auth_ctx),
        patch("app.services.tenant_context_resolver.tenant_context_resolver.resolve_context", new=AsyncMock(return_value=tenant_ctx)),
        patch("app.services.payment.factory.PaymentAdapterFactory.resolve", return_value=adapter),
        patch("app.services.payment_intent_lifecycle.PaymentIntentLifecycleService", return_value=fake_lifecycle),
    ):
        transport = httpx.ASGITransport(app=_make_test_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": "ik-dk-001"},
                json={
                    "tenant_slug": "merchant-duitku",
                    "external_id": "ORD-DK-001",
                    "amount": 100000,
                    "product_name": "SKU-MERCHANT-1",
                },
            )

    assert resp.status_code == 200, resp.text
    assert fake_lifecycle.initiate_or_reconcile_intent.call_count == 1
    assert adapter.create_dynamic_qris.await_count == 1
