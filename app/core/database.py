import os
import json
import asyncio
from datetime import datetime, timedelta
import logging
from collections.abc import Mapping, Sequence
from typing import Optional, Dict, Any, List, Tuple, Union
from urllib.parse import unquote, urlparse
from contextlib import contextmanager
import psycopg2
from psycopg2.extras import RealDictCursor, RealDictRow
from app.core.config import settings
from app.core.security.test_isolation_guard import assert_disposable_postgres_target
from sqlalchemy.ext.declarative import declarative_base

logger = logging.getLogger("APP_DATABASE")
Base = declarative_base()


class NormalizedRow(dict):
    """
    Normalized database row supporting both dictionary key access (`row['col']`, `row.get('col')`)
    and positional integer index access (`row[0]`, `row[1]`).
    Gracefully normalizes `dict`, `psycopg2.extras.RealDictRow`, and `tuple` / `list`.
    """

    def __init__(self, mapping: Dict[str, Any], positional: Tuple[Any, ...] = ()):
        super().__init__(mapping)
        self._positional: Tuple[Any, ...] = tuple(positional)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            if 0 <= key < len(self._positional):
                return self._positional[key]
            if -len(self._positional) <= key < 0:
                return self._positional[len(self._positional) + key]
            vals = list(self.values())
            return vals[key]
        return super().__getitem__(key)


def normalize_db_row(
    row: Any,
    columns: Optional[Sequence[str]] = None,
) -> Optional[NormalizedRow]:
    """
    Normalize a database row (`dict`, `RealDictRow`, `tuple`, `list`, or mapping-like object)
    into a `NormalizedRow` (a `dict` subclass supporting both key and positional access).
    Returns `None` if `row` is `None` or empty when not a valid row.
    """
    if row is None:
        return None

    if isinstance(row, NormalizedRow):
        if columns:
            pos = tuple(row.get(c) for c in columns)
            return NormalizedRow(dict(row), pos)
        return row

    if isinstance(row, (RealDictRow, Mapping, dict)):
        as_dict = dict(row)
        if columns:
            pos = tuple(as_dict.get(col) for col in columns)
        else:
            pos = tuple(as_dict.values())
        return NormalizedRow(as_dict, pos)

    if isinstance(row, (tuple, list)):
        pos = tuple(row)
        as_dict: Dict[str, Any] = {}
        if columns:
            for idx, col in enumerate(columns):
                as_dict[col] = pos[idx] if idx < len(pos) else None
        else:
            for idx, val in enumerate(pos):
                as_dict[str(idx)] = val
        return NormalizedRow(as_dict, pos)

    if hasattr(row, "_mapping"):
        as_dict = dict(row._mapping)
        pos = tuple(as_dict.get(col) for col in columns) if columns else tuple(as_dict.values())
        return NormalizedRow(as_dict, pos)

    if hasattr(row, "keys") and callable(row.keys):
        as_dict = {k: row[k] for k in row.keys()}
        pos = tuple(as_dict.get(col) for col in columns) if columns else tuple(as_dict.values())
        return NormalizedRow(as_dict, pos)

    return None



