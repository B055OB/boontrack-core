-- Migration 038: SaaS Billing Stage 2 Accounting, Late Payment & Stale-Invoice Suspense,
--                Membership-Based shop_subscriptions RLS, and control_plane.tenant_prospects Hardening.
-- Compatible with PostgreSQL 15 and PostgreSQL 17.6 (fully idempotent).
-- Ground-truth base RPC: public.fn_settle_saas_billing_webhook (SHA-256: 9622a892e252c27f96533174d382725f85e4a989c9383bca3557ac0505b15a5b).
-- Guardrails:
--   - Does NOT modify saas_billing_invoices.status CHECK constraint.
--   - Does NOT touch public.commission_ledger or public.uq_financial_ledger_order_credit.
--   - Does NOT backfill public.tenant_user_memberships from email/slug/legacy tables.
--   - Does NOT grant control_plane_prospects_rw to service_role, boontrack_inbox_runtime, or any login role.

-- ============================================================================
-- SECTION A: Reconciliation Column & Partial Unique Index for Late Suspense
-- ============================================================================

ALTER TABLE public.saas_billing_invoices
    ADD COLUMN IF NOT EXISTS reconciliation_status TEXT;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'chk_saas_billing_invoices_reconciliation_status'
          AND conrelid = 'public.saas_billing_invoices'::regclass
    ) THEN
        ALTER TABLE public.saas_billing_invoices
            ADD CONSTRAINT chk_saas_billing_invoices_reconciliation_status
            CHECK (
                reconciliation_status IS NULL
                OR reconciliation_status IN (
                    'RECONCILIATION_REQUIRED',
                    'REFUND_PENDING',
                    'REFUNDED',
                    'MANUALLY_APPLIED'
                )
            );
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_financial_ledger_order_late_suspense
    ON public.financial_ledger (order_id)
    WHERE (transaction_type = 'LATE_PAYMENT_SUSPENSE');

-- ============================================================================
-- SECTION B: Atomic Settlement RPC (PAYMENT_CREDIT & LATE_PAYMENT_SUSPENSE)
-- ============================================================================

CREATE OR REPLACE FUNCTION public.fn_settle_saas_billing_webhook(p_provider_event_id text, p_invoice_lookup_id text, p_xendit_invoice_id text, p_event_status text, p_paid_amount bigint, p_currency text, p_event_timestamp timestamp with time zone, p_payload_digest text, p_payload_tenant_id uuid DEFAULT NULL::uuid, p_payload_tenant_slug text DEFAULT NULL::text)
 RETURNS jsonb
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'public', 'pg_temp'
AS $function$
DECLARE
    v_now TIMESTAMPTZ := now();
    v_event_ts TIMESTAMPTZ := COALESCE(p_event_timestamp, v_now);
    v_event_id TEXT := NULLIF(BTRIM(COALESCE(p_provider_event_id, '')), '');
    v_lookup_id TEXT := NULLIF(BTRIM(COALESCE(p_invoice_lookup_id, '')), '');
    v_xendit_id TEXT := NULLIF(BTRIM(COALESCE(p_xendit_invoice_id, '')), '');
    v_status TEXT := UPPER(BTRIM(COALESCE(p_event_status, '')));
    v_currency TEXT := UPPER(BTRIM(COALESCE(p_currency, '')));
    v_is_settled BOOLEAN := v_status IN ('PAID', 'SETTLED', 'SETTLEMENT', 'SUCCEEDED', 'SUCCESS', 'COMPLETED');
    v_is_non_settled BOOLEAN := v_status IN ('PENDING', 'UNPAID', 'EXPIRED', 'FAILED', 'CANCELLED', 'CANCELED', 'VOID');

    v_claimed_event_id UUID;
    v_existing_event public.saas_billing_webhook_events%ROWTYPE;
    v_invoice public.saas_billing_invoices%ROWTYPE;
    v_tenant public.tenants%ROWTYPE;
    v_sub public.shop_subscriptions%ROWTYPE;

    v_next_non_settled_status TEXT;
    v_last_settled_at TIMESTAMPTZ;
    v_is_renewal BOOLEAN := false;
    v_is_upgrade BOOLEAN := false;
    v_anchor TIMESTAMPTZ;
    v_active_sub_expiry TIMESTAMPTZ;
    v_period_end TIMESTAMPTZ;
    v_expires_at TIMESTAMPTZ;
    v_ai_quota INT := 0;
    v_tenant_meta JSONB;
    v_sub_meta JSONB;
    v_new_addons JSONB;
    v_addon_anchor TIMESTAMPTZ;
    v_existing_addon_expiry TIMESTAMPTZ;
    v_addon_expires_at TIMESTAMPTZ;
    v_active_sub_tier TEXT;
    v_tier_expires_at TIMESTAMPTZ;
    v_tier_is_active BOOLEAN := false;
    v_tier_features JSONB := '{}'::jsonb;
    v_recomputed_features JSONB := '{}'::jsonb;
    v_feature_expiries JSONB := '{}'::jsonb;
    v_addon_rec RECORD;
    v_addon_feature_keys TEXT[];
    v_fk TEXT;
    v_entitlement_tier TEXT;
    v_entitlement_status TEXT;
    v_entitlement_expires_at TIMESTAMPTZ;
    v_preserved_addon_meta JSONB;
    v_ledger_order_id TEXT;
