"""Live PostgreSQL 15 Role & RLS Runtime Integration Suite for Issue #36 (Tahap A).

Verifies all 6 CCC mandatory invariants directly against a disposable PostgreSQL
engine after applying `000` bootstrap + `032` + `037` + `038`/`039` SaaS billing
DDL + `040` + `041`:
  1. Empty/unset GUC `app.current_tenant_id` rejected fail-closed for `bt_app_runtime`.
  2. Cross-tenant isolation (Tenant A vs Tenant B) on `financial_ledger` & `saas_billing_*`.
  3. Permitted tenant-scoped operations + `NOINHERIT` enforcement + append-only
     immutability (`financial_ledger`, `saas_billing_ledger_entries`) + replay denial
     for `bt_app_runtime`, plus `app.core.database` runtime helpers.
  4. `service_role` mandate enforcement (`worker_elevated_transaction` cross-tenant
     access, replay store `SELECT/INSERT`, and append-only `UPDATE/DELETE/TRUNCATE` denial).
  5. `bt_replay_cleanup` least-privilege (>90d purge + audit log only; denied on
     `financial_ledger` and `saas_billing_*`).
  6. No unauthorized role escalation (`anon`, `authenticated`, unprivileged login
     cannot `SET ROLE` to `bt_app_runtime`, `service_role`, or `bt_replay_cleanup`).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
from typing import Any, Generator
from urllib.parse import urlparse, urlunparse
import uuid

import psycopg2
import pytest

from app.core.database import (
    close_and_reset_connection,
    close_worker_db_connection,
    get_tenant_db_connection,
    get_worker_db_connection,
    tenant_transaction,
    worker_elevated_transaction,
)
from app.core.security.payment_auth_guard import PostgresAuthoritativeReplayStore
from app.core.security.test_isolation_guard import (
    assert_disposable_postgres_target,
    is_disposable_services_required,
    verify_connected_postgres_is_disposable,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP_000_PATH = REPO_ROOT / "migrations" / "reconciliation" / "000_disposable_pg17_base_catalog_bootstrap.sql"
MIGRATION_032_PATH = REPO_ROOT / "migrations" / "032_create_payment_replay_nonces.sql"
MIGRATION_033A_PATH = REPO_ROOT / "migrations" / "033a_stage3_payment_settlement_expand_phase.sql"
MIGRATION_033B_PATH = REPO_ROOT / "migrations" / "033b_stage3_payment_settlement_migrate_validate_phase.sql"
MIGRATION_033C_PATH = REPO_ROOT / "migrations" / "033c_stage3_payment_settlement_contract_phase.sql"
MIGRATION_037_PATH = REPO_ROOT / "migrations" / "037_core_payment_intent_idempotency_and_settlement_outbox.sql"
MIGRATION_040_PATH = REPO_ROOT / "migrations" / "040_issue36_security_rls_and_privilege_hardening.sql"
MIGRATION_041_PATH = REPO_ROOT / "migrations" / "041_issue36_bt_app_runtime_membership.sql"
MIGRATION_041_ROLLBACK_PATH = REPO_ROOT / "migrations" / "041_issue36_bt_app_runtime_membership_rollback.sql"

DISPOSABLE_DB_NAME = "bt_stage1_disposable_test_issue36_runtime"

TENANT_A_UUID = "11111111-1111-4111-8111-11111111111a"
TENANT_A_SLUG = "issue36-tenant-alpha"
TENANT_B_UUID = "22222222-2222-4222-8222-22222222222b"
TENANT_B_SLUG = "issue36-tenant-beta"

NOINHERIT_PROBE_USER = "bt_test_noinherit_probe"
NOINHERIT_PROBE_PASS = "NoInheritProbe!2026"
WORKER_PROBE_USER = "bt_test_worker_probe"
WORKER_PROBE_PASS = "WorkerProbe!2026"
UNPRIVILEGED_USER = "bt_test_unprivileged_probe"
UNPRIVILEGED_PASS = "UnprivProbe!2026"
ANON_PROBE_USER = "bt_test_anon_probe"
ANON_PROBE_PASS = "AnonProbe!2026"
AUTH_PROBE_USER = "bt_test_auth_probe"
AUTH_PROBE_PASS = "AuthProbe!2026"

# 038 + 039 compatible SaaS billing DDL applied before 040 + 041 in disposable PG
SAAS_BILLING_038_039_COMPAT_DDL = """
BEGIN;

CREATE OR REPLACE FUNCTION public.try_cast_uuid(p_val text)
RETURNS uuid
LANGUAGE plpgsql
IMMUTABLE
PARALLEL SAFE
AS $$
BEGIN
    IF p_val IS NULL OR p_val = '' THEN
        RETURN NULL;
    END IF;
    IF p_val ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
        RETURN p_val::uuid;
    END IF;
    RETURN NULL;
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION public.current_app_tenant_uuid()
RETURNS uuid
LANGUAGE plpgsql
STABLE
PARALLEL SAFE
AS $$
DECLARE
    v_val text;
BEGIN
    v_val := NULLIF(current_setting('app.current_tenant_id', true), '');
    IF v_val IS NULL THEN
        RETURN NULL;
    END IF;
    IF v_val ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' THEN
        RETURN v_val::uuid;
    END IF;
    RETURN (SELECT id FROM public.tenants WHERE slug = v_val LIMIT 1);
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$;

CREATE TABLE IF NOT EXISTS public.saas_billing_purchases (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    product VARCHAR(16) NOT NULL CHECK (product IN ('SHOP', 'STUDIO')),
    request_reference VARCHAR(128) NOT NULL,
    quote_id VARCHAR(128) NOT NULL,
    catalog_version VARCHAR(64) NOT NULL,
    request_fingerprint VARCHAR(128) NOT NULL,
    idempotency_key VARCHAR(255) NOT NULL UNIQUE,
    line_items JSONB NOT NULL,
    subtotal_idr BIGINT NOT NULL CHECK (subtotal_idr > 0),
    tax_policy_id VARCHAR(128) NOT NULL,
    tax_amount_idr BIGINT NOT NULL CHECK (tax_amount_idr >= 0),
    total_idr BIGINT NOT NULL CHECK (total_idr > 0),
    currency CHAR(3) NOT NULL DEFAULT 'IDR' CHECK (currency = 'IDR'),
    payment_status VARCHAR(40) NOT NULL DEFAULT 'INITIATING',
    payment_intent_id UUID UNIQUE REFERENCES public.payment_intents(id) ON DELETE RESTRICT,
    provider VARCHAR(32) NOT NULL DEFAULT 'XENDIT',
    provider_environment VARCHAR(16) NOT NULL DEFAULT 'sandbox',
    credential_profile_id VARCHAR(128) NOT NULL,
    provider_invoice_id VARCHAR(160),
    checkout_url TEXT,
    qr_string TEXT,
    commission_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    attribution_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_billing_purchase_tenant_product_reference
        UNIQUE (canonical_tenant_id, product, request_reference)
);

CREATE TABLE IF NOT EXISTS public.saas_billing_webhook_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    provider VARCHAR(32) NOT NULL CHECK (provider = 'XENDIT'),
    provider_event_id VARCHAR(180) NOT NULL,
    payload_sha256 CHAR(64) NOT NULL,
    purchase_id UUID REFERENCES public.saas_billing_purchases(id) ON DELETE RESTRICT,
    payment_intent_id UUID REFERENCES public.payment_intents(id) ON DELETE RESTRICT,
    verification_status VARCHAR(24) NOT NULL CHECK (verification_status IN ('VERIFIED', 'REJECTED')),
    processing_status VARCHAR(24) NOT NULL DEFAULT 'RECEIVED',
    rejection_code VARCHAR(80),
    l2_key_id VARCHAR(128),
    l2_signature_verified BOOLEAN NOT NULL DEFAULT FALSE,
    diagnostic_bundle JSONB,
    received_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_at TIMESTAMPTZ,
    CONSTRAINT uq_saas_billing_webhook_provider_event UNIQUE (provider, provider_event_id)
);

