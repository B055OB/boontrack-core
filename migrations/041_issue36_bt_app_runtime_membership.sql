-- =============================================================================
-- REVIEW-ONLY ARTIFACT: Migration 041 — Security Issue #36 Role Membership & NOINHERIT Hardening
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CCC AUTHORIZATION.
--
-- Purpose (Mandat 2 — Dual-Principal Separation, Explicit Role Membership & NOINHERIT):
--   1. Ensure `bt_app_runtime` is strictly `NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`.
--   2. Fail closed if executed under `anon` or `authenticated`.
--   3. NEVER blindly alter `CURRENT_USER` (which is often a shared administrative or
--      migration principal such as `postgres` or `bt_migration_owner`).
--   4. Require TWO distinct explicit session parameters:
--        - `app.bt_runtime_login_role` (dedicated tenant-scoped API login role)
--        - `app.bt_worker_login_role`  (dedicated elevated worker login role)
--      For BOTH roles, fail closed if:
--        - empty/NULL or missing from `pg_roles`
--        - `rolcanlogin = false`, `rolsuper = true`, or `rolbypassrls = true`
--        - matches any forbidden administrative/platform/internal role:
--          `postgres`, `postgres.*`, `supabase_admin`, `supabase_auth_admin`, `anon`,
--          `authenticated`, `service_role`, `bt_app_runtime`, `bt_replay_cleanup`,
--          `bt_migration_owner`
--        - both parameters resolve to the same role (`runtime = worker`)
--   5. Enforce strict privilege separation via NOINHERIT + mutually exclusive grants:
--        - Runtime principal: `NOINHERIT`, `GRANT bt_app_runtime`, `REVOKE service_role`, `REVOKE bt_replay_cleanup`
--        - Worker principal:  `NOINHERIT`, `GRANT service_role`,   `REVOKE bt_app_runtime`, `REVOKE bt_replay_cleanup`
--   6. Guarantee `USAGE ON SCHEMA public` and helper function `EXECUTE` for
--      `bt_app_runtime` (and `USAGE` for `service_role`), and revoke privileged/runtime
--      role membership from `anon` and `authenticated`.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Enforce fail-closed non-login, non-superuser, non-bypassrls attributes on bt_app_runtime
--    (PG 16/17 non-superuser CREATEROLE compatible: never emit ALTER ROLE ... NOSUPERUSER/NOBYPASSRLS)
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    v_bt_rec RECORD;
BEGIN
    IF current_user IN ('anon', 'authenticated') THEN
        RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_ROLE: Migration 041 cannot execute as %.', current_user
            USING ERRCODE = '42501';
    END IF;

    SELECT rolname, rolcanlogin, rolsuper, rolbypassrls, rolcreatedb, rolcreaterole
      INTO v_bt_rec
      FROM pg_roles
     WHERE rolname = 'bt_app_runtime';

    IF NOT FOUND THEN
        CREATE ROLE bt_app_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    ELSE
        IF v_bt_rec.rolsuper OR v_bt_rec.rolbypassrls THEN
            RAISE EXCEPTION 'SECURITY_VIOLATION: bt_app_runtime must not have SUPERUSER or BYPASSRLS';
        END IF;
        IF v_bt_rec.rolcanlogin THEN
            ALTER ROLE bt_app_runtime NOLOGIN;
        END IF;
        IF v_bt_rec.rolcreatedb THEN
            ALTER ROLE bt_app_runtime NOCREATEDB;
        END IF;
        IF v_bt_rec.rolcreaterole THEN
            ALTER ROLE bt_app_runtime NOCREATEROLE;
        END IF;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 2. Validate explicit app.bt_runtime_login_role and app.bt_worker_login_role
--    and enforce strict dual-principal NOINHERIT + exclusive memberships fail-closed
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    v_runtime_login_role TEXT;
    v_worker_login_role TEXT;
    v_target_label TEXT;
    v_target_role TEXT;
    v_role_rec RECORD;
    v_idx INT;
    v_labels TEXT[] := ARRAY['app.bt_runtime_login_role', 'app.bt_worker_login_role'];
    v_roles TEXT[];
