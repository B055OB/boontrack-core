"""Disposable PostgreSQL rehearsal for the revised payment HMAC replay nonce migration.

Only STAGE1_TEST_DISPOSABLE_PG_DSN is accepted; never falls back to shared or Production DBs.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import psycopg2
import pytest
from psycopg2 import sql

from app.core.security.payment_auth_guard import PostgresAuthoritativeReplayStore
from app.services.payment.base import PaymentAuthorizationError, ReplayStoreUnavailableError
from app.core.security.test_isolation_guard import _get_allowed_pg_cidrs

MIGRATION = Path(__file__).resolve().parents[1] / "migrations" / "032_create_payment_replay_nonces.sql"
DSN_ENV = "STAGE1_TEST_DISPOSABLE_PG_DSN"
DB_RE = re.compile(r"^bt_stage1_disposable_test_[a-z0-9_]+$")
KEY_ID = "migration032_ci_key"
ACTOR = "svc:migration032_ci"
TENANT_ID = "00000000-0000-4000-8000-000000000032"
ORDER_ID = "ORD-M032-DISPOSABLE-001"
BODY_HASH = hashlib.sha256(b"payment-hmac-replay-disposable-test").hexdigest()


def _verified_dsn() -> str:
    value = os.getenv(DSN_ENV, "").strip()
    if not value:
        raise RuntimeError(f"{DSN_ENV} is required; no DATABASE_URL fallback.")
    parsed = urlparse(value)
    if parsed.scheme not in ("postgres", "postgresql"):
        raise RuntimeError("Expected a PostgreSQL DSN.")
    host = (parsed.hostname or "").strip().lower()
    allowed = {"127.0.0.1", "localhost", "::1"}
    if os.getenv("TEST_IN_DOCKER_INTERNAL_NET", "").strip() == "1":
        allowed.add("test-postgres")
    if host not in allowed:
        raise RuntimeError(f"Refusing non-local PostgreSQL host {host!r}.")
    dbname = (parsed.path or "").lstrip("/")
    if not DB_RE.fullmatch(dbname):
        raise RuntimeError(f"Refusing non-disposable database {dbname!r}.")
    try:
        conn = psycopg2.connect(value)
    except psycopg2.OperationalError as exc:
        # The service container exposes test_boontrack as its admin bootstrap DB.
        # Create only the database whose name was validated against DB_RE above.
        if "does not exist" not in str(exc).lower():
            raise
        admin_dsn = value.rsplit("/", 1)[0] + "/test_boontrack"
        admin = psycopg2.connect(admin_dsn)
        admin.autocommit = True
        try:
            with admin.cursor() as cur:
                try:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(dbname)))
                except errors.DuplicateDatabase:
                    pass
        finally:
            admin.close()
        conn = psycopg2.connect(value)

    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_database(), COALESCE(inet_server_addr()::text,'local-socket')")
            actual, addr = cur.fetchone()
        if actual != dbname or not DB_RE.fullmatch(actual):
            raise RuntimeError("Disposable DB identity mismatch.")
        if addr != "local-socket":
            ip = ipaddress.ip_address(addr.split("/", 1)[0])
            if not (ip.is_loopback or any(ip in net for net in _get_allowed_pg_cidrs())):
                raise RuntimeError(f"Refusing non-local PostgreSQL server {addr!r}.")
    finally:
        conn.close()
    return value


class _TrackingCursor:
    def __init__(self, owner, cursor):
        self.owner, self.cursor = owner, cursor

    def execute(self, query, params=None):
        result = self.cursor.execute(query, params)
        if " ".join(str(query).split()).rstrip(";").upper() == "SET LOCAL ROLE SERVICE_ROLE":
            self.cursor.execute("SELECT current_user")
            self.owner.roles_seen.append(self.cursor.fetchone()[0])
        return result

    def fetchone(self):
        return self.cursor.fetchone()

    def fetchall(self):
        return self.cursor.fetchall()

    def close(self):
        self.cursor.close()

    def __enter__(self):
        self.cursor.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self.cursor.__exit__(exc_type, exc, tb)


class _TrackingConnection:
    def __init__(self, raw):
        self.raw = raw
        self.roles_seen = []
        self.autocommit_set_values = []

    @property
    def autocommit(self):
        return self.raw.autocommit

    @autocommit.setter
    def autocommit(self, value):
        self.autocommit_set_values.append(value)
        self.raw.autocommit = value

    def get_transaction_status(self):
        return self.raw.get_transaction_status()

    def cursor(self):
        return _TrackingCursor(self, self.raw.cursor())

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


class _AutocommitTrueConnection:
    def __init__(self):
        self.autocommit = True
        self.executed = []
        self.cursor_calls = 0
        self.closed = False

    def cursor(self):
        self.cursor_calls += 1
        self.executed.append("CURSOR")
        raise AssertionError("SQL must not execute on an autocommit connection.")

    def rollback(self):
        pass

    def close(self):
        self.closed = True


class _InactiveTransactionConnection:
    def __init__(self):
        self.autocommit = False
        self.executed = []
        self.closed = False

    def cursor(self):
        owner = self

        class Cursor:
            def execute(self, query, params=None):
                owner.executed.append(" ".join(str(query).split()).rstrip(";").upper())

            def close(self):
                pass

        return Cursor()

    def get_transaction_status(self):
        # Simulate a driver reporting IDLE even after the attempted BEGIN.
        return 0

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _sample_replay_claim(store):
    store.claim_nonce_or_fail_closed(
        key_id="unit-test-key",
        nonce="unit-test-nonce",
        actor_principal="svc:unit-test",
        canonical_tenant_id=TENANT_ID,
        order_id=ORDER_ID,
        http_method="POST",
        canonical_path="/api/v1/test/replay",
        request_timestamp=1762345200,
        body_sha256=BODY_HASH,
    )


def test_replay_store_rejects_autocommit_true_before_any_sql():
    conn = _AutocommitTrueConnection()
    store = PostgresAuthoritativeReplayStore(lambda: conn, redis_client=None)

    with pytest.raises(ReplayStoreUnavailableError):
        _sample_replay_claim(store)

    assert conn.executed == []
    assert conn.cursor_calls == 0
    assert conn.autocommit is True
    assert conn.closed is True


def test_replay_store_rejects_unconfirmed_transaction_before_set_local_role():
    conn = _InactiveTransactionConnection()
    store = PostgresAuthoritativeReplayStore(lambda: conn, redis_client=None)

    with pytest.raises(ReplayStoreUnavailableError):
        _sample_replay_claim(store)

    assert conn.executed == ["BEGIN"]
    assert "SET LOCAL ROLE SERVICE_ROLE" not in conn.executed
    assert conn.closed is True


def _connect_schema(dsn, schema, track=False):
    raw = psycopg2.connect(dsn)
    with raw.cursor() as cur:
        cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
    raw.commit()
    return _TrackingConnection(raw) if track else raw


def test_migration_032_supabase_acl_atomic_replay_retention_and_double_apply():
    if os.getenv("TEST_REQUIRE_DISPOSABLE_SERVICES") != "1":
        pytest.skip("Requires isolated disposable PostgreSQL CI service.")

    dsn = _verified_dsn()
    schema = "replay032_" + uuid.uuid4().hex[:12]
    migration = MIGRATION.read_text(encoding="utf-8")
    normalized = "\n".join(
        line for line in migration.splitlines() if not line.lstrip().startswith("--")
    ).upper()

    assert "BEGIN;" in normalized and "COMMIT;" in normalized
    assert "SET LOCAL LOCK_TIMEOUT = '5S'" in normalized
    assert "SET LOCAL STATEMENT_TIMEOUT = '60S'" in normalized
    assert "OWNER TO" not in normalized and "BT_MIGRATION_OWNER" not in normalized
    assert "LEAST(COALESCE(P_BATCH_LIMIT, 5000), 50000)" in normalized
    assert "INTERVAL '90 DAYS'" in normalized
    assert "FROM PUBLIC, ANON, AUTHENTICATED, SERVICE_ROLE" in normalized
    assert "PUBLIC.ORDERS" not in normalized and "PUBLIC.PAYMENT_INTENTS" not in normalized
    assert "DROP TABLE" not in normalized and "DROP COLUMN" not in normalized and "TRUNCATE" not in normalized

    admin = psycopg2.connect(dsn)
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute("SELECT session_user")
            login = cur.fetchone()[0]
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname='service_role' AND rolbypassrls")
            assert cur.fetchone() is not None
            cur.execute(sql.SQL("GRANT service_role TO {}").format(sql.Identifier(login)))

            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO service_role, anon, authenticated").format(sql.Identifier(schema)))

            # Reproduce broad Supabase-like default ACL grants on all object classes.
            for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
                cur.execute(
                    sql.SQL(
                        "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT ALL PRIVILEGES ON {} TO anon, authenticated, service_role"
                    ).format(sql.Identifier(schema), sql.SQL(kind))
                )

            cur.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("CREATE TABLE {}.orders (id TEXT PRIMARY KEY, marker TEXT NOT NULL)").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("INSERT INTO {}.orders VALUES ('keep-order','untouched')").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("CREATE TABLE {}.payment_intents (id TEXT PRIMARY KEY, marker TEXT NOT NULL)").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("INSERT INTO {}.payment_intents VALUES ('keep-intent','untouched')").format(sql.Identifier(schema)))
            cur.execute("SELECT to_regclass(%s)::oid", (f'"{schema}".orders',))
            orders_oid = cur.fetchone()[0]
            cur.execute("SELECT to_regclass(%s)::oid", (f'"{schema}".payment_intents',))
            intents_oid = cur.fetchone()[0]

            scoped = migration.replace("public.", f'"{schema}".').replace(
                "schemaname = 'public'", f"schemaname = '{schema}'"
            )
            cur.execute(scoped)

        admin.autocommit = False
        with admin.cursor() as cur:
            cur.execute(
                """
                SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=%s AND c.relname IN
                  ('payment_hmac_replay_nonces','payment_hmac_replay_cleanup_audit_log')
                ORDER BY c.relname
                """,
                (schema,),
            )
            assert cur.fetchall() == [
                ("payment_hmac_replay_cleanup_audit_log", True, True),
                ("payment_hmac_replay_nonces", True, True),
            ]

            for table in ("payment_hmac_replay_nonces", "payment_hmac_replay_cleanup_audit_log"):
                for role in ("anon", "authenticated"):
                    cur.execute(
                        """
                        SELECT has_table_privilege(%s,%s,'SELECT'),
                               has_table_privilege(%s,%s,'INSERT'),
                               has_table_privilege(%s,%s,'UPDATE'),
                               has_table_privilege(%s,%s,'DELETE')
                        """,
                        (role,f'"{schema}".{table}',role,f'"{schema}".{table}',
                         role,f'"{schema}".{table}',role,f'"{schema}".{table}'),
                    )
                    assert cur.fetchone() == (False,False,False,False)

            nonce_table = f'"{schema}".payment_hmac_replay_nonces'
            audit_table = f'"{schema}".payment_hmac_replay_cleanup_audit_log'
            cur.execute(
                """
                SELECT has_table_privilege('service_role',%s,'SELECT'),
                       has_table_privilege('service_role',%s,'INSERT'),
                       has_table_privilege('service_role',%s,'UPDATE'),
                       has_table_privilege('service_role',%s,'DELETE')
                """,
                (nonce_table,nonce_table,nonce_table,nonce_table),
            )
            assert cur.fetchone() == (True,True,False,False)
            cur.execute(
                """
                SELECT has_table_privilege('service_role',%s,'SELECT'),
                       has_table_privilege('service_role',%s,'INSERT'),
                       has_table_privilege('service_role',%s,'UPDATE'),
                       has_table_privilege('service_role',%s,'DELETE')
                """,
                (audit_table,audit_table,audit_table,audit_table),
            )
            assert cur.fetchone() == (True,False,False,False)

            nonce_seq = f'"{schema}".payment_hmac_replay_nonces_id_seq'
            audit_seq = f'"{schema}".payment_hmac_replay_cleanup_audit_log_audit_id_seq'
            for role in ("anon","authenticated"):
                for sequence in (nonce_seq,audit_seq):
                    cur.execute(
                        "SELECT has_sequence_privilege(%s,%s,'USAGE'),has_sequence_privilege(%s,%s,'SELECT'),has_sequence_privilege(%s,%s,'UPDATE')",
                        (role,sequence,role,sequence,role,sequence),
                    )
                    assert cur.fetchone() == (False,False,False)
            cur.execute(
                "SELECT has_sequence_privilege('service_role',%s,'USAGE'),has_sequence_privilege('service_role',%s,'SELECT'),has_sequence_privilege('service_role',%s,'UPDATE')",
                (nonce_seq,nonce_seq,nonce_seq),
            )
            assert cur.fetchone() == (True,True,False)
            cur.execute("SELECT has_sequence_privilege('service_role',%s,'USAGE')",(audit_seq,))
            assert cur.fetchone()[0] is False

            functions = [
                f'"{schema}".enforce_payment_replay_nonces_retention_guard()',
                f'"{schema}".enforce_payment_replay_cleanup_audit_immutable()',
                f'"{schema}".purge_expired_payment_replay_nonces(integer)',
            ]
            for role in ("anon","authenticated"):
                for function in functions:
                    cur.execute("SELECT has_function_privilege(%s,%s,'EXECUTE')",(role,function))
                    assert cur.fetchone()[0] is False
            for function in functions[:2]:
                cur.execute("SELECT has_function_privilege('service_role',%s,'EXECUTE')",(function,))
                assert cur.fetchone()[0] is False
            cur.execute("SELECT has_function_privilege('service_role',%s,'EXECUTE')",(functions[2],))
            assert cur.fetchone()[0] is True
            cur.execute("SELECT policyname,roles FROM pg_policies WHERE schemaname=%s ORDER BY policyname",(schema,))
            assert cur.fetchall() == [
                ("service_role_all_payment_hmac_replay_cleanup_audit_log",["service_role"]),
                ("service_role_all_payment_hmac_replay_nonces",["service_role"]),
            ]

        # Actual PostgresAuthoritativeReplayStore: SET LOCAL ROLE service_role + atomic INSERT.
        original_claim = PostgresAuthoritativeReplayStore.ATOMIC_CLAIM_SQL
        PostgresAuthoritativeReplayStore.ATOMIC_CLAIM_SQL = original_claim.replace("public.",f'"{schema}".')
        tracked = []
        def connection_factory():
            wrapped = _connect_schema(dsn,schema,track=True)
            tracked.append(wrapped)
            return wrapped
        store = PostgresAuthoritativeReplayStore(connection_factory,redis_client=None,ttl_seconds=600)
        claim = dict(
            key_id=KEY_ID,nonce="nonce-atomic-one",actor_principal=ACTOR,
            canonical_tenant_id=TENANT_ID,order_id=ORDER_ID,http_method="POST",
            canonical_path="/api/v1/test/replay",request_timestamp=1762345200,body_sha256=BODY_HASH
        )
        try:
            store.claim_nonce_or_fail_closed(**claim)
            assert tracked[-1].autocommit_set_values == [False]
            assert tracked[-1].roles_seen == ["service_role"]
            with pytest.raises(PaymentAuthorizationError) as duplicate:
                store.claim_nonce_or_fail_closed(**claim)
            assert duplicate.value.error_code == "DUPLICATE_NONCE_REPLAY"
            assert duplicate.value.http_status == 403
            assert tracked[-1].autocommit_set_values == [False]
            assert tracked[-1].roles_seen == ["service_role"]
        finally:
            PostgresAuthoritativeReplayStore.ATOMIC_CLAIM_SQL = original_claim

        for role in ("anon","authenticated"):
            with pytest.raises(psycopg2.Error) as denied_select:
                with admin.cursor() as cur:
                    cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                    cur.execute(sql.SQL("SELECT COUNT(*) FROM {}.payment_hmac_replay_nonces").format(sql.Identifier(schema)))
            assert denied_select.value.pgcode == "42501"
            admin.rollback()
            with pytest.raises(psycopg2.Error) as denied_insert:
                with admin.cursor() as cur:
                    cur.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                    cur.execute(
                        sql.SQL(
                            """
                            INSERT INTO {}.payment_hmac_replay_nonces
                              (key_id,nonce,actor_principal,canonical_tenant_id,order_id,http_method,canonical_path,request_timestamp,body_sha256,consumed_at,expires_at)
                            VALUES ('denied',%s,'denied',%s,%s,'POST','/denied',1762345200,%s,NOW(),NOW()+INTERVAL '600 seconds')
                            """
                        ).format(sql.Identifier(schema)),
                        (f"denied-{role}",TENANT_ID,ORDER_ID,BODY_HASH),
                    )
            assert denied_insert.value.pgcode == "42501"
            admin.rollback()

        # service_role cannot DELETE directly; only the audited purge function can.
        with admin.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_hmac_replay_nonces
                      (key_id,nonce,actor_principal,canonical_tenant_id,order_id,http_method,canonical_path,request_timestamp,body_sha256,consumed_at,expires_at)
                    VALUES (%s,%s,%s,%s,%s,'POST','/test',1762345200,%s,NOW(),NOW()+INTERVAL '600 seconds')
                    """
                ).format(sql.Identifier(schema)),
                (KEY_ID,"recent-nonce",ACTOR,TENANT_ID,ORDER_ID,BODY_HASH),
            )
        admin.commit()
        with pytest.raises(psycopg2.Error) as direct_delete:
            with admin.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(sql.SQL("DELETE FROM {}.payment_hmac_replay_nonces").format(sql.Identifier(schema)))
        assert direct_delete.value.pgcode == "42501"
        admin.rollback()

        # 50,001 eligible rows prove batch clamping: first purge 50,000, second purges one.
        old_consumed = datetime.now(timezone.utc) - timedelta(days=100)
        old_expires = old_consumed + timedelta(seconds=600)
        with admin.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role")
            cur.execute(
                sql.SQL(
                    """
                    INSERT INTO {}.payment_hmac_replay_nonces
                      (key_id,nonce,actor_principal,canonical_tenant_id,order_id,http_method,canonical_path,request_timestamp,body_sha256,consumed_at,expires_at)
                    SELECT %s,'old-'||g,%s,%s,%s,'POST','/test',1762345200,%s,%s,%s
                    FROM generate_series(1,50001) AS g
                    """
                ).format(sql.Identifier(schema)),
                (KEY_ID,ACTOR,TENANT_ID,ORDER_ID,BODY_HASH,old_consumed,old_expires),
            )
        admin.commit()
        for expected in (50000,1):
            with admin.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role")
                cur.execute(sql.SQL("SELECT {}.purge_expired_payment_replay_nonces(50001)").format(sql.Identifier(schema)))
                assert cur.fetchone()[0] == expected
            admin.commit()
        with admin.cursor() as cur:
            cur.execute(sql.SQL("SELECT executed_by_role,deleted_row_count FROM {}.payment_hmac_replay_cleanup_audit_log ORDER BY audit_id").format(sql.Identifier(schema)))
            assert cur.fetchall() == [("service_role",50000),("service_role",1)]
            cur.execute(sql.SQL("SELECT COUNT(*) FROM {}.payment_hmac_replay_nonces WHERE nonce='recent-nonce'").format(sql.Identifier(schema)))
            assert cur.fetchone()[0] == 1

        with pytest.raises(psycopg2.Error) as audit_update:
            with admin.cursor() as cur:
                cur.execute(sql.SQL("UPDATE {}.payment_hmac_replay_cleanup_audit_log SET deleted_row_count=99").format(sql.Identifier(schema)))
        assert audit_update.value.pgcode == "42501"
        admin.rollback()

        # Double-apply is idempotent; exactly one policy and trigger remain per table.
        admin.autocommit = True
        with admin.cursor() as cur:
            cur.execute(scoped)
        admin.autocommit = False
        with admin.cursor() as cur:
            for table in ("payment_hmac_replay_nonces","payment_hmac_replay_cleanup_audit_log"):
                cur.execute("SELECT COUNT(*) FROM pg_policies WHERE schemaname=%s AND tablename=%s",(schema,table))
                assert cur.fetchone()[0] == 1
                cur.execute(
                    """
                    SELECT COUNT(*) FROM pg_trigger t
                    JOIN pg_class c ON c.oid=t.tgrelid
                    JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname=%s AND c.relname=%s AND NOT t.tgisinternal
                    """,
                    (schema,table),
                )
                assert cur.fetchone()[0] == 1
            cur.execute(sql.SQL("SELECT COUNT(*) FROM {}.payment_hmac_replay_nonces WHERE nonce='nonce-atomic-one'").format(sql.Identifier(schema)))
            assert cur.fetchone()[0] == 1
            cur.execute(sql.SQL("SELECT COUNT(*) FROM {}.payment_hmac_replay_cleanup_audit_log").format(sql.Identifier(schema)))
            assert cur.fetchone()[0] == 2
            cur.execute(sql.SQL("SELECT to_regclass(%s)::oid,COUNT(*),MIN(marker) FROM {}.orders").format(sql.Identifier(schema)),(f'"{schema}".orders',))
            assert cur.fetchone() == (orders_oid,1,"untouched")
            cur.execute(sql.SQL("SELECT to_regclass(%s)::oid,COUNT(*),MIN(marker) FROM {}.payment_intents").format(sql.Identifier(schema)),(f'"{schema}".payment_intents',))
            assert cur.fetchone() == (intents_oid,1,"untouched")
    finally:
        try:
            admin.rollback()
            admin.autocommit = True
            with admin.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        finally:
            admin.close()
