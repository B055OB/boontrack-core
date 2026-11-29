"""tests/test_tricore_runtime_contracts.py
Comprehensive unit, HTTP contract, and PostgreSQL integration tests for:
- Contract C: Subscription Status, entitlement_source vs subscription_status,
  GRACE_PERIOD (configurable 72h default), H-3 / H-1 / GRACE / NONE badges,
  and automatic FREE_FOREVER_FALLBACK.
- Contract D: Free Forever Quota (5 active products SSOT), deterministic
  ProductAccessState projection (created_at ASC, id ASC), zero auto-mutation,
  CCC PAUSED mutation blocks vs allowed delete/archive, and PAID/GRANTED recovery.
- Strict tenant isolation & TAX_POLICY_PENDING HTTP 409 hard gate preservation.
"""

from __future__ import annotations

import json
import os
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import psycopg2
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.database import get_db_connection
from app.core.jwt_secret import get_core_jwt_audience, get_core_jwt_issuer, get_jwt_secret
from app.core.security.payment_auth_guard import compute_internal_payment_hmac_signature
from app.core.subscription_guard import (
    evaluate_subscription_status,
    getTenantSubscriptionStatus,
    get_grace_period_hours,
    get_tenant_subscription_state,
)
from app.main import app as main_app
from app.routes.saas_billing_routes import saas_billing_router
from app.schemas.saas_billing import (
    ProductAccessReason,
    ProductAccessStatus,
    SaaSProduct,
)
from app.services.entitlement_service import (
    _PLAN_DEFAULTS,
    evaluate_tenant_product_quota,
    get_free_forever_product_limit,
    get_tenant_product_quota,
)
from app.services.onboarding_service import onboarding_service
from app.services.saas_billing_repository import SaaSBillingRepository

try:
    import jwt as _pyjwt
except ImportError:
    _pyjwt = None


def _issue_core_jwt(*, tenant_slug: str, tenant_id: str, role: str = "owner", merchant_id: str = "merchant-01") -> str:
    now_ts = int(time.time())
    payload = {
        "sub": merchant_id,
        "merchant_id": merchant_id,
        "role": role,
        "tenant_slug": tenant_slug,
        "tenant_id": tenant_id,
        "iss": get_core_jwt_issuer(),
        "aud": get_core_jwt_audience(),
        "iat": now_ts,
        "exp": now_ts + 3600,
    }
    if _pyjwt is not None:
        return _pyjwt.encode(payload, get_jwt_secret(), algorithm="HS256")
    from jose import jwt as _jose_jwt
    return _jose_jwt.encode(payload, get_jwt_secret(), algorithm="HS256")


def _seed_in_memory_tenant(
    slug: str,
    *,
    tenant_id: str | None = None,
    tier: str = "FREE",
    status: str = "active",
    is_active: bool = True,
    subscription_ends_at: str | None = None,
    trial_ends_at: str | None = None,
    metadata: dict | None = None,
    product_count: int = 0,
) -> tuple[str, list[dict]]:
    tid = tenant_id or str(uuid4())
    onboarding_service._tenants_by_slug[slug] = {
        "id": tid,
        "slug": slug,
        "name": f"Store {slug}",
        "tier": tier,
        "status": status,
        "is_active": is_active,
        "subscription_ends_at": subscription_ends_at,
        "trial_ends_at": trial_ends_at,
        "metadata": metadata or {},
    }
    base_dt = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
    products = []
    for idx in range(product_count):
        pid = f"{slug}-prod-{idx + 1:02d}"
        prod = {
            "id": pid,
            "tenant_id": tid,
            "title": f"Produk {idx + 1}",
            "slug": f"produk-{idx + 1}",
            "price": 50000 + (idx * 1000),
            "stock": 10,
            "is_active": True,
            "is_available": True,
            "created_at": (base_dt + timedelta(hours=idx)).isoformat(),
        }
        products.append(prod)
    onboarding_service._products_by_tenant[tid] = products
    return tid, products


def _cleanup_in_memory_tenant(slug: str, tid: str) -> None:
    onboarding_service._tenants_by_slug.pop(slug, None)
    onboarding_service._products_by_tenant.pop(tid, None)


