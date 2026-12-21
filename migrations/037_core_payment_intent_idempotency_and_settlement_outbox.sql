-- =============================================================================
-- Migration 037: Core Payment Intent Idempotency & Settlement Outbox
-- Track A.2 / Account 2 — Durable Payment Initiation & Unknown-Outcome Saga
--
-- Invariants:
--   1. ZERO DDL against public.orders (Inbox-owned table; strictly protected).
--   2. Expands Core-owned public.payment_intents:
--      - idempotency_key VARCHAR(255) with UNIQUE constraint
--      - request_fingerprint VARCHAR(128)
--      - initiation_state VARCHAR(64) NOT NULL DEFAULT 'INITIATING'
--        CHECK (initiation_state IN ('INITIATING', 'ACTIVE', 'PROVIDER_UNKNOWN', 'PAID', 'EXPIRED', 'CANCELLED', 'QUARANTINED_LATE_SETTLEMENT'))
--      - Preserves existing nullable qr_string & expires_at columns (no DROP NOT NULL).
--      - Explicitly backfills historical rows BEFORE setting DEFAULT 'INITIATING' and NOT NULL:
--          * PAID / SETTLED (2 Prod rows)              -> 'PAID'
--          * CANCELLED / FAILED / VOID                 -> 'CANCELLED'
--          * EXPIRED or expires_at <= CURRENT_TIMESTAMP
--            (1,441 Prod PENDING+QR & 3 PENDING no-QR) -> 'EXPIRED' (terminal / fail-closed)
--          * Future ACTIVE/PENDING with QR             -> 'ACTIVE'
--          * Remaining ambiguous rows                  -> 'PROVIDER_UNKNOWN' (fail-closed)
--      - Omits redundant idx_payment_intents_idempotency_key (covered by UNIQUE constraint).
--   3. Lock-risk evaluation:
--      - Single transaction uses SET LOCAL lock_timeout = '5s' and statement_timeout = '30s'
--        to fail fast rather than queue checkout traffic.
--      - For Production's current 1,446-row public.payment_intents table, ALTER TABLE,
--        backfill UPDATE, CHECK/UNIQUE constraints, and non-concurrent CREATE INDEX run
--        atomically in milliseconds. If table size grows materially (e.g. >100k rows),
--        split CREATE INDEX CONCURRENTLY outside BEGIN/COMMIT and use
--        ADD CONSTRAINT ... NOT VALID followed by VALIDATE CONSTRAINT.
--   4. Creates Core-owned public.payment_outbox_events:
--      - event_id VARCHAR(128) NOT NULL UNIQUE
--      - aggregate_id VARCHAR(150)
--      - event_type VARCHAR(64) NOT NULL
--      - payload JSONB NOT NULL DEFAULT '{}'::jsonb
--      - signature VARCHAR(255)
--      - delivery_status VARCHAR(32) NOT NULL DEFAULT 'PENDING'
--      - retry_count INT NOT NULL DEFAULT 0
--      - next_retry_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
--      - delivered_at TIMESTAMPTZ
--      - Strict Row Level Security (ENABLE + FORCE RLS) with service_role policy
--        and explicit REVOKE from anon/authenticated roles when present.
-- =============================================================================

BEGIN;

SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '30s';

-- 1. Ensure public.payment_intents table exists with base columns
CREATE TABLE IF NOT EXISTS public.payment_intents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id VARCHAR(100) NOT NULL,
    order_id VARCHAR(150) NOT NULL,
    amount BIGINT NOT NULL,
    unique_code INT NOT NULL DEFAULT 0,
    total_amount BIGINT NOT NULL,
    qr_string TEXT,
    qr_image_url TEXT,
    status VARCHAR(50) DEFAULT 'PENDING',
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_payment_intent_tenant_order UNIQUE (tenant_id, order_id)
);