def _extract_dsn_username(dsn: str) -> str:
    """Extracts the PostgreSQL username from a URL or libpq keyword DSN."""
    raw = str(dsn or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.username:
        return unquote(parsed.username).strip()
    for token in raw.split():
        if token.startswith("user="):
            return token.split("=", 1)[1].strip().strip("'\"")
    return ""


def _resolve_runtime_db_principal() -> str:
    """Resolves the configured runtime login principal from DATABASE_URL or POSTGRES_USER."""
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        dsn_user = _extract_dsn_username(database_url)
        if dsn_user:
            return dsn_user
    env_user = settings.POSTGRES_USER or os.getenv("POSTGRES_USER")
    if env_user and str(env_user).strip():
        return str(env_user).strip()
    role_hint = settings.BT_DB_RUNTIME_LOGIN_ROLE or os.getenv("BT_DB_RUNTIME_LOGIN_ROLE", "")
    return str(role_hint or "").strip()


def get_db_connection():
    """Returns a raw PostgreSQL database connection.
    Fails closed (raises RuntimeError) if required connection parameters are not configured.
    """
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        assert_disposable_postgres_target(dsn=database_url, allow_if_unconfigured=False)
        return psycopg2.connect(database_url)

    host = settings.POSTGRES_HOST or os.getenv("POSTGRES_HOST")
    port = settings.POSTGRES_PORT or os.getenv("POSTGRES_PORT", "5432")
    dbname = settings.POSTGRES_DB or os.getenv("POSTGRES_DB")
    user = settings.POSTGRES_USER or os.getenv("POSTGRES_USER")
    password = settings.POSTGRES_PASSWORD or os.getenv("POSTGRES_PASSWORD")

    missing = []
    if not host:
        missing.append("POSTGRES_HOST")
    if not dbname:
        missing.append("POSTGRES_DB")
    if not user:
        missing.append("POSTGRES_USER")
    if not password:
        missing.append("POSTGRES_PASSWORD")

    if missing:
        raise RuntimeError(
            f"[SECURITY FAIL-CLOSED] PostgreSQL connection credentials are not configured: {', '.join(missing)}. "
            "Neither DATABASE_URL nor discrete credentials were provided in the environment."
        )

    assert_disposable_postgres_target(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        allow_if_unconfigured=False,
    )

    return psycopg2.connect(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password
    )


def get_worker_elevated_db_connection():
    """Returns a PostgreSQL connection authenticated strictly as the dedicated worker principal.
    Fails closed (raises RuntimeError) if WORKER_DATABASE_URL / WORKER_POSTGRES_* is missing
    or shares the same database login principal as the runtime DATABASE_URL / POSTGRES_USER.
    """
    runtime_user = _resolve_runtime_db_principal()

    worker_database_url = os.getenv("WORKER_DATABASE_URL", "").strip()
    if worker_database_url:
        worker_user = _extract_dsn_username(worker_database_url) or str(
            settings.WORKER_POSTGRES_USER or os.getenv("WORKER_POSTGRES_USER") or ""
        ).strip()
        if not worker_user:
            raise RuntimeError(
                "[SECURITY FAIL-CLOSED] WORKER_DATABASE_URL_REQUIRED: "
                "WORKER_DATABASE_URL must declare an explicit worker login user."
            )
        if runtime_user and worker_user.lower() == runtime_user.lower():
            raise RuntimeError(
                "[SECURITY FAIL-CLOSED] WORKER_AND_RUNTIME_DB_PRINCIPALS_MUST_DIFFER: "
                "WORKER_DATABASE_URL login principal must be distinct from runtime DATABASE_URL / POSTGRES_USER."
            )
        assert_disposable_postgres_target(dsn=worker_database_url, allow_if_unconfigured=False)
        return psycopg2.connect(worker_database_url)

    host = settings.WORKER_POSTGRES_HOST or os.getenv("WORKER_POSTGRES_HOST")
    port = settings.WORKER_POSTGRES_PORT or os.getenv("WORKER_POSTGRES_PORT") or "5432"
    dbname = settings.WORKER_POSTGRES_DB or os.getenv("WORKER_POSTGRES_DB")
    user = settings.WORKER_POSTGRES_USER or os.getenv("WORKER_POSTGRES_USER")
    password = settings.WORKER_POSTGRES_PASSWORD or os.getenv("WORKER_POSTGRES_PASSWORD")

    missing = []
    if not host:
        missing.append("WORKER_POSTGRES_HOST")
    if not dbname:
        missing.append("WORKER_POSTGRES_DB")
    if not user:
        missing.append("WORKER_POSTGRES_USER")
    if not password:
        missing.append("WORKER_POSTGRES_PASSWORD")

    if missing:
        raise RuntimeError(
            "[SECURITY FAIL-CLOSED] WORKER_DATABASE_URL_REQUIRED: "
            f"Dedicated worker database credentials are not configured: {', '.join(missing)}. "
            "Elevated worker operations cannot fall back to DATABASE_URL."
        )

    worker_user = str(user).strip()
    if runtime_user and worker_user.lower() == runtime_user.lower():
        raise RuntimeError(
            "[SECURITY FAIL-CLOSED] WORKER_AND_RUNTIME_DB_PRINCIPALS_MUST_DIFFER: "
            "WORKER_POSTGRES_USER must be distinct from runtime DATABASE_URL / POSTGRES_USER."
        )

    assert_disposable_postgres_target(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        allow_if_unconfigured=False,
    )

    return psycopg2.connect(
        host=host,
        port=port,
        dbname=dbname,
        user=user,
        password=password,
    )


def close_and_reset_connection(conn):
    """Safely resets session state and closes database connection to guarantee connection pool hygiene."""
    if conn and not conn.closed:
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("RESET ROLE; RESET ALL;")
            conn.commit()
        except Exception as e:
            logger.warning(f"[DB_CLEANUP] Connection reset warning: {e}")
        finally:
            if not conn.closed:
                conn.close()


def get_tenant_db_connection(tenant_id: str):
    """Establishes database connection under transaction-scoped 'bt_app_runtime' role
    (NOLOGIN, NOBYPASSRLS, NOSUPERUSER) and transaction-local 'app.current_tenant_id'.

    CTO Directive 09 / Security Issue #36 Mandate:
    Eliminates session-wide state. Uses SET LOCAL within active transaction.
    """
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is mandatory to establish tenant database connection.")
    clean_tenant = str(tenant_id).strip()
    conn = get_db_connection()
    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_app_runtime;")
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (clean_tenant,))
    except Exception:
        close_and_reset_connection(conn)
        raise
    return conn


@contextmanager
def tenant_transaction(arg1, arg2: Optional[str] = None):
    """Executes a database transaction strictly under transaction-local 'bt_app_runtime' role
    (NOLOGIN, NOBYPASSRLS, NOSUPERUSER) and tenant-isolated 'app.current_tenant_id'
    using transaction-local scoping (SET LOCAL).

    Supports:
      tenant_transaction(tenant_id: str, conn: Optional[connection] = None)
      tenant_transaction(conn: connection, tenant_id: str)

    Guarantees:
    1. Transaction-Local Scoping: `SET LOCAL ROLE bt_app_runtime;` and
       `SELECT set_config('app.current_tenant_id', %s, true);` are strictly bound to the active transaction.
    2. Zero Pool Contamination: In the `finally` block, if connection is still active, executes
       rollback and `RESET ROLE; RESET ALL;` so the connection returns to the pool clean.
    """
    if isinstance(arg1, str):
        tenant_id = arg1
        conn = arg2
    else:
        conn = arg1
        tenant_id = arg2

    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is mandatory for tenant_transaction.")
    clean_tenant = str(tenant_id).strip()

    owns_connection = False
    if conn is None:
        conn = get_worker_elevated_db_connection()
        owns_connection = True

    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_app_runtime;")
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (clean_tenant,))
        yield conn
        conn.commit()
    except Exception:
        if not getattr(conn, "closed", False):
            conn.rollback()
        raise
    finally:
        try:
            if not getattr(conn, "closed", False):
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("RESET ROLE; RESET ALL;")
                conn.commit()
        except Exception as e:
            logger.warning(f"[DB_CLEANUP] Connection reset warning: {e}")
        finally:
            if owns_connection and not getattr(conn, "closed", False):
                conn.close()


def get_worker_db_connection(worker_name: str, elevated: bool = False, conn: Optional[Any] = None):
    """Establishes an isolated database connection for background workers.
    Cross-tenant elevated worker paths are isolated explicitly under `service_role`.
    Non-elevated worker paths execute under `bt_app_runtime` (NOBYPASSRLS, NOSUPERUSER).
    """
    owns_conn = conn is None
    if conn is None:
        conn = get_worker_elevated_db_connection() if elevated else get_db_connection()
    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        with conn.cursor() as cur:
            if elevated:
                cur.execute("SET LOCAL ROLE service_role;")
            else:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
    except Exception:
        if owns_conn:
            close_worker_db_connection(conn, worker_name)
        else:
            if not getattr(conn, "closed", False):
                conn.rollback()
        raise
    return conn


def close_worker_db_connection(conn, worker_name: str = "worker"):
    """Guarantees full connection hygiene for background workers:
    Rolls back uncommitted state, executes RESET ROLE; RESET ALL;, and closes connection cleanly."""
    if conn and not getattr(conn, "closed", False):
        try:
            conn.rollback()
            with conn.cursor() as cur:
                cur.execute("RESET ROLE; RESET ALL;")
            conn.commit()
        except Exception as e:
            logger.warning(f"[WORKER_CLEANUP] Worker '{worker_name}' reset warning: {e}")
        finally:
            if not getattr(conn, "closed", False):
                conn.close()