class TestContractCEvaluation(unittest.TestCase):
    def test_alias_getTenantSubscriptionStatus_matches_evaluator(self):
        self.assertIs(getTenantSubscriptionStatus, get_tenant_subscription_state)

    def test_grace_period_preserves_entitlement_source_for_paid_trial_granted(self):
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        ended_24h_ago = (now - timedelta(hours=24)).isoformat()

        # PAID in grace
        paid_state = evaluate_subscription_status(
            {
                "id": str(uuid4()),
                "slug": "paid-grace",
                "tier": "STARTER",
                "status": "active",
                "is_active": True,
                "subscription_ends_at": ended_24h_ago,
                "metadata": {},
            },
            now=now,
        )
        self.assertEqual(paid_state["subscription_status"], "GRACE_PERIOD")
        self.assertEqual(paid_state["entitlement_source"], "PAID")
        self.assertEqual(paid_state["effective_plan_code"], "SHOP_STARTER_GROWTH_BUNDLE")
        self.assertEqual(paid_state["renewal_reminder"], "GRACE")
        self.assertEqual(paid_state["grace_period_started_at"], ended_24h_ago)
        self.assertEqual(
            paid_state["grace_period_ends_at"],
            (now + timedelta(hours=48)).isoformat(),
        )
        self.assertEqual(paid_state["hours_remaining"], 48)
        self.assertEqual(paid_state["days_remaining"], 2)
        self.assertFalse(paid_state["is_suspended"])

        # TRIAL in grace
        trial_state = evaluate_subscription_status(
            {
                "id": str(uuid4()),
                "slug": "trial-grace",
                "tier": "SOLO_TRIAL",
                "status": "trial",
                "is_active": True,
                "trial_ends_at": (now - timedelta(hours=10)).isoformat(),
                "metadata": {"is_trial": True},
            },
            now=now,
        )
        self.assertEqual(trial_state["subscription_status"], "GRACE_PERIOD")
        self.assertEqual(trial_state["entitlement_source"], "TRIAL")
        self.assertEqual(trial_state["renewal_reminder"], "GRACE")
        self.assertEqual(trial_state["hours_remaining"], 62)

        # GRANTED in grace
        granted_state = evaluate_subscription_status(
            {
                "id": str(uuid4()),
                "slug": "grant-grace",
                "tier": "TEAM_SCALE",
                "status": "active",
                "is_active": True,
                "subscription_ends_at": (now - timedelta(hours=12)).isoformat(),
                "metadata": {"subscription": {"type": "granted"}},
            },
            now=now,
        )
        self.assertEqual(granted_state["subscription_status"], "GRACE_PERIOD")
        self.assertEqual(granted_state["entitlement_source"], "GRANTED")
        self.assertEqual(granted_state["renewal_reminder"], "GRACE")
        self.assertEqual(granted_state["hours_remaining"], 60)

    def test_renewal_reminder_badges_h3_h1_none_and_grace(self):
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

        def _eval_with_delta(delta: timedelta) -> dict:
            return evaluate_subscription_status(
                {
                    "id": str(uuid4()),
                    "slug": "badge-test",
                    "tier": "SHOP_ADS_PERFORMANCE",
                    "status": "active",
                    "is_active": True,
                    "subscription_ends_at": (now + delta).isoformat(),
                    "metadata": {},
                },
                now=now,
            )

        # > 72h -> NONE
        s_96h = _eval_with_delta(timedelta(hours=96))
        self.assertEqual(s_96h["subscription_status"], "ACTIVE")
        self.assertEqual(s_96h["renewal_reminder"], "NONE")
        self.assertEqual(s_96h["days_remaining"], 4)
        self.assertEqual(s_96h["hours_remaining"], 96)

        # 72h -> H-3
        s_72h = _eval_with_delta(timedelta(hours=72))
        self.assertEqual(s_72h["renewal_reminder"], "H-3")
        self.assertEqual(s_72h["days_remaining"], 3)
        self.assertEqual(s_72h["hours_remaining"], 72)

        # 49h -> H-3 (48h < remaining <= 72h)
        s_49h = _eval_with_delta(timedelta(hours=49))
        self.assertEqual(s_49h["renewal_reminder"], "H-3")

        # 48h -> NONE (not > 48h)
        s_48h = _eval_with_delta(timedelta(hours=48))
        self.assertEqual(s_48h["renewal_reminder"], "NONE")

        # 24h -> H-1 (0h < remaining <= 24h)
        s_24h = _eval_with_delta(timedelta(hours=24))
        self.assertEqual(s_24h["renewal_reminder"], "H-1")
        self.assertEqual(s_24h["days_remaining"], 1)
        self.assertEqual(s_24h["hours_remaining"], 24)

        # 1h -> H-1
        s_1h = _eval_with_delta(timedelta(hours=1))
        self.assertEqual(s_1h["renewal_reminder"], "H-1")
        self.assertEqual(s_1h["days_remaining"], 0)
        self.assertEqual(s_1h["hours_remaining"], 1)

    def test_after_grace_period_falls_back_to_shop_free_forever_without_403_block(self):
        now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
        ended_73h_ago = (now - timedelta(hours=73)).isoformat()

        state = evaluate_subscription_status(
            {
                "id": str(uuid4()),
                "slug": "fallback-shop",
                "tier": "SHOP_ADS_PERFORMANCE",
                "status": "active",
                "is_active": True,
                "subscription_ends_at": ended_73h_ago,
                "metadata": {},
            },
            now=now,
        )
        self.assertEqual(state["effective_plan_code"], "SHOP_FREE_FOREVER")
        self.assertEqual(state["subscription_status"], "FREE_FOREVER_FALLBACK")
        self.assertEqual(state["entitlement_source"], "FREE_DEFAULT")
        self.assertEqual(state["origin_plan_code"], "SHOP_ADS_PERFORMANCE")
        self.assertEqual(state["renewal_reminder"], "NONE")
        self.assertFalse(state["is_suspended"])
        self.assertEqual(state["days_remaining"], 0)
        self.assertEqual(state["hours_remaining"], 0)

    def test_configurable_grace_period_via_env(self):
        with patch.dict(os.environ, {"SAAS_SUBSCRIPTION_GRACE_PERIOD_HOURS": "48"}):
            self.assertEqual(get_grace_period_hours(), 48)
            now = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)
            # 50h past expiry should already be FREE_FOREVER_FALLBACK when grace is 48h
            state = evaluate_subscription_status(
                {
                    "id": str(uuid4()),
                    "slug": "env-grace-shop",
                    "tier": "STARTER",
                    "status": "active",
                    "is_active": True,
                    "subscription_ends_at": (now - timedelta(hours=50)).isoformat(),
                    "metadata": {},
                },
                now=now,
            )
            self.assertEqual(state["grace_period_hours"], 48)
            self.assertEqual(state["subscription_status"], "FREE_FOREVER_FALLBACK")
            self.assertEqual(state["effective_plan_code"], "SHOP_FREE_FOREVER")


