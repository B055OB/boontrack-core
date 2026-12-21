-- Supabase-safe Migration 032: authoritative payment HMAC replay nonce store.
-- Runtime explicitly assumes service_role for each atomic nonce claim.
-- No custom OWNER roles or ALTER OWNER statements are used.
-- No references or operations against public.orders or public.payment_intents.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $preflight$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role' AND rolbypassrls) THEN
        RAISE EXCEPTION 'Required service_role with BYPASSRLS is missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        RAISE EXCEPTION 'Required Supabase anon role is missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        RAISE EXCEPTION 'Required Supabase authenticated role is missing';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND (rolsuper OR rolbypassrls)) THEN
        RAISE EXCEPTION 'Migration executor % must have BYPASSRLS or SUPERUSER for the SECURITY DEFINER purge function', current_user;
    END IF;
END
$preflight$;

CREATE TABLE IF NOT EXISTS public.payment_hmac_replay_nonces (
    id BIGSERIAL PRIMARY KEY,
    key_id VARCHAR(128) NOT NULL,
    nonce VARCHAR(128) NOT NULL,
    actor_principal VARCHAR(255) NOT NULL,
    canonical_tenant_id VARCHAR(64) NOT NULL,
    order_id VARCHAR(128) NOT NULL,
    http_method VARCHAR(16) NOT NULL,
    canonical_path TEXT NOT NULL,
    request_timestamp BIGINT NOT NULL,
    body_sha256 CHAR(64) NOT NULL,
    consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT uq_payment_hmac_replay_key_nonce UNIQUE (key_id, nonce),
    CONSTRAINT chk_payment_hmac_replay_non_empty CHECK (
        BTRIM(key_id) <> '' AND BTRIM(nonce) <> ''
        AND BTRIM(actor_principal) <> '' AND BTRIM(canonical_tenant_id) <> ''
        AND BTRIM(order_id) <> '' AND BTRIM(http_method) <> ''
        AND BTRIM(canonical_path) <> '' AND LENGTH(BTRIM(body_sha256)) = 64
    ),
    CONSTRAINT chk_payment_hmac_replay_active_window
        CHECK (expires_at >= consumed_at + INTERVAL '600 seconds')
);

CREATE TABLE IF NOT EXISTS public.payment_hmac_replay_cleanup_audit_log (
    audit_id BIGSERIAL PRIMARY KEY,
    executed_by_role VARCHAR(128) NOT NULL,
    deleted_row_count INTEGER NOT NULL CHECK (deleted_row_count >= 0),
    cutoff_expires_at TIMESTAMPTZ NOT NULL,
    min_deleted_expires_at TIMESTAMPTZ,
    max_deleted_expires_at TIMESTAMPTZ,
    executed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_payment_hmac_replay_expires_at
    ON public.payment_hmac_replay_nonces (expires_at);
CREATE INDEX IF NOT EXISTS idx_payment_hmac_replay_order_tenant
    ON public.payment_hmac_replay_nonces (canonical_tenant_id, order_id);

CREATE OR REPLACE FUNCTION public.enforce_payment_replay_nonces_retention_guard()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER
AS $nonce_guard$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'NONCE_TABLE_IMMUTABLE: UPDATE is prohibited.' USING ERRCODE = '42501';
    ELSIF TG_OP = 'DELETE' THEN
        IF current_setting('app.payment_replay_cleanup', TRUE) IS DISTINCT FROM 'on' THEN
            RAISE EXCEPTION 'NONCE_DELETE_FORBIDDEN: use the audited retention function.' USING ERRCODE = '42501';
        END IF;
        IF OLD.expires_at >= (NOW() - INTERVAL '90 days') THEN
            RAISE EXCEPTION 'FORENSIC_RETENTION_ACTIVE: nonce id=% is within 90-day retention.', OLD.id
                USING ERRCODE = '42501';
        END IF;
        RETURN OLD;
    END IF;
    RETURN NULL;
END;
$nonce_guard$;

CREATE OR REPLACE FUNCTION public.enforce_payment_replay_cleanup_audit_immutable()
RETURNS TRIGGER LANGUAGE plpgsql SECURITY INVOKER
AS $audit_guard$
BEGIN
    RAISE EXCEPTION 'CLEANUP_AUDIT_IMMUTABLE: % is prohibited.', TG_OP USING ERRCODE = '42501';
END;
$audit_guard$;

-- Function remains owned by the migration executor; no OWNER TO role transfer.
CREATE OR REPLACE FUNCTION public.purge_expired_payment_replay_nonces(p_batch_limit INTEGER DEFAULT 5000)
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $purge$
DECLARE
    v_cutoff TIMESTAMPTZ := NOW() - INTERVAL '90 days';
    v_deleted INTEGER := 0;
    v_min_exp TIMESTAMPTZ;
    v_max_exp TIMESTAMPTZ;
BEGIN
    IF current_setting('role', TRUE) IS DISTINCT FROM 'service_role' THEN
        RAISE EXCEPTION 'PURGE_ROLE_UNAUTHORIZED: explicit service_role transaction required.'
            USING ERRCODE = '42501';
    END IF;
    PERFORM set_config('app.payment_replay_cleanup', 'on', TRUE);

    WITH candidate_rows AS (
        SELECT id FROM public.payment_hmac_replay_nonces
        WHERE expires_at < v_cutoff
        ORDER BY expires_at ASC
        LIMIT GREATEST(1, LEAST(COALESCE(p_batch_limit, 5000), 50000))
        FOR UPDATE SKIP LOCKED
    ),
    deleted_rows AS (
        DELETE FROM public.payment_hmac_replay_nonces AS target
        USING candidate_rows AS candidate
        WHERE target.id = candidate.id
        RETURNING target.expires_at
    )
    SELECT COUNT(*)::INTEGER, MIN(expires_at), MAX(expires_at)
    INTO v_deleted, v_min_exp, v_max_exp
    FROM deleted_rows;

    PERFORM set_config('app.payment_replay_cleanup', 'off', TRUE);
    INSERT INTO public.payment_hmac_replay_cleanup_audit_log (
        executed_by_role, deleted_row_count, cutoff_expires_at,
        min_deleted_expires_at, max_deleted_expires_at, executed_at
    )
    VALUES ('service_role', COALESCE(v_deleted, 0), v_cutoff, v_min_exp, v_max_exp, NOW());
    RETURN COALESCE(v_deleted, 0);
END;
$purge$;

DO $nonce_trigger$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'trg_payment_hmac_replay_immutability'
          AND tgrelid = 'public.payment_hmac_replay_nonces'::regclass
          AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_payment_hmac_replay_immutability
        BEFORE UPDATE OR DELETE ON public.payment_hmac_replay_nonces
        FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_replay_nonces_retention_guard();
    END IF;
END
$nonce_trigger$;

DO $audit_trigger$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_trigger
        WHERE tgname = 'trg_payment_replay_cleanup_audit_immutable'
          AND tgrelid = 'public.payment_hmac_replay_cleanup_audit_log'::regclass
          AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_payment_replay_cleanup_audit_immutable
        BEFORE UPDATE OR DELETE ON public.payment_hmac_replay_cleanup_audit_log
        FOR EACH ROW EXECUTE FUNCTION public.enforce_payment_replay_cleanup_audit_immutable();
    END IF;
END
$audit_trigger$;

ALTER TABLE public.payment_hmac_replay_nonces ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.payment_hmac_replay_nonces FORCE ROW LEVEL SECURITY;
ALTER TABLE public.payment_hmac_replay_cleanup_audit_log ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.payment_hmac_replay_cleanup_audit_log FORCE ROW LEVEL SECURITY;

DO $nonce_policy$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'payment_hmac_replay_nonces'
          AND policyname = 'service_role_all_payment_hmac_replay_nonces'
    ) THEN
        CREATE POLICY service_role_all_payment_hmac_replay_nonces
        ON public.payment_hmac_replay_nonces AS PERMISSIVE FOR ALL TO service_role
        USING (TRUE) WITH CHECK (TRUE);
    END IF;