BEGIN
    IF v_event_id IS NULL THEN
        RETURN jsonb_build_object(
            'success', false,
            'status_code', 400,
            'outcome', 'EVENT_ID_REQUIRED',
            'error', 'EVENT_ID_REQUIRED'
        );
    END IF;

    IF v_lookup_id IS NULL AND v_xendit_id IS NULL THEN
        RETURN jsonb_build_object(
            'success', false,
            'status_code', 400,
            'outcome', 'INVOICE_IDENTIFIER_REQUIRED',
            'error', 'INVOICE_IDENTIFIER_REQUIRED'
        );
    END IF;

    IF NOT v_is_settled AND NOT v_is_non_settled THEN
        RETURN jsonb_build_object(
            'success', false,
            'status_code', 400,
            'outcome', 'UNRECOGNIZED_WEBHOOK_STATUS',
            'error', 'UNRECOGNIZED_WEBHOOK_STATUS'
        );
    END IF;

    -- STEP 1: Idempotent Webhook Event Claim (allows retry if previous attempt failed/rolled back)
    INSERT INTO public.saas_billing_webhook_events (
        provider_event_id,
        invoice_id,
        tenant_id,
        event_status,
        event_timestamp,
        outcome,
        payload_digest
    )
    VALUES (
        v_event_id,
        COALESCE(v_lookup_id, v_xendit_id, 'UNKNOWN'),
        NULL,
        v_status,
        v_event_ts,
        'PROCESSING',
        COALESCE(p_payload_digest, '')
    )
    ON CONFLICT (provider_event_id) DO NOTHING
    RETURNING id INTO v_claimed_event_id;

    IF v_claimed_event_id IS NULL THEN
        SELECT *
        INTO v_existing_event
        FROM public.saas_billing_webhook_events
        WHERE provider_event_id = v_event_id
        FOR UPDATE;

        IF v_existing_event.outcome NOT IN ('FAILED', 'ERROR', 'ROLLED_BACK') THEN
            RETURN jsonb_build_object(
                'success', true,
                'status_code', 200,
                'outcome', 'DUPLICATE_EVENT_IDEMPOTENT',
                'is_duplicate', true
            );
        END IF;

        UPDATE public.saas_billing_webhook_events
        SET event_status = v_status,
            event_timestamp = v_event_ts,
            outcome = 'PROCESSING',
            payload_digest = COALESCE(p_payload_digest, payload_digest)
        WHERE id = v_existing_event.id;
    END IF;

    -- STEP 2: Locate & Lock Invoice + Validate Tenant, Status, Currency, and Explicit Paid Amount
    SELECT *
    INTO v_invoice
    FROM public.saas_billing_invoices
    WHERE (v_lookup_id IS NOT NULL AND (invoice_id = v_lookup_id OR xendit_external_id = v_lookup_id))
       OR (v_xendit_id IS NOT NULL AND xendit_invoice_id = v_xendit_id)
    LIMIT 1
    FOR UPDATE;

    IF NOT FOUND THEN
        DELETE FROM public.saas_billing_webhook_events
        WHERE provider_event_id = v_event_id AND outcome = 'PROCESSING';

        RETURN jsonb_build_object(
            'success', false,
            'status_code', 404,
            'outcome', 'INVOICE_NOT_FOUND',
            'error', 'INVOICE_NOT_FOUND'
        );
    END IF;

    -- Strict Cross-Tenant Isolation Check (UUID + slug)
    IF (p_payload_tenant_id IS NOT NULL AND p_payload_tenant_id <> v_invoice.tenant_id)
       OR (NULLIF(BTRIM(COALESCE(p_payload_tenant_slug, '')), '') IS NOT NULL
           AND LOWER(BTRIM(p_payload_tenant_slug)) <> LOWER(v_invoice.tenant_slug)) THEN
        DELETE FROM public.saas_billing_webhook_events
        WHERE provider_event_id = v_event_id AND outcome = 'PROCESSING';

        RETURN jsonb_build_object(
            'success', false,
            'status_code', 403,
            'outcome', 'CROSS_TENANT_MISMATCH',
            'error', 'TENANT_MISMATCH'
        );
    END IF;

    -- Lock authoritative tenant row
    SELECT *
    INTO v_tenant
    FROM public.tenants
    WHERE id = v_invoice.tenant_id
    FOR UPDATE;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'TENANT_NOT_FOUND:%', v_invoice.tenant_id;
    END IF;

    -- Already SETTLED guard (D-04 duplicate / D-05 stale out-of-order protection)
    IF UPPER(v_invoice.status) = 'SETTLED' THEN
        UPDATE public.saas_billing_webhook_events
        SET invoice_id = v_invoice.invoice_id,
            tenant_id = v_invoice.tenant_id,
            outcome = CASE WHEN v_is_settled THEN 'DUPLICATE_SETTLEMENT_IGNORED' ELSE 'STALE_OUT_OF_ORDER_IGNORED' END
        WHERE provider_event_id = v_event_id;

        RETURN jsonb_build_object(
            'success', true,
            'status_code', 200,
            'outcome', CASE WHEN v_is_settled THEN 'DUPLICATE_SETTLEMENT_IGNORED' ELSE 'STALE_OUT_OF_ORDER_IGNORED' END,
            'is_duplicate', v_is_settled,
            'ignored_out_of_order', (NOT v_is_settled),
            'invoice', to_jsonb(v_invoice)
        );
    END IF;

    -- D-03 Unsettled Gate: NEVER activate or extend on non-settled events
    IF NOT v_is_settled THEN
        IF UPPER(v_invoice.status) = 'VOID' THEN
            DELETE FROM public.saas_billing_webhook_events
            WHERE provider_event_id = v_event_id AND outcome = 'PROCESSING';

            RETURN jsonb_build_object(
                'success', false,
                'status_code', 409,
                'outcome', 'INVOICE_VOIDED',
                'error', 'INVOICE_VOIDED'
            );
        END IF;
        v_next_non_settled_status := CASE
            WHEN v_status = 'EXPIRED' THEN 'EXPIRED'
            WHEN v_status IN ('FAILED', 'VOID', 'CANCELLED', 'CANCELED') THEN 'FAILED'
            ELSE 'PENDING'
        END;

        IF v_next_non_settled_status <> 'PENDING' THEN
            UPDATE public.saas_billing_invoices
            SET status = v_next_non_settled_status,
                updated_at = v_now
            WHERE id = v_invoice.id
              AND status <> 'SETTLED'
            RETURNING * INTO v_invoice;
        END IF;

        UPDATE public.saas_billing_webhook_events
        SET invoice_id = v_invoice.invoice_id,
            tenant_id = v_invoice.tenant_id,
            outcome = 'UNSETTLED_NO_ACTIVATION'
        WHERE provider_event_id = v_event_id;

        RETURN jsonb_build_object(
            'success', true,
            'status_code', 200,
            'outcome', 'UNSETTLED_NO_ACTIVATION',
            'invoice', to_jsonb(v_invoice)
        );
    END IF;

    -- Fail-closed Currency = 'IDR' and Explicit Paid Amount >= payable_amount_idr
    IF v_currency <> 'IDR' THEN
        DELETE FROM public.saas_billing_webhook_events
        WHERE provider_event_id = v_event_id AND outcome = 'PROCESSING';

        RETURN jsonb_build_object(
            'success', false,
            'status_code', 400,
            'outcome', 'INVALID_CURRENCY',
            'error', 'CURRENCY_NOT_IDR'
        );
    END IF;

    IF p_paid_amount IS NULL OR p_paid_amount < GREATEST(COALESCE(v_invoice.invoice_amount, 0), COALESCE(v_invoice.payable_amount_idr, 0)) THEN
        DELETE FROM public.saas_billing_webhook_events
        WHERE provider_event_id = v_event_id AND outcome = 'PROCESSING';

        RETURN jsonb_build_object(
            'success', false,
            'status_code', 400,
            'outcome', 'UNDERPAYMENT_REJECTED',
            'error', 'PAID_AMOUNT_BELOW_SSOT_PAYABLE'
        );
    END IF;

    -- Stage 2: Terminal late payment (EXPIRED, FAILED, VOID) -> keep status terminal, post LATE_PAYMENT_SUSPENSE
    IF UPPER(v_invoice.status) IN ('EXPIRED', 'FAILED', 'VOID') THEN
        v_ledger_order_id := 'SAAS:' || v_invoice.invoice_id;
        IF char_length(v_ledger_order_id) > 128 THEN
            RAISE EXCEPTION 'SAAS_LEDGER_ORDER_ID_TOO_LONG:%', v_invoice.invoice_id;
        END IF;

        UPDATE public.saas_billing_invoices
        SET reconciliation_status = COALESCE(reconciliation_status, 'RECONCILIATION_REQUIRED'),
            xendit_invoice_id = COALESCE(xendit_invoice_id, v_xendit_id),
            updated_at = v_now
        WHERE id = v_invoice.id
        RETURNING * INTO v_invoice;

        INSERT INTO public.financial_ledger (
            order_id, tenant_id, provider, event_id,
            gross_amount, fee_amount, net_amount, currency,
            transaction_type, status, metadata
        )
        VALUES (
            v_ledger_order_id, v_invoice.tenant_id::text, 'XENDIT', v_event_id,
            p_paid_amount, 0, p_paid_amount, 'IDR',
            'LATE_PAYMENT_SUSPENSE', 'RECONCILIATION_REQUIRED',
            jsonb_build_object(
                'billing_domain', 'SAAS_BILLING',
                'reconciliation_required', true,
                'fee_reconciliation_status', 'PENDING_PROVIDER_STATEMENT',
                'suspense_reason', 'LATE_PAYMENT_AFTER_TERMINAL_STATUS',
                'terminal_invoice_status', UPPER(v_invoice.status),
                'invoice_id', v_invoice.invoice_id,
                'external_id', v_invoice.xendit_external_id,
                'xendit_invoice_id', COALESCE(v_invoice.xendit_invoice_id, v_xendit_id),
                'purchase_type', v_invoice.purchase_type,
                'target_sku', v_invoice.target_sku
            )
        )
        ON CONFLICT (order_id) WHERE (transaction_type = 'LATE_PAYMENT_SUSPENSE') DO NOTHING;

        UPDATE public.saas_billing_webhook_events
        SET invoice_id = v_invoice.invoice_id,
            tenant_id = v_invoice.tenant_id,
            outcome = 'LATE_PAYMENT_NEEDS_RECONCILIATION',
            event_timestamp = v_event_ts
        WHERE provider_event_id = v_event_id;

        RETURN jsonb_build_object(
            'success', true,
            'status_code', 200,
            'outcome', 'LATE_PAYMENT_NEEDS_RECONCILIATION',
            'reconciliation_required', true,
            'reconciliation_status', v_invoice.reconciliation_status,
            'ledger_transaction_type', 'LATE_PAYMENT_SUSPENSE',
            'invoice', to_jsonb(v_invoice)
        );
    END IF;

    -- Stale out-of-order older tier invoice check (no regression against newer active settlement)
    v_is_renewal := COALESCE((v_invoice.metadata->>'is_renewal')::boolean, false);
    v_is_upgrade := COALESCE((v_invoice.metadata->>'is_upgrade')::boolean, false);
    BEGIN
        v_last_settled_at := NULLIF(BTRIM(COALESCE(v_tenant.metadata->>'last_settled_invoice_at', '')), '')::timestamptz;
    EXCEPTION WHEN OTHERS THEN
        v_last_settled_at := NULL;
    END;

    IF v_invoice.purchase_type = 'TIER'
       AND v_last_settled_at IS NOT NULL
       AND v_invoice.created_at < v_last_settled_at
       AND NOT v_is_renewal THEN
        v_ledger_order_id := 'SAAS:' || v_invoice.invoice_id;
        IF char_length(v_ledger_order_id) > 128 THEN
            RAISE EXCEPTION 'SAAS_LEDGER_ORDER_ID_TOO_LONG:%', v_invoice.invoice_id;
        END IF;

        UPDATE public.saas_billing_invoices
        SET status = 'SETTLED',
            reconciliation_status = COALESCE(reconciliation_status, 'RECONCILIATION_REQUIRED'),
            paid_amount_idr = p_paid_amount,
            settled_at = v_now,
            settlement_event_id = v_event_id,
            xendit_invoice_id = COALESCE(xendit_invoice_id, v_xendit_id),
            updated_at = v_now
        WHERE id = v_invoice.id
          AND status <> 'SETTLED'
        RETURNING * INTO v_invoice;

        INSERT INTO public.financial_ledger (
            order_id, tenant_id, provider, event_id,
            gross_amount, fee_amount, net_amount, currency,
            transaction_type, status, metadata
        )
        VALUES (
            v_ledger_order_id, v_invoice.tenant_id::text, 'XENDIT', v_event_id,
            p_paid_amount, 0, p_paid_amount, 'IDR',
            'LATE_PAYMENT_SUSPENSE', 'RECONCILIATION_REQUIRED',
            jsonb_build_object(
                'billing_domain', 'SAAS_BILLING',
                'reconciliation_required', true,
                'fee_reconciliation_status', 'PENDING_PROVIDER_STATEMENT',
                'suspense_reason', 'OUT_OF_ORDER_STALE_INVOICE_NO_REGRESSION',
                'invoice_id', v_invoice.invoice_id,
                'external_id', v_invoice.xendit_external_id,
                'xendit_invoice_id', COALESCE(v_invoice.xendit_invoice_id, v_xendit_id),
                'purchase_type', v_invoice.purchase_type,
                'target_sku', v_invoice.target_sku
            )
        )
        ON CONFLICT (order_id) WHERE (transaction_type = 'LATE_PAYMENT_SUSPENSE') DO NOTHING;

        UPDATE public.saas_billing_webhook_events
        SET invoice_id = v_invoice.invoice_id,
            tenant_id = v_invoice.tenant_id,
            outcome = 'OUT_OF_ORDER_STALE_INVOICE_NO_REGRESSION'
        WHERE provider_event_id = v_event_id;

        RETURN jsonb_build_object(
            'success', true,
            'status_code', 200,
            'outcome', 'OUT_OF_ORDER_STALE_INVOICE_NO_REGRESSION',
            'ignored_out_of_order', true,
            'reconciliation_required', true,
            'reconciliation_status', v_invoice.reconciliation_status,
            'ledger_transaction_type', 'LATE_PAYMENT_SUSPENSE',
            'invoice', to_jsonb(v_invoice)
        );
    END IF;

    -- STEP 3: Mark Invoice as SETTLED with Paid Amount & Timestamp
    UPDATE public.saas_billing_invoices
    SET status = 'SETTLED',
        paid_amount_idr = p_paid_amount,
        settled_at = v_now,
        settlement_event_id = v_event_id,
        xendit_invoice_id = COALESCE(xendit_invoice_id, v_xendit_id),
        updated_at = v_now
    WHERE id = v_invoice.id
      AND status <> 'SETTLED'
    RETURNING * INTO v_invoice;

    IF NOT FOUND THEN
        RAISE EXCEPTION 'INVOICE_SETTLEMENT_CLAIM_CONFLICT:%', v_invoice.invoice_id;
    END IF;

    -- Stage 2: Atomic PAYMENT_CREDIT ledger posting (no EXCEPTION WHEN OTHERS; failure rolls back entire txn)
    v_ledger_order_id := 'SAAS:' || v_invoice.invoice_id;
    IF char_length(v_ledger_order_id) > 128 THEN
        RAISE EXCEPTION 'SAAS_LEDGER_ORDER_ID_TOO_LONG:%', v_invoice.invoice_id;
    END IF;

    INSERT INTO public.financial_ledger (
        order_id, tenant_id, provider, event_id,
        gross_amount, fee_amount, net_amount, currency,
        transaction_type, status, metadata
    )
    VALUES (
        v_ledger_order_id, v_invoice.tenant_id::text, 'XENDIT', v_event_id,
        p_paid_amount, 0, p_paid_amount, 'IDR',
        'PAYMENT_CREDIT', 'SETTLED',
        jsonb_build_object(
            'billing_domain', 'SAAS_BILLING',
            'invoice_id', v_invoice.invoice_id,
            'external_id', v_invoice.xendit_external_id,
            'xendit_invoice_id', COALESCE(v_invoice.xendit_invoice_id, v_xendit_id),
            'purchase_type', v_invoice.purchase_type,
            'target_sku', v_invoice.target_sku,
            'fee_reconciliation_status', 'PENDING_PROVIDER_STATEMENT'
        )
    )
    ON CONFLICT (order_id) WHERE (transaction_type = 'PAYMENT_CREDIT') DO NOTHING;

    v_tenant_meta := COALESCE(v_tenant.metadata, '{}'::jsonb);

    IF v_invoice.purchase_type = 'TIER' THEN
        -- Compute deterministic WIB dates (+30d reset cycle & +N calendar months expiry)
        v_anchor := v_now;
        IF v_is_renewal THEN
            SELECT MAX(expires_at)
            INTO v_active_sub_expiry
            FROM public.shop_subscriptions
            WHERE tenant_id = v_invoice.tenant_id
              AND status = 'ACTIVE'::public.subscription_status;

            v_anchor := GREATEST(
                v_now,
                COALESCE(v_tenant.subscription_expires_at, v_tenant.subscription_ends_at, v_now),
                COALESCE(v_active_sub_expiry, v_now)
            );
        END IF;

        v_period_end := v_anchor + interval '30 days';
        v_expires_at := ((v_anchor AT TIME ZONE 'Asia/Jakarta') + make_interval(months => v_invoice.duration_months)) AT TIME ZONE 'Asia/Jakarta';
        v_ai_quota := CASE UPPER(v_invoice.target_sku)
            WHEN 'PRO_SCALE' THEN 300
            WHEN 'ENTERPRISE' THEN 600
            ELSE 0
        END;

        -- STEP 4: Supersede prior ACTIVE shop_subscriptions and insert new ACTIVE subscription
        UPDATE public.shop_subscriptions
        SET status = 'EXPIRED'::public.subscription_status,
            updated_at = v_now
        WHERE tenant_id = v_invoice.tenant_id
          AND status = 'ACTIVE'::public.subscription_status;

        v_sub_meta := jsonb_build_object(
            'gross_amount', COALESCE(NULLIF(v_invoice.gross_amount, 0), v_invoice.ssot_amount_idr),
            'proration_credit_idr', v_invoice.proration_credit_idr,
            'unique_code', COALESCE(v_invoice.unique_code, 0),
            'invoice_amount', COALESCE(NULLIF(v_invoice.invoice_amount, 0), v_invoice.payable_amount_idr),
            'payable_amount_idr', v_invoice.payable_amount_idr,
            'ssot_amount_idr', v_invoice.ssot_amount_idr,
            'settlement_event_id', v_event_id,
            'last_settled_invoice_at', v_invoice.created_at,
            'is_renewal', v_is_renewal,
            'is_upgrade', v_is_upgrade,
            'commission_eligible', v_invoice.commission_eligible,
            'eligibility_reason', v_invoice.eligibility_reason,
            'ai_session_quota', jsonb_build_object(
                'base_quota', v_ai_quota,
                'session_ttl_hours', 2,
                'reset_cycle_days', 30
            ),
            'activated_at', v_now
        );

        IF v_invoice.referral_code IS NOT NULL OR v_invoice.affiliate_id IS NOT NULL THEN
            v_sub_meta := v_sub_meta || jsonb_build_object(
                'attribution', jsonb_build_object(
                    'referral_code', v_invoice.referral_code,
                    'affiliate_id', v_invoice.affiliate_id,
                    'attribution_locked', v_invoice.attribution_locked,
                    'attribution_source', v_invoice.attribution_source,
                    'attribution_validation_status', v_invoice.attribution_validation_status
                )
            );
        END IF;

        INSERT INTO public.shop_subscriptions (
            tenant_id,
            tenant_slug,
            tier,
            plan_tier,
            duration_months,
            starts_at,
            current_period_starts_at,
            current_period_ends_at,
            expires_at,
            status,
            invoice_id,
            xendit_invoice_id,
            xendit_external_id,
            amount,
            amount_paid,
            referral_code,
            affiliate_id,
            settlement_event_id,
            settled_at,
            proration_credit_idr,
            payable_amount_idr,
            commission_eligible,
            eligibility_reason,
            metadata,
            created_at,
            updated_at
        )
        VALUES (
            v_invoice.tenant_id,
            v_invoice.tenant_slug,
            UPPER(v_invoice.target_sku)::public.subscription_tier,
            LOWER(v_invoice.target_sku),
            v_invoice.duration_months,
            v_anchor,
            v_anchor,
            v_period_end,
            v_expires_at,
            'ACTIVE'::public.subscription_status,
            v_invoice.invoice_id,
            v_invoice.xendit_invoice_id,
            v_invoice.xendit_external_id,
            p_paid_amount,
            p_paid_amount,
            v_invoice.referral_code,
            v_invoice.affiliate_id,
            v_event_id,
            v_now,
            v_invoice.proration_credit_idr,
            v_invoice.payable_amount_idr,
            v_invoice.commission_eligible,
            v_invoice.eligibility_reason,
            v_sub_meta,
            v_now,
            v_now
        )
        RETURNING * INTO v_sub;

        -- STEP 5: Synchronize tenants table (subscription_tier, subscription_status, tier, expiry, metadata)
        v_tenant_meta := v_tenant_meta || jsonb_build_object(
            'is_shop_subscriber', true,
            'is_shop_member', true,
            'ai_session_quota', v_ai_quota,
            'last_settled_invoice_at', v_invoice.created_at,
            'subscription', jsonb_build_object(
                'id', v_sub.id,
                'tier', UPPER(v_invoice.target_sku),
                'duration_months', v_invoice.duration_months,
                'status', 'ACTIVE',
                'current_period_ends_at', v_period_end,
                'expires_at', v_expires_at,
                'invoice_id', v_invoice.invoice_id,
                'ai_quota', jsonb_build_object(
                    'base_quota', v_ai_quota,
                    'session_ttl_hours', 2,
                    'reset_cycle_days', 30
                )
            )
        );

        IF NOT (v_tenant_meta ? 'billing_attribution')
           AND (v_invoice.referral_code IS NOT NULL OR v_invoice.affiliate_id IS NOT NULL) THEN
            v_tenant_meta := v_tenant_meta || jsonb_build_object(
                'billing_attribution', jsonb_build_object(
                    'referral_code', v_invoice.referral_code,
                    'affiliate_id', v_invoice.affiliate_id,
                    'attribution_locked', v_invoice.attribution_locked,
                    'attribution_source', v_invoice.attribution_source,
                    'attribution_validation_status', v_invoice.attribution_validation_status
                )
            );
        END IF;

        UPDATE public.tenants
        SET tier = UPPER(v_invoice.target_sku)::public.tenant_tier_enum,
            subscription_tier = UPPER(v_invoice.target_sku),
            status = 'ACTIVE',
            subscription_status = 'ACTIVE',
            is_active = true,
            subscription_ends_at = v_expires_at,
            subscription_expires_at = v_expires_at,
            due_date = (v_expires_at AT TIME ZONE 'Asia/Jakarta')::date,
            metadata = v_tenant_meta,
            updated_at = v_now
        WHERE id = v_invoice.tenant_id
        RETURNING * INTO v_tenant;
    ELSE
        -- ADDON settlement:
        -- STEP 6: Activate/extend tenant_addons (VARCHAR tenant_id = lower(tenant.slug)) with independent expiry & status
        SELECT expires_at
        INTO v_existing_addon_expiry
        FROM public.tenant_addons
        WHERE tenant_id = LOWER(v_tenant.slug)
          AND addon_key = v_invoice.target_sku
          AND is_active = true
          AND COALESCE(UPPER(status), 'ACTIVE') = 'ACTIVE'
          AND expires_at > v_now
        LIMIT 1;

        v_addon_anchor := GREATEST(v_now, COALESCE(v_existing_addon_expiry, v_now));
        v_addon_expires_at := ((v_addon_anchor AT TIME ZONE 'Asia/Jakarta') + make_interval(months => v_invoice.duration_months)) AT TIME ZONE 'Asia/Jakarta';

        INSERT INTO public.tenant_addons (
            tenant_id,
            addon_key,
            is_active,
            status,
            expires_at,
            created_at,
            updated_at
        )
        VALUES (
            LOWER(v_tenant.slug),
            v_invoice.target_sku,
            true,
            'ACTIVE',
            v_addon_expires_at,
            v_now,
            v_now
        )
        ON CONFLICT (tenant_id, addon_key) DO UPDATE
        SET is_active = true,
            status = 'ACTIVE',
            expires_at = EXCLUDED.expires_at,
            updated_at = v_now;

        -- STEP 5 (ADDON): Sync tenants.metadata.active_addon_skus & lock billing_attribution if unattributed
        SELECT COALESCE(
            jsonb_agg(elem) FILTER (
                WHERE UPPER(COALESCE(elem->>'sku', elem #>> '{}', '')) <> UPPER(v_invoice.target_sku)
                  AND (
                      (elem->>'expires_at') IS NULL
                      OR (elem->>'expires_at')::timestamptz > v_now
                  )
            ),
            '[]'::jsonb
        )
        INTO v_new_addons
        FROM jsonb_array_elements(
            CASE
                WHEN jsonb_typeof(v_tenant_meta->'active_addon_skus') = 'array' THEN v_tenant_meta->'active_addon_skus'
                ELSE '[]'::jsonb
            END
        ) AS elem;

        v_new_addons := v_new_addons || jsonb_build_array(
            jsonb_build_object(
                'sku', v_invoice.target_sku,
                'status', 'ACTIVE',
                'invoice_id', v_invoice.invoice_id,
                'expires_at', v_addon_expires_at,
                'referral_code', v_invoice.referral_code,
                'affiliate_id', v_invoice.affiliate_id
            )
        );

        v_tenant_meta := v_tenant_meta || jsonb_build_object('active_addon_skus', v_new_addons);
        IF NOT (v_tenant_meta ? 'billing_attribution')
           AND (v_invoice.referral_code IS NOT NULL OR v_invoice.affiliate_id IS NOT NULL) THEN
            v_tenant_meta := v_tenant_meta || jsonb_build_object(
                'billing_attribution', jsonb_build_object(
                    'referral_code', v_invoice.referral_code,
                    'affiliate_id', v_invoice.affiliate_id,
                    'attribution_locked', v_invoice.attribution_locked,
                    'attribution_source', v_invoice.attribution_source,
                    'attribution_validation_status', v_invoice.attribution_validation_status
                )
            );
        END IF;

        UPDATE public.tenants
        SET metadata = v_tenant_meta,
            updated_at = v_now
        WHERE id = v_invoice.tenant_id
        RETURNING * INTO v_tenant;
    END IF;

    -- STEP 7: Deterministic Recomputation of tenant_entitlements (Zero blind `features || ...` or cross-tier/addon `GREATEST()`)
    -- Expire any stale tenant_addons rows whose independent expires_at has elapsed
    UPDATE public.tenant_addons
    SET is_active = false,
        status = 'EXPIRED',
        updated_at = v_now
    WHERE tenant_id = LOWER(v_tenant.slug)
      AND (is_active = true OR COALESCE(UPPER(status), 'ACTIVE') = 'ACTIVE')
      AND expires_at <= v_now;

    -- Resolve authoritative active tier & tier expiry independently from add-ons
    SELECT UPPER(tier::text), expires_at
    INTO v_active_sub_tier, v_tier_expires_at
    FROM public.shop_subscriptions
    WHERE tenant_id = v_invoice.tenant_id
      AND status = 'ACTIVE'::public.subscription_status
    ORDER BY expires_at DESC
    LIMIT 1;

    IF v_active_sub_tier IS NULL THEN
        v_active_sub_tier := COALESCE(NULLIF(UPPER(BTRIM(v_tenant.subscription_tier)), ''), UPPER(v_tenant.tier::text), 'FREE_FOREVER');
        v_tier_expires_at := COALESCE(v_tenant.subscription_expires_at, v_tenant.subscription_ends_at);
    END IF;

    v_tier_is_active := (
        v_tier_expires_at IS NOT NULL
        AND v_tier_expires_at > v_now
        AND UPPER(COALESCE(v_tenant.subscription_status, 'ACTIVE')) IN ('ACTIVE', 'PAID', 'GRANTED', 'TRIAL', 'TRIALING')
    );

    v_recomputed_features := '{}'::jsonb;
    v_feature_expiries := '{}'::jsonb;
    v_entitlement_expires_at := NULL;

    IF v_tier_is_active THEN
        v_tier_features := CASE v_active_sub_tier
            WHEN 'PRO_SCALE' THEN jsonb_build_object('smart_chatbox', true, 'dynamic_qris', true)
            WHEN 'ADS_PERFORMANCE' THEN jsonb_build_object('smart_chatbox', true, 'dynamic_qris', true)
            WHEN 'ENTERPRISE' THEN jsonb_build_object(
                'smart_chatbox', true,
                'dynamic_qris', true,
                'waba_broadcast', true,
                'booking_pro', true,
                'custom_domain', true,
                'white_label_footer', true,
                'template_premium', true,
                'go_and_back', true,
                'internal_courier', true
            )
            WHEN 'TEAM_SCALE' THEN jsonb_build_object(
                'smart_chatbox', true,
                'dynamic_qris', true,
                'waba_broadcast', true,
                'booking_pro', true,
                'custom_domain', true,
                'white_label_footer', true,
                'template_premium', true,
                'go_and_back', true,
                'internal_courier', true
            )
            ELSE '{}'::jsonb
        END;

        FOR v_fk IN SELECT jsonb_object_keys(v_tier_features) LOOP
            v_recomputed_features := v_recomputed_features || jsonb_build_object(v_fk, true);
            v_feature_expiries := v_feature_expiries || jsonb_build_object(v_fk, v_tier_expires_at);
        END LOOP;

        v_entitlement_expires_at := v_tier_expires_at;
    END IF;

    -- Add ONLY active, unexpired add-ons with each add-on's own independent expires_at
    FOR v_addon_rec IN
        SELECT addon_key, expires_at
        FROM public.tenant_addons
        WHERE tenant_id = LOWER(v_tenant.slug)
          AND is_active = true
          AND COALESCE(UPPER(status), 'ACTIVE') = 'ACTIVE'
          AND expires_at > v_now
    LOOP
        v_addon_feature_keys := CASE UPPER(v_addon_rec.addon_key)
            WHEN 'SHOP-ADDON-DYNAMIC-QRIS-M30' THEN ARRAY['dynamic_qris']
            WHEN 'SHOP-DYNAMIC-QRIS' THEN ARRAY['dynamic_qris']
            WHEN 'SHOP-SMARTCHATBOX-7CH' THEN ARRAY['smart_chatbox']
            WHEN 'SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT' THEN ARRAY['template_premium']
            WHEN 'SHOP-TEMPLATE-PREMIUM-99K' THEN ARRAY['template_premium']
            WHEN 'SHOP-ADDON-DOMAIN-WL-365' THEN ARRAY['custom_domain', 'white_label_footer']
            WHEN 'SHOP-AFFILIATE-DOMAIN' THEN ARRAY['custom_domain', 'white_label_footer']
            WHEN 'SHOP-ADDON-INTERNAL-COURIER-M30' THEN ARRAY['internal_courier']
            WHEN 'SHOP-INTERNAL-COURIER' THEN ARRAY['internal_courier']
            WHEN 'SHOP-ADDON-GOBACK-PP-M30' THEN ARRAY['go_and_back']
            WHEN 'SHOP-GOBACK-PP' THEN ARRAY['go_and_back']
            WHEN 'SHOP-ADDON-WABA-BROADCAST-M30' THEN ARRAY['waba_broadcast']
            WHEN 'SHOP-WABA-OFFICIAL' THEN ARRAY['waba_broadcast']
            WHEN 'SHOP-ADDON-BOOKING-PRO-M30' THEN ARRAY['booking_pro']
            WHEN 'SHOP-BOOKING-PRO' THEN ARRAY['booking_pro']
            WHEN 'SHOP-ADDON-BOT-STATIC-M30' THEN ARRAY['bot_static']
            WHEN 'SHOP-BOT-STATIC' THEN ARRAY['bot_static']
            WHEN 'SHOP-ADDON-BOT-HYBRID-M30' THEN ARRAY['bot_hybrid']
            WHEN 'SHOP-AI-AUTOREPLY-300' THEN ARRAY['bot_hybrid']
            WHEN 'SHOP-ADDON-RESELLER-50-M30' THEN ARRAY['extra_reseller_50']
            WHEN 'SHOP-RESELLER-EXTRA-50' THEN ARRAY['extra_reseller_50']
            ELSE ARRAY[]::TEXT[]
        END;

        FOREACH v_fk IN ARRAY v_addon_feature_keys LOOP
            v_recomputed_features := v_recomputed_features || jsonb_build_object(v_fk, true);
            IF v_feature_expiries ? v_fk THEN
                IF (v_feature_expiries->>v_fk)::timestamptz < v_addon_rec.expires_at THEN
                    v_feature_expiries := v_feature_expiries || jsonb_build_object(v_fk, v_addon_rec.expires_at);
                END IF;
            ELSE
                v_feature_expiries := v_feature_expiries || jsonb_build_object(v_fk, v_addon_rec.expires_at);
            END IF;
        END LOOP;

        IF v_entitlement_expires_at IS NULL OR v_addon_rec.expires_at > v_entitlement_expires_at THEN
            v_entitlement_expires_at := v_addon_rec.expires_at;
        END IF;
    END LOOP;

    v_entitlement_tier := COALESCE(NULLIF(BTRIM(v_active_sub_tier), ''), COALESCE(NULLIF(BTRIM(v_tenant.subscription_tier), ''), v_tenant.tier::text, 'STARTER'));
    v_entitlement_status := CASE
        WHEN v_tier_is_active OR v_recomputed_features <> '{}'::jsonb THEN 'ACTIVE'
        ELSE 'EXPIRED'
    END;

    INSERT INTO public.tenant_entitlements (
        tenant_id,
        status,
        starts_at,
        expires_at,
        tier_expires_at,
        updated_at,
        tier,
        credits_remaining,
        is_unlimited,
        features,
        feature_expiries
    )
    VALUES (
        v_invoice.tenant_id,
        v_entitlement_status,
        v_now,
        COALESCE(v_entitlement_expires_at, v_now),
        v_tier_expires_at,
        v_now,
        v_entitlement_tier,
        0,
        false,
        v_recomputed_features,
        v_feature_expiries
    )
    ON CONFLICT (tenant_id) DO UPDATE
    SET status = EXCLUDED.status,
        starts_at = COALESCE(public.tenant_entitlements.starts_at, EXCLUDED.starts_at),
        expires_at = EXCLUDED.expires_at,
        tier_expires_at = EXCLUDED.tier_expires_at,
        tier = EXCLUDED.tier,
        features = EXCLUDED.features,
        feature_expiries = EXCLUDED.feature_expiries,
        updated_at = v_now;

    -- STEP 8: Mark Webhook Event as SETTLED_AND_ACTIVATED
    UPDATE public.saas_billing_webhook_events
    SET invoice_id = v_invoice.invoice_id,
        tenant_id = v_invoice.tenant_id,
        outcome = 'SETTLED_AND_ACTIVATED',
        event_timestamp = v_event_ts
    WHERE provider_event_id = v_event_id;

    RETURN jsonb_build_object(
        'success', true,
        'status_code', 200,
        'outcome', 'SETTLED_AND_ACTIVATED',
        'invoice', to_jsonb(v_invoice),
        'subscription', CASE WHEN v_sub.id IS NOT NULL THEN to_jsonb(v_sub) ELSE NULL END
    );
END;
$function$;

REVOKE ALL ON FUNCTION public.fn_settle_saas_billing_webhook(
    text, text, text, text, bigint, text, timestamp with time zone, text, uuid, text
) FROM PUBLIC, anon, authenticated;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'boontrack_inbox_runtime') THEN
        EXECUTE $sql$
            REVOKE ALL ON FUNCTION public.fn_settle_saas_billing_webhook(
                text, text, text, text, bigint, text, timestamp with time zone, text, uuid, text
            ) FROM boontrack_inbox_runtime
        $sql$;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE $sql$
            GRANT EXECUTE ON FUNCTION public.fn_settle_saas_billing_webhook(
                text, text, text, text, bigint, text, timestamp with time zone, text, uuid, text
            ) TO service_role
        $sql$;
    END IF;
END $$;

-- ============================================================================
-- SECTION C: public.tenant_user_memberships & RLS public.shop_subscriptions
-- ============================================================================

CREATE TABLE IF NOT EXISTS public.tenant_user_memberships (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES public.tenants(id) ON DELETE CASCADE,
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('OWNER', 'BILLING_ADMIN', 'MERCHANT', 'CS', 'OPERATOR')),
    status TEXT NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE', 'INVITED', 'SUSPENDED', 'REVOKED')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_tenant_user_memberships_user_tenant_active
    ON public.tenant_user_memberships (user_id, tenant_id)
    WHERE (status = 'ACTIVE');

ALTER TABLE public.tenant_user_memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.tenant_user_memberships FORCE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.tenant_user_memberships FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.tenant_user_memberships TO authenticated;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE 'GRANT ALL ON TABLE public.tenant_user_memberships TO service_role';
    END IF;
END $$;

DROP POLICY IF EXISTS authenticated_select_own_tenant_user_memberships ON public.tenant_user_memberships;
CREATE POLICY authenticated_select_own_tenant_user_memberships
    ON public.tenant_user_memberships
    AS PERMISSIVE FOR SELECT TO authenticated
    USING (user_id = (SELECT auth.uid()));

DROP POLICY IF EXISTS service_role_all_tenant_user_memberships ON public.tenant_user_memberships;
CREATE POLICY service_role_all_tenant_user_memberships
    ON public.tenant_user_memberships
    AS PERMISSIVE FOR ALL TO service_role
    USING (
        NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
        OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
    )
    WITH CHECK (
        NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
        OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
    );

-- Harden public.shop_subscriptions: drop legacy/tautological authenticated/public SELECT/ALL policies
ALTER TABLE public.shop_subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.shop_subscriptions FORCE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.shop_subscriptions FROM PUBLIC, anon, authenticated;
GRANT SELECT ON TABLE public.shop_subscriptions TO authenticated;

DO $$
DECLARE
    v_pol RECORD;
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'service_role') THEN
        EXECUTE 'GRANT ALL ON TABLE public.shop_subscriptions TO service_role';
    END IF;

    FOR v_pol IN
        SELECT policyname
        FROM pg_policies
        WHERE schemaname = 'public'
          AND tablename = 'shop_subscriptions'
          AND cmd IN ('SELECT', 'ALL')
          AND (roles && ARRAY['authenticated'::name, 'public'::name])
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS %I ON public.shop_subscriptions', v_pol.policyname);
    END LOOP;