@contextmanager
def worker_elevated_transaction(worker_name: str, conn: Optional[Any] = None):
    """Executes an elevated background worker database transaction under service_role.

    CTO Directive 10 (P1-E) Mandate:
    Guarantees strict connection hygiene:
    1. Scoped elevation: `SET LOCAL ROLE service_role;`
    2. Zero pool contamination: The try/finally block ALWAYS executes `RESET ROLE; RESET ALL;`
       and rolls back uncommitted changes before closing or returning connection to pool.
    """
    owns_connection = False
    if conn is None:
        conn = get_worker_elevated_db_connection()
        owns_connection = True

    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role;")
        yield conn
        conn.commit()
    except Exception:
        if not getattr(conn, "closed", False):
            conn.rollback()
        raise
    finally:
        try:
            if not getattr(conn, "closed", False):
                conn.rollback()
                with conn.cursor() as cur:
                    cur.execute("RESET ROLE; RESET ALL;")
                conn.commit()
        except Exception as e:
            logger.warning(f"[WORKER_CLEANUP] Worker '{worker_name}' connection reset warning: {e}")
        finally:
            if owns_connection and not getattr(conn, "closed", False):
                conn.close()


def get_elevated_db_connection_factory(worker_name: str):
    """Returns a zero-arg callable that opens a DB connection under `SET LOCAL ROLE service_role;`."""

    def _elevated_factory():
        return get_worker_db_connection(worker_name, elevated=True)

    _elevated_factory._is_elevated_worker_factory = True
    _elevated_factory._worker_name = worker_name
    return _elevated_factory


def open_elevated_db_connection(
    db_conn_factory: Optional[Any],
    worker_name: str,
) -> Tuple[Any, bool, bool]:
    """Opens a DB connection, automatically elevating raw `get_db_connection` (or None)
    via `get_worker_db_connection(worker_name, elevated=True)` (`SET LOCAL ROLE service_role;`).

    Returns `(conn, was_factory, is_elevated_managed)` so callers can close cleanly via
    `close_elevated_db_connection`. Preserves custom/mock test factories intact.
    """
    if (
        db_conn_factory is None
        or db_conn_factory is get_db_connection
        or db_conn_factory is get_worker_elevated_db_connection
    ):
        return get_worker_db_connection(worker_name, elevated=True), True, True
    if getattr(db_conn_factory, "_is_elevated_worker_factory", False):
        return db_conn_factory(), True, True
    was_factory = callable(db_conn_factory)
    conn = db_conn_factory() if was_factory else db_conn_factory
    if conn is not None and isinstance(conn, psycopg2.extensions.connection) and was_factory:
        try:
            get_worker_db_connection(worker_name, elevated=True, conn=conn)
            return conn, was_factory, True
        except Exception:
            if not getattr(conn, "closed", False):
                conn.close()
            raise
    return conn, was_factory, False


def close_elevated_db_connection(
    conn: Any,
    *,
    was_factory: bool,
    is_elevated_managed: bool,
    worker_name: str,
) -> None:
    """Closes a connection opened by `open_elevated_db_connection`, enforcing
    `RESET ROLE; RESET ALL;` when managed under `service_role` elevation.
    """
    if conn is None or getattr(conn, "_keep_open", False):
        return
    if is_elevated_managed:
        close_worker_db_connection(conn, worker_name)
    elif was_factory and hasattr(conn, "close"):
        conn.close()


@contextmanager
def managed_tenant_transaction(tenant_id: str, connection_factory: Optional[Any] = None):
    """Runs a database block under `tenant_transaction` (`bt_app_runtime` + tenant GUC)
    for default `get_db_connection` OR any injected `psycopg2` connection factory, while
    preserving in-memory/mock `connection_factory` objects in unit tests.
    """
    if not tenant_id or not str(tenant_id).strip():
        raise ValueError("tenant_id is mandatory for managed_tenant_transaction.")
    if connection_factory is None or connection_factory is get_db_connection:
        with tenant_transaction(tenant_id) as conn:
            yield conn
        return

    conn = connection_factory()
    if conn is None or getattr(conn, "closed", False):
        yield None
        return

    if isinstance(conn, psycopg2.extensions.connection):
        try:
            with tenant_transaction(conn, tenant_id) as tx_conn:
                yield tx_conn
        finally:
            if not getattr(conn, "closed", False):
                conn.close()
        return

    try:
        yield conn
        conn.commit()
    except Exception:
        if not getattr(conn, "closed", False):
            conn.rollback()
        raise
    finally:
        if not getattr(conn, "closed", False):
            conn.close()


@contextmanager
def managed_elevated_transaction(worker_name: str, connection_factory: Optional[Any] = None):
    """Runs an elevated cross-tenant block under `worker_elevated_transaction` (`service_role`)
    for default `get_db_connection` OR any injected `psycopg2` connection factory, while
    preserving in-memory/mock `connection_factory` objects in unit tests.
    """
    if (
        connection_factory is None
        or connection_factory is get_db_connection
        or connection_factory is get_worker_elevated_db_connection
    ):
        with worker_elevated_transaction(worker_name) as conn:
            yield conn
        return

    conn = connection_factory()
    if conn is None or getattr(conn, "closed", False):
        yield None
        return

    if isinstance(conn, psycopg2.extensions.connection):
        try:
            with worker_elevated_transaction(worker_name, conn) as tx_conn:
                yield tx_conn
        finally:
            if not getattr(conn, "closed", False):
                conn.close()
        return

    try:
        yield conn
        conn.commit()
    except Exception:
        if not getattr(conn, "closed", False):
            conn.rollback()
        raise
    finally:
        if not getattr(conn, "closed", False):
            conn.close()

