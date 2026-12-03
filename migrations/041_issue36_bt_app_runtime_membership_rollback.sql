-- =============================================================================
-- REVIEW-ONLY ARTIFACT: EMERGENCY BREAK-GLASS ONLY — Rollback for Migration 041
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CORE SECURITY + CCC AUTHORIZATION.
--
-- Non-destructive break-glass rollback:
--   - Validates explicit session settings `app.bt_runtime_login_role` and
--     `app.bt_worker_login_role` fail-closed using the exact same safety checks
--     as Migration 041 forward.
--   - Revokes `bt_app_runtime`, `service_role`, and `bt_replay_cleanup`
--     membership ONLY from the validated runtime and worker login roles.
--   - Does NOT drop `bt_app_runtime` or `service_role` (referenced by Migration 040
--     RLS policies) and NEVER drops tables, truncates data, or deletes rows.
--   - Does NOT grant `bt_app_runtime`, `service_role`, or `bt_replay_cleanup` to
--     `anon` or `authenticated`.
-- =============================================================================

BEGIN;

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
    IF current_user IN ('anon', 'authenticated') THEN
        RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_FORBIDDEN_ROLE: Rollback cannot execute as %.', current_user
            USING ERRCODE = '42501';
    END IF;

    v_runtime_login_role := NULLIF(btrim(current_setting('app.bt_runtime_login_role', true)), '');
    IF v_runtime_login_role IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_MISSING_RUNTIME_LOGIN_ROLE: Session setting app.bt_runtime_login_role must be set explicitly before rollback.'
            USING ERRCODE = '22023';
    END IF;

    v_worker_login_role := NULLIF(btrim(current_setting('app.bt_worker_login_role', true)), '');
    IF v_worker_login_role IS NULL THEN
        RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_MISSING_WORKER_LOGIN_ROLE: Session setting app.bt_worker_login_role must be set explicitly before rollback.'
            USING ERRCODE = '22023';
    END IF;

    IF lower(v_runtime_login_role) = lower(v_worker_login_role) THEN
        RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_IDENTICAL_PRINCIPALS_FORBIDDEN: app.bt_runtime_login_role and app.bt_worker_login_role must differ (got %).', v_runtime_login_role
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
            RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_FORBIDDEN_TARGET_ROLE: Refusing % pointing to administrative or internal role %.', v_target_label, v_target_role
                USING ERRCODE = '42501';
        END IF;

        SELECT rolname, rolcanlogin, rolsuper, rolbypassrls
          INTO v_role_rec
          FROM pg_roles
         WHERE rolname = v_target_role;

        IF NOT FOUND THEN
            RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_ROLE_NOT_FOUND: Target role % (%) does not exist in pg_roles.', v_target_role, v_target_label
                USING ERRCODE = '42704';
        END IF;

        IF NOT v_role_rec.rolcanlogin THEN
            RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_NOT_LOGIN_ROLE: Target role % (%) must have LOGIN privilege.', v_target_role, v_target_label
                USING ERRCODE = '42501';
        END IF;

        IF v_role_rec.rolsuper OR v_role_rec.rolbypassrls THEN
            RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_PRIVILEGED_ROLE_FORBIDDEN: Target role % (%) cannot be SUPERUSER or BYPASSRLS.', v_target_role, v_target_label
                USING ERRCODE = '42501';
        END IF;

        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_app_runtime') THEN
            BEGIN
                EXECUTE format('REVOKE bt_app_runtime FROM %I;', v_target_role);
            EXCEPTION WHEN insufficient_privilege THEN
                NULL;
            END;
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members am
                JOIN pg_roles r ON r.oid = am.roleid
                JOIN pg_roles m ON m.oid = am.member
                WHERE r.rolname = 'bt_app_runtime'
                  AND m.rolname = v_target_role
            ) THEN
                RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_REVOKE_FAILED: Role % still holds bt_app_runtime and % lacks privilege to revoke it.', v_target_role, current_user
                    USING ERRCODE = '42501';
            END IF;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            BEGIN
                EXECUTE format('REVOKE service_role FROM %I;', v_target_role);
            EXCEPTION WHEN insufficient_privilege THEN
                NULL;
            END;
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members am
                JOIN pg_roles r ON r.oid = am.roleid
                JOIN pg_roles m ON m.oid = am.member
                WHERE r.rolname = 'service_role'
                  AND m.rolname = v_target_role
            ) THEN
                RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_REVOKE_FAILED: Role % still holds service_role and % lacks privilege to revoke it.', v_target_role, current_user
                    USING ERRCODE = '42501';
            END IF;
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bt_replay_cleanup') THEN
            BEGIN
                EXECUTE format('REVOKE bt_replay_cleanup FROM %I;', v_target_role);
            EXCEPTION WHEN insufficient_privilege THEN
                NULL;
            END;
            IF EXISTS (
                SELECT 1
                FROM pg_auth_members am
                JOIN pg_roles r ON r.oid = am.roleid
                JOIN pg_roles m ON m.oid = am.member
                WHERE r.rolname = 'bt_replay_cleanup'
                  AND m.rolname = v_target_role
            ) THEN
                RAISE EXCEPTION 'MIGRATION_041_ROLLBACK_REVOKE_FAILED: Role % still holds bt_replay_cleanup and % lacks privilege to revoke it.', v_target_role, current_user
                    USING ERRCODE = '42501';
            END IF;
        END IF;
    END LOOP;
END
$$;

COMMIT;