END
$nonce_policy$;

DO $audit_policy$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public' AND tablename = 'payment_hmac_replay_cleanup_audit_log'
          AND policyname = 'service_role_all_payment_hmac_replay_cleanup_audit_log'
    ) THEN
        CREATE POLICY service_role_all_payment_hmac_replay_cleanup_audit_log
        ON public.payment_hmac_replay_cleanup_audit_log AS PERMISSIVE FOR ALL TO service_role
        USING (TRUE) WITH CHECK (TRUE);
    END IF;
END
$audit_policy$;

-- Revoke broad default ACLs, including any service_role defaults, then grant minimum access.
REVOKE ALL PRIVILEGES ON TABLE public.payment_hmac_replay_nonces
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL PRIVILEGES ON TABLE public.payment_hmac_replay_cleanup_audit_log
    FROM PUBLIC, anon, authenticated, service_role;
GRANT SELECT, INSERT ON TABLE public.payment_hmac_replay_nonces TO service_role;
GRANT SELECT ON TABLE public.payment_hmac_replay_cleanup_audit_log TO service_role;

REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_nonces_id_seq
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL PRIVILEGES ON SEQUENCE public.payment_hmac_replay_cleanup_audit_log_audit_id_seq
    FROM PUBLIC, anon, authenticated, service_role;
GRANT USAGE, SELECT ON SEQUENCE public.payment_hmac_replay_nonces_id_seq TO service_role;
-- Audit sequence is used only by the SECURITY DEFINER function owner.

REVOKE ALL PRIVILEGES ON FUNCTION public.enforce_payment_replay_nonces_retention_guard()
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL PRIVILEGES ON FUNCTION public.enforce_payment_replay_cleanup_audit_immutable()
    FROM PUBLIC, anon, authenticated, service_role;
REVOKE ALL PRIVILEGES ON FUNCTION public.purge_expired_payment_replay_nonces(INTEGER)
    FROM PUBLIC, anon, authenticated, service_role;
GRANT EXECUTE ON FUNCTION public.purge_expired_payment_replay_nonces(INTEGER) TO service_role;

COMMENT ON TABLE public.payment_hmac_replay_nonces IS
    'Authoritative anti-replay store. service_role has SELECT/INSERT only; purges are audited and limited to rows expired >90 days.';
COMMENT ON TABLE public.payment_hmac_replay_cleanup_audit_log IS
    'Append-only audit trail of retention purges.';

COMMIT;
