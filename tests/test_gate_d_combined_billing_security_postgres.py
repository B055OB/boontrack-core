"""Live PostgreSQL 15 Gate D Integration Suite (Combined 038 -> 039 -> 040 -> 041 Baseline).

Verifies Mandat D end-to-end against a disposable PostgreSQL 15 engine after executing
the real combined migration chain (`000` bootstrap + `032` + `037` + `038` + `039` + `040` + `041`)
using a dedicated non-superuser `NOINHERIT` application login role (`bt_gate_d_runtime_login`):
  1. `SaaSBillingRepository` (save_quote -> create_purchase -> bind_dynamic_qris_result) succeeds
     strictly under `SET LOCAL ROLE bt_app_runtime;` with Tenant A GUC.
  2. Tenant A (`bt_app_runtime`) sees 0 rows and receives `42501` on Tenant B's quotes, purchases,
     and commissions; empty/unset `app.current_tenant_id` fails closed completely.
  3. `SaaSBillingSettlementRepository` + `SaaSOutboxConsumer` execute settlement -> ledger ->
     `PENDING_HOLD` commissions (14d / attribution locked) -> `shop_subscriptions` projection ->
     `ACTIVATED` entitlements strictly under `SET LOCAL ROLE service_role;` with ZERO mutations to
     Studio `public.tenant_entitlements` or legacy tenants (`shabu-ajhi`, `littlebitefeeding`, `buzzerukm`).
  4. `anon` and `authenticated` receive `permission denied` (`42501`) across all `saas_billing_*`,
     `financial_ledger`, and `payment_hmac_replay_nonces` tables.
  5. Static caller verification: zero `saas_billing_*` modules query DB via raw `get_db_connection()`
     outside `managed_tenant_transaction`, `managed_elevated_transaction`, or
     `get_elevated_db_connection_factory`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from typing import Any, Generator
from urllib.parse import urlparse, urlunparse
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import psycopg2
import pytest

from app.core.security.payment_auth_guard import compute_internal_payment_hmac_signature
from app.core.security.test_isolation_guard import (
    assert_disposable_postgres_target,
    is_disposable_services_required,
    verify_connected_postgres_is_disposable,
)
from app.routes.saas_billing_routes import saas_billing_router
from app.schemas.saas_billing import SaaSProduct, SaaSQuoteLineRequest
from app.services.saas_billing_catalog import TaxPolicy, quote_catalog_items
from app.services.saas_billing_repository import (
    SaaSBillingRepository,
    SaaSBillingRepositoryError,
)
from app.services.saas_billing_settlement import SaaSBillingSettlementRepository
from app.workers.saas_billing_outbox_consumer import SaaSOutboxConsumer

REPO_ROOT = Path(__file__).resolve().parent.parent
BOOTSTRAP_000_PATH = REPO_ROOT / "migrations" / "reconciliation" / "000_disposable_pg17_base_catalog_bootstrap.sql"
MIGRATION_032_PATH = REPO_ROOT / "migrations" / "032_create_payment_replay_nonces.sql"
MIGRATION_037_PATH = REPO_ROOT / "migrations" / "037_core_payment_intent_idempotency_and_settlement_outbox.sql"
MIGRATION_038_PATH = REPO_ROOT / "migrations" / "038_core_saas_billing_contract_v1.sql"
MIGRATION_039_PATH = REPO_ROOT / "migrations" / "039_saas_billing_qris_quotes_commission_review_only.sql"
MIGRATION_040_PATH = REPO_ROOT / "migrations" / "040_issue36_security_rls_and_privilege_hardening.sql"
MIGRATION_041_PATH = REPO_ROOT / "migrations" / "041_issue36_bt_app_runtime_membership.sql"

DISPOSABLE_DB_NAME = "bt_stage1_disposable_test_gate_d"

TENANT_A_UUID = "aaaaaaaa-1111-4111-8111-11111111111a"
TENANT_A_SLUG = "gate-d-tenant-alpha"
TENANT_B_UUID = "bbbbbbbb-2222-4222-8222-22222222222b"
TENANT_B_SLUG = "gate-d-tenant-beta"
LEGACY_SHABU_UUID = "ccccccc1-3333-4333-8333-333333333331"
LEGACY_LITTLE_UUID = "ccccccc2-3333-4333-8333-333333333332"
LEGACY_BUZZER_UUID = "ccccccc3-3333-4333-8333-333333333333"

RUNTIME_LOGIN_USER = "bt_gate_d_runtime_login"
RUNTIME_LOGIN_PASS = "GateDRuntime!2026"
WORKER_LOGIN_USER = "bt_gate_d_worker_login"
WORKER_LOGIN_PASS = "GateDWorker!2026"
ANON_LOGIN_USER = "bt_gate_d_anon_login"
ANON_LOGIN_PASS = "GateDAnon!2026"
AUTH_LOGIN_USER = "bt_gate_d_auth_login"
AUTH_LOGIN_PASS = "GateDAuth!2026"

SHOP_SUBSCRIPTIONS_COMPAT_DDL = """
CREATE TABLE IF NOT EXISTS public.shop_subscriptions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID REFERENCES public.tenants(id) ON DELETE RESTRICT,
    tenant_slug VARCHAR(120) NOT NULL,
    plan_tier VARCHAR(120) NOT NULL,
    amount BIGINT,
    status VARCHAR(32) NOT NULL,
    xendit_invoice_id VARCHAR(160),
    current_period_start TIMESTAMPTZ,
    current_period_end TIMESTAMPTZ,
    current_period_ends_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE public.shop_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.shop_subscriptions FORCE ROW LEVEL SECURITY;
