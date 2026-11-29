"""tests/test_saas_billing_r1_runtime_isolation.py
Integration test suite for CCC R1 Runtime Tenant Isolation Hardening (R1 – R5).

Executed strictly against local disposable PostgreSQL 18 (127.0.0.1:5433, DB: test_boontrack).
Validates all mandatory CCC scenarios:
  1A) Authenticated HTTP Quotes and Anti-Spoofing
  1B) Verified Tenant Repository PostgreSQL Isolation
  2) Cross-Tenant Read Denial
  3) Cross-Tenant Mutation / Idempotency Denial
  4) Header/Payload Spoofing Denial
  5) Missing / Invalid Tenant Context Fail-Closed
  6) Sequential Connection Reuse Isolation
  7) Connection Cleanup Failure Closes Connection
  8) Rollback Failure Preserves Primary Exception and Closes Connection
  9) Disposable Port Locked to 5433 Against Env Override
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Optional
import unittest
from unittest.mock import patch
from uuid import uuid4
import psycopg2

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.database import (
    get_db_connection,
    tenant_transaction,
    worker_elevated_transaction,
)
from app.core.security.payment_auth_guard import compute_internal_payment_hmac_signature
from app.routes.saas_billing_routes import saas_billing_router
from app.schemas.saas_billing import (
    SaaSProduct,
    SaaSQuoteLineRequest,
    SaaSQuoteRequest,
)
from app.services.saas_billing_auth import verify_internal_saas_billing_request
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

LOCAL_DISPOSABLE_DSN = "postgresql://postgres@127.0.0.1:5433/test_boontrack"

# Enforce strict disposable target environment variables for this test suite
os.environ["DATABASE_URL"] = LOCAL_DISPOSABLE_DSN
os.environ["POSTGRES_HOST"] = "127.0.0.1"
os.environ["POSTGRES_PORT"] = "5433"
os.environ["POSTGRES_DB"] = "test_boontrack"
os.environ["POSTGRES_USER"] = "postgres"
os.environ["EXPECTED_DISPOSABLE_PG_PORT"] = "5433"


def _assert_disposable_post_connect(conn: Any) -> None:
    """Fail-closed assertion verifying loopback host 127.0.0.1, port 5433, and DB test_boontrack."""
    with conn.cursor() as cur:
        cur.execute("SELECT inet_server_addr()::text, inet_server_port(), current_database();")
        row = cur.fetchone()
        if not row:
            raise RuntimeError("[DISPOSABLE_POST_CONNECT_FAIL] No database identity returned")
        server_addr = str(row[0] or "").split("/")[0].strip()
        server_port = int(row[1]) if row[1] is not None else 0
        db_name = str(row[2] or "").strip()
        if server_addr != "127.0.0.1":
            raise RuntimeError(f"[DISPOSABLE_POST_CONNECT_FAIL] Host '{server_addr}' is not 127.0.0.1")
        if server_port != 5433:
            raise RuntimeError(f"[DISPOSABLE_POST_CONNECT_FAIL] Port {server_port} is not 5433")
        if db_name != "test_boontrack":
            raise RuntimeError(f"[DISPOSABLE_POST_CONNECT_FAIL] Database '{db_name}' is not 'test_boontrack'")


def _is_pg_available() -> bool:
    try:
        conn = psycopg2.connect(LOCAL_DISPOSABLE_DSN, connect_timeout=2)
        _assert_disposable_post_connect(conn)
        conn.close()
        return True
    except Exception:
        try:
            admin_conn = psycopg2.connect(
                "postgresql://postgres@127.0.0.1:5433/postgres",
                connect_timeout=2,
            )
            admin_conn.autocommit = True
            with admin_conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = 'test_boontrack';")
                if not cur.fetchone():
                    cur.execute("CREATE DATABASE test_boontrack;")
            admin_conn.close()
            test_conn = psycopg2.connect(LOCAL_DISPOSABLE_DSN, connect_timeout=2)
            _assert_disposable_post_connect(test_conn)
            test_conn.close()
            return True
        except Exception:
            return False


class _FailingCleanupCursor:
    def __init__(self, real_cur: Any) -> None:
        self._real_cur = real_cur

    def __enter__(self) -> Any:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> Any:
        return self._real_cur.__exit__(exc_type, exc_val, exc_tb)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        if "RESET ROLE; RESET ALL;" in str(query):
            raise psycopg2.DatabaseError("Simulated RESET ALL cleanup failure")
        return self._real_cur.execute(query, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real_cur, name)


class _FailingCleanupConnection:
    def __init__(self, real_conn: Any) -> None:
        self._real_conn = real_conn

    @property
    def closed(self) -> Any:
        return self._real_conn.closed

    def close(self) -> Any:
        return self._real_conn.close()

    def commit(self) -> Any:
        return self._real_conn.commit()

    def rollback(self) -> Any:
        return self._real_conn.rollback()

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        real_cur = self._real_conn.cursor(*args, **kwargs)
        return _FailingCleanupCursor(real_cur)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real_conn, name)


class _FailingRollbackConnection:
    def __init__(self, real_conn: Any) -> None:
        self._real_conn = real_conn

    @property
    def closed(self) -> Any:
        return self._real_conn.closed

    def close(self) -> Any:
        return self._real_conn.close()

    def commit(self) -> Any:
        return self._real_conn.commit()

    def rollback(self) -> Any:
        raise psycopg2.OperationalError("Simulated rollback failure")

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        return self._real_conn.cursor(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real_conn, name)


@unittest.skipUnless(_is_pg_available(), "Local disposable PostgreSQL (127.0.0.1:5433, DB test_boontrack) is required")
class TestSaaSBillingR1RuntimeIsolation(unittest.TestCase):
    TENANT_A_ID = "00000000-0000-0000-0000-00000000000a"
    TENANT_B_ID = "00000000-0000-0000-0000-00000000000b"
    TENANT_A_SLUG = "tenant_alpha"
    TENANT_B_SLUG = "tenant_beta"
    PROFILE_ID = "ci-xendit-saas-sandbox"
    TAX_POLICY_ID = "CI-APPROVED-TAX-POLICY"

    HMAC_KEY_ID = "key-studio-r1-auth"
    HMAC_SECRET = "s2_internal_hmac_secret_key_for_perimeter_lockdown_2026"
    ACTOR_PRINCIPAL = "studio-service"

    @classmethod
    def setUpClass(cls):
        # Configure and lock disposable PostgreSQL target
        os.environ["DATABASE_URL"] = LOCAL_DISPOSABLE_DSN
        os.environ["POSTGRES_HOST"] = "127.0.0.1"
        os.environ["POSTGRES_PORT"] = "5433"
        os.environ["POSTGRES_DB"] = "test_boontrack"
        os.environ["POSTGRES_USER"] = "postgres"
        os.environ["EXPECTED_DISPOSABLE_PG_PORT"] = "5433"

        # Ensure database test_boontrack exists
        try:
            admin_conn = psycopg2.connect("postgresql://postgres@127.0.0.1:5433/postgres", connect_timeout=2)
            admin_conn.autocommit = True
            with admin_conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_database WHERE datname = 'test_boontrack';")
                if not cur.fetchone():
                    cur.execute("CREATE DATABASE test_boontrack;")
            admin_conn.close()
        except Exception:
            pass

        conn = get_db_connection()
        try:
            _assert_disposable_post_connect(conn)
            with conn.cursor() as cur:
                # Ensure runtime roles exist
                cur.execute(
                    """
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                            CREATE ROLE authenticated NOLOGIN;
                        END IF;
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                            CREATE ROLE service_role NOLOGIN;
                        END IF;
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                            CREATE ROLE anon NOLOGIN;
                        END IF;
                    END;
                    $$;
                    """
                )
                cur.execute('CREATE EXTENSION IF NOT EXISTS "pgcrypto";')

                # Ensure tenants table and test tenants exist
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.tenants (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        slug VARCHAR(100) NOT NULL UNIQUE,
                        name VARCHAR(255) NOT NULL,
                        is_active BOOLEAN NOT NULL DEFAULT true,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                    """
                )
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

                # Ensure anti-replay table exists
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.payment_hmac_replay_nonces (
                        id BIGSERIAL PRIMARY KEY,
                        key_id VARCHAR(128) NOT NULL,
                        nonce VARCHAR(128) NOT NULL,
                        actor_principal VARCHAR(255) NOT NULL,
                        canonical_tenant_id VARCHAR(64) NOT NULL,
                        order_id VARCHAR(128) NOT NULL,
                        http_method VARCHAR(16) NOT NULL,
                        canonical_path TEXT NOT NULL,
                        request_timestamp BIGINT NOT NULL,
                        body_sha256 CHAR(64) NOT NULL,
                        consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        expires_at TIMESTAMPTZ NOT NULL,
                        CONSTRAINT uq_payment_hmac_replay_key_nonce UNIQUE (key_id, nonce)
                    );
                    """
                )

                # Ensure shop_subscriptions table exists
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

                # Ensure Migration 038 tables exist
                cur.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'saas_billing_purchases';"
                )
                if not cur.fetchone():
                    migration_file = _REPO_ROOT / "migrations" / "038_core_saas_billing_contract_v1.sql"
                    if migration_file.exists():
                        cur.execute(migration_file.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

        # Configure HMAC Keyring and trusted principals
        cls.KEYRING_JSON = json.dumps({
            cls.HMAC_KEY_ID: {
                "secret": cls.HMAC_SECRET,
                "status": "ACTIVE",
                "bound_principal": cls.ACTOR_PRINCIPAL,
                "bound_tenant_id": cls.TENANT_A_ID,
            }
        })
        cls.TRUSTED_PRINCIPALS_JSON = json.dumps({
            "STUDIO": [cls.ACTOR_PRINCIPAL],
            "SHOP": ["shop-service"],
        })
        os.environ["PAYMENT_INTERNAL_HMAC_KEYRING_JSON"] = cls.KEYRING_JSON
        os.environ["SAAS_BILLING_TRUSTED_PRINCIPALS_JSON"] = cls.TRUSTED_PRINCIPALS_JSON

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

    def _make_signed_quote_request(
        self,
        *,
        payload: dict[str, Any],
        tenant_id_or_slug: str,
        key_id: Optional[str] = None,
        secret: Optional[str] = None,
        actor: Optional[str] = None,
        signing_tenant_id: Optional[str] = None,
        canonical_path: str = "/api/v1/saas-billing/quotes",
        http_method: str = "POST",
    ) -> tuple[dict[str, str], bytes]:
        raw_body = json.dumps(payload).encode("utf-8")
        kid = key_id or self.HMAC_KEY_ID
        sec = secret or self.HMAC_SECRET
        act = actor or self.ACTOR_PRINCIPAL
        order_id = str(payload.get("request_reference") or "")
        bound_tid = signing_tenant_id or self.TENANT_A_ID
        ts = str(int(time.time()))
        nonce = f"nonce-{uuid4().hex}"
        sig = compute_internal_payment_hmac_signature(
            secret=sec,
            key_id=kid,
            timestamp=int(ts),
            nonce=nonce,
            http_method=http_method,
            canonical_path=canonical_path,
            order_id=order_id,
            canonical_tenant_id=bound_tid,
            raw_body=raw_body,
        )
        headers = {
            "x-tenant-id": tenant_id_or_slug,
            "x-payment-internal-key-id": kid,
            "x-payment-internal-timestamp": ts,
            "x-payment-internal-nonce": nonce,
            "x-payment-internal-signature": sig,
            "x-payment-internal-actor": act,
            "content-type": "application/json",
        }
        return headers, raw_body

    def tearDown(self):
        conn = get_db_connection()
        try:
            _assert_disposable_post_connect(conn)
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
    # SCENARIO 1A: Authenticated HTTP Quotes and Anti-Spoofing
    # =========================================================================
    def test_scenario_1a_authenticated_http_quotes_and_anti_spoofing(self):
        """Authenticated HTTP /quotes verifies HMAC, binds canonical_tenant_id, and rejects spoofing."""
        quote_payload = {
            "product": "STUDIO",
            "catalog_version": CATALOG_VERSION,
            "request_reference": self.ref_a,
            "idempotency_key": self.idem_a,
            "items": [{"sku": "STUDIO-ANNUAL-99K"}],
        }

        # 1. Positive Path: Valid signed request for Tenant A
        headers_a, raw_body_a = self._make_signed_quote_request(
            payload=quote_payload,
            tenant_id_or_slug=self.TENANT_A_ID,
        )
        response_a = self.client.post(
            "/api/v1/saas-billing/quotes",
            headers=headers_a,
            content=raw_body_a,
        )
        self.assertEqual(response_a.status_code, 200, f"Expected 200, got: {response_a.text}")
        data_a = response_a.json()
        self.assertEqual(data_a["canonical_tenant_id"], self.TENANT_A_ID)
        self.assertEqual(data_a["product"], "STUDIO")
        self.assertEqual(data_a["subtotal_idr"], 99000)
        self.assertEqual(data_a["tax_status"], "TAX_POLICY_PENDING")
        self.assertIsNone(data_a["total_idr"])

        # 2. Anti-Spoofing: valid HMAC for Tenant A, but header x-tenant-id claims Tenant B UUID
        headers_spoof_id, raw_body_id = self._make_signed_quote_request(
            payload=quote_payload,
            tenant_id_or_slug=self.TENANT_B_ID,
            signing_tenant_id=self.TENANT_A_ID,
        )
        resp_spoof_id = self.client.post(
            "/api/v1/saas-billing/quotes",
            headers=headers_spoof_id,
            content=raw_body_id,
        )
        self.assertIn(
            resp_spoof_id.status_code, (401, 403),
            f"Spoofed tenant UUID header must return 401 or 403, got {resp_spoof_id.status_code}",
        )
        self.assertNotEqual(resp_spoof_id.status_code, 503)

        # 3. Anti-Spoofing: valid HMAC for Tenant A, but header x-tenant-id claims Tenant B slug
        headers_spoof_slug, raw_body_slug = self._make_signed_quote_request(
            payload=quote_payload,
            tenant_id_or_slug=self.TENANT_B_SLUG,
            signing_tenant_id=self.TENANT_A_ID,
        )
        resp_spoof_slug = self.client.post(
            "/api/v1/saas-billing/quotes",
            headers=headers_spoof_slug,
            content=raw_body_slug,
        )
        self.assertIn(
            resp_spoof_slug.status_code, (401, 403),
            f"Spoofed tenant slug header must return 401 or 403, got {resp_spoof_slug.status_code}",
        )
        self.assertNotEqual(resp_spoof_slug.status_code, 503)

        # 4. Authority field payload insertion is rejected with 422 BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED
        for forbidden_field in ("tenant_id", "tenant_slug", "amount", "total", "subtotal", "currency"):
            spoofed_payload = dict(quote_payload)
            spoofed_payload[forbidden_field] = self.TENANT_B_ID
            raw_spoofed_body = json.dumps(spoofed_payload).encode("utf-8")
            headers_auth, _ = self._make_signed_quote_request(
                payload=quote_payload,
                tenant_id_or_slug=self.TENANT_A_ID,
            )
            resp_field = self.client.post(
                "/api/v1/saas-billing/quotes",
                headers=headers_auth,
                content=raw_spoofed_body,
            )
            self.assertEqual(
                resp_field.status_code, 422,
                f"Authority field '{forbidden_field}' must be rejected with 422, got {resp_field.status_code}",
            )
            data_err = resp_field.json()
            self.assertEqual(data_err["error"]["code"], "BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED")

    # =========================================================================
    # SCENARIO 1B: Verified Tenant Repository PostgreSQL Isolation
    # =========================================================================
    def test_scenario_1b_verified_tenant_repository_postgres_isolation(self):
        """Verified canonical_tenant_id from auth is passed to repository and enforces PostgreSQL RLS isolation."""
        quote_a = self._quote()
        req_mapping = {
            "product": "STUDIO",
            "catalog_version": CATALOG_VERSION,
            "request_reference": self.ref_a,
            "idempotency_key": self.idem_a,
            "items": [{"sku": "STUDIO-ANNUAL-99K"}],
        }
        quote_req = SaaSQuoteRequest.from_mapping(req_mapping)
        headers_a, raw_body_a = self._make_signed_quote_request(
            payload=req_mapping,
            tenant_id_or_slug=self.TENANT_A_ID,
        )
        auth_context = verify_internal_saas_billing_request(
            headers=headers_a,
            http_method="POST",
            canonical_path="/api/v1/saas-billing/quotes",
            raw_body=raw_body_a,
            quote_request=quote_req,
            quote=quote_a,
            db_connection_factory=get_db_connection,
        )
        verified_tenant_id = str(auth_context.canonical_tenant_id)
        self.assertEqual(verified_tenant_id, self.TENANT_A_ID)

        # 1. Tenant A creates purchase via repository using verified canonical_tenant_id
        purchase_a = self.repository.create_purchase(
            canonical_tenant_id=verified_tenant_id,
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

        # 2. Tenant A reads back its effective entitlements using verified canonical_tenant_id
        entitlements_a = self.repository.get_effective_tenant_entitlements(
            canonical_tenant_id=verified_tenant_id,
            product=SaaSProduct.STUDIO,
        )
        self.assertEqual(entitlements_a["canonical_tenant_id"], self.TENANT_A_ID)
        self.assertEqual(entitlements_a["product"], "STUDIO")

        # 3. Verify under Tenant A's tenant_transaction context that its row is readable
        conn = get_db_connection()
        try:
            _assert_disposable_post_connect(conn)
            with tenant_transaction(verified_tenant_id, conn):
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
            _assert_disposable_post_connect(conn)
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
        quote_a = self._quote()
        with self.assertRaises(SaaSBillingRepositoryError):
            self.repository.create_purchase(
                canonical_tenant_id=self.TENANT_A_ID,
                product=SaaSProduct.STUDIO,
                request_reference=self.ref_a,
                idempotency_key=self.idem_b,
                quote=quote_a,
                tax_policy_id=self.TAX_POLICY_ID,
                credential_profile_id=self.PROFILE_ID,
            )

        # 3. Tenant A attempts to mutate Tenant B's purchase directly under Tenant A transaction
        conn = get_db_connection()
        try:
            _assert_disposable_post_connect(conn)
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
            _assert_disposable_post_connect(conn)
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
            spoofed_response.status_code, (401, 403),
            "Unverified spoofed tenant header must fail cryptographic verification with 401 or 403",
        )
        self.assertNotEqual(spoofed_response.status_code, 503)
        error_code = spoofed_response.json().get("error", {}).get("code")
        self.assertIn(
            error_code,
            ("MISSING_HMAC_HEADERS", "TENANT_SPOOFING_DETECTED", "ORDER_TENANT_MISMATCH", "BILLING_AUTH_REQUIRED"),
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
            _assert_disposable_post_connect(conn)
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE authenticated;")
                cur.execute("RESET app.current_tenant_id;")
                cur.execute("SELECT COUNT(*) FROM public.saas_billing_purchases;")
                self.assertEqual(cur.fetchone()[0], 0, "No rows visible without tenant context under RLS")
        finally:
            conn.close()

    # =========================================================================
    # SCENARIO 6: Sequential Connection Reuse Isolation
    # =========================================================================
    def test_scenario_6_sequential_connection_reuse_isolation(self):
        """Sequential connection reuse on a direct get_db_connection() does not leak app.current_tenant_id or ROLE."""
        conn = get_db_connection()
        try:
            _assert_disposable_post_connect(conn)
            # 1. Request Tenant A runs on direct connection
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

    # =========================================================================
    # SCENARIO 7: Connection Cleanup Failure Closes Connection
    # =========================================================================
    def test_scenario_7_connection_cleanup_failure_closes_connection(self):
        """Simulation of connection cleanup (RESET ROLE; RESET ALL;) failure closes the connection fail-closed.

        Validates both tenant_transaction() and worker_elevated_transaction() with owns_connection=False
        and owns_connection=True:
        1) Without primary exception: cleanup error is raised AND connection is closed AND next cursor() fails.
        2) With primary exception: primary exception is preserved (NOT overwritten) AND connection is closed AND next cursor() fails.
        """
        # 1. tenant_transaction with owns_connection=False, clean block
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with self.assertRaises(RuntimeError) as ctx_tt_clean:
            with tenant_transaction(self.TENANT_A_ID, proxy):
                with proxy.cursor() as cur:
                    cur.execute("SELECT 1;")
        self.assertIn("[DB_CLEANUP_FAIL_CLOSED]", str(ctx_tt_clean.exception))
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 2. tenant_transaction with owns_connection=False, primary exception
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with self.assertRaises(ZeroDivisionError) as ctx_tt_prim:
            with tenant_transaction(self.TENANT_A_ID, proxy):
                with proxy.cursor() as cur:
                    cur.execute("SELECT 1;")
                _ = 1 / 0
        self.assertEqual(str(ctx_tt_prim.exception), "division by zero")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 3. tenant_transaction with owns_connection=True, clean block
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(RuntimeError) as ctx_tt_own_clean:
                with tenant_transaction(self.TENANT_A_ID):
                    pass
        self.assertIn("[DB_CLEANUP_FAIL_CLOSED]", str(ctx_tt_own_clean.exception))
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 4. tenant_transaction with owns_connection=True, primary exception
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(KeyError) as ctx_tt_own_prim:
                with tenant_transaction(self.TENANT_A_ID):
                    raise KeyError("primary_tenant_tx_error")
        self.assertEqual(str(ctx_tt_own_prim.exception), "'primary_tenant_tx_error'")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 5. worker_elevated_transaction with owns_connection=False, clean block
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with self.assertRaises(RuntimeError) as ctx_wt_clean:
            with worker_elevated_transaction("worker-test", proxy):
                with proxy.cursor() as cur:
                    cur.execute("SELECT 1;")
        self.assertIn("[DB_CLEANUP_FAIL_CLOSED]", str(ctx_wt_clean.exception))
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 6. worker_elevated_transaction with owns_connection=False, primary exception
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with self.assertRaises(ZeroDivisionError) as ctx_wt_prim:
            with worker_elevated_transaction("worker-test", proxy):
                _ = 1 / 0
        self.assertEqual(str(ctx_wt_prim.exception), "division by zero")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 7. worker_elevated_transaction with owns_connection=True, clean block
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(RuntimeError) as ctx_wt_own_clean:
                with worker_elevated_transaction("worker-test"):
                    pass
        self.assertIn("[DB_CLEANUP_FAIL_CLOSED]", str(ctx_wt_own_clean.exception))
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 8. worker_elevated_transaction with owns_connection=True, primary exception
        real_conn = get_db_connection()
        proxy = _FailingCleanupConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(ValueError) as ctx_wt_own_prim:
                with worker_elevated_transaction("worker-test"):
                    raise ValueError("primary_worker_val_err")
        self.assertEqual(str(ctx_wt_own_prim.exception), "primary_worker_val_err")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

    # =========================================================================
    # SCENARIO 8: Rollback Failure Preserves Primary Exception and Closes Connection
    # =========================================================================
    def test_scenario_8_rollback_failure_preserves_primary_exception_and_closes_connection(self):
        """Simulation of rollback failure during primary exception preserves primary exception and closes connection.

        Validates all 4 combinations across tenant_transaction and worker_elevated_transaction:
        1) tenant_transaction with owns_connection=False + ZeroDivisionError -> ZeroDivisionError preserved, real_conn.closed is True, cursor() raises InterfaceError
        2) tenant_transaction with owns_connection=True + KeyError -> KeyError preserved, real_conn.closed is True, cursor() raises InterfaceError
        3) worker_elevated_transaction with owns_connection=False + ZeroDivisionError -> ZeroDivisionError preserved, real_conn.closed is True, cursor() raises InterfaceError
        4) worker_elevated_transaction with owns_connection=True + ValueError -> ValueError preserved, real_conn.closed is True, cursor() raises InterfaceError
        """
        # 1. tenant_transaction with owns_connection=False, primary exception (ZeroDivisionError)
        real_conn = get_db_connection()
        proxy = _FailingRollbackConnection(real_conn)
        with self.assertRaises(ZeroDivisionError) as ctx_tt_unowned:
            with tenant_transaction(self.TENANT_A_ID, proxy):
                with proxy.cursor() as cur:
                    cur.execute("SELECT 1;")
                _ = 1 / 0
        self.assertEqual(str(ctx_tt_unowned.exception), "division by zero")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 2. tenant_transaction with owns_connection=True, primary exception (KeyError)
        real_conn = get_db_connection()
        proxy = _FailingRollbackConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(KeyError) as ctx_tt_owned:
                with tenant_transaction(self.TENANT_A_ID):
                    raise KeyError("primary_tenant_tx_error")
        self.assertEqual(str(ctx_tt_owned.exception), "'primary_tenant_tx_error'")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 3. worker_elevated_transaction with owns_connection=False, primary exception (ZeroDivisionError)
        real_conn = get_db_connection()
        proxy = _FailingRollbackConnection(real_conn)
        with self.assertRaises(ZeroDivisionError) as ctx_wt_unowned:
            with worker_elevated_transaction("worker-test", proxy):
                with proxy.cursor() as cur:
                    cur.execute("SELECT 1;")
                _ = 1 / 0
        self.assertEqual(str(ctx_wt_unowned.exception), "division by zero")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

        # 4. worker_elevated_transaction with owns_connection=True, primary exception (ValueError)
        real_conn = get_db_connection()
        proxy = _FailingRollbackConnection(real_conn)
        with patch("app.core.database.get_db_connection", return_value=proxy):
            with self.assertRaises(ValueError) as ctx_wt_owned:
                with worker_elevated_transaction("worker-test"):
                    raise ValueError("primary_worker_val_err")
        self.assertEqual(str(ctx_wt_owned.exception), "primary_worker_val_err")
        self.assertTrue(real_conn.closed)
        with self.assertRaises(psycopg2.InterfaceError):
            real_conn.cursor()

    # =========================================================================
    # SCENARIO 9: Disposable Port Locked to 5433 Against Env Override
    # =========================================================================
    def test_scenario_9_disposable_port_locked_to_5433_against_env_override(self):
        """Hard-lock port 5433 against environment variable overrides.

        Validates both DATABASE_URL path and discrete credentials path:
        1) DATABASE_URL path: Override DATABASE_URL, POSTGRES_PORT, and EXPECTED_DISPOSABLE_PG_PORT to 5432
           -> get_db_connection() raises RuntimeError fail-closed and psycopg2.connect is never called.
        2) Discrete parameters path: Empty DATABASE_URL with POSTGRES_HOST=127.0.0.1, POSTGRES_PORT=5432,
           POSTGRES_DB=test_boontrack, POSTGRES_USER=postgres, POSTGRES_PASSWORD=postgres,
           and EXPECTED_DISPOSABLE_PG_PORT=5432 -> get_db_connection() raises RuntimeError fail-closed
           and psycopg2.connect is never called.
        """
        # 1. DATABASE_URL path
        env_override_url = {
            "DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/test_boontrack",
            "POSTGRES_PORT": "5432",
            "EXPECTED_DISPOSABLE_PG_PORT": "5432",
        }
        with patch.dict(os.environ, env_override_url):
            with patch("app.core.database.psycopg2.connect") as mock_connect:
                with self.assertRaises(RuntimeError) as ctx_url:
                    get_db_connection()
                self.assertIn("[SECURITY FAIL-CLOSED]", str(ctx_url.exception))
                self.assertIn("5432", str(ctx_url.exception))
                self.assertIn("5433", str(ctx_url.exception))
                mock_connect.assert_not_called()

        # 2. Discrete parameters path
        env_override_discrete = {
            "DATABASE_URL": "",
            "POSTGRES_HOST": "127.0.0.1",
            "POSTGRES_PORT": "5432",
            "POSTGRES_DB": "test_boontrack",
            "POSTGRES_USER": "postgres",
            "POSTGRES_PASSWORD": "postgres",
            "EXPECTED_DISPOSABLE_PG_PORT": "5432",
        }
        with patch.dict(os.environ, env_override_discrete):
            with patch("app.core.database.psycopg2.connect") as mock_connect:
                with self.assertRaises(RuntimeError) as ctx_discrete:
                    get_db_connection()
                self.assertIn("[SECURITY FAIL-CLOSED]", str(ctx_discrete.exception))
                self.assertIn("5432", str(ctx_discrete.exception))
                self.assertIn("5433", str(ctx_discrete.exception))
                mock_connect.assert_not_called()


if __name__ == "__main__":
    unittest.main()
