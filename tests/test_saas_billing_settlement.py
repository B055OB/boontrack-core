import json
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.schemas.saas_billing import SaaSProduct, SaaSQuoteLineRequest
from app.services.saas_billing_catalog import TaxPolicy, quote_catalog_items
from app.services.saas_billing_reconciliation import SaaSBillingReconciliationService
from app.services.saas_billing_repository import SaaSBillingRepository
from app.services.saas_billing_settlement import SaaSBillingSettlementRepository, SaaSSettlementError
from app.services.saas_billing_webhook_security import sign_saas_webhook_ed25519
from app.workers.saas_billing_outbox_consumer import SaaSOutboxConsumer


@unittest.skipUnless(os.environ.get("CI") == "true", "requires disposable CI PostgreSQL")
class TestSaaSBillingP0PostgresE2E(unittest.IsolatedAsyncioTestCase):
    TENANT_ID = "00000000-0000-0000-0000-00000000000a"
    PROFILE_ID = "ci-xendit-saas-sandbox"
    BUSINESS_ID = "ci-saas-xendit-business"

    def setUp(self):
        self.suffix = uuid4().hex
        self.reference = "saas-e2e-" + self.suffix
        self.idempotency_key = "saas-e2e-idem-" + self.suffix
        self.repository = SaaSBillingRepository()
        self.quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[
                SaaSQuoteLineRequest(sku="SHOP-ADDON-DYNAMIC-QRIS-M30"),
                SaaSQuoteLineRequest(sku="SHOP-ADDON-BOOKING-PRO-M30"),
            ],
            tax_policy=TaxPolicy(
                status="APPROVED",
                mode="EXCLUSIVE",
                rate_bps=0,
                policy_id="CI-APPROVED-TAX-POLICY",
            ),
        )

    def _create_purchase(self):
        purchase = self.repository.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference=self.reference,
            idempotency_key=self.idempotency_key,
            quote=self.quote,
            tax_policy_id="CI-APPROVED-TAX-POLICY",
            credential_profile_id=self.PROFILE_ID,
        )
        return purchase

    async def test_multi_sku_outbox_qris_reconciliation_settlement_and_activation(self):
        from app.core.database import get_db_connection

        purchase = self._create_purchase()
        self.assertFalse(purchase["reused"])
        purchase_id = purchase["id"]
        self.assertEqual(self.quote.subtotal_idr, 118000)

        class FakeProvider:
            profile = SimpleNamespace(
                profile_id=TestSaaSBillingP0PostgresE2E.PROFILE_ID,
                business_id=TestSaaSBillingP0PostgresE2E.BUSINESS_ID,
            )

            def __init__(self):
                self.adapter = self

            async def create_dynamic_qris(self, *, purchase_reference, amount_idr, description, expires_at=None):
                return {
                    "provider": "XENDIT",
                    "environment": "sandbox",
                    "profile_id": self.profile.profile_id,
                    "provider_qr_id": "invoice-" + purchase_reference,
                    "qr_string": "00020101021226580011ID.XENDIT.WWW" + purchase_reference,
                    "expires_at": expires_at or "2026-12-03T00:00:00+00:00",
                    "amount_idr": amount_idr,
                    "status": "PENDING",
                }

            async def check_status(self, invoice_id):
                return SimpleNamespace(
                    status="SUCCESS",
                    amount=118000,
                    raw_response={
                        "id": invoice_id,
                        "external_id": purchase_id,
                        "business_id": self.profile.business_id,
                        "status": "PAID",
                        "amount": 118000,
                        "paid_amount": 118000,
                        "currency": "IDR",
                        "payment_method": "QRIS",
                    },
                )

        consumer = SaaSOutboxConsumer(
            connection_factory=get_db_connection,
            provider_factory=FakeProvider,
            worker_id="ci-saas-e2e-worker",
        )
        initiated = await consumer.process_one()
        self.assertTrue(initiated["processed"])
        self.assertEqual(initiated["payment_status"], "ACTIVE")

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT p.provider_invoice_id, pi.qr_string, p.payment_status
                    FROM public.saas_billing_purchases p
                    JOIN public.payment_intents pi ON pi.id = p.payment_intent_id
                    WHERE p.id = %s;
                    """,
                    (purchase_id,),
                )
                invoice_id, qr_string, payment_status = cur.fetchone()
                self.assertEqual(invoice_id, "invoice-" + purchase_id)
                self.assertTrue(str(qr_string).startswith("000201010212"))
                self.assertEqual(payment_status, "ACTIVE")
                cur.execute(
                    """
                    SELECT COUNT(*) FROM public.payment_outbox_events
                    WHERE event_id = %s AND delivery_status = 'DELIVERED';
                    """,
                    ("saas-payment-intent:" + purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 1)
        finally:
            conn.close()

        settlement_repo = SaaSBillingSettlementRepository(connection_factory=get_db_connection)
        reconciliation = SaaSBillingReconciliationService(
            connection_factory=get_db_connection,
            provider_factory=FakeProvider,
            settlement_repository=settlement_repo,
        )
        reconciled = await reconciliation.reconcile_purchase(purchase_id)
        self.assertTrue(reconciled["reconciled"])
        self.assertEqual(reconciled["status"], "PAID")

        duplicate_payload = {
            "id": "invoice-" + purchase_id,
            "external_id": purchase_id,
            "business_id": self.BUSINESS_ID,
            "status": "PAID",
            "amount": 118000,
            "paid_amount": 118000,
            "currency": "IDR",
            "payment_method": "QRIS",
        }
        duplicate = settlement_repo.settle_xendit_paid_event(
            duplicate_payload,
            credential_profile_id=self.PROFILE_ID,
            business_id=self.BUSINESS_ID,
        )
        self.assertTrue(duplicate["duplicate"])
        tampered_replay = dict(duplicate_payload, amount=118001)
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_AMOUNT_MISMATCH"):
            settlement_repo.settle_xendit_paid_event(
                tampered_replay,
                credential_profile_id=self.PROFILE_ID,
                business_id=self.BUSINESS_ID,
            )

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT sku, amount_idr FROM public.saas_billing_ledger_entries
                    WHERE purchase_id = %s ORDER BY sku;
                    """,
                    (purchase_id,),
                )
                ledger = cur.fetchall()
                self.assertEqual(len(ledger), 2)
                self.assertEqual({row[0] for row in ledger}, {
                    "SHOP-ADDON-DYNAMIC-QRIS-M30", "SHOP-ADDON-BOOKING-PRO-M30"
                })
                self.assertEqual(sum(row[1] for row in ledger), 118000)
                cur.execute(
                    """
                    SELECT COUNT(*) FROM public.saas_billing_webhook_events
                    WHERE purchase_id = %s AND processing_status = 'PROCESSED';
                    """,
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 1)
        finally:
            conn.close()

        activated = await consumer.process_one()
        self.assertTrue(activated["processed"])
        self.assertEqual(activated["activated_entitlements"], 2)

        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COUNT(*) FROM public.saas_billing_entitlement_events
                    WHERE purchase_id = %s AND event_status = 'ACTIVATED';
                    """,
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 2)
                cur.execute(
                    """
                    SELECT COUNT(*) FROM public.payment_outbox_events
                    WHERE event_id = %s AND delivery_status = 'DELIVERED';
                    """,
                    ("saas-entitlement-activate:" + purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 1)
        finally:
            conn.close()

        no_more = await consumer.process_one()
        self.assertFalse(no_more["processed"])

    def test_wrong_provider_business_cannot_settle(self):
        from app.core.database import get_db_connection

        purchase = self._create_purchase()
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.saas_billing_purchases
                    SET provider_invoice_id = %s
                    WHERE id = %s;
                    """,
                    ("invoice-" + purchase["id"], purchase["id"]),
                )
            conn.commit()
        finally:
            conn.close()

        callback = {
            "id": "invoice-" + purchase["id"],
            "external_id": purchase["id"],
            "business_id": "some-other-business",
            "status": "PAID",
            "amount": 118000,
            "currency": "IDR",
        }
        settlement = SaaSBillingSettlementRepository()
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_BUSINESS_MISMATCH"):
            settlement.settle_xendit_paid_event(
                callback,
                credential_profile_id=self.PROFILE_ID,
                business_id=self.BUSINESS_ID,
            )

    def test_settlement_transaction_rolls_back_all_records_when_activation_outbox_insert_fails(self):
        from app.core.database import get_db_connection

        purchase = self._create_purchase()
        purchase_id = purchase["id"]
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.saas_billing_purchases SET provider_invoice_id = %s WHERE id = %s;",
                    ("invoice-" + purchase_id, purchase_id),
                )
                cur.execute(
                    """
                    CREATE OR REPLACE FUNCTION public.ci_force_saas_activation_outbox_failure()
                    RETURNS trigger LANGUAGE plpgsql AS 'BEGIN
                        IF NEW.event_type = ''SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED'' THEN
                            RAISE EXCEPTION ''CI_FORCED_SAAS_ACTIVATION_OUTBOX_FAILURE'';
                        END IF;
                        RETURN NEW;
                    END;'
                    """
                )
                cur.execute(
                    "DROP TRIGGER IF EXISTS ci_force_saas_activation_outbox_failure ON public.payment_outbox_events;"
                )
                cur.execute(
                    """
                    CREATE TRIGGER ci_force_saas_activation_outbox_failure
                    BEFORE INSERT ON public.payment_outbox_events
                    FOR EACH ROW EXECUTE FUNCTION public.ci_force_saas_activation_outbox_failure();
                    """
                )
            conn.commit()
        finally:
            conn.close()

        payload = {
            "id": "invoice-" + purchase_id,
            "external_id": purchase_id,
            "business_id": self.BUSINESS_ID,
            "status": "PAID",
            "amount": 118000,
            "currency": "IDR",
        }
        try:
            with self.assertRaisesRegex(SaaSSettlementError, "BILLING_SETTLEMENT_TRANSACTION_FAILED"):
                SaaSBillingSettlementRepository().settle_xendit_paid_event(
                    payload,
                    credential_profile_id=self.PROFILE_ID,
                    business_id=self.BUSINESS_ID,
                )
        finally:
            cleanup = get_db_connection()
            try:
                with cleanup.cursor() as cur:
                    cur.execute(
                        "DROP TRIGGER IF EXISTS ci_force_saas_activation_outbox_failure ON public.payment_outbox_events;"
                    )
                    cur.execute(
                        "DROP FUNCTION IF EXISTS public.ci_force_saas_activation_outbox_failure();"
                    )
                cleanup.commit()
            finally:
                cleanup.close()

        verify = get_db_connection()
        try:
            with verify.cursor() as cur:
                cur.execute(
                    "SELECT payment_status FROM public.saas_billing_purchases WHERE id = %s;",
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], "INITIATING")
                cur.execute(
                    "SELECT COUNT(*) FROM public.saas_billing_webhook_events WHERE purchase_id = %s;",
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 0)
                cur.execute(
                    "SELECT COUNT(*) FROM public.saas_billing_ledger_entries WHERE purchase_id = %s;",
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 0)
                cur.execute(
                    "SELECT COUNT(*) FROM public.saas_billing_entitlement_events WHERE purchase_id = %s;",
                    (purchase_id,),
                )
                self.assertEqual(cur.fetchone()[0], 0)
        finally:
            verify.close()