CREATE TABLE IF NOT EXISTS public.saas_billing_ledger_entries (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    purchase_id UUID NOT NULL REFERENCES public.saas_billing_purchases(id) ON DELETE RESTRICT,
    payment_intent_id UUID NOT NULL REFERENCES public.payment_intents(id) ON DELETE RESTRICT,
    product VARCHAR(16) NOT NULL CHECK (product IN ('SHOP', 'STUDIO')),
    sku VARCHAR(96) NOT NULL,
    entry_kind VARCHAR(24) NOT NULL CHECK (entry_kind IN ('CHARGE', 'REFUND', 'REVERSAL', 'ADJUSTMENT')),
    amount_idr BIGINT NOT NULL CHECK (amount_idr <> 0),
    currency CHAR(3) NOT NULL DEFAULT 'IDR' CHECK (currency = 'IDR'),
    provider VARCHAR(32) NOT NULL CHECK (provider = 'XENDIT'),
    provider_event_id VARCHAR(180) NOT NULL,
    catalog_version VARCHAR(64) NOT NULL,
    policy_reference VARCHAR(128),
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS public.saas_billing_entitlement_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id VARCHAR(128) NOT NULL UNIQUE,
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    product VARCHAR(16) NOT NULL CHECK (product IN ('SHOP', 'STUDIO')),
    purchase_id UUID NOT NULL REFERENCES public.saas_billing_purchases(id) ON DELETE RESTRICT,
    ledger_entry_id UUID NOT NULL REFERENCES public.saas_billing_ledger_entries(id) ON DELETE RESTRICT,
    sku VARCHAR(96) NOT NULL,
    entitlement_key VARCHAR(128) NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1 CHECK (quantity > 0),
    credit_units BIGINT NOT NULL DEFAULT 0 CHECK (credit_units >= 0),
    valid_from TIMESTAMPTZ,
    valid_until TIMESTAMPTZ,
    event_status VARCHAR(24) NOT NULL DEFAULT 'REQUESTED',
    failure_code VARCHAR(80),
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_entitlement_source_key UNIQUE (ledger_entry_id, entitlement_key)
);

CREATE TABLE IF NOT EXISTS public.saas_billing_quotes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quote_id VARCHAR(128) NOT NULL UNIQUE,
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    product VARCHAR(16) NOT NULL CHECK (product IN ('SHOP', 'STUDIO')),
    request_reference VARCHAR(128) NOT NULL,
    idempotency_key VARCHAR(255) NOT NULL,
    catalog_version VARCHAR(64) NOT NULL,
    request_fingerprint CHAR(64) NOT NULL,
    line_items JSONB NOT NULL,
    subtotal_idr BIGINT NOT NULL CHECK (subtotal_idr >= 0),
    tax_policy_id VARCHAR(128),
    tax_amount_idr BIGINT NOT NULL DEFAULT 0 CHECK (tax_amount_idr >= 0),
    total_idr BIGINT CHECK (total_idr >= 0),
    currency CHAR(3) NOT NULL DEFAULT 'IDR' CHECK (currency = 'IDR'),
    quote_status VARCHAR(48) NOT NULL,
    payment_intent_allowed BOOLEAN NOT NULL DEFAULT FALSE,
    affiliate_id VARCHAR(128),
    am_id VARCHAR(128),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_billing_quote_tenant_product_idem
        UNIQUE (canonical_tenant_id, product, idempotency_key)
);

CREATE TABLE IF NOT EXISTS public.saas_billing_commissions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    purchase_id UUID NOT NULL REFERENCES public.saas_billing_purchases(id) ON DELETE RESTRICT,
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    sku VARCHAR(96) NOT NULL,
    net_catalog_amount_idr BIGINT NOT NULL CHECK (net_catalog_amount_idr >= 0),
    commission_model VARCHAR(48) NOT NULL,
    affiliate_id VARCHAR(128),
    am_id VARCHAR(128),
    affiliate_rate_bps INTEGER NOT NULL DEFAULT 0,
    am_rate_bps INTEGER NOT NULL DEFAULT 0,
    affiliate_amount_idr BIGINT NOT NULL DEFAULT 0,
    am_amount_idr BIGINT NOT NULL DEFAULT 0,
    platform_net_idr BIGINT NOT NULL CHECK (platform_net_idr >= 0),
    hold_status VARCHAR(32) NOT NULL DEFAULT 'PENDING_HOLD'
        CHECK (hold_status IN ('PENDING_HOLD', 'RELEASED', 'CANCELLED', 'REVERSED')),
    holding_period_days INTEGER CHECK (holding_period_days IS NULL OR holding_period_days > 0),
    final_am_attribution_locked BOOLEAN NOT NULL DEFAULT FALSE,
    payout_eligible BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_billing_commission_purchase_sku UNIQUE (purchase_id, sku)
);

-- Legacy 038/039 authenticated policies (to verify 040 sweeps & replaces them cleanly)
DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'saas_billing_purchases',
        'saas_billing_webhook_events',
        'saas_billing_ledger_entries',
        'saas_billing_entitlement_events',
        'saas_billing_quotes',
        'saas_billing_commissions'
    ]
    LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
        EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', tbl);
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO authenticated;', tbl);
        EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'auth_tenant_' || tbl, tbl);
        IF tbl = 'saas_billing_webhook_events' THEN
            EXECUTE format(
                'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO authenticated USING (purchase_id IN (SELECT id FROM public.saas_billing_purchases WHERE canonical_tenant_id = public.current_app_tenant_uuid())) WITH CHECK (purchase_id IN (SELECT id FROM public.saas_billing_purchases WHERE canonical_tenant_id = public.current_app_tenant_uuid()));',
                'auth_tenant_' || tbl, tbl
            );
        ELSE
            EXECUTE format(
                'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO authenticated USING (canonical_tenant_id = public.current_app_tenant_uuid()) WITH CHECK (canonical_tenant_id = public.current_app_tenant_uuid());',
                'auth_tenant_' || tbl, tbl
            );
        END IF;
    END LOOP;
END
$$;

