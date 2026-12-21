"""Regression coverage for canonical payment-order lookup against the production orders schema.

The production public.orders table stores the payable order value in gross_amount;
it does not expose an amount column. This test reproduces PostgreSQL SQLSTATE
42703 for the previous query and verifies CanonicalTenantResolver succeeds
against the corrected production-shaped schema.
"""
from __future__ import annotations

import os
import uuid

import psycopg2
import pytest

from app.core.security.payment_auth_guard import CanonicalTenantResolver
from app.core.security.test_isolation_guard import (
    assert_disposable_postgres_target,
    verify_connected_postgres_is_disposable,
)


def test_authoritative_order_lookup_uses_production_orders_columns() -> None:
    dsn = os.getenv("DATABASE_URL", "").strip()
    if not dsn:
        pytest.skip("DATABASE_URL is not configured; disposable PostgreSQL integration is CI-only.")

    # Hard safety boundary: this test must never connect to a Production database.
    assert_disposable_postgres_target(dsn=dsn, allow_if_unconfigured=False)
    conn = psycopg2.connect(dsn, connect_timeout=5)
    try:
        verify_connected_postgres_is_disposable(conn)

        tenant_id = str(uuid.uuid4())
        order_id = f"ORD-RESOLVER-SCHEMA-{uuid.uuid4().hex[:12].upper()}"

        # Mirror only the columns used by the authoritative join. In particular,
        # gross_amount exists while amount intentionally does not, matching Production.
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TEMP TABLE tenants (
                    id UUID PRIMARY KEY,
                    slug TEXT NOT NULL
                ) ON COMMIT PRESERVE ROWS
                """
            )
            cur.execute(
                """
                CREATE TEMP TABLE orders (
                    id TEXT PRIMARY KEY,
                    tenant_id UUID NOT NULL,
                    tenant_slug TEXT,
                    gross_amount NUMERIC NOT NULL,
                    sku_id TEXT,
                    product_id TEXT,
                    status TEXT
                ) ON COMMIT PRESERVE ROWS
                """
            )
            cur.execute(
                "INSERT INTO tenants (id, slug) VALUES (%s, %s)",
                (tenant_id, "schema-regression"),
            )
            cur.execute(
                """
                INSERT INTO orders
                    (id, tenant_id, tenant_slug, gross_amount, sku_id, product_id, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    order_id,
                    tenant_id,
                    "schema-regression",
                    2000,
                    "qris-smoke-test",
                    "qris-smoke-test",
                    "PENDING",
                ),
            )
        conn.commit()

        # Reproduce the previous broken SELECT against the production-shaped schema.
        previous_query = CanonicalTenantResolver.AUTHORITATIVE_JOIN_SQL.replace(
            "COALESCE(o.gross_amount, 0) AS gross_amount",
            "COALESCE(o.gross_amount, o.amount, 0) AS gross_amount",
        )
        assert previous_query != CanonicalTenantResolver.AUTHORITATIVE_JOIN_SQL

        with conn.cursor() as cur:
            cur.execute("SAVEPOINT before_previous_query")
            with pytest.raises(psycopg2.errors.UndefinedColumn) as exc_info:
                cur.execute(previous_query, (order_id,))
            assert exc_info.value.pgcode == "42703"
            cur.execute("ROLLBACK TO SAVEPOINT before_previous_query")
            cur.execute("RELEASE SAVEPOINT before_previous_query")

        # The current resolver query must execute successfully against the same
        # schema and return the authoritative amount and tenant identity.
        resolver = CanonicalTenantResolver(lambda: conn)
        context = resolver.resolve_order_tenant_strict(
            order_id,
            expected_actor_tenant_id=tenant_id,
        )
        assert context.order_id == order_id
        assert context.canonical_tenant_id == tenant_id
        assert context.canonical_tenant_slug == "schema-regression"
        assert context.gross_amount == 2000
        assert context.sku_id == "qris-smoke-test"
        assert context.order_status == "PENDING"
    finally:
        try:
            conn.close()
        except Exception:
            pass