class TestSaaSBillingWebhookRoute(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_saas_callback_calls_only_saas_settlement_repository(self):
        from app.routes.saas_billing_routes import receive_saas_xendit_webhook

        priv = Ed25519PrivateKey.generate()
        priv_hex = priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ).hex()
        pub_hex = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()
        keyring_json = json.dumps({"wh-key-v1": {"public_key_hex": pub_hex, "status": "ACTIVE"}})

        payload = {
            "id": "invoice-ci-route",
            "external_id": "00000000-0000-0000-0000-000000000001",
            "business_id": "ci-business",
            "status": "PAID",
            "amount": 299000,
            "currency": "IDR",
        }
        raw_body = json.dumps(payload).encode("utf-8")
        ts = str(int(time.time()))
        sig = sign_saas_webhook_ed25519(
            raw_body=raw_body,
            key_id="wh-key-v1",
            timestamp=ts,
            private_key_hex=priv_hex,
        )

        class FakeRequest:
            headers = {
                "x-callback-token": "ci-dedicated-callback-token",
                "x-webhook-key-id": "wh-key-v1",
                "x-webhook-timestamp": ts,
                "x-webhook-signature": sig,
            }

            async def body(self):
                return raw_body

            async def json(self):
                return payload

        class FakeProvider:
            class Profile:
                profile_id = "ci-dedicated-profile"
                business_id = "ci-business"

            profile = Profile()

            def verify_callback_token(self, token):
                return token == "ci-dedicated-callback-token"

        class FakeSettlement:
            def settle_xendit_paid_event(
                self,
                received,
                *,
                credential_profile_id,
                business_id,
                l2_key_id=None,
                l2_signature_verified=False,
            ):
                assert received == payload
                assert credential_profile_id == "ci-dedicated-profile"
                assert business_id == "ci-business"
                assert l2_key_id == "wh-key-v1"
                assert l2_signature_verified is True
                return {"purchase_id": received["external_id"], "duplicate": False, "payment_status": "PAID"}

        with patch.dict("os.environ", {"SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON": keyring_json}), patch(
            "app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()
        ), patch(
            "app.routes.saas_billing_routes.SaaSBillingSettlementRepository", return_value=FakeSettlement()
        ):
            response = await receive_saas_xendit_webhook(FakeRequest())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.body)["payment_status"], "PAID")

    async def test_unauthenticated_saas_callback_never_calls_settlement(self):
        from app.routes.saas_billing_routes import receive_saas_xendit_webhook

        class FakeRequest:
            headers = {"x-callback-token": "wrong-token"}

            async def body(self):
                return b'{"id":"inv-1","status":"PAID"}'

            async def json(self):
                raise AssertionError("unauthenticated callback must not settle")

        class FakeProvider:
            class Profile:
                profile_id = "ci-dedicated-profile"
                business_id = "ci-business"

            profile = Profile()

            def verify_callback_token(self, token):
                return False

        with patch("app.routes.saas_billing_routes.SaaSXenditProvider", return_value=FakeProvider()), patch(
            "app.routes.saas_billing_routes.SaaSBillingSettlementRepository"
        ) as settlement:
            response = await receive_saas_xendit_webhook(FakeRequest())
        self.assertEqual(response.status_code, 403)
        settlement.assert_not_called()


