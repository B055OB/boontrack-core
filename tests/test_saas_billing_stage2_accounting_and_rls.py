"""Stage 2 SaaS Billing Accounting, Suspense, Transaction Atomicity & RLS Tests.

Executed against disposable PostgreSQL 15 and PostgreSQL 17.6 in CI.
Covers CTO acceptance criteria 1-8, 10 (schema/SQL separation), and 11 (migration idempotency).
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Tuple

import psycopg2
from psycopg2 import errors as pg_errors
from psycopg2.extras import RealDictCursor
import pytest

from app.core.security.test_isolation_guard import (
    assert_disposable_postgres_target,
    verify_connected_postgres_is_disposable,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATION_038_PATH = REPO_ROOT / "migrations" / "038_saas_billing_stage2_accounting_and_rls.sql"


def _connect_disposable_pg():
    dsn = os.getenv("DATABASE_URL", "").strip()
    if dsn:
        assert_disposable_postgres_target(dsn=dsn, allow_if_unconfigured=False)
        conn = psycopg2.connect(dsn, connect_timeout=5)
    else:
        host = os.getenv("POSTGRES_HOST", "127.0.0.1")
        port = os.getenv("POSTGRES_PORT", "5432")
        dbname = os.getenv("POSTGRES_DB", "test_boontrack")
        user = os.getenv("POSTGRES_USER", "test_user")
        password = os.getenv("POSTGRES_PASSWORD", "test_password")
        assert_disposable_postgres_target(
            host=host, port=port, dbname=dbname, user=user, allow_if_unconfigured=False
        )
        conn = psycopg2.connect(
            host=host, port=port, dbname=dbname, user=user, password=password, connect_timeout=5
        )
    verify_connected_postgres_is_disposable(conn)
    return conn


@pytest.fixture()
def pg_conn():
    conn = _connect_disposable_pg()
    conn.autocommit = False
    try:
        yield conn
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        conn.close()


def _seed_tenant(cur, suffix: str, metadata: Dict[str, Any] | None = None) -> Tuple[str, str]:
    tenant_id = str(uuid.uuid4())
    slug = f"s2-t-{suffix}"
    cur.execute(
        """
        INSERT INTO public.tenants (
            id, name, slug, tier, status, is_active, subscription_tier,
            subscription_status, metadata
        )
        VALUES (%s, %s, %s, 'FREE'::public.tenant_tier_enum, 'ACTIVE', TRUE, 'FREE', 'TRIAL', %s::jsonb);
        """,
        (tenant_id, f"Stage2 Tenant {suffix}", slug, json.dumps(metadata or {})),
    )
    return tenant_id, slug


def _seed_invoice(
    cur,
    tenant_id: str,
    tenant_slug: str,
    *,
    invoice_id: str,
    status: str = "PENDING",
    purchase_type: str = "TIER",
    target_sku: str = "PRO_SCALE",
    amount: int = 299000,
    duration_months: int = 1,
    created_at: datetime | None = None,
    metadata: Dict[str, Any] | None = None,
) -> Tuple[str, str]:
    ext_id = f"ext-{invoice_id}"
    created = created_at or datetime.now(timezone.utc)
    cur.execute(
        """
        INSERT INTO public.saas_billing_invoices (
            invoice_id, xendit_external_id, tenant_id, tenant_slug,
            purchase_type, target_sku, duration_months,
            gross_amount, ssot_amount_idr, proration_credit_idr, unique_code,
            invoice_amount, payable_amount_idr, currency, status, metadata, created_at
        )
        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, 0, 0,
            %s, %s, 'IDR', %s, %s::jsonb, %s
        );
        """,
        (
            invoice_id,
            ext_id,
            tenant_id,
            tenant_slug,
            purchase_type,
            target_sku,
            duration_months,
            amount,
            amount,
            amount,
            amount,
            status,
            json.dumps(metadata or {}),
            created,
        ),
    )
    return invoice_id, ext_id


def _call_settle(
    cur,
    *,
    event_id: str,
    invoice_lookup_id: str,
    xendit_invoice_id: str,
    event_status: str = "PAID",
    paid_amount: int | None = 299000,
    currency: str = "IDR",
    event_timestamp: datetime | None = None,
    payload_digest: str = "sha256:test",
    tenant_id: str | None = None,
    tenant_slug: str | None = None,
) -> Dict[str, Any]:
    cur.execute(
        """
        SELECT public.fn_settle_saas_billing_webhook(
            %s, %s, %s, %s, %s, %s, %s, %s, %s::uuid, %s
        ) AS res;
        """,
        (
            event_id,
            invoice_lookup_id,
            xendit_invoice_id,
            event_status,
            paid_amount,
            currency,
            event_timestamp or datetime.now(timezone.utc),
            payload_digest,
            tenant_id,
            tenant_slug,
        ),
    )
    row = cur.fetchone()
    return row["res"]


def test_01_migration_038_idempotency_constraints_and_execute_grants(pg_conn):
    sql = MIGRATION_038_PATH.read_text(encoding="utf-8")
    with pg_conn.cursor() as cur:
        cur.execute(sql)
        cur.execute(sql)

        # reconciliation_status column exists + CHECK constraint present
        cur.execute(
            """
            SELECT pg_get_constraintdef(oid)
            FROM pg_constraint
            WHERE conname = 'chk_saas_billing_invoices_reconciliation_status'
              AND conrelid = 'public.saas_billing_invoices'::regclass;
            """
        )
        recon_chk = cur.fetchone()
        assert recon_chk is not None
        for allowed in ("RECONCILIATION_REQUIRED", "REFUND_PENDING", "REFUNDED", "MANUALLY_APPLIED"):
            assert allowed in recon_chk[0]

        # Partial unique indexes preserved & added
        cur.execute(
            """
            SELECT indexname, indexdef
            FROM pg_indexes
            WHERE schemaname = 'public'
              AND tablename = 'financial_ledger'
              AND indexname IN (
                  'uq_financial_ledger_order_credit',
                  'uq_financial_ledger_order_late_suspense'
              );
            """
        )
        idx_map = dict(cur.fetchall())
        assert "uq_financial_ledger_order_credit" in idx_map
        assert "uq_financial_ledger_order_late_suspense" in idx_map
        assert "LATE_PAYMENT_SUSPENSE" in idx_map["uq_financial_ledger_order_late_suspense"]

        # Function execute privileges: service_role YES; PUBLIC, anon, authenticated, boontrack_inbox_runtime NO
        fn_sig = (
            "public.fn_settle_saas_billing_webhook("
            "text, text, text, text, bigint, text, timestamp with time zone, text, uuid, text)"
        )
        cur.execute("SELECT has_function_privilege('service_role', %s, 'EXECUTE');", (fn_sig,))
        assert cur.fetchone()[0] is True
        for denied_role in ("anon", "authenticated", "boontrack_inbox_runtime"):
            cur.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE');", (denied_role, fn_sig))
            assert cur.fetchone()[0] is False, f"{denied_role} must not EXECUTE fn_settle_saas_billing_webhook"

        cur.execute(
            """
            SELECT proacl::text
            FROM pg_proc p
            JOIN pg_namespace n ON n.oid = p.pronamespace
            WHERE n.nspname = 'public' AND p.proname = 'fn_settle_saas_billing_webhook';
            """
        )
        proacl = cur.fetchone()[0] or ""
        assert proacl and "{=" not in proacl and ",=" not in proacl, f"PUBLIC must not have EXECUTE: {proacl}"
    pg_conn.rollback()


@pytest.mark.parametrize("terminal_status", ["EXPIRED", "FAILED", "VOID"])
def test_02_terminal_late_payment_posts_suspense_without_activation(pg_conn, terminal_status):
    suffix = uuid.uuid4().hex[:8]
    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        tenant_id, slug = _seed_tenant(cur, suffix)
        inv_id, ext_id = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-term-{suffix}", status=terminal_status, amount=299000
        )

        res = _call_settle(
            cur,
            event_id=f"evt-term-{suffix}",
            invoice_lookup_id=ext_id,
            xendit_invoice_id=f"xnd-{suffix}",
            event_status="PAID",
            paid_amount=299000,
            currency="IDR",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res["success"] is True
        assert res["status_code"] == 200
        assert res["outcome"] == "LATE_PAYMENT_NEEDS_RECONCILIATION"
        assert res["reconciliation_required"] is True
        assert res["reconciliation_status"] == "RECONCILIATION_REQUIRED"
        assert res["ledger_transaction_type"] == "LATE_PAYMENT_SUSPENSE"
        assert res["invoice"]["status"] == terminal_status
        assert res["invoice"]["reconciliation_status"] == "RECONCILIATION_REQUIRED"

        # Exactly 1 LATE_PAYMENT_SUSPENSE row and 0 PAYMENT_CREDIT rows
        cur.execute(
            "SELECT * FROM public.financial_ledger WHERE order_id = %s;",
            (f"SAAS:{inv_id}",),
        )
        ledger_rows = cur.fetchall()
        assert len(ledger_rows) == 1
        row = ledger_rows[0]
        assert row["transaction_type"] == "LATE_PAYMENT_SUSPENSE"
        assert row["status"] == "RECONCILIATION_REQUIRED"
        assert row["gross_amount"] == 299000
        assert row["fee_amount"] == 0
        assert row["net_amount"] == 299000
        assert row["currency"] == "IDR"
        assert row["tenant_id"] == tenant_id
        meta = row["metadata"]
        assert meta["billing_domain"] == "SAAS_BILLING"
        assert meta["reconciliation_required"] is True
        assert meta["fee_reconciliation_status"] == "PENDING_PROVIDER_STATEMENT"
        assert meta["suspense_reason"] == "LATE_PAYMENT_AFTER_TERMINAL_STATUS"
        assert meta["terminal_invoice_status"] == terminal_status
        assert meta["invoice_id"] == inv_id
        assert meta["external_id"] == ext_id

        # Zero activation side effects
        for tbl in ("shop_subscriptions", "tenant_entitlements"):
            cur.execute(f"SELECT count(*) AS c FROM public.{tbl} WHERE tenant_id = %s;", (tenant_id,))
            assert cur.fetchone()["c"] == 0
        cur.execute("SELECT count(*) AS c FROM public.tenant_addons WHERE tenant_id = %s;", (slug,))
        assert cur.fetchone()["c"] == 0
        cur.execute("SELECT subscription_tier, subscription_status FROM public.tenants WHERE id = %s;", (tenant_id,))
        t_row = cur.fetchone()
        assert t_row["subscription_tier"] == "FREE"
        assert t_row["subscription_status"] == "TRIAL"

        # Webhook idempotency: same event_id and new event_id both keep exactly 1 suspense row
        dup_same = _call_settle(
            cur,
            event_id=f"evt-term-{suffix}",
            invoice_lookup_id=ext_id,
            xendit_invoice_id=f"xnd-{suffix}",
            event_status="PAID",
            paid_amount=299000,
            currency="IDR",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert dup_same["outcome"] == "DUPLICATE_EVENT_IDEMPOTENT"

        dup_diff = _call_settle(
            cur,
            event_id=f"evt-term-diff-{suffix}",
            invoice_lookup_id=ext_id,
            xendit_invoice_id=f"xnd-{suffix}",
            event_status="PAID",
            paid_amount=299000,
            currency="IDR",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert dup_diff["outcome"] == "LATE_PAYMENT_NEEDS_RECONCILIATION"
        cur.execute(
            "SELECT count(*) AS c FROM public.financial_ledger WHERE order_id = %s AND transaction_type = 'LATE_PAYMENT_SUSPENSE';",
            (f"SAAS:{inv_id}",),
        )
        assert cur.fetchone()["c"] == 1
    pg_conn.rollback()


def test_03_void_non_paid_and_terminal_currency_underpayment_guards(pg_conn):
    suffix = uuid.uuid4().hex[:8]
    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        tenant_id, slug = _seed_tenant(cur, suffix)
        void_inv, void_ext = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-void-np-{suffix}", status="VOID", amount=299000
        )
        res_void = _call_settle(
            cur,
            event_id=f"evt-void-np-{suffix}",
            invoice_lookup_id=void_ext,
            xendit_invoice_id=f"xnd-vnp-{suffix}",
            event_status="PENDING",
            paid_amount=0,
            currency="IDR",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res_void["success"] is False
        assert res_void["status_code"] == 409
        assert res_void["outcome"] == "INVOICE_VOIDED"

        # Wrong currency on EXPIRED terminal invoice rejected with 0 suspense rows
        exp_inv, exp_ext = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-exp-cur-{suffix}", status="EXPIRED", amount=299000
        )
        res_cur = _call_settle(
            cur,
            event_id=f"evt-exp-cur-{suffix}",
            invoice_lookup_id=exp_ext,
            xendit_invoice_id=f"xnd-cur-{suffix}",
            event_status="PAID",
            paid_amount=299000,
            currency="USD",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res_cur["status_code"] == 400
        assert res_cur["outcome"] == "INVALID_CURRENCY"

        # Underpayment on FAILED terminal invoice rejected with 0 suspense rows
        fail_inv, fail_ext = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-fail-up-{suffix}", status="FAILED", amount=299000
        )
        res_up = _call_settle(
            cur,
            event_id=f"evt-fail-up-{suffix}",
            invoice_lookup_id=fail_ext,
            xendit_invoice_id=f"xnd-up-{suffix}",
            event_status="PAID",
            paid_amount=100000,
            currency="IDR",
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res_up["status_code"] == 400
        assert res_up["outcome"] == "UNDERPAYMENT_REJECTED"

        for inv in (void_inv, exp_inv, fail_inv):
            cur.execute("SELECT count(*) AS c FROM public.financial_ledger WHERE order_id = %s;", (f"SAAS:{inv}",))
            assert cur.fetchone()["c"] == 0
    pg_conn.rollback()


def test_04_stale_out_of_order_invoice_posts_suspense_and_no_regression(pg_conn):
    suffix = uuid.uuid4().hex[:8]
    now = datetime.now(timezone.utc)
    older_ts = now - timedelta(days=2)
    newer_ts = now - timedelta(hours=2)

    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        tenant_id, slug = _seed_tenant(cur, suffix)
        # Settle newer invoice first (PRO_SCALE)
        newer_inv, newer_ext = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-new-{suffix}", target_sku="PRO_SCALE", amount=299000, created_at=newer_ts
        )
        res_new = _call_settle(
            cur,
            event_id=f"evt-new-{suffix}",
            invoice_lookup_id=newer_ext,
            xendit_invoice_id=f"xnd-new-{suffix}",
            paid_amount=299000,
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res_new["outcome"] == "SETTLED_AND_ACTIVATED"

        # Now deliver older non-renewal STARTER invoice late
        stale_inv, stale_ext = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-old-{suffix}", target_sku="STARTER", amount=99000, created_at=older_ts
        )
        res_stale = _call_settle(
            cur,
            event_id=f"evt-old-{suffix}",
            invoice_lookup_id=stale_ext,
            xendit_invoice_id=f"xnd-old-{suffix}",
            paid_amount=99000,
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res_stale["success"] is True
        assert res_stale["status_code"] == 200
        assert res_stale["outcome"] == "OUT_OF_ORDER_STALE_INVOICE_NO_REGRESSION"
        assert res_stale["ignored_out_of_order"] is True
        assert res_stale["reconciliation_required"] is True
        assert res_stale["reconciliation_status"] == "RECONCILIATION_REQUIRED"
        assert res_stale["ledger_transaction_type"] == "LATE_PAYMENT_SUSPENSE"

        # Subscription & entitlement stayed PRO_SCALE (no regression)
        cur.execute("SELECT tier::text AS t FROM public.shop_subscriptions WHERE tenant_id = %s AND status = 'ACTIVE';", (tenant_id,))
        assert cur.fetchone()["t"] == "PRO_SCALE"
        cur.execute("SELECT tier FROM public.tenant_entitlements WHERE tenant_id = %s;", (tenant_id,))
        assert cur.fetchone()["tier"] == "PRO_SCALE"

        # Stale invoice posted LATE_PAYMENT_SUSPENSE (NOT PAYMENT_CREDIT)
        cur.execute("SELECT transaction_type, status, metadata FROM public.financial_ledger WHERE order_id = %s;", (f"SAAS:{stale_inv}",))
        stale_rows = cur.fetchall()
        assert len(stale_rows) == 1
        assert stale_rows[0]["transaction_type"] == "LATE_PAYMENT_SUSPENSE"
        assert stale_rows[0]["status"] == "RECONCILIATION_REQUIRED"
        assert stale_rows[0]["metadata"]["suspense_reason"] == "OUT_OF_ORDER_STALE_INVOICE_NO_REGRESSION"

        # Accounting separation: revenue aggregation filtered to PAYMENT_CREDIT counts ONLY newer_inv (299000)
        cur.execute(
            """
            SELECT COALESCE(SUM(gross_amount), 0) AS total
            FROM public.financial_ledger
            WHERE tenant_id = %s
              AND transaction_type = 'PAYMENT_CREDIT'
              AND status = 'SETTLED';
            """,
            (tenant_id,),
        )
        assert int(cur.fetchone()["total"]) == 299000
    pg_conn.rollback()


def test_05_normal_settlement_payment_credit_and_replay_idempotency(pg_conn):
    suffix = uuid.uuid4().hex[:8]
    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        tenant_id, slug = _seed_tenant(cur, suffix)
        inv_id, ext_id = _seed_invoice(
            cur, tenant_id, slug, invoice_id=f"inv-ok-{suffix}", target_sku="PRO_SCALE", amount=299000
        )
        res = _call_settle(
            cur,
            event_id=f"evt-ok-{suffix}",
            invoice_lookup_id=ext_id,
            xendit_invoice_id=f"xnd-ok-{suffix}",
            paid_amount=299000,
            tenant_id=tenant_id,
            tenant_slug=slug,
        )
        assert res["outcome"] == "SETTLED_AND_ACTIVATED"

        cur.execute("SELECT * FROM public.financial_ledger WHERE order_id = %s;", (f"SAAS:{inv_id}",))
        rows = cur.fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["transaction_type"] == "PAYMENT_CREDIT"
        assert row["status"] == "SETTLED"
        assert row["gross_amount"] == 299000
        assert row["fee_amount"] == 0
        assert row["net_amount"] == 299000
        assert row["metadata"]["billing_domain"] == "SAAS_BILLING"
        assert row["metadata"]["invoice_id"] == inv_id
        assert row["metadata"]["fee_reconciliation_status"] == "PENDING_PROVIDER_STATEMENT"

        cur.execute("SELECT status::text AS s, tier::text AS t FROM public.shop_subscriptions WHERE tenant_id = %s;", (tenant_id,))
        sub = cur.fetchone()
        assert sub["s"] == "ACTIVE" and sub["t"] == "PRO_SCALE"
        cur.execute("SELECT status, tier FROM public.tenant_entitlements WHERE tenant_id = %s;", (tenant_id,))
        ent = cur.fetchone()
        assert ent["status"] == "ACTIVE" and ent["tier"] == "PRO_SCALE"

        # Replay with same & different event_id keeps exactly 1 PAYMENT_CREDIT
        dup1 = _call_settle(cur, event_id=f"evt-ok-{suffix}", invoice_lookup_id=ext_id, xendit_invoice_id=f"xnd-ok-{suffix}", paid_amount=299000, tenant_id=tenant_id, tenant_slug=slug)
        dup2 = _call_settle(cur, event_id=f"evt-ok2-{suffix}", invoice_lookup_id=ext_id, xendit_invoice_id=f"xnd-ok-{suffix}", paid_amount=299000, tenant_id=tenant_id, tenant_slug=slug)
        assert dup1["outcome"] == "DUPLICATE_EVENT_IDEMPOTENT"
        assert dup2["outcome"] == "DUPLICATE_SETTLEMENT_IGNORED"
        cur.execute("SELECT count(*) AS c FROM public.financial_ledger WHERE order_id = %s;", (f"SAAS:{inv_id}",))
        assert cur.fetchone()["c"] == 1
    pg_conn.rollback()


def test_06_ledger_insert_failure_rolls_back_entire_settlement(pg_conn):
    suffix = uuid.uuid4().hex[:8]
    pg_conn.autocommit = True
    cur = pg_conn.cursor(cursor_factory=RealDictCursor)
    tenant_id, slug = _seed_tenant(cur, suffix)
    inv_id, ext_id = _seed_invoice(cur, tenant_id, slug, invoice_id=f"inv-rb-{suffix}", amount=299000)
    trig_name = f"trg_fail_ledger_{suffix}"
    fn_name = f"fn_fail_ledger_{suffix}"
    target_order_id = f"SAAS:{inv_id}"

    try:
        cur.execute(
            f"""
            CREATE OR REPLACE FUNCTION public.{fn_name}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.order_id = '{target_order_id}' THEN
                    RAISE EXCEPTION 'SIMULATED_LEDGER_FAILURE';
                END IF;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER {trig_name}
                BEFORE INSERT ON public.financial_ledger
                FOR EACH ROW EXECUTE FUNCTION public.{fn_name}();
            """
        )

        # Call settlement inside explicit transaction; expect failure & full rollback
        pg_conn.autocommit = False
        with pytest.raises(pg_errors.RaiseException, match="SIMULATED_LEDGER_FAILURE"):
            _call_settle(
                cur,
                event_id=f"evt-rb-{suffix}",
                invoice_lookup_id=ext_id,
                xendit_invoice_id=f"xnd-rb-{suffix}",
                paid_amount=299000,
                tenant_id=tenant_id,
                tenant_slug=slug,
            )
        pg_conn.rollback()
        pg_conn.autocommit = True

        cur.execute("SELECT status FROM public.saas_billing_invoices WHERE invoice_id = %s;", (inv_id,))
        assert cur.fetchone()["status"] == "PENDING"
        cur.execute("SELECT count(*) AS c FROM public.shop_subscriptions WHERE tenant_id = %s;", (tenant_id,))
        assert cur.fetchone()["c"] == 0
        cur.execute("SELECT count(*) AS c FROM public.tenant_entitlements WHERE tenant_id = %s;", (tenant_id,))
        assert cur.fetchone()["c"] == 0
        cur.execute("SELECT count(*) AS c FROM public.financial_ledger WHERE order_id = %s;", (target_order_id,))
        assert cur.fetchone()["c"] == 0
    finally:
        pg_conn.autocommit = True
        cur.execute(f"DROP TRIGGER IF EXISTS {trig_name} ON public.financial_ledger;")
        cur.execute(f"DROP FUNCTION IF EXISTS public.{fn_name}();")
        cur.execute("DELETE FROM public.saas_billing_webhook_events WHERE invoice_id IN (%s, %s);", (inv_id, ext_id))
        cur.execute("DELETE FROM public.saas_billing_invoices WHERE invoice_id = %s;", (inv_id,))
        cur.execute("DELETE FROM public.tenants WHERE id = %s;", (tenant_id,))
        cur.close()


def test_07_rls_shop_subscriptions_and_tenant_user_memberships(pg_conn):
    suffix = uuid.uuid4().hex[:8]
    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        # Inject a legacy tautological policy and confirm Migration 038 removes it cleanly
        cur.execute(
            """
            CREATE POLICY legacy_tautological_shop_subs
                ON public.shop_subscriptions FOR SELECT TO authenticated
                USING (true);
            """
        )
        cur.execute(MIGRATION_038_PATH.read_text(encoding="utf-8"))

        cur.execute(
            """
            SELECT pol.polname AS policyname, pg_get_expr(pol.polqual, pol.polrelid) AS qual
            FROM pg_policy pol
            JOIN pg_class c ON c.oid = pol.polrelid
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relname = 'shop_subscriptions'
              AND pol.polcmd IN ('r', '*')
              AND EXISTS (
                  SELECT 1 FROM pg_roles r
                  WHERE r.oid = ANY(pol.polroles) AND r.rolname IN ('authenticated', 'public')
              );
            """
        )
        auth_policies = cur.fetchall()
        assert len(auth_policies) == 1
        assert auth_policies[0]["policyname"] == "authenticated_select_shop_subscriptions_membership"
        assert "tenant_user_memberships" in auth_policies[0]["qual"]

        # Verify RLS enabled & forced on both tables
        for tbl in ("tenant_user_memberships", "shop_subscriptions"):
            cur.execute(
                """
                SELECT c.relrowsecurity, c.relforcerowsecurity
                FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relname = %s;
                """,
                (tbl,),
            )
            flags = cur.fetchone()
            assert flags["relrowsecurity"] is True
            assert flags["relforcerowsecurity"] is True

        # Seed two tenants & one active subscription each
        ta_id, ta_slug = _seed_tenant(cur, f"a-{suffix}")
        tb_id, tb_slug = _seed_tenant(cur, f"b-{suffix}")
        for tid, tslug in ((ta_id, ta_slug), (tb_id, tb_slug)):
            cur.execute(
                """
                INSERT INTO public.shop_subscriptions (
                    tenant_id, tenant_slug, tier, status, current_period_ends_at, expires_at
                )
                VALUES (%s, %s, 'PRO_SCALE'::public.subscription_tier, 'ACTIVE'::public.subscription_status,
                        NOW() + INTERVAL '30 days', NOW() + INTERVAL '30 days');
                """,
                (tid, tslug),
            )

        def _mk_user(label: str) -> str:
            uid = str(uuid.uuid4())
            cur.execute("INSERT INTO auth.users (id, email) VALUES (%s, %s);", (uid, f"{label}-{suffix}@test.invalid"))
            return uid

        owner_a = _mk_user("owner-a")
        billing_a = _mk_user("billing-a")
        cs_a = _mk_user("cs-a")
        op_a = _mk_user("op-a")
        merchant_a = _mk_user("merchant-a")
        suspended_owner_a = _mk_user("susp-owner-a")
        invited_owner_a = _mk_user("inv-owner-a")
        revoked_owner_a = _mk_user("rev-owner-a")
        no_member = _mk_user("no-member")

        memberships = [
            (ta_id, owner_a, "OWNER", "ACTIVE"),
            (ta_id, billing_a, "BILLING_ADMIN", "ACTIVE"),
            (ta_id, cs_a, "CS", "ACTIVE"),
            (ta_id, op_a, "OPERATOR", "ACTIVE"),
            (ta_id, merchant_a, "MERCHANT", "ACTIVE"),
            (ta_id, suspended_owner_a, "OWNER", "SUSPENDED"),
            (ta_id, invited_owner_a, "OWNER", "INVITED"),
            (ta_id, revoked_owner_a, "OWNER", "REVOKED"),
        ]
        for tid, uid, role, mstatus in memberships:
            cur.execute(
                """
                INSERT INTO public.tenant_user_memberships (tenant_id, user_id, role, status)
                VALUES (%s, %s, %s, %s);
                """,
                (tid, uid, role, mstatus),
            )

        def _query_as_user(uid: str, sql: str, params=()):
            cur.execute("SET LOCAL ROLE authenticated;")
            cur.execute("SELECT set_config('request.jwt.claim.sub', %s, true);", (uid,))
            cur.execute(sql, params)
            rows = cur.fetchall()
            cur.execute("RESET ROLE;")
            return rows

        # OWNER and BILLING_ADMIN ACTIVE see Tenant A only
        for allowed_uid in (owner_a, billing_a):
            subs = _query_as_user(
                allowed_uid,
                "SELECT tenant_id::text AS tid FROM public.shop_subscriptions WHERE tenant_id IN (%s, %s);",
                (ta_id, tb_id),
            )
            assert [r["tid"] for r in subs] == [ta_id]

            mem_rows = _query_as_user(
                allowed_uid,
                "SELECT user_id::text AS uid FROM public.tenant_user_memberships;",
            )
            assert [r["uid"] for r in mem_rows] == [allowed_uid]

        # Non-billing roles, non-ACTIVE statuses, and non-members see 0 rows
        for denied_uid in (cs_a, op_a, merchant_a, suspended_owner_a, invited_owner_a, revoked_owner_a, no_member):
            subs = _query_as_user(
                denied_uid,
                "SELECT tenant_id::text AS tid FROM public.shop_subscriptions WHERE tenant_id IN (%s, %s);",
                (ta_id, tb_id),
            )
            assert subs == [], f"Expected 0 shop_subscriptions rows for {denied_uid}"

        # anon denied on both tables
        for tbl in ("shop_subscriptions", "tenant_user_memberships"):
            cur.execute("SAVEPOINT sp_anon;")
            cur.execute("SET LOCAL ROLE anon;")
            with pytest.raises(pg_errors.InsufficientPrivilege):
                cur.execute(f"SELECT 1 FROM public.{tbl} LIMIT 1;")
            cur.execute("ROLLBACK TO SAVEPOINT sp_anon;")
            cur.execute("RELEASE SAVEPOINT sp_anon;")

        # service_role allowed
        cur.execute("SET LOCAL ROLE service_role;")
        cur.execute(
            "SELECT count(*) AS c FROM public.shop_subscriptions WHERE tenant_id IN (%s, %s);",
            (ta_id, tb_id),
        )
        assert cur.fetchone()["c"] == 2
        cur.execute("SELECT count(*) AS c FROM public.tenant_user_memberships WHERE tenant_id = %s;", (ta_id,))
        assert cur.fetchone()["c"] == len(memberships)
        cur.execute("RESET ROLE;")
    pg_conn.rollback()


def test_08_rls_control_plane_tenant_prospects_least_privilege(pg_conn):
    with pg_conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(
            """
            SELECT c.relrowsecurity, c.relforcerowsecurity
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'control_plane' AND c.relname = 'tenant_prospects';
            """
        )
        flags = cur.fetchone()
        assert flags["relrowsecurity"] is True
        assert flags["relforcerowsecurity"] is True

        cur.execute(
            """
            SELECT rolcanlogin, rolbypassrls, rolsuper
            FROM pg_roles WHERE rolname = 'control_plane_prospects_rw';
            """
        )
        role_info = cur.fetchone()
        assert role_info["rolcanlogin"] is False
        assert role_info["rolbypassrls"] is False
        assert role_info["rolsuper"] is False

        # Deliberately NOT granted to service_role or boontrack_inbox_runtime
        for rname in ("service_role", "boontrack_inbox_runtime"):
            cur.execute("SELECT pg_has_role(%s, 'control_plane_prospects_rw', 'MEMBER');", (rname,))
            assert cur.fetchone()["pg_has_role"] is False

        # anon & authenticated strictly denied
        for rname in ("anon", "authenticated"):
            cur.execute("SAVEPOINT sp_cp_deny;")
            cur.execute(f"SET LOCAL ROLE {rname};")
            with pytest.raises(pg_errors.InsufficientPrivilege):
                cur.execute("SELECT * FROM control_plane.tenant_prospects LIMIT 1;")
            cur.execute("ROLLBACK TO SAVEPOINT sp_cp_deny;")
            cur.execute("RELEASE SAVEPOINT sp_cp_deny;")

        # control_plane_prospects_rw can INSERT, SELECT, UPDATE, but CANNOT DELETE
        cur.execute("SET LOCAL ROLE control_plane_prospects_rw;")
        cur.execute(
            """
            INSERT INTO control_plane.tenant_prospects (
                brand_name, industry, pic_name, whatsapp, pain_points, desired_outcome
            )
            VALUES ('Stage2 Test Brand', 'Retail', 'PIC Test', '628111222333', 'Manual', 'Auto')
            RETURNING id;
            """
        )
        prospect_id = cur.fetchone()["id"]
        cur.execute("SELECT status FROM control_plane.tenant_prospects WHERE id = %s;", (prospect_id,))
        assert cur.fetchone()["status"] == "PROSPECT_PILOT_REQUESTED"
        cur.execute(
            "UPDATE control_plane.tenant_prospects SET status = 'FOLLOWED_UP' WHERE id = %s RETURNING status;",
            (prospect_id,),
        )
        assert cur.fetchone()["status"] == "FOLLOWED_UP"

        cur.execute("SAVEPOINT sp_cp_del;")
        with pytest.raises(pg_errors.InsufficientPrivilege):
            cur.execute("DELETE FROM control_plane.tenant_prospects WHERE id = %s;", (prospect_id,))
        cur.execute("ROLLBACK TO SAVEPOINT sp_cp_del;")
        cur.execute("RELEASE SAVEPOINT sp_cp_del;")
        cur.execute("RESET ROLE;")
    pg_conn.rollback()


def test_09_static_accounting_separation_in_app_queries():
    """Confirm no SELECT on financial_ledger in app/ omits transaction_type = 'PAYMENT_CREDIT'."""
    app_dir = REPO_ROOT / "app"
    hits = []
    for path in app_dir.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r"SELECT\b[^;]{0,300}\bfinancial_ledger\b[^;]{0,300}", text, flags=re.IGNORECASE | re.DOTALL):
            snippet = m.group(0)
            if "transaction_type = 'PAYMENT_CREDIT'" not in snippet:
                hits.append((str(path.relative_to(REPO_ROOT)), snippet[:160]))
    assert hits == [], f"Found financial_ledger SELECT lacking PAYMENT_CREDIT filter: {hits}"
