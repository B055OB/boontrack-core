-- Rollback Migration 039 (Review-Only Artifact).
-- Reverses only 039-added tables and columns while preserving 038 and Core tables.

BEGIN;

DROP TABLE IF EXISTS public.saas_billing_commissions CASCADE;
DROP TABLE IF EXISTS public.saas_billing_quotes CASCADE;

ALTER TABLE public.saas_billing_webhook_events
    DROP COLUMN IF EXISTS diagnostic_bundle,
    DROP COLUMN IF EXISTS l2_signature_verified,
    DROP COLUMN IF EXISTS l2_key_id;

ALTER TABLE public.saas_billing_purchases
    DROP COLUMN IF EXISTS attribution_snapshot,
    DROP COLUMN IF EXISTS commission_snapshot,
    DROP COLUMN IF EXISTS qr_string;

COMMIT;