class TestSaaSBillingSettlementQrV2AndEdgeVerifierUnit(unittest.IsolatedAsyncioTestCase):
    def _settle_fail(self, payload):
        repo = SaaSBillingSettlementRepository(connection_factory=lambda: None)
        return repo.settle_xendit_paid_event(
            payload,
            credential_profile_id="boontrack-saas-staging-v1",
            business_id="6a927de9995fb713cea5018a",
        )

    def test_qr_payment_v2_fail_closed_validation(self):
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_WEBHOOK_PAYLOAD_INVALID"):
            self._settle_fail("not-a-dict")

        # qrpy_... without qr_id must NEVER fall back to qrpy_ as provider_invoice_id
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_INVOICE_MISMATCH"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "reference_id": "00000000-0000-0000-0000-000000000001",
                        "currency": "IDR",
                        "amount": 79000,
                        "status": "SUCCEEDED",
                    },
                }
            )

        # qr_id conflated with qrpy_... must fail closed
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_INVOICE_MISMATCH"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "qr_id": "qrpy_123456",
                        "reference_id": "00000000-0000-0000-0000-000000000001",
                        "currency": "IDR",
                        "amount": 79000,
                        "status": "SUCCEEDED",
                    },
                }
            )

        # Missing reference_id and mismatched reference_id vs external_id
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PURCHASE_REFERENCE_REQUIRED"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "qr_id": "qr_123456",
                        "currency": "IDR",
                        "amount": 79000,
                        "status": "SUCCEEDED",
                    },
                }
            )
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PURCHASE_REFERENCE_MISMATCH"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "qr_id": "qr_123456",
                        "reference_id": "ref-a",
                        "external_id": "ref-b",
                        "currency": "IDR",
                        "amount": 79000,
                        "status": "SUCCEEDED",
                    },
                }
            )

        # Non-success statuses rejected fail-closed
        for bad_status in ("FAILED", "EXPIRED", "REFUNDED", "PENDING", "INACTIVE", ""):
            with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_STATUS_NOT_SETTLED"):
                self._settle_fail(
                    {
                        "event": "qr.payment",
                        "business_id": "6a927de9995fb713cea5018a",
                        "data": {
                            "id": "qrpy_123456",
                            "qr_id": "qr_123456",
                            "reference_id": "00000000-0000-0000-0000-000000000001",
                            "currency": "IDR",
                            "amount": 79000,
                            "status": bad_status,
                        },
                    }
                )

        # Wrong currency / invalid amounts / mismatched paid_amount
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_CURRENCY_MISMATCH"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "qr_id": "qr_123456",
                        "reference_id": "00000000-0000-0000-0000-000000000001",
                        "currency": "USD",
                        "amount": 79000,
                        "status": "SUCCEEDED",
                    },
                }
            )
        for bad_amt in (0, -79000, True, "79000.5", None):
            with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_AMOUNT_INVALID"):
                self._settle_fail(
                    {
                        "event": "qr.payment",
                        "business_id": "6a927de9995fb713cea5018a",
                        "data": {
                            "id": "qrpy_123456",
                            "qr_id": "qr_123456",
                            "reference_id": "00000000-0000-0000-0000-000000000001",
                            "currency": "IDR",
                            "amount": bad_amt,
                            "status": "SUCCEEDED",
                        },
                    }
                )
        with self.assertRaisesRegex(SaaSSettlementError, "BILLING_PROVIDER_AMOUNT_MISMATCH"):
            self._settle_fail(
                {
                    "event": "qr.payment",
                    "business_id": "6a927de9995fb713cea5018a",
                    "data": {
                        "id": "qrpy_123456",
                        "qr_id": "qr_123456",
                        "reference_id": "00000000-0000-0000-0000-000000000001",
                        "currency": "IDR",
                        "amount": 79000,
                        "paid_amount": 78000,
                        "status": "SUCCEEDED",
                    },
                }
            )

    async def test_edge_verifier_pem_and_hex_signing_and_fail_closed_controls(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routes.saas_billing_routes import saas_billing_router
        from app.services.saas_billing_edge_verifier import (
            Ed25519WebhookEdgeSigner,
            SaaSWebhookEdgeError,
            SaaSWebhookEdgeVerifier,
            create_saas_webhook_edge_app,
            strip_layer2_webhook_headers,
        )

        priv = Ed25519PrivateKey.generate()
        priv_hex = priv.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ).hex()
        priv_pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("utf-8")
        pub_hex = priv.public_key().public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        ).hex()
        keyring_json = json.dumps({"edge-k1": {"public_key_hex": pub_hex, "status": "ACTIVE"}})
        base_env = {
            "SAAS_XENDIT_ENV": "sandbox",
            "SAAS_XENDIT_SANDBOX_PROFILE_ID": "boontrack-saas-staging-v1",
            "SAAS_XENDIT_SANDBOX_SECRET_KEY": "xnd_development_edge_secret_key_unit_01",
            "SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN": "edge-valid-callback-token-0123456789",
            "SAAS_XENDIT_SANDBOX_BUSINESS_ID": "6a927de9995fb713cea5018a",
            "SAAS_XENDIT_SANDBOX_WEBHOOK_URL": "https://core-staging.boontrack.com/webhooks/xendit",
            "XENDIT_SECRET_KEY": "xnd_development_onlineboost_other_01",
            "XENDIT_CALLBACK_TOKEN": "onlineboost-other-callback-token-0123",
            "SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON": keyring_json,
        }

        pem_env = dict(base_env, SAAS_WEBHOOK_ED25519_PRIVATE_KEY_PEM=priv_pem)
        hex_env = dict(base_env, SAAS_WEBHOOK_ED25519_TEST_PRIVATE_KEY_HEX=priv_hex)
        signer_pem = Ed25519WebhookEdgeSigner.from_env(pem_env)
        signer_hex = Ed25519WebhookEdgeSigner.from_env(hex_env)
        self.assertEqual(signer_pem.key_id, "edge-k1")
        self.assertEqual(signer_hex.key_id, "edge-k1")

        # Production context MUST fail closed
        with self.assertRaises(SaaSWebhookEdgeError):
            Ed25519WebhookEdgeSigner.from_env(dict(pem_env, APP_ENV="production"))

        # strip_layer2_webhook_headers strips any spoofed L2 headers
        stripped = strip_layer2_webhook_headers(
            {
                "Content-Type": "application/json",
                "X-Callback-Token": "edge-valid-callback-token-0123456789",
                "X-Webhook-Key-Id": "attacker-key",
                "x-webhook-timestamp": "12345",
                "x-webhook-signature": "bad",
            }
        )
        self.assertNotIn("x-webhook-key-id", stripped)
        self.assertNotIn("x-webhook-timestamp", stripped)
        self.assertNotIn("x-webhook-signature", stripped)

        seen_calls = []
        core_app = FastAPI()
        core_app.include_router(saas_billing_router)

        class FakeSettlement:
            def settle_xendit_paid_event(
                self,
                received,
                *,
                credential_profile_id,
                business_id,
                l2_key_id=None,
                l2_signature_verified=False,
            ):
                seen_calls.append((received, credential_profile_id, business_id, l2_key_id, l2_signature_verified))
                return {"purchase_id": received["data"]["reference_id"], "duplicate": False, "payment_status": "PAID"}

        qr_payload = {
            "event": "qr.payment",
            "business_id": "6a927de9995fb713cea5018a",
            "data": {
                "id": "qrpy_unit_edge_1",
                "qr_id": "qr_unit_edge_1",
                "reference_id": "00000000-0000-0000-0000-000000000099",
                "business_id": "6a927de9995fb713cea5018a",
                "currency": "IDR",
                "amount": 79000,
                "status": "SUCCEEDED",
            },
        }
        raw_bytes = json.dumps(qr_payload, separators=(",", ":")).encode("utf-8")

        edge_app = create_saas_webhook_edge_app(
            verifier_factory=lambda: SaaSWebhookEdgeVerifier(
                core_asgi_app=core_app,
                environ=pem_env,
                reject_external_l2_headers=True,
            )
        )
        edge_client = TestClient(edge_app)

        with patch.dict("os.environ", pem_env), patch(
            "app.routes.saas_billing_routes.SaaSBillingSettlementRepository",
            return_value=FakeSettlement(),
        ):
            # Missing / invalid callback token rejected before forwarding
            r_missing = edge_client.post("/webhooks/xendit", content=raw_bytes)
            self.assertEqual(r_missing.status_code, 401)
            r_wrong = edge_client.post(
                "/webhooks/xendit",
                content=raw_bytes,
                headers={"x-callback-token": "wrong-callback-token"},
            )
            self.assertEqual(r_wrong.status_code, 403)
            # External spoofed L2 headers rejected fail-closed
            r_spoof = edge_client.post(
                "/webhooks/xendit",
                content=raw_bytes,
                headers={
                    "x-callback-token": base_env["SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN"],
                    "x-webhook-key-id": "spoof-key",
                    "x-webhook-timestamp": str(int(time.time())),
                    "x-webhook-signature": "00" * 64,
                },
            )
            self.assertEqual(r_spoof.status_code, 403)
            self.assertEqual(seen_calls, [])

            # Valid L1 callback token -> Edge signs exact raw_body L2 & forwards to Core -> 200
            r_ok = edge_client.post(
                "/webhooks/xendit",
                content=raw_bytes,
                headers={"x-callback-token": base_env["SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN"]},
            )
            self.assertEqual(r_ok.status_code, 200, r_ok.text)
            self.assertEqual(r_ok.json()["payment_status"], "PAID")
            self.assertEqual(len(seen_calls), 1)
            self.assertEqual(seen_calls[0][3], "edge-k1")
            self.assertTrue(seen_calls[0][4])


