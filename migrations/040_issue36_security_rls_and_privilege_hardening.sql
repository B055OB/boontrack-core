-- =============================================================================
-- REVIEW-ONLY ARTIFACT: Migration 040 — Security Issue #36 RLS & Privilege Hardening
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CCC AUTHORIZATION.
--
-- Forward-only remediation for Security Issue #36:
--   1. Enforce ENABLE + FORCE ROW LEVEL SECURITY and REVOKE ALL PRIVILEGES FROM
--      PUBLIC, anon, authenticated on:
--        - public.financial_ledger
--        - public.payment_hmac_replay_nonces
--        - public.payment_hmac_replay_cleanup_audit_log
--      with least-privilege grants & explicit RLS policies for trusted backend
--      principals (`service_role`, `bt_app_runtime`, and `bt_replay_cleanup`).
--   2. Revoke direct DML privileges (SELECT, INSERT, UPDATE, DELETE, TRUNCATE)
--      from `authenticated`, `anon`, and `PUBLIC`, and drop GUC
--      `app.current_tenant_id`-based RLS policies on all `saas_billing_*` tables
--      (`saas_billing_purchases`, `saas_billing_webhook_events`,
--      `saas_billing_ledger_entries`, `saas_billing_entitlement_events`, and when
--      present `saas_billing_quotes`, `saas_billing_commissions`), restricting
--      access exclusively to `service_role` and `bt_app_runtime` with explicit
--      GRANTs and POLICY definitions for `bt_app_runtime`.
--   3. Lock `REVOKE EXECUTE` on `public.current_app_tenant_uuid()` and
--      `public.try_cast_uuid(text)` from `PUBLIC`, `anon`, and `authenticated`,
--      retaining `EXECUTE` only for `service_role` and `bt_app_runtime`.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 0. Ensure dedicated runtime role `bt_app_runtime` exists (non-superuser, NOBYPASSRLS)
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
        CREATE ROLE bt_app_runtime NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOLOGIN;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 1. Lock helper functions `public.current_app_tenant_uuid()` & `public.try_cast_uuid(text)`
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF to_regprocedure('public.current_app_tenant_uuid()') IS NOT NULL THEN
        REVOKE ALL ON FUNCTION public.current_app_tenant_uuid() FROM PUBLIC;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            REVOKE EXECUTE ON FUNCTION public.current_app_tenant_uuid() FROM anon;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            REVOKE EXECUTE ON FUNCTION public.current_app_tenant_uuid() FROM authenticated;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            GRANT EXECUTE ON FUNCTION public.current_app_tenant_uuid() TO service_role;
        END IF;
        GRANT EXECUTE ON FUNCTION public.current_app_tenant_uuid() TO bt_app_runtime;
    END IF;

    IF to_regprocedure('public.try_cast_uuid(text)') IS NOT NULL THEN
        REVOKE ALL ON FUNCTION public.try_cast_uuid(text) FROM PUBLIC;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            REVOKE EXECUTE ON FUNCTION public.try_cast_uuid(text) FROM anon;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            REVOKE EXECUTE ON FUNCTION public.try_cast_uuid(text) FROM authenticated;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            GRANT EXECUTE ON FUNCTION public.try_cast_uuid(text) TO service_role;
        END IF;
        GRANT EXECUTE ON FUNCTION public.try_cast_uuid(text) TO bt_app_runtime;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 2. Harden `public.financial_ledger`, `public.payment_hmac_replay_nonces`,
--    and `public.payment_hmac_replay_cleanup_audit_log`
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    tbl TEXT;
    pol RECORD;
    has_tenant_uuid_fn BOOLEAN;
    fl_pred TEXT;
