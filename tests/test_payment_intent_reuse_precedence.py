"""Regression coverage for legacy payment intent reuse and Migration 037.

The SQL rehearsal runs only in the workflow's guarded disposable PostgreSQL
service (TEST_REQUIRE_DISPOSABLE_SERVICES=1). It creates and drops one isolated
schema; it never targets a configured application database outside CI.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.routes.payment import _resolve_reused_payment_intent_status
from app.services.payment_intent_lifecycle import PaymentIntentLifecycleService


UTC_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
PAST = (UTC_NOW - timedelta(minutes=5)).isoformat()
FUTURE = (UTC_NOW + timedelta(minutes=15)).isoformat()


@pytest.mark.parametrize(
    ("intent_data", "expected"),
    [
        pytest.param(
            {"status": "SETTLED", "initiation_state": "PAID", "expires_at": PAST, "qr_string": "legacy-paid-qr"},
            "PAID",
            id="settled-remains-paid-even-with-old-expiry",
        ),
        pytest.param(
            {"status": "PENDING", "initiation_state": "EXPIRED", "expires_at": PAST, "qr_string": "legacy-expired-qr"},
            "EXPIRED",
            id="expired-pending-with-qr-is-not-active",
        ),
        pytest.param(
            {"status": "PENDING", "initiation_state": "EXPIRED", "expires_at": PAST, "qr_string": None},
            "EXPIRED",
            id="expired-pending-without-qr-fails-closed",
        ),
        pytest.param(
            {"status": "PENDING", "initiation_state": "ACTIVE", "expires_at": PAST, "qr_string": "stale-qr"},
            "EXPIRED",
            id="timestamp-expiry-precedes-active-state",
        ),
        pytest.param(
            {"status": "CANCELLED", "initiation_state": "INITIATING", "expires_at": FUTURE, "qr_string": "cancelled-qr"},
            "CANCELLED",
            id="cancelled-status-precedes-active-qr",
        ),
        pytest.param(
            {"status": "PENDING", "initiation_state": "ACTIVE", "expires_at": FUTURE, "qr_string": "fresh-qr"},
            "ACTIVE",
            id="unexpired-new-qris-remains-active",
        ),
        pytest.param(
            {"status": "PENDING", "initiation_state": "ACTIVE", "expires_at": "not-a-timestamp", "qr_string": "uncertain-qr"},
            "EXPIRED",
            id="malformed-expiry-fails-closed",
        ),
    ],
)
def test_reused_payment_intent_terminal_precedence(intent_data, expected):
    assert _resolve_reused_payment_intent_status(intent_data, now_utc=UTC_NOW) == expected


class _RecordingCursor:
    def __init__(self, connection):
        self.connection = connection
        self.result = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, query, params=None):
        normalized = " ".join(str(query).split())
        self.connection.statements.append((normalized, params))
        if normalized.startswith("SELECT id, tenant_id, order_id"):
            self.result = None
        elif normalized.startswith("INSERT INTO public.payment_intents"):
            self.result = (str(uuid.uuid4()), datetime.now(timezone.utc))
        else:
            raise AssertionError(f"Unexpected SQL during new-intent lifecycle test: {normalized}")

    def fetchone(self):
        return self.result


class _RecordingConnection:
    def __init__(self):
        self.statements = []
        self.closed = 0

    def cursor(self):
        return _RecordingCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = 1


def test_new_qris_intent_starts_initiating_and_fresh_provider_qr_is_reusable():
    connection = _RecordingConnection()
    lifecycle = PaymentIntentLifecycleService()

    created = lifecycle.initiate_or_reconcile_intent(
        tenant_id="tenant-qris-regression",
        order_id="order-qris-regression",
        amount=2000,
        total_amount=2000,
        idempotency_key="idem-qris-regression-037",
        request_payload={"tenant_id": "tenant-qris-regression", "order_id": "order-qris-regression", "amount": 2000},
        db_conn=connection,
    )

    assert created["is_reused"] is False
    assert created["status"] == "PENDING"
    assert created["initiation_state"] == "INITIATING"
    assert any("INSERT INTO public.payment_intents" in query for query, _ in connection.statements)

    # Contract after the provider returns a fresh QR: the expiry is in the
    # future, so the route may replay it as ACTIVE on an idempotent retry.
    provider_result = {
        "status": "PENDING",
        "initiation_state": "ACTIVE",
        "qr_string": "000201010212NEW-EMVCO-QR",
        "qr_image_url": "https://example.invalid/fresh-qris.png",
        "expires_at": FUTURE,
    }
    assert _resolve_reused_payment_intent_status(provider_result, now_utc=UTC_NOW) == "ACTIVE"


def test_migration_037_rehearsal_backfills_legacy_rows_and_preserves_orders():
    if os.getenv("CI") != "true" or os.getenv("TEST_REQUIRE_DISPOSABLE_SERVICES") != "1":
        pytest.skip("Requires the workflow's guarded disposable PostgreSQL service.")

    import psycopg2
    from psycopg2 import errors, sql

    from app.core.database import get_db_connection

    migration_path = Path(__file__).resolve().parents[1] / "migrations" / "037_core_payment_intent_idempotency_and_settlement_outbox.sql"
    migration_sql = migration_path.read_text(encoding="utf-8")
    schema = "payment_m037_rehearsal_" + uuid.uuid4().hex[:12]
    conn = get_db_connection()
    orders_marker = "preserve-existing-orders-row"
    try:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL(
                    """
                    CREATE TABLE {}.payment_intents (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        tenant_id VARCHAR(100) NOT NULL,
                        order_id VARCHAR(150) NOT NULL,
                        amount BIGINT NOT NULL,
                        unique_code INT NOT NULL DEFAULT 0,
                        total_amount BIGINT NOT NULL,
                        qr_string TEXT,
                        qr_image_url TEXT,
                        status VARCHAR(50) DEFAULT 'PENDING',
                        expires_at TIMESTAMPTZ,
                        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_payment_intent_tenant_order UNIQUE (tenant_id, order_id)
                    )
                    """
                ).format(sql.Identifier(schema))
            )
            cur.execute(
                sql.SQL("CREATE TABLE {}.orders (id TEXT PRIMARY KEY, marker TEXT NOT NULL)").format(
                    sql.Identifier(schema)
                )
            )
            cur.execute(
                sql.SQL("INSERT INTO {}.orders (id, marker) VALUES ('order-guard', %s)").format(
                    sql.Identifier(schema)
                ),
                (orders_marker,),
            )
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at, created_at)
                    SELECT 'tenant-settled', 'settled-' || g, 2000, 2000,
                           'settled-qr-' || g, 'SETTLED', CURRENT_TIMESTAMP - INTERVAL '1 hour',
                           CURRENT_TIMESTAMP - INTERVAL '2 days'
                    FROM generate_series(1, 2) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at, created_at)
                    SELECT 'tenant-pending-qr', 'pending-qr-' || g, 2000, 2000,
                           'expired-qr-' || g, 'PENDING', CURRENT_TIMESTAMP - INTERVAL '1 hour',
                           CURRENT_TIMESTAMP - INTERVAL '2 days'
                    FROM generate_series(1, 1441) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at, created_at)
                    SELECT 'tenant-pending-no-qr', 'pending-no-qr-' || g, 2000, 2000,
                           NULL, 'PENDING', CURRENT_TIMESTAMP - INTERVAL '1 hour',
                           CURRENT_TIMESTAMP - INTERVAL '2 days'
                    FROM generate_series(1, 3) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            conn.commit()

        # The strict timeout turns unexpected DDL lock waits into a failed
        # rehearsal instead of allowing an open-ended lock acquisition.
        with conn.cursor() as cur:
            cur.execute("SET lock_timeout = '3s'; SET statement_timeout = '60s';")
            cur.execute("SELECT to_regclass(%s)::oid", (f'"{schema}".orders',))
            before_orders_oid = cur.fetchone()[0]
            # The migration is the exact checked-in SQL, qualified into a
            # disposable schema. The guarded CI connection never targets Prod.
            isolated_sql = migration_sql.replace("public.", f'"{schema}".')
            cur.execute(isolated_sql)
            conn.commit()

        with conn.cursor() as cur:
            cur.execute(
                sql.SQL(
                    """
                    SELECT initiation_state, COUNT(*)
                    FROM {}.payment_intents
                    GROUP BY initiation_state
                    ORDER BY initiation_state
                    """
                ).format(sql.Identifier(schema))
            )
            states = dict(cur.fetchall())
            assert states == {"EXPIRED": 1444, "PAID": 2}
            assert "INITIATING" not in states

            cur.execute(
                sql.SQL(
                    """
                    SELECT
                        COUNT(*) AS total_rows,
                        COUNT(*) FILTER (WHERE status = 'SETTLED') AS settled_rows,
                        COUNT(*) FILTER (WHERE status = 'PENDING' AND qr_string IS NOT NULL) AS pending_with_qr,
                        COUNT(*) FILTER (WHERE status = 'PENDING' AND qr_string IS NULL) AS pending_without_qr,
                        COUNT(*) FILTER (WHERE expires_at <= CURRENT_TIMESTAMP) AS expired_rows
                    FROM {}.payment_intents
                    """
                ).format(sql.Identifier(schema))
            )
            snapshot = cur.fetchone()
            assert snapshot == (1446, 2, 1441, 3, 1446)

            cur.execute(
                sql.SQL("SELECT to_regclass(%s)::oid").format(sql.SQL("")),
                (f'"{schema}".orders',),
            )
            after_orders_oid = cur.fetchone()[0]
            cur.execute(
                sql.SQL("SELECT marker FROM {}.orders WHERE id = 'order-guard'").format(
                    sql.Identifier(schema)
                )
            )
            assert before_orders_oid == after_orders_oid
            assert cur.fetchone()[0] == orders_marker

            cur.execute(
                sql.SQL(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = to_regclass(%s)"
                ),
                (f'"{schema}".payment_outbox_events',),
            )
            assert cur.fetchone() == (True, True)

            cur.execute(
                sql.SQL("SELECT to_regclass(%s)").format(sql.SQL("")),
                (f'"{schema}".idx_payment_intents_idempotency_key',),
            )
            assert cur.fetchone()[0] is None

            # New intents keep the INITIATING default, then a provider-confirmed
            # future QR transitions to ACTIVE and is reusable on retry.
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, status, qr_string,
                         expires_at, idempotency_key, request_fingerprint)
                    VALUES ('tenant-new', 'new-qris', 2000, 2000, 'PENDING',
                            '000201010212NEW-QR', CURRENT_TIMESTAMP + INTERVAL '15 minutes',
                            'idem-new-qris', 'fingerprint-new-qris')
                    RETURNING id, initiation_state, status, qr_string, qr_image_url, expires_at
                    """
                ).format(sql.Identifier(schema))
            )
            new_row = cur.fetchone()
            assert new_row[1] == "INITIATING"
            cur.execute(
                sql.SQL("UPDATE {}.payment_intents SET initiation_state = 'ACTIVE' WHERE id = %s").format(
                    sql.Identifier(schema)
                ),
                (new_row[0],),
            )
            cur.execute(
                sql.SQL(
                    "SELECT initiation_state, status, qr_string, qr_image_url, expires_at FROM {}.payment_intents WHERE id = %s"
                ).format(sql.Identifier(schema)),
                (new_row[0],),
            )
            active_row = cur.fetchone()
            assert _resolve_reused_payment_intent_status(
                {
                    "initiation_state": active_row[0],
                    "status": active_row[1],
                    "qr_string": active_row[2],
                    "qr_image_url": active_row[3],
                    "expires_at": active_row[4],
                }
            ) == "ACTIVE"

            cur.execute("SAVEPOINT idempotency_duplicate")
            with pytest.raises(errors.UniqueViolation):
                cur.execute(
                    sql.SQL(
                        """
                        INSERT INTO {}.payment_intents
                            (tenant_id, order_id, amount, total_amount, idempotency_key, request_fingerprint)
                        VALUES ('tenant-new', 'new-qris-duplicate', 2000, 2000, 'idem-new-qris', 'fingerprint-duplicate')
                        """
                    ).format(sql.Identifier(schema))
                )
            cur.execute("ROLLBACK TO SAVEPOINT idempotency_duplicate")
            cur.execute("RELEASE SAVEPOINT idempotency_duplicate")
            conn.commit()
    finally:
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            conn.commit()
        finally:
            conn.close()