COMMIT;
"""


def _derive_disposable_dsn() -> str:
    """Derive a strictly disposable local DSN for `DISPOSABLE_DB_NAME`."""
    base_dsn = (
        os.getenv("STAGE1_TEST_DISPOSABLE_PG_DSN", "").strip()
        or os.getenv("DATABASE_URL", "").strip()
    )
    if not base_dsn:
        host = os.getenv("POSTGRES_HOST", "127.0.0.1").strip() or "127.0.0.1"
        port = os.getenv("POSTGRES_PORT", "5432").strip() or "5432"
        user = os.getenv("POSTGRES_USER", "test_user").strip() or "test_user"
        password = os.getenv("POSTGRES_PASSWORD", "test_password").strip() or "test_password"
        base_dsn = f"postgresql://{user}:{password}@{host}:{port}/{DISPOSABLE_DB_NAME}"

    parsed = urlparse(base_dsn)
    target_dsn = urlunparse(parsed._replace(path=f"/{DISPOSABLE_DB_NAME}"))
    assert_disposable_postgres_target(dsn=target_dsn, allow_if_unconfigured=False)
    return target_dsn


def _with_credentials(dsn: str, user: str, password: str) -> str:
    parsed = urlparse(dsn)
    host_part = parsed.hostname or "127.0.0.1"
    if parsed.port:
        host_part = f"{host_part}:{parsed.port}"
    return urlunparse(parsed._replace(netloc=f"{user}:{password}@{host_part}"))


# =============================================================================
# 1. Static Guards for Runtime Integration & Migration 041 Artifacts
# =============================================================================

def test_database_runtime_uses_bt_app_runtime_and_reserves_service_role():
    import ast

    db_src = (REPO_ROOT / "app" / "core" / "database.py").read_text(encoding="utf-8")
    tree = ast.parse(db_src)

    bt_app_execs: list[str] = []
    service_role_execs: list[str] = []
    auth_role_execs: list[str] = []
    reset_execs: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            for child in ast.walk(node):
                if (
                    isinstance(child, ast.Call)
                    and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "execute"
                    and child.args
                    and isinstance(child.args[0], ast.Constant)
                    and isinstance(child.args[0].value, str)
                ):
                    sql = child.args[0].value
                    if "SET LOCAL ROLE bt_app_runtime;" in sql:
                        bt_app_execs.append(node.name)
                    if "SET LOCAL ROLE service_role;" in sql:
                        service_role_execs.append(node.name)
                    if "SET LOCAL ROLE authenticated;" in sql:
                        auth_role_execs.append(node.name)
                    if "RESET ROLE; RESET ALL;" in sql:
                        reset_execs.append(node.name)

    assert not auth_role_execs, f"Forbidden SET LOCAL ROLE authenticated; in: {auth_role_execs}"
    assert set(bt_app_execs) == {
        "get_tenant_db_connection",
        "tenant_transaction",
        "get_worker_db_connection",
    }
    assert set(service_role_execs) == {
        "get_worker_db_connection",
        "worker_elevated_transaction",
    }
    assert {
        "close_and_reset_connection",
        "tenant_transaction",
        "close_worker_db_connection",
        "worker_elevated_transaction",
    }.issubset(set(reset_execs))


def test_migration_041_and_rollback_structure_and_guards():
    assert MIGRATION_041_PATH.exists(), "Migration 041 file must exist"
    assert MIGRATION_041_ROLLBACK_PATH.exists(), "Migration 041 rollback file must exist"

    fwd = MIGRATION_041_PATH.read_text(encoding="utf-8")
    rb = MIGRATION_041_ROLLBACK_PATH.read_text(encoding="utf-8")
    fwd_exec = "\n".join(line for line in fwd.splitlines() if not line.lstrip().startswith("--"))

    for sql in (fwd, rb):
        assert "REVIEW-ONLY ARTIFACT" in sql
        assert "BEGIN;" in sql
        assert "COMMIT;" in sql
        assert sql.count("$$") % 2 == 0

    assert "NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE" in fwd_exec
    assert "SECURITY_VIOLATION: bt_app_runtime must not have SUPERUSER or BYPASSRLS" in fwd_exec
    assert "ALTER ROLE bt_app_runtime NOLOGIN;" in fwd_exec
    assert "ALTER ROLE bt_app_runtime NOCREATEDB;" in fwd_exec
    assert "ALTER ROLE bt_app_runtime NOCREATEROLE;" in fwd_exec
    assert "ALTER ROLE bt_app_runtime NOLOGIN NOSUPERUSER" not in fwd_exec, (
        "Migration 041 must NOT issue ALTER ROLE ... NOSUPERUSER/NOBYPASSRLS (blocked for PG 16/17 non-superuser CREATEROLE)"
    )
    assert "insufficient_privilege" in fwd_exec
    assert "pg_auth_members" in fwd_exec
    assert "ALTER ROLE CURRENT_USER" not in fwd_exec, "Migration 041 must NEVER alter CURRENT_USER blindly"
    assert "GRANT bt_app_runtime TO CURRENT_USER" not in fwd_exec, (
        "Migration 041 must NEVER grant bt_app_runtime to CURRENT_USER blindly"
    )
    assert "app.bt_runtime_login_role" in fwd_exec
    assert "app.bt_worker_login_role" in fwd_exec
    assert "ALTER ROLE %I NOINHERIT;" in fwd_exec
    assert "GRANT bt_app_runtime TO %I;" in fwd_exec
    assert "GRANT service_role TO %I;" in fwd_exec
    assert "REVOKE service_role FROM %I;" in fwd_exec
    assert "REVOKE bt_app_runtime FROM %I;" in fwd_exec
    for forbidden in (
        "postgres",
        "supabase_admin",
        "supabase_auth_admin",
        "anon",
        "authenticated",
        "service_role",
        "bt_app_runtime",
        "bt_replay_cleanup",
        "bt_migration_owner",
    ):
        assert f"'{forbidden}'" in fwd_exec
        assert f"'{forbidden}'" in rb
    assert "rolcanlogin" in fwd_exec
    assert "rolsuper" in fwd_exec
    assert "REVOKE %I FROM %I;" in fwd_exec

    assert "EMERGENCY BREAK-GLASS ONLY" in rb
    assert "app.bt_runtime_login_role" in rb
    assert "app.bt_worker_login_role" in rb
    assert "REVOKE bt_app_runtime FROM %I;" in rb
    assert "REVOKE service_role FROM %I;" in rb
    rb_upper = rb.upper()
    assert "DROP TABLE" not in rb_upper
    assert "TRUNCATE " not in rb_upper
    assert "DELETE FROM" not in rb_upper


# =============================================================================
# 2. Disposable PostgreSQL 15 Fixture (000 + 032 + 037 + 038/039 + 040 + 041)
# =============================================================================

@pytest.fixture(scope="module")
def hardened_pg_env() -> Generator[dict[str, Any], None, None]:
    target_dsn = _derive_disposable_dsn()
    parsed = urlparse(target_dsn)
    admin_db = os.getenv("POSTGRES_DB", "test_boontrack").strip() or "test_boontrack"
    admin_dsn = urlunparse(parsed._replace(path=f"/{admin_db}"))

    try:
        admin_conn = psycopg2.connect(admin_dsn, connect_timeout=5)
    except Exception as exc:
        if is_disposable_services_required():
            pytest.fail(f"Disposable PostgreSQL is mandatory in CI/strict mode: {exc}")
        pytest.skip(f"Local disposable PostgreSQL unavailable: {exc}")
        return

    admin_conn.autocommit = True
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid();",
                (DISPOSABLE_DB_NAME,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{DISPOSABLE_DB_NAME}";')
            cur.execute(f'CREATE DATABASE "{DISPOSABLE_DB_NAME}";')
    finally:
        admin_conn.close()

    conn = psycopg2.connect(target_dsn, connect_timeout=5)
    verify_connected_postgres_is_disposable(conn)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            # Apply 000 bootstrap -> 032 -> 033a/b/c -> 037 -> 038/039 compat -> 040
            cur.execute(BOOTSTRAP_000_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_032_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_033A_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_033B_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_033C_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_037_PATH.read_text(encoding="utf-8"))
            cur.execute(SAAS_BILLING_038_039_COMPAT_DDL)
            cur.execute(MIGRATION_040_PATH.read_text(encoding="utf-8"))

            # Create genuine non-superuser probe roles BEFORE Migration 041 (start INHERIT to prove 041 enforces NOINHERIT)
            cur.execute(
                f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{NOINHERIT_PROBE_USER}') THEN
                        CREATE ROLE {NOINHERIT_PROBE_USER} LOGIN PASSWORD '{NOINHERIT_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    ELSE
                        ALTER ROLE {NOINHERIT_PROBE_USER} LOGIN PASSWORD '{NOINHERIT_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{WORKER_PROBE_USER}') THEN
                        CREATE ROLE {WORKER_PROBE_USER} LOGIN PASSWORD '{WORKER_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    ELSE
                        ALTER ROLE {WORKER_PROBE_USER} LOGIN PASSWORD '{WORKER_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    END IF;
                    -- Pre-contaminate cross-grants to prove Migration 041 actively revokes service_role
                    -- from runtime login and revokes bt_app_runtime from worker login.
                    GRANT service_role TO {NOINHERIT_PROBE_USER};
                    GRANT bt_app_runtime TO {WORKER_PROBE_USER};
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{UNPRIVILEGED_USER}') THEN
                        CREATE ROLE {UNPRIVILEGED_USER} LOGIN PASSWORD '{UNPRIVILEGED_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ANON_PROBE_USER}') THEN
                        CREATE ROLE {ANON_PROBE_USER} LOGIN PASSWORD '{ANON_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    ELSE
                        ALTER ROLE {ANON_PROBE_USER} LOGIN PASSWORD '{ANON_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUTH_PROBE_USER}') THEN
                        CREATE ROLE {AUTH_PROBE_USER} LOGIN PASSWORD '{AUTH_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    ELSE
                        ALTER ROLE {AUTH_PROBE_USER} LOGIN PASSWORD '{AUTH_PROBE_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    END IF;
                END
                $$;
                GRANT anon TO {ANON_PROBE_USER};
                GRANT authenticated TO {AUTH_PROBE_USER};
                """
            )

            # Migration 041 MUST fail closed when app.bt_runtime_login_role or app.bt_worker_login_role
            # is unset, missing, non-login, superuser, forbidden, or identical (runtime == worker)
            mig041_sql = MIGRATION_041_PATH.read_text(encoding="utf-8")
            neg_conn = psycopg2.connect(target_dsn, connect_timeout=5)
            neg_conn.autocommit = False
            try:
                with neg_conn.cursor() as neg_cur:
                    for invalid_role in (
                        "",
                        "nonexistent_bt_role_xyz",
                        "bt_app_runtime",
                        "bt_migration_owner",
                        "postgres",
                        "anon",
                        "authenticated",
                        "service_role",
                        "bt_replay_cleanup",
                    ):
                        neg_cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (invalid_role,))
                        neg_cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (WORKER_PROBE_USER,))
                        neg_conn.commit()
                        with pytest.raises(psycopg2.Error):
                            neg_cur.execute(mig041_sql)
                        neg_conn.rollback()

                        neg_cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (NOINHERIT_PROBE_USER,))
                        neg_cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (invalid_role,))
                        neg_conn.commit()
                        with pytest.raises(psycopg2.Error):
                            neg_cur.execute(mig041_sql)
                        neg_conn.rollback()

                    # Identical runtime & worker principals MUST fail closed
                    neg_cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (NOINHERIT_PROBE_USER,))
                    neg_cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (NOINHERIT_PROBE_USER,))
                    neg_conn.commit()
                    with pytest.raises(psycopg2.Error):
                        neg_cur.execute(mig041_sql)
                    neg_conn.rollback()
            finally:
                neg_conn.close()

            # Execute Migration 041 explicitly targeting NOINHERIT_PROBE_USER (runtime) & WORKER_PROBE_USER (worker)
            cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (NOINHERIT_PROBE_USER,))
            cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (WORKER_PROBE_USER,))
            cur.execute(mig041_sql)

            # Ensure bt_replay_cleanup & service_role can be assumed in admin test harness
            cur.execute("GRANT bt_replay_cleanup TO CURRENT_USER;")
            cur.execute("GRANT service_role TO CURRENT_USER;")
            cur.execute("GRANT SELECT ON TABLE public.tenants TO bt_app_runtime;")

            # Seed Tenant A and Tenant B baseline fixtures as migration owner / superuser
            cur.execute(
                """
                INSERT INTO public.tenants (id, name, slug, is_active)
                VALUES
                    (%s::uuid, 'Issue36 Alpha', %s, true),
                    (%s::uuid, 'Issue36 Beta', %s, true)
                ON CONFLICT (id) DO NOTHING;
                """,
                (TENANT_A_UUID, TENANT_A_SLUG, TENANT_B_UUID, TENANT_B_SLUG),
            )

            pi_a = str(uuid.uuid4())
            pi_b = str(uuid.uuid4())
            pur_a = str(uuid.uuid4())
            pur_b = str(uuid.uuid4())
            led_a = str(uuid.uuid4())
            led_b = str(uuid.uuid4())

            cur.execute(
                """
                INSERT INTO public.payment_intents (
                    id, tenant_id, order_id, amount, unique_code, total_amount, idempotency_key
                ) VALUES
                    (%s::uuid, %s, 'ORD-I36-A', 99000, 0, 99000, 'ik-pi-a'),
                    (%s::uuid, %s, 'ORD-I36-B', 99000, 0, 99000, 'ik-pi-b');
                """,
                (pi_a, TENANT_A_UUID, pi_b, TENANT_B_UUID),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_purchases (
                    id, canonical_tenant_id, product, request_reference, quote_id,
                    catalog_version, request_fingerprint, idempotency_key, line_items,
                    subtotal_idr, tax_policy_id, tax_amount_idr, total_idr,
                    payment_intent_id, credential_profile_id
                ) VALUES
                    (%s::uuid, %s::uuid, 'STUDIO', 'ref-a', 'q-a', 'v1', 'fp-a', 'ik-pur-a', '[]'::jsonb, 99000, 'TP-0', 0, 99000, %s::uuid, 'prof-1'),
                    (%s::uuid, %s::uuid, 'STUDIO', 'ref-b', 'q-b', 'v1', 'fp-b', 'ik-pur-b', '[]'::jsonb, 99000, 'TP-0', 0, 99000, %s::uuid, 'prof-1');
                """,
                (pur_a, TENANT_A_UUID, pi_a, pur_b, TENANT_B_UUID, pi_b),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_webhook_events (
                    provider, provider_event_id, payload_sha256, purchase_id, payment_intent_id, verification_status
                ) VALUES
                    ('XENDIT', 'evt-sb-a', %s, %s::uuid, %s::uuid, 'VERIFIED'),
                    ('XENDIT', 'evt-sb-b', %s, %s::uuid, %s::uuid, 'VERIFIED');
                """,
                ("a" * 64, pur_a, pi_a, "b" * 64, pur_b, pi_b),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_ledger_entries (
                    id, canonical_tenant_id, purchase_id, payment_intent_id, product, sku,
                    entry_kind, amount_idr, provider, provider_event_id, catalog_version
                ) VALUES
                    (%s::uuid, %s::uuid, %s::uuid, %s::uuid, 'STUDIO', 'STUDIO-99K', 'CHARGE', 99000, 'XENDIT', 'evt-sb-a', 'v1'),
                    (%s::uuid, %s::uuid, %s::uuid, %s::uuid, 'STUDIO', 'STUDIO-99K', 'CHARGE', 99000, 'XENDIT', 'evt-sb-b', 'v1');
                """,
                (led_a, TENANT_A_UUID, pur_a, pi_a, led_b, TENANT_B_UUID, pur_b, pi_b),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_entitlement_events (
                    event_id, canonical_tenant_id, product, purchase_id, ledger_entry_id, sku, entitlement_key
                ) VALUES
                    ('ent-a', %s::uuid, 'STUDIO', %s::uuid, %s::uuid, 'STUDIO-99K', 'STUDIO_ACCESS'),
                    ('ent-b', %s::uuid, 'STUDIO', %s::uuid, %s::uuid, 'STUDIO-99K', 'STUDIO_ACCESS');
                """,
                (TENANT_A_UUID, pur_a, led_a, TENANT_B_UUID, pur_b, led_b),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_quotes (
                    quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                    catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                    quote_status, expires_at
                ) VALUES
                    ('quote-a', %s::uuid, 'STUDIO', 'qref-a', 'qik-a', 'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'),
                    ('quote-b', %s::uuid, 'STUDIO', 'qref-b', 'qik-b', 'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour');
                """,
                (TENANT_A_UUID, "c" * 64, TENANT_B_UUID, "d" * 64),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_commissions (
                    purchase_id, canonical_tenant_id, sku, net_catalog_amount_idr,
                    commission_model, platform_net_idr
                ) VALUES
                    (%s::uuid, %s::uuid, 'STUDIO-99K', 99000, 'DIRECT', 99000),
                    (%s::uuid, %s::uuid, 'STUDIO-99K', 99000, 'DIRECT', 99000);
                """,
                (pur_a, TENANT_A_UUID, pur_b, TENANT_B_UUID),
            )
            cur.execute(
                """
                INSERT INTO public.financial_ledger (
                    order_id, tenant_id, provider, event_id, gross_amount,
                    fee_amount, net_amount, transaction_type, status, transaction_status, reconciliation_status
                ) VALUES
                    ('ORD-FL-A', %s, 'XENDIT', 'evt-fl-a', 249000, NULL, NULL, 'PAYMENT_CREDIT', 'SETTLED', 'SETTLED', 'PENDING_RECONCILIATION'),
                    ('ORD-FL-B', %s, 'XENDIT', 'evt-fl-b', 249000, NULL, NULL, 'PAYMENT_CREDIT', 'SETTLED', 'SETTLED', 'PENDING_RECONCILIATION');
                """,
                (TENANT_A_UUID, TENANT_B_UUID),
            )

        yield {
            "dsn": target_dsn,
            "noinherit_dsn": _with_credentials(target_dsn, NOINHERIT_PROBE_USER, NOINHERIT_PROBE_PASS),
            "worker_dsn": _with_credentials(target_dsn, WORKER_PROBE_USER, WORKER_PROBE_PASS),
            "unpriv_dsn": _with_credentials(target_dsn, UNPRIVILEGED_USER, UNPRIVILEGED_PASS),
            "anon_dsn": _with_credentials(target_dsn, ANON_PROBE_USER, ANON_PROBE_PASS),
            "auth_dsn": _with_credentials(target_dsn, AUTH_PROBE_USER, AUTH_PROBE_PASS),
            "pi_a": pi_a,
            "pi_b": pi_b,
            "pur_a": pur_a,
            "pur_b": pur_b,
            "led_a": led_a,
            "led_b": led_b,
        }
    finally:
        conn.close()
        cleanup_conn = psycopg2.connect(admin_dsn, connect_timeout=5)
        cleanup_conn.autocommit = True
        try:
            with cleanup_conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid();",
                    (DISPOSABLE_DB_NAME,),
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{DISPOSABLE_DB_NAME}";')
        finally:
            cleanup_conn.close()