class TestContractDQuotaAndEnforcement(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main_app)
        self._sb_patch = patch("app.services.whatsapp_service.get_supabase", return_value=None)
        self._sb_patch.start()

    def tearDown(self):
        self._sb_patch.stop()

    def test_ssot_free_forever_limit_is_5(self):
        self.assertEqual(get_free_forever_product_limit(), 5)
        self.assertEqual(_PLAN_DEFAULTS["FREE"]["limits"]["max_active_products"], 5)
        self.assertEqual(_PLAN_DEFAULTS["FREE"]["capabilities"]["products"]["max_active"], 5)
        self.assertEqual(_PLAN_DEFAULTS["SHOP_FREE_FOREVER"]["limits"]["max_active_products"], 5)

    def test_quota_projection_for_0_5_6_and_7_active_products_zero_mutation(self):
        base_dt = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)

        def _make_prods(count: int) -> list[dict]:
            # Intentionally create in reverse order to test deterministic sorting (created_at ASC, id ASC)
            rows = []
            for idx in range(count - 1, -1, -1):
                rows.append({
                    "id": f"prod-{idx + 1:02d}",
                    "slug": f"prod-{idx + 1:02d}",
                    "title": f"Product {idx + 1}",
                    "is_active": True,
                    "created_at": (base_dt + timedelta(hours=idx)).isoformat(),
                })
            return rows

        # 0 products
        q0 = evaluate_tenant_product_quota(
            tenant_slug="s0",
            plan_code="SHOP_FREE_FOREVER",
            products=[],
        )
        self.assertEqual(q0.product_limit, 5)
        self.assertEqual(q0.persisted_active_product_count, 0)
        self.assertEqual(q0.effective_active_product_count, 0)
        self.assertEqual(q0.remaining_product_slots, 5)
        self.assertTrue(q0.can_create_product)
        self.assertFalse(q0.is_over_quota)
        self.assertEqual(q0.items, [])

        # 5 products
        q5 = evaluate_tenant_product_quota(
            tenant_slug="s5",
            plan_code="SHOP_FREE_FOREVER",
            products=_make_prods(5),
        )
        self.assertEqual(q5.persisted_active_product_count, 5)
        self.assertEqual(q5.effective_active_product_count, 5)
        self.assertEqual(q5.remaining_product_slots, 0)
        self.assertFalse(q5.can_create_product)
        self.assertFalse(q5.is_over_quota)
        self.assertTrue(all(i.access_status == ProductAccessStatus.ACTIVE for i in q5.items))
        self.assertEqual([i.product_id for i in q5.items], ["prod-01", "prod-02", "prod-03", "prod-04", "prod-05"])

        # 6 products
        q6 = evaluate_tenant_product_quota(
            tenant_slug="s6",
            plan_code="SHOP_FREE_FOREVER",
            products=_make_prods(6),
        )
        self.assertEqual(q6.persisted_active_product_count, 6)
        self.assertEqual(q6.effective_active_product_count, 5)
        self.assertEqual(q6.remaining_product_slots, 0)
        self.assertFalse(q6.can_create_product)
        self.assertTrue(q6.is_over_quota)
        self.assertEqual([i.access_status for i in q6.items], [ProductAccessStatus.ACTIVE] * 5 + [ProductAccessStatus.PAUSED])
        self.assertEqual(q6.items[5].reason, ProductAccessReason.OVER_FREE_FOREVER_QUOTA)

        # 7 products (Staging baseline simulation) -> zero mutation
        raw_7 = _make_prods(7)
        q7 = evaluate_tenant_product_quota(
            tenant_slug="s7",
            plan_code="SHOP_FREE_FOREVER",
            products=raw_7,
        )
        self.assertEqual(q7.persisted_active_product_count, 7)
        self.assertEqual(q7.effective_active_product_count, 5)
        self.assertEqual(q7.remaining_product_slots, 0)
        self.assertFalse(q7.can_create_product)
        self.assertTrue(q7.is_over_quota)
        self.assertEqual(
            [i.access_status for i in q7.items],
            [ProductAccessStatus.ACTIVE] * 5 + [ProductAccessStatus.PAUSED] * 2,
        )
        self.assertEqual(q7.items[5].product_id, "prod-06")
        self.assertEqual(q7.items[6].product_id, "prod-07")
        # Zero auto-mutation check
        self.assertTrue(all(p["is_active"] is True for p in raw_7))

    def test_ccc_paused_product_blocks_create_edit_stock_activate_but_allows_read_archive_delete_and_recovery(self):
        slug = f"ccc-shop-{uuid4().hex[:8]}"
        tid, prods = _seed_in_memory_tenant(slug, tier="FREE", product_count=7)
        try:
            paused_id = f"{slug}-prod-07"
            paused_id_6 = f"{slug}-prod-06"
            active_id = f"{slug}-prod-01"

            # 1. Reading paused product detail is ALLOWED
            r_get = self.client.get(f"/api/v1/products/{paused_id}?tenant_slug={slug}")
            self.assertEqual(r_get.status_code, 200)

            # 2. Creating new product when over quota is REJECTED (HTTP 403)
            r_create = self.client.post(
                f"/api/v1/tenants/{slug}/products",
                json={"title": "Produk Ke-8", "price": 75000},
            )
            self.assertEqual(r_create.status_code, 403)
            self.assertEqual(r_create.json()["error"], "PRODUCT_QUOTA_EXCEEDED")

            # 3. Editing content/price on PAUSED product is REJECTED (HTTP 403)
            r_edit_paused = self.client.patch(
                f"/api/v1/products/{paused_id}",
                json={"tenant_slug": slug, "title": "Diedit Saat Paused", "price": 99000},
            )
            self.assertEqual(r_edit_paused.status_code, 403)
            self.assertEqual(r_edit_paused.json()["error"], "PRODUCT_PAUSED_BY_QUOTA")

            r_put_paused = self.client.put(
                f"/api/v1/tenants/{slug}/products/{paused_id}",
                json={"title": "Put Saat Paused", "price": 88000},
            )
            self.assertEqual(r_put_paused.status_code, 403)
            self.assertEqual(r_put_paused.json()["error"], "PRODUCT_PAUSED_BY_QUOTA")

            # 4. Mutating stock on PAUSED product is REJECTED (HTTP 403)
            r_stock_paused = self.client.post(
                f"/api/v1/products/{paused_id}/deduct-stock?tenant_slug={slug}",
                json={"quantity": 1, "tenant_slug": slug},
            )
            self.assertEqual(r_stock_paused.status_code, 403)
            self.assertEqual(r_stock_paused.json()["error"], "PRODUCT_PAUSED_BY_QUOTA")

            # 5. Editing ACTIVE product (within 5 oldest) is ALLOWED
            r_edit_active = self.client.patch(
                f"/api/v1/products/{active_id}",
                json={"tenant_slug": slug, "title": "Produk 1 Updated"},
            )
            self.assertEqual(r_edit_active.status_code, 200)

            # 6. Archiving PAUSED product via is_active=false is ALLOWED (7 -> 6)
            r_archive = self.client.patch(
                f"/api/v1/products/{paused_id}",
                json={"tenant_slug": slug, "is_active": False},
            )
            self.assertEqual(r_archive.status_code, 200)
            q_after_archive = get_tenant_product_quota(slug)
            self.assertEqual(q_after_archive.persisted_active_product_count, 6)
            self.assertTrue(q_after_archive.is_over_quota)

            # 7. Trying to re-activate archived product while still over quota (6 > 5) is REJECTED (HTTP 403)
            r_reactivate = self.client.patch(
                f"/api/v1/products/{paused_id}",
                json={"tenant_slug": slug, "is_active": True},
            )
            self.assertEqual(r_reactivate.status_code, 403)
            self.assertEqual(r_reactivate.json()["error"], "PRODUCT_QUOTA_EXCEEDED")

            # 8. Deleting remaining PAUSED product (6 -> 5) is ALLOWED and restores compliance
            r_delete = self.client.delete(f"/api/v1/tenants/{slug}/products/{paused_id_6}")
            self.assertEqual(r_delete.status_code, 200)
            q_at_5 = get_tenant_product_quota(slug)
            self.assertEqual(q_at_5.persisted_active_product_count, 5)
            self.assertEqual(q_at_5.effective_active_product_count, 5)
            self.assertFalse(q_at_5.is_over_quota)
            self.assertFalse(q_at_5.can_create_product)

            # 9. Deleting 1 more product (5 -> 4) opens 1 slot
            r_delete_2 = self.client.delete(f"/api/v1/tenants/{slug}/products/{slug}-prod-05")
            self.assertEqual(r_delete_2.status_code, 200)
            q_at_4 = get_tenant_product_quota(slug)
            self.assertEqual(q_at_4.persisted_active_product_count, 4)
            self.assertEqual(q_at_4.remaining_product_slots, 1)
            self.assertTrue(q_at_4.can_create_product)

            # 10. Automatic recovery when upgraded to PAID or GRANTED (restore 7 active products)
            _seed_in_memory_tenant(
                slug,
                tenant_id=tid,
                tier="SHOP_STARTER_GROWTH_BUNDLE",
                status="active",
                subscription_ends_at=(datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                product_count=7,
            )
            q_paid = get_tenant_product_quota(slug)
            self.assertEqual(q_paid.entitlement_source, "PAID")
            self.assertEqual(q_paid.plan_code, "SHOP_STARTER_GROWTH_BUNDLE")
            self.assertFalse(q_paid.is_over_quota)
            self.assertTrue(q_paid.can_create_product)
            self.assertTrue(all(i.access_status == ProductAccessStatus.ACTIVE for i in q_paid.items))

            # Upgrade to GRANTED also recovers all 7 products
            _seed_in_memory_tenant(
                slug,
                tenant_id=tid,
                tier="TEAM_SCALE",
                status="active",
                metadata={"subscription": {"type": "granted"}},
                product_count=7,
            )
            q_granted = get_tenant_product_quota(slug)
            self.assertEqual(q_granted.entitlement_source, "GRANTED")
            self.assertFalse(q_granted.is_over_quota)
            self.assertTrue(all(i.access_status == ProductAccessStatus.ACTIVE for i in q_granted.items))
        finally:
            _cleanup_in_memory_tenant(slug, tid)


class TestContractCDAuthenticatedEndpointsAndIsolation(unittest.TestCase):
    def setUp(self):
        self._sb_patch = patch("app.services.whatsapp_service.get_supabase", return_value=None)
        self._sb_patch.start()
        self.app = FastAPI()
        self.app.include_router(saas_billing_router)
        self.client = TestClient(self.app)
        self.slug_a = f"iso-alpha-{uuid4().hex[:8]}"
        self.slug_b = f"iso-beta-{uuid4().hex[:8]}"
        self.tid_a, _ = _seed_in_memory_tenant(
            self.slug_a,
            tier="FREE",
            product_count=7,
        )
        self.tid_b, _ = _seed_in_memory_tenant(
            self.slug_b,
            tier="SHOP_ADS_PERFORMANCE",
            subscription_ends_at=(datetime.now(timezone.utc) + timedelta(hours=12)).isoformat(),
            product_count=2,
        )

    def tearDown(self):
        _cleanup_in_memory_tenant(self.slug_a, self.tid_a)
        _cleanup_in_memory_tenant(self.slug_b, self.tid_b)
        self._sb_patch.stop()

    def test_unauthenticated_requests_fail_closed_401(self):
        r1 = self.client.get(f"/api/v1/saas-billing/tenants/{self.slug_a}/subscription-status")
        self.assertEqual(r1.status_code, 401)
        self.assertEqual(r1.json()["error"]["code"], "BILLING_AUTH_REQUIRED")

        r2 = self.client.get(f"/api/v1/saas-billing/tenants/{self.slug_a}/product-quota")
        self.assertEqual(r2.status_code, 401)
        self.assertEqual(r2.json()["error"]["code"], "BILLING_AUTH_REQUIRED")

    def test_cross_tenant_access_is_rejected_403(self):
        token_a = _issue_core_jwt(tenant_slug=self.slug_a, tenant_id=self.tid_a)

        # Tenant A token trying to read Tenant B subscription-status -> 403
        r_sub = self.client.get(
            f"/api/v1/saas-billing/tenants/{self.slug_b}/subscription-status",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(r_sub.status_code, 403)
        self.assertEqual(r_sub.json()["error"]["code"], "BILLING_TENANT_ISOLATION_VIOLATION")

        # Tenant A token trying to read Tenant B product-quota -> 403
        r_quota = self.client.get(
            f"/api/v1/saas-billing/tenants/{self.slug_b}/product-quota",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(r_quota.status_code, 403)
        self.assertEqual(r_quota.json()["error"]["code"], "BILLING_TENANT_ISOLATION_VIOLATION")

        # Header spoofing X-Tenant-ID for Tenant B with Tenant A token on Tenant A route -> 403
        r_spoof = self.client.get(
            f"/api/v1/saas-billing/tenants/{self.slug_a}/product-quota",
            headers={"Authorization": f"Bearer {token_a}", "X-Tenant-ID": self.slug_b},
        )
        self.assertEqual(r_spoof.status_code, 403)
        self.assertEqual(r_spoof.json()["error"]["code"], "BILLING_TENANT_ISOLATION_VIOLATION")

    def test_authenticated_same_tenant_returns_contract_c_and_d_payloads(self):
        token_a = _issue_core_jwt(tenant_slug=self.slug_a, tenant_id=self.tid_a)
        token_b = _issue_core_jwt(tenant_slug=self.slug_b, tenant_id=self.tid_b)

        r_sub_b = self.client.get(
            f"/api/v1/saas-billing/tenants/{self.slug_b}/subscription-status",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        self.assertEqual(r_sub_b.status_code, 200)
        sub_payload = r_sub_b.json()
        self.assertEqual(sub_payload["tenant_slug"], self.slug_b)
        self.assertEqual(sub_payload["entitlement_source"], "PAID")
        self.assertEqual(sub_payload["subscription_status"], "ACTIVE")
        self.assertEqual(sub_payload["effective_plan_code"], "SHOP_ADS_PERFORMANCE")
        self.assertEqual(sub_payload["renewal_reminder"], "H-1")
        self.assertEqual(sub_payload["hours_remaining"], 12)
        self.assertEqual(sub_payload["days_remaining"], 0)

        r_quota_a = self.client.get(
            f"/api/v1/saas-billing/tenants/{self.slug_a}/product-quota",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        self.assertEqual(r_quota_a.status_code, 200)
        quota_payload = r_quota_a.json()
        self.assertEqual(quota_payload["tenant_slug"], self.slug_a)
        self.assertEqual(quota_payload["plan_code"], "SHOP_FREE_FOREVER")
        self.assertEqual(quota_payload["product_limit"], 5)
        self.assertEqual(quota_payload["persisted_active_product_count"], 7)
        self.assertEqual(quota_payload["effective_active_product_count"], 5)
        self.assertEqual(quota_payload["remaining_product_slots"], 0)
        self.assertFalse(quota_payload["can_create_product"])
        self.assertTrue(quota_payload["is_over_quota"])
        self.assertEqual(len(quota_payload["items"]), 7)
        self.assertEqual(sum(1 for i in quota_payload["items"] if i["access_status"] == "ACTIVE"), 5)
        self.assertEqual(sum(1 for i in quota_payload["items"] if i["access_status"] == "PAUSED"), 2)

    def test_tax_policy_pending_hard_gate_remains_409(self):
        resp = self.client.post(
            "/api/v1/saas-billing/payment-intents",
            json={"product": "SHOP", "quote_id": "sq_guard_check"},
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["error"]["code"], "BILLING_TAX_POLICY_PENDING")


def _is_pg_5433_ready() -> bool:
    try:
        conn = psycopg2.connect("postgresql://postgres@127.0.0.1:5433/test_boontrack", connect_timeout=2)
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.saas_billing_entitlement_events');")
            ok = bool((cur.fetchone() or [None])[0])
        conn.close()
        return ok
    except Exception:
        return False


@unittest.skipUnless(_is_pg_5433_ready(), "Local disposable PostgreSQL 5433 with Migration 038 schema is required")
class TestContractCDPostgresRepository(unittest.TestCase):
    def setUp(self):
        self.repo = SaaSBillingRepository()
        self.tenant_id = str(uuid4())
        self.tenant_slug = f"pg-tricore-{uuid4().hex[:8]}"
        self.other_tenant_id = str(uuid4())
        self.other_slug = f"pg-other-{uuid4().hex[:8]}"
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.products');")
                self.has_products_table = bool((cur.fetchone() or [None])[0])
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'tenants';
                    """
                )
                tenant_cols = {r[0] for r in cur.fetchall()}
                if "tier" in tenant_cols and "status" in tenant_cols:
                    cur.execute(
                        """
                        INSERT INTO public.tenants (id, slug, name, tier, status, is_active)
                        VALUES (%s, %s, 'TriCore PG Tenant', 'FREE', 'ACTIVE', true),
                               (%s, %s, 'TriCore Other Tenant', 'FREE', 'ACTIVE', true);
                        """,
                        (self.tenant_id, self.tenant_slug, self.other_tenant_id, self.other_slug),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO public.tenants (id, slug, name, is_active)
                        VALUES (%s, %s, 'TriCore PG Tenant', true),
                               (%s, %s, 'TriCore Other Tenant', true);
                        """,
                        (self.tenant_id, self.tenant_slug, self.other_tenant_id, self.other_slug),
                    )
                if self.has_products_table:
                    base_dt = datetime(2026, 11, 1, 0, 0, 0, tzinfo=timezone.utc)
                    for idx in range(7):
                        cur.execute(
                            """
                            INSERT INTO public.products (id, tenant_id, name, title, slug, price, is_active, created_at)
                            VALUES (%s, %s, %s, %s, %s, 50000, true, %s);
                            """,
                            (
                                str(uuid4()),
                                self.tenant_id,
                                f"PG Prod {idx + 1}",
                                f"PG Prod {idx + 1}",
                                f"pg-prod-{idx + 1}",
                                base_dt + timedelta(hours=idx),
                            ),
                        )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        conn = get_db_connection()
        try:
            with conn.cursor() as cur:
                if self.has_products_table:
                    cur.execute("DELETE FROM public.products WHERE tenant_id IN (%s, %s);", (self.tenant_id, self.other_tenant_id))
                cur.execute("DELETE FROM public.tenants WHERE id IN (%s, %s);", (self.tenant_id, self.other_tenant_id))
            conn.commit()
        finally:
            conn.close()

    def test_postgres_subscription_status_and_product_quota_read_only(self):
        sub_state = self.repo.get_tenant_subscription_status(tenant_slug_or_id=self.tenant_slug)
        self.assertEqual(sub_state["canonical_tenant_id"], self.tenant_id)
        self.assertEqual(sub_state["effective_plan_code"], "SHOP_FREE_FOREVER")
        self.assertEqual(sub_state["entitlement_source"], "FREE_DEFAULT")

        if self.has_products_table:
            quota = self.repo.get_tenant_product_quota(tenant_slug_or_id=self.tenant_slug)
            self.assertEqual(quota.persisted_active_product_count, 7)
            self.assertEqual(quota.effective_active_product_count, 5)
            self.assertTrue(quota.is_over_quota)
            self.assertFalse(quota.can_create_product)
            self.assertEqual(sum(1 for i in quota.items if i.access_status == ProductAccessStatus.PAUSED), 2)

            # Verify Zero Auto-Mutation in PostgreSQL
            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) FROM public.products WHERE tenant_id = %s AND is_active = true;", (self.tenant_id,))
                    self.assertEqual(cur.fetchone()[0], 7)
            finally:
                conn.close()

            # Other tenant sees 0 products (strict isolation)
            other_quota = self.repo.get_tenant_product_quota(tenant_slug_or_id=self.other_slug)
            self.assertEqual(other_quota.persisted_active_product_count, 0)
            self.assertEqual(other_quota.remaining_product_slots, 5)


class TestDisposablePortGuardRuntimeMode(unittest.TestCase):
    def test_strict_guard_active_rejects_non_5433_port_before_connect(self):
        with (
            patch("app.core.database.is_strict_test_guard_active", return_value=True),
            patch("app.core.security.test_isolation_guard.is_strict_test_guard_active", return_value=True),
            patch("app.core.database.psycopg2.connect") as mock_connect,
        ):
            with patch.dict(
                os.environ,
                {"DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/test_boontrack"},
                clear=False,
            ):
                with self.assertRaises(RuntimeError) as ctx_url:
                    get_db_connection()
                self.assertIn("5432", str(ctx_url.exception))
                self.assertIn("5433", str(ctx_url.exception))
                mock_connect.assert_not_called()

            with patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "",
                    "POSTGRES_HOST": "127.0.0.1",
                    "POSTGRES_PORT": "5432",
                    "POSTGRES_DB": "test_boontrack",
                    "POSTGRES_USER": "postgres",
                    "POSTGRES_PASSWORD": "postgres",
                },
                clear=False,
            ):
                with self.assertRaises(RuntimeError) as ctx_discrete:
                    get_db_connection()
                self.assertIn("5432", str(ctx_discrete.exception))
                self.assertIn("5433", str(ctx_discrete.exception))
                mock_connect.assert_not_called()

    def test_strict_guard_inactive_allows_runtime_port_5432(self):
        fake_conn = object()
        with (
            patch("app.core.database.is_strict_test_guard_active", return_value=False),
            patch("app.core.security.test_isolation_guard.is_strict_test_guard_active", return_value=False),
            patch("app.core.database.psycopg2.connect", return_value=fake_conn) as mock_connect,
        ):
            staging_dsn = "postgresql://postgres@127.0.0.1:5432/boontrack_staging"
            with patch.dict(os.environ, {"DATABASE_URL": staging_dsn}, clear=False):
                conn = get_db_connection()
                self.assertIs(conn, fake_conn)
                mock_connect.assert_called_once_with(staging_dsn)

            mock_connect.reset_mock()
            with patch.dict(
                os.environ,
                {
                    "DATABASE_URL": "",
                    "POSTGRES_HOST": "127.0.0.1",
                    "POSTGRES_PORT": "5432",
                    "POSTGRES_DB": "boontrack_staging",
                    "POSTGRES_USER": "postgres",
                    "POSTGRES_PASSWORD": "runtime-password",
                },
                clear=False,
            ):
                conn = get_db_connection()
                self.assertIs(conn, fake_conn)
                mock_connect.assert_called_once_with(
                    host="127.0.0.1",
                    port="5432",
                    dbname="boontrack_staging",
                    user="postgres",
                    password="runtime-password",
                )



# ---------------------------------------------------------------------------
# Stage 4 Blocker 1A: canonical tenant UUID & real product count under Supabase-style RLS
# ---------------------------------------------------------------------------
# The staging Supabase schema differs from migration 027: the `authenticated` role has no
# privilege on public.tenants / shop_subscriptions, and products RLS keys off
# request.jwt.claims.tenant_id (not app.current_tenant_id). These tests model exactly that
# with an in-process fake so they never touch a real database (and never port 5432/5433).

BLOCKER_ONLINEBOOST_TID = "11111111-1111-1111-1111-111111111111"
BLOCKER_AUDIT_TID = "2f9cc4af-4b81-44c3-9009-69c7c8bc0765"
BLOCKER_FREE_TID = "33333333-3333-3333-3333-333333333333"
BLOCKER_OTHER_TID = "11111111-2222-3333-4444-555555555555"

_BLOCKER_TENANT_COLS = [
    "id", "slug", "name", "tier", "status", "is_active",
    "trial_ends_at", "subscription_ends_at", "metadata",
]
_BLOCKER_PRODUCT_COLS = ["id", "tenant_id", "slug", "title", "name", "is_active", "is_available", "created_at"]


class _BlockerPermissionDenied(Exception):
    pass


class _BlockerState:
    def __init__(self, tenants: list[dict], products: list[dict]):
        self.tenants = tenants
        self.products = products
        self.role = "service"
        self.app_tenant = None
        self.jwt_tenant = None
        self.executed: list[tuple] = []


class _BlockerCursor:
    def __init__(self, state: _BlockerState):
        self.s = state
        self._rows: list[tuple] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @staticmethod
    def _selected(text: str) -> list[str]:
        return text.split(" FROM ")[0][len("SELECT "):].split(", ")

    def execute(self, sql, params=None):
        s = self.s
        text = " ".join(str(sql).split())
        s.executed.append((s.role, text, params, s.app_tenant, s.jwt_tenant))
        self._rows = []
        if text.startswith("SET LOCAL ROLE authenticated"):
            s.role = "authenticated"
        elif text.startswith("RESET ROLE"):
            s.role, s.app_tenant, s.jwt_tenant = "service", None, None
        elif "set_config('app.current_tenant_id'" in text:
            s.app_tenant = params[0]
        elif "set_config('request.jwt.claims'" in text:
            s.jwt_tenant = json.loads(params[0]).get("tenant_id")
        elif "information_schema.columns" in text:
            table = params[0]
            if table == "tenants" and s.role != "authenticated":
                self._rows = [(c,) for c in _BLOCKER_TENANT_COLS]
            elif table == "products":
                self._rows = [(c,) for c in _BLOCKER_PRODUCT_COLS]
        elif "FROM public.tenants" in text:
            if s.role == "authenticated":
                raise _BlockerPermissionDenied("permission denied for table tenants")
            cols = self._selected(text)
            target = str(params[0]).lower()
            for t in s.tenants:
                if t["id"].lower() == target or t["slug"].lower() == target:
                    self._rows = [tuple(t.get(c) for c in cols)]
                    break
        elif "to_regclass('public.products')" in text:
            self._rows = [("products",)]
        elif "to_regclass(" in text:
            self._rows = [(None,)]
        elif "FROM public.products" in text:
            cols = self._selected(text)
            tid = params[0]
            if s.role == "authenticated" and s.jwt_tenant != tid:
                self._rows = []  # RLS: products_merchant_manage_own
            else:
                self._rows = [
                    tuple(p.get(c) for c in cols)
                    for p in s.products
                    if p["tenant_id"] == tid
                ]

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _BlockerConn:
    def __init__(self, state: _BlockerState):
        self.state = state
        self.closed = False

    def cursor(self):
        return _BlockerCursor(self.state)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        self.closed = True


def _blocker_state(*, onlineboost_active: int = 7) -> _BlockerState:
    def tenant(tid, slug, tier):
        return {
            "id": tid, "slug": slug, "name": slug, "tier": tier, "status": "active",
            "is_active": True, "trial_ends_at": None, "subscription_ends_at": None, "metadata": {},
        }

    base = datetime(2026, 11, 1, tzinfo=timezone.utc)

    def prods(tid, prefix, count, *, inactive=0):
        rows = []
        for i in range(count + inactive):
            rows.append({
                "id": f"{prefix}-{i + 1:02d}", "tenant_id": tid, "slug": f"{prefix}-{i + 1:02d}",
                "title": f"{prefix} {i + 1}", "name": f"{prefix} {i + 1}",
                "is_active": i < count, "is_available": True,
                "created_at": base + timedelta(hours=i),
            })
        return rows

    return _BlockerState(
        tenants=[
            tenant(BLOCKER_ONLINEBOOST_TID, "onlineboost", "PRO_SCALE"),
            tenant(BLOCKER_AUDIT_TID, "staging-merchant-audit", "PRO"),
            tenant(BLOCKER_FREE_TID, "free-shop", "FREE"),
            tenant(BLOCKER_OTHER_TID, "toko-demo", "FREE"),
        ],
        products=(
            prods(BLOCKER_ONLINEBOOST_TID, "ob", onlineboost_active, inactive=1)
            + prods(BLOCKER_AUDIT_TID, "audit", 2)
            + prods(BLOCKER_FREE_TID, "free", 7)
            + prods(BLOCKER_OTHER_TID, "other", 3)
        ),
    )


class TestBlocker1ACanonicalTenantAndProductCount(unittest.TestCase):
    def setUp(self):
        self.state = _blocker_state()
        self.repo = SaaSBillingRepository(connection_factory=lambda: _BlockerConn(self.state))

    def test_canonical_tenant_id_equals_public_tenants_id(self):
        for slug, expected in (
            ("onlineboost", BLOCKER_ONLINEBOOST_TID),
            ("staging-merchant-audit", BLOCKER_AUDIT_TID),
        ):
            by_slug = self.repo.get_tenant_subscription_status(tenant_slug_or_id=slug)
            by_uuid = self.repo.get_tenant_subscription_status(tenant_slug_or_id=expected)
            for state in (by_slug, by_uuid):
                self.assertEqual(state["canonical_tenant_id"], expected)
                self.assertEqual(state["tenant_id"], expected)
                self.assertEqual(state["tenant_slug"], slug)

    def test_tenants_table_is_never_queried_under_authenticated_role(self):
        self.repo.get_tenant_product_quota(tenant_slug_or_id="onlineboost")
        for role, text, *_ in self.state.executed:
            if "public.tenants" in text:
                self.assertEqual(role, "service", text)

    def test_persisted_active_product_count_reads_actual_active_rows(self):
        quota = self.repo.get_tenant_product_quota(tenant_slug_or_id="onlineboost")
        # 7 active + 1 inactive row in the fixture: only is_active = true counts.
        self.assertEqual(quota.canonical_tenant_id, BLOCKER_ONLINEBOOST_TID)
        self.assertEqual(quota.plan_code, "SHOP_ADS_PERFORMANCE")
        self.assertEqual(quota.persisted_active_product_count, 7)
        self.assertEqual(quota.effective_active_product_count, 7)
        self.assertIsNone(quota.product_limit)
        self.assertIsNone(quota.remaining_product_slots)
        self.assertTrue(quota.can_create_product)
        self.assertFalse(quota.is_over_quota)
        self.assertEqual(len(quota.items), 7)

    def test_free_plan_limit_is_applied_consistently_to_real_count(self):
        quota = self.repo.get_tenant_product_quota(tenant_slug_or_id="free-shop")
        self.assertEqual(quota.plan_code, "SHOP_FREE_FOREVER")
        self.assertEqual(quota.persisted_active_product_count, 7)
        self.assertEqual(quota.product_limit, 5)
        self.assertEqual(quota.effective_active_product_count, 5)
        self.assertEqual(quota.remaining_product_slots, 0)
        self.assertFalse(quota.can_create_product)
        self.assertTrue(quota.is_over_quota)

    def test_product_reads_are_scoped_to_the_single_canonical_tenant(self):
        audit = self.repo.get_tenant_product_quota(tenant_slug_or_id="staging-merchant-audit")
        self.assertEqual(audit.persisted_active_product_count, 2)
        other = self.repo.get_tenant_product_quota(tenant_slug_or_id="toko-demo")
        self.assertEqual(other.persisted_active_product_count, 3)
        product_queries = [e for e in self.state.executed if "FROM public.products" in e[1]]
        self.assertTrue(product_queries)
        for role, _text, params, app_tenant, jwt_tenant in product_queries:
            self.assertEqual(role, "authenticated")
            self.assertEqual(app_tenant, params[0])
            self.assertEqual(jwt_tenant, params[0])

    def test_unknown_tenant_fails_closed(self):
        from app.services.saas_billing_repository import SaaSBillingRepositoryError

        with self.assertRaises(SaaSBillingRepositoryError) as ctx:
            self.repo.get_tenant_subscription_status(tenant_slug_or_id="does-not-exist")
        self.assertEqual(str(ctx.exception), "BILLING_CANONICAL_TENANT_NOT_FOUND")


class TestBlocker1ARoutesUseAuthoritativeTenant(unittest.TestCase):
    def setUp(self):
        self._sb_patch = patch("app.services.whatsapp_service.get_supabase", return_value=None)
        self._sb_patch.start()
        self.state = _blocker_state()
        self._db_patch = patch(
            "app.services.saas_billing_repository.get_db_connection",
            side_effect=lambda: _BlockerConn(self.state),
        )
        self._db_patch.start()
        self.app = FastAPI()
        self.app.include_router(saas_billing_router)
        self.client = TestClient(self.app)
        # Simulate the poisoned process-local registry observed on staging:
        # a random, non-canonical UUID cached for the same slug.
        self.random_tid = str(uuid4())
        onboarding_service._tenants_by_slug["onlineboost"] = {
            "id": self.random_tid, "slug": "onlineboost", "tier": "STARTER", "is_active": True, "metadata": {},
        }
        self.token = _issue_core_jwt(tenant_slug="onlineboost", tenant_id=BLOCKER_ONLINEBOOST_TID)

    def tearDown(self):
        onboarding_service._tenants_by_slug.pop("onlineboost", None)
        self._db_patch.stop()
        self._sb_patch.stop()

    def _get(self, suffix: str):
        return self.client.get(
            f"/api/v1/saas-billing/tenants/onlineboost/{suffix}",
            headers={"Authorization": f"Bearer {self.token}"},
        )

    def test_endpoints_return_public_tenants_id_and_real_counts_despite_poisoned_registry(self):
        sub = self._get("subscription-status")
        self.assertEqual(sub.status_code, 200)
        self.assertEqual(sub.json()["canonical_tenant_id"], BLOCKER_ONLINEBOOST_TID)
        self.assertNotEqual(sub.json()["canonical_tenant_id"], self.random_tid)
        self.assertEqual(sub.json()["effective_plan_code"], "SHOP_ADS_PERFORMANCE")
        self.assertEqual(sub.json()["entitlement_source"], "PAID")

        quota = self._get("product-quota")
        self.assertEqual(quota.status_code, 200)
        body = quota.json()
        self.assertEqual(body["canonical_tenant_id"], BLOCKER_ONLINEBOOST_TID)
        self.assertEqual(body["persisted_active_product_count"], 7)
        self.assertEqual(body["effective_active_product_count"], 7)
        self.assertIsNone(body["product_limit"])
        self.assertTrue(body["can_create_product"])

    def test_outside_dev_test_unavailable_authoritative_source_fails_closed_503(self):
        from app.services.saas_billing_repository import SaaSBillingRepositoryError

        with (
            patch("app.routes.saas_billing_routes._synthetic_fallback_allowed", return_value=False),
            patch(
                "app.services.saas_billing_repository.SaaSBillingRepository.get_tenant_subscription_status",
                side_effect=SaaSBillingRepositoryError("BILLING_DATABASE_UNAVAILABLE"),
            ),
        ):
            sub = self._get("subscription-status")
            self.assertEqual(sub.status_code, 503)
            self.assertEqual(sub.json()["error"]["code"], "BILLING_TENANT_STATE_UNAVAILABLE")
            self.assertNotIn(self.random_tid, sub.text)

            quota = self._get("product-quota")
            self.assertEqual(quota.status_code, 503)
            self.assertNotIn(self.random_tid, quota.text)

    def test_outside_dev_test_product_lookup_failure_never_reports_zero(self):
        from app.services.saas_billing_repository import SaaSBillingRepositoryError

        with (
            patch("app.routes.saas_billing_routes._synthetic_fallback_allowed", return_value=False),
            patch(
                "app.services.saas_billing_repository.SaaSBillingRepository.list_tenant_products_for_quota",
                side_effect=SaaSBillingRepositoryError("BILLING_PRODUCT_QUOTA_LOOKUP_FAILED"),
            ),
        ):
            quota = self._get("product-quota")
            self.assertEqual(quota.status_code, 503)
            self.assertEqual(quota.json()["error"]["code"], "CORE_BILLING_UNAVAILABLE")