BEGIN
    v_runtime_login_role := NULLIF(btrim(current_setting('app.bt_runtime_login_role', true)), '');
    IF v_runtime_login_role IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_041_MISSING_RUNTIME_LOGIN_ROLE: Session setting app.bt_runtime_login_role must be set explicitly before applying Migration 041.'
            USING ERRCODE = '22023';
    END IF;

    v_worker_login_role := NULLIF(btrim(current_setting('app.bt_worker_login_role', true)), '');
    IF v_worker_login_role IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_041_MISSING_WORKER_LOGIN_ROLE: Session setting app.bt_worker_login_role must be set explicitly before applying Migration 041.'
            USING ERRCODE = '22023';
    END IF;

    IF lower(v_runtime_login_role) = lower(v_worker_login_role) THEN
        RAISE EXCEPTION 'MIGRATION_041_IDENTICAL_PRINCIPALS_FORBIDDEN: app.bt_runtime_login_role and app.bt_worker_login_role must resolve to distinct login principals (got %).', v_runtime_login_role
            USING ERRCODE = '22023';
    END IF;

    v_roles := ARRAY[v_runtime_login_role, v_worker_login_role];

    FOR v_idx IN 1..2 LOOP
        v_target_label := v_labels[v_idx];
        v_target_role := v_roles[v_idx];

        IF v_target_role IN (
            'postgres',
            'supabase_admin',
            'supabase_auth_admin',
            'anon',
            'authenticated',
            'service_role',
            'bt_app_runtime',
            'bt_replay_cleanup',
            'bt_migration_owner'
        ) OR v_target_role LIKE 'postgres.%' THEN
            RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_TARGET_ROLE: Refusing to alter/grant membership for % pointing to administrative or internal role %.', v_target_label, v_target_role
                USING ERRCODE = '42501';
        END IF;

        SELECT rolname, rolcanlogin, rolsuper, rolbypassrls
          INTO v_role_rec
          FROM pg_roles
         WHERE rolname = v_target_role;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'MIGRATION_041_ROLE_NOT_FOUND: Target login role % (%) does not exist in pg_roles.', v_target_role, v_target_label
                USING ERRCODE = '42704';
        END IF;

        IF NOT v_role_rec.rolcanlogin THEN
            RAISE EXCEPTION 'MIGRATION_041_NOT_LOGIN_ROLE: Target role % (%) must have LOGIN privilege (rolcanlogin = true).', v_target_role, v_target_label
                USING ERRCODE = '42501';
        END IF;

        IF v_role_rec.rolsuper OR v_role_rec.rolbypassrls THEN
            RAISE EXCEPTION 'MIGRATION_041_PRIVILEGED_ROLE_FORBIDDEN: Target role % (%) cannot be SUPERUSER or BYPASSRLS.', v_target_role, v_target_label
                USING ERRCODE = '42501';
        END IF;
    END LOOP;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        RAISE EXCEPTION 'MIGRATION_041_MISSING_SERVICE_ROLE: Role service_role must exist before granting audited elevated worker membership.'
            USING ERRCODE = '42704';
    END IF;

    -- Runtime principal: ONLY bt_app_runtime, NEVER service_role or bt_replay_cleanup
    EXECUTE format('ALTER ROLE %I NOINHERIT;', v_runtime_login_role);
    EXECUTE format('GRANT bt_app_runtime TO %I;', v_runtime_login_role);

    BEGIN
        EXECUTE format('REVOKE service_role FROM %I;', v_runtime_login_role);
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    IF EXISTS (
        SELECT 1
        FROM pg_auth_members am
        JOIN pg_roles r ON r.oid = am.roleid
        JOIN pg_roles m ON m.oid = am.member
        WHERE r.rolname = 'service_role'
          AND m.rolname = v_runtime_login_role
    ) THEN
        RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_MEMBERSHIP_REMAINS: Runtime role % still holds service_role and % lacks privilege to revoke it.', v_runtime_login_role, current_user
            USING ERRCODE = '42501';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
        BEGIN
            EXECUTE format('REVOKE bt_replay_cleanup FROM %I;', v_runtime_login_role);
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END;
        IF EXISTS (
            SELECT 1
            FROM pg_auth_members am
            JOIN pg_roles r ON r.oid = am.roleid
            JOIN pg_roles m ON m.oid = am.member
            WHERE r.rolname = 'bt_replay_cleanup'
              AND m.rolname = v_runtime_login_role
        ) THEN
            RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_MEMBERSHIP_REMAINS: Runtime role % still holds bt_replay_cleanup and % lacks privilege to revoke it.', v_runtime_login_role, current_user
                USING ERRCODE = '42501';
        END IF;
    END IF;

    -- Worker principal: ONLY service_role, NEVER bt_app_runtime or bt_replay_cleanup
    EXECUTE format('ALTER ROLE %I NOINHERIT;', v_worker_login_role);
    EXECUTE format('GRANT service_role TO %I;', v_worker_login_role);

    BEGIN
        EXECUTE format('REVOKE bt_app_runtime FROM %I;', v_worker_login_role);
    EXCEPTION WHEN insufficient_privilege THEN
        NULL;
    END;
    IF EXISTS (
        SELECT 1
        FROM pg_auth_members am
        JOIN pg_roles r ON r.oid = am.roleid
        JOIN pg_roles m ON m.oid = am.member
        WHERE r.rolname = 'bt_app_runtime'
          AND m.rolname = v_worker_login_role
    ) THEN
        RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_MEMBERSHIP_REMAINS: Worker role % still holds bt_app_runtime and % lacks privilege to revoke it.', v_worker_login_role, current_user
            USING ERRCODE = '42501';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
        BEGIN
            EXECUTE format('REVOKE bt_replay_cleanup FROM %I;', v_worker_login_role);
        EXCEPTION WHEN insufficient_privilege THEN
            NULL;
        END;
        IF EXISTS (
            SELECT 1
            FROM pg_auth_members am
            JOIN pg_roles r ON r.oid = am.roleid
            JOIN pg_roles m ON m.oid = am.member
            WHERE r.rolname = 'bt_replay_cleanup'
              AND m.rolname = v_worker_login_role
        ) THEN
            RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_MEMBERSHIP_REMAINS: Worker role % still holds bt_replay_cleanup and % lacks privilege to revoke it.', v_worker_login_role, current_user
                USING ERRCODE = '42501';
        END IF;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 3. Tenant helper functions & schema/function privileges for bt_app_runtime