# =============================================================================
# 3. Six CCC Live PostgreSQL Mandate Tests
# =============================================================================

def test_ccc_1_empty_guc_rejected_fail_closed(hardened_pg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Invariant 1: Query under SET LOCAL ROLE bt_app_runtime with unset or empty
    app.current_tenant_id returns 0 rows and rejects INSERT via RLS (42501).
    """
    for bad_tenant in ("", "   ", None):
        with pytest.raises(ValueError):
            get_tenant_db_connection(bad_tenant)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            with tenant_transaction(bad_tenant):  # type: ignore[arg-type]
                pass

    conn = psycopg2.connect(hardened_pg_env["noinherit_dsn"])
    try:
        tables = (
            "financial_ledger",
            "saas_billing_purchases",
            "saas_billing_webhook_events",
            "saas_billing_ledger_entries",
            "saas_billing_entitlement_events",
            "saas_billing_quotes",
            "saas_billing_commissions",
        )
        for guc_mode in ("unset", "empty"):
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
                if guc_mode == "empty":
                    cur.execute("SELECT set_config('app.current_tenant_id', '', true);")
                for tbl in tables:
                    cur.execute(f"SELECT COUNT(*) FROM public.{tbl};")
                    assert cur.fetchone()[0] == 0, f"Leak on {tbl} with GUC={guc_mode}"
            conn.rollback()

            # INSERT into financial_ledger with unset/empty GUC must fail RLS (42501)
            with pytest.raises(psycopg2.Error) as exc_fl:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE bt_app_runtime;")
                    if guc_mode == "empty":
                        cur.execute("SELECT set_config('app.current_tenant_id', '', true);")
                    cur.execute(
                        """
                        INSERT INTO public.financial_ledger (
                            order_id, tenant_id, provider, event_id, gross_amount,
                            fee_amount, net_amount, transaction_status, reconciliation_status
                        ) VALUES ('ORD-EMPTY-GUC', %s, 'XENDIT', 'evt-empty', 10000, NULL, NULL, 'SETTLED', 'PENDING_RECONCILIATION');
                        """,
                        (TENANT_A_UUID,),
                    )
            assert exc_fl.value.pgcode == "42501"
            conn.rollback()

            # INSERT into saas_billing_quotes with unset/empty GUC must fail RLS (42501)
            with pytest.raises(psycopg2.Error) as exc_sb:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE bt_app_runtime;")
                    if guc_mode == "empty":
                        cur.execute("SELECT set_config('app.current_tenant_id', '', true);")
                    cur.execute(
                        """
                        INSERT INTO public.saas_billing_quotes (
                            quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                            catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                            quote_status, expires_at
                        ) VALUES (
                            'q-empty', %s::uuid, 'STUDIO', 'ref-empty', 'ik-empty',
                            'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'
                        );
                        """,
                        (TENANT_A_UUID, "e" * 64),
                    )
            assert exc_sb.value.pgcode == "42501"
            conn.rollback()
    finally:
        conn.close()


def test_ccc_2_cross_tenant_isolation_alpha_vs_beta(hardened_pg_env: dict[str, Any]) -> None:
    """Invariant 2: bt_app_runtime scoped to Tenant A sees 0 rows of Tenant B and
    cannot INSERT, UPDATE, or DELETE Tenant B rows on financial_ledger & saas_billing_*.
    """
    conn = psycopg2.connect(hardened_pg_env["noinherit_dsn"])
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_app_runtime;")
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))

            # 0 rows visible for Tenant B across financial_ledger & saas_billing_*
            cur.execute("SELECT COUNT(*) FROM public.financial_ledger WHERE tenant_id = %s;", (TENANT_B_UUID,))
            assert cur.fetchone()[0] == 0

            for tbl in (
                "saas_billing_purchases",
                "saas_billing_ledger_entries",
                "saas_billing_entitlement_events",
                "saas_billing_quotes",
                "saas_billing_commissions",
            ):
                cur.execute(f"SELECT COUNT(*) FROM public.{tbl} WHERE canonical_tenant_id = %s::uuid;", (TENANT_B_UUID,))
                assert cur.fetchone()[0] == 0, f"Tenant B row leaked on {tbl}"

            cur.execute(
                "SELECT COUNT(*) FROM public.saas_billing_webhook_events WHERE purchase_id = %s::uuid;",
                (hardened_pg_env["pur_b"],),
            )
            assert cur.fetchone()[0] == 0

            # UPDATE & DELETE targeting Tenant B affect 0 rows on mutable saas_billing_* tables
            cur.execute(
                "UPDATE public.saas_billing_purchases SET payment_status = 'PAID' WHERE id = %s::uuid;",
                (hardened_pg_env["pur_b"],),
            )
            assert cur.rowcount == 0
            cur.execute(
                "DELETE FROM public.saas_billing_quotes WHERE canonical_tenant_id = %s::uuid;",
                (TENANT_B_UUID,),
            )
            assert cur.rowcount == 0
            cur.execute(
                "UPDATE public.saas_billing_commissions SET hold_status = 'RELEASED' WHERE canonical_tenant_id = %s::uuid;",
                (TENANT_B_UUID,),
            )
            assert cur.rowcount == 0
            cur.execute(
                "DELETE FROM public.saas_billing_webhook_events WHERE purchase_id = %s::uuid;",
                (hardened_pg_env["pur_b"],),
            )
            assert cur.rowcount == 0
        conn.rollback()

        # Cross-tenant INSERT into financial_ledger as Tenant A for Tenant B -> 42501
        with pytest.raises(psycopg2.Error) as exc_ins_fl:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
                cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))
                cur.execute(
                    """
                    INSERT INTO public.financial_ledger (
                        order_id, tenant_id, provider, event_id, gross_amount,
                        fee_amount, net_amount, transaction_status, reconciliation_status
                    ) VALUES ('ORD-FORGED-B', %s, 'XENDIT', 'evt-forged-b', 50000, NULL, NULL, 'SETTLED', 'PENDING_RECONCILIATION');
                    """,
                    (TENANT_B_UUID,),
                )
        assert exc_ins_fl.value.pgcode == "42501"
        conn.rollback()

        # Cross-tenant INSERT into saas_billing_quotes as Tenant A for Tenant B -> 42501
        with pytest.raises(psycopg2.Error) as exc_ins_sb:
            with conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
                cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))
                cur.execute(
                    """
                    INSERT INTO public.saas_billing_quotes (
                        quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                        catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                        quote_status, expires_at
                    ) VALUES (
                        'q-forged-b', %s::uuid, 'STUDIO', 'ref-forged-b', 'ik-forged-b',
                        'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'
                    );
                    """,
                    (TENANT_B_UUID, "f" * 64),
                )
        assert exc_ins_sb.value.pgcode == "42501"
        conn.rollback()
    finally:
        conn.close()


def test_ccc_3_permitted_tenant_ops_append_only_and_noinherit_runtime_integration(
    hardened_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Invariant 3: NOINHERIT blocks implicit privilege use; tenant_transaction,
    get_tenant_db_connection, and get_worker_db_connection(elevated=False) activate
    bt_app_runtime for Tenant A SELECT/INSERT, block append-only UPDATE/DELETE/TRUNCATE,
    block replay tables, and reset role/GUC cleanly on exit.
    """
    monkeypatch.setenv("DATABASE_URL", hardened_pg_env["noinherit_dsn"])

    # 3a. NOINHERIT proof: raw connection without SET LOCAL ROLE bt_app_runtime cannot read financial_ledger or saas_billing_*
    raw_conn = psycopg2.connect(hardened_pg_env["noinherit_dsn"])
    try:
        for tbl in ("financial_ledger", "saas_billing_purchases"):
            with pytest.raises(psycopg2.Error) as exc_noinh:
                with raw_conn.cursor() as cur:
                    cur.execute(f"SELECT COUNT(*) FROM public.{tbl};")
            assert exc_noinh.value.pgcode == "42501", f"Expected NOINHERIT denial on {tbl}"
            raw_conn.rollback()
    finally:
        raw_conn.close()

    # 3b. tenant_transaction activates bt_app_runtime + Tenant A GUC and allows permitted SELECT/INSERT
    with tenant_transaction(TENANT_A_UUID) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT current_user, current_setting('app.current_tenant_id', true);")
            cu, guc = cur.fetchone()
            assert cu == "bt_app_runtime"
            assert guc == TENANT_A_UUID

            cur.execute("SELECT COUNT(*) FROM public.financial_ledger;")
            assert cur.fetchone()[0] >= 1

            fl_order = f"ORD-TEN-A-{uuid.uuid4().hex[:8]}"
            cur.execute(
                """
                INSERT INTO public.financial_ledger (
                    order_id, tenant_id, provider, event_id, gross_amount,
                    fee_amount, net_amount, transaction_status, reconciliation_status
                ) VALUES (%s, %s, 'XENDIT', %s, 149000, NULL, NULL, 'SETTLED', 'PENDING_RECONCILIATION');
                """,
                (fl_order, TENANT_A_UUID, f"evt-{fl_order}"),
            )

            cur.execute(
                """
                INSERT INTO public.saas_billing_quotes (
                    quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                    catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                    quote_status, expires_at
                ) VALUES (
                    %s, %s::uuid, 'STUDIO', %s, %s,
                    'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'
                );
                """,
                (f"q-ok-{fl_order}", TENANT_A_UUID, f"ref-{fl_order}", f"ik-{fl_order}", "1" * 64),
            )
            cur.execute(
                "SELECT COUNT(*) FROM public.saas_billing_quotes WHERE quote_id = %s;",
                (f"q-ok-{fl_order}",),
            )
            assert cur.fetchone()[0] == 1

    # 3c. Pool hygiene proof on shared connection passed to tenant_transaction & get_tenant_db_connection & get_worker_db_connection
    shared_conn = psycopg2.connect(hardened_pg_env["noinherit_dsn"])
    try:
        with tenant_transaction(shared_conn, TENANT_A_UUID):
            with shared_conn.cursor() as cur:
                cur.execute("SELECT current_user;")
                assert cur.fetchone()[0] == "bt_app_runtime"

        with shared_conn.cursor() as cur:
            cur.execute("SELECT current_user, current_setting('app.current_tenant_id', true);")
            post_user, post_guc = cur.fetchone()
            assert post_user == NOINHERIT_PROBE_USER
            assert post_guc in (None, "")

        # Runtime login principal MUST be denied SET ROLE service_role (42501)
        with pytest.raises(psycopg2.Error) as exc_rt_svc:
            with shared_conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role;")
        assert exc_rt_svc.value.pgcode == "42501", "Runtime login must NOT escalate to service_role"
        shared_conn.rollback()

        # Append-only UPDATE/DELETE/TRUNCATE on financial_ledger & saas_billing_ledger_entries denied (42501)
        for stmt in (
            "UPDATE public.financial_ledger SET gross_amount = 1;",
            "DELETE FROM public.financial_ledger;",
            "TRUNCATE TABLE public.financial_ledger;",
            "UPDATE public.saas_billing_ledger_entries SET amount_idr = 1;",
            "DELETE FROM public.saas_billing_ledger_entries;",
            "TRUNCATE TABLE public.saas_billing_ledger_entries;",
            "SELECT COUNT(*) FROM public.payment_hmac_replay_nonces;",
            "SELECT COUNT(*) FROM public.payment_hmac_replay_cleanup_audit_log;",
        ):
            with pytest.raises(psycopg2.Error) as exc_deny:
                with shared_conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE bt_app_runtime;")
                    cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))
                    cur.execute(stmt)
            assert exc_deny.value.pgcode == "42501", f"Expected 42501 for `{stmt}`"
            shared_conn.rollback()
    finally:
        shared_conn.close()

    # Verify get_tenant_db_connection & get_worker_db_connection(elevated=False) activate bt_app_runtime
    t_conn = get_tenant_db_connection(TENANT_A_UUID)
    try:
        with t_conn.cursor() as cur:
            cur.execute("SELECT current_user, current_setting('app.current_tenant_id', true);")
            assert cur.fetchone() == ("bt_app_runtime", TENANT_A_UUID)
    finally:
        close_and_reset_connection(t_conn)

    w_conn = get_worker_db_connection("test_non_elevated_worker", elevated=False)
    try:
        with w_conn.cursor() as cur:
            cur.execute("SELECT current_user;")
            assert cur.fetchone()[0] == "bt_app_runtime"
    finally:
        close_worker_db_connection(w_conn, "test_non_elevated_worker")