@unittest.skipUnless(os.environ.get("CI") == "true", "requires disposable CI PostgreSQL")
class TestSaaSBillingQrCodesReconciliationPostgres(unittest.IsolatedAsyncioTestCase):
    TENANT_ID = "00000000-0000-0000-0000-00000000000a"
    PROFILE_ID = "ci-xendit-saas-sandbox"
    BUSINESS_ID = "ci-saas-xendit-business"

    async def test_reconcile_purchase_qr_codes_completed_and_qr_payment_idempotent(self):
        from app.core.database import get_db_connection

        repo = SaaSBillingRepository()
        quote = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
            tax_policy=TaxPolicy(
                status="APPROVED",
                mode="EXCLUSIVE",
                rate_bps=0,
                policy_id="CI-APPROVED-TAX-POLICY",
            ),
        )
        suffix = uuid4().hex[:10]
        purchase = repo.create_purchase(
            canonical_tenant_id=self.TENANT_ID,
            product=SaaSProduct.SHOP,
            request_reference=f"reconcile-qr-{suffix}",
            idempotency_key=f"reconcile-qr-idem-{suffix}",
            quote=quote,
            tax_policy_id="CI-APPROVED-TAX-POLICY",
            credential_profile_id=self.PROFILE_ID,
        )
        purchase_id = purchase["id"]
        qr_id = f"qr_reconcile_{suffix}"
        repo.bind_dynamic_qris_result(
            purchase_id=purchase_id,
            payment_intent_id=purchase["payment_intent_id"],
            credential_profile_id=self.PROFILE_ID,
            provider_qr_id=qr_id,
            qr_string="00020101021226580011ID.XENDIT.RECONCILE",
            expires_at="2026-12-31T23:59:59+00:00",
            canonical_tenant_id=self.TENANT_ID,
        )
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.payment_outbox_events
                    SET status = 'DELIVERED', delivery_status = 'DELIVERED'
                    WHERE aggregate_id = %s
                      AND event_type = 'SAAS_PAYMENT_INTENT_CREATE_REQUESTED';
                    """,
                    (purchase_id,),
                )
            conn.commit()
        finally:
            conn.close()

        class FakeQrReconcileProvider:
            profile = SimpleNamespace(
                profile_id=TestSaaSBillingQrCodesReconciliationPostgres.PROFILE_ID,
                business_id=TestSaaSBillingQrCodesReconciliationPostgres.BUSINESS_ID,
            )

            def __init__(self):
                self.adapter = self

            async def check_status(self, tx_id):
                assert tx_id == qr_id
                return SimpleNamespace(
                    status="SUCCESS",
                    amount=int(quote.total_idr or 0),
                    raw_response={
                        "id": qr_id,
                        "reference_id": purchase_id,
                        "business_id": self.profile.business_id,
                        "status": "COMPLETED",
                        "amount": int(quote.total_idr or 0),
                        "currency": "IDR",
                        "type": "DYNAMIC",
                    },
                )

        settlement_repo = SaaSBillingSettlementRepository(connection_factory=get_db_connection)
        service = SaaSBillingReconciliationService(
            connection_factory=get_db_connection,
            provider_factory=FakeQrReconcileProvider,
            settlement_repository=settlement_repo,
        )
        res1 = await service.reconcile_purchase(purchase_id)
        self.assertTrue(res1["reconciled"])
        self.assertEqual(res1["status"], "PAID")

        # Repeated reconciliation call stays idempotent
        res2 = await service.reconcile_purchase(purchase_id)
        self.assertEqual(res2["status"], "PAID")
        self.assertTrue(res2["already_settled"])

        # Subsequent late qr.payment callback for the SAME already-settled purchase returns duplicate=True with 0 extra rows
        late_webhook = settlement_repo.settle_xendit_paid_event(
            {
                "event": "qr.payment",
                "business_id": self.BUSINESS_ID,
                "data": {
                    "id": f"qrpy_late_{suffix}",
                    "qr_id": qr_id,
                    "reference_id": purchase_id,
                    "business_id": self.BUSINESS_ID,
                    "status": "SUCCEEDED",
                    "amount": int(quote.total_idr or 0),
                    "currency": "IDR",
                },
            },
            credential_profile_id=self.PROFILE_ID,
            business_id=self.BUSINESS_ID,
            l2_key_id="wh-reconcile",
            l2_signature_verified=True,
        )
        self.assertTrue(late_webhook["duplicate"])
        self.assertEqual(late_webhook["ledger_entries"], 0)
        self.assertEqual(late_webhook["entitlement_events"], 0)


if __name__ == "__main__":
    unittest.main()