-- -----------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION public.current_app_tenant_slug()
RETURNS text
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
        RETURN (SELECT slug FROM public.tenants WHERE id = v_val::uuid LIMIT 1);
    END IF;
    RETURN (SELECT slug FROM public.tenants WHERE slug = v_val LIMIT 1);
EXCEPTION WHEN others THEN
    RETURN NULL;
END;
$$;

GRANT USAGE ON SCHEMA public TO bt_app_runtime;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE 'GRANT USAGE ON SCHEMA public TO service_role;';
    END IF;
    IF to_regprocedure('public.current_app_tenant_uuid()') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.current_app_tenant_uuid() TO bt_app_runtime;
    END IF;
    IF to_regprocedure('public.try_cast_uuid(text)') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.try_cast_uuid(text) TO bt_app_runtime;
    END IF;
    IF to_regprocedure('public.current_app_tenant_slug()') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.current_app_tenant_slug() TO bt_app_runtime;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 3b. Companion tenant-scoped runtime privileges & fail-closed RLS policies
--     for Core tables accessed by SaaSBillingRepository under `bt_app_runtime`
--     (`tenants`, `payment_intents`, `payment_outbox_events`, `shop_subscriptions`).
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    v_has_slug BOOLEAN;
    v_has_tid BOOLEAN;
