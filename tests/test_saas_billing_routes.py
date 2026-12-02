import json
import unittest
from unittest.mock import patch

from app.services.payment.base import TransactionResponse
from app.services.saas_billing_xendit import SaaSXenditProfileError, SaaSXenditProvider, SaaSXenditSandboxProfile
from app.routes.saas_billing_routes import (
    create_saas_payment_intent,
    read_saas_billing_catalog,
    receive_saas_xendit_webhook,
    saas_billing_router,
)


class _Request:
    def __init__(self, payload=None, headers=None, raw_body=None):
        self._payload = payload or {}
        self.headers = headers or {}
        self._raw_body = raw_body if raw_body is not None else json.dumps(self._payload).encode("utf-8")

    async def body(self):
        return self._raw_body

    async def json(self):
        return self._payload


class TestSaaSBillingRoutesFailClosed(unittest.IsolatedAsyncioTestCase):
    async def test_catalog_route_exposes_canonical_15_shop_skus_only(self):
        with patch.dict("os.environ", {"META_TEMPLATE_BROADCAST_MODULE": "NOT_READY"}):
            response = await read_saas_billing_catalog("SHOP")
        payload = json.loads(response.body)
        items = {item["sku"]: item for item in payload["items"]}
        self.assertEqual(len(items), 15)
        self.assertIn("SHOP-TIER-STARTER-M30", items)
        self.assertIn("SHOP-TIER-TEAM-SCALE-M30", items)
        self.assertNotIn("TEAM_SCALE", items)
        self.assertNotIn("SHOP_STARTER_GROWTH_BUNDLE", items)
        self.assertEqual(payload["currency"], "IDR")
        self.assertFalse(items["SHOP-ADDON-WABA-BROADCAST-M30"]["sellable"])
        self.assertNotIn("official", items["SHOP-ADDON-WABA-BROADCAST-M30"]["display_name"].lower())

    async def test_catalog_route_exposes_included_skus_and_ai_quotas(self):
        response = await read_saas_billing_catalog("SHOP")
        payload = json.loads(response.body)
        items = {item["sku"]: item for item in payload["items"]}
        self.assertEqual(items["SHOP-TIER-STARTER-M30"]["included_addon_skus"], [])
        self.assertEqual(items["SHOP-TIER-ADS-PERFORMANCE-M30"]["included_addon_skus"], ["SHOP-ADDON-DYNAMIC-QRIS-M30"])
        self.assertEqual(items["SHOP-TIER-ADS-PERFORMANCE-M30"]["ai_session_quota"], 300)
        self.assertEqual(items["SHOP-TIER-TEAM-SCALE-M30"]["cs_seat_limit"], 10)
        self.assertEqual(items["SHOP-TIER-TEAM-SCALE-M30"]["ai_session_quota"], 600)
        self.assertEqual(items["SHOP-ADDON-BOT-HYBRID-M30"]["ai_session_quota"], 100)
        self.assertEqual(items["SHOP-ADDON-RESELLER-50-M30"]["max_per_account"], 1)

    async def test_payment_intent_route_respects_pending_tax_gate_when_configured_pending(self):
        with patch.dict("os.environ", {"SAAS_BILLING_TAX_POLICY_STATUS": "PENDING"}):
            response = await create_saas_payment_intent(
                _Request({
                    "product": "STUDIO",
                    "quote_id": "sq_ci_test",
                    "request_reference": "ref-001",
                    "idempotency_key": "idem-key-0001",
                })
            )
        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(payload["error"]["code"], "BILLING_TAX_POLICY_PENDING")

    async def test_xendit_webhook_fails_closed_without_dedicated_saas_profile(self):
        with patch.dict("os.environ", {"SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN": ""}):
            response = await receive_saas_xendit_webhook(_Request({}, {}))
        payload = json.loads(response.body)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["error"]["code"], "BILLING_PROVIDER_PROFILE_UNAVAILABLE")

    def test_saas_xendit_profile_is_separate_from_onlineboost_credentials(self):
        env = {
            "SAAS_XENDIT_ENV": "sandbox",
            "SAAS_XENDIT_SANDBOX_PROFILE_ID": "saas-staging-xendit",
            "SAAS_XENDIT_SANDBOX_SECRET_KEY": "saas_sandbox_secret_key_123456",
            "SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN": "saas_sandbox_callback_token_123456",
            "SAAS_XENDIT_SANDBOX_BUSINESS_ID": "business_saas_staging",
            "SAAS_XENDIT_SANDBOX_API_URL": "https://api.xendit.co",
            "SAAS_XENDIT_SANDBOX_WEBHOOK_URL": "https://api-staging.boontrack.com/api/v1/saas-billing/webhooks/xendit",
            "XENDIT_SECRET_KEY": "onlineboost_secret_key_123456",
            "XENDIT_CALLBACK_TOKEN": "onlineboost_callback_token_123456",
        }
        profile = SaaSXenditSandboxProfile.from_env(env)
        self.assertEqual(profile.environment, "sandbox")
        self.assertNotEqual(profile.secret_key, env["XENDIT_SECRET_KEY"])
        self.assertNotEqual(profile.callback_token, env["XENDIT_CALLBACK_TOKEN"])

    def test_saas_xendit_profile_rejects_onlineboost_secret_reuse(self):
        env = {
            "SAAS_XENDIT_ENV": "sandbox",
            "SAAS_XENDIT_SANDBOX_PROFILE_ID": "saas-staging-xendit",
            "SAAS_XENDIT_SANDBOX_SECRET_KEY": "onlineboost_secret_key_123456",
            "SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN": "saas_sandbox_callback_token_123456",
            "SAAS_XENDIT_SANDBOX_BUSINESS_ID": "business_saas_staging",
            "SAAS_XENDIT_SANDBOX_WEBHOOK_URL": "https://api-staging.boontrack.com/api/v1/saas-billing/webhooks/xendit",
            "XENDIT_SECRET_KEY": "onlineboost_secret_key_123456",
        }
        with self.assertRaisesRegex(SaaSXenditProfileError, "BILLING_ONLINEBOOST_CREDENTIAL_REUSE_FORBIDDEN"):
            SaaSXenditSandboxProfile.from_env(env)

    async def test_saas_provider_forwards_expires_at_and_omits_checkout_url(self):
        env = {
            "SAAS_XENDIT_ENV": "sandbox",
            "SAAS_XENDIT_SANDBOX_PROFILE_ID": "saas-staging-xendit",
            "SAAS_XENDIT_SANDBOX_SECRET_KEY": "saas_sandbox_secret_key_123456",
            "SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN": "saas_sandbox_callback_token_123456",
            "SAAS_XENDIT_SANDBOX_BUSINESS_ID": "business_saas_staging",
            "SAAS_XENDIT_SANDBOX_API_URL": "https://api.xendit.co",
            "SAAS_XENDIT_SANDBOX_WEBHOOK_URL": "https://api-staging.boontrack.com/api/v1/saas-billing/webhooks/xendit",
            "XENDIT_SECRET_KEY": "onlineboost_secret_key_123456",
            "XENDIT_CALLBACK_TOKEN": "onlineboost_callback_token_123456",
        }
        profile = SaaSXenditSandboxProfile.from_env(env)
        captured = {}

        class FakeAdapter:
            def __init__(self, **kwargs):
                captured["adapter_kwargs"] = kwargs
                self.api_url = ""

            async def create_transaction(self, request):
                captured["request"] = request
                return TransactionResponse(
                    transaction_id="qr_ci_123",
                    order_id=request.order_id,
                    status="PENDING",
                    payment_method="DYNAMIC_QRIS",
                    amount=request.amount,
                    payment_url="https://checkout.xendit.co/qr-ci",
                    qr_string="00020101021226580011ID.XENDIT.WWW",
                    qr_image_url="https://cdn.example.test/qr.png",
                    raw_response={
                        "reference_id": request.order_id,
                        "currency": "IDR",
                        "expires_at": request.metadata.get("expires_at"),
                    },
                )

        provider = SaaSXenditProvider(profile=profile, adapter_factory=FakeAdapter)
        result = await provider.create_dynamic_qris(
            purchase_reference="saas-ci-reference-001",
            amount_idr=299000,
            description="Ads Performance M30",
            expires_at="2026-12-02T15:00:00+00:00",
        )
        self.assertEqual(result["provider"], "XENDIT")
        self.assertEqual(result["amount_idr"], 299000)
        self.assertEqual(result["expires_at"], "2026-12-02T15:00:00+00:00")
        self.assertNotIn("checkout_url", result)
        self.assertEqual(captured["request"].metadata["expires_at"], "2026-12-02T15:00:00+00:00")
        self.assertEqual(captured["request"].metadata["callback_url"], profile.webhook_url)
        self.assertEqual(captured["adapter_kwargs"]["env"], "sandbox")

    def test_router_registers_core_saas_billing_contract_paths(self):
        paths = {route.path for route in saas_billing_router.routes}
        self.assertIn("/api/v1/saas-billing/catalog", paths)
        self.assertIn("/api/v1/saas-billing/quotes", paths)
        self.assertIn("/api/v1/saas-billing/payment-intents", paths)
        self.assertIn("/api/v1/saas-billing/payment-intents/{intent_id}", paths)
        self.assertIn("/api/v1/saas-billing/webhooks/xendit", paths)


if __name__ == "__main__":
    unittest.main()