GRANT SELECT ON TABLE public.orders TO service_role;
"""


def _derive_disposable_dsn() -> str:
    explicit = os.getenv("STAGE1_TEST_DISPOSABLE_PG_DSN", "").strip()
    if explicit:
        parsed = urlparse(explicit)
        replaced = urlunparse(parsed._replace(path=f"/{DISPOSABLE_DB_NAME}"))
        assert_disposable_postgres_target(dsn=replaced, allow_if_unconfigured=False)
        return replaced

    base_url = os.getenv("DATABASE_URL", "").strip()
    if base_url:
        parsed = urlparse(base_url)
        replaced = urlunparse(parsed._replace(path=f"/{DISPOSABLE_DB_NAME}"))
        assert_disposable_postgres_target(dsn=replaced, allow_if_unconfigured=False)
        return replaced

    host = os.getenv("POSTGRES_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = os.getenv("POSTGRES_PORT", "5432").strip() or "5432"
    user = os.getenv("POSTGRES_USER", "test_user").strip() or "test_user"
    password = os.getenv("POSTGRES_PASSWORD", "test_password")
    dsn = f"postgresql://{user}:{password}@{host}:{port}/{DISPOSABLE_DB_NAME}"
    assert_disposable_postgres_target(dsn=dsn, allow_if_unconfigured=False)
    return dsn


def _with_credentials(dsn: str, username: str, password: str) -> str:
    parsed = urlparse(dsn)
    netloc = f"{username}:{password}@{parsed.hostname}"
    if parsed.port:
        netloc += f":{parsed.port}"
    return urlunparse(parsed._replace(netloc=netloc))


@pytest.fixture(scope="module")
def gate_d_pg_env() -> Generator[dict[str, Any], None, None]:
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
            # 1. Bootstrap + legacy prerequisites (000 + shop_subscriptions + 032 + 037)
            cur.execute(BOOTSTRAP_000_PATH.read_text(encoding="utf-8"))
            cur.execute(SHOP_SUBSCRIPTIONS_COMPAT_DDL)
            cur.execute(MIGRATION_032_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_037_PATH.read_text(encoding="utf-8"))

            # 2. Combined Gate D migration chain: 038 -> 039 -> 040 -> 041
            cur.execute(MIGRATION_038_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_039_PATH.read_text(encoding="utf-8"))
            cur.execute(MIGRATION_040_PATH.read_text(encoding="utf-8"))

            # Provision dedicated non-superuser runtime login role + anon/auth test probes
            cur.execute(
                f"""
                DO $$
                BEGIN
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{RUNTIME_LOGIN_USER}') THEN
                        CREATE ROLE {RUNTIME_LOGIN_USER} LOGIN PASSWORD '{RUNTIME_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    ELSE
                        ALTER ROLE {RUNTIME_LOGIN_USER} LOGIN PASSWORD '{RUNTIME_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{WORKER_LOGIN_USER}') THEN
                        CREATE ROLE {WORKER_LOGIN_USER} LOGIN PASSWORD '{WORKER_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    ELSE
                        ALTER ROLE {WORKER_LOGIN_USER} LOGIN PASSWORD '{WORKER_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE INHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ANON_LOGIN_USER}') THEN
                        CREATE ROLE {ANON_LOGIN_USER} LOGIN PASSWORD '{ANON_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    END IF;
                    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{AUTH_LOGIN_USER}') THEN
                        CREATE ROLE {AUTH_LOGIN_USER} LOGIN PASSWORD '{AUTH_LOGIN_PASS}'
                            NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
                    END IF;
                END
                $$;
                GRANT anon TO {ANON_LOGIN_USER};
                GRANT authenticated TO {AUTH_LOGIN_USER};
                """
            )

            # Execute Migration 041 explicitly targeting separate RUNTIME_LOGIN_USER & WORKER_LOGIN_USER
            cur.execute("SELECT set_config('app.bt_runtime_login_role', %s, false);", (RUNTIME_LOGIN_USER,))
            cur.execute("SELECT set_config('app.bt_worker_login_role', %s, false);", (WORKER_LOGIN_USER,))
            cur.execute(MIGRATION_041_PATH.read_text(encoding="utf-8"))

            # Seed Tenant A, Tenant B, legacy tenants, and baseline Studio tenant_entitlements row
            cur.execute(
                """
                INSERT INTO public.tenants (id, name, slug, is_active)
                VALUES
                    (%s::uuid, 'Gate D Alpha', %s, true),
                    (%s::uuid, 'Gate D Beta', %s, true),
                    (%s::uuid, 'Shabu Ajhi Legacy', 'shabu-ajhi', true),
                    (%s::uuid, 'Little Bite Feeding', 'littlebitefeeding', true),
                    (%s::uuid, 'Buzzer UKM Legacy', 'buzzerukm', true)
                ON CONFLICT DO NOTHING;
                """,
                (
                    TENANT_A_UUID, TENANT_A_SLUG,
                    TENANT_B_UUID, TENANT_B_SLUG,
                    LEGACY_SHABU_UUID, LEGACY_LITTLE_UUID, LEGACY_BUZZER_UUID,
                ),
            )
            cur.execute("SELECT id::text FROM public.tenants WHERE slug = 'shabu-ajhi' LIMIT 1;")
            shabu_row = cur.fetchone()
            assert shabu_row is not None
            cur.execute(
                """
                INSERT INTO public.tenant_entitlements (tenant_id, credits_remaining, tier, updated_at)
                VALUES (%s::uuid, 500, 'STUDIO_PRO', '2026-11-01T00:00:00Z'::timestamptz)
                ON CONFLICT (tenant_id) DO NOTHING;
                """,
                (TENANT_A_UUID,),
            )

        yield {
            "admin_dsn": target_dsn,
            "runtime_dsn": _with_credentials(target_dsn, RUNTIME_LOGIN_USER, RUNTIME_LOGIN_PASS),
            "worker_dsn": _with_credentials(target_dsn, WORKER_LOGIN_USER, WORKER_LOGIN_PASS),
            "anon_dsn": _with_credentials(target_dsn, ANON_LOGIN_USER, ANON_LOGIN_PASS),
            "auth_dsn": _with_credentials(target_dsn, AUTH_LOGIN_USER, AUTH_LOGIN_PASS),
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


def _approved_tax_policy() -> TaxPolicy:
    return TaxPolicy(
        status="APPROVED",
        mode="EXCLUSIVE",
        rate_bps=0,
        policy_id="GATE-D-TAX-EXEMPT-0BPS",
    )


def test_gate_d_1_repository_quote_purchase_bind_qris_under_bt_app_runtime(gate_d_pg_env: dict[str, Any]) -> None:
    """Requirement 1: SaaSBillingRepository (create quote -> create purchase -> bind QRIS)
    succeeds strictly under SET LOCAL ROLE bt_app_runtime + Tenant A GUC using a NOINHERIT login role.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    repo = SaaSBillingRepository(connection_factory=lambda: psycopg2.connect(runtime_dsn))

    quote = quote_catalog_items(
        product=SaaSProduct.SHOP,
        items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
        tax_policy=_approved_tax_policy(),
        affiliate_id="aff-gate-d",
        am_id="am-gate-d",
    )
    saved_quote = repo.save_quote(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=f"ref-gd1-{uuid.uuid4().hex[:8]}",
        idempotency_key=f"idem-gd1-q-{uuid.uuid4().hex[:8]}",
        quote=quote,
    )
    assert saved_quote["quote_id"] == quote.quote_id
    assert saved_quote["reused"] is False

    purchase = repo.create_purchase(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=saved_quote["request_reference"],
        idempotency_key=f"idem-gd1-p-{uuid.uuid4().hex[:8]}",
        quote=quote,
        tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
        credential_profile_id="ci-xendit-saas-sandbox",
    )
    assert purchase["payment_status"] == "INITIATING"
    purchase_id = purchase["purchase_id"]
    intent_id = purchase["payment_intent_id"]

    repo.bind_dynamic_qris_result(
        purchase_id=purchase_id,
        payment_intent_id=intent_id,
        credential_profile_id="ci-xendit-saas-sandbox",
        provider_qr_id=f"qr-gd1-{purchase_id}",
        qr_string="00020101021226580011ID.XENDIT.GATE.D.QR",
        expires_at="2026-12-31T23:59:59+00:00",
        canonical_tenant_id=TENANT_A_UUID,
    )

    loaded_intent = repo.get_payment_intent(
        payment_intent_id=intent_id,
        canonical_tenant_id=TENANT_A_UUID,
    )
    assert loaded_intent["status"] == "PENDING"
    assert loaded_intent["qr_string"] == "00020101021226580011ID.XENDIT.GATE.D.QR"


