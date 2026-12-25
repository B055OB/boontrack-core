"""tests/test_waba_hybrid_dual_routers.py
----------------------------------------
11 CTO Acceptance & Regression Tests for Hybrid 2 WABA Draft PR:
- WABA Utama BoonTrack: 6285181830080 (phone_number_id: 1365010890024026)
- WABA Resmi OnlineBoost: 6288226098088 (phone_number_id: 1419090974617162)

Covers all 11 mandatory checklist items including OTP outbound regression,
cross-WABA credential isolation, 0-token keyword/auto_replies routing,
bounded AI concierge, Rp 299.000 SSOT + Flow ID 2300801600652020 E2E chain,
single-use Telegram fulfillment, fail-closed payment guards, and zero legacy
academy_bot / ctwa_state_engine invocation on the onlineboost active path.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.rev1.exceptions import FailClosedSecurityError
from app.core.rev1.gateway import SupportTicketState
from app.schemas.rev1_contracts import RoleEnum, TrustedSessionContext
from app.services import ctwa_fulfillment_service
from app.services.onlineboost_hybrid_router import (
    ONLINEBOOST_BATCH1_PRICE_IDR,
    ONLINEBOOST_BATCH1_SKU,
    ONLINEBOOST_BATCH1_SLUG,
    ONLINEBOOST_FLOW_ID,
    ONLINEBOOST_LANDING_PAGE_URL,
    ONLINEBOOST_PHONE_NUMBER_ID,
    OnlineBoostHybridRouter,
    onlineboost_hybrid_router,
)
from app.services.platform_assistant_engine import (
    BOONTRACK_SHOP_URL,
    ONLINEBOOST_BUNDLING_URL,
    PLATFORM_TENANT_ID,
    PLATFORM_TRANSACTION_GUARD_RESPONSE,
    platform_assistant_engine,
)
from app.services.whatsapp import cloud_api
from app.services.whatsapp import credentials as wa_credentials
from app.whatsapp.platform_webhook_router import (
    HANDOVER_RESPONSE,
    OPT_OUT_RESPONSE,
    PlatformWebhookRouter,
)
from app.whatsapp.traffic_splitter import TenantWebhookRouter, WebhookExecutionTrace

REPO_ROOT = Path(__file__).resolve().parents[1]
PLATFORM_PHONE_ID = "1365010890024026"
DUMMY_OB_UUID = "11111111-2222-3333-4444-555555555555"
DUMMY_OB_PROFILE_ID = "prof_ob_test_001"
DUMMY_OB_ACCOUNT_ID = "acct_ob_test_001"


def _make_platform_context() -> TrustedSessionContext:
    from uuid import uuid4

    return TrustedSessionContext(
        context_id=uuid4(),
        tenant_id=PLATFORM_TENANT_ID,
        role=RoleEnum.ANONYMOUS,
        authenticated=True,
        metadata={"ownership_domain": "PLATFORM"},
    )


def _make_valid_allowlist_env() -> dict[str, str]:
    allowlist_payload = {
        "schema_version": 1,
        "environment": "production",
        "entries": [
            {
                "provider": "XENDIT",
                "purpose": "ONLINEBOOST_FRONT_PAGE_BATCH1",
                "channel": "DYNAMIC_QRIS",
                "canonical_tenant_id": DUMMY_OB_UUID,
                "credential_profile_id": DUMMY_OB_PROFILE_ID,
                "expected_provider_account_id": DUMMY_OB_ACCOUNT_ID,
                "merchant_display_name": "BoonTrack",
            }
        ],
    }
    return {
        "BOONTRACK_DEPLOYMENT_ENV": "production",
        "BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON": json.dumps(allowlist_payload),
        "ENABLE_ACADEMY_DIRECT_CHECKOUT": "true",
        "ONLINEBOOST_PAYMENT_STRICT_HOLD": "false",
        "PILOT_INTERNAL_WHITELIST": "6281200002222,6281200002223",
    }


def _make_valid_credential_profile():
    from types import SimpleNamespace

    return SimpleNamespace(
        credential_profile_id=DUMMY_OB_PROFILE_ID,
        provider="XENDIT",
        environment="production",
        profile_status="ACTIVE",
        canonical_tenant_id=DUMMY_OB_UUID,
        expected_provider_account_id=DUMMY_OB_ACCOUNT_ID,
    )


@pytest.fixture(autouse=True)
def reset_all_router_states():
    PlatformWebhookRouter.reset_state()
    onlineboost_hybrid_router.reset_all_state()
    ctwa_fulfillment_service._ISSUED_TELEGRAM_LINKS_CACHE.clear()
    wa_credentials._WA_CREDENTIALS_CACHE.clear()
    from app.services.phone_suppression_service import (
        reset_suppression_test_state,
        set_allow_in_memory_fallback,
    )

    reset_suppression_test_state()
    set_allow_in_memory_fallback(True)
    with patch("app.core.database.get_db_connection", side_effect=RuntimeError("offline unit test")), patch(
        "app.services.tenant_context_resolver.get_supabase", return_value=None
    ), patch(
        "app.services.whatsapp_service.get_supabase", return_value=None
    ), patch(
        "app.services.whatsapp.cloud_api.log_to_supabase_messages", new_callable=AsyncMock
    ):
        yield
    PlatformWebhookRouter.reset_state()
    onlineboost_hybrid_router.reset_all_state()
    ctwa_fulfillment_service._ISSUED_TELEGRAM_LINKS_CACHE.clear()
    wa_credentials._WA_CREDENTIALS_CACHE.clear()
    reset_suppression_test_state()


# =============================================================================
# 1. Platform 6285181830080 — 0-Token Keyword Router
# =============================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "YT",
        "lihat video di youtube",
        "tertarik coba shop",
        "STUDIO",
        "DEMO",
        "PRICING",
    ],
)
async def test_01_platform_keyword_router_zero_llm_tokens(text):
    ctx = _make_platform_context()
    with patch(
        "app.services.ai_gateway.gateway.ai_gateway.generate_for_agent",
        new_callable=AsyncMock,
    ) as mock_llm:
        reply = await platform_assistant_engine.generate_response(
            user_text=text, context=ctx, is_first_message=True
        )
        assert BOONTRACK_SHOP_URL in reply
        assert ONLINEBOOST_BUNDLING_URL in reply
        assert "bundling" in reply.lower()
        mock_llm.assert_not_called()


# =============================================================================
# 2. Platform 6285181830080 — Bounded AI Concierge & Sensitive Non-LLM Guard
# =============================================================================

@pytest.mark.asyncio
async def test_02_platform_bounded_ai_and_non_llm_transaction_guard():
    ctx = _make_platform_context()
    verbose_ai_output = (
        "BoonTrack membantu UMKM mengelola toko digital dan WhatsApp otomatis. "
        "Semua pesanan terintegrasi rapi dalam satu dashboard. "
        "Anda dapat mulai gratis melalui boontrack.shop hari ini. "
        "Kalimat keempat ini harus dipangkas. "
        "Kalimat kelima ini juga harus dipangkas."
    )
    with patch(
        "app.services.ai_gateway.gateway.ai_gateway.generate_for_agent",
        new_callable=AsyncMock,
        return_value=verbose_ai_output,
    ) as mock_llm:
        reply = await platform_assistant_engine.generate_response(
            user_text="Apakah BoonTrack cocok untuk bisnis UMKM saya?",
            context=ctx,
            is_first_message=False,
        )
        mock_llm.assert_called_once()
        assert "Kalimat keempat" not in reply
        assert len(reply) <= 480

    # Payment / settlement / activation / credential inquiries NEVER invoke LLM
    for sensitive in [
        "cek status pembayaran saya",
        "tolong konfirmasi settlement order 123",
        "bagaimana aktivasi akun saya",
        "tolong kirim api key dan token",
    ]:
        with patch(
            "app.services.ai_gateway.gateway.ai_gateway.generate_for_agent",
            new_callable=AsyncMock,
        ) as mock_llm:
            reply = await platform_assistant_engine.generate_response(
                user_text=sensitive, context=ctx, is_first_message=False
            )
            assert reply == PLATFORM_TRANSACTION_GUARD_RESPONSE
            mock_llm.assert_not_called()


# =============================================================================
# 3. Platform Existing 5-Lane Invariants & Zero academy_bot for OnlineBoost
# =============================================================================

@pytest.mark.asyncio
async def test_03_platform_five_lane_invariants_and_onlineboost_isolation():
    sender = "6285181839901"
    with patch.object(
        platform_assistant_engine, "generate_response", new_callable=AsyncMock
    ) as mock_engine, patch(
        "app.whatsapp.platform_webhook_router.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.services.phone_suppression_service.record_durable_suppression",
        return_value=(True, "memory"),
    ), patch(
        "app.services.phone_suppression_service.is_phone_suppressed",
        return_value=False,
    ):
        # Opt-out STOP
        res_stop = await PlatformWebhookRouter.handle(
            sender_phone=sender,
            incoming_text="STOP",
            phone_number_id=PLATFORM_PHONE_ID,
        )
        assert res_stop["lane"] == "COMPLIANCE_GUARD"
        assert res_stop["reply"] == OPT_OUT_RESPONSE
        mock_engine.assert_not_called()

        # Human handover
        sender2 = "6285181839902"
        res_help = await PlatformWebhookRouter.handle(
            sender_phone=sender2,
            incoming_text="BANTUAN",
            phone_number_id=PLATFORM_PHONE_ID,
        )
        assert res_help["lane"] == "HUMAN_HANDOVER"
        assert res_help["state"] == SupportTicketState.IN_PROGRESS.value
        assert res_help["ai_muted"] is True
        assert res_help["reply"] == HANDOVER_RESPONSE

        # Deterministic activation
        sender3 = "6285181839903"
        res_act = await PlatformWebhookRouter.handle(
            sender_phone=sender3,
            incoming_text="AKTIVASI 123456",
            phone_number_id=PLATFORM_PHONE_ID,
        )
        assert res_act["lane"] == "DETERMINISTIC_ACTIVATION"
        assert res_act["error"] == "INVALID_ACTIVATION_TOKEN"

        # Rate limit fail-closed on Redis outage
        sender4 = "6285181839904"
        PlatformWebhookRouter.set_redis_health(False)
        res_503 = await PlatformWebhookRouter.handle(
            sender_phone=sender4,
            incoming_text="Halo",
            phone_number_id=PLATFORM_PHONE_ID,
        )
        assert res_503["error"] == "SECURITY_FAIL_CLOSED_REDIS_ERROR"
        PlatformWebhookRouter.set_redis_health(True)

    # PlatformWebhookRouter Jalur 2.4 must never invoke academy_bot for OnlineBoost
    with patch(
        "app.services.academy_service.academy_bot.process_inbound",
        new_callable=AsyncMock,
    ) as mock_acad, patch(
        "app.services.academy_service.is_academy_trigger_message",
        return_value=True,
    ), patch(
        "app.services.academy_service.is_academy_direct_checkout_enabled",
        return_value=True,
    ), patch(
        "app.whatsapp.platform_webhook_router.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch.object(
        platform_assistant_engine, "generate_response", new_callable=AsyncMock, return_value="OK"
    ):
        await PlatformWebhookRouter.handle(
            sender_phone="6285181839905",
            incoming_text="Halo",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
        )
        mock_acad.assert_not_called()


# =============================================================================
# 4. OTP Outbound Regression Test + Zero-Diff Freeze Proof
# =============================================================================

@pytest.mark.asyncio
async def test_04_otp_outbound_regression_and_zero_diff_freeze():
    with patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.OTP1"}]},
    ) as mock_send:
        res = await cloud_api.send_otp_whatsapp(
            to_phone="+62 812-3456-7890",
            otp_code="482913",
            tenant_id="shop",
            phone_number_id=PLATFORM_PHONE_ID,
            access_token="dummy_platform_tok",
        )
        assert res == {"messages": [{"id": "wamid.OTP1"}]}
        mock_send.assert_awaited_once()
        args, kwargs = mock_send.call_args
        assert args[0] == "6281234567890"
        assert "482913" in args[1]
        assert "5 menit" in args[1]
        assert kwargs["tenant_id"] == "shop"
        assert kwargs["phone_number_id"] == PLATFORM_PHONE_ID
        assert kwargs["access_token"] == "dummy_platform_tok"

    # Explicit 0-diff guarantee for OTP outbound & credential binding files
    diff = subprocess.check_output(
        [
            "git",
            "diff",
            "origin/main",
            "--",
            "app/services/whatsapp/cloud_api.py",
            "app/services/whatsapp/credentials.py",
        ],
        cwd=str(REPO_ROOT),
        text=True,
    )
    assert diff.strip() == "", f"OTP freeze violated! Unexpected diff:\n{diff}"


# =============================================================================
# 5. Cross-WABA Credential Isolation (6285181830080 vs 6288226098088)
# =============================================================================

def test_05_cross_waba_credential_isolation():
    env = {
        "META_WABA_PHONE_NUMBER_ID": PLATFORM_PHONE_ID,
        "WHATSAPP_ACCESS_TOKEN": "dummy_platform_env_token",
    }
    with patch.dict(os.environ, env, clear=False), patch.object(
        wa_credentials, "_fetch_wa_credentials_from_db", return_value=None
    ):
        # Platform resolves env binding
        p_tok, p_pid, _ = wa_credentials.get_wa_credentials(tenant_id="shop")
        assert p_tok == "dummy_platform_env_token"
        assert p_pid == PLATFORM_PHONE_ID

        # OnlineBoost forbids caller-supplied token override
        with pytest.raises(wa_credentials.CredentialResolutionError):
            wa_credentials.get_wa_credentials(
                tenant_id="onlineboost",
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
                access_token="dummy_platform_env_token",
            )

        # OnlineBoost forbids env fallback when DB row is absent
        with pytest.raises(wa_credentials.CredentialResolutionError):
            wa_credentials.get_wa_credentials(
                tenant_id="onlineboost",
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            )

    # With DB row strictly scoped to onlineboost, credentials stay isolated
    def _scoped_db(tenant_slug: str, phone_id: str | None):
        if tenant_slug == "onlineboost" and phone_id == ONLINEBOOST_PHONE_NUMBER_ID:
            return ("dummy_ob_db_token", ONLINEBOOST_PHONE_NUMBER_ID)
        return None

    with patch.dict(os.environ, env, clear=False), patch.object(
        wa_credentials, "_fetch_wa_credentials_from_db", side_effect=_scoped_db
    ):
        ob_tok, ob_pid, _ = wa_credentials.get_wa_credentials(
            tenant_id="onlineboost",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
        )
        assert ob_tok == "dummy_ob_db_token"
        assert ob_pid == ONLINEBOOST_PHONE_NUMBER_ID
        assert ob_tok != p_tok
        assert ob_pid != p_pid


# =============================================================================
# 6. OnlineBoost MAU -> WhatsApp Flow ID 2300801600652020 (0 LLM, Idempotent)
# =============================================================================

@pytest.mark.asyncio
async def test_06_onlineboost_mau_dispatches_flow_2300801600652020_idempotently():
    phone = "6281200001111"
    raw_msg = {"id": "wamid.MAU001", "type": "text", "text": {"body": "MAU"}}
    metadata = {
        "auto_replies": [
            {
                "id": "mau_rule",
                "trigger": "mau",
                "match_type": "exact",
                "reply_text": "Siap Kak! Isi form pendaftaran Batch 1 Rp 299.000 di bawah ini.",
            }
        ]
    }
    with patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_flow",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.FLOW1"}]},
    ) as mock_flow, patch(
        "app.services.ai_gateway.gateway.ai_gateway.generate_for_agent",
        new_callable=AsyncMock,
    ) as mock_llm:
        res1 = await onlineboost_hybrid_router.process_inbound(
            phone=phone,
            incoming_text="MAU",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            tenant_metadata=metadata,
        )
        assert res1["action"] == "SEND_REGISTRATION_FLOW"
        assert res1["flow_id"] == ONLINEBOOST_FLOW_ID == "2300801600652020"
        assert res1["sku_id"] == ONLINEBOOST_BATCH1_SKU == "OB-BATCH1-299K"
        assert res1["price_idr"] == ONLINEBOOST_BATCH1_PRICE_IDR == 299000
        assert res1["llm_used"] is False
        assert "Rp 299.000" in res1["reply"]
        mock_flow.assert_awaited_once()
        kw = mock_flow.call_args.kwargs
        assert kw["flow_id"] == "2300801600652020"
        assert kw["tenant_id"] == "onlineboost"
        assert kw["phone_number_id"] == ONLINEBOOST_PHONE_NUMBER_ID
        mock_llm.assert_not_called()

        # Duplicate replay of same wamid does not send a second Flow message
        res2 = await onlineboost_hybrid_router.process_inbound(
            phone=phone,
            incoming_text="MAU",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            tenant_metadata=metadata,
        )
        assert res2["flow_dispatched"] is False
        assert mock_flow.await_count == 1


# =============================================================================
# 7. OnlineBoost nfm_reply -> Order Rp 299.000 + Dynamic QRIS + Alt Link
# =============================================================================

@pytest.mark.asyncio
async def test_07_onlineboost_nfm_reply_creates_299k_order_and_qris():
    fake_qr = "00020101021254062985005802ID5909BoonTrack6304ABCD"
    raw_msg = {
        "id": "wamid.NFM001",
        "type": "interactive",
        "interactive": {
            "type": "nfm_reply",
            "nfm_reply": {
                "response_json": json.dumps(
                    {
                        "name": "Budi Santoso",
                        "email": "budi@example.com",
                        # Client spoofing attempts must be ignored
                        "tenant_id": "other-tenant",
                        "amount": 1000,
                        "sku_id": "FREE-SPOOF",
                    }
                )
            },
        },
    }

    with patch.dict(os.environ, _make_valid_allowlist_env(), clear=False), patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
        return_value={
            "qr_id": "qr_ob_299k_001",
            "qr_string": fake_qr,
            "invoice_url": "https://checkout.xendit.co/web/ob_299k_001",
        },
    ) as mock_xendit, patch(
        "app.services.onlineboost_hybrid_router.generate_qris_png_bytes",
        return_value=b"\x89PNGFAKE",
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.IMG1"}]},
    ) as mock_img, patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ) as mock_capi, patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=RuntimeError("no db in unit test"),
    ):
        res = await onlineboost_hybrid_router.process_inbound(
            phone="6281200002222",
            incoming_text="",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=_make_valid_credential_profile(),
        )
        assert res["success"] is True
        assert res["action"] == "GATEKEEPER_QRIS_ISSUED"
        assert res["sku_id"] == "OB-BATCH1-299K"
        assert res["base_amount"] == 299000
        assert 298001 <= res["total_amount"] <= 298900
        assert "checkout.xendit.co/web/ob_299k_001" in res["reply"]
        mock_xendit.assert_awaited_once()
        x_kw = mock_xendit.call_args.kwargs
        assert x_kw["tenant_id"] == "onlineboost"
        assert x_kw["amount"] == res["total_amount"]
        assert x_kw["metadata"]["sku_id"] == "OB-BATCH1-299K"
        mock_img.assert_awaited_once()
        mock_capi.assert_awaited_once()

        # Invalid EMVCo QR string fails closed (no static QRIS fallback)
        onlineboost_hybrid_router.reset_all_state()
        mock_xendit.return_value = {"qr_string": "INVALID_QR"}
        res_fail = await onlineboost_hybrid_router.process_inbound(
            phone="6281200002223",
            incoming_text="",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=_make_valid_credential_profile(),
        )
        assert res_fail["success"] is False
        assert res_fail["action"] == "GATEKEEPER_FAILED"
        assert res_fail["order_id"] is None


# =============================================================================
# 8. OnlineBoost Xendit PAID -> Single-Use Telegram Invite Link (1x, 24h)
# =============================================================================

@pytest.mark.asyncio
async def test_08_onlineboost_paid_fulfills_single_use_telegram_invite_idempotently():
    order_id = "ORD-OB-299K-FULFILL"
    invite_url = "https://t.me/+onlineboost_299k_single_use"
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "ok": True,
        "result": {"invite_link": invite_url, "member_limit": 1},
    }

    with patch.dict(
        os.environ,
        {
            "TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token",
            "TELEGRAM_ONLINEBOOST_CHAT_ID": "-1004371114362",
        },
        clear=False,
    ), patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp) as mock_tg, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
        new_callable=AsyncMock,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=None,
    ), patch(
        "app.services.whatsapp.cloud_api.log_to_supabase_messages",
        new_callable=AsyncMock,
    ):
        res1 = await onlineboost_hybrid_router.fulfill_paid_order(
            order_id=order_id,
            buyer_name="Budi",
            buyer_phone="6281200003333",
            amount=298765,
        )
        assert res1["status"] == "SUCCESS"
        assert res1["single_use_invite_link"] == invite_url
        assert "OnlineBoost Founding Batch 1" in res1["confirmation_message"]
        tg_payload = mock_tg.call_args.kwargs["json"]
        assert tg_payload["member_limit"] == 1
        assert tg_payload["expire_date"] >= int(time.time()) + 86300

        # Replay does not mint a second Telegram invite link
        res2 = await onlineboost_hybrid_router.fulfill_paid_order(
            order_id=order_id,
            buyer_name="Budi",
            buyer_phone="6281200003333",
            amount=298765,
        )
        assert res2["idempotency_hit"] is True
        assert res2["single_use_invite_link"] == invite_url
        assert mock_tg.await_count == 1


# =============================================================================
# 9. OnlineBoost Metadata-Driven Config + Zero Legacy academy_bot / ctwa Calls
# =============================================================================

@pytest.mark.asyncio
async def test_09_onlineboost_metadata_auto_replies_and_zero_legacy_calls():
    metadata = {
        "greeting_message": "Halo dari metadata OnlineBoost Rp 299.000!",
        "sales_policy": "Harga resmi Rp 299.000 sekali bayar tanpa biaya tersembunyi.",
        "ai_knowledge": {
            "ai_name": "BoostBot",
            "tone": "santai profesional",
            "system_prompt": "Fokus jelaskan OnlineBoost Founding Batch 1.",
        },
        "faqs": [{"question": "Ada rekaman?", "answer": "Ya, rekaman tersedia."}],
        "auto_replies": [
            {"trigger": "halo", "match_type": "exact", "reply_text": "Halo custom metadata!"},
            {"trigger": "info", "match_type": "exact", "reply_text": "Info custom Rp 299.000!"},
            {"trigger": "harga", "match_type": "exact", "reply_text": "Harga resmi Rp 299.000!"},
            {"trigger": "waitlist meta ads", "match_type": "contains", "reply_text": "WL Meta OK"},
            {"trigger": "waitlist tiktok ads", "match_type": "contains", "reply_text": "WL TikTok OK"},
            {"trigger": "waitlist google ads", "match_type": "contains", "reply_text": "WL Google OK"},
            {"trigger": "waitlist konten", "match_type": "contains", "reply_text": "WL Konten OK"},
        ],
    }

    with patch(
        "app.services.academy_service.academy_bot.process_inbound",
        new_callable=AsyncMock,
    ) as mock_acad, patch(
        "app.services.ctwa_state_engine.ctwa_state_engine.process_turn",
        new_callable=AsyncMock,
    ) as mock_ctwa, patch(
        "app.services.ai_gateway.gateway.ai_gateway.generate_for_agent",
        new_callable=AsyncMock,
        return_value="Ya, seluruh sesi dilengkapi rekaman resmi untuk peserta Batch 1.",
    ) as mock_llm, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.services.phone_suppression_service.is_phone_suppressed",
        return_value=False,
    ):
        from types import SimpleNamespace

        tenant_ctx = SimpleNamespace(
            tenant_id=DUMMY_OB_UUID,
            slug="onlineboost",
            tenant_slug="onlineboost",
            name="OnlineBoost",
            tenant_name="OnlineBoost",
            metadata=metadata,
        )
        for msg, expected in [
            ("halo", "Halo custom metadata!"),
            ("info", "Info custom Rp 299.000!"),
            ("harga", "Harga resmi Rp 299.000!"),
            ("waitlist meta ads", "WL Meta OK"),
            ("waitlist tiktok ads", "WL TikTok OK"),
            ("waitlist google ads", "WL Google OK"),
            ("waitlist konten", "WL Konten OK"),
        ]:
            trace = WebhookExecutionTrace(f"m_{msg}", ONLINEBOOST_PHONE_NUMBER_ID, "6281200004444", msg)
            res = await TenantWebhookRouter.handle(
                tenant_context=tenant_ctx,
                sender_phone="6281200004444",
                incoming_text=msg,
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
                contact_name="Budi",
                raw_msg={"id": f"wamid.{msg}"},
                trace=trace,
            )
            assert res["reply"] == expected

        mock_llm.assert_not_called()
        mock_acad.assert_not_called()
        mock_ctwa.assert_not_called()

        # General question hits bounded AI with metadata context
        res_ai = await onlineboost_hybrid_router.process_inbound(
            phone="6281200004444",
            incoming_text="Apakah ada rekaman materinya?",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            tenant_metadata=metadata,
            send_whatsapp_outbound=False,
        )
        assert res_ai["action"] == "BOUNDED_AI_CONCIERGE"
        assert "rekaman" in res_ai["reply"].lower()
        sys_prompt = mock_llm.call_args.kwargs["system_prompt"]
        assert "BoostBot" in sys_prompt
        assert "Ada rekaman?" in sys_prompt
        assert "Rp 299.000" in sys_prompt


# =============================================================================
# 10. OnlineBoost Payment Guards Fail-Closed
# =============================================================================

@pytest.mark.asyncio
async def test_10_onlineboost_payment_guards_fail_closed():
    nfm_msg = {
        "id": "wamid.NFM_GUARD",
        "type": "interactive",
        "interactive": {
            "type": "nfm_reply",
            "nfm_reply": {
                "response_json": json.dumps({"name": "Siti", "email": "siti@example.com"})
            },
        },
    }

    with patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_xendit, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.services.academy_service.persist_hold_registration_intent",
        return_value=(True, "memory", False),
    ), patch(
        "app.services.phone_suppression_service.is_phone_suppressed",
        return_value=False,
    ):
        # Guard 1: ENABLE_ACADEMY_DIRECT_CHECKOUT != true
        with patch.dict(
            os.environ,
            {"ENABLE_ACADEMY_DIRECT_CHECKOUT": "false", "ONLINEBOOST_PAYMENT_STRICT_HOLD": "false"},
            clear=False,
        ):
            r1 = await onlineboost_hybrid_router.process_inbound(
                phone="6281200005551",
                incoming_text="",
                raw_msg=nfm_msg,
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            )
            assert r1["error_code"] == "ACADEMY_CHECKOUT_DISABLED_PHASE1"
            assert r1["order_id"] is None
            mock_xendit.assert_not_called()

        # Guard 2a: ONLINEBOOST_PAYMENT_STRICT_HOLD != false (even if caller is whitelisted)
        with patch.dict(
            os.environ,
            {
                "ENABLE_ACADEMY_DIRECT_CHECKOUT": "true",
                "ONLINEBOOST_PAYMENT_STRICT_HOLD": "true",
                "PILOT_INTERNAL_WHITELIST": "6281200005552",
            },
            clear=False,
        ):
            r2 = await onlineboost_hybrid_router.process_inbound(
                phone="6281200005552",
                incoming_text="",
                raw_msg=nfm_msg,
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            )
            assert r2["action"] == "GATEKEEPER_STRICT_HOLD"
            assert r2["order_id"] is None
            mock_xendit.assert_not_called()

        # Guard 2b: ONLINEBOOST_PAYMENT_STRICT_HOLD=false + valid allowlist, caller NOT in pilot whitelist
        allowlist_env = _make_valid_allowlist_env()
        allowlist_env["PILOT_INTERNAL_WHITELIST"] = "6289999999999"
        with patch.dict(os.environ, allowlist_env, clear=False):
            r2b = await onlineboost_hybrid_router.process_inbound(
                phone="6281200005554",
                incoming_text="",
                raw_msg=nfm_msg,
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
                checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
                resolved_canonical_tenant_id=DUMMY_OB_UUID,
                credential_profile=_make_valid_credential_profile(),
            )
            assert r2b["action"] == "GATEKEEPER_STRICT_HOLD"
            assert r2b["order_id"] is None
            mock_xendit.assert_not_called()

        # Guard 3: First-party Xendit allowlist missing / denied (even when pilot whitelist passes)
        with patch.dict(
            os.environ,
            {
                "ENABLE_ACADEMY_DIRECT_CHECKOUT": "true",
                "ONLINEBOOST_PAYMENT_STRICT_HOLD": "false",
                "PILOT_INTERNAL_WHITELIST": "6281200005553",
                "BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON": "",
                "BOONTRACK_DEPLOYMENT_ENV": "production",
            },
            clear=False,
        ):
            r3 = await onlineboost_hybrid_router.process_inbound(
                phone="6281200005553",
                incoming_text="",
                raw_msg=nfm_msg,
                phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            )
            assert r3["error_code"] == "XENDIT_FIRST_PARTY_NOT_AUTHORIZED"
            assert r3["order_id"] is None
            mock_xendit.assert_not_called()


# =============================================================================
# 11. Zero Active 249000 / OB-BATCH1-249K / Legacy Flow ID + academy_service Intact
# =============================================================================

def test_11_zero_legacy_249k_on_active_onlineboost_path_and_academy_service_preserved():
    router_src = (REPO_ROOT / "app/services/onlineboost_hybrid_router.py").read_text(encoding="utf-8")
    for forbidden in ("249000", "249.000", "OB-BATCH1-249K", "1663739061907747", "academy_bot", "ctwa_state_engine"):
        assert forbidden not in router_src, f"Forbidden legacy token '{forbidden}' found in onlineboost_hybrid_router.py"

    xendit_src = (REPO_ROOT / "app/routes/xendit.py").read_text(encoding="utf-8")
    assert "299000" in xendit_src
    assert ONLINEBOOST_LANDING_PAGE_URL in xendit_src
    assert "amount == 249000" not in xendit_src

    fulfill_src = (REPO_ROOT / "app/services/ctwa_fulfillment_service.py").read_text(encoding="utf-8")
    assert "249000" not in fulfill_src
    assert "249.000" not in fulfill_src
    assert ONLINEBOOST_BATCH1_SLUG in fulfill_src

    ucs_src = (REPO_ROOT / "app/services/unified_conversation_service.py").read_text(encoding="utf-8")
    assert "onlineboost_hybrid_router" in ucs_src
    assert "ctwa_state_engine" not in ucs_src
    assert "249000" not in ucs_src

    # academy_service.py remains intact for other tenants & legacy tests
    assert (REPO_ROOT / "app/services/academy_service.py").exists()