-- 2. Expand public.payment_intents with Idempotency & Initiation State columns
--    Add initiation_state nullable first (no raw DEFAULT 'INITIATING' on legacy rows).
--    qr_string and expires_at are already nullable in Production; no DROP NOT NULL emitted.
ALTER TABLE public.payment_intents
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(255),
    ADD COLUMN IF NOT EXISTS request_fingerprint VARCHAR(128),
    ADD COLUMN IF NOT EXISTS initiation_state VARCHAR(64),
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP;

-- Explicit, idempotent backfill for historical rows (only touches rows where initiation_state IS NULL).
--   - PAID / SETTLED (2 Prod rows with QR) -> 'PAID' (wins over stale expires_at)
--   - CANCELLED / FAILED / VOID -> 'CANCELLED'
--   - EXPIRED or expires_at <= CURRENT_TIMESTAMP (1,441 PENDING+QR and 3 PENDING without QR) -> 'EXPIRED'
--     (terminal & fail-closed: payment.py returns 409 and never replays as ACTIVE or auto-issues new QR)
--   - Non-expired ACTIVE/PENDING with non-empty QR -> 'ACTIVE'
--   - Any remaining ambiguous row (e.g. non-expired without QR) -> 'PROVIDER_UNKNOWN' (fail-closed)
UPDATE public.payment_intents
SET initiation_state = CASE
    WHEN UPPER(COALESCE(status, '')) IN ('PAID', 'SETTLED') THEN 'PAID'
    WHEN UPPER(COALESCE(status, '')) IN ('CANCELLED', 'FAILED', 'VOID') THEN 'CANCELLED'
    WHEN UPPER(COALESCE(status, '')) = 'EXPIRED' THEN 'EXPIRED'
    WHEN expires_at IS NOT NULL AND expires_at <= CURRENT_TIMESTAMP THEN 'EXPIRED'
    WHEN (
        NULLIF(BTRIM(COALESCE(qr_string, '')), '') IS NOT NULL
        OR NULLIF(BTRIM(COALESCE(qr_image_url, '')), '') IS NOT NULL
    )
      AND expires_at IS NOT NULL
      AND expires_at > CURRENT_TIMESTAMP
      AND UPPER(COALESCE(status, '')) IN ('ACTIVE', 'PENDING')
        THEN 'ACTIVE'
    ELSE 'PROVIDER_UNKNOWN'
END
WHERE initiation_state IS NULL;

-- Apply default and NOT NULL only after historical backfill completes.
ALTER TABLE public.payment_intents
    ALTER COLUMN initiation_state SET DEFAULT 'INITIATING',
    ALTER COLUMN initiation_state SET NOT NULL;

-- Idempotency Unique Constraint & Index
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_payment_intents_idempotency_key'
          AND conrelid = 'public.payment_intents'::regclass
    ) THEN
        ALTER TABLE public.payment_intents
            ADD CONSTRAINT uq_payment_intents_idempotency_key UNIQUE (idempotency_key);
    END IF;
END $$;

-- Initiation State Check Constraint
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'chk_payment_intents_initiation_state'
          AND conrelid = 'public.payment_intents'::regclass
    ) THEN
        ALTER TABLE public.payment_intents
            ADD CONSTRAINT chk_payment_intents_initiation_state
            CHECK (initiation_state IN (
                'INITIATING',
                'ACTIVE',
                'PROVIDER_UNKNOWN',
                'PAID',
                'EXPIRED',
                'CANCELLED',
                'QUARANTINED_LATE_SETTLEMENT'
            ));
    END IF;
END $$;

-- Note: uq_payment_intents_idempotency_key already creates a unique B-tree index;
-- redundant idx_payment_intents_idempotency_key is intentionally omitted.
CREATE INDEX IF NOT EXISTS idx_payment_intents_fingerprint
    ON public.payment_intents (request_fingerprint);
CREATE INDEX IF NOT EXISTS idx_payment_intents_initiation_state
    ON public.payment_intents (initiation_state);

