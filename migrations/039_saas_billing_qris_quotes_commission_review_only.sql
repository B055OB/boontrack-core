-- REVIEW-ONLY ARTIFACT: Migration 039 — SaaS Billing In-App QRIS, Immutable Quotes, Commission Hold, & Two-Layer Webhook Audit.
-- DO NOT EXECUTE ON STAGING OR PRODUCTION WITHOUT EXPLICIT CCC AUTHORIZATION.
-- Scope: Core SaaS Billing tables only. Never modifies public.orders, public.tenant_entitlements,
-- process_payment_match(), or Issue #36 RLS/privilege remediation targets.

BEGIN;

-- 1. Immutable Server-Calculated Quote Snapshots
CREATE TABLE IF NOT EXISTS public.saas_billing_quotes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    quote_id VARCHAR(128) NOT NULL UNIQUE,
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    product VARCHAR(16) NOT NULL CHECK (product IN ('SHOP', 'STUDIO')),
    request_reference VARCHAR(128) NOT NULL,
    idempotency_key VARCHAR(255) NOT NULL,
    catalog_version VARCHAR(64) NOT NULL,
    request_fingerprint CHAR(64) NOT NULL,
    line_items JSONB NOT NULL,
    subtotal_idr BIGINT NOT NULL CHECK (subtotal_idr >= 0),
    tax_policy_id VARCHAR(128),
    tax_amount_idr BIGINT NOT NULL DEFAULT 0 CHECK (tax_amount_idr >= 0),
    total_idr BIGINT CHECK (total_idr >= 0),
    currency CHAR(3) NOT NULL DEFAULT 'IDR' CHECK (currency = 'IDR'),
    quote_status VARCHAR(48) NOT NULL,
    payment_intent_allowed BOOLEAN NOT NULL DEFAULT FALSE,
    affiliate_id VARCHAR(128),
    am_id VARCHAR(128),
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_billing_quote_tenant_product_idem
        UNIQUE (canonical_tenant_id, product, idempotency_key)
);

CREATE INDEX IF NOT EXISTS idx_saas_billing_quotes_tenant_created
    ON public.saas_billing_quotes (canonical_tenant_id, created_at DESC);

-- 2. In-App QRIS & Commission/Attribution Snapshot Columns on Purchases (UX-QRIS / D-09)
ALTER TABLE public.saas_billing_purchases
    ADD COLUMN IF NOT EXISTS qr_string TEXT,
    ADD COLUMN IF NOT EXISTS commission_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS attribution_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb;

-- 3. Affiliate & AM Commission Hold Ledger (D-09 — Pending Hold & Fail-Closed Payout)
CREATE TABLE IF NOT EXISTS public.saas_billing_commissions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    purchase_id UUID NOT NULL REFERENCES public.saas_billing_purchases(id) ON DELETE RESTRICT,
    canonical_tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE RESTRICT,
    sku VARCHAR(96) NOT NULL,
    net_catalog_amount_idr BIGINT NOT NULL CHECK (net_catalog_amount_idr >= 0),
    commission_model VARCHAR(48) NOT NULL,
    affiliate_id VARCHAR(128),
    am_id VARCHAR(128),
    affiliate_rate_bps INTEGER NOT NULL DEFAULT 0 CHECK (affiliate_rate_bps >= 0 AND affiliate_rate_bps <= 10000),
    am_rate_bps INTEGER NOT NULL DEFAULT 0 CHECK (am_rate_bps >= 0 AND am_rate_bps <= 10000),
    affiliate_amount_idr BIGINT NOT NULL DEFAULT 0 CHECK (affiliate_amount_idr >= 0),
    am_amount_idr BIGINT NOT NULL DEFAULT 0 CHECK (am_amount_idr >= 0),
    platform_net_idr BIGINT NOT NULL CHECK (platform_net_idr >= 0),
    hold_status VARCHAR(32) NOT NULL DEFAULT 'PENDING_HOLD'
        CHECK (hold_status IN ('PENDING_HOLD', 'RELEASED', 'CANCELLED', 'REVERSED')),
    holding_period_days INTEGER CHECK (holding_period_days IS NULL OR holding_period_days > 0),
    final_am_attribution_locked BOOLEAN NOT NULL DEFAULT FALSE,
    payout_eligible BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_saas_billing_commission_purchase_sku
        UNIQUE (purchase_id, sku)
);

CREATE INDEX IF NOT EXISTS idx_saas_billing_commissions_tenant_hold
    ON public.saas_billing_commissions (canonical_tenant_id, hold_status, created_at DESC);

-- 4. Two-Layer Webhook Audit & Redacted 403 Diagnostics Columns (D-10 & D-11)
ALTER TABLE public.saas_billing_webhook_events
    ADD COLUMN IF NOT EXISTS l2_key_id VARCHAR(128),
    ADD COLUMN IF NOT EXISTS l2_signature_verified BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS diagnostic_bundle JSONB;

-- 5. Enable & Force RLS + Least-Privilege Grants on New Tables
ALTER TABLE public.saas_billing_quotes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.saas_billing_quotes FORCE ROW LEVEL SECURITY;
ALTER TABLE public.saas_billing_commissions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.saas_billing_commissions FORCE ROW LEVEL SECURITY;

DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'saas_billing_quotes',
        'saas_billing_commissions'
    ]
    LOOP
        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', tbl);
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
            EXECUTE format('REVOKE ALL ON TABLE public.%I FROM anon', tbl);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO authenticated', tbl);
            EXECUTE format('REVOKE TRUNCATE ON TABLE public.%I FROM authenticated', tbl);
        END IF;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
            EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO service_role', tbl);
            EXECUTE format('REVOKE TRUNCATE ON TABLE public.%I FROM service_role', tbl);
        END IF;
    END LOOP;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'authenticated') THEN
        DROP POLICY IF EXISTS auth_tenant_saas_billing_quotes ON public.saas_billing_quotes;
        CREATE POLICY auth_tenant_saas_billing_quotes ON public.saas_billing_quotes
            AS PERMISSIVE FOR ALL TO authenticated
            USING (
                public.current_app_tenant_uuid() IS NOT NULL
                AND canonical_tenant_id = public.current_app_tenant_uuid()
            )
            WITH CHECK (
                public.current_app_tenant_uuid() IS NOT NULL
                AND canonical_tenant_id = public.current_app_tenant_uuid()
            );

        DROP POLICY IF EXISTS auth_tenant_saas_billing_commissions ON public.saas_billing_commissions;
        CREATE POLICY auth_tenant_saas_billing_commissions ON public.saas_billing_commissions
            AS PERMISSIVE FOR ALL TO authenticated
            USING (
                public.current_app_tenant_uuid() IS NOT NULL
                AND canonical_tenant_id = public.current_app_tenant_uuid()
            )
            WITH CHECK (
                public.current_app_tenant_uuid() IS NOT NULL
                AND canonical_tenant_id = public.current_app_tenant_uuid()
            );
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        DROP POLICY IF EXISTS service_role_all_saas_billing_quotes ON public.saas_billing_quotes;
        CREATE POLICY service_role_all_saas_billing_quotes ON public.saas_billing_quotes
            AS PERMISSIVE FOR ALL TO service_role
            USING (true)
            WITH CHECK (true);

        DROP POLICY IF EXISTS service_role_all_saas_billing_commissions ON public.saas_billing_commissions;
        CREATE POLICY service_role_all_saas_billing_commissions ON public.saas_billing_commissions
            AS PERMISSIVE FOR ALL TO service_role
            USING (true)
            WITH CHECK (true);
    END IF;
END
$$;

COMMIT;
