"""Regression coverage for CanonicalTenantResolver against the live orders schema shape.

The production public.orders table deliberately has no `amount` or `sku_id`
columns. Keep the fake cursor schema-aware so an invalid qualified SQL column
fails at query execution, just as PostgreSQL would (SQLSTATE 42703).
"""
from __future__ import annotations

import re
from typing import Any

from app.core.security.payment_auth_guard import CanonicalTenantResolver


ORDER_ID = "ORD-CANONICAL-RESOLVER-SCHEMA-PARITY"
TENANT_ID = "e12acd29-6c18-487b-ade7-5422878c1c36"

# Read-only snapshot of the relevant Production public.orders/public.tenants
# column names. In particular, amount and sku_id are intentionally absent.
ORDERS_COLUMNS = frozenset(
    {
        "id",
        "tenant_id",
        "tenant_slug",
        "gross_amount",
        "product_id",
        "status",
    }
)
TENANTS_COLUMNS = frozenset({"id", "slug"})


class _ProductionSchemaCursor:
    def __init__(self) -> None:
        self.row: tuple[Any, ...] | None = None
        self.executed_sql: str | None = None
        self.closed = False

    def execute(self, statement: str, params: tuple[Any, ...] | None = None) -> None:
        self.executed_sql = statement
        if params != (ORDER_ID,):
            raise AssertionError(f"Unexpected resolver query parameters: {params!r}")

        # Enforce the known Production schema shape for every qualified
        # column reference in the resolver statement.
        for alias, column in re.findall(
            r"\b([ot])\.([a-z_][a-z0-9_]*)\b",
            statement,
            flags=re.IGNORECASE,
        ):
            available = ORDERS_COLUMNS if alias.lower() == "o" else TENANTS_COLUMNS
            if column.lower() not in available:
                raise AssertionError(
                    f"SQL references missing Production column {alias}.{column}"
                )

        if "o.amount" in statement or "o.sku_id" in statement:
            raise AssertionError("Resolver SQL regressed to non-existent orders columns")

        self.row = (
            ORDER_ID,
            TENANT_ID,
            "onlineboost",
            TENANT_ID,
            "onlineboost",
            2000,
            "sku-smoke-test",
            "PENDING",
        )

    def fetchone(self) -> tuple[Any, ...] | None:
        return self.row

    def close(self) -> None:
        self.closed = True


class _ProductionSchemaConnection:
    def __init__(self) -> None:
        self.cursor_instance = _ProductionSchemaCursor()
        self.closed = False

    def cursor(self) -> _ProductionSchemaCursor:
        return self.cursor_instance

    def close(self) -> None:
        self.closed = True


def test_canonical_tenant_resolver_uses_only_production_orders_columns() -> None:
    connection = _ProductionSchemaConnection()
    resolver = CanonicalTenantResolver(lambda: connection)

    context = resolver.resolve_order_tenant_strict(order_id=ORDER_ID)

    assert context.order_id == ORDER_ID
    assert context.canonical_tenant_id == TENANT_ID
    assert context.canonical_tenant_slug == "onlineboost"
    assert context.gross_amount == 2000
    assert context.sku_id == "sku-smoke-test"
    assert context.order_status == "PENDING"
    assert connection.cursor_instance.closed is True
    assert connection.closed is True
    assert connection.cursor_instance.executed_sql is not None
    assert "COALESCE(o.gross_amount, 0) AS gross_amount" in connection.cursor_instance.executed_sql
    assert "COALESCE(NULLIF(BTRIM(o.product_id), ''), '') AS sku_id" in connection.cursor_instance.executed_sql
    assert "o.amount" not in connection.cursor_instance.executed_sql
    assert "o.sku_id" not in connection.cursor_instance.executed_sql
