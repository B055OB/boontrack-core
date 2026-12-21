-- =============================================================================
-- EMERGENCY BREAK-GLASS ONLY — NOT A SAFE AUTOMATIC ROLLBACK PROCEDURE
-- =============================================================================
-- WARNING / RISK CLASSIFICATION:
--   Executing this script REVERTS Security Issue #36 hardening and RE-EXPOSES
--   the legacy security posture by:
--     1. Disabling RLS / FORCE RLS on `public.financial_ledger`,
--        `public.payment_hmac_replay_nonces`, and
--        `public.payment_hmac_replay_cleanup_audit_log`.
--     2. Re-granting direct DML (`SELECT, INSERT, UPDATE, DELETE`) and
--        `app.current_tenant_id` GUC-based RLS policies to `authenticated` on
--        `saas_billing_*` tables.
--     3. Re-granting `EXECUTE` on `public.current_app_tenant_uuid()` and
--        `public.try_cast_uuid(text)` to `anon` and `authenticated`.
--
-- AUTHORIZATION MANDATE:
--   - REVIEW-ONLY ARTIFACT — DO NOT EXECUTE ON STAGING OR PRODUCTION.
--   - NOT a safe automatic rollback. May ONLY be executed during a declared
--     incident with SEPARATE WRITTEN AUTHORIZATION from BOTH Core Security
--     and CCC, bound to an active incident ticket.
--   - Never drops tables or mutates existing financial, replay, or tenant data.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Remove Migration 040 policies & runtime grants on `saas_billing_*` tables
-- -----------------------------------------------------------------------------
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
        IF to_regclass(format('public.%I', tbl)) IS NOT NULL THEN
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'bt_app_runtime_all_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'bt_app_runtime_tenant_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'bt_app_runtime_select_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'bt_app_runtime_insert_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'service_role_select_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'service_role_insert_' || tbl, tbl);

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
                EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM bt_app_runtime;', tbl);
            END IF;

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'service_role_all_' || tbl, tbl);
                EXECUTE format(
                    'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO service_role USING (true) WITH CHECK (true);',
                    'service_role_all_' || tbl,
                    tbl
                );
            END IF;

            -- EMERGENCY BREAK-GLASS ONLY: restores pre-040 `authenticated` policies/grants
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated')
               AND to_regprocedure('public.current_app_tenant_uuid()') IS NOT NULL THEN
                IF tbl = 'saas_billing_ledger_entries' THEN
                    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.saas_billing_ledger_entries TO authenticated;';
                    EXECUTE 'CREATE POLICY auth_tenant_saas_billing_ledger_entries_select ON public.saas_billing_ledger_entries AS PERMISSIVE FOR SELECT TO authenticated USING (public.current_app_tenant_uuid() IS NOT NULL AND canonical_tenant_id = public.current_app_tenant_uuid());';
                    EXECUTE 'CREATE POLICY auth_tenant_saas_billing_ledger_entries_insert ON public.saas_billing_ledger_entries AS PERMISSIVE FOR INSERT TO authenticated WITH CHECK (public.current_app_tenant_uuid() IS NOT NULL AND canonical_tenant_id = public.current_app_tenant_uuid());';
                ELSIF tbl = 'saas_billing_webhook_events' THEN
                    EXECUTE 'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.saas_billing_webhook_events TO authenticated;';
                    EXECUTE 'CREATE POLICY auth_tenant_saas_billing_webhook_events ON public.saas_billing_webhook_events AS PERMISSIVE FOR ALL TO authenticated USING (public.current_app_tenant_uuid() IS NOT NULL AND purchase_id IN (SELECT p.id FROM public.saas_billing_purchases p WHERE p.canonical_tenant_id = public.current_app_tenant_uuid())) WITH CHECK (public.current_app_tenant_uuid() IS NOT NULL AND purchase_id IN (SELECT p.id FROM public.saas_billing_purchases p WHERE p.canonical_tenant_id = public.current_app_tenant_uuid()));';
                ELSE
                    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO authenticated;', tbl);
                    EXECUTE format(
                        'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO authenticated USING (public.current_app_tenant_uuid() IS NOT NULL AND canonical_tenant_id = public.current_app_tenant_uuid()) WITH CHECK (public.current_app_tenant_uuid() IS NOT NULL AND canonical_tenant_id = public.current_app_tenant_uuid());',
                        'auth_tenant_' || tbl,
                        tbl
                    );
                END IF;
            END IF;
        END IF;
    END LOOP;
END
$$;

-- -----------------------------------------------------------------------------
-- 2. Remove Migration 040 RLS & policies from `financial_ledger`,
--    `payment_hmac_replay_nonces`, and `payment_hmac_replay_cleanup_audit_log`
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF to_regclass('public.financial_ledger') IS NOT NULL THEN
        DROP POLICY IF EXISTS bt_app_runtime_select_financial_ledger ON public.financial_ledger;
        DROP POLICY IF EXISTS bt_app_runtime_insert_financial_ledger ON public.financial_ledger;
        DROP POLICY IF EXISTS service_role_select_financial_ledger ON public.financial_ledger;
        DROP POLICY IF EXISTS service_role_insert_financial_ledger ON public.financial_ledger;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
            REVOKE ALL PRIVILEGES ON TABLE public.financial_ledger FROM bt_app_runtime;
        END IF;
        ALTER TABLE public.financial_ledger NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE public.financial_ledger DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.payment_hmac_replay_nonces') IS NOT NULL THEN
        DROP POLICY IF EXISTS bt_app_runtime_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        DROP POLICY IF EXISTS bt_app_runtime_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        DROP POLICY IF EXISTS bt_replay_cleanup_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        DROP POLICY IF EXISTS bt_replay_cleanup_delete_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        DROP POLICY IF EXISTS service_role_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        DROP POLICY IF EXISTS service_role_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;
        ALTER TABLE public.payment_hmac_replay_nonces NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE public.payment_hmac_replay_nonces DISABLE ROW LEVEL SECURITY;
    END IF;

    IF to_regclass('public.payment_hmac_replay_cleanup_audit_log') IS NOT NULL THEN
        DROP POLICY IF EXISTS bt_app_runtime_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;
        DROP POLICY IF EXISTS bt_replay_cleanup_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;
        DROP POLICY IF EXISTS bt_replay_cleanup_insert_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;
        DROP POLICY IF EXISTS service_role_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;
        ALTER TABLE public.payment_hmac_replay_cleanup_audit_log NO FORCE ROW LEVEL SECURITY;
        ALTER TABLE public.payment_hmac_replay_cleanup_audit_log DISABLE ROW LEVEL SECURITY;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 3. Restore pre-040 EXECUTE grants on tenant helper functions (per Migration 027)
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF to_regprocedure('public.current_app_tenant_uuid()') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            GRANT EXECUTE ON FUNCTION public.current_app_tenant_uuid() TO authenticated;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            GRANT EXECUTE ON FUNCTION public.current_app_tenant_uuid() TO anon;
        END IF;
    END IF;

    IF to_regprocedure('public.try_cast_uuid(text)') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            GRANT EXECUTE ON FUNCTION public.try_cast_uuid(text) TO authenticated;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            GRANT EXECUTE ON FUNCTION public.try_cast_uuid(text) TO anon;
        END IF;
    END IF;
END
$$;

COMMIT;