def test_ccc_4_service_role_mandate_enforcement(hardened_pg_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Invariant 4: Dedicated WORKER_DATABASE_URL principal executes under service_role for
    cross-tenant billing/ledger/replay operations, CANNOT assume bt_app_runtime (42501),
    cannot query without SET LOCAL ROLE (NOINHERIT), and leaves UPDATE/DELETE/TRUNCATE
    on financial_ledger & saas_billing_ledger_entries denied.
    """
    monkeypatch.setenv("DATABASE_URL", hardened_pg_env["noinherit_dsn"])
    monkeypatch.setenv("WORKER_DATABASE_URL", hardened_pg_env["worker_dsn"])

    # Worker login principal MUST NOT implicitly inherit service_role and MUST be denied bt_app_runtime
    wk_probe = psycopg2.connect(hardened_pg_env["worker_dsn"])
    try:
        with pytest.raises(psycopg2.Error) as exc_wk_noinh:
            with wk_probe.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM public.financial_ledger;")
        assert exc_wk_noinh.value.pgcode == "42501", "Worker NOINHERIT must block un-elevated queries"
        wk_probe.rollback()

        with pytest.raises(psycopg2.Error) as exc_wk_rt:
            with wk_probe.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
        assert exc_wk_rt.value.pgcode == "42501", "Worker login must NOT assume bt_app_runtime"
        wk_probe.rollback()
    finally:
        wk_probe.close()

    with worker_elevated_transaction("ccc_service_role_check") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_user, current_user;")
            assert cur.fetchone() == (WORKER_PROBE_USER, "service_role")

            # Cross-tenant read across Tenant A and Tenant B
            cur.execute("SELECT COUNT(DISTINCT tenant_id) FROM public.financial_ledger;")
            assert cur.fetchone()[0] >= 2

            cur.execute("SELECT COUNT(DISTINCT canonical_tenant_id) FROM public.saas_billing_ledger_entries;")
            assert cur.fetchone()[0] >= 2

            # Cross-tenant insert on financial_ledger & saas_billing_ledger_entries
            cur.execute(
                """
                INSERT INTO public.financial_ledger (
                    order_id, tenant_id, provider, event_id, gross_amount,
                    fee_amount, net_amount, transaction_status, reconciliation_status
                ) VALUES ('ORD-SVC-B', %s, 'XENDIT', 'evt-svc-b', 33000, NULL, NULL, 'SETTLED', 'PENDING_RECONCILIATION');
                """,
                (TENANT_B_UUID,),
            )
            cur.execute(
                """
                INSERT INTO public.saas_billing_ledger_entries (
                    canonical_tenant_id, purchase_id, payment_intent_id, product, sku,
                    entry_kind, amount_idr, provider, provider_event_id, catalog_version
                ) VALUES (%s::uuid, %s::uuid, %s::uuid, 'STUDIO', 'STUDIO-99K', 'ADJUSTMENT', 1000, 'XENDIT', 'evt-svc-adj', 'v1');
                """,
                (TENANT_B_UUID, hardened_pg_env["pur_b"], hardened_pg_env["pi_b"]),
            )
            cur.execute("SELECT COUNT(*) FROM public.payment_hmac_replay_cleanup_audit_log;")
            assert cur.fetchone()[0] >= 0

    # Replay store works under elevated service_role via PostgresAuthoritativeReplayStore
    from app.core.database import get_db_connection

    replay_store = PostgresAuthoritativeReplayStore(get_db_connection)
    replay_store.claim_nonce_or_fail_closed(
        key_id="k-ccc4",
        nonce=f"n-{uuid.uuid4().hex}",
        actor_principal="svc:ccc4",
        canonical_tenant_id=TENANT_A_UUID,
        order_id="ORD-I36-A",
        http_method="POST",
        canonical_path="/api/v1/orders/ORD-I36-A/approve-and-deliver",
        request_timestamp=1762345200,
        body_sha256=hashlib.sha256(b"{}").hexdigest(),
    )

    # Append-only denial even for service_role on financial_ledger & saas_billing_ledger_entries
    conn_chk = psycopg2.connect(hardened_pg_env["dsn"])
    try:
        for stmt in (
            "UPDATE public.financial_ledger SET gross_amount = 0;",
            "DELETE FROM public.financial_ledger;",
            "TRUNCATE TABLE public.financial_ledger;",
            "UPDATE public.saas_billing_ledger_entries SET amount_idr = 1;",
            "DELETE FROM public.saas_billing_ledger_entries;",
            "TRUNCATE TABLE public.saas_billing_ledger_entries;",
        ):
            with pytest.raises(psycopg2.Error) as exc_svc_deny:
                with conn_chk.cursor() as cur:
                    cur.execute("SET LOCAL ROLE service_role;")
                    cur.execute(stmt)
            assert exc_svc_deny.value.pgcode == "42501", f"service_role must be denied `{stmt}`"
            conn_chk.rollback()
    finally:
        conn_chk.close()


def test_ccc_5_bt_replay_cleanup_least_privilege(hardened_pg_env: dict[str, Any]) -> None:
    """Invariant 5: bt_replay_cleanup can purge only >90d expired replay nonces and
    record audit log, and is denied access to financial_ledger and saas_billing_*.
    """
    conn = psycopg2.connect(hardened_pg_env["dsn"])
    try:
        now_utc = datetime.now(timezone.utc)
        old_consumed = now_utc - timedelta(days=95)
        old_expires = old_consumed + timedelta(seconds=600)
        fresh_expires = now_utc + timedelta(seconds=600)

        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role;")
            cur.execute(
                """
                INSERT INTO public.payment_hmac_replay_nonces (
                    key_id, nonce, actor_principal, canonical_tenant_id, order_id,
                    http_method, canonical_path, request_timestamp, body_sha256,
                    consumed_at, expires_at
                ) VALUES
                    ('k-ccc5', 'nonce-fresh', 'svc:ccc5', %s, 'ORD-1', 'POST', '/p', 1762345200, %s, %s, %s),
                    ('k-ccc5', 'nonce-old-95d', 'svc:ccc5', %s, 'ORD-2', 'POST', '/p', 1754000000, %s, %s, %s);
                """,
                (
                    TENANT_A_UUID, "1" * 64, now_utc, fresh_expires,
                    TENANT_A_UUID, "2" * 64, old_consumed, old_expires,
                ),
            )
        conn.commit()

        # Cannot delete fresh row: RLS policy USING (expires_at < NOW() - INTERVAL '90 days')
        # excludes fresh rows, so 0 rows are affected and nonce-fresh remains intact.
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_replay_cleanup;")
            cur.execute("DELETE FROM public.payment_hmac_replay_nonces WHERE nonce = 'nonce-fresh';")
            assert cur.rowcount == 0
            cur.execute("SELECT COUNT(*) FROM public.payment_hmac_replay_nonces WHERE nonce = 'nonce-fresh';")
            assert cur.fetchone()[0] == 1
        conn.commit()

        # Can purge >90d row via purge_expired_payment_replay_nonces and write audit log
        with conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_replay_cleanup;")
            cur.execute("SELECT public.purge_expired_payment_replay_nonces(100);")
            purged = cur.fetchone()[0]
            assert purged == 1
            cur.execute("SELECT COUNT(*) FROM public.payment_hmac_replay_nonces WHERE nonce = 'nonce-fresh';")
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT executed_by_role, deleted_row_count FROM public.payment_hmac_replay_cleanup_audit_log ORDER BY audit_id DESC LIMIT 1;"
            )
            assert cur.fetchone() == ("bt_replay_cleanup", 1)
        conn.commit()

        # Denied on financial_ledger & saas_billing_*
        for tbl in (
            "financial_ledger",
            "saas_billing_purchases",
            "saas_billing_webhook_events",
            "saas_billing_ledger_entries",
            "saas_billing_entitlement_events",
            "saas_billing_quotes",
            "saas_billing_commissions",
        ):
            with pytest.raises(psycopg2.Error) as exc_deny:
                with conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE bt_replay_cleanup;")
                    cur.execute(f"SELECT COUNT(*) FROM public.{tbl};")
            assert exc_deny.value.pgcode == "42501", f"bt_replay_cleanup must be denied {tbl}"
            conn.rollback()
    finally:
        conn.close()


def test_ccc_6_no_unauthorized_role_escalation_and_catalog_audit(hardened_pg_env: dict[str, Any]) -> None:
    """Invariant 6: anon, authenticated, and unprivileged login roles fail (42501)
    when attempting SET ROLE to bt_app_runtime, service_role, or bt_replay_cleanup;
    pg_auth_members & D-09 compatibility defaults verified.
    """
    # 6a. Unprivileged login role cannot escalate
    unpriv_conn = psycopg2.connect(hardened_pg_env["unpriv_dsn"])
    try:
        for target_role in ("bt_app_runtime", "service_role", "bt_replay_cleanup"):
            with pytest.raises(psycopg2.Error) as exc_esc:
                with unpriv_conn.cursor() as cur:
                    cur.execute(f"SET LOCAL ROLE {target_role};")
            assert exc_esc.value.pgcode == "42501"
            unpriv_conn.rollback()
    finally:
        unpriv_conn.close()

    # 6b. anon & authenticated (non-superuser sessions) cannot escalate & have zero membership in privileged roles
    for low_role, low_dsn in (
        ("anon", hardened_pg_env["anon_dsn"]),
        ("authenticated", hardened_pg_env["auth_dsn"]),
    ):
        low_conn = psycopg2.connect(low_dsn)
        try:
            for target_role in ("bt_app_runtime", "service_role", "bt_replay_cleanup"):
                with pytest.raises(psycopg2.Error) as exc_low:
                    with low_conn.cursor() as cur:
                        cur.execute(f"SET LOCAL ROLE {low_role};")
                        cur.execute(f"SET LOCAL ROLE {target_role};")
                assert exc_low.value.pgcode == "42501"
                low_conn.rollback()
        finally:
            low_conn.close()

    admin_conn = psycopg2.connect(hardened_pg_env["dsn"])
    try:

        with admin_conn.cursor() as cur:
            # Verify zero membership of anon / authenticated in bt_app_runtime, service_role, bt_replay_cleanup
            cur.execute(
                """
                SELECT r.rolname, m.rolname
                FROM pg_auth_members am
                JOIN pg_roles r ON r.oid = am.roleid
                JOIN pg_roles m ON m.oid = am.member
                WHERE r.rolname IN ('bt_app_runtime', 'service_role', 'bt_replay_cleanup')
                  AND m.rolname IN ('anon', 'authenticated');
                """
            )
            assert cur.fetchall() == []

            # Verify bt_app_runtime attributes
            cur.execute(
                """
                SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole
                FROM pg_roles
                WHERE rolname = 'bt_app_runtime';
                """
            )
            assert cur.fetchone() == (False, False, False, False, False)

            # Verify dual-principal catalog separation in pg_roles & pg_auth_members:
            # - NOINHERIT_PROBE_USER has NOINHERIT + ONLY bt_app_runtime (0 service_role, 0 bt_replay_cleanup)
            # - WORKER_PROBE_USER has NOINHERIT + ONLY service_role (0 bt_app_runtime, 0 bt_replay_cleanup)
            # while CURRENT_USER (migration principal) kept its inheritance untouched by Migration 041.
            cur.execute(
                """
                SELECT r.rolinherit,
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'bt_app_runtime'
                       ),
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'service_role'
                       ),
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'bt_replay_cleanup'
                       )
                FROM pg_roles r
                WHERE r.rolname = %s;
                """,
                (NOINHERIT_PROBE_USER,),
            )
            rt_noinh_res = cur.fetchone()
            assert rt_noinh_res == (False, True, False, False), (
                f"Expected runtime principal (NOINHERIT, bt_app_runtime=True, service_role=False, bt_replay_cleanup=False), got {rt_noinh_res}"
            )

            cur.execute(
                """
                SELECT r.rolinherit,
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'bt_app_runtime'
                       ),
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'service_role'
                       ),
                       EXISTS (
                           SELECT 1
                           FROM pg_auth_members am
                           JOIN pg_roles target ON target.oid = am.roleid
                           WHERE am.member = r.oid AND target.rolname = 'bt_replay_cleanup'
                       )
                FROM pg_roles r
                WHERE r.rolname = %s;
                """,
                (WORKER_PROBE_USER,),
            )
            wk_res = cur.fetchone()
            assert wk_res == (False, False, True, False), (
                f"Expected worker principal (NOINHERIT, bt_app_runtime=False, service_role=True, bt_replay_cleanup=False), got {wk_res}"
            )

            cur.execute("SELECT rolinherit FROM pg_roles WHERE rolname = CURRENT_USER;")
            assert cur.fetchone()[0] is True, "Migration 041 must NOT alter CURRENT_USER inheritance"

            # Verify 038 -> 039 -> 040 -> 041 D-09 reconciliation defaults on saas_billing_commissions
            cur.execute(
                """
                SELECT column_name, column_default
                FROM information_schema.columns
                WHERE table_schema = 'public'
                  AND table_name = 'saas_billing_commissions'
                  AND column_name IN ('holding_period_days', 'final_am_attribution_locked');
                """
            )
            defaults = dict(cur.fetchall())
            assert "14" in str(defaults.get("holding_period_days") or "")
            assert "true" in str(defaults.get("final_am_attribution_locked") or "").lower()
    finally:
        admin_conn.close()


def test_migration_041_and_rollback_executable_by_non_superuser_createrole_principal(
    hardened_pg_env: dict[str, Any],
) -> None:
    """Verify Migration 041 forward & rollback run cleanly under a non-superuser CREATEROLE
    migration principal (matching Supabase Staging `postgres` where rolsuper=false,
    rolcreaterole=true), without hitting PG 16/17 `permission denied to alter role`,
    and still fail closed if a forbidden membership cannot be revoked.
    """
    admin_dsn = hardened_pg_env["dsn"]
    parsed = urlparse(admin_dsn)
    admin_db = os.getenv("POSTGRES_DB", "test_boontrack").strip() or "test_boontrack"
    root_admin_dsn = urlunparse(parsed._replace(path=f"/{admin_db}"))

    nonsuper_db = "bt_stage1_disposable_test_issue36_nonsuper"
    nonsuper_role = "bt_test_nonsuper_migrator"
    nonsuper_pass = "NonSuperMigrator!2026"
    ns_rt_role = "bt_test_ns_rt_probe"
    ns_rt_pass = "NsRuntimeProbe!2026"
    ns_wk_role = "bt_test_ns_wk_probe"
    ns_wk_pass = "NsWorkerProbe!2026"

    root_conn = psycopg2.connect(root_admin_dsn, connect_timeout=5)
    root_conn.autocommit = True
    try:
        with root_conn.cursor() as cur:
            cur.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s AND pid <> pg_backend_pid();",
                (nonsuper_db,),
            )
            cur.execute(f'DROP DATABASE IF EXISTS "{nonsuper_db}";')
            for r_name in (nonsuper_role, ns_rt_role, ns_wk_role):
                cur.execute(
                    f"""
                    DO $$
                    BEGIN
                        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{r_name}') THEN
                            CREATE ROLE {r_name} LOGIN PASSWORD '{nonsuper_pass if r_name == nonsuper_role else (ns_rt_pass if r_name == ns_rt_role else ns_wk_pass)}'
                                NOSUPERUSER NOBYPASSRLS NOCREATEDB {'CREATEROLE' if r_name == nonsuper_role else 'NOCREATEROLE'} NOINHERIT;
                        END IF;
                    END $$;
                    """
                )
            cur.execute(
                f"ALTER ROLE {nonsuper_role} WITH LOGIN PASSWORD %s "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB CREATEROLE INHERIT;",
                (nonsuper_pass,),
            )
            cur.execute(
                f"ALTER ROLE {ns_rt_role} WITH LOGIN PASSWORD %s "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;",
                (ns_rt_pass,),
            )
            cur.execute(
                f"ALTER ROLE {ns_wk_role} WITH LOGIN PASSWORD %s "
                "NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;",
                (ns_wk_pass,),
            )
            cur.execute(f'CREATE DATABASE "{nonsuper_db}" OWNER {nonsuper_role};')
    finally:
        root_conn.close()

    ns_db_admin_dsn = urlunparse(parsed._replace(path=f"/{nonsuper_db}"))
    ns_db_migrator_dsn = _with_credentials(ns_db_admin_dsn, nonsuper_role, nonsuper_pass)

    try:
        setup_conn = psycopg2.connect(ns_db_admin_dsn, connect_timeout=5)
        setup_conn.autocommit = True
        try:
            with setup_conn.cursor() as cur:
                cur.execute(BOOTSTRAP_000_PATH.read_text(encoding="utf-8"))
                cur.execute(MIGRATION_032_PATH.read_text(encoding="utf-8"))
                cur.execute(MIGRATION_033A_PATH.read_text(encoding="utf-8"))
                cur.execute(MIGRATION_033B_PATH.read_text(encoding="utf-8"))
                cur.execute(MIGRATION_033C_PATH.read_text(encoding="utf-8"))
                cur.execute(MIGRATION_037_PATH.read_text(encoding="utf-8"))
                cur.execute(SAAS_BILLING_038_039_COMPAT_DDL)
                cur.execute(MIGRATION_040_PATH.read_text(encoding="utf-8"))

                # Grant ADMIN OPTION on target roles matching Supabase `postgres` CREATEROLE model
                for grp in (
                    "bt_app_runtime",
                    "service_role",
                    "bt_replay_cleanup",
                    "anon",
                    "authenticated",
                    ns_rt_role,
                    ns_wk_role,
                ):
                    cur.execute(f"GRANT {grp} TO {nonsuper_role} WITH ADMIN OPTION;")

                # Transfer schema/table/function ownership so non-superuser migrator owns public objects
                cur.execute(f"ALTER SCHEMA public OWNER TO {nonsuper_role};")
                cur.execute(
                    f"""
                    DO $$
                    DECLARE r RECORD;
                    BEGIN
                        FOR r IN
                            SELECT tablename FROM pg_tables WHERE schemaname = 'public'
                        LOOP
                            EXECUTE format('ALTER TABLE public.%I OWNER TO {nonsuper_role};', r.tablename);
                        END LOOP;
                        FOR r IN
                            SELECT p.oid::regprocedure::text AS sig
                            FROM pg_proc p
                            JOIN pg_namespace n ON n.oid = p.pronamespace
                            WHERE n.nspname = 'public'
                              AND p.prokind = 'f'
                              AND NOT EXISTS (
                                  SELECT 1
                                  FROM pg_depend d
                                  WHERE d.classid = 'pg_proc'::regclass
                                    AND d.objid = p.oid
                                    AND d.deptype = 'e'
                              )
                        LOOP
                            EXECUTE format('ALTER FUNCTION %s OWNER TO {nonsuper_role};', r.sig);
                        END LOOP;
                    END $$;
                    """
                )
        finally:
            setup_conn.close()

        mig041_sql = MIGRATION_041_PATH.read_text(encoding="utf-8")
        mig041_rb_sql = MIGRATION_041_ROLLBACK_PATH.read_text(encoding="utf-8")

        # Execute 041 and 041_rollback strictly as non-superuser CREATEROLE principal
        ns_conn = psycopg2.connect(ns_db_migrator_dsn, connect_timeout=5)
        ns_conn.autocommit = True
        try:
            with ns_conn.cursor() as cur:
                cur.execute(
                    "SELECT rolsuper, rolcreaterole, rolbypassrls FROM pg_roles WHERE rolname = CURRENT_USER;"
                )
                assert cur.fetchone() == (False, True, False)

                cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (ns_rt_role,))
                cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (ns_wk_role,))
                cur.execute(mig041_sql)

                cur.execute("SELECT rolinherit FROM pg_roles WHERE rolname = %s;", (ns_rt_role,))
                assert cur.fetchone()[0] is False
                cur.execute("SELECT rolinherit FROM pg_roles WHERE rolname = %s;", (ns_wk_role,))
                assert cur.fetchone()[0] is False

                # Rollback 041 under non-superuser CREATEROLE must also succeed cleanly
                cur.execute(mig041_rb_sql)
        finally:
            ns_conn.close()

        # Verify exception-handling when REVOKE lacks ADMIN OPTION on bt_replay_cleanup:
        # 1) Succeeds when forbidden membership is absent
        # 2) Fails closed (42501) when forbidden membership actually exists
        su_conn = psycopg2.connect(ns_db_admin_dsn, connect_timeout=5)
        su_conn.autocommit = True
        try:
            with su_conn.cursor() as cur:
                cur.execute(f"REVOKE bt_replay_cleanup FROM {nonsuper_role};")
        finally:
            su_conn.close()

        ns_conn = psycopg2.connect(ns_db_migrator_dsn, connect_timeout=5)
        ns_conn.autocommit = True
        try:
            with ns_conn.cursor() as cur:
                cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (ns_rt_role,))
                cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (ns_wk_role,))
                cur.execute(mig041_sql)
        finally:
            ns_conn.close()

        su_conn = psycopg2.connect(ns_db_admin_dsn, connect_timeout=5)
        su_conn.autocommit = True
        try:
            with su_conn.cursor() as cur:
                cur.execute(f"GRANT bt_replay_cleanup TO {ns_rt_role};")
        finally:
            su_conn.close()

        ns_conn = psycopg2.connect(ns_db_migrator_dsn, connect_timeout=5)
        ns_conn.autocommit = False
        try:
            with ns_conn.cursor() as cur:
                cur.execute("SELECT current_setting('server_version_num')::int;")
                pg_ver_num = int(cur.fetchone()[0])
                cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (ns_rt_role,))
                cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (ns_wk_role,))
                if pg_ver_num >= 160000:
                    # PG 16/17 requires ADMIN OPTION for REVOKE -> 041 catches insufficient_privilege and fails closed (42501)
                    with pytest.raises(psycopg2.Error) as exc_rem:
                        cur.execute(mig041_sql)
                    assert exc_rem.value.pgcode == "42501"
                    ns_conn.rollback()
                else:
                    # PG 15 allows CREATEROLE to revoke directly -> verify membership is actually gone
                    cur.execute(mig041_sql)
                    cur.execute(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_auth_members am
                            JOIN pg_roles r ON r.oid = am.roleid
                            JOIN pg_roles m ON m.oid = am.member
                            WHERE r.rolname = 'bt_replay_cleanup' AND m.rolname = %s
                        );
                        """,
                        (ns_rt_role,),
                    )
                    assert cur.fetchone()[0] is False
                    ns_conn.commit()
        finally:
            ns_conn.close()
    finally:
        cleanup_conn = psycopg2.connect(root_admin_dsn, connect_timeout=5)
        cleanup_conn.autocommit = True
        try:
            with cleanup_conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                    "WHERE datname = %s AND pid <> pg_backend_pid();",
                    (nonsuper_db,),
                )
                cur.execute(f'DROP DATABASE IF EXISTS "{nonsuper_db}";')
                for r_name in (ns_rt_role, ns_wk_role, nonsuper_role):
                    cur.execute(f"DROP ROLE IF EXISTS {r_name};")
        finally:
            cleanup_conn.close()