def _init_db_sync():
    conn = get_db_connection()
    cur = conn.cursor()

    # 1. Tabel users
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY,
            username VARCHAR(255),
            first_name VARCHAR(255),
            last_name VARCHAR(255),
            language_code VARCHAR(10),
            first_source VARCHAR(100) DEFAULT 'direct',
            latest_source VARCHAR(100) DEFAULT 'direct',
            utm_medium VARCHAR(100) DEFAULT 'none',
            utm_campaign VARCHAR(100) DEFAULT 'none',
            utm_content VARCHAR(100) DEFAULT 'none',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 2. Tabel analytics
    cur.execute("""
        CREATE TABLE IF NOT EXISTS analytics (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            event VARCHAR(100),
            meta JSONB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 3. Tabel cv_documents
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cv_documents (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            version INT DEFAULT 1,
            position VARCHAR(255),
            data JSONB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 4. Tabel user_progress
    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_progress (
            user_id BIGINT PRIMARY KEY,
            last_step INT,
            data JSONB,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 5. Tabel product_orders
    cur.execute("""
        CREATE TABLE IF NOT EXISTS product_orders (
            id SERIAL PRIMARY KEY,
            order_id VARCHAR(50) UNIQUE,
            telegram_id BIGINT,
            product_name VARCHAR(100),
            base_price INT,
            unique_code INT,
            total_amount INT UNIQUE,
            status VARCHAR(20) DEFAULT 'PENDING',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP
        );
    """)

    # 6. Tabel donation_sessions
    cur.execute("""
        CREATE TABLE IF NOT EXISTS donation_sessions (
            id SERIAL PRIMARY KEY,
            donation_id VARCHAR(50) UNIQUE,
            telegram_id BIGINT,
            base_amount INT,
            unique_code INT,
            total_amount INT UNIQUE,
            status VARCHAR(20) DEFAULT 'PENDING',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            expires_at TIMESTAMP
        );
    """)

    # 7. Tabel click_logs (Analytics Tracking)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS click_logs (
            id SERIAL PRIMARY KEY,
            click_id VARCHAR(100) UNIQUE,
            source VARCHAR(50),
            utm_source VARCHAR(50),
            utm_medium VARCHAR(50),
            utm_campaign VARCHAR(100),
            utm_content VARCHAR(100),
            utm_term VARCHAR(100),
            telegram_user_id BIGINT,
            event_name VARCHAR(50) DEFAULT 'page_view',
            ip_address VARCHAR(50),
            user_agent TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 8. Tabel cv_reviews
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cv_reviews (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            target_position VARCHAR(255) NOT NULL,
            cv_version INT DEFAULT 1,
            overall_score INT NOT NULL,
            quality_score INT NOT NULL,
            job_match_score INT NOT NULL,
            evidence_score INT NOT NULL,
            review_json JSONB NOT NULL,
            confidence_level VARCHAR(20) NOT NULL,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 9. Tabel ai_usage_logs
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ai_usage_logs (
            id SERIAL PRIMARY KEY,
            user_id BIGINT,
            provider VARCHAR(50) NOT NULL,
            feature VARCHAR(50) DEFAULT 'general',
            prompt_tokens INT DEFAULT 0,
            completion_tokens INT DEFAULT 0,
            total_tokens INT DEFAULT 0,
            status_code INT DEFAULT 200,
            is_error BOOLEAN DEFAULT FALSE,
            error_message TEXT,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 10. Tabel demo_user_sessions (Persistent WhatsApp Session Lock)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS demo_user_sessions (
            phone VARCHAR(50) PRIMARY KEY,
            tenant_slug VARCHAR(100) NOT NULL,
            state VARCHAR(50) DEFAULT 'ACTIVE',
            context_json JSONB DEFAULT '{}'::jsonb,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 11. Migration kolom tenants: timezone, currency, & metadata (CredentialProfileMapper)
    cur.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'tenants') THEN
                ALTER TABLE tenants ADD COLUMN IF NOT EXISTS timezone VARCHAR(64) NOT NULL DEFAULT 'Asia/Jakarta';
                ALTER TABLE tenants ADD COLUMN IF NOT EXISTS currency VARCHAR(16) NOT NULL DEFAULT 'IDR';
                ALTER TABLE tenants ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
            END IF;
            IF EXISTS (SELECT 1 FROM information_schema.tables WHERE table_name = 'orders') THEN
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS sku_id VARCHAR(255);
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS amount NUMERIC(14, 2);
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_status VARCHAR(32) DEFAULT 'PENDING';
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS order_status VARCHAR(32) DEFAULT 'PENDING';
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS fulfillment_status VARCHAR(64) NOT NULL DEFAULT 'UNFULFILLED';
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
                ALTER TABLE orders ADD COLUMN IF NOT EXISTS fulfillment_metadata JSONB NOT NULL DEFAULT '{}'::jsonb;
            END IF;
        END $$;
    """)

    # 12. Tabel marketing_attributions (CTWA & CAPI Attribution)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS marketing_attributions (
            id UUID PRIMARY KEY,
            tenant_id VARCHAR(64) NOT NULL,
            session_id VARCHAR(128) NOT NULL,
            conversation_id VARCHAR(128),
            channel VARCHAR(64) DEFAULT 'WHATSAPP_CTWA',
            source VARCHAR(64) DEFAULT 'META_ADS',
            ctwa_clid VARCHAR(255) NOT NULL,
            source_id VARCHAR(128),
            source_url TEXT,
            occurred_at TIMESTAMPTZ NOT NULL,
            received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_marketing_attr_tenant ON marketing_attributions(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_marketing_attr_session ON marketing_attributions(session_id);
        CREATE INDEX IF NOT EXISTS idx_marketing_attr_ctwa_clid ON marketing_attributions(ctwa_clid);
    """)

    # 13. Tabel tenant_meta_configs (Multi-tenant CAPI / Pixel Credentials)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS tenant_meta_configs (
            id UUID PRIMARY KEY,
            tenant_id VARCHAR(64) UNIQUE NOT NULL,
            pixel_id VARCHAR(64),
            dataset_id VARCHAR(64),
            access_token_ref TEXT,
            is_active BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_tenant_meta_configs_tenant ON tenant_meta_configs(tenant_id);
    """)

    # 14. Tabel event_ledger (Audit Ledger CAPI Deliveries)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS event_ledger (
            event_id UUID PRIMARY KEY,
            tenant_id VARCHAR(64) NOT NULL,
            event_name VARCHAR(64) NOT NULL,
            occurred_at TIMESTAMPTZ NOT NULL,
            payload_hash VARCHAR(64) NOT NULL,
            delivery_status VARCHAR(32) DEFAULT 'PENDING',
            retry_count INT DEFAULT 0,
            response_payload TEXT,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_event_ledger_tenant ON event_ledger(tenant_id);
    """)

    # 15. Schema & Tabel control_plane.tenant_prospects (Onboarding Pilot Intake)
    cur.execute("""
        CREATE SCHEMA IF NOT EXISTS control_plane;
        CREATE TABLE IF NOT EXISTS control_plane.tenant_prospects (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            brand_name VARCHAR(150) NOT NULL,
            industry VARCHAR(50) NOT NULL,
            pic_name VARCHAR(100) NOT NULL,
            whatsapp VARCHAR(50) NOT NULL,
            pain_points TEXT NOT NULL,
            desired_outcome TEXT NOT NULL,
            channels_config JSONB NOT NULL DEFAULT '{}'::jsonb,
            hardware_config JSONB NOT NULL DEFAULT '{}'::jsonb,
            feature_flags JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(50) NOT NULL DEFAULT 'PROSPECT_PILOT_REQUESTED',
            created_at TIMESTAMPTZ DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_tenant_prospects_whatsapp ON control_plane.tenant_prospects(whatsapp);
        CREATE INDEX IF NOT EXISTS idx_tenant_prospects_created_at ON control_plane.tenant_prospects(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_tenant_prospects_status ON control_plane.tenant_prospects(status);
    """)

    # 16. Tabel payment_events (Webhook Inbound Idempotency Guard — Expand/Migrate Contract)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS payment_events (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            provider VARCHAR(64) NOT NULL,
            event_id VARCHAR(128) UNIQUE NOT NULL,
            provider_event_id VARCHAR(128),
            reference_id VARCHAR(128),
            order_id VARCHAR(128),
            tenant_id VARCHAR(100) NOT NULL,
            event_type VARCHAR(64) NOT NULL,
            amount NUMERIC(14, 2),
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(64) NOT NULL DEFAULT 'PROCESSING',
            record_classification VARCHAR(64) NOT NULL DEFAULT 'STAGE3_SETTLEMENT',
            processed_at TIMESTAMPTZ,
            s2s_verification_status VARCHAR(64),
            s2s_claimed_at TIMESTAMPTZ,
            s2s_lease_expires_at TIMESTAMPTZ,
            s2s_claimed_by VARCHAR(128),
            s2s_attempt_count INT NOT NULL DEFAULT 0,
            s2s_last_error TEXT,
            s2s_verified_at TIMESTAMPTZ,
            s2s_status_code VARCHAR(32),
            s2s_reference VARCHAR(128),
            s2s_response_payload JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_payment_events_provider_event_id UNIQUE (provider, event_id),
            CONSTRAINT uq_payment_events_provider_provider_event_id UNIQUE (provider, provider_event_id)
        );
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS provider_event_id VARCHAR(128);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS reference_id VARCHAR(128);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS order_id VARCHAR(128);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS tenant_id VARCHAR(100);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS amount NUMERIC(14, 2);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS payload JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS raw_payload JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS status VARCHAR(64) NOT NULL DEFAULT 'PROCESSING';
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS record_classification VARCHAR(64) NOT NULL DEFAULT 'STAGE3_SETTLEMENT';
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS processed_at TIMESTAMPTZ;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_verification_status VARCHAR(64);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_claimed_at TIMESTAMPTZ;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_lease_expires_at TIMESTAMPTZ;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_claimed_by VARCHAR(128);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_attempt_count INT NOT NULL DEFAULT 0;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_last_error TEXT;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_verified_at TIMESTAMPTZ;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_status_code VARCHAR(32);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_reference VARCHAR(128);
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS s2s_response_payload JSONB;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP;
        ALTER TABLE payment_events ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP;
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'payment_events'
                  AND column_name = 'tenant_id'
                  AND (
                      data_type <> 'character varying'
                      OR character_maximum_length IS DISTINCT FROM 100
                  )
            ) THEN
                ALTER TABLE public.payment_events
                    ALTER COLUMN tenant_id TYPE VARCHAR(100) USING tenant_id::text;
            END IF;
        END $$;
    """)

    cur.execute("SELECT 1 FROM public.payment_events WHERE tenant_id IS NULL LIMIT 1;")
    if cur.fetchone() is not None:
        conn.rollback()
        cur.close()
        conn.close()
        raise RuntimeError("STARTUP_HALTED: Found NULL tenant_id in payment_events table")

    cur.execute("""
        ALTER TABLE public.payment_events
            ALTER COLUMN tenant_id SET NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_payment_events_event_id ON payment_events(event_id);
        CREATE INDEX IF NOT EXISTS idx_payment_events_ref_id ON payment_events(reference_id);
        CREATE INDEX IF NOT EXISTS idx_payment_events_order_id ON payment_events(order_id);
        CREATE INDEX IF NOT EXISTS idx_payment_events_tenant_id ON payment_events(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_payment_events_status ON payment_events(status);
    """)

    # 17. Tabel financial_ledger (Financial Transaction & Settlement Ledger)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS financial_ledger (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            order_id VARCHAR(128) NOT NULL,
            tenant_id VARCHAR(100) NOT NULL,
            provider VARCHAR(64) NOT NULL,
            event_id VARCHAR(128),
            gross_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
            fee_amount NUMERIC(14, 2),
            net_amount NUMERIC(14, 2),
            currency VARCHAR(16) NOT NULL DEFAULT 'IDR',
            transaction_type VARCHAR(64) NOT NULL DEFAULT 'PAYMENT_CREDIT',
            status VARCHAR(32) NOT NULL DEFAULT 'SETTLED',
            transaction_status VARCHAR(32) NOT NULL DEFAULT 'SETTLED',
            reconciliation_status VARCHAR(64) NOT NULL DEFAULT 'PENDING_RECONCILIATION',
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE financial_ledger ALTER COLUMN fee_amount DROP NOT NULL;
        ALTER TABLE financial_ledger ALTER COLUMN fee_amount DROP DEFAULT;
        ALTER TABLE financial_ledger ALTER COLUMN net_amount DROP NOT NULL;
        ALTER TABLE financial_ledger ALTER COLUMN net_amount DROP DEFAULT;
        ALTER TABLE financial_ledger ADD COLUMN IF NOT EXISTS transaction_status VARCHAR(32) NOT NULL DEFAULT 'SETTLED';
        ALTER TABLE financial_ledger ADD COLUMN IF NOT EXISTS reconciliation_status VARCHAR(64) NOT NULL DEFAULT 'PENDING_RECONCILIATION';
        ALTER TABLE financial_ledger DROP CONSTRAINT IF EXISTS chk_financial_ledger_reconciliation_integrity;
        ALTER TABLE financial_ledger ADD CONSTRAINT chk_financial_ledger_reconciliation_integrity CHECK (
            (reconciliation_status = 'PENDING_RECONCILIATION' AND fee_amount IS NULL AND net_amount IS NULL)
            OR (
                reconciliation_status = 'RECONCILED'
                AND fee_amount IS NOT NULL
                AND net_amount IS NOT NULL
                AND fee_amount >= 0
                AND net_amount = gross_amount - fee_amount
            )
            OR (
                reconciliation_status = 'HISTORICAL_UNVERIFIED_ZERO_FEE'
                AND fee_amount IS NOT NULL
                AND net_amount IS NOT NULL
                AND fee_amount = 0
                AND net_amount = gross_amount
            )
        ) NOT VALID;
        CREATE INDEX IF NOT EXISTS idx_financial_ledger_order ON financial_ledger(order_id);
        CREATE INDEX IF NOT EXISTS idx_financial_ledger_tenant ON financial_ledger(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_financial_ledger_event ON financial_ledger(event_id);
        CREATE INDEX IF NOT EXISTS idx_financial_ledger_reconciliation_status ON financial_ledger(reconciliation_status);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_financial_ledger_order_credit ON financial_ledger (order_id) WHERE (transaction_type = 'PAYMENT_CREDIT');

        CREATE TABLE IF NOT EXISTS commission_ledger (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            event_type VARCHAR(64) DEFAULT 'ORDER_COMMISSION',
            reference_id VARCHAR(128) UNIQUE,
            affiliate_id VARCHAR(128),
            order_id VARCHAR(128) UNIQUE,
            affiliate_code VARCHAR(64),
            manager_id VARCHAR(128),
            tenant_slug VARCHAR(100),
            gross_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
            commission_amount NUMERIC(14, 2) DEFAULT 0,
            payout_status VARCHAR(32) DEFAULT 'UNPAID',
            affiliate_commission_rate NUMERIC(8, 4) DEFAULT 0,
            affiliate_commission_amount NUMERIC(14, 2) DEFAULT 0,
            manager_override_rate NUMERIC(8, 4) DEFAULT 0,
            manager_override_amount NUMERIC(14, 2) DEFAULT 0,
            net_platform_revenue NUMERIC(14, 2) DEFAULT 0,
            status VARCHAR(32) DEFAULT 'PENDING_PAYOUT',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE UNIQUE INDEX IF NOT EXISTS uq_commission_ledger_reference ON commission_ledger (reference_id);
        CREATE UNIQUE INDEX IF NOT EXISTS uq_commission_ledger_order_id ON commission_ledger (order_id);

        CREATE TABLE IF NOT EXISTS affiliate_commissions (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id VARCHAR(100) NOT NULL,
            affiliate_id VARCHAR(128) NOT NULL,
            order_id VARCHAR(128) NOT NULL,
            order_amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
            amount NUMERIC(14, 2) NOT NULL DEFAULT 0,
            status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_affiliate_commissions_tenant_order UNIQUE (tenant_id, order_id)
        );
        CREATE UNIQUE INDEX IF NOT EXISTS idx_uq_affiliate_commissions_tenant_order ON affiliate_commissions (tenant_id, order_id);
    """)

    # 18. Tabel cs_agents & Update Skema conversations (BoonTrack Inbox Rotary Engine)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS cs_agents (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id VARCHAR(100) NOT NULL,
            name VARCHAR(255) NOT NULL,
            phone VARCHAR(50),
            email VARCHAR(255),
            role VARCHAR(20) NOT NULL DEFAULT 'agent' CHECK (role IN ('admin', 'agent')),
            presence VARCHAR(20) NOT NULL DEFAULT 'offline' CHECK (presence IN ('active', 'break', 'offline')),
            max_active_chats INT NOT NULL DEFAULT 10,
            created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cs_agents_tenant_presence ON cs_agents (tenant_id, presence);
        CREATE INDEX IF NOT EXISTS idx_cs_agents_tenant ON cs_agents (tenant_id);

        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'conversations' AND column_name = 'assigned_agent_id'
            ) THEN
                ALTER TABLE conversations ADD COLUMN assigned_agent_id UUID REFERENCES cs_agents(id) ON DELETE SET NULL;
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'conversations' AND column_name = 'status'
            ) THEN
                ALTER TABLE conversations ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'unassigned';
                ALTER TABLE conversations ADD CONSTRAINT chk_conversations_status CHECK (status IN ('unassigned', 'assigned', 'resolved'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'conversations' AND column_name = 'bot_mode'
            ) THEN
                ALTER TABLE conversations ADD COLUMN bot_mode VARCHAR(20) NOT NULL DEFAULT 'AI_ACTIVE';
                ALTER TABLE conversations ADD CONSTRAINT chk_conversations_bot_mode CHECK (bot_mode IN ('AI_ACTIVE', 'HUMAN_ACTIVE'));
            END IF;

            IF NOT EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'conversations' AND column_name = 'bot_paused'
            ) THEN
                ALTER TABLE conversations ADD COLUMN bot_paused BOOLEAN NOT NULL DEFAULT FALSE;
            END IF;
        END $$;

        CREATE INDEX IF NOT EXISTS idx_conversations_tenant_status ON conversations (tenant_id, status);
        CREATE INDEX IF NOT EXISTS idx_conversations_assigned_agent ON conversations (assigned_agent_id, status);

        -- Tabel outbound_messages (§4.2, §8.4, §9.8)
        CREATE TABLE IF NOT EXISTS outbound_messages (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id VARCHAR(100) NOT NULL,
            conversation_id VARCHAR(100),
            runtime_instance_id VARCHAR(100),
            wa_message_id VARCHAR(255) NOT NULL,
            recipient_jid VARCHAR(255) NOT NULL,
            message_type VARCHAR(50) DEFAULT 'text',
            content_hash VARCHAR(64),
            source VARCHAR(50) DEFAULT 'bot',
            created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_outbound_messages_wa_id ON outbound_messages(wa_message_id);
        CREATE INDEX IF NOT EXISTS idx_outbound_messages_tenant ON outbound_messages(tenant_id);

        -- Tabel inbound_webhook_events (Durable Idempotency & Webhook Ingestion)
        CREATE TABLE IF NOT EXISTS inbound_webhook_events (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            channel_provider VARCHAR(50) NOT NULL DEFAULT 'whatsapp_meta',
            provider_message_id VARCHAR(255) NOT NULL,
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(50) NOT NULL DEFAULT 'RECEIVED',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_inbound_webhook_channel_provider_msg_id UNIQUE (channel_provider, provider_message_id)
        );
        CREATE INDEX IF NOT EXISTS idx_inbound_webhook_provider_msg_id ON inbound_webhook_events(provider_message_id);
        CREATE INDEX IF NOT EXISTS idx_inbound_webhook_created_at ON inbound_webhook_events(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_inbound_webhook_status ON inbound_webhook_events(status);

        -- Tabel tenant_waba_configs (Tenant WhatsApp Integration)
        CREATE TABLE IF NOT EXISTS tenant_waba_configs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            tenant_id VARCHAR(100) NOT NULL,
            waba_phone_number_id VARCHAR(100) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            display_phone_number VARCHAR(50),
            waba_account_id VARCHAR(100),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_tenant_waba_phone_number_id ON tenant_waba_configs(waba_phone_number_id);
        CREATE INDEX IF NOT EXISTS idx_tenant_waba_tenant_id ON tenant_waba_configs(tenant_id);
        CREATE INDEX IF NOT EXISTS idx_tenant_waba_is_active ON tenant_waba_configs(is_active);

        -- Tabel checkout_sessions (Migration 035: Durable Checkout Sessions & Unique-Code Lock)
        DO $$
        BEGIN
            IF to_regclass('public.orders') IS NOT NULL THEN
                CREATE TABLE IF NOT EXISTS public.checkout_sessions (
                    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                    order_id VARCHAR(128) NOT NULL UNIQUE REFERENCES public.orders(id) ON DELETE CASCADE,
                    tenant_id VARCHAR(100) NOT NULL,
                    canonical_tenant_id VARCHAR(100) NOT NULL,
                    tenant_slug VARCHAR(128) NOT NULL,
                    sku_id VARCHAR(255) NOT NULL,
                    base_amount BIGINT NOT NULL,
                    unique_code INT NOT NULL DEFAULT 0,
                    total_amount BIGINT NOT NULL,
                    qr_string TEXT NOT NULL,
                    session_state VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
                    jti VARCHAR(128) NOT NULL,
                    cs_key_id VARCHAR(64) NOT NULL,
                    iat_epoch BIGINT NOT NULL,
                    exp_epoch BIGINT NOT NULL,
                    revoked BOOLEAN NOT NULL DEFAULT FALSE,
                    revoked_at TIMESTAMPTZ,
                    revocation_reason VARCHAR(255),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    expires_at TIMESTAMPTZ NOT NULL,
                    settled_at TIMESTAMPTZ,
                    CONSTRAINT uq_checkout_sessions_jti UNIQUE (jti),
                    CONSTRAINT chk_checkout_sessions_non_blank CHECK (
                        BTRIM(order_id) <> ''
                        AND BTRIM(tenant_id) <> ''
                        AND BTRIM(canonical_tenant_id) <> ''
                        AND BTRIM(tenant_slug) <> ''
                        AND BTRIM(sku_id) <> ''
                        AND BTRIM(jti) <> ''
                        AND BTRIM(cs_key_id) <> ''
                    ),
                    CONSTRAINT chk_checkout_sessions_amounts CHECK (
                        base_amount >= 0
                        AND total_amount > 0
                        AND total_amount = base_amount + unique_code
                    ),
                    CONSTRAINT chk_checkout_sessions_unique_code CHECK (
                        unique_code = 0 OR (unique_code >= 100 AND unique_code <= 999)
                    ),
                    CONSTRAINT chk_checkout_sessions_state CHECK (
                        session_state IN ('ACTIVE', 'SETTLED', 'EXPIRED', 'REVOKED', 'CANCELLED')
                    ),
                    CONSTRAINT chk_checkout_sessions_epoch_bounds CHECK (
                        iat_epoch > 0 AND exp_epoch >= iat_epoch
                    )
                );

                CREATE UNIQUE INDEX IF NOT EXISTS uq_checkout_sessions_active_unique_amount
                ON public.checkout_sessions (tenant_id, base_amount, unique_code)
                WHERE (session_state = 'ACTIVE' AND revoked = FALSE AND unique_code > 0);

                CREATE INDEX IF NOT EXISTS idx_checkout_sessions_total_amount_active
                ON public.checkout_sessions (total_amount, created_at DESC)
                WHERE (session_state = 'ACTIVE' AND revoked = FALSE);

                CREATE INDEX IF NOT EXISTS idx_checkout_sessions_tenant_state_expires
                ON public.checkout_sessions (tenant_id, session_state, expires_at);
            END IF;
        END $$;
    """)

    conn.commit()
    cur.close()
    conn.close()

async def init_db():
    await asyncio.to_thread(_init_db_sync)

# --- Analytics & Tracking Helpers ---

def _track_event_sync(user_id, event, meta=None):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO analytics (user_id, event, meta) VALUES (%s, %s, %s)",
            (user_id, event, json.dumps(meta or {}))
        )
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Analytics DB Error: {e}")

async def track_event(user_id, event, meta=None):
    await asyncio.to_thread(_track_event_sync, user_id, event, meta)

def _save_user_sync(user: Any, meta: dict = None):
    try:
        conn = get_db_connection()
        cur = conn.cursor()

        meta = meta or {}
        first_src = meta.get("first_source", "direct")
        latest_src = meta.get("latest_source", "direct")
        medium = meta.get("utm_medium", "none")
        campaign = meta.get("utm_campaign", "none")
        content = meta.get("utm_content", "none")

        cur.execute("""
            INSERT INTO users (
                telegram_id, username, first_name, last_name, language_code,
                first_source, latest_source, utm_medium, utm_campaign, utm_content
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (telegram_id) DO UPDATE SET
                username = EXCLUDED.username,
                first_name = EXCLUDED.first_name,
                last_name = EXCLUDED.last_name,
                latest_source = EXCLUDED.latest_source,
                utm_medium = EXCLUDED.utm_medium,
                utm_campaign = EXCLUDED.utm_campaign,
                utm_content = EXCLUDED.utm_content;
        """, (
            user.id, user.username, user.first_name, user.last_name, user.language_code,
            first_src, latest_src, medium, campaign, content
        ))

        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Save User DB Error: {e}")

async def save_user(user: Any, meta: dict = None):
    await asyncio.to_thread(_save_user_sync, user, meta)

def _save_dropoff_sync(user_id, step, data):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO user_progress (user_id, last_step, data, updated_at)
            VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (user_id) DO UPDATE SET
                last_step = EXCLUDED.last_step,
                data = EXCLUDED.data,
                updated_at = CURRENT_TIMESTAMP;
        """, (user_id, step, json.dumps(data)))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Dropoff DB Error: {e}")

async def save_dropoff(user_id, step, data):
    await asyncio.to_thread(_save_dropoff_sync, user_id, step, data)

def _get_user_history_sync(user_id):
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)

        cur.execute("SELECT last_step, data FROM user_progress WHERE user_id = %s", (user_id,))
        progress = cur.fetchone()

        cur.execute("SELECT version, position, data, created_at FROM cv_documents WHERE user_id = %s ORDER BY id DESC LIMIT 1", (user_id,))
        last_cv = cur.fetchone()

        cur.close()
        conn.close()
        return progress, last_cv
    except Exception as e:
        print(f"Get User History Error: {e}")
        return None, None

async def get_user_history(user_id):
    return await asyncio.to_thread(_get_user_history_sync, user_id)

def _save_cv_version_sync(user_id, position, data):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM cv_documents WHERE user_id = %s", (user_id,))
        count = cur.fetchone()[0]
        version = count + 1

        cur.execute("""
            INSERT INTO cv_documents (user_id, version, position, data)
            VALUES (%s, %s, %s, %s)
        """, (user_id, version, position, json.dumps(data)))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"Save CV Version Error: {e}")

async def save_cv_version(user_id, position, data):
    await asyncio.to_thread(_save_cv_version_sync, user_id, position, data)

def _count_referrals_sync(referrer_id: str) -> int:
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("""
            SELECT COUNT(DISTINCT user_id) FROM analytics
            WHERE event = 'start' AND (meta->>'referrer_id') = %s
        """, (str(referrer_id),))
        count = cur.fetchone()[0]
        cur.close()
        conn.close()
        return count
    except Exception as e:
        print(f"Count Referrals Error: {e}")
        return 0

async def count_referrals(referrer_id: str) -> int:
    return await asyncio.to_thread(_count_referrals_sync, referrer_id)

# --- Order & Donation Helpers ---

def _check_user_paid_sync(user_id):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM donation_sessions WHERE telegram_id = %s AND status = 'VERIFIED' LIMIT 1;",
            (user_id,)
        )
        res = cur.fetchone()
        cur.close()
        conn.close()
        return bool(res)
    except Exception as e:
        print(f"Check User Paid Error: {e}", flush=True)
        return False

async def check_user_paid(user_id):
    return await asyncio.to_thread(_check_user_paid_sync, user_id)

def _create_order_sync(telegram_id, product_name, base_price, unique_code, total_amount):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        order_id = f"ORD-{int(datetime.now().timestamp())}"
        expires_at = datetime.now() + timedelta(minutes=15)
        cur.execute("""
            INSERT INTO product_orders (order_id, telegram_id, product_name, base_price, unique_code, total_amount, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (total_amount) DO UPDATE SET
                telegram_id = EXCLUDED.telegram_id,
                product_name = EXCLUDED.product_name,
                expires_at = EXCLUDED.expires_at,
                status = 'PENDING';
        """, (order_id, telegram_id, product_name, base_price, unique_code, total_amount, expires_at))
        conn.commit()
        cur.close()
        conn.close()
        return order_id
    except Exception as e:
        print(f"Create Order Error: {e}", flush=True)
        return None

async def create_order(telegram_id, product_name, base_price, unique_code, total_amount):
    return await asyncio.to_thread(_create_order_sync, telegram_id, product_name, base_price, unique_code, total_amount)

def _match_and_complete_order_sync(amount):
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT * FROM product_orders
            WHERE total_amount = %s AND expires_at > CURRENT_TIMESTAMP
            LIMIT 1;
        """, (amount,))
        order = cur.fetchone()
        if order and order.get("status") == "PENDING":
            cur.execute("UPDATE product_orders SET status = 'PAID' WHERE id = %s;", (order["id"],))
            conn.commit()
        cur.close()
        conn.close()
        return order
    except Exception as e:
        print(f"Match Order Error: {e}", flush=True)
        return None

async def match_and_complete_order(amount):
    return await asyncio.to_thread(_match_and_complete_order_sync, amount)

def _create_donation_session_sync(telegram_id, base_amount, unique_code, total_amount):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        donation_id = f"DON-{int(datetime.now().timestamp())}"
        expires_at = datetime.now() + timedelta(minutes=15)
        cur.execute("""
            INSERT INTO donation_sessions (donation_id, telegram_id, base_amount, unique_code, total_amount, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (total_amount) DO UPDATE SET
                telegram_id = EXCLUDED.telegram_id,
                base_amount = EXCLUDED.base_amount,
                expires_at = EXCLUDED.expires_at,
                status = 'PENDING';
        """, (donation_id, telegram_id, base_amount, unique_code, total_amount, expires_at))
        conn.commit()
        cur.close()
        conn.close()
        return donation_id
    except Exception as e:
        print(f"Create Donation Error: {e}", flush=True)
        return None

async def create_donation_session(telegram_id, base_amount, unique_code, total_amount):
    return await asyncio.to_thread(_create_donation_session_sync, telegram_id, base_amount, unique_code, total_amount)

def _match_and_complete_donation_sync(amount):
    try:
        conn = get_db_connection()
        cur = conn.cursor(cursor_factory=RealDictCursor)
        cur.execute("""
            SELECT * FROM donation_sessions
            WHERE total_amount = %s AND status = 'PENDING'
            ORDER BY created_at DESC
            LIMIT 1;
        """, (amount,))
        donation = cur.fetchone()
        if donation:
            cur.execute("UPDATE donation_sessions SET status = 'VERIFIED' WHERE id = %s;", (donation["id"],))
            conn.commit()
        cur.close()
        conn.close()
        return donation
    except Exception as e:
        print(f"Match Donation Error: {e}", flush=True)
        return None

async def match_and_complete_donation(amount):
    return await asyncio.to_thread(_match_and_complete_donation_sync, amount)
