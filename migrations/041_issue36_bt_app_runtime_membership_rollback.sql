-- =============================================================================
-- REVIEW-ONLY ARTIFACT: EMERGENCY BREAK-GLASS ONLY — Rollback for Migration 041
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CORE SECURITY + CCC AUTHORIZATION.
--
-- Non-destructive break-glass rollback:
--   - Revokes `bt_app_runtime` role membership from `CURRENT_USER`.
--   - Does NOT drop `bt_app_runtime` (which is still referenced by Migration 040 RLS policies)
--     and NEVER drops tables, truncates data, or deletes rows.
--   - Does NOT grant `bt_app_runtime`, `service_role`, or `bt_replay_cleanup` to
--     `anon` or `authenticated`.
-- =============================================================================

BEGIN;

DO $$
BEGIN
    IF current_user IN ('anon', 'authenticated') THEN
        RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_FORBIDDEN_ROLE: Rollback cannot execute as %.', current_user
            USING ERRCODE = '42501';
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
        EXECUTE format('REVOKE bt_app_runtime FROM %I;', current_user);
    END IF;
END
$$;

COMMIT;
