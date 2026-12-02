import unittest

from app.schemas.saas_billing import BillingCadence, SaaSProduct, SaaSQuoteRequest
from app.services.saas_billing_catalog import (
    CANONICAL_SHOP_SKU_ALLOWLIST_V1,
    CATALOG_VERSION,
    SAAS_BILLING_LIVE_ENABLED,
    CatalogError,
    TaxPolicy,
    get_catalog,
    get_catalog_entry,
    quote_catalog_items,
)


class TestSaaSBillingCatalog(unittest.TestCase):
    def _quote(self, product, items, tax_policy=None, environ=None):
        request = SaaSQuoteRequest.from_mapping({
            "product": product,
            "items": items,
            "catalog_version": CATALOG_VERSION,
        })
        return quote_catalog_items(
            product=request.product,
            items=request.items,
            catalog_version=request.catalog_version,
            tax_policy=tax_policy,
            environ=environ,
        )

    def test_founder_approved_studio_catalog_and_default_checkout(self):
        cases = {
            "STUDIO-MONTHLY-29K": (25, 29000, BillingCadence.MONTHLY, 30, False),
            "STUDIO-ANNUAL-99K": (100, 99000, BillingCadence.ANNUAL, 365, True),
            "STUDIO-ANNUAL-299K": (500, 299000, BillingCadence.ANNUAL, 365, False),
        }
        for sku, expected in cases.items():
            with self.subTest(sku=sku):
                quote = self._quote("STUDIO", [{"sku": sku}])
                line = quote.lines[0]
                self.assertEqual(
                    (line.credit_units, line.unit_amount_idr, line.cadence,
                     line.entitlement_validity_days),
                    expected[:4],
                )
                self.assertEqual(
                    get_catalog_entry(SaaSProduct.STUDIO, sku).is_default_checkout,
                    expected[4],
                )
                self.assertEqual(quote.currency, "IDR")
                self.assertEqual(quote.tax_status, "TAX_POLICY_PENDING")
                self.assertIsNone(quote.total_idr)
                self.assertFalse(quote.payment_intent_allowed)

        campaign = get_catalog_entry(SaaSProduct.STUDIO, "STUDIO-ANNUAL-299K")
        self.assertEqual(campaign.campaign_key, "ONLINEBOOST_CAMPAIGN")

    def test_canonical_15_shop_sku_allowlist_and_pricing(self):
        self.assertEqual(len(CANONICAL_SHOP_SKU_ALLOWLIST_V1), 15)
        self.assertEqual({entry.sku for entry in get_catalog(SaaSProduct.SHOP)}, CANONICAL_SHOP_SKU_ALLOWLIST_V1)

        cases = {
            "SHOP-TIER-FREE-FOREVER": (0, BillingCadence.FREE),
            "SHOP-TIER-STARTER-M30": (99000, BillingCadence.MONTHLY),
            "SHOP-TIER-ADS-PERFORMANCE-M30": (299000, BillingCadence.MONTHLY),
            "SHOP-TIER-TEAM-SCALE-M30": (499000, BillingCadence.MONTHLY),
            "SHOP-TIER-STARTER-A12": (1188000, BillingCadence.ANNUAL),
            "SHOP-TIER-ADS-PERFORMANCE-A12": (3588000, BillingCadence.ANNUAL),
            "SHOP-TIER-TEAM-SCALE-A12": (5988000, BillingCadence.ANNUAL),
            "SHOP-ADDON-DYNAMIC-QRIS-M30": (39000, BillingCadence.MONTHLY),
            "SHOP-ADDON-BOOKING-PRO-M30": (79000, BillingCadence.MONTHLY),
            "SHOP-ADDON-WABA-BROADCAST-M30": (149000, BillingCadence.MONTHLY),
            "SHOP-ADDON-BOT-STATIC-M30": (49000, BillingCadence.MONTHLY),
            "SHOP-ADDON-BOT-HYBRID-M30": (99000, BillingCadence.MONTHLY),
            "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT": (149000, BillingCadence.LIFETIME),
            "SHOP-ADDON-DOMAIN-WL-365": (149000, BillingCadence.ANNUAL),
            "SHOP-ADDON-RESELLER-50-M30": (49000, BillingCadence.MONTHLY),
        }
        for sku, expected in cases.items():
            with self.subTest(sku=sku):
                entry = get_catalog_entry(SaaSProduct.SHOP, sku)
                self.assertEqual((entry.amount_idr, entry.cadence), expected)
                self.assertTrue(entry.sellable)

    def test_foreign_and_deprecated_shop_skus_are_rejected(self):
        foreign_skus = [
            "SHOP_STARTER_GROWTH_BUNDLE",
            "TEAM_SCALE",
            "SHOP_ADS_PERFORMANCE",
            "SHOP-DYNAMIC-QRIS",
            "SHOP-WABA-OFFICIAL",
            "SHOP-CRM-DATABASE",
            "SHOP-WA-NONWABA-ENGINE",
            "SHOP-UNKNOWN-SKU",
        ]
        for sku in foreign_skus:
            with self.subTest(sku=sku):
                with self.assertRaises(CatalogError) as raised:
                    get_catalog_entry(SaaSProduct.SHOP, sku)
                self.assertEqual(raised.exception.code, "BILLING_SKU_NOT_FOUND")

    def test_waba_broadcast_has_no_official_label_and_is_feature_gated(self):
        entry = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-WABA-BROADCAST-M30")
        self.assertNotIn("official", entry.display_name.lower())
        self.assertIn("META_FEES_PASS_THROUGH", entry.dependency_keys)
        self.assertIn("META_TEMPLATE_BROADCAST_MODULE", entry.dependency_keys)
        self.assertEqual(entry.amount_idr, 149000)

        with self.assertRaises(CatalogError) as blocked:
            self._quote(
                "SHOP",
                [{"sku": "SHOP-ADDON-WABA-BROADCAST-M30"}],
                environ={"META_TEMPLATE_BROADCAST_MODULE": "NOT_READY"},
            )
        self.assertEqual(blocked.exception.code, "BILLING_FEATURE_NOT_READY")

        allowed = self._quote(
            "SHOP",
            [{"sku": "SHOP-ADDON-WABA-BROADCAST-M30"}],
            tax_policy=TaxPolicy.default_exempt(),
            environ={"META_TEMPLATE_BROADCAST_MODULE": "FEATURE_READY"},
        )
        self.assertEqual(allowed.total_idr, 149000)

    def test_tier_inclusions_and_quotas(self):
        starter = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-STARTER-M30")
        ads = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-ADS-PERFORMANCE-M30")
        team = get_catalog_entry(SaaSProduct.SHOP, "SHOP-TIER-TEAM-SCALE-M30")
        bot_static = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-BOT-STATIC-M30")
        bot_hybrid = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-BOT-HYBRID-M30")
        domain = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-DOMAIN-WL-365")
        reseller = get_catalog_entry(SaaSProduct.SHOP, "SHOP-ADDON-RESELLER-50-M30")

        self.assertEqual(starter.included_addon_skus, ())
        self.assertEqual(ads.included_addon_skus, ("SHOP-ADDON-DYNAMIC-QRIS-M30",))
        self.assertEqual(ads.ai_session_quota, 300)
        self.assertEqual(
            set(team.included_addon_skus),
            {
                "SHOP-ADDON-DYNAMIC-QRIS-M30",
                "SHOP-ADDON-BOOKING-PRO-M30",
                "SHOP-ADDON-DOMAIN-WL-365",
                "SHOP-TEMPLATE-FRONTPAGE-PREMIUM-LT",
            },
        )
        self.assertEqual(team.ai_session_quota, 600)
        self.assertEqual(team.cs_seat_limit, 10)
        self.assertEqual(bot_static.ai_session_quota, 0)
        self.assertEqual(bot_hybrid.ai_session_quota, 100)
        self.assertEqual(domain.entitlement_validity_days, 365)
        self.assertEqual(reseller.max_per_account, 1)

    def test_shop_free_forever_is_zero_and_never_creates_payment_intent(self):
        quote = self._quote("SHOP", [{"sku": "SHOP-TIER-FREE-FOREVER"}], tax_policy=TaxPolicy.default_exempt())
        self.assertEqual(quote.subtotal_idr, 0)
        self.assertEqual(quote.total_idr, 0)
        self.assertEqual(quote.quote_status, "FREE_ENTITLEMENT")
        self.assertFalse(quote.payment_intent_allowed)

    def test_included_addon_cannot_be_double_billed_in_same_quote(self):
        request = SaaSQuoteRequest.from_mapping({
            "product": "SHOP",
            "items": [
                {"sku": "SHOP-TIER-ADS-PERFORMANCE-M30"},
                {"sku": "SHOP-ADDON-DYNAMIC-QRIS-M30"},
            ],
        })
        with self.assertRaises(CatalogError) as raised:
            quote_catalog_items(product=request.product, items=request.items)
        self.assertEqual(raised.exception.code, "BILLING_DUPLICATE_INCLUDED_ENTITLEMENT")

    def test_duplicate_entitlement_in_one_quote_is_rejected(self):
        request = SaaSQuoteRequest.from_mapping({
            "product": "STUDIO",
            "items": [
                {"sku": "STUDIO-MONTHLY-29K"},
                {"sku": "STUDIO-ANNUAL-99K"},
            ],
        })
        with self.assertRaises(CatalogError) as raised:
            quote_catalog_items(product=request.product, items=request.items)
        self.assertEqual(raised.exception.code, "BILLING_DUPLICATE_ENTITLEMENT")

    def test_approved_tax_policy_allows_quote_to_be_reviewed_for_payment(self):
        quote = self._quote(
            "STUDIO",
            [{"sku": "STUDIO-MONTHLY-29K"}],
            tax_policy=TaxPolicy(
                status="APPROVED",
                mode="EXCLUSIVE",
                rate_bps=1000,
                policy_id="TEST-TAX-POLICY",
            ),
        )
        self.assertEqual(quote.subtotal_idr, 29000)
        self.assertEqual(quote.tax_amount_idr, 2900)
        self.assertEqual(quote.total_idr, 31900)
        self.assertTrue(quote.payment_intent_allowed)

    def test_client_cannot_supply_financial_or_tenant_authority(self):
        invalid_payloads = [
            {"product": "STUDIO", "items": [{"sku": "STUDIO-MONTHLY-29K"}], "amount": 1},
            {"product": "STUDIO", "items": [{"sku": "STUDIO-MONTHLY-29K", "amount": 1}]},
            {"product": "STUDIO", "items": [{"sku": "STUDIO-MONTHLY-29K"}], "tenant_id": "tenant-from-browser"},
            {"product": "STUDIO", "items": [{"sku": "STUDIO-MONTHLY-29K"}], "provider": "XENDIT"},
            {"product": "SHOP", "items": [{"sku": "SHOP-TIER-STARTER-M30"}], "checkout_url": "https://evil.test"},
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError) as raised:
                    SaaSQuoteRequest.from_mapping(payload)
                self.assertEqual(str(raised.exception), "BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED")

    def test_quote_rejects_cross_product_sku(self):
        request = SaaSQuoteRequest.from_mapping({
            "product": "SHOP",
            "items": [{"sku": "STUDIO-MONTHLY-29K"}],
        })
        with self.assertRaises(CatalogError) as raised:
            quote_catalog_items(product=request.product, items=request.items)
        self.assertEqual(raised.exception.code, "BILLING_SKU_NOT_FOUND")

    def test_quote_rejects_unknown_catalog_version(self):
        request = SaaSQuoteRequest.from_mapping({
            "product": "STUDIO",
            "items": [{"sku": "STUDIO-MONTHLY-29K"}],
            "catalog_version": "obsolete",
        })
        with self.assertRaises(CatalogError) as raised:
            quote_catalog_items(
                product=request.product,
                items=request.items,
                catalog_version=request.catalog_version,
            )
        self.assertEqual(raised.exception.code, "BILLING_CATALOG_VERSION_UNAVAILABLE")

    def test_request_rejects_duplicate_skus_and_unknown_fields(self):
        with self.assertRaises(ValueError) as duplicate:
            SaaSQuoteRequest.from_mapping({
                "product": "STUDIO",
                "items": [
                    {"sku": "STUDIO-MONTHLY-29K"},
                    {"sku": "STUDIO-MONTHLY-29K"},
                ],
            })
        self.assertEqual(str(duplicate.exception), "BILLING_DUPLICATE_SKU")

        with self.assertRaises(ValueError) as unknown:
            SaaSQuoteRequest.from_mapping({
                "product": "STUDIO",
                "items": [{"sku": "STUDIO-MONTHLY-29K"}],
                "client_debug": True,
            })
        self.assertEqual(str(unknown.exception), "BILLING_CLIENT_AUTHORITY_FIELD_PROHIBITED")

    def test_live_billing_is_disabled_in_this_contract_revision(self):
        self.assertFalse(SAAS_BILLING_LIVE_ENABLED)


if __name__ == "__main__":
    unittest.main()