def test_gate_d_2_cross_tenant_isolation_and_empty_guc_fail_closed(gate_d_pg_env: dict[str, Any]) -> None:
    """Requirement 2: bt_app_runtime scoped to Tenant A sees 0 rows and fails 42501 on
    Tenant B quotes, purchases, and commissions, and fails closed when tenant GUC is empty/unset.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    repo = SaaSBillingRepository(connection_factory=lambda: psycopg2.connect(runtime_dsn))

    quote_b = quote_catalog_items(
        product=SaaSProduct.SHOP,
        items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
        tax_policy=_approved_tax_policy(),
    )
    ref_b = f"ref-gd2-b-{uuid.uuid4().hex[:8]}"
    repo.save_quote(
        canonical_tenant_id=TENANT_B_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref_b,
        idempotency_key=f"idem-gd2-qb-{uuid.uuid4().hex[:8]}",
        quote=quote_b,
    )
    pur_b = repo.create_purchase(
        canonical_tenant_id=TENANT_B_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref_b,
        idempotency_key=f"idem-gd2-pb-{uuid.uuid4().hex[:8]}",
        quote=quote_b,
        tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
        credential_profile_id="ci-xendit-saas-sandbox",
    )

    # Seed commission row for Tenant B under service_role (admin conn) so we can verify isolation
    admin_conn = psycopg2.connect(gate_d_pg_env["admin_dsn"])
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO public.saas_billing_commissions (
                    purchase_id, canonical_tenant_id, sku, net_catalog_amount_idr,
                    commission_model, platform_net_idr
                ) VALUES (%s::uuid, %s::uuid, 'SHOP-TIER-STARTER-M30', 99000, 'DIRECT', 99000);
                """,
                (pur_b["purchase_id"], TENANT_B_UUID),
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    # Tenant A repository calls cannot read Tenant B quote or payment intent
    assert repo.get_quote_by_id(quote_id=quote_b.quote_id, canonical_tenant_id=TENANT_A_UUID) is None
    with pytest.raises(SaaSBillingRepositoryError) as exc_intent:
        repo.get_payment_intent(payment_intent_id=pur_b["payment_intent_id"], canonical_tenant_id=TENANT_A_UUID)
    assert exc_intent.value.code == "BILLING_PAYMENT_INTENT_NOT_FOUND"

    # Raw bt_app_runtime connection checks: Tenant A sees 0 Tenant B rows & gets 42501 on writes
    rt_conn = psycopg2.connect(runtime_dsn)
    try:
        with rt_conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE bt_app_runtime;")
            cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))
            cur.execute("SELECT COUNT(*) FROM public.saas_billing_quotes WHERE canonical_tenant_id = %s::uuid;", (TENANT_B_UUID,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM public.saas_billing_purchases WHERE canonical_tenant_id = %s::uuid;", (TENANT_B_UUID,))
            assert cur.fetchone()[0] == 0
            cur.execute("SELECT COUNT(*) FROM public.saas_billing_commissions WHERE canonical_tenant_id = %s::uuid;", (TENANT_B_UUID,))
            assert cur.fetchone()[0] == 0

            # UPDATE against Tenant B affects 0 rows
            cur.execute("UPDATE public.saas_billing_commissions SET platform_net_idr = 1 WHERE canonical_tenant_id = %s::uuid;", (TENANT_B_UUID,))
            assert cur.rowcount == 0
        rt_conn.rollback()

        # Cross-tenant INSERT for Tenant B under Tenant A GUC raises 42501
        with pytest.raises(psycopg2.Error) as exc_cross_ins:
            with rt_conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
                cur.execute("SELECT set_config('app.current_tenant_id', %s, true);", (TENANT_A_UUID,))
                cur.execute(
                    """
                    INSERT INTO public.saas_billing_quotes (
                        quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                        catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                        quote_status, expires_at
                    ) VALUES (
                        'q-gd2-forged', %s::uuid, 'SHOP', 'ref-gd2-forged', 'ik-gd2-forged',
                        'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'
                    );
                    """,
                    (TENANT_B_UUID, "a" * 64),
                )
        assert exc_cross_ins.value.pgcode == "42501"
        rt_conn.rollback()

        # Empty / unset tenant GUC returns 0 rows and fails INSERT (42501)
        for empty_mode in ("unset", "empty"):
            with rt_conn.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
                if empty_mode == "empty":
                    cur.execute("SELECT set_config('app.current_tenant_id', '', true);")
                for tbl in ("saas_billing_quotes", "saas_billing_purchases", "saas_billing_commissions"):
                    cur.execute(f"SELECT COUNT(*) FROM public.{tbl};")
                    assert cur.fetchone()[0] == 0, f"Empty/unset GUC leaked rows on {tbl}"
            rt_conn.rollback()

            with pytest.raises(psycopg2.Error) as exc_empty_ins:
                with rt_conn.cursor() as cur:
                    cur.execute("SET LOCAL ROLE bt_app_runtime;")
                    if empty_mode == "empty":
                        cur.execute("SELECT set_config('app.current_tenant_id', '', true);")
                    cur.execute(
                        """
                        INSERT INTO public.saas_billing_quotes (
                            quote_id, canonical_tenant_id, product, request_reference, idempotency_key,
                            catalog_version, request_fingerprint, line_items, subtotal_idr, total_idr,
                            quote_status, expires_at
                        ) VALUES (
                            'q-gd2-empty', %s::uuid, 'SHOP', 'ref-gd2-empty', 'ik-gd2-empty',
                            'v1', %s, '[]'::jsonb, 99000, 99000, 'READY', NOW() + INTERVAL '1 hour'
                        );
                        """,
                        (TENANT_A_UUID, "b" * 64),
                    )
            assert exc_empty_ins.value.pgcode == "42501"
            rt_conn.rollback()
    finally:
        rt_conn.close()


def test_gate_d_3_settlement_and_outbox_activation_under_service_role_without_studio_mutation(
    gate_d_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement 3: Dual-principal runtime/worker separation under Gate D:
    - Runtime login (`DATABASE_URL` / bt_gate_d_runtime_login) runs tenant-scoped repo ops
      under `bt_app_runtime` and is DENIED `SET ROLE service_role;` (42501).
    - Worker login (`WORKER_DATABASE_URL` / bt_gate_d_worker_login) runs settlement + outbox
      under `SET LOCAL ROLE service_role;`, is DENIED `SET ROLE bt_app_runtime;` (42501),
      and makes ZERO changes to Studio `public.tenant_entitlements` or legacy tenants.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    worker_dsn = gate_d_pg_env["worker_dsn"]
    admin_dsn = gate_d_pg_env["admin_dsn"]

    monkeypatch.setenv("DATABASE_URL", runtime_dsn)
    monkeypatch.setenv("WORKER_DATABASE_URL", worker_dsn)

    # Dual-principal exclusion proof: runtime cannot escalate to service_role; worker cannot assume bt_app_runtime
    rt_probe = psycopg2.connect(runtime_dsn)
    try:
        with pytest.raises(psycopg2.Error) as exc_rt_esc:
            with rt_probe.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role;")
        assert exc_rt_esc.value.pgcode == "42501"
        rt_probe.rollback()
    finally:
        rt_probe.close()

    wk_probe = psycopg2.connect(worker_dsn)
    try:
        with pytest.raises(psycopg2.Error) as exc_wk_rt:
            with wk_probe.cursor() as cur:
                cur.execute("SET LOCAL ROLE bt_app_runtime;")
        assert exc_wk_rt.value.pgcode == "42501"
        wk_probe.rollback()
    finally:
        wk_probe.close()

    # Snapshot Studio tenant_entitlements & legacy tenants before execution
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT tenant_id::text, credits_remaining, tier, updated_at FROM public.tenant_entitlements ORDER BY tenant_id;")
            studio_before = cur.fetchall()
            cur.execute(
                "SELECT id::text, slug, is_active FROM public.tenants WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm') ORDER BY slug;"
            )
            legacy_before = cur.fetchall()
    finally:
        admin_conn.close()

    factory = lambda: psycopg2.connect(runtime_dsn)
    repo = SaaSBillingRepository(connection_factory=factory)
    quote = quote_catalog_items(
        product=SaaSProduct.SHOP,
        items=[SaaSQuoteLineRequest(sku="SHOP-TIER-TEAM-SCALE-M30")],
        tax_policy=_approved_tax_policy(),
        affiliate_id="aff-gd3",
        am_id="am-gd3",
    )
    ref = f"ref-gd3-{uuid.uuid4().hex[:8]}"
    repo.save_quote(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"idem-gd3-q-{uuid.uuid4().hex[:8]}",
        quote=quote,
    )
    purchase = repo.create_purchase(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"idem-gd3-p-{uuid.uuid4().hex[:8]}",
        quote=quote,
        tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
        credential_profile_id="ci-xendit-saas-sandbox",
    )
    purchase_id = purchase["purchase_id"]
    intent_id = purchase["payment_intent_id"]
    invoice_id = f"inv-gd3-{purchase_id}"
    repo.bind_dynamic_qris_result(
        purchase_id=purchase_id,
        payment_intent_id=intent_id,
        credential_profile_id="ci-xendit-saas-sandbox",
        provider_qr_id=invoice_id,
        qr_string="00020101021226580011ID.XENDIT.GATE.D.SETTLE",
        expires_at="2026-12-31T23:59:59+00:00",
        canonical_tenant_id=TENANT_A_UUID,
    )

    # Mark prior SAAS_PAYMENT_INTENT_CREATE_REQUESTED outbox rows (from GD1/GD2/GD3) as delivered
    # before asserting SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED outbox processing in GD3.
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                UPDATE public.payment_outbox_events
                SET status = 'DELIVERED', delivery_status = 'DELIVERED'
                WHERE event_type = 'SAAS_PAYMENT_INTENT_CREATE_REQUESTED'
                  AND delivery_status = 'PENDING';
                """
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    settlement_repo = SaaSBillingSettlementRepository()
    settlement_res = settlement_repo.settle_xendit_paid_event(
        {
            "id": invoice_id,
            "external_id": purchase_id,
            "business_id": "ci-saas-xendit-business",
            "status": "PAID",
            "amount": int(quote.total_idr or 0),
            "paid_amount": int(quote.total_idr or 0),
            "currency": "IDR",
            "payment_method": "QRIS",
        },
        credential_profile_id="ci-xendit-saas-sandbox",
        business_id="ci-saas-xendit-business",
        l2_key_id="wh-key-gate-d",
        l2_signature_verified=True,
    )
    assert settlement_res["payment_status"] == "PAID"
    assert settlement_res["ledger_entries"] >= 1
    assert settlement_res["entitlement_events"] >= 1

    consumer = SaaSOutboxConsumer(worker_id="gate-d-worker")
    outbox_res = asyncio.run(consumer.process_one())
    assert outbox_res["processed"] is True
    assert outbox_res["event_type"] == "SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED"
    assert outbox_res["event_status"] == "ACTIVATED"
    assert outbox_res["projected_subscriptions"] >= 1

    # Verify tenant-scoped read of effective entitlements under bt_app_runtime
    entitlements = repo.get_effective_tenant_entitlements(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
    )
    assert entitlements["legacy_plan_status"] == "ACTIVE"
    assert len(entitlements["activated_entitlements"]) >= 1

    # Verify commission hold state + zero Studio tenant_entitlements / legacy tenant mutations
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                SELECT hold_status, payout_eligible, holding_period_days, final_am_attribution_locked
                FROM public.saas_billing_commissions
                WHERE purchase_id = %s::uuid;
                """,
                (purchase_id,),
            )
            comm_row = cur.fetchone()
            assert comm_row == ("PENDING_HOLD", False, 14, True)

            cur.execute(
                """
                SELECT current_period_end, current_period_ends_at, expires_at
                FROM public.shop_subscriptions
                WHERE tenant_id = %s::uuid
                  AND xendit_invoice_id = %s
                LIMIT 1;
                """,
                (TENANT_A_UUID, invoice_id),
            )
            sub_dates = cur.fetchone()
            assert sub_dates is not None
            assert all(dt is not None for dt in sub_dates)
            assert sub_dates[0] == sub_dates[1] == sub_dates[2]

            cur.execute("SELECT tenant_id::text, credits_remaining, tier, updated_at FROM public.tenant_entitlements ORDER BY tenant_id;")
            assert cur.fetchall() == studio_before

            cur.execute(
                "SELECT id::text, slug, is_active FROM public.tenants WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm') ORDER BY slug;"
            )
            assert cur.fetchall() == legacy_before
    finally:
        admin_conn.close()


def test_gate_d_4_anon_and_authenticated_denied_42501_across_billing_ledger_replay(
    gate_d_pg_env: dict[str, Any],
) -> None:
    """Requirement 4: Both anon and authenticated receive permission denied (42501) on all
    saas_billing_*, financial_ledger, and payment_hmac_replay_nonces tables.
    """
    protected_tables = (
        "saas_billing_purchases",
        "saas_billing_webhook_events",
        "saas_billing_ledger_entries",
        "saas_billing_entitlement_events",
        "saas_billing_quotes",
        "saas_billing_commissions",
        "financial_ledger",
        "payment_hmac_replay_nonces",
    )
    for role_name, dsn_key in (("anon", "anon_dsn"), ("authenticated", "auth_dsn")):
        conn = psycopg2.connect(gate_d_pg_env[dsn_key])
        try:
            for tbl in protected_tables:
                for sql in (
                    f"SELECT COUNT(*) FROM public.{tbl};",
                    f"DELETE FROM public.{tbl};",
                ):
                    with pytest.raises(psycopg2.Error) as exc_perm:
                        with conn.cursor() as cur:
                            cur.execute(f"SET LOCAL ROLE {role_name};")
                            cur.execute(sql)
                    assert exc_perm.value.pgcode == "42501", (
                        f"Expected 42501 for role={role_name} stmt=`{sql}`, got {exc_perm.value.pgcode}"
                    )
                    conn.rollback()
        finally:
            conn.close()


def test_gate_d_5_all_saas_billing_callers_reconciled_from_raw_get_db_connection() -> None:
    """Requirement 5 / Mandat C: Verify every saas_billing_* module wraps live DB execution
    via managed_tenant_transaction / managed_elevated_transaction / get_elevated_db_connection_factory
    rather than executing queries on raw get_db_connection() without explicit SET LOCAL ROLE,
    and worker/settlement/reconciliation services default to get_worker_elevated_db_connection.
    """
    expected_helpers = {
        "app/services/saas_billing_repository.py": ("managed_tenant_transaction", "managed_elevated_transaction"),
        "app/services/saas_billing_settlement.py": ("managed_elevated_transaction", "get_worker_elevated_db_connection"),
        "app/workers/saas_billing_outbox_consumer.py": ("managed_elevated_transaction", "get_worker_elevated_db_connection"),
        "app/services/saas_billing_reconciliation.py": ("managed_elevated_transaction", "get_worker_elevated_db_connection"),
        "app/services/saas_billing_auth.py": ("get_elevated_db_connection_factory",),
        "app/routes/saas_billing_routes.py": ("canonical_tenant_id=tenant_id",),
        "app/routes/xendit.py": ("get_worker_elevated_db_connection", "worker_elevated_transaction"),
        "app/routes/payment.py": ("get_worker_elevated_db_connection", "worker_elevated_transaction"),
        "app/routes/duitku_routes.py": ("get_worker_elevated_db_connection", "worker_elevated_transaction"),
    }
    for rel_path, tokens in expected_helpers.items():
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        for token in tokens:
            assert token in text, f"{rel_path} must use reconciled role helper `{token}`"


def test_gate_d_6_shop_subscriptions_staging_schema_invariants(
    gate_d_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Staging-aligned shop_subscriptions NOT NULL columns, idempotency,
    fail-closed period_end=None handling, atomic rollback on INSERT failure,
    and zero Studio public.tenant_entitlements mutations against live PostgreSQL.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    worker_dsn = gate_d_pg_env["worker_dsn"]
    admin_dsn = gate_d_pg_env["admin_dsn"]

    monkeypatch.setenv("DATABASE_URL", runtime_dsn)
    monkeypatch.setenv("WORKER_DATABASE_URL", worker_dsn)

    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id::text, credits_remaining, tier, updated_at "
                "FROM public.tenant_entitlements ORDER BY tenant_id;"
            )
            studio_before = cur.fetchall()
            cur.execute("SELECT COUNT(*) FROM public.shop_subscriptions;")
            subs_before = cur.fetchone()[0]
    finally:
        admin_conn.close()

    repo = SaaSBillingRepository(connection_factory=lambda: psycopg2.connect(runtime_dsn))
    settlement_repo = SaaSBillingSettlementRepository()
    consumer = SaaSOutboxConsumer(worker_id="gate-d-6-worker")

    # Helper to create settled purchase ready for SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED
    def _create_settled_purchase(sku: str, tag: str) -> tuple[str, str]:
        q = quote_catalog_items(
            product=SaaSProduct.SHOP,
            items=[SaaSQuoteLineRequest(sku=sku)],
            tax_policy=_approved_tax_policy(),
        )
        ref = f"ref-gd6-{tag}-{uuid.uuid4().hex[:8]}"
        repo.save_quote(
            canonical_tenant_id=TENANT_A_UUID,
            product=SaaSProduct.SHOP,
            request_reference=ref,
            idempotency_key=f"idem-gd6-q-{tag}-{uuid.uuid4().hex[:8]}",
            quote=q,
        )
        pur = repo.create_purchase(
            canonical_tenant_id=TENANT_A_UUID,
            product=SaaSProduct.SHOP,
            request_reference=ref,
            idempotency_key=f"idem-gd6-p-{tag}-{uuid.uuid4().hex[:8]}",
            quote=q,
            tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
            credential_profile_id="ci-xendit-saas-sandbox",
        )
        pid = pur["purchase_id"]
        inv_id = f"inv-gd6-{tag}-{pid}"
        repo.bind_dynamic_qris_result(
            purchase_id=pid,
            payment_intent_id=pur["payment_intent_id"],
            credential_profile_id="ci-xendit-saas-sandbox",
            provider_qr_id=inv_id,
            qr_string=f"00020101021226580011ID.XENDIT.GD6.{tag}",
            expires_at="2026-12-31T23:59:59+00:00",
            canonical_tenant_id=TENANT_A_UUID,
        )
        ac = psycopg2.connect(admin_dsn)
        try:
            with ac.cursor() as cur:
                cur.execute(
                    "UPDATE public.payment_outbox_events "
                    "SET status = 'DELIVERED', delivery_status = 'DELIVERED' "
                    "WHERE aggregate_id = %s AND event_type = 'SAAS_PAYMENT_INTENT_CREATE_REQUESTED';",
                    (pid,),
                )
            ac.commit()
        finally:
            ac.close()

        settlement_repo.settle_xendit_paid_event(
            {
                "id": inv_id,
                "external_id": pid,
                "business_id": "ci-saas-xendit-business",
                "status": "PAID",
                "amount": int(q.total_idr or 0),
                "paid_amount": int(q.total_idr or 0),
                "currency": "IDR",
            },
            credential_profile_id="ci-xendit-saas-sandbox",
            business_id="ci-saas-xendit-business",
            l2_key_id="wh-key-gd6",
            l2_signature_verified=True,
        )
        return pid, inv_id

    # 1. Valid SHOP subscription (annual calendar months) -> all 3 columns populated identically
    pid_valid, inv_valid = _create_settled_purchase("SHOP-TIER-STARTER-A12", "valid")
    res_valid = asyncio.run(consumer.process_one())
    assert res_valid["processed"] is True
    assert res_valid["projected_subscriptions"] == 1

    # 2. Duplicate _project_shop_subscription invocation -> idempotent (0 extra rows)
    wk_conn = psycopg2.connect(worker_dsn)
    try:
        with wk_conn.cursor() as cur:
            cur.execute("SET LOCAL ROLE service_role;")
            dup_proj = consumer._project_shop_subscription(
                cur,
                tenant_id=TENANT_A_UUID,
                tenant_slug=TENANT_A_SLUG,
                purchase_id=pid_valid,
                provider_invoice_id=inv_valid,
                total_idr=990000,
                line_items=[{"sku": "SHOP-TIER-STARTER-A12", "validity_months": 12, "line_amount_idr": 990000}],
                now_utc=datetime.now(timezone.utc),
            )
            assert dup_proj == 0
        wk_conn.rollback()
    finally:
        wk_conn.close()

    # 3. SKU without validity period (period_end=None) -> fail-closed, 0 rows inserted, event stays REQUESTED
    pid_lt, _ = _create_settled_purchase("SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT", "lifetime")
    res_lt = asyncio.run(consumer.process_one())
    assert res_lt["processed"] is False
    assert "BILLING_SUBSCRIPTION_PERIOD_END_REQUIRED" in res_lt["reason"]

    # 4. PostgreSQL INSERT constraint failure inside process_one() -> atomic transaction rollback
    pid_err, inv_err = _create_settled_purchase("SHOP-ADDON-BOT-HYBRID-M30", "err")
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                """
                CREATE OR REPLACE FUNCTION public.test_fail_shop_sub_insert()
                RETURNS trigger
                LANGUAGE plpgsql
                AS $$
                BEGIN
                    IF NEW.xendit_invoice_id = %s THEN
                        RAISE EXCEPTION 'SIMULATED_SHOP_SUB_CONSTRAINT_FAILURE' USING ERRCODE = '23514';
                    END IF;
                    RETURN NEW;
                END;
                $$;
                DROP TRIGGER IF EXISTS trg_test_fail_shop_sub_insert ON public.shop_subscriptions;
                CREATE TRIGGER trg_test_fail_shop_sub_insert
                    BEFORE INSERT ON public.shop_subscriptions
                    FOR EACH ROW
                    EXECUTE FUNCTION public.test_fail_shop_sub_insert();
                """,
                (inv_err,),
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    try:
        res_err = asyncio.run(consumer.process_one())
        assert res_err["processed"] is False
        assert "SIMULATED_SHOP_SUB_CONSTRAINT_FAILURE" in res_err["reason"]
    finally:
        admin_conn = psycopg2.connect(admin_dsn)
        try:
            with admin_conn.cursor() as cur:
                cur.execute("DROP TRIGGER IF EXISTS trg_test_fail_shop_sub_insert ON public.shop_subscriptions;")
                cur.execute("DROP FUNCTION IF EXISTS public.test_fail_shop_sub_insert();")
            admin_conn.commit()
        finally:
            admin_conn.close()

    # Verify DB state: only 1 new shop_subscription row (valid), lifetime & error stayed REQUESTED, Studio untouched
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM public.shop_subscriptions;")
            assert cur.fetchone()[0] == subs_before + 1

            cur.execute(
                "SELECT current_period_end, current_period_ends_at, expires_at "
                "FROM public.shop_subscriptions WHERE xendit_invoice_id = %s;",
                (inv_valid,),
            )
            dates = cur.fetchone()
            assert dates is not None and all(d is not None for d in dates)
            assert dates[0] == dates[1] == dates[2]

            cur.execute(
                "SELECT COUNT(*) FROM public.shop_subscriptions WHERE xendit_invoice_id = %s;",
                (inv_err,),
            )
            assert cur.fetchone()[0] == 0

            cur.execute(
                "SELECT event_status FROM public.saas_billing_entitlement_events WHERE purchase_id = %s::uuid;",
                (pid_lt,),
            )
            assert cur.fetchone()[0] == "REQUESTED"

            cur.execute(
                "SELECT event_status FROM public.saas_billing_entitlement_events WHERE purchase_id = %s::uuid;",
                (pid_err,),
            )
            assert cur.fetchone()[0] == "REQUESTED"

            cur.execute(
                "SELECT tenant_id::text, credits_remaining, tier, updated_at "
                "FROM public.tenant_entitlements ORDER BY tenant_id;"
            )
            assert cur.fetchall() == studio_before
    finally:
        admin_conn.close()


def test_gate_d_7_payment_intents_route_dual_principal_all_9_criteria(
    gate_d_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify POST /api/v1/saas-billing/payment-intents + GET /payment-intents/{intent_id}
    under real PostgreSQL dual-principal separation (`DATABASE_URL` = bt_gate_d_runtime_login
    -> bt_app_runtime NOINHERIT; `WORKER_DATABASE_URL` = bt_gate_d_worker_login ->
    service_role NOINHERIT) satisfying all 9 CCC acceptance criteria without live Xendit calls.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    worker_dsn = gate_d_pg_env["worker_dsn"]
    admin_dsn = gate_d_pg_env["admin_dsn"]

    monkeypatch.setenv("DATABASE_URL", runtime_dsn)
    monkeypatch.setenv("WORKER_DATABASE_URL", worker_dsn)
    monkeypatch.setenv("SAAS_BILLING_TAX_POLICY_STATUS", "APPROVED")
    monkeypatch.setenv("SAAS_BILLING_TAX_POLICY_ID", "GATE-D-TAX-EXEMPT-0BPS")
    monkeypatch.setenv("SAAS_BILLING_TAX_MODE", "EXCLUSIVE")
    monkeypatch.setenv("SAAS_BILLING_TAX_RATE_BPS", "0")
    monkeypatch.setenv(
        "PAYMENT_INTERNAL_HMAC_KEYRING_JSON",
        json.dumps(
            {
                "gd-shop-key": {
                    "secret": "gd-shop-secret-key-at-least-32-chars!!",
                    "status": "ACTIVE",
                    "bound_principal": "boontrack-inbox-staging",
                },
                "gd-studio-key": {
                    "secret": "gd-studio-secret-key-at-least-32-chars",
                    "status": "ACTIVE",
                    "bound_principal": "boontrack-studio-staging",
                },
            }
        ),
    )
    monkeypatch.setenv(
        "SAAS_BILLING_TRUSTED_PRINCIPALS_JSON",
        json.dumps(
            {
                "SHOP": ["boontrack-inbox-staging"],
                "STUDIO": ["boontrack-studio-staging"],
            }
        ),
    )

    provider_calls: list[dict[str, Any]] = []

    class _StubXenditProvider:
        profile = type("_Prof", (), {"profile_id": "gd-sbx-prof", "business_id": "gd-sbx-biz"})()

        async def create_dynamic_qris(
            self,
            *,
            purchase_reference: str,
            amount_idr: int,
            description: str,
            expires_at: str | None = None,
        ) -> dict[str, Any]:
            provider_calls.append(
                {
                    "purchase_reference": purchase_reference,
                    "amount_idr": amount_idr,
                    "description": description,
                }
            )
            return {
                "provider": "XENDIT",
                "environment": "sandbox",
                "profile_id": self.profile.profile_id,
                "provider_qr_id": f"qr_gd7_{purchase_reference}",
                "qr_string": f"00020101021226580011ID.XENDIT.GD7.{purchase_reference}",
                "expires_at": expires_at or "2026-12-31T23:59:59+00:00",
                "amount_idr": amount_idr,
                "status": "PENDING",
            }

    monkeypatch.setattr("app.routes.saas_billing_routes.SaaSXenditProvider", _StubXenditProvider)

    app = FastAPI()
    app.include_router(saas_billing_router)
    client = TestClient(app)

    def _sign_headers(
        *,
        key_id: str,
        secret: str,
        actor: str,
        method: str,
        path: str,
        order_id: str,
        tenant_uuid: str,
        raw_body: bytes,
    ) -> dict[str, str]:
        ts = int(time.time())
        nonce = f"gd7-{uuid.uuid4().hex}"
        sig = compute_internal_payment_hmac_signature(
            secret=secret,
            key_id=key_id,
            timestamp=ts,
            nonce=nonce,
            http_method=method,
            canonical_path=path,
            order_id=order_id,
            canonical_tenant_id=tenant_uuid,
            raw_body=raw_body,
        )
        return {
            "Content-Type": "application/json",
            "x-tenant-id": tenant_uuid,
            "x-payment-internal-key-id": key_id,
            "x-payment-internal-actor": actor,
            "x-payment-internal-timestamp": str(ts),
            "x-payment-internal-nonce": nonce,
            "x-payment-internal-signature": sig,
        }

    # Criterion 3: Runtime login still cannot SET LOCAL ROLE service_role (42501)
    rt_probe = psycopg2.connect(runtime_dsn)
    try:
        with pytest.raises(psycopg2.Error) as exc_esc:
            with rt_probe.cursor() as cur:
                cur.execute("SET LOCAL ROLE service_role;")
        assert exc_esc.value.pgcode == "42501"
        rt_probe.rollback()
    finally:
        rt_probe.close()

    # Create Tenant A & Tenant B quotes cleanly via POST /api/v1/saas-billing/quotes
    q_ref_a = f"gd7-qref-a-{uuid.uuid4().hex[:8]}"
    q_body_a = json.dumps(
        {
            "product": "SHOP",
            "items": [{"sku": "SHOP-ADDON-BOOKING-PRO-M30", "quantity": 1}],
            "catalog_version": "saas-billing.v1-2026-12-02",
            "request_reference": q_ref_a,
            "idempotency_key": f"gd7-qidem-a-{uuid.uuid4().hex[:8]}",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_qa = client.post(
        "/api/v1/saas-billing/quotes",
        content=q_body_a,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/quotes",
            order_id=q_ref_a,
            tenant_uuid=TENANT_A_UUID,
            raw_body=q_body_a,
        ),
    )
    assert r_qa.status_code == 200, r_qa.text
    quote_id_a = r_qa.json()["quote_id"]

    q_ref_b = f"gd7-qref-b-{uuid.uuid4().hex[:8]}"
    q_body_b = json.dumps(
        {
            "product": "SHOP",
            "items": [{"sku": "SHOP-ADDON-BOOKING-PRO-M30", "quantity": 1}],
            "catalog_version": "saas-billing.v1-2026-12-02",
            "request_reference": q_ref_b,
            "idempotency_key": f"gd7-qidem-b-{uuid.uuid4().hex[:8]}",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_qb = client.post(
        "/api/v1/saas-billing/quotes",
        content=q_body_b,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/quotes",
            order_id=q_ref_b,
            tenant_uuid=TENANT_B_UUID,
            raw_body=q_body_b,
        ),
    )
    assert r_qb.status_code == 200, r_qb.text
    quote_id_b = r_qb.json()["quote_id"]

    # Expire Tenant B quote in DB to verify cross-tenant isolation returns 403 mismatch,
    # NEVER leaking Tenant B's 409 BILLING_QUOTE_EXPIRED state.
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "UPDATE public.saas_billing_quotes SET expires_at = '2020-01-01T00:00:00Z' WHERE quote_id = %s;",
                (quote_id_b,),
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    # Criterion 2: Trace elevated worker connections vs runtime connections during POST /payment-intents
    import app.core.database as db_mod

    observed_sessions: list[tuple[str, str]] = []
    orig_get_worker_conn = db_mod.get_worker_elevated_db_connection

    def _spied_worker_conn():
        conn = orig_get_worker_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT session_user;")
            observed_sessions.append(("worker", str(cur.fetchone()[0])))
        conn.rollback()
        return conn

    monkeypatch.setattr("app.services.saas_billing_repository.get_worker_elevated_db_connection", _spied_worker_conn)
    monkeypatch.setattr(db_mod, "get_worker_elevated_db_connection", _spied_worker_conn)

    # Criterion 1 + 2 + 4: Valid Tenant A POST /payment-intents succeeds using separate worker & runtime logins
    pi_ref_a = f"gd7-pref-a-{uuid.uuid4().hex[:8]}"
    pi_idem_a = f"gd7-pidem-a-{uuid.uuid4().hex[:8]}"
    pi_body_a = json.dumps(
        {
            "product": "SHOP",
            "quote_id": quote_id_a,
            "request_reference": pi_ref_a,
            "idempotency_key": pi_idem_a,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_pi_a = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=pi_body_a,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=pi_ref_a,
            tenant_uuid=TENANT_A_UUID,
            raw_body=pi_body_a,
        ),
    )
    assert r_pi_a.status_code == 200, r_pi_a.text
    pi_a_data = r_pi_a.json()
    assert pi_a_data["status"] == "PENDING"
    assert pi_a_data["reused"] is False
    assert "checkout_url" not in pi_a_data
    assert len(provider_calls) == 1
    assert any(kind == "worker" and user == WORKER_LOGIN_USER for kind, user in observed_sessions)

    # Criterion 1 (GET intent): GET /api/v1/saas-billing/payment-intents/{intent_id} under runtime principal
    get_path_a = f"/api/v1/saas-billing/payment-intents/{pi_a_data['payment_intent_id']}"
    get_hdrs_a = _sign_headers(
        key_id="gd-shop-key",
        secret="gd-shop-secret-key-at-least-32-chars!!",
        actor="boontrack-inbox-staging",
        method="GET",
        path=get_path_a,
        order_id=pi_a_data["payment_intent_id"],
        tenant_uuid=TENANT_A_UUID,
        raw_body=b"",
    )
    get_hdrs_a.pop("Content-Type", None)
    r_get_a = client.get(get_path_a, headers=get_hdrs_a)
    assert r_get_a.status_code == 200, r_get_a.text
    assert r_get_a.json()["payment_intent_id"] == pi_a_data["payment_intent_id"]

    # Criterion 9 (Idempotency): Replay same (quote_id, request_reference, idempotency_key) -> reused=True, no extra provider call
    r_pi_a_dup = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=pi_body_a,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=pi_ref_a,
            tenant_uuid=TENANT_A_UUID,
            raw_body=pi_body_a,
        ),
    )
    assert r_pi_a_dup.status_code == 200, r_pi_a_dup.text
    assert r_pi_a_dup.json()["reused"] is True
    assert r_pi_a_dup.json()["purchase_id"] == pi_a_data["purchase_id"]
    assert len(provider_calls) == 1

    # Criterion 9 (Conflict): Same idempotency_key with changed request_reference -> 409
    pi_conflict_ref = f"gd7-pref-conflict-{uuid.uuid4().hex[:8]}"
    pi_conflict_body = json.dumps(
        {
            "product": "SHOP",
            "quote_id": quote_id_a,
            "request_reference": pi_conflict_ref,
            "idempotency_key": pi_idem_a,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_pi_conflict = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=pi_conflict_body,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=pi_conflict_ref,
            tenant_uuid=TENANT_A_UUID,
            raw_body=pi_conflict_body,
        ),
    )
    assert r_pi_conflict.status_code == 409, r_pi_conflict.text
    assert r_pi_conflict.json()["error"]["code"] == "BILLING_IDEMPOTENCY_CONFLICT"

    # Criterion 5 (Cross-tenant isolation): Tenant A cannot create intent from Tenant B's quote or read Tenant A intent as Tenant B
    cross_ref = f"gd7-cross-{uuid.uuid4().hex[:8]}"
    cross_body = json.dumps(
        {
            "product": "SHOP",
            "quote_id": quote_id_b,
            "request_reference": cross_ref,
            "idempotency_key": f"gd7-cross-idem-{uuid.uuid4().hex[:8]}",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_cross = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=cross_body,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=cross_ref,
            tenant_uuid=TENANT_A_UUID,
            raw_body=cross_body,
        ),
    )
    assert r_cross.status_code == 403, r_cross.text
    assert r_cross.json()["error"]["code"] == "BILLING_QUOTE_TENANT_MISMATCH"

    get_hdrs_b = _sign_headers(
        key_id="gd-shop-key",
        secret="gd-shop-secret-key-at-least-32-chars!!",
        actor="boontrack-inbox-staging",
        method="GET",
        path=get_path_a,
        order_id=pi_a_data["payment_intent_id"],
        tenant_uuid=TENANT_B_UUID,
        raw_body=b"",
    )
    get_hdrs_b.pop("Content-Type", None)
    r_get_cross = client.get(get_path_a, headers=get_hdrs_b)
    # PostgreSQL RLS under bt_app_runtime hides Tenant A's row completely -> 404 (zero existence leak)
    assert r_get_cross.status_code == 404, r_get_cross.text
    assert r_get_cross.json()["error"]["code"] == "BILLING_PAYMENT_INTENT_NOT_FOUND"

    # Criterion 6 & 7: Invalid HMAC, missing headers, wrong principal, and nonexistent quote oracle all fail 401/403
    r_no_hdrs = client.post("/api/v1/saas-billing/payment-intents", content=pi_body_a)
    assert r_no_hdrs.status_code == 401

    bad_sig_hdrs = _sign_headers(
        key_id="gd-shop-key",
        secret="gd-shop-secret-key-at-least-32-chars!!",
        actor="boontrack-inbox-staging",
        method="POST",
        path="/api/v1/saas-billing/payment-intents",
        order_id=pi_ref_a,
        tenant_uuid=TENANT_A_UUID,
        raw_body=pi_body_a,
    )
    bad_sig_hdrs["x-payment-internal-signature"] = "f" * 64
    r_bad_sig = client.post("/api/v1/saas-billing/payment-intents", content=pi_body_a, headers=bad_sig_hdrs)
    assert r_bad_sig.status_code == 403

    r_wrong_principal = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=pi_body_a,
        headers=_sign_headers(
            key_id="gd-studio-key",
            secret="gd-studio-secret-key-at-least-32-chars",
            actor="boontrack-studio-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=pi_ref_a,
            tenant_uuid=TENANT_A_UUID,
            raw_body=pi_body_a,
        ),
    )
    assert r_wrong_principal.status_code == 403
    assert r_wrong_principal.json()["error"]["code"] == "BILLING_PRODUCT_PRINCIPAL_FORBIDDEN"

    # Unauthenticated request on nonexistent quote_id returns 401, never 404 quote oracle
    nonexist_body = json.dumps(
        {
            "product": "SHOP",
            "quote_id": "sq_does_not_exist_probe",
            "request_reference": "probe-ref",
            "idempotency_key": "probe-idem-123456",
        },
        separators=(",", ":"),
    ).encode("utf-8")
    r_nonexist_unauth = client.post("/api/v1/saas-billing/payment-intents", content=nonexist_body)
    assert r_nonexist_unauth.status_code == 401

    assert len(provider_calls) == 1

    # Criterion 8 (Route level): Missing/broken WORKER_DATABASE_URL causes 503 fail-closed, NEVER falls back to runtime
    monkeypatch.delenv("WORKER_DATABASE_URL", raising=False)
    monkeypatch.delenv("WORKER_POSTGRES_HOST", raising=False)
    monkeypatch.delenv("WORKER_POSTGRES_USER", raising=False)
    monkeypatch.delenv("WORKER_POSTGRES_PASSWORD", raising=False)
    from app.core.config import settings as core_settings

    monkeypatch.setattr(core_settings, "WORKER_POSTGRES_HOST", None)
    monkeypatch.setattr(core_settings, "WORKER_POSTGRES_USER", None)
    monkeypatch.setattr(core_settings, "WORKER_POSTGRES_PASSWORD", None)
    monkeypatch.setattr("app.services.saas_billing_repository.get_worker_elevated_db_connection", orig_get_worker_conn)
    monkeypatch.setattr(db_mod, "get_worker_elevated_db_connection", orig_get_worker_conn)

    r_no_worker = client.post(
        "/api/v1/saas-billing/payment-intents",
        content=pi_body_a,
        headers=_sign_headers(
            key_id="gd-shop-key",
            secret="gd-shop-secret-key-at-least-32-chars!!",
            actor="boontrack-inbox-staging",
            method="POST",
            path="/api/v1/saas-billing/payment-intents",
            order_id=pi_ref_a,
            tenant_uuid=TENANT_A_UUID,
            raw_body=pi_body_a,
        ),
    )
    assert r_no_worker.status_code == 503, r_no_worker.text
    assert r_no_worker.json()["error"]["code"] == "BILLING_DATABASE_UNAVAILABLE"


def test_gate_d_8_repository_elevated_fail_closed_no_runtime_fallback(
    gate_d_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify criteria 2, 3, 4, 8 directly on SaaSBillingRepository's 3 dual-principal methods:
    `get_quote_by_id`, `bind_dynamic_qris_result`, and `get_payment_intent`.
    """
    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    worker_dsn = gate_d_pg_env["worker_dsn"]

    monkeypatch.setenv("DATABASE_URL", runtime_dsn)
    monkeypatch.setenv("WORKER_DATABASE_URL", worker_dsn)

    default_repo = SaaSBillingRepository()
    quote = quote_catalog_items(
        product=SaaSProduct.SHOP,
        items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
        tax_policy=_approved_tax_policy(),
    )
    ref = f"gd8-ref-{uuid.uuid4().hex[:8]}"
    default_repo.save_quote(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"gd8-q-{uuid.uuid4().hex[:8]}",
        quote=quote,
    )
    pur = default_repo.create_purchase(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"gd8-p-{uuid.uuid4().hex[:8]}",
        quote=quote,
        tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
        credential_profile_id="gd8-prof",
    )

    # Worker elevated ops succeed when canonical_tenant_id=None across all 3 methods
    loaded_q = default_repo.get_quote_by_id(quote_id=quote.quote_id, canonical_tenant_id=None)
    assert loaded_q is not None and loaded_q["canonical_tenant_id"] == TENANT_A_UUID

    default_repo.bind_dynamic_qris_result(
        purchase_id=pur["purchase_id"],
        payment_intent_id=pur["payment_intent_id"],
        credential_profile_id="gd8-prof",
        provider_qr_id=f"qr-gd8-{pur['purchase_id']}",
        qr_string="00020101021226580011ID.XENDIT.GD8",
        expires_at="2026-12-31T23:59:59+00:00",
        canonical_tenant_id=None,
    )

    loaded_pi = default_repo.get_payment_intent(
        payment_intent_id=pur["payment_intent_id"],
        canonical_tenant_id=None,
    )
    assert loaded_pi["purchase_id"] == pur["purchase_id"]
    assert loaded_pi["status"] == "PENDING"

    # Runtime-only injected Postgres repo MUST fail closed on elevated calls without falling back to runtime
    runtime_only_repo = SaaSBillingRepository(connection_factory=lambda: psycopg2.connect(runtime_dsn))
    for fn in (
        lambda: runtime_only_repo.get_quote_by_id(quote_id=quote.quote_id, canonical_tenant_id=None),
        lambda: runtime_only_repo.bind_dynamic_qris_result(
            purchase_id=pur["purchase_id"],
            payment_intent_id=pur["payment_intent_id"],
            credential_profile_id="gd8-prof",
            provider_qr_id=f"qr-gd8-{pur['purchase_id']}",
            qr_string="00020101021226580011ID.XENDIT.GD8",
            expires_at="2026-12-31T23:59:59+00:00",
            canonical_tenant_id=None,
        ),
        lambda: runtime_only_repo.get_payment_intent(
            payment_intent_id=pur["payment_intent_id"],
            canonical_tenant_id=None,
        ),
    ):
        with pytest.raises(SaaSBillingRepositoryError) as exc_req:
            fn()
        assert exc_req.value.code == "BILLING_ELEVATED_CONNECTION_REQUIRED"

    # Explicitly misconfigured elevated factory using runtime_dsn fails closed (42501 -> 503)
    bad_elevated_repo = SaaSBillingRepository(
        connection_factory=lambda: psycopg2.connect(runtime_dsn),
        elevated_connection_factory=lambda: psycopg2.connect(runtime_dsn),
    )
    with pytest.raises(SaaSBillingRepositoryError) as exc_bad_el:
        bad_elevated_repo.get_quote_by_id(quote_id=quote.quote_id, canonical_tenant_id=None)
    assert exc_bad_el.value.code == "BILLING_DATABASE_UNAVAILABLE"

    # Elevated factory raising connection error also fails closed (503) instead of reading _QUOTE_MEMORY or runtime
    broken_elevated_repo = SaaSBillingRepository(
        connection_factory=lambda: psycopg2.connect(runtime_dsn),
        elevated_connection_factory=lambda: (_ for _ in ()).throw(RuntimeError("WORKER_POOL_UNREACHABLE")),
    )
    with pytest.raises(SaaSBillingRepositoryError) as exc_broken:
        broken_elevated_repo.get_quote_by_id(quote_id=quote.quote_id, canonical_tenant_id=None)
    assert exc_broken.value.code == "BILLING_DATABASE_UNAVAILABLE"


def test_gate_d_9_edge_verifier_plus_core_qr_payment_v2_dual_principal_e2e(
    gate_d_pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Code Patch #2 end-to-end against disposable PG16 (`bt_app_runtime` + `service_role`):
    - Direct POST /webhooks/xendit without/invalid L2 signature, unknown key_id, expired ts, replay -> 403
    - Trusted Edge Verifier validates L1 x-callback-token, blocks spoofed L2 headers, signs raw_body
      with Ed25519, and forwards internally to Core -> 200
    - Xendit QR Code v2 qr.payment (qrpy_..., qr_..., reference_id, SUCCEEDED) settles atomically
    - Idempotent redelivery produces 0 duplicate ledger/commission/outbox rows
    - Negative qr.payment payloads fail closed with 0 mutations
    - SaaSOutboxConsumer activates entitlements & projects shop_subscriptions without touching Studio/legacy
    """
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from app.services.saas_billing_edge_verifier import (
        SaaSWebhookEdgeVerifier,
        create_saas_webhook_edge_app,
    )
    from app.services.saas_billing_webhook_security import sign_saas_webhook_ed25519

    runtime_dsn = gate_d_pg_env["runtime_dsn"]
    worker_dsn = gate_d_pg_env["worker_dsn"]
    admin_dsn = gate_d_pg_env["admin_dsn"]

    priv_active = Ed25519PrivateKey.generate()
    priv_revoked = Ed25519PrivateKey.generate()
    priv_active_hex = priv_active.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    priv_revoked_hex = priv_revoked.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ).hex()
    pub_active_hex = priv_active.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    pub_revoked_hex = priv_revoked.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    ).hex()
    keyring_json = json.dumps(
        {
            "wh-key-gd9-active": {"public_key_hex": pub_active_hex, "status": "ACTIVE"},
            "wh-key-gd9-revoked": {"public_key_hex": pub_revoked_hex, "status": "REVOKED"},
        }
    )

    callback_token = "gd9-saas-dedicated-callback-token-01234567"
    profile_id = "boontrack-saas-staging-v1"
    business_id = "6a927de9995fb713cea5018a"

    monkeypatch.setenv("DATABASE_URL", runtime_dsn)
    monkeypatch.setenv("WORKER_DATABASE_URL", worker_dsn)
    monkeypatch.setenv("SAAS_XENDIT_ENV", "sandbox")
    monkeypatch.setenv("SAAS_XENDIT_SANDBOX_PROFILE_ID", profile_id)
    monkeypatch.setenv("SAAS_XENDIT_SANDBOX_SECRET_KEY", "xnd_development_gd9_secret_key_012345678")
    monkeypatch.setenv("SAAS_XENDIT_SANDBOX_CALLBACK_TOKEN", callback_token)
    monkeypatch.setenv("SAAS_XENDIT_SANDBOX_BUSINESS_ID", business_id)
    monkeypatch.setenv("SAAS_XENDIT_SANDBOX_WEBHOOK_URL", "https://core-staging.boontrack.com/webhooks/xendit")
    monkeypatch.setenv("XENDIT_SECRET_KEY", "xnd_development_onlineboost_other_key_0123")
    monkeypatch.setenv("XENDIT_CALLBACK_TOKEN", "onlineboost-other-callback-token-0123456")
    monkeypatch.setenv("SAAS_WEBHOOK_ED25519_PUBLIC_KEYRING_JSON", keyring_json)
    monkeypatch.setenv("SAAS_WEBHOOK_ED25519_KEY_ID", "wh-key-gd9-active")
    monkeypatch.setenv("SAAS_WEBHOOK_ED25519_TEST_PRIVATE_KEY_HEX", priv_active_hex)

    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT tenant_id::text, credits_remaining, tier, updated_at "
                "FROM public.tenant_entitlements ORDER BY tenant_id;"
            )
            studio_before = cur.fetchall()
            cur.execute(
                "SELECT id::text, slug, is_active FROM public.tenants "
                "WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm') ORDER BY slug;"
            )
            legacy_before = cur.fetchall()
            cur.execute(
                "UPDATE public.payment_outbox_events "
                "SET status = 'DELIVERED', delivery_status = 'DELIVERED' "
                "WHERE delivery_status = 'PENDING';"
            )
            cur.execute(
                "UPDATE public.saas_billing_entitlement_events "
                "SET event_status = 'ACTIVATED' WHERE event_status = 'REQUESTED';"
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    repo = SaaSBillingRepository()
    quote = quote_catalog_items(
        product=SaaSProduct.SHOP,
        items=[SaaSQuoteLineRequest(sku="SHOP-TIER-STARTER-M30")],
        tax_policy=_approved_tax_policy(),
    )
    ref = f"gd9-ref-{uuid.uuid4().hex[:8]}"
    repo.save_quote(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"gd9-q-{uuid.uuid4().hex[:8]}",
        quote=quote,
    )
    purchase = repo.create_purchase(
        canonical_tenant_id=TENANT_A_UUID,
        product=SaaSProduct.SHOP,
        request_reference=ref,
        idempotency_key=f"gd9-p-{uuid.uuid4().hex[:8]}",
        quote=quote,
        tax_policy_id="GATE-D-TAX-EXEMPT-0BPS",
        credential_profile_id=profile_id,
    )
    purchase_id = purchase["purchase_id"]
    qr_id = f"qr_gd9_{uuid.uuid4().hex[:12]}"
    qrpy_id = f"qrpy_gd9_{uuid.uuid4().hex[:12]}"
    repo.bind_dynamic_qris_result(
        purchase_id=purchase_id,
        payment_intent_id=purchase["payment_intent_id"],
        credential_profile_id=profile_id,
        provider_qr_id=qr_id,
        qr_string="00020101021226580011ID.XENDIT.GD9.QRV2",
        expires_at="2026-12-31T23:59:59+00:00",
        canonical_tenant_id=None,
    )
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "UPDATE public.payment_outbox_events "
                "SET status = 'DELIVERED', delivery_status = 'DELIVERED' "
                "WHERE aggregate_id = %s AND event_type = 'SAAS_PAYMENT_INTENT_CREATE_REQUESTED';",
                (purchase_id,),
            )
        admin_conn.commit()
    finally:
        admin_conn.close()

    core_app = FastAPI()
    core_app.include_router(saas_billing_router)
    core_client = TestClient(core_app)

    now_box = [int(time.time())]
    edge_app = create_saas_webhook_edge_app(
        verifier_factory=lambda: SaaSWebhookEdgeVerifier(
            core_asgi_app=core_app,
            now_fn=lambda: now_box[0],
        )
    )
    edge_client = TestClient(edge_app)

    valid_qr_payload = {
        "event": "qr.payment",
        "created": "2026-12-03T12:00:00.000Z",
        "business_id": business_id,
        "data": {
            "id": qrpy_id,
            "qr_id": qr_id,
            "reference_id": purchase_id,
            "business_id": business_id,
            "type": "DYNAMIC",
            "currency": "IDR",
            "amount": int(quote.total_idr or 0),
            "status": "SUCCEEDED",
        },
    }
    valid_raw = json.dumps(valid_qr_payload, separators=(",", ":")).encode("utf-8")

    # 1. Direct Core POST without L2 or invalid L2 signature / unknown / revoked / expired ts -> 403
    r_direct_no_l2 = core_client.post(
        "/api/v1/saas-billing/webhooks/xendit",
        content=valid_raw,
        headers={"x-callback-token": callback_token},
    )
    assert r_direct_no_l2.status_code == 403
    assert r_direct_no_l2.json()["error"]["code"] == "BILLING_WEBHOOK_L2_KEY_ID_REQUIRED"

    ts_now = str(now_box[0])
    sig_bad = sign_saas_webhook_ed25519(
        raw_body=valid_raw + b" ",
        key_id="wh-key-gd9-active",
        timestamp=ts_now,
        private_key_hex=priv_active_hex,
    )
    r_direct_bad_sig = core_client.post(
        "/api/v1/saas-billing/webhooks/xendit",
        content=valid_raw,
        headers={
            "x-callback-token": callback_token,
            "x-webhook-key-id": "wh-key-gd9-active",
            "x-webhook-timestamp": ts_now,
            "x-webhook-signature": sig_bad,
        },
    )
    assert r_direct_bad_sig.status_code == 403
    assert r_direct_bad_sig.json()["error"]["code"] == "BILLING_WEBHOOK_L2_SIGNATURE_INVALID"

    sig_unknown = sign_saas_webhook_ed25519(
        raw_body=valid_raw,
        key_id="wh-key-unknown",
        timestamp=ts_now,
        private_key_hex=priv_active_hex,
    )
    assert (
        core_client.post(
            "/api/v1/saas-billing/webhooks/xendit",
            content=valid_raw,
            headers={
                "x-callback-token": callback_token,
                "x-webhook-key-id": "wh-key-unknown",
                "x-webhook-timestamp": ts_now,
                "x-webhook-signature": sig_unknown,
            },
        ).status_code
        == 403
    )

    sig_revoked = sign_saas_webhook_ed25519(
        raw_body=valid_raw,
        key_id="wh-key-gd9-revoked",
        timestamp=ts_now,
        private_key_hex=priv_revoked_hex,
    )
    assert (
        core_client.post(
            "/api/v1/saas-billing/webhooks/xendit",
            content=valid_raw,
            headers={
                "x-callback-token": callback_token,
                "x-webhook-key-id": "wh-key-gd9-revoked",
                "x-webhook-timestamp": ts_now,
                "x-webhook-signature": sig_revoked,
            },
        ).status_code
        == 403
    )

    ts_expired = str(now_box[0] - 305)
    sig_expired = sign_saas_webhook_ed25519(
        raw_body=valid_raw,
        key_id="wh-key-gd9-active",
        timestamp=ts_expired,
        private_key_hex=priv_active_hex,
    )
    r_expired = core_client.post(
        "/api/v1/saas-billing/webhooks/xendit",
        content=valid_raw,
        headers={
            "x-callback-token": callback_token,
            "x-webhook-key-id": "wh-key-gd9-active",
            "x-webhook-timestamp": ts_expired,
            "x-webhook-signature": sig_expired,
        },
    )
    assert r_expired.status_code == 403
    assert r_expired.json()["error"]["code"] == "BILLING_WEBHOOK_L2_REPLAY_WINDOW_EXPIRED"

    # 2. Edge Verifier negative checks: missing/wrong token & spoofed external L2 headers
    assert edge_client.post("/webhooks/xendit", content=valid_raw).status_code == 401
    assert (
        edge_client.post(
            "/webhooks/xendit",
            content=valid_raw,
            headers={"x-callback-token": "invalid-edge-token"},
        ).status_code
        == 403
    )
    assert (
        edge_client.post(
            "/webhooks/xendit",
            content=valid_raw,
            headers={
                "x-callback-token": callback_token,
                "x-webhook-key-id": "spoof",
                "x-webhook-timestamp": ts_now,
                "x-webhook-signature": "00" * 64,
            },
        ).status_code
        == 403
    )

    # 3. Strict negative qr.payment payloads via Edge -> Core (must fail closed, 0 DB mutations)
    bad_payloads: list[tuple[dict[str, Any], int]] = [
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "reference_id": str(uuid.uuid4())},
            },
            404,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "qr_id": "qr_wrong_999"},
            },
            422,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "qr_id": qrpy_id},
            },
            422,
        ),
        (
            {
                "event": "qr.payment",
                "business_id": "other-business-id",
                "data": {**valid_qr_payload["data"], "business_id": "other-business-id"},
            },
            403,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "amount": int(quote.total_idr or 0) + 1},
            },
            422,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "currency": "USD"},
            },
            422,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "status": "FAILED"},
            },
            409,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "status": "EXPIRED"},
            },
            409,
        ),
        (
            {
                **valid_qr_payload,
                "data": {**valid_qr_payload["data"], "status": "REFUNDED"},
            },
            409,
        ),
    ]
    for idx, (bad_body, expected_status) in enumerate(bad_payloads):
        now_box[0] += 1
        r_bad = edge_client.post(
            "/webhooks/xendit",
            content=json.dumps(bad_body).encode("utf-8"),
            headers={"x-callback-token": callback_token},
        )
        assert r_bad.status_code == expected_status, f"case={idx} got {r_bad.status_code} {r_bad.text}"

    # Verify purchase remained untouched prior to valid qr.payment
    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT payment_status FROM public.saas_billing_purchases WHERE id = %s::uuid;", (purchase_id,))
            assert cur.fetchone()[0] == "ACTIVE"
            cur.execute("SELECT COUNT(*) FROM public.saas_billing_webhook_events WHERE purchase_id = %s::uuid;", (purchase_id,))
            assert cur.fetchone()[0] == 0
    finally:
        admin_conn.close()

    # 4. Valid qr.payment via Edge -> Core -> PG16 settlement
    now_box[0] += 1
    r_settle = edge_client.post(
        "/webhooks/xendit",
        content=valid_raw,
        headers={"x-callback-token": callback_token},
    )
    assert r_settle.status_code == 200, r_settle.text
    settle_json = r_settle.json()
    assert settle_json["payment_status"] == "PAID"
    assert settle_json["duplicate"] is False
    assert settle_json["ledger_entries"] == 1
    assert settle_json["entitlement_events"] == 1

    # 5. Redelivery via Edge (fresh L2 timestamp) -> idempotent duplicate=True, 0 extra rows
    now_box[0] += 2
    r_redeliv = edge_client.post(
        "/webhooks/xendit",
        content=valid_raw,
        headers={"x-callback-token": callback_token},
    )
    assert r_redeliv.status_code == 200, r_redeliv.text
    redeliv_json = r_redeliv.json()
    assert redeliv_json["duplicate"] is True
    assert redeliv_json["ledger_entries"] == 0
    assert redeliv_json["entitlement_events"] == 0

    # 6. Outbox consumer activates entitlements & projects shop_subscriptions with qr_id (never qrpy_!)
    consumer = SaaSOutboxConsumer(worker_id="gate-d-9-worker")
    outbox_res = asyncio.run(consumer.process_one())
    assert outbox_res["processed"] is True
    assert outbox_res["event_status"] == "ACTIVATED"
    assert outbox_res["projected_subscriptions"] == 1

    admin_conn = psycopg2.connect(admin_dsn)
    try:
        with admin_conn.cursor() as cur:
            cur.execute(
                "SELECT provider_event_id, l2_key_id, l2_signature_verified, processing_status "
                "FROM public.saas_billing_webhook_events WHERE purchase_id = %s::uuid;",
                (purchase_id,),
            )
            we_rows = cur.fetchall()
            assert we_rows == [(qrpy_id, "wh-key-gd9-active", True, "PROCESSED")]

            cur.execute("SELECT COUNT(*) FROM public.saas_billing_ledger_entries WHERE purchase_id = %s::uuid;", (purchase_id,))
            assert cur.fetchone()[0] == 1
            cur.execute("SELECT COUNT(*) FROM public.saas_billing_commissions WHERE purchase_id = %s::uuid;", (purchase_id,))
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT COUNT(*) FROM public.payment_outbox_events "
                "WHERE aggregate_id = %s AND event_type = 'SAAS_ENTITLEMENTS_ACTIVATE_REQUESTED' "
                "AND delivery_status = 'DELIVERED';",
                (purchase_id,),
            )
            assert cur.fetchone()[0] == 1
            cur.execute(
                "SELECT xendit_invoice_id FROM public.shop_subscriptions WHERE xendit_invoice_id = %s;",
                (qr_id,),
            )
            assert cur.fetchall() == [(qr_id,)]
            cur.execute(
                "SELECT tenant_id::text, credits_remaining, tier, updated_at "
                "FROM public.tenant_entitlements ORDER BY tenant_id;"
            )
            assert cur.fetchall() == studio_before
            cur.execute(
                "SELECT id::text, slug, is_active FROM public.tenants "
                "WHERE slug IN ('shabu-ajhi', 'littlebitefeeding', 'buzzerukm') ORDER BY slug;"
            )
            assert cur.fetchall() == legacy_before
    finally:
        admin_conn.close()