END $$;

CREATE POLICY authenticated_select_shop_subscriptions_membership
    ON public.shop_subscriptions
    AS PERMISSIVE FOR SELECT TO authenticated
    USING (
        EXISTS (
            SELECT 1
            FROM public.tenant_user_memberships m
            WHERE m.tenant_id = shop_subscriptions.tenant_id
              AND m.user_id = (SELECT auth.uid())
              AND m.status = 'ACTIVE'
              AND m.role IN ('OWNER', 'BILLING_ADMIN')
        )
    );

DROP POLICY IF EXISTS service_role_all_shop_subscriptions ON public.shop_subscriptions;
CREATE POLICY service_role_all_shop_subscriptions
    ON public.shop_subscriptions
    AS PERMISSIVE FOR ALL TO service_role
    USING (
        NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
        OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
    )
    WITH CHECK (
        NULLIF(current_setting('app.current_tenant_id', true), '') IS NULL
        OR tenant_id::text = NULLIF(current_setting('app.current_tenant_id', true), '')
    );

-- ============================================================================
-- SECTION D: control_plane.tenant_prospects Least-Privilege RLS (Fail-Closed)
-- ============================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'control_plane_prospects_rw') THEN
        CREATE ROLE control_plane_prospects_rw
            NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END $$;

REVOKE ALL ON SCHEMA control_plane FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE control_plane.tenant_prospects FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE control_plane.tenant_prospects FROM control_plane_prospects_rw;

