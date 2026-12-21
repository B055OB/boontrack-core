"""Regression tests for terminal-before-active payment intent precedence and safe Migration 037.

The PostgreSQL rehearsal runs only when TEST_REQUIRE_DISPOSABLE_SERVICES=1 and
operates inside a unique temporary schema on a disposable localhost database.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.core.security.payment_auth_guard import CanonicalTenantResolver
from app.routes import payment as payment_route
from app.routes.payment import _resolve_reused_payment_intent_status


REPO_ROOT = Path(__file__).resolve().parents[1]
MIGRATION_037 = (
    REPO_ROOT
    / "migrations"
    / "037_core_payment_intent_idempotency_and_settlement_outbox.sql"
)

UTC_NOW = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
PAST_ISO = (UTC_NOW - timedelta(hours=2)).isoformat()
FUTURE_ISO = (UTC_NOW + timedelta(minutes=30)).isoformat()


@pytest.mark.parametrize(
    ("intent_data", "expected"),
    [
        # Category 1: 2 Production SETTLED rows (with QR, past expiry) -> PAID
        pytest.param(
            {
                "status": "SETTLED",
                "initiation_state": "PAID",
                "qr_string": "000201010212PAID",
                "expires_at": PAST_ISO,
            },
            "PAID",
            id="prod-cat1-settled-with-qr-past-expiry",
        ),
        pytest.param(
            {
                "status": "SETTLED",
                "initiation_state": "INITIATING",
                "qr_string": "000201010212PAID",
                "expires_at": PAST_ISO,
            },
            "PAID",
            id="settled-wins-over-initiating-and-past-expiry",
        ),
        pytest.param(
            {
                "status": "PAID",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212PAID",
                "expires_at": PAST_ISO,
            },
            "PAID",
            id="paid-status-wins-over-active-and-past-expiry",
        ),
        # Category 2: 1,441 Production PENDING expired rows (with QR) -> EXPIRED
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "EXPIRED",
                "qr_string": "000201010212EXPIRED",
                "expires_at": PAST_ISO,
            },
            "EXPIRED",
            id="prod-cat2-pending-expired-with-qr",
        ),
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "INITIATING",
                "qr_string": "000201010212EXPIRED",
                "expires_at": PAST_ISO,
            },
            "EXPIRED",
            id="pending-initiating-with-past-expiry-returns-expired",
        ),
        pytest.param(
            {
                "status": "ACTIVE",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212STALE",
                "expires_at": PAST_ISO,
            },
            "EXPIRED",
            id="active-with-past-expiry-returns-expired",
        ),
        # Category 3: 3 Production PENDING expired rows (without QR) -> EXPIRED (fail-closed)
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "EXPIRED",
                "qr_string": None,
                "expires_at": PAST_ISO,
            },
            "EXPIRED",
            id="prod-cat3-pending-expired-without-qr",
        ),
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "PROVIDER_UNKNOWN",
                "qr_string": None,
                "expires_at": PAST_ISO,
            },
            "EXPIRED",
            id="pending-unknown-without-qr-past-expiry-fails-closed",
        ),
        # Other terminal states win over QR presence
        pytest.param(
            {
                "status": "CANCELLED",
                "initiation_state": "INITIATING",
                "qr_string": "000201010212CANCELLED",
                "expires_at": FUTURE_ISO,
            },
            "CANCELLED",
            id="cancelled-wins-over-future-qr",
        ),
        pytest.param(
            {
                "status": "FAILED",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212FAILED",
                "expires_at": FUTURE_ISO,
            },
            "CANCELLED",
            id="failed-wins-over-future-qr",
        ),
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "QUARANTINED_LATE_SETTLEMENT",
                "qr_string": "000201010212QUARANTINE",
                "expires_at": FUTURE_ISO,
            },
            "QUARANTINED_LATE_SETTLEMENT",
            id="quarantined-wins-over-future-qr",
        ),
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "EXPIRED",
                "qr_string": "000201010212EXPIRED",
                "expires_at": FUTURE_ISO,
            },
            "EXPIRED",
            id="explicit-expired-state-wins-over-future-expiry",
        ),
        # Malformed expiry fails closed as EXPIRED
        pytest.param(
            {
                "status": "ACTIVE",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212BADEXP",
                "expires_at": "not-a-timestamp",
            },
            "EXPIRED",
            id="malformed-expiry-fails-closed",
        ),
        # Valid active QR (non-terminal, future expiry) -> ACTIVE
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212ACTIVE",
                "expires_at": FUTURE_ISO,
            },
            "ACTIVE",
            id="valid-future-qr-is-active",
        ),
        # Fresh in-flight intent without QR -> None (falls through to reconciliation)
        pytest.param(
            {
                "status": "PENDING",
                "initiation_state": "INITIATING",
                "qr_string": None,
                "expires_at": FUTURE_ISO,
            },
            None,
            id="fresh-initiating-without-qr-continues-to-reconcile",
        ),
    ],
)
def test_resolve_reused_payment_intent_status_precedence(intent_data, expected):
    assert _resolve_reused_payment_intent_status(intent_data, now_utc=UTC_NOW) == expected


def _make_request_and_auth():
    payload = payment_route.CreateDynamicQRISRequest(
        external_id="ORD-PRECEDENCE-001",
        amount=50000,
        tenant_slug="tenant_test",
        customer_name="Test Buyer",
    )
    http_req = MagicMock()
    http_req.headers = {"idempotency-key": "ik-precedence-001"}
    http_req.method = "POST"
    http_req.url.path = "/api/v1/payments/create"
    http_req.body = AsyncMock(return_value=b"{}")

    auth_ctx = MagicMock()
    auth_ctx.canonical_tenant_slug = "tenant_test"
    return payload, http_req, auth_ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("intent_override", "expected_http", "expected_status_or_code"),
    [
        # Category 1: SETTLED with QR and stale past expiry -> HTTP 200 status=PAID (never ACTIVE)
        (
            {
                "status": "SETTLED",
                "initiation_state": "PAID",
                "qr_string": "000201010212PAID",
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            },
            200,
            "PAID",
        ),
        # Category 2: PENDING expired with QR -> HTTP 409 PAYMENT_INTENT_EXPIRED (never ACTIVE)
        (
            {
                "status": "PENDING",
                "initiation_state": "EXPIRED",
                "qr_string": "000201010212EXPIRED",
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            },
            409,
            "PAYMENT_INTENT_EXPIRED",
        ),
        # Category 3: PENDING expired without QR -> HTTP 409 PAYMENT_INTENT_EXPIRED (no auto QR reissue)
        (
            {
                "status": "PENDING",
                "initiation_state": "EXPIRED",
                "qr_string": None,
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            },
            409,
            "PAYMENT_INTENT_EXPIRED",
        ),
        # Fresh QR with future expiry -> HTTP 200 status=ACTIVE
        (
            {
                "status": "PENDING",
                "initiation_state": "ACTIVE",
                "qr_string": "000201010212ACTIVE",
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            },
            200,
            "ACTIVE",
        ),
        # Fresh non-expired INITIATING without QR and without provider_ref -> HTTP 503 fail-closed
        (
            {
                "status": "PENDING",
                "initiation_state": "INITIATING",
                "qr_string": None,
                "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            },
            503,
            "PAYMENT_INTENT_RECONCILIATION_REQUIRED",
        ),
    ],
)
async def test_route_reused_intent_precedence(
    intent_override,
    expected_http,
    expected_status_or_code,
):
    payload, http_req, auth_ctx = _make_request_and_auth()
    intent_payload = {
        "id": "11111111-1111-1111-1111-111111111111",
        "idempotency_key": "ik-precedence-001",
        "is_reused": True,
        "amount": 50000,
        "qr_image_url": "",
        **intent_override,
    }
    fake_conn = MagicMock()
    fake_adapter = MagicMock()
    fake_adapter.create_dynamic_qris = AsyncMock(
        side_effect=AssertionError("Must not call provider create_dynamic_qris for reused intent")
    )
    fake_adapter.reconcile_dynamic_qris_by_reference = AsyncMock(
        side_effect=AssertionError("Must not call provider reconcile for terminal/active/ref-less reused intent")
    )
    fake_lifecycle = MagicMock()
    fake_lifecycle.initiate_or_reconcile_intent = MagicMock(return_value=intent_payload)

    with (
        patch.object(payment_route, "get_db_connection", return_value=fake_conn),
        patch(
            "app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request",
            return_value=auth_ctx,
        ),
        patch(
            "app.services.tenant_context_resolver.tenant_context_resolver.resolve_context",
            new=AsyncMock(return_value={"tenant_id": "tenant_test"}),
        ),
        patch(
            "app.services.payment.factory.PaymentAdapterFactory.resolve",
            return_value=fake_adapter,
        ),
        patch(
            "app.services.payment_intent_lifecycle.PaymentIntentLifecycleService",
            return_value=fake_lifecycle,
        ),
    ):
        if expected_http == 200:
            resp = await payment_route.create_dynamic_qris_endpoint(
                request=http_req,
                payload=payload,
            )
            assert resp.status == expected_status_or_code
        else:
            with pytest.raises(HTTPException) as exc_info:
                await payment_route.create_dynamic_qris_endpoint(
                    request=http_req,
                    payload=payload,
                )
            assert exc_info.value.status_code == expected_http
            assert exc_info.value.detail["error_code"] == expected_status_or_code

    fake_adapter.create_dynamic_qris.assert_not_called()
    fake_adapter.reconcile_dynamic_qris_by_reference.assert_not_called()


def test_migration_037_static_safety_invariants():
    sql_text = MIGRATION_037.read_text(encoding="utf-8")
    sql_code_lines = [
        line for line in sql_text.splitlines() if not line.lstrip().startswith("--")
    ]
    sql_code = "\n".join(sql_code_lines).upper()

    assert "DROP NOT NULL" not in sql_code
    assert "CREATE INDEX IF NOT EXISTS IDX_PAYMENT_INTENTS_IDEMPOTENCY_KEY" not in sql_code
    assert "DROP TABLE" not in sql_code
    assert "DROP COLUMN" not in sql_code
    assert "TRUNCATE" not in sql_code
    assert "DELETE FROM" not in sql_code
    assert "PUBLIC.ORDERS" not in sql_code
    assert "WHERE INITIATION_STATE IS NULL" in sql_code
    assert "ENABLE ROW LEVEL SECURITY" in sql_code
    assert "FORCE ROW LEVEL SECURITY" in sql_code
    assert "LOCK_TIMEOUT" in sql_code
    assert "STATEMENT_TIMEOUT" in sql_code
    assert "REVOKE ALL PRIVILEGES" in sql_code
    assert "FROM PUBLIC, ANON, AUTHENTICATED" in sql_code
    assert "GRANT ALL PRIVILEGES" in sql_code
    assert "TO SERVICE_ROLE" in sql_code
    assert "AGGREGATE_ID VARCHAR(150) NOT NULL" in sql_code


def test_migration_037_rehearsal_on_disposable_pg():
    if os.getenv("TEST_REQUIRE_DISPOSABLE_SERVICES") != "1":
        pytest.skip("Set TEST_REQUIRE_DISPOSABLE_SERVICES=1 to run disposable PostgreSQL rehearsal.")

    import psycopg2
    from psycopg2 import errors, sql

    dsn = os.getenv("TEST_DATABASE_URL") or os.getenv("DATABASE_URL")
    assert dsn, "Disposable TEST_DATABASE_URL is required."

    schema = f"rehearsal_037_{uuid.uuid4().hex[:12]}"
    raw_sql = MIGRATION_037.read_text(encoding="utf-8")
    # Rewrite explicit public references into the isolated rehearsal schema only.
    scoped_sql = (
        raw_sql.replace("public.", f'"{schema}".')
        .replace("schemaname = 'public'", f"schemaname = '{schema}'")
    )
    # Remove inner BEGIN/COMMIT only? No — execute Migration 037 verbatim in its own transaction!
    # We pass search_path via session option before running Migration 037.

    conn = psycopg2.connect(dsn)
    conn.autocommit = False
    try:
        with conn.cursor() as cur:
            # Ensure Supabase-equivalent roles exist in the disposable database if missing.
            for role_name in ("anon", "authenticated", "service_role"):
                cur.execute(
                    "SELECT 1 FROM pg_roles WHERE rolname = %s",
                    (role_name,),
                )
                if cur.fetchone() is None:
                    if role_name == "service_role":
                        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN BYPASSRLS").format(sql.Identifier(role_name)))
                    else:
                        cur.execute(sql.SQL("CREATE ROLE {} NOLOGIN NOBYPASSRLS").format(sql.Identifier(role_name)))

            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO service_role").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO service_role").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL(
                    "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT ALL PRIVILEGES ON TABLES TO anon, authenticated"
                ).format(sql.Identifier(schema))
            )
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            conn.commit()

            # Sentinel orders table (must remain untouched by Migration 037).
            cur.execute(
                sql.SQL(
                    """
                    CREATE TABLE {}.orders (
                        id VARCHAR(64) PRIMARY KEY,
                        marker TEXT NOT NULL
                    )
                    """
                ).format(sql.Identifier(schema))
            )
            orders_marker = f"untouched-{uuid.uuid4().hex}"
            cur.execute(
                sql.SQL("INSERT INTO {}.orders (id, marker) VALUES ('order-guard', %s)").format(
                    sql.Identifier(schema)
                ),
                (orders_marker,),
            )
            cur.execute("SELECT to_regclass(%s)::oid", (f'"{schema}".orders',))
            before_orders_oid = cur.fetchone()[0]

            # Legacy Production payment_intents shape (1,446 rows; qr_string & expires_at already nullable).
            cur.execute(
                sql.SQL(
                    """
                    CREATE TABLE {}.payment_intents (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        tenant_id VARCHAR(100) NOT NULL,
                        order_id VARCHAR(150) NOT NULL,
                        amount BIGINT NOT NULL,
                        unique_code INT DEFAULT 0,
                        total_amount BIGINT NOT NULL,
                        qr_string TEXT,
                        qr_image_url TEXT,
                        status VARCHAR(50) DEFAULT 'PENDING',
                        expires_at TIMESTAMPTZ DEFAULT (now() + interval '1 day'),
                        created_at TIMESTAMPTZ DEFAULT now(),
                        CONSTRAINT uq_payment_intent_tenant_order UNIQUE (tenant_id, order_id)
                    )
                    """
                ).format(sql.Identifier(schema))
            )

            # 2 SETTLED rows with QR and past expiry
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at)
                    SELECT 't_hist', 'ORD-SETTLED-' || g, 10000, 10000,
                           '000201010212PAID-' || g, 'SETTLED', now() - interval '2 days'
                    FROM generate_series(1, 2) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            # 1,441 PENDING expired rows with QR
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at)
                    SELECT 't_hist', 'ORD-PEND-QR-' || g, 15000, 15000,
                           '000201010212EXP-' || g, 'PENDING', now() - interval '1 day'
                    FROM generate_series(1, 1441) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            # 3 PENDING expired rows without QR
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, qr_string, status, expires_at)
                    SELECT 't_hist', 'ORD-PEND-NOQR-' || g, 20000, 20000,
                           NULL, 'PENDING', now() - interval '1 day'
                    FROM generate_series(1, 3) AS g
                    """
                ).format(sql.Identifier(schema))
            )
            conn.commit()

        # Run Migration 037 (first application).
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        conn.commit()
        with conn.cursor() as cur:
            cur.execute(scoped_sql)
        conn.commit()

        # Verify state distribution, schema constraints, indexes, RLS, and orders integrity.
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL(
                    "SELECT initiation_state, COUNT(*) FROM {}.payment_intents GROUP BY 1 ORDER BY 1"
                ).format(sql.Identifier(schema))
            )
            assert dict(cur.fetchall()) == {"EXPIRED": 1444, "PAID": 2}

            cur.execute(
                sql.SQL(
                    """
                    SELECT
                        COUNT(*),
                        COUNT(*) FILTER (WHERE status = 'SETTLED' AND qr_string IS NOT NULL),
                        COUNT(*) FILTER (WHERE status = 'PENDING' AND qr_string IS NOT NULL AND expires_at <= now()),
                        COUNT(*) FILTER (WHERE status = 'PENDING' AND qr_string IS NULL AND expires_at <= now())
                    FROM {}.payment_intents
                    """
                ).format(sql.Identifier(schema))
            )
            assert cur.fetchone() == (1446, 2, 1441, 3)

            # Check column nullability & default
            cur.execute(
                """
                SELECT column_name, is_nullable, column_default
                FROM information_schema.columns
                WHERE table_schema = %s AND table_name = 'payment_intents'
                  AND column_name IN ('qr_string', 'expires_at', 'initiation_state')
                ORDER BY column_name
                """,
                (schema,),
            )
            cols = {name: (nullable, default) for name, nullable, default in cur.fetchall()}
            assert cols["qr_string"][0] == "YES"
            assert cols["expires_at"][0] == "YES"
            assert cols["initiation_state"][0] == "NO"
            assert "INITIATING" in (cols["initiation_state"][1] or "")

            # Redundant index must NOT exist; unique constraint MUST exist
            cur.execute("SELECT to_regclass(%s)", (f'"{schema}".idx_payment_intents_idempotency_key',))
            assert cur.fetchone()[0] is None
            cur.execute(
                """
                SELECT conname FROM pg_constraint
                WHERE conrelid = to_regclass(%s)
                  AND conname IN ('uq_payment_intents_idempotency_key', 'chk_payment_intents_initiation_state')
                ORDER BY conname
                """,
                (f'"{schema}".payment_intents',),
            )
            assert [r[0] for r in cur.fetchall()] == [
                "chk_payment_intents_initiation_state",
                "uq_payment_intents_idempotency_key",
            ]

            # Outbox RLS ENABLE + FORCE + service_role policy + zero anon/authenticated privileges
            cur.execute(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE oid = to_regclass(%s)",
                (f'"{schema}".payment_outbox_events',),
            )
            assert cur.fetchone() == (True, True)
            cur.execute(
                """
                SELECT policyname, roles FROM pg_policies
                WHERE schemaname = %s AND tablename = 'payment_outbox_events'
                """,
                (schema,),
            )
            policies = cur.fetchall()
            assert any(p[0] == "service_role_all_payment_outbox_events" and "service_role" in p[1] for p in policies)

            for locked_role in ("anon", "authenticated"):
                cur.execute(
                    """
                    SELECT
                        has_table_privilege(%s, %s, 'SELECT'),
                        has_table_privilege(%s, %s, 'INSERT'),
                        has_table_privilege(%s, %s, 'UPDATE'),
                        has_table_privilege(%s, %s, 'DELETE')
                    """,
                    (
                        locked_role, f'"{schema}".payment_outbox_events',
                        locked_role, f'"{schema}".payment_outbox_events',
                        locked_role, f'"{schema}".payment_outbox_events',
                        locked_role, f'"{schema}".payment_outbox_events',
                    ),
                )
                assert cur.fetchone() == (False, False, False, False)

            cur.execute(
                """
                SELECT
                    has_table_privilege('service_role', %s, 'SELECT'),
                    has_table_privilege('service_role', %s, 'INSERT'),
                    has_table_privilege('service_role', %s, 'UPDATE'),
                    has_table_privilege('service_role', %s, 'DELETE')
                """,
                (
                    f'"{schema}".payment_outbox_events',
                    f'"{schema}".payment_outbox_events',
                    f'"{schema}".payment_outbox_events',
                    f'"{schema}".payment_outbox_events',
                ),
            )
            assert cur.fetchone() == (True, True, True, True)

            # The outbox table uses gen_random_uuid(), so there is no owned serial/identity sequence.
            cur.execute(
                "SELECT pg_get_serial_sequence(%s, 'id')",
                (f'"{schema}".payment_outbox_events',),
            )
            assert cur.fetchone()[0] is None

            # Exercise INSERT/SELECT as the privileged runtime role under FORCE RLS.
            cur.execute("SAVEPOINT service_role_outbox_access")
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_outbox_events
                        (event_id, aggregate_id, event_type, payload)
                    VALUES ('evt-service-role-check', 'order-service-role-check',
                            'PAYMENT_INTENT_TEST', '{{}}'::jsonb)
                    """
                ).format(sql.Identifier(schema))
            )
            cur.execute(
                sql.SQL(
                    "SELECT COUNT(*) FROM {}.payment_outbox_events WHERE event_id = 'evt-service-role-check'"
                ).format(sql.Identifier(schema))
            )
            assert cur.fetchone()[0] == 1
            cur.execute("ROLLBACK TO SAVEPOINT service_role_outbox_access")
            cur.execute("RELEASE SAVEPOINT service_role_outbox_access")

            # Sentinel orders untouched
            cur.execute("SELECT to_regclass(%s)::oid", (f'"{schema}".orders',))
            assert cur.fetchone()[0] == before_orders_oid
            cur.execute(
                sql.SQL("SELECT marker FROM {}.orders WHERE id = 'order-guard'").format(
                    sql.Identifier(schema)
                )
            )
            assert cur.fetchone()[0] == orders_marker

            # New intent defaults to INITIATING, then becomes ACTIVE and replays as ACTIVE
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_intents
                        (tenant_id, order_id, amount, total_amount, status, qr_string,
                         expires_at, idempotency_key, request_fingerprint)
                    VALUES ('t_new', 'ORD-NEW-1', 25000, 25000, 'PENDING',
                            '000201010212NEW', CURRENT_TIMESTAMP + interval '15 minutes',
                            'ik-new-1', 'fp-new-1')
                    RETURNING id, initiation_state
                    """
                ).format(sql.Identifier(schema))
            )
            new_id, new_init_state = cur.fetchone()
            assert new_init_state == "INITIATING"

            # Duplicate idempotency_key must raise UniqueViolation
            cur.execute("SAVEPOINT sp_dup")
            with pytest.raises(errors.UniqueViolation):
                cur.execute(
                    sql.SQL(
                        """
                        INSERT INTO {}.payment_intents
                            (tenant_id, order_id, amount, total_amount, idempotency_key, request_fingerprint)
                        VALUES ('t_new', 'ORD-NEW-DUP', 25000, 25000, 'ik-new-1', 'fp-dup')
                        """
                    ).format(sql.Identifier(schema))
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_dup")
            cur.execute("RELEASE SAVEPOINT sp_dup")

            cur.execute(
                sql.SQL("UPDATE {}.payment_intents SET initiation_state = 'ACTIVE' WHERE id = %s").format(
                    sql.Identifier(schema)
                ),
                (new_id,),
            )
            conn.commit()

        # Run Migration 037 a SECOND time (idempotency check).
        with conn.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
        conn.commit()
        with conn.cursor() as cur:
            cur.execute(scoped_sql)
        conn.commit()

        with conn.cursor() as cur:
            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(
                sql.SQL(
                    "SELECT initiation_state, COUNT(*) FROM {}.payment_intents GROUP BY 1 ORDER BY 1"
                ).format(sql.Identifier(schema))
            )
            assert dict(cur.fetchall()) == {"ACTIVE": 1, "EXPIRED": 1444, "PAID": 2}
            cur.execute(
                """
                SELECT COUNT(*) FROM pg_policies
                WHERE schemaname = %s
                  AND tablename = 'payment_outbox_events'
                  AND policyname = 'service_role_all_payment_outbox_events'
                """,
                (schema,),
            )
            assert cur.fetchone()[0] == 1
            for locked_role in ("anon", "authenticated"):
                cur.execute(
                    "SELECT has_table_privilege(%s, %s, 'SELECT'), has_table_privilege(%s, %s, 'INSERT')",
                    (locked_role, f'"{schema}".payment_outbox_events', locked_role, f'"{schema}".payment_outbox_events'),
                )
                assert cur.fetchone() == (False, False)
            cur.execute(
                sql.SQL("SELECT initiation_state, status, qr_string, expires_at FROM {}.payment_intents WHERE id = %s").format(
                    sql.Identifier(schema)
                ),
                (new_id,),
            )
            init_s, st, qr, exp = cur.fetchone()
            assert _resolve_reused_payment_intent_status(
                {"initiation_state": init_s, "status": st, "qr_string": qr, "expires_at": exp}
            ) == "ACTIVE"
            conn.commit()
    finally:
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
            conn.commit()
        finally:
            conn.close()



# Production public.orders has no `amount` or `sku_id` columns. This schema-aware
# fake cursor makes an unsupported qualified SQL reference fail like PostgreSQL
# (SQLSTATE 42703) while exercising the real CanonicalTenantResolver method.
_RESOLVER_SCHEMA_ORDER_ID = "ORD-CANONICAL-RESOLVER-SCHEMA-PARITY"
_RESOLVER_SCHEMA_TENANT_ID = "e12acd29-6c18-487b-ade7-5422878c1c36"
_RESOLVER_PRODUCTION_ORDERS_COLUMNS = frozenset(
    {"id", "tenant_id", "tenant_slug", "gross_amount", "product_id", "status"}
)
_RESOLVER_PRODUCTION_TENANTS_COLUMNS = frozenset({"id", "slug"})


class _ProductionOrdersSchemaCursor:
    def __init__(self):
        self.row = None
        self.executed_sql = None
        self.closed = False

    def execute(self, statement, params=None):
        self.executed_sql = statement
        assert params == (_RESOLVER_SCHEMA_ORDER_ID,)

        for alias, column in re.findall(
            r"\b([ot])\.([a-z_][a-z0-9_]*)\b",
            statement,
            flags=re.IGNORECASE,
        ):
            available = (
                _RESOLVER_PRODUCTION_ORDERS_COLUMNS
                if alias.lower() == "o"
                else _RESOLVER_PRODUCTION_TENANTS_COLUMNS
            )
            assert column.lower() in available, (
                f"SQL references missing Production column {alias}.{column}"
            )

        self.row = (
            _RESOLVER_SCHEMA_ORDER_ID,
            _RESOLVER_SCHEMA_TENANT_ID,
            "onlineboost",
            _RESOLVER_SCHEMA_TENANT_ID,
            "onlineboost",
            2000,
            "sku-smoke-test",
            "PENDING",
        )

    def fetchone(self):
        return self.row

    def close(self):
        self.closed = True


class _ProductionOrdersSchemaConnection:
    def __init__(self):
        self.cursor_instance = _ProductionOrdersSchemaCursor()
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def close(self):
        self.closed = True


def test_canonical_tenant_resolver_matches_production_orders_column_shape():
    connection = _ProductionOrdersSchemaConnection()
    resolver = CanonicalTenantResolver(lambda: connection)

    context = resolver.resolve_order_tenant_strict(
        order_id=_RESOLVER_SCHEMA_ORDER_ID
    )

    assert context.order_id == _RESOLVER_SCHEMA_ORDER_ID
    assert context.canonical_tenant_id == _RESOLVER_SCHEMA_TENANT_ID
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
