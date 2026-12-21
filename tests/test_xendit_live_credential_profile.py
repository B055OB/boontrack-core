"""Global Live Xendit authorization through tenant-bound active credential profiles."""

import pytest
from unittest.mock import patch

from app.schemas.context import TenantRuntimeContext
from app.core.security.payment_auth_guard import CredentialProfileMapper
from app.services.payment.base import PaymentAuthorizationError, PaymentConfigurationError
from app.services.payment.factory import PaymentAdapterFactory
from app.services.payment.gateway_xendit import XenditAdapter


TENANT_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TENANT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
PROFILE_ID = "cred_xendit_primary"
SECRET_REF = "vault://tenants/global/xendit/active"


def _tenant_context(
    *,
    tenant_id: str = TENANT_A,
    environment: str = "production",
    profile_status: str = "ACTIVE",
    active_secrets=None,
    active_provider: str = "XENDIT",
):
    if active_secrets is None:
        active_secrets = [
            {
                "secret_version_id": "xnd-secret-v1",
                "secret_ref": SECRET_REF,
                "status": "ACTIVE",
                "created_at_utc": "2026-12-01T00:00:00Z",
            }
        ]
    return TenantRuntimeContext(
        tenant_id=tenant_id,
        slug="shop-alpha",
        name="Shop Alpha",
        metadata={
            "payment_config": {
                "mode": "NATIVE_PG",
                "active_provider": active_provider,
                "credential_profiles": {
                    PROFILE_ID: {
                        "credential_profile_id": PROFILE_ID,
                        "canonical_tenant_id": tenant_id,
                        "provider": "XENDIT",
                        "verification_method": "XENDIT_CALLBACK_TOKEN",
                        "expected_provider_account_id": "xnd_business_profile_a",
                        "environment": environment,
                        "profile_status": profile_status,
                        "updated_at_utc": "2026-12-01T00:00:00Z",
                        "verification_secrets": active_secrets,
                    }
                },
            }
        },
    )


def _mapper(*, environment="production", extra_secrets=None):
    vault = {SECRET_REF: "test-profile-secret-outbound-and-callback"}
    if extra_secrets:
        vault.update(extra_secrets)
    return CredentialProfileMapper(vault_store=vault, runtime_environment=environment)


def test_factory_uses_active_provider_and_tenant_profile_for_live_xendit():
    ctx = _tenant_context()
    mapper = _mapper()
    # Global env mode is deliberately sandbox: profile environment is the authority.
    with patch.dict("os.environ", {"XENDIT_ENV": "sandbox"}, clear=False):
        adapter = PaymentAdapterFactory.resolve(ctx, credential_mapper=mapper)

    assert isinstance(adapter, XenditAdapter)
    assert adapter.env == "production"
    assert adapter.is_sandbox is False
    assert adapter.credential_profile_id == PROFILE_ID
    assert adapter.canonical_tenant_id == TENANT_A
    assert adapter.secret_key == "test-profile-secret-outbound-and-callback"
    assert adapter.callback_token == "test-profile-secret-outbound-and-callback"
    adapter._assert_sandbox_only()


def test_live_adapter_requires_matching_canonical_tenant_and_profile_binding():
    ctx = _tenant_context()
    adapter = PaymentAdapterFactory.resolve(ctx, credential_mapper=_mapper())

    with pytest.raises(PaymentConfigurationError, match="CREDENTIAL_PROFILE_TENANT_MISMATCH"):
        import asyncio
        asyncio.run(
            adapter.create_dynamic_qris(
                external_id="ORD-A-001",
                amount=100000,
                tenant_id="shop-alpha",
                metadata={
                    "canonical_tenant_id": TENANT_B,
                    "credential_profile_id": PROFILE_ID,
                    "merchant_slug": "shop-alpha",
                },
            )
        )


def test_factory_rejects_profile_belonging_to_another_tenant():
    ctx = _tenant_context()
    wrong_profile = _tenant_context(tenant_id=TENANT_B).metadata["payment_config"]["credential_profiles"][PROFILE_ID]
    ctx.metadata["payment_config"]["credential_profiles"][PROFILE_ID] = wrong_profile

    with pytest.raises(PaymentAuthorizationError, match="CREDENTIAL_PROFILE_TENANT_MISMATCH"):
        PaymentAdapterFactory.resolve(ctx, credential_mapper=_mapper())


def test_factory_rejects_multiple_active_secret_versions():
    secrets = [
        {
            "secret_version_id": "xnd-secret-v1",
            "secret_ref": SECRET_REF,
            "status": "ACTIVE",
            "created_at_utc": "2026-12-01T00:00:00Z",
        },
        {
            "secret_version_id": "xnd-secret-v2",
            "secret_ref": "vault://tenants/global/xendit/active-v2",
            "status": "ACTIVE",
            "created_at_utc": "2026-12-02T00:00:00Z",
        },
    ]
    ctx = _tenant_context(active_secrets=secrets)
    mapper = _mapper(extra_secrets={"vault://tenants/global/xendit/active-v2": "test-second-secret"})

    with pytest.raises(PaymentAuthorizationError, match="AMBIGUOUS_CREDENTIAL_SECRET_VERSION"):
        PaymentAdapterFactory.resolve(ctx, credential_mapper=mapper)


def test_factory_rejects_inactive_profile():
    ctx = _tenant_context(profile_status="SUSPENDED")
    with pytest.raises(PaymentAuthorizationError):
        PaymentAdapterFactory.resolve(ctx, credential_mapper=_mapper())


def test_factory_rejects_legacy_live_without_active_profile():
    ctx = TenantRuntimeContext(
        tenant_id=TENANT_A,
        slug="shop-alpha",
        name="Shop Alpha",
        metadata={"payment_config": {"provider": "XENDIT", "secret_key": "legacy-live-key"}},
    )
    with pytest.raises(PaymentAuthorizationError, match="CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION"):
        PaymentAdapterFactory.resolve(ctx, credential_mapper=_mapper())


def test_direct_production_adapter_without_profile_fails_closed():
    adapter = XenditAdapter(secret_key="test-live-key", is_sandbox=False)
    with pytest.raises(PaymentConfigurationError, match="CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION"):
        adapter._assert_sandbox_only()


@pytest.mark.asyncio
async def test_dynamic_qris_has_no_implicit_default_tenant():
    adapter = XenditAdapter(secret_key="test-sandbox-key", is_sandbox=True)
    with pytest.raises(PaymentConfigurationError, match="TENANT_CONTEXT_REQUIRED"):
        await adapter.create_dynamic_qris(
            external_id="ORD-NO-TENANT",
            amount=50000,
            tenant_id=None,
        )