ALTER TABLE control_plane.tenant_prospects ENABLE ROW LEVEL SECURITY;
ALTER TABLE control_plane.tenant_prospects FORCE ROW LEVEL SECURITY;

GRANT USAGE ON SCHEMA control_plane TO control_plane_prospects_rw;
GRANT SELECT, INSERT, UPDATE ON TABLE control_plane.tenant_prospects TO control_plane_prospects_rw;

DO $$
DECLARE
    v_pol RECORD;
BEGIN
    FOR v_pol IN
        SELECT policyname
        FROM pg_policies
        WHERE schemaname = 'control_plane'
          AND tablename = 'tenant_prospects'
          AND (roles && ARRAY['public'::name, 'anon'::name, 'authenticated'::name, 'control_plane_prospects_rw'::name])
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS %I ON control_plane.tenant_prospects', v_pol.policyname);
    END LOOP;
END $$;

CREATE POLICY control_plane_prospects_rw_select
    ON control_plane.tenant_prospects
    AS PERMISSIVE FOR SELECT TO control_plane_prospects_rw
    USING (pg_has_role(current_user, 'control_plane_prospects_rw', 'USAGE'));

CREATE POLICY control_plane_prospects_rw_insert
    ON control_plane.tenant_prospects
    AS PERMISSIVE FOR INSERT TO control_plane_prospects_rw
    WITH CHECK (pg_has_role(current_user, 'control_plane_prospects_rw', 'USAGE'));

CREATE POLICY control_plane_prospects_rw_update
    ON control_plane.tenant_prospects
    AS PERMISSIVE FOR UPDATE TO control_plane_prospects_rw
    USING (pg_has_role(current_user, 'control_plane_prospects_rw', 'USAGE'))
    WITH CHECK (pg_has_role(current_user, 'control_plane_prospects_rw', 'USAGE'));

-- Deliberately withholding GRANT control_plane_prospects_rw TO service_role / boontrack_inbox_runtime / login principals.