BEGIN
    IF to_regclass('public.tenants') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT ON TABLE public.tenants TO bt_app_runtime;';
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT ON TABLE public.tenants TO service_role;';
        END IF;
        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_tenants ON public.tenants;';
        EXECUTE 'CREATE POLICY bt_app_runtime_select_tenants ON public.tenants AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND (id = public.current_app_tenant_uuid() OR slug = public.current_app_tenant_slug()));';
    END IF;

    IF to_regclass('public.payment_intents') IS NOT NULL THEN
        EXECUTE 'ALTER TABLE public.payment_intents ENABLE ROW LEVEL SECURITY;';
        EXECUTE 'ALTER TABLE public.payment_intents FORCE ROW LEVEL SECURITY;';
        EXECUTE 'REVOKE ALL ON TABLE public.payment_intents FROM PUBLIC;';
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            EXECUTE 'REVOKE ALL ON TABLE public.payment_intents FROM anon;';
        END IF;
        EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.payment_intents TO bt_app_runtime;';
        EXECUTE 'REVOKE DELETE, TRUNCATE ON TABLE public.payment_intents FROM bt_app_runtime;';
        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_tenant_payment_intents ON public.payment_intents;';
        EXECUTE 'CREATE POLICY bt_app_runtime_tenant_payment_intents ON public.payment_intents AS PERMISSIVE FOR ALL TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND (tenant_id = current_setting(''app.current_tenant_id'', true)::text OR tenant_id = public.current_app_tenant_slug())) WITH CHECK (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND (tenant_id = current_setting(''app.current_tenant_id'', true)::text OR tenant_id = public.current_app_tenant_slug()));';
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.payment_intents TO service_role;';
            EXECUTE 'DROP POLICY IF EXISTS service_role_all_payment_intents ON public.payment_intents;';
            EXECUTE 'CREATE POLICY service_role_all_payment_intents ON public.payment_intents AS PERMISSIVE FOR ALL TO service_role USING (true) WITH CHECK (true);';
        END IF;
    END IF;

    IF to_regclass('public.payment_outbox_events') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT, INSERT ON TABLE public.payment_outbox_events TO bt_app_runtime;';
        EXECUTE 'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.payment_outbox_events FROM bt_app_runtime;';
        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_tenant_payment_outbox_events ON public.payment_outbox_events;';
        EXECUTE 'CREATE POLICY bt_app_runtime_tenant_payment_outbox_events ON public.payment_outbox_events AS PERMISSIVE FOR ALL TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND (canonical_tenant_id = current_setting(''app.current_tenant_id'', true)::text OR canonical_tenant_id = public.current_app_tenant_slug())) WITH CHECK (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND (canonical_tenant_id = current_setting(''app.current_tenant_id'', true)::text OR canonical_tenant_id = public.current_app_tenant_slug()));';
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.payment_outbox_events TO service_role;';
        END IF;
    END IF;

    IF to_regclass('public.shop_subscriptions') IS NOT NULL THEN
        EXECUTE 'GRANT SELECT ON TABLE public.shop_subscriptions TO bt_app_runtime;';
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE 'GRANT SELECT, INSERT, UPDATE ON TABLE public.shop_subscriptions TO service_role;';
            EXECUTE 'DROP POLICY IF EXISTS service_role_all_shop_subscriptions ON public.shop_subscriptions;';
            EXECUTE 'CREATE POLICY service_role_all_shop_subscriptions ON public.shop_subscriptions AS PERMISSIVE FOR ALL TO service_role USING (true) WITH CHECK (true);';
        END IF;
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'shop_subscriptions' AND column_name = 'tenant_slug'
        ) INTO v_has_slug;
        SELECT EXISTS (
            SELECT 1 FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = 'shop_subscriptions' AND column_name = 'tenant_id'
        ) INTO v_has_tid;
        EXECUTE 'DROP POLICY IF EXISTS bt_app_runtime_select_shop_subscriptions ON public.shop_subscriptions;';
        IF v_has_slug THEN
            EXECUTE 'CREATE POLICY bt_app_runtime_select_shop_subscriptions ON public.shop_subscriptions AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND lower(tenant_slug) = lower(COALESCE(public.current_app_tenant_slug(), '''')));';
        ELSIF v_has_tid THEN
            EXECUTE 'CREATE POLICY bt_app_runtime_select_shop_subscriptions ON public.shop_subscriptions AS PERMISSIVE FOR SELECT TO bt_app_runtime USING (NULLIF(current_setting(''app.current_tenant_id'', true), '''') IS NOT NULL AND tenant_id::text = COALESCE(public.current_app_tenant_uuid()::text, ''''));';
        END IF;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 4. Guarantee anon and authenticated are NEVER members of privileged/runtime roles
-- -----------------------------------------------------------------------------
DO $$
DECLARE
    target_role TEXT;
    member_role TEXT;
BEGIN
    FOREACH target_role IN ARRAY ARRAY['bt_app_runtime', 'service_role', 'bt_replay_cleanup']
    LOOP
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = target_role) THEN
            FOREACH member_role IN ARRAY ARRAY['anon', 'authenticated']
            LOOP
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = member_role) THEN
                    BEGIN
                        EXECUTE format('REVOKE %I FROM %I;', target_role, member_role);
                    EXCEPTION WHEN insufficient_privilege THEN
                        NULL;
                    END;
                    IF EXISTS (
                        SELECT 1
                        FROM pg_auth_members am
                        JOIN pg_roles r ON r.oid = am.roleid
                        JOIN pg_roles m ON m.oid = am.member
                        WHERE r.rolname = target_role
                          AND m.rolname = member_role
                    ) THEN
                        RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_MEMBERSHIP_REMAINS: Role % still holds forbidden membership in % and % lacks privilege to revoke it.', member_role, target_role, current_user
                            USING ERRCODE = '42501';
                    END IF;
                END IF;
            END LOOP;
        END IF;
    END LOOP;
END
$$;

COMMIT;