-- 3. Create Core-owned public.payment_outbox_events
CREATE TABLE IF NOT EXISTS public.payment_outbox_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    event_id VARCHAR(128) NOT NULL DEFAULT gen_random_uuid()::text,
    aggregate_id VARCHAR(150),
    event_type VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    signature VARCHAR(255),
    canonical_tenant_id VARCHAR(100),
    order_id VARCHAR(150),
    payment_intent_id UUID,
    provider VARCHAR(64),
    provider_event_id VARCHAR(150),
    idempotency_key VARCHAR(255),
    provenance_envelope JSONB DEFAULT '{}'::jsonb,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    attempt_count INT NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    locked_by VARCHAR(100),
    locked_at TIMESTAMPTZ,
    last_error TEXT,
    delivery_status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    retry_count INT NOT NULL DEFAULT 0,
    next_retry_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    delivered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_payment_outbox_events_event_id UNIQUE (event_id),
    CONSTRAINT uq_payment_outbox_events_idempotency_key UNIQUE (idempotency_key),
    CONSTRAINT chk_payment_outbox_delivery_status
        CHECK (delivery_status IN ('PENDING', 'DELIVERED', 'FAILED', 'DEAD_LETTER'))
);

-- Ensure all Core settlement & outbox dispatcher columns exist if table pre-existed
ALTER TABLE public.payment_outbox_events
    ALTER COLUMN event_id SET DEFAULT gen_random_uuid()::text,
    ADD COLUMN IF NOT EXISTS canonical_tenant_id VARCHAR(100),
    ADD COLUMN IF NOT EXISTS order_id VARCHAR(150),
    ADD COLUMN IF NOT EXISTS payment_intent_id UUID,
    ADD COLUMN IF NOT EXISTS provider VARCHAR(64),
    ADD COLUMN IF NOT EXISTS provider_event_id VARCHAR(150),
    ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(255),
    ADD COLUMN IF NOT EXISTS provenance_envelope JSONB DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS status VARCHAR(32) NOT NULL DEFAULT 'PENDING',
    ADD COLUMN IF NOT EXISTS attempt_count INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ADD COLUMN IF NOT EXISTS locked_by VARCHAR(100),
    ADD COLUMN IF NOT EXISTS locked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_error TEXT;

-- Ensure explicit UNIQUE constraint on idempotency_key for ON CONFLICT (idempotency_key) DO NOTHING parity
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_payment_outbox_events_idempotency_key'
          AND conrelid = 'public.payment_outbox_events'::regclass
    ) THEN
        ALTER TABLE public.payment_outbox_events
            ADD CONSTRAINT uq_payment_outbox_events_idempotency_key UNIQUE (idempotency_key);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_payment_outbox_status_attempt
    ON public.payment_outbox_events (status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_order_id
    ON public.payment_outbox_events (order_id);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_canonical_tenant
    ON public.payment_outbox_events (canonical_tenant_id);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_payment_intent
    ON public.payment_outbox_events (payment_intent_id);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_status_retry
    ON public.payment_outbox_events (delivery_status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_aggregate
    ON public.payment_outbox_events (aggregate_id);
CREATE INDEX IF NOT EXISTS idx_payment_outbox_event_type
    ON public.payment_outbox_events (event_type);

-- Row Level Security (Strict P1, FORCE RLS, zero anonymous access)
ALTER TABLE public.payment_outbox_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.payment_outbox_events FORCE ROW LEVEL SECURITY;

REVOKE ALL PRIVILEGES ON TABLE public.payment_outbox_events FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        REVOKE ALL PRIVILEGES ON TABLE public.payment_outbox_events FROM anon;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        REVOKE ALL PRIVILEGES ON TABLE public.payment_outbox_events FROM authenticated;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_policies
            WHERE schemaname = 'public'
              AND tablename = 'payment_outbox_events'
              AND policyname = 'service_role_all_payment_outbox_events'
        ) THEN
            CREATE POLICY service_role_all_payment_outbox_events
                ON public.payment_outbox_events
                AS PERMISSIVE FOR ALL TO service_role
                USING (true)
                WITH CHECK (true);
        END IF;
    END IF;
END $$;

COMMIT;
