"""tests/test_saas_billing_r1_runtime_isolation.py
Integration test suite for CCC R1 Runtime Tenant Isolation Hardening (R1 – R5).

Executed strictly against local disposable PostgreSQL 18 (127.0.0.1:5433).
Validates all 6 mandatory CCC scenarios:
  1) Positive Access
  2) Cross-Tenant Read Denial
  3) Cross-Tenant Mutation / Idempotency Denial
  4) Header/Payload Spoofing Denial
  5) Missing / Invalid Tenant Context Fail-Closed
  6) Connection Pool Reuse Isolation
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import unittest
from uuid import uuid4
import psycopg2

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.database import get_db_connection, tenant_transaction
from app.routes.saas_billing_routes import saas_billing_router
from app.schemas.saas_billing import SaaSProduct, SaaSQuoteLineRequest
from app.services.saas_billing_catalog import (
    CATALOG_VERSION,
    TaxPolicy,
    quote_catalog_items,
)
from app.services.saas_billing_repository import (
    SaaSBillingRepository,
    SaaSBillingRepositoryError,
    SaaSBillingIdempotencyConflict,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
LOCAL_DISPOSABLE_DSN = "postgresql://postgres@127.0.0.1:5433/postgres"


def _is_pg_available() -> bool:
    raw_env_dsn = os.getenv("STAGE1_TEST_DISPOSABLE_PG_DSN", "")
    dsn = LOCAL_DISPOSABLE_DSN if not raw_env_dsn or "test-postgres" in raw_env_dsn else raw_env_dsn
    try:
        from scripts.rehearse_migration_038_disposable import ensure_disposable_postgres
        return ensure_disposable_postgres(dsn)
    except Exception:
        try:
            conn = psycopg2.connect(dsn, connect_timeout=1)
            conn.close()
            return True
        except Exception:
            return False


@unittest.skipUnless(_is_pg_available(), "Local disposable PostgreSQL (127.0.0.1:5433) is required")
class TestSaaSBillingR1RuntimeIsolation(unittest.TestCase):
    TENANT_A_ID = "00000000-0000-0000-0000-00000000000a"
    TENANT_B_ID = "00000000-0000-0000-0000-00000000000b"
    TENANT_A_SLUG = "tenant_alpha"
    TENANT_B_SLUG = "tenant_beta"
    PROFILE_ID = "ci-xendit-saas-sandbox"
    TAX_POLICY_ID = "CI-APPROVED-TAX-POLICY"

    @classmethod
    def setUpClass(cls):
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                # Ensure tenants exist
                cur.execute(
                    """
                    INSERT INTO public.tenants (id, slug, name)
                    VALUES
                        (%s, %s, 'Tenant Alpha Corp'),
                        (%s, %s, 'Tenant Beta Ltd')
                    ON CONFLICT (id) DO NOTHING;
                    """,
                    (cls.TENANT_A_ID, cls.TENANT_A_SLUG, cls.TENANT_B_ID, cls.TENANT_B_SLUG),
                )
                # Ensure shop_subscriptions table exists for entitlement mapping tests
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.shop_subscriptions (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        tenant_slug VARCHAR(100) NOT NULL,
                        plan_tier VARCHAR(64) NOT NULL,
                        status VARCHAR(32) NOT NULL,
                        current_period_end TIMESTAMPTZ,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
            conn.commit()
        finally:
            conn.close()

        cls.app = FastAPI()
        cls.app.include_router(saas_billing_router)
        cls.client = TestClient(cls.app)

    def setUp(self):
        self.repository = SaaSBillingRepository()
        self.suffix = uuid4().hex[:12]
        self.ref_a = f"r1-a-{self.suffix}"
        self.ref_b = f"r1-b-{self.suffix}"
        self.idem_a = f"r1-idem-a-{self.suffix}"
        self.idem_b = f"r1-idem-b-{self.suffix}"

    def _quote(self, sku="STUDIO-ANNUAL-99K", product=SaaSProduct.STUDIO):
        return quote_catalog_items(
            product=product,
            items=[SaaSQuoteLineRequest(sku=sku)],
            tax_policy=TaxPolicy(
                status="APPROVED",
                mode="EXCLUSIVE",
                rate_bps=0,
                policy_id=self.TAX_POLICY_ID,
            ),
        )

    def tearDown(self):
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM public.saas_billing_purchases
                    WHERE request_reference IN (%s, %s)
                       OR idempotency_key IN (%s, %s);
                    """,
                    (self.ref_a, self.ref_b, self.idem_a, self.idem_b),
                )
                cur.execute(
                    """
                    DELETE FROM public.payment_outbox_events
                    WHERE idempotency_key IN (%s, %s, %s, %s);
                    """,
                    (
                        self.idem_a, self.idem_b,
                        "saas-intent:" + self.idem_a, "saas-intent:" + self.idem_b,
                    ),
                )
                cur.execute(
                    """
                    DELETE FROM public.payment_intents
                    WHERE idempotency_key IN (%s, %s)
                       OR order_id IN (%s, %s);
                    """,
                    (self.idem_a, self.idem_b, self.ref_a, self.ref_b),
                )
            conn.commit()
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 1: Positive Access
    # =========================================================================
    def test_scenario_1_positive_access(self):
        """Tenant A can create and read its own data via actual repository and request path."""
        # 1. Tenant A creates purchase via repository
        quote_a = self._quote()
        purchase_a = self.repository.create_purchase(
            canonical_tenant_id=self.TENANT_A_ID,
            product=SaaSProduct.STUDIO,
            request_reference=self.ref_a,
            idempotency_key=self.idem_a,
            quote=quote_a,
            tax_policy_id=self.TAX_POLICY_ID,
            credential_profile_id=self.PROFILE_ID,
        )
        self.assertFalse(purchase_a["reused"])
        self.assertEqual(purchase_a["canonical_tenant_id"], self.TENANT_A_ID)
        self.assertEqual(purchase_a["request_reference"], self.ref_a)
        purchase_id_a = purchase_a["id"]

        # 2. Tenant A reads back its effective entitlements
        entitlements_a = self.repository.get_effective_tenant_entitlements(
            canonical_tenant_id=self.TENANT_A_ID,
            product=SaaSProduct.STUDIO,
        )
        self.assertEqual(entitlements_a["canonical_tenant_id"], self.TENANT_A_ID)
        self.assertEqual(entitlements_a["product"], "STUDIO")

        # 3. Verify under Tenant A's tenant_transaction context that its row is readable
        conn = get_db_connection()
        try:
            with tenant_transaction(self.TENANT_A_ID, conn):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT current_user, current_setting('app.current_tenant_id', true);"
                    )
                    user_role, bound_tenant = cur.fetchone()
                    self.assertEqual(user_role, "authenticated")
                    self.assertEqual(bound_tenant, self.TENANT_A_ID)

                    cur.execute(
                        "SELECT id, canonical_tenant_id, payment_status FROM public.saas_billing_purchases WHERE id = %s;",
                        (purchase_id_a,),
                    )
                    row = cur.fetchone()
                    self.assertIsNotNone(row)
                    self.assertEqual(str(row[0]), purchase_id_a)
                    self.assertEqual(str(row[1]), self.TENANT_A_ID)
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 2: Cross-Tenant Read Denial
    # =========================================================================
    def test_scenario_2_cross_tenant_read_denial(self):
        """Tenant A cannot read data belonging to Tenant B (0 rows returned by RLS + repository)."""
        # 1. Create a purchase belonging strictly to Tenant B
        quote_b = self._quote()
        purchase_b = self.repository.create_purchase(
            canonical_tenant_id=self.TENANT_B_ID,
            product=SaaSProduct.STUDIO,
            request_reference=self.ref_b,
            idempotency_key=self.idem_b,
            quote=quote_b,
            tax_policy_id=self.TAX_POLICY_ID,
            credential_profile_id=self.PROFILE_ID,
        )
        purchase_id_b = purchase_b["id"]

        # 2. Execute read queries under Tenant A's tenant_transaction context
        conn = get_db_connection()
        try:
            with tenant_transaction(self.TENANT_A_ID, conn):
                with conn.cursor() as cur:
                    # Attempt 1: Direct query by Tenant B's purchase_id
                    cur.execute(
                        "SELECT * FROM public.saas_billing_purchases WHERE id = %s;",
                        (purchase_id_b,),
                    )
                    self.assertIsNone(cur.fetchone(), "Tenant A must see 0 rows for Tenant B purchase ID")

                    # Attempt 2: Direct query by Tenant B's canonical_tenant_id
                    cur.execute(
                        "SELECT COUNT(*) FROM public.saas_billing_purchases WHERE canonical_tenant_id = %s;",
                        (self.TENANT_B_ID,),
                    )
                    self.assertEqual(cur.fetchone()[0], 0, "RLS must filter out all Tenant B purchases")

                    # Attempt 3: Query Tenant B's ledger entries
                    cur.execute(
                        "SELECT COUNT(*) FROM public.saas_billing_ledger_entries WHERE canonical_tenant_id = %s;",
                        (self.TENANT_B_ID,),
                    )
                    self.assertEqual(cur.fetchone()[0], 0, "Tenant A must see 0 ledger rows for Tenant B")

                    # Attempt 4: Query Tenant B's entitlement events
                    cur.execute(
                        "SELECT COUNT(*) FROM public.saas_billing_entitlement_events WHERE canonical_tenant_id = %s;",
                        (self.TENANT_B_ID,),
                    )
                    self.assertEqual(cur.fetchone()[0], 0, "Tenant A must see 0 entitlement event rows for Tenant B")
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 3: Cross-Tenant Mutation / Idempotency Denial
    # =========================================================================
    def test_scenario_3_cross_tenant_mutation_and_idempotency_denial(self):
        """Tenant A cannot modify Tenant B's data nor hijack Tenant B's idempotency_key."""
        # 1. Establish Tenant B's purchase
        quote_b = self._quote()
        purchase_b = self.repository.create_purchase(
            canonical_tenant_id=self.TENANT_B_ID,
            product=SaaSProduct.STUDIO,
            request_reference=self.ref_b,
            idempotency_key=self.idem_b,
            quote=quote_b,
            tax_policy_id=self.TAX_POLICY_ID,
            credential_profile_id=self.PROFILE_ID,
        )
        purchase_id_b = purchase_b["id"]

        # 2. Tenant A attempts to hijack Tenant B's idempotency_key
        # RLS hides Tenant B's row from Tenant A's tenant_transaction.
        # Tenant A's INSERT triggers unique constraint violation on idempotency_key and fails closed.
        quote_a = self._quote()
        with self.assertRaises(SaaSBillingRepositoryError):
            self.repository.create_purchase(
                canonical_tenant_id=self.TENANT_A_ID,
                product=SaaSProduct.STUDIO,
                request_reference=self.ref_a,
                idempotency_key=self.idem_b,  # Maliciously reusing Tenant B's key
                quote=quote_a,
                tax_policy_id=self.TAX_POLICY_ID,
                credential_profile_id=self.PROFILE_ID,
            )

        # 3. Tenant A attempts to mutate Tenant B's purchase directly under Tenant A transaction
        conn = get_db_connection()
        try:
            with tenant_transaction(self.TENANT_A_ID, conn):
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE public.saas_billing_purchases
                        SET payment_status = 'CANCELLED'
                        WHERE id = %s;
                        """,
                        (purchase_id_b,),
                    )
                    self.assertEqual(cur.rowcount, 0, "Tenant A must NOT be able to UPDATE Tenant B purchase")

                    cur.execute(
                        """
                        DELETE FROM public.saas_billing_purchases
                        WHERE id = %s;
                        """,
                        (purchase_id_b,),
                    )
                    self.assertEqual(cur.rowcount, 0, "Tenant A must NOT be able to DELETE Tenant B purchase")
        finally:
            conn.close()

        # 4. Verify Tenant B's record is completely unmodified
        conn = get_db_connection()
        try:
            with tenant_transaction(self.TENANT_B_ID, conn):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT payment_status FROM public.saas_billing_purchases WHERE id = %s;",
                        (purchase_id_b,),
                    )
                    self.assertEqual(cur.fetchone()[0], "INITIATING")
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 4: Header/Payload Spoofing Denial
    # =========================================================================
    def test_scenario_4_header_and_payload_spoofing_denial(self):
        """Header x-tenant-id or payload spoofing cannot alter the server-verified canonical_tenant_id."""
        # 1. Route layer: payment-intent payload spoofing is rejected with 422 BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED
        for forbidden_field in ["tenant_id", "tenant_slug", "amount", "total", "subtotal", "currency"]:
            response = self.client.post(
                "/api/v1/saas-billing/payment-intents",
                json={
                    "product": "STUDIO",
                    "quote_id": "sq_test_spoof",
                    forbidden_field: self.TENANT_B_ID,
                },
            )
            self.assertEqual(
                response.status_code, 422,
                f"Payload with authority field '{forbidden_field}' must be rejected with 422",
            )
            data = response.json()
            self.assertEqual(data["error"]["code"], "BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED")

        # 2. Route layer: /quotes with spoofed or unverified tenant header fails authentication
        # Header alone is never trusted as authority; cryptographic verification is mandatory.
        spoofed_response = self.client.post(
            "/api/v1/saas-billing/quotes",
            headers={"x-tenant-id": self.TENANT_B_SLUG},
            json={
                "product": "STUDIO",
                "catalog_version": CATALOG_VERSION,
                "request_reference": self.ref_a,
                "idempotency_key": self.idem_a,
                "items": [{"sku": "STUDIO-ANNUAL-99K"}],
            },
        )
        self.assertIn(
            spoofed_response.status_code, (401, 403, 503),
            "Unverified spoofed tenant header must fail cryptographic verification",
        )

    # =========================================================================
    # SCENARIO 5: Missing / Invalid Tenant Context Fail-Closed
    # =========================================================================
    def test_scenario_5_missing_or_invalid_tenant_context_fail_closed(self):
        """Repository calls, routes, and DB operations with missing/invalid context fail closed."""
        quote = self._quote()

        # 1. Repository: None tenant_id fails closed before touching database
        with self.assertRaises(ValueError) as ctx_none:
            self.repository.create_purchase(
                canonical_tenant_id=None,  # type: ignore[arg-type]
                product=SaaSProduct.STUDIO,
                request_reference=self.ref_a,
                idempotency_key=self.idem_a,
                quote=quote,
                tax_policy_id=self.TAX_POLICY_ID,
                credential_profile_id=self.PROFILE_ID,
            )
        self.assertEqual(str(ctx_none.exception), "BILLING_CANONICAL_TENANT_REQUIRED")

        # 2. Repository: Empty string tenant_id fails closed
        with self.assertRaises(ValueError) as ctx_empty:
            self.repository.create_purchase(
                canonical_tenant_id="   ",
                product=SaaSProduct.STUDIO,
                request_reference=self.ref_a,
                idempotency_key=self.idem_a,
                quote=quote,
                tax_policy_id=self.TAX_POLICY_ID,
                credential_profile_id=self.PROFILE_ID,
            )
        self.assertEqual(str(ctx_empty.exception), "BILLING_CANONICAL_TENANT_REQUIRED")

        # 3. Repository: Non-UUID format string fails closed
        for invalid_uuid in ["not-a-uuid", "12345", "tenant_alpha"]:
            with self.assertRaises(ValueError) as ctx_invalid:
                self.repository.create_purchase(
                    canonical_tenant_id=invalid_uuid,
                    product=SaaSProduct.STUDIO,
                    request_reference=self.ref_a,
                    idempotency_key=self.idem_a,
                    quote=quote,
                    tax_policy_id=self.TAX_POLICY_ID,
                    credential_profile_id=self.PROFILE_ID,
                )
            self.assertEqual(str(ctx_invalid.exception), "BILLING_CANONICAL_TENANT_INVALID")

            with self.assertRaises(ValueError) as ctx_ent_invalid:
                self.repository.get_effective_tenant_entitlements(
                    canonical_tenant_id=invalid_uuid,
                    product=SaaSProduct.STUDIO,
                )
            self.assertEqual(str(ctx_ent_invalid.exception), "BILLING_CANONICAL_TENANT_INVALID")

        # 4. Route layer: /quotes without x-tenant-id header returns 401
        res = self.client.post(
            "/api/v1/saas-billing/quotes",
            json={
                "product": "STUDIO",
                "catalog_version": CATALOG_VERSION,
                "request_reference": self.ref_a,
                "idempotency_key": self.idem_a,
                "items": [{"sku": "STUDIO-ANNUAL-99K"}],
            },
        )
        self.assertEqual(res.status_code, 401)
        self.assertEqual(res.json()["error"]["code"], "BILLING_TENANT_CONTEXT_REQUIRED")

        # 5. Database direct: under authenticated role with NO tenant set, RLS yields 0 rows
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE authenticated;")
                cur.execute("RESET app.current_tenant_id;")
                cur.execute("SELECT COUNT(*) FROM public.saas_billing_purchases;")
                self.assertEqual(cur.fetchone()[0], 0, "No rows visible without tenant context under RLS")
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 6: Connection Pool Reuse Isolation
    # =========================================================================
    def test_scenario_6_connection_pool_reuse_isolation(self):
        """Sequential reuse of the same pooled connection does not leak app.current_tenant_id or ROLE."""
        conn = get_db_connection()
        try:
            # 1. Request Tenant A runs on pooled connection
            with tenant_transaction(self.TENANT_A_ID, conn):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT current_user, current_setting('app.current_tenant_id', true);"
                    )
                    role_a, tenant_a = cur.fetchone()
                    self.assertEqual(role_a, "authenticated")
                    self.assertEqual(tenant_a, self.TENANT_A_ID)

            # 2. Immediately inspect the connection outside the transaction
            # RESET ROLE; RESET ALL; must have executed in finally block
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_user, current_setting('app.current_tenant_id', true);"
                )
                role_reset, tenant_reset = cur.fetchone()
                self.assertNotEqual(role_reset, "authenticated", "Role must be reset from authenticated")
                self.assertIn(tenant_reset, ("", None), "app.current_tenant_id must be completely cleared")

            # 3. Next request without context on the same connection sees zero tenant state
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE authenticated;")
                cur.execute("SELECT current_setting('app.current_tenant_id', true);")
                self.assertIn(cur.fetchone()[0], ("", None))

            # 4. Next request for Tenant B on the same connection is cleanly isolated
            with tenant_transaction(self.TENANT_B_ID, conn):
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT current_user, current_setting('app.current_tenant_id', true);"
                    )
                    role_b, tenant_b = cur.fetchone()
                    self.assertEqual(role_b, "authenticated")
                    self.assertEqual(tenant_b, self.TENANT_B_ID)

            # 5. After Tenant B exits, connection is reset once more
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT current_user, current_setting('app.current_tenant_id', true);"
                )
                role_final, tenant_final = cur.fetchone()
                self.assertNotEqual(role_final, "authenticated")
                self.assertIn(tenant_final, ("", None))
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()