BEGIN
    has_tenant_uuid_fn := (to_regprocedure('public.current_app_tenant_uuid()') IS NOT NULL);

    FOREACH tbl IN ARRAY ARRAY[
        'financial_ledger',
        'payment_hmac_replay_nonces',
        'payment_hmac_replay_cleanup_audit_log'
    ]
    LOOP
        IF to_regclass(format('public.%I', tbl)) IS NOT NULL THEN
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
            EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', tbl);
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM PUBLIC;', tbl);

            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon;', tbl);
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM authenticated;', tbl);
            END IF;

            -- Remove any leftover policies granted to anon, authenticated, or public
            FOR pol IN
                SELECT p.polname AS policy_name
                FROM pg_policy p
                JOIN pg_class c ON c.oid = p.polrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = tbl
                  AND (
                      0 = ANY(p.polroles)
                      OR EXISTS (
                          SELECT 1
                          FROM unnest(p.polroles) r
                          WHERE r <> 0 AND r::regrole::text IN ('anon', 'authenticated', 'public')
                      )
                  )
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', pol.policy_name, tbl);
            END LOOP;
        END IF;
    END LOOP;

    -- 2a. `public.financial_ledger` (append-only SELECT, INSERT for service_role & bt_app_runtime)
    IF to_regclass('public.financial_ledger') IS NOT NULL THEN
        IF has_tenant_uuid_fn THEN
            fl_pred := '(NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NULL OR tenant_id::text = NULLIF(current_setting(''app.current_tenant_id'', true), '''') OR tenant_id::text = public.current_app_tenant_uuid()::text)';
        ELSE
            fl_pred := '(NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NULL OR tenant_id::text = NULLIF(current_setting(''app.current_tenant_id'', true), ''''))';
        END IF;

        EXECUTE 'GRANT SELECT, INSERT ON TABLE public.financial_ledger TO bt_app_runtime;';
        EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.financial_ledger FROM bt_app_runtime;';

        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_financial_ledger ON public.financial_ledger;';
        EXECUTE format(
            'CREATE POLICY bt_app_runtime_select_financial_ledger ON public.financial_ledger AS PERMISSIVE FOR SELECT TO bt_app_runtime USING %s;',
            fl_pred
        );

        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_insert_financial_ledger ON public.financial_ledger;';
        EXECUTE format(
            'CREATE POLICY bt_app_runtime_insert_financial_ledger ON public.financial_ledger AS PERMISSIVE FOR INSERT TO bt_app_runtime WITH CHECK %s;',
            fl_pred
        );

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT, INSERT ON TABLE public.financial_ledger TO service_role;';
            EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.financial_ledger FROM service_role;';

            EXECUTE 'DROP POLICY IF EXISTS service_role_select_financial_ledger ON public.financial_ledger;';
            EXECUTE 'CREATE POLICY service_role_select_financial_ledger ON public.financial_ledger AS PERMISSIVE FOR SELECT TO service_role USING (true);';

            EXECUTE 'DROP POLICY IF EXISTS service_role_insert_financial_ledger ON public.financial_ledger;';
            EXECUTE 'CREATE POLICY service_role_insert_financial_ledger ON public.financial_ledger AS PERMISSIVE FOR INSERT TO service_role WITH CHECK (true);';
        END IF;
    END IF;

    -- 2b. `public.payment_hmac_replay_nonces`
    IF to_regclass('public.payment_hmac_replay_nonces') IS NOT NULL THEN
        IF to_regclass('public.payment_hmac_replay_nonces_id_seq') IS NOT NULL THEN
            EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_nonces_id_seq FROM PUBLIC;';
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_nonces_id_seq FROM anon;';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_nonces_id_seq FROM authenticated;';
            END IF;
            EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.payment_hmac_replay_nonces_id_seq TO bt_app_runtime;';
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.payment_hmac_replay_nonces_id_seq TO service_role;';
            END IF;
        END IF;

        EXECUTE 'GRANT SELECT, INSERT ON TABLE public.payment_hmac_replay_nonces TO bt_app_runtime;';
        EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.payment_hmac_replay_nonces FROM bt_app_runtime;';

        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
        EXECUTE 'CREATE POLICY bt_app_runtime_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NULL OR canonical_tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), ''''));';

        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
        EXECUTE 'CREATE POLICY bt_app_runtime_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR INSERT TO bt_app_runtime WITH CHECK (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NULL OR canonical_tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), ''''));';

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
            EXECUTE 'GRANT SELECT, DELETE ON TABLE public.payment_hmac_replay_nonces TO bt_replay_cleanup;';
            EXECUTE 'REVOKE INSERT, UPDATE, TRUNCATE ON TABLE public.payment_hmac_replay_nonces FROM bt_replay_cleanup;';

            EXECUTE 'DROP POLICY IF EXISTS bt_replay_cleanup_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
            EXECUTE 'CREATE POLICY bt_replay_cleanup_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR SELECT TO bt_replay_cleanup USING (expires_at IS NOT NULL);';

            EXECUTE 'DROP POLICY IF EXISTS bt_replay_cleanup_delete_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
            EXECUTE 'CREATE POLICY bt_replay_cleanup_delete_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR DELETE TO bt_replay_cleanup USING (expires_at < NOW() - INTERVAL ''90 days'');';
        END IF;

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT, INSERT ON TABLE public.payment_hmac_replay_nonces TO service_role;';
            EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.payment_hmac_replay_nonces FROM service_role;';

            EXECUTE 'DROP POLICY IF EXISTS service_role_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
            EXECUTE 'CREATE POLICY service_role_select_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR SELECT TO service_role USING (true);';

            EXECUTE 'DROP POLICY IF EXISTS service_role_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces;';
            EXECUTE 'CREATE POLICY service_role_insert_payment_hmac_replay_nonces ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR INSERT TO service_role WITH CHECK (true);';
        END IF;
    END IF;

    -- 2c. `public.payment_hmac_replay_cleanup_audit_log`
    IF to_regclass('public.payment_hmac_replay_cleanup_audit_log') IS NOT NULL THEN
        IF to_regclass('public.payment_hmac_replay_cleanup_audit_log_audit_id_seq') IS NOT NULL THEN
            EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_cleanup_audit_log_audit_id_seq FROM PUBLIC;';
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_cleanup_audit_log_audit_id_seq FROM anon;';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                EXECUTE 'REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_cleanup_audit_log_audit_id_seq FROM authenticated;';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
                EXECUTE 'GRANT USAGE, SELECT ON SEQUENCE public.payment_hmac_replay_cleanup_audit_log_audit_id_seq TO bt_replay_cleanup;';
            END IF;
        END IF;

        EXECUTE 'GRANT SELECT ON TABLE public.payment_hmac_replay_cleanup_audit_log TO bt_app_runtime;';
        EXECUTE 'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.payment_hmac_replay_cleanup_audit_log FROM bt_app_runtime;';

        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;';
        EXECUTE 'CREATE POLICY bt_app_runtime_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (executed_by_role <> '''');';

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
            EXECUTE 'GRANT SELECT, INSERT ON TABLE public.payment_hmac_replay_cleanup_audit_log TO bt_replay_cleanup;';
            EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.payment_hmac_replay_cleanup_audit_log FROM bt_replay_cleanup;';

            EXECUTE 'DROP POLICY IF EXISTS bt_replay_cleanup_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;';
            EXECUTE 'CREATE POLICY bt_replay_cleanup_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log AS PERMISSIVE FOR SELECT TO bt_replay_cleanup USING (executed_by_role <> '''');';

            EXECUTE 'DROP POLICY IF EXISTS bt_replay_cleanup_insert_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;';
            EXECUTE 'CREATE POLICY bt_replay_cleanup_insert_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log AS PERMISSIVE FOR INSERT TO bt_replay_cleanup WITH CHECK (executed_by_role = CURRENT_USER);';
        END IF;

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT ON TABLE public.payment_hmac_replay_cleanup_audit_log TO service_role;';
            EXECUTE 'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.payment_hmac_replay_cleanup_audit_log FROM service_role;';

            EXECUTE 'DROP POLICY IF EXISTS service_role_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log;';
            EXECUTE 'CREATE POLICY service_role_select_payment_replay_cleanup_audit ON public.payment_hmac_replay_cleanup_audit_log AS PERMISSIVE FOR SELECT TO service_role USING (true);';
        END IF;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 3. Harden `saas_billing_*` tables:
--    - Revoke all direct DML (SELECT, INSERT, UPDATE, DELETE, TRUNCATE) from
--      `PUBLIC`, `anon`, and `authenticated`.
--    - Drop GUC `app.current_tenant_id`-based RLS policies and any `anon`/`authenticated`
--      policies.
--    - Restrict access strictly to `service_role` and `bt_app_runtime` with explicit
--      GRANTs and POLICY definitions for `bt_app_runtime`.
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    tbl TEXT;
    pol RECORD;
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
            EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY;', tbl);
            EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY;', tbl);

            -- Revoke all privileges & direct DML from PUBLIC, anon, authenticated
            EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM PUBLIC;', tbl);
            EXECUTE format('REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM PUBLIC;', tbl);
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
                EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM anon;', tbl);
                EXECUTE format('REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM anon;', tbl);
            END IF;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
                EXECUTE format('REVOKE ALL PRIVILEGES ON TABLE public.%I FROM authenticated;', tbl);
                EXECUTE format('REVOKE SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM authenticated;', tbl);
            END IF;

            -- Explicit drops of known 038/039 authenticated GUC policies
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'auth_tenant_' || tbl, tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'auth_tenant_' || tbl || '_select', tbl);
            EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'auth_tenant_' || tbl || '_insert', tbl);

            -- Dynamic sweep: drop ANY policy assigned to authenticated/anon/public OR referencing app.current_tenant_id
            FOR pol IN
                SELECT p.polname AS policy_name
                FROM pg_policy p
                JOIN pg_class c ON c.oid = p.polrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public'
                  AND c.relname = tbl
                  AND (
                      0 = ANY(p.polroles)
                      OR EXISTS (
                          SELECT 1
                          FROM unnest(p.polroles) r
                          WHERE r <> 0 AND r::regrole::text IN ('anon', 'authenticated', 'public')
                      )
                      OR COALESCE(pg_get_expr(p.polqual, p.polrelid), '') ILIKE '%app.current_tenant_id%'
                      OR COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') ILIKE '%app.current_tenant_id%'
                      OR COALESCE(pg_get_expr(p.polqual, p.polrelid), '') ILIKE '%current_app_tenant_uuid%'
                      OR COALESCE(pg_get_expr(p.polwithcheck, p.polrelid), '') ILIKE '%current_app_tenant_uuid%'
                  )
            LOOP
                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', pol.policy_name, tbl);
            END LOOP;

            -- Explicit GRANTs and POLICY definitions for `bt_app_runtime` and `service_role`
            IF tbl = 'saas_billing_ledger_entries' THEN
                -- Append-only ledger: SELECT, INSERT only (NO UPDATE, NO DELETE, NO TRUNCATE)
                EXECUTE 'GRANT SELECT, INSERT ON TABLE public.saas_billing_ledger_entries TO bt_app_runtime;';
                EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.saas_billing_ledger_entries FROM bt_app_runtime;';

                EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_saas_billing_ledger_entries ON public.saas_billing_ledger_entries;';
                EXECUTE 'CREATE POLICY bt_app_runtime_select_saas_billing_ledger_entries ON public.saas_billing_ledger_entries AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (true);';

                EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_insert_saas_billing_ledger_entries ON public.saas_billing_ledger_entries;';
                EXECUTE 'CREATE POLICY bt_app_runtime_insert_saas_billing_ledger_entries ON public.saas_billing_ledger_entries AS PERMISSIVE FOR INSERT TO bt_app_runtime WITH CHECK (true);';

                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    EXECUTE 'GRANT SELECT, INSERT ON TABLE public.saas_billing_ledger_entries TO service_role;';
                    EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.saas_billing_ledger_entries FROM service_role;';

                    EXECUTE 'DROP POLICY IF EXISTS service_role_all_saas_billing_ledger_entries ON public.saas_billing_ledger_entries;';
                    EXECUTE 'DROP POLICY IF EXISTS service_role_select_saas_billing_ledger_entries ON public.saas_billing_ledger_entries;';
                    EXECUTE 'CREATE POLICY service_role_select_saas_billing_ledger_entries ON public.saas_billing_ledger_entries AS PERMISSIVE FOR SELECT TO service_role USING (true);';

                    EXECUTE 'DROP POLICY IF EXISTS service_role_insert_saas_billing_ledger_entries ON public.saas_billing_ledger_entries;';
                    EXECUTE 'CREATE POLICY service_role_insert_saas_billing_ledger_entries ON public.saas_billing_ledger_entries AS PERMISSIVE FOR INSERT TO service_role WITH CHECK (true);';
                END IF;
            ELSE
                EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO bt_app_runtime;', tbl);
                EXECUTE format('REVOKE TRUNCATE ON TABLE public.%I FROM bt_app_runtime;', tbl);

                EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'bt_app_runtime_all_' || tbl, tbl);
                EXECUTE format(
                    'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO bt_app_runtime USING (true) WITH CHECK (true);',
                    'bt_app_runtime_all_' || tbl,
                    tbl
                );

                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
                    EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO service_role;', tbl);
                    EXECUTE format('REVOKE TRUNCATE ON TABLE public.%I FROM service_role;', tbl);

                    EXECUTE format('DROP POLICY IF EXISTS %I ON public.%I;', 'service_role_all_' || tbl, tbl);
                    EXECUTE format(
                        'CREATE POLICY %I ON public.%I AS PERMISSIVE FOR ALL TO service_role USING (true) WITH CHECK (true);',
                        'service_role_all_' || tbl,
                        tbl
                    );
                END IF;
            END IF;
        END IF;
    END LOOP;
END
$$;

COMMIT;
