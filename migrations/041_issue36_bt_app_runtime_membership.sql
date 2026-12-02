-- =============================================================================
-- REVIEW-ONLY ARTIFACT: Migration 041 — Security Issue #36 Role Membership & NOINHERIT Hardening
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CCC AUTHORIZATION.
--
-- Purpose (Tahap A — bt_app_runtime Runtime Membership & Least-Privilege Inheritance):
--   1. Ensure `bt_app_runtime` is strictly `NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE`.
--   2. Fail closed if executed under `anon` or `authenticated`.
--   3. Configure `NOINHERIT` on `CURRENT_USER` (the application connection principal)
--      and `GRANT bt_app_runtime TO CURRENT_USER;` so the connection principal never
--      inherits `bt_app_runtime` privileges implicitly without an explicit
--      `SET LOCAL ROLE bt_app_runtime;` inside `tenant_transaction()` /
--      `get_tenant_db_connection()` / `get_worker_db_connection(..., elevated=False)`.
--   4. Guarantee `USAGE ON SCHEMA public` and helper function `EXECUTE` for
--      `bt_app_runtime`.
--   5. Ensure `anon` and `authenticated` are NOT members of `bt_app_runtime`,
--      `service_role`, or `bt_replay_cleanup`.
-- =============================================================================

BEGIN;

-- -----------------------------------------------------------------------------
-- 1. Enforce fail-closed non-login, non-superuser, non-bypassrls attributes on bt_app_runtime
-- -----------------------------------------------------------------------------
DO $$
BEGIN
    IF current_user IN ('anon', 'authenticated') THEN
        RAISE EXCEPTION 'MIGRATION_041_FORBIDDEN_ROLE: Migration 041 cannot execute as %.', current_user
            USING ERRCODE = '42501';
    END IF;

    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
        CREATE ROLE bt_app_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    ELSE
        ALTER ROLE bt_app_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE;
    END IF;
END
$$;

-- -----------------------------------------------------------------------------
-- 2. Enforce NOINHERIT on connection principal (CURRENT_USER) and grant bt_app_runtime
-- -----------------------------------------------------------------------------
ALTER ROLE CURRENT_USER NOINHERIT;
GRANT bt_app_runtime TO CURRENT_USER;

-- -----------------------------------------------------------------------------
-- 3. Schema USAGE & tenant helper EXECUTE grants for bt_app_runtime
-- -----------------------------------------------------------------------------
GRANT USAGE ON SCHEMA public TO bt_app_runtime;

DO $$
BEGIN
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
                    EXECUTE format('REVOKE %I FROM %I;', target_role, member_role);
                END IF;
            END LOOP;
        END IF;
    END LOOP;
END
$$;

COMMIT;
