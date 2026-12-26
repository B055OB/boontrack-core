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
    base_ref = os.getenv("PR_BASE_SHA") or "origin/main"
    diff = subprocess.check_output(
        [
            "git",
            "diff",
            base_ref,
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

    fake_conn = MagicMock()
    fake_cursor = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cursor

    prod_env = _make_valid_allowlist_env()
    prod_env["APP_ENV"] = "production"
    prod_env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    mock_adapter = MagicMock()
    mock_adapter.create_dynamic_qris = AsyncMock(
        return_value={
            "qr_id": "qr_ob_299k_001",
            "qr_string": fake_qr,
            "invoice_url": "https://checkout.xendit.co/web/ob_299k_001",
        }
    )

    with patch.dict(os.environ, prod_env, clear=False), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
        return_value=mock_adapter,
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy_xendit, patch(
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
        return_value=fake_conn,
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
        assert res["total_amount"] == 299000
        assert res["downward_code"] == 0
        assert res["unique_code"] == 0
        assert "Rp 299.000" in res["reply"]
        assert "kode unik" not in res["reply"].lower()
        assert "diskon kode" not in res["reply"].lower()
        assert "potongan" not in res["reply"].lower()
        assert "checkout.xendit.co/web/ob_299k_001" in res["reply"]
        mock_adapter_cls.assert_called_once()
        mock_legacy_xendit.assert_not_called()
        mock_adapter.create_dynamic_qris.assert_awaited_once()
        x_kw = mock_adapter.create_dynamic_qris.call_args.kwargs
        assert x_kw["tenant_id"] == "onlineboost"
        assert x_kw["amount"] == 299000
        assert x_kw["metadata"]["sku_id"] == "OB-BATCH1-299K"
        # Verify exact Rp 299.000 and unique_code=0 in persisted DB INSERT and UPDATE metadata
        insert_call = next(c for c in fake_cursor.execute.call_args_list if "INSERT INTO orders" in str(c.args[0]))
        assert insert_call.args[1][4] == 299000
        insert_meta = json.loads(insert_call.args[1][8])
        assert insert_meta["base_amount"] == 299000
        assert insert_meta["unique_code"] == 0
        assert insert_meta["unique_code_system"] == "NONE"
        upd_ok_call = next(c for c in fake_cursor.execute.call_args_list if "UPDATE orders" in str(c.args[0]))
        upd_ok_meta = json.loads(upd_ok_call.args[1][1])
        assert upd_ok_meta["unique_code"] == 0
        assert upd_ok_meta["unique_code_system"] == "NONE"
        router_src = (REPO_ROOT / "app/services/onlineboost_hybrid_router.py").read_text(encoding="utf-8")
        assert "generate_unique_code" not in router_src
        assert "DOWNWARD" not in router_src
        # Order-first 2-phase commit: 1) initial PENDING insert, 2) attach QRIS metadata
        assert fake_conn.commit.call_count == 2
        mock_img.assert_awaited_once()
        assert "Rp 299.000" in mock_img.call_args.kwargs["caption"]
        assert "kode unik" not in mock_img.call_args.kwargs["caption"].lower()
        mock_capi.assert_awaited_once()

        # Invalid EMVCo QR string fails closed & marks persisted PENDING order FAILED (no static QRIS fallback)
        onlineboost_hybrid_router.reset_all_state()
        mock_adapter.create_dynamic_qris.return_value = {"qr_string": "INVALID_QR"}
        fake_cursor.execute.reset_mock()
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
        assert res_fail["total_amount"] == 299000
        executed_sqls = [str(c.args[0]) for c in fake_cursor.execute.call_args_list]
        assert any("INSERT INTO orders" in s for s in executed_sqls)
        assert any("UPDATE orders" in s for s in executed_sqls)
        upd_call = next(c for c in fake_cursor.execute.call_args_list if "UPDATE orders" in str(c.args[0]))
        assert upd_call.args[1][0] == "FAILED"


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
    stored_order = {
        "id": order_id,
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "product_title": "OnlineBoost Founding Batch 1",
        "gross_amount": 298765,
        "customer_name": "Budi",
        "customer_phone": "6281200003333",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }
    fake_sb = MagicMock()
    fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[stored_order]
    )

    fake_pg_conn = MagicMock()
    fake_pg_cur = MagicMock()
    last_sql = {"s": "", "params": None}

    def _exec_08(sql, params=None):
        last_sql["s"] = " ".join(str(sql).split())
        last_sql["params"] = params

    def _fetch_08():
        if "INSERT INTO public.payment_outbox_events" in last_sql["s"]:
            p = last_sql["params"]
            owner = p[6] if p and len(p) >= 12 else None
            return ("ob-08", f"ONLINEBOOST_FULFILL:{order_id}", "DELIVERING", owner)
        return None

    fake_pg_cur.execute.side_effect = _exec_08
    fake_pg_cur.fetchone.side_effect = _fetch_08
    fake_pg_cur.rowcount = 1
    fake_pg_conn.cursor.return_value.__enter__.return_value = fake_pg_cur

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
    ) as mock_capi, patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb,
    ), patch(
        "app.core.database.get_db_connection",
        return_value=fake_pg_conn,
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
        assert mock_capi.call_args.kwargs["product_ids"] == [ONLINEBOOST_BATCH1_SLUG]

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


# =============================================================================
# CTO REMEDIATION ACCEPTANCE TESTS (P1-01..P1-04 & P2-01..P2-03)
# =============================================================================

@pytest.mark.asyncio
async def test_cto_01_02_order_persistence_failure_sends_zero_qris_and_no_success():
    """CTO #1/#2 & P2 Order-First: Initial DB failure aborts BEFORE calling Xendit (0 orphan QRIS, 0 WA send)."""
    raw_msg = {
        "id": "wamid.NFM_DBFAIL",
        "type": "interactive",
        "interactive": {
            "type": "nfm_reply",
            "nfm_reply": {
                "response_json": json.dumps({"name": "Rina", "email": "rina@example.com"})
            },
        },
    }
    failing_sb = MagicMock()
    failing_sb.table.return_value.insert.return_value.execute.side_effect = RuntimeError("supabase down")

    with patch.dict(os.environ, _make_valid_allowlist_env(), clear=False), patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_xendit, patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=failing_sb,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=RuntimeError("postgres down"),
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
    ) as mock_img, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ) as mock_txt, patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ) as mock_capi:
        res = await onlineboost_hybrid_router.process_inbound(
            phone="6281200002222",
            incoming_text="",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=_make_valid_credential_profile(),
        )
        assert res["success"] is False
        assert res["action"] == "ORDER_PERSISTENCE_FAILED"
        assert res["error_code"] == "ORDER_PERSISTENCE_FAILED"
        assert res["action"] != "GATEKEEPER_QRIS_ISSUED"
        assert res["order_id"] is None
        assert res["qris_payload"] == ""
        mock_xendit.assert_not_called()
        mock_img.assert_not_called()
        mock_txt.assert_not_called()
        mock_capi.assert_not_called()

    # Case 2: Initial PENDING order persists, Xendit succeeds, metadata attach update fails -> 0 QRIS sent, not success
    fake_conn = MagicMock()
    fake_cur = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur
    call_idx = {"n": 0}

    def _conn_seq():
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return fake_conn
        raise RuntimeError("postgres lost during metadata update")

    prod_env_upd = _make_valid_allowlist_env()
    prod_env_upd["APP_ENV"] = "production"
    prod_env_upd["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    mock_adapter_upd = MagicMock()
    mock_adapter_upd.create_dynamic_qris = AsyncMock(
        return_value={
            "qr_id": "qr_ob_upd_fail",
            "qr_string": "00020101021254062985005802ID5909BoonTrack6304FAIL",
            "invoice_url": "https://checkout.xendit.co/web/ob_upd_fail",
        }
    )

    with patch.dict(os.environ, prod_env_upd, clear=False), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
        return_value=mock_adapter_upd,
    ), patch(
        "app.services.onlineboost_hybrid_router.generate_qris_png_bytes",
        return_value=b"\x89PNGFAKE",
    ), patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=_conn_seq,
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
    ) as mock_img, patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ) as mock_capi:
        res_upd = await onlineboost_hybrid_router.process_inbound(
            phone="6281200002222",
            incoming_text="",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=_make_valid_credential_profile(),
        )
        assert res_upd["success"] is False
        assert res_upd["action"] == "ORDER_PERSISTENCE_FAILED"
        assert res_upd["order_id"] is None
        mock_img.assert_not_called()
        mock_capi.assert_not_called()


@pytest.mark.asyncio
async def test_cto_03_04_fulfillment_rejects_missing_unpaid_and_mismatched_orders():
    """CTO #3 & #4: Order missing / not PAID / tenant, SKU, amount, buyer mismatch -> 0 Telegram invite."""
    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_tg, patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=None,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=RuntimeError("db down"),
    ):
        # Missing order / DB unavailable
        r_missing = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id="ORD-MISSING-001",
            buyer_phone="6281200003333",
            amount=299000,
        )
        assert r_missing["status"] == "REJECTED_ORDER_NOT_FOUND"
        mock_tg.assert_not_called()

    base_order = {
        "id": "ORD-OB-CHECK-001",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298700,
        "customer_name": "Budi",
        "customer_phone": "6281200003333",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }
    cases = [
        ({"status": "PENDING", "payment_status": "PENDING"}, 298700, "6281200003333", "REJECTED_UNPAID"),
        ({"status": "PAID", "payment_status": "PENDING"}, 298700, "6281200003333", "REJECTED_UNPAID"),
        ({"tenant_slug": "other-tenant"}, 298700, "6281200003333", "REJECTED_TENANT_MISMATCH"),
        ({"metadata": {"sku_id": "OB-BATCH1-249K"}}, 298700, "6281200003333", "REJECTED_SKU_MISMATCH"),
        ({}, 100000, "6281200003333", "REJECTED_AMOUNT_MISMATCH"),
        ({}, 298700, "6289999999999", "REJECTED_BUYER_MISMATCH"),
    ]
    for overrides, amt, phone, expected_status in cases:
        order = {**base_order, **overrides}
        fake_sb = MagicMock()
        fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
            data=[order]
        )
        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_tg, patch(
            "app.services.ctwa_fulfillment_service.get_supabase",
            return_value=fake_sb,
        ):
            res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                order_id=order["id"],
                buyer_phone=phone,
                amount=amt,
            )
            assert res["status"] == expected_status, f"{overrides} -> {res}"
            mock_tg.assert_not_called()


@pytest.mark.asyncio
async def test_cto_05_06_active_xendit_webhook_dispatches_once_and_replay_zero():
    """CTO #5 & #6: Active Xendit webhook PAID for OB-BATCH1-299K fulfills once; replay emits 0 second invite."""
    from types import SimpleNamespace
    from app.routes import xendit as xendit_route

    payload = {
        "id": "evt_ob_299k_001",
        "external_id": "ORD-OB-WH299K",
        "status": "PAID",
        "currency": "IDR",
        "amount": 298800,
    }
    persisted_order = {
        "order_id": "ORD-OB-WH299K",
        "canonical_tenant_id": DUMMY_OB_UUID,
        "tenant_slug": "onlineboost",
        "gross_amount": 298800,
        "sku_id": "OB-BATCH1-299K",
        "tenant_metadata": {},
        "order_metadata": {"sku_id": "OB-BATCH1-299K"},
    }
    fake_cred_res = SimpleNamespace(
        canonical_tenant_id=DUMMY_OB_UUID,
        credential_profile_id=DUMMY_OB_PROFILE_ID,
        expected_provider_account_id=DUMMY_OB_ACCOUNT_ID,
        matched_secret_version_id="v1",
    )
    fake_cap = SimpleNamespace(order_id="ORD-OB-WH299K", verified_amount=298800)

    with patch.object(
        xendit_route, "_lookup_persisted_order_sync", return_value=persisted_order
    ), patch.object(
        xendit_route.CredentialProfileMapper,
        "resolve_and_verify_callback_secret",
        return_value=fake_cred_res,
    ), patch.object(
        xendit_route.TrustedSettlementVerificationBoundary,
        "verify_pg_webhook_and_issue_capability",
        return_value=fake_cap,
    ), patch.object(
        xendit_route, "_get_provenance_signer_and_verifier", return_value=(MagicMock(), MagicMock())
    ), patch.object(
        xendit_route,
        "commit_verified_settlement_transaction",
        side_effect=[
            {"status": "PERSISTED", "sku_id": "OB-BATCH1-299K", "verified_amount": 298800},
            {"status": "ALREADY_PROCESSED", "sku_id": "OB-BATCH1-299K", "verified_amount": 298800},
        ],
    ), patch.object(
        xendit_route.xendit_service, "mark_settled"
    ), patch(
        "app.services.onlineboost_hybrid_router.onlineboost_hybrid_router.fulfill_paid_order",
        new_callable=AsyncMock,
        return_value={"status": "SUCCESS", "idempotency_hit": False},
    ) as mock_fulfill, patch.object(
        xendit_route,
        "get_db_connection",
        return_value=MagicMock(),
    ):
        headers = {"x-callback-token": "tok_test_cb"}
        r1 = await xendit_route.process_xendit_webhook_core(payload, headers, raw_body=json.dumps(payload))
        assert r1["http_status"] == 200
        assert r1["response"]["status"] == "SUCCESS"
        assert r1["response"]["fulfillment"]["status"] == "SUCCESS"
        assert mock_fulfill.await_count == 1
        assert mock_fulfill.call_args.kwargs["order_id"] == "ORD-OB-WH299K"
        assert mock_fulfill.call_args.kwargs["amount"] == 298800

        r2 = await xendit_route.process_xendit_webhook_core(payload, headers, raw_body=json.dumps(payload))
        assert r2["http_status"] == 200
        assert r2["response"]["status"] == "ALREADY_PROCESSED"
        assert mock_fulfill.await_count == 1


@pytest.mark.asyncio
async def test_cto_07_router_exception_fails_closed_with_early_return():
    """CTO #7: Exception inside OnlineBoostHybridRouter returns 503 fail-closed, never falls back to generic AI."""
    from types import SimpleNamespace

    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata={},
    )
    trace = WebhookExecutionTrace("m_exc", ONLINEBOOST_PHONE_NUMBER_ID, "6281200004444", "Halo")

    with patch(
        "app.services.onlineboost_hybrid_router.onlineboost_hybrid_router.process_inbound",
        new_callable=AsyncMock,
        side_effect=RuntimeError("boom router failure"),
    ), patch(
        "app.services.unified_conversation_service.unified_conversation_engine.process_chat",
        new_callable=AsyncMock,
    ) as mock_generic_ai, patch(
        "app.services.academy_service.academy_bot.process_inbound",
        new_callable=AsyncMock,
    ) as mock_acad:
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281200004444",
            incoming_text="Halo",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg={"id": "wamid.EXC"},
            trace=trace,
        )
        assert res["status"] == "error"
        assert res["action"] == "ONLINEBOOST_ROUTER_FAIL_CLOSED"
        assert res["error_code"] == "ONLINEBOOST_ROUTER_UNAVAILABLE"
        assert trace.early_return is True
        assert trace.response_status == 503
        mock_generic_ai.assert_not_called()
        mock_acad.assert_not_called()


@pytest.mark.asyncio
async def test_cto_08_legacy_sku_249k_without_historical_order_rejected():
    """CTO #8: New request with legacy SKU OB-BATCH1-249K and no historical DB order is rejected 403."""
    import httpx
    from fastapi import FastAPI
    from app.routes import payment as payment_route

    app = FastAPI()
    app.include_router(payment_route.payment_router)

    fake_conn = MagicMock()
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = None
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur

    with patch.object(payment_route, "get_db_connection", return_value=fake_conn), patch(
        "app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request"
    ) as mock_hmac, patch(
        "app.services.payment_intent_lifecycle.PaymentIntentLifecycleService"
    ) as mock_lifecycle:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": "ik-legacy-249k"},
                json={
                    "tenant_slug": "onlineboost",
                    "external_id": "ORD-NEW-LEGACY-TRY",
                    "amount": 249000,
                    "product_name": "OB-BATCH1-249K",
                },
            )
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["error_code"] == "LEGACY_SKU_RETIRED"
        mock_hmac.assert_not_called()
        mock_lifecycle.assert_not_called()


@pytest.mark.asyncio
async def test_p2_01_flow_idempotency_not_marked_on_failure_and_retry_succeeds():
    """P2-01: Failed Meta Flow API dispatch does not burn idempotency key; retry succeeds."""
    phone = "6281200006666"
    raw_msg = {"id": "wamid.FLOW_RETRY_1", "type": "text", "text": {"body": "MAU"}}

    with patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_flow",
        new_callable=AsyncMock,
        side_effect=[RuntimeError("meta timeout"), {"messages": [{"id": "wamid.FLOW_OK"}]}],
    ) as mock_flow:
        r_fail = await onlineboost_hybrid_router.process_inbound(
            phone=phone,
            incoming_text="MAU",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
        )
        assert r_fail["success"] is False
        assert r_fail["action"] == "FLOW_DISPATCH_FAILED"
        assert r_fail["retryable"] is True
        assert mock_flow.await_count == 1

        r_ok = await onlineboost_hybrid_router.process_inbound(
            phone=phone,
            incoming_text="MAU",
            raw_msg=raw_msg,
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
        )
        assert r_ok["success"] is True
        assert r_ok["action"] == "SEND_REGISTRATION_FLOW"
        assert r_ok["flow_dispatched"] is True
        assert mock_flow.await_count == 2


@pytest.mark.asyncio
async def test_p2_03_historical_249k_replay_preserves_label_and_capi_product_id():
    """P2-03: Historical OB-BATCH1-249K replay preserves legacy label & CAPI product ID."""
    order_id = "ORD-HIST-249K-001"
    hist_order = {
        "id": order_id,
        "tenant_slug": "onlineboost",
        "product_id": "kelas-inkubasi-ctwa-batch-1-scale",
        "gross_amount": 248900,
        "customer_name": "Alumni",
        "customer_phone": "6281200007777",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": "OB-BATCH1-249K"},
    }
    fake_sb = MagicMock()
    fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[hist_order]
    )
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "ok": True,
        "result": {"invite_link": "https://t.me/+hist_249k", "member_limit": 1},
    }
    fake_pg_conn = MagicMock()
    fake_pg_cur = MagicMock()
    last_sql = {"s": "", "params": None}

    def _exec_p2_03(sql, params=None):
        last_sql["s"] = " ".join(str(sql).split())
        last_sql["params"] = params

    def _fetch_p2_03():
        if "INSERT INTO public.payment_outbox_events" in last_sql["s"]:
            p = last_sql["params"]
            owner = p[6] if p and len(p) >= 12 else None
            return ("ob-p2-03", f"ONLINEBOOST_FULFILL:{order_id}", "DELIVERING", owner)
        return None

    fake_pg_cur.execute.side_effect = _exec_p2_03
    fake_pg_cur.fetchone.side_effect = _fetch_p2_03
    fake_pg_cur.rowcount = 1
    fake_pg_conn.cursor.return_value.__enter__.return_value = fake_pg_cur

    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch("httpx.AsyncClient.post", new_callable=AsyncMock, return_value=mock_resp), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
        new_callable=AsyncMock,
    ) as mock_capi, patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb,
    ), patch(
        "app.core.database.get_db_connection",
        return_value=fake_pg_conn,
    ):
        res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            buyer_phone="6281200007777",
            amount=248900,
        )
        assert res["status"] == "SUCCESS"
        assert "Kelas Inkubasi CTWA Batch 1" in res["confirmation_message"]
        assert mock_capi.call_args.kwargs["product_ids"] == ["kelas-inkubasi-ctwa-batch-1-scale"]


# =============================================================================
# FINAL AUDIT ACCEPTANCE TESTS (P1 Outbox Recovery & P2 Positive Tenant Check)
# =============================================================================

@pytest.mark.asyncio
async def test_p1_durable_fulfillment_outbox_retry_and_idempotency():
    """P1: Telegram outage enqueues durable outbox row; retry worker fulfills once; replay emits 0 extra invites."""
    order_id = "ORD-OB-OUTBOX-001"
    idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
    outbox_store: dict[str, dict] = {}
    stored_order = {
        "id": order_id,
        "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298555,
        "customer_name": "Dewi",
        "customer_phone": "6281200008888",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }

    class _FakeOutboxCursor:
        def __init__(self):
            self._rows = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            s = " ".join(str(sql).split())
            self.rowcount = 0
            if "INSERT INTO public.payment_outbox_events" in s:
                is_external_started = "'DELIVERING', 'PENDING'" in s and len(params or ()) == 12
                existing = outbox_store.get(params[5])
                if is_external_started:
                    if existing and existing["status"] in ("FULFILLED", "REQUIRES_RECONCILIATION"):
                        self._rows = [dict(existing)]
                    elif existing and existing["status"] == "DELIVERING" and existing.get("locked_by") != params[6]:
                        self._rows = [dict(existing)]
                    elif existing:
                        existing_payload = existing.get("payload") or "{}"
                        p_dict = json.loads(existing_payload) if isinstance(existing_payload, str) else dict(existing_payload)
                        p_dict.update(json.loads(params[11]))
                        existing["payload"] = json.dumps(p_dict)
                        existing["status"] = "DELIVERING"
                        existing["delivery_status"] = "PENDING"
                        existing["locked_by"] = params[6]
                        existing["locked_at"] = params[7]
                        existing["next_attempt_at"] = params[8]
                        self._rows = [dict(existing)]
                    else:
                        row = {
                            "id": "outbox-row-1",
                            "idempotency_key": params[5],
                            "order_id": params[4],
                            "payload": params[2],
                            "status": "DELIVERING",
                            "delivery_status": "PENDING",
                            "retry_count": 0,
                            "attempt_count": 1,
                            "last_error": None,
                            "locked_by": params[6],
                            "locked_at": params[7],
                            "next_attempt_at": params[8],
                            "next_retry_at": params[9],
                        }
                        outbox_store[row["idempotency_key"]] = row
                        self._rows = [dict(row)]
                else:
                    row = {
                        "id": "outbox-row-1",
                        "idempotency_key": params[5],
                        "order_id": params[4],
                        "payload": params[2],
                        "status": "PENDING",
                        "delivery_status": "PENDING",
                        "retry_count": params[7],
                        "attempt_count": params[6],
                        "last_error": params[8],
                        "locked_by": None,
                        "locked_at": None,
                        "next_attempt_at": params[9],
                        "next_retry_at": params[10],
                    }
                    if existing and existing["status"] in ("FULFILLED", "REQUIRES_RECONCILIATION"):
                        self._rows = [dict(existing)]
                    else:
                        if existing:
                            p_dict = json.loads(existing["payload"]) if isinstance(existing.get("payload"), str) else dict(existing.get("payload") or {})
                            p_dict["external_phase"] = "PRE_SEND_SAFE_RETRY"
                            row["payload"] = json.dumps(p_dict)
                        outbox_store[row["idempotency_key"]] = row
                        self._rows = [dict(row)]
                self.rowcount = 1
            elif "SET status = 'PENDING', delivery_status = 'PENDING'" in s:
                phase_patch, safe_error, next_at_1, next_at_2, _now_ts, idemp_k, owner = params
                r = outbox_store.get(idemp_k)
                if r and r["status"] == "DELIVERING" and r.get("locked_by") == owner:
                    p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                    p_dict.update(json.loads(phase_patch))
                    r["payload"] = json.dumps(p_dict)
                    r["status"] = "PENDING"
                    r["delivery_status"] = "PENDING"
                    r["locked_by"] = None
                    r["locked_at"] = None
                    r["last_error"] = safe_error
                    r["next_attempt_at"] = next_at_1
                    r["next_retry_at"] = next_at_2
                    self._rows = [dict(r)]
                    self.rowcount = 1
                else:
                    self._rows = []
            elif "SET payload = COALESCE(payload, '{}'::jsonb) ||" in s:
                patch_json, _ts, idemp_k, owner = params
                r = outbox_store.get(idemp_k)
                if r and r["status"] == "DELIVERING" and r.get("locked_by") == owner:
                    p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                    p_dict.update(json.loads(patch_json))
                    r["payload"] = json.dumps(p_dict)
                    self._rows = [dict(r)]
                    self.rowcount = 1
                else:
                    self._rows = []
            elif "SELECT status FROM public.payment_outbox_events" in s:
                row = outbox_store.get(params[0])
                self._rows = [{"status": row["status"]}] if row else []
            elif "WITH stale_ambiguous AS" in s:
                now_ts = params[1]
                phase = params[2]
                quarantined = []
                for r in outbox_store.values():
                    p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                    if (
                        r["status"] == "DELIVERING"
                        and r["delivery_status"] == "PENDING"
                        and r.get("next_attempt_at") is not None
                        and r["next_attempt_at"] <= now_ts
                        and p_dict.get("external_phase", "") == phase
                    ):
                        r["status"] = "REQUIRES_RECONCILIATION"
                        r["delivery_status"] = "FAILED"
                        r["locked_by"] = None
                        r["locked_at"] = None
                        quarantined.append({"id": r["id"], "order_id": r["order_id"]})
                self._rows = quarantined
                self.rowcount = len(quarantined)
            elif "WITH claimable AS" in s:
                now_ts = params[1]
                excluded_phase = params[3]
                owner = params[5]
                lease_ts = params[7]
                claimed = []
                for r in outbox_store.values():
                    p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                    is_due = r["status"] in ("PENDING", "RETRYING", "FAILED") and r["delivery_status"] in ("PENDING", "FAILED")
                    is_stale = (
                        r["status"] == "DELIVERING"
                        and r["delivery_status"] == "PENDING"
                        and r.get("next_attempt_at") is not None
                        and r["next_attempt_at"] <= now_ts
                        and p_dict.get("external_phase", "") != excluded_phase
                    )
                    if is_due or is_stale:
                        r["status"] = "DELIVERING"
                        r["delivery_status"] = "PENDING"
                        r["locked_by"] = owner
                        r["locked_at"] = now_ts
                        r["next_attempt_at"] = lease_ts
                        claimed.append(dict(r))
                self._rows = claimed
                self.rowcount = len(claimed)
            elif "SET status = 'FULFILLED'" in s:
                owner = params[-1] if "locked_by = %s" in s else None
                key_or_id = params[-2] if owner else params[-1]
                for r in outbox_store.values():
                    if r["idempotency_key"] == key_or_id or r["id"] == key_or_id:
                        if owner is not None and (r["status"] != "DELIVERING" or r.get("locked_by") != owner):
                            continue
                        r["status"] = "FULFILLED"
                        r["delivery_status"] = "DELIVERED"
                        r["locked_by"] = None
                        r["locked_at"] = None
                        r["last_error"] = None
                        self.rowcount = 1
                self._rows = []
            elif "SET status = 'RETRYING'" in s:
                owner = params[-1]
                row_id = params[-2]
                for r in outbox_store.values():
                    if r["id"] == row_id and r["status"] == "DELIVERING" and r.get("locked_by") == owner:
                        r["status"] = "RETRYING"
                        r["retry_count"] = params[2]
                        r["delivery_status"] = "FAILED"
                        r["locked_by"] = None
                        r["locked_at"] = None
                        r["last_error"] = params[4]
                        r["next_attempt_at"] = params[5]
                        r["next_retry_at"] = params[6]
                        if params[0] in ("PENDING_TELEGRAM_LINK", "OUTBOX_PERSISTENCE_FAILED", "OUTBOX_LOOKUP_FAILED"):
                            p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                            p_dict.update(json.loads(params[1]))
                            r["payload"] = json.dumps(p_dict)
                        self.rowcount = 1
                self._rows = []
            elif "UPDATE orders" in s or "INSERT INTO public.telegram_single_use_tokens" in s:
                self.rowcount = 1
                self._rows = []
            else:
                self._rows = []

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _FakeOutboxConn:
        def cursor(self, **kwargs):
            return _FakeOutboxCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    fake_sb = MagicMock()
    fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[stored_order]
    )
    reject_429_resp = MagicMock()
    reject_429_resp.status_code = 429
    reject_429_resp.text = "Too Many Requests"
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {
        "ok": True,
        "result": {"invite_link": "https://t.me/+retry_recovered_link", "member_limit": 1},
    }

    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _FakeOutboxConn(),
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
        new_callable=AsyncMock,
    ), patch(
        "httpx.AsyncClient.post",
        new_callable=AsyncMock,
        side_effect=[reject_429_resp, ok_resp],
    ) as mock_tg:
        # 1. Explicit non-ambiguous HTTP 429 rejection MUST durably enqueue safe retry (not quarantine)
        r1 = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            amount=298555,
        )
        assert r1["status"] == "PENDING_TELEGRAM_LINK"
        assert r1["durable_recovery_persisted"] is True
        assert r1["outbox_idempotency_key"] == idemp_key
        assert idemp_key in outbox_store
        assert outbox_store[idemp_key]["status"] == "PENDING"
        assert "Telegram Bot API rejected invite request HTTP 429" in (outbox_store[idemp_key]["last_error"] or "")
        assert json.loads(outbox_store[idemp_key]["payload"])["external_phase"] == "PRE_SEND_SAFE_RETRY"

        # 2. Retry worker executes when Telegram recovers -> mints invite once & marks FULFILLED
        w1 = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments()
        assert w1["processed"] == 1
        assert w1["fulfilled"] == 1
        assert outbox_store[idemp_key]["status"] == "FULFILLED"
        assert outbox_store[idemp_key]["delivery_status"] == "DELIVERED"
        assert mock_tg.await_count == 2  # 1 failed attempt + 1 succeeded attempt

        # 3. Running retry worker again & replaying fulfillment produce ZERO additional Telegram invites
        w2 = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments()
        assert w2["processed"] == 0
        r_replay = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            amount=298555,
        )
        assert r_replay["status"] == "SUCCESS"
        assert r_replay["idempotency_hit"] is True
        assert mock_tg.await_count == 2

    # 4. If BOTH Telegram AND durable outbox persistence fail, active webhook MUST return 503 (never 200 SUCCESS)
    from types import SimpleNamespace
    from app.routes import xendit as xendit_route

    payload = {
        "id": "evt_ob_outbox_fail",
        "external_id": "ORD-OB-OUTBOX-FAIL",
        "status": "PAID",
        "currency": "IDR",
        "amount": 298555,
    }
    persisted_order = {
        "order_id": "ORD-OB-OUTBOX-FAIL",
        "canonical_tenant_id": DUMMY_OB_UUID,
        "tenant_slug": "onlineboost",
        "gross_amount": 298555,
        "sku_id": "OB-BATCH1-299K",
        "tenant_metadata": {},
        "order_metadata": {"sku_id": "OB-BATCH1-299K"},
    }
    fake_cred = SimpleNamespace(
        canonical_tenant_id=DUMMY_OB_UUID,
        credential_profile_id=DUMMY_OB_PROFILE_ID,
        expected_provider_account_id=DUMMY_OB_ACCOUNT_ID,
        matched_secret_version_id="v1",
    )
    fake_cap = SimpleNamespace(order_id="ORD-OB-OUTBOX-FAIL", verified_amount=298555)
    with patch.object(
        xendit_route, "_lookup_persisted_order_sync", return_value=persisted_order
    ), patch.object(
        xendit_route.CredentialProfileMapper,
        "resolve_and_verify_callback_secret",
        return_value=fake_cred,
    ), patch.object(
        xendit_route.TrustedSettlementVerificationBoundary,
        "verify_pg_webhook_and_issue_capability",
        return_value=fake_cap,
    ), patch.object(
        xendit_route, "_get_provenance_signer_and_verifier", return_value=(MagicMock(), MagicMock())
    ), patch.object(
        xendit_route,
        "commit_verified_settlement_transaction",
        return_value={"status": "PERSISTED", "sku_id": "OB-BATCH1-299K", "verified_amount": 298555},
    ), patch.object(
        xendit_route.xendit_service, "mark_settled"
    ), patch(
        "app.services.onlineboost_hybrid_router.onlineboost_hybrid_router.fulfill_paid_order",
        new_callable=AsyncMock,
        return_value={
            "status": "OUTBOX_PERSISTENCE_FAILED",
            "error_code": "OUTBOX_PERSISTENCE_FAILED",
            "durable_recovery_persisted": False,
        },
    ):
        wh_res = await xendit_route.process_xendit_webhook_core(
            payload, {"x-callback-token": "tok"}, raw_body=json.dumps(payload)
        )
        assert wh_res["http_status"] == 503
        assert wh_res["response"]["error_code"] == "OUTBOX_PERSISTENCE_FAILED"
        assert wh_res["response"]["durable_recovery_persisted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hist_tenant_id", "hist_tenant_slug", "should_pass_tenant_gate"),
    [
        ("", "", False),
        ("99999999-9999-9999-9999-999999999999", "", False),
        ("", "other-tenant", False),
        ("99999999-9999-9999-9999-999999999999", "onlineboost", False),
        ("e12acd29-6c18-487b-ade7-5422878c1c36", "other-tenant", False),
        ("e12acd29-6c18-487b-ade7-5422878c1c36", "onlineboost", True),
        ("", "onlineboost", True),
        ("e12acd29-6c18-487b-ade7-5422878c1c36", "", True),
    ],
)
async def test_p2_legacy_249k_rejects_empty_or_wrong_tenant_positively(
    hist_tenant_id, hist_tenant_slug, should_pass_tenant_gate
):
    """P2: Legacy OB-BATCH1-249K requires POSITIVE OnlineBoost tenant_id/tenant_slug with zero conflicts."""
    import httpx
    from fastapi import FastAPI
    from app.core.security.payment_auth_guard import PaymentAuthorizationError
    from app.routes import payment as payment_route

    app = FastAPI()
    app.include_router(payment_route.payment_router)

    fake_conn = MagicMock()
    fake_cur = MagicMock()
    fake_cur.fetchone.return_value = (
        "ORD-HIST-TENANT-TEST",
        hist_tenant_id,
        hist_tenant_slug,
        "kelas-inkubasi-ctwa-batch-1-scale",
        248900,
        {"sku_id": "OB-BATCH1-249K"},
    )
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur

    with patch.object(payment_route, "get_db_connection", return_value=fake_conn), patch(
        "app.core.security.payment_auth_guard.verify_stage2_payment_initiation_request",
        side_effect=PaymentAuthorizationError(message="Reached HMAC gate", error_code="HMAC_GATE_REACHED"),
    ) as mock_hmac:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            resp = await client.post(
                "/api/v1/payments/qris/create",
                headers={"Idempotency-Key": "ik-legacy-tenant-check"},
                json={
                    "tenant_slug": "onlineboost",
                    "external_id": "ORD-HIST-TENANT-TEST",
                    "amount": 249000,
                    "product_name": "OB-BATCH1-249K",
                },
            )
        if should_pass_tenant_gate:
            assert mock_hmac.call_count == 1
            assert resp.json()["detail"]["error_code"] == "HMAC_GATE_REACHED"
        else:
            assert resp.status_code == 403
            assert resp.json()["detail"]["error_code"] == "LEGACY_SKU_RETIRED"
            assert mock_hmac.call_count == 0


# =============================================================================
# FINAL OPERATIONAL P1 ACCEPTANCE TESTS (P1-A, P1-B, P1-C)
# =============================================================================

@pytest.mark.asyncio
async def test_p1a_main_startup_registers_onlineboost_fulfillment_worker():
    """P1-A: app.main.startup_event() registers and starts singleton retry worker cleanly."""
    import app.main as main_mod

    await ctwa_fulfillment_service.stop_onlineboost_fulfillment_worker()
    worker_ran = {"count": 0}

    async def _fake_process(**kwargs):
        worker_ran["count"] += 1
        return {"claimed": 0, "processed": 0}

    with patch.dict(os.environ, {"DISABLE_ONLINEBOOST_FULFILLMENT_WORKER": ""}, clear=False), patch(
        "app.routes.auth_routes.reconcile_pending_cleanups"
    ), patch(
        "app.routes.auth_routes.start_cleanup_reconciler_worker"
    ), patch(
        "app.services.whatsapp.evolution_cleanup_worker.start_evolution_cleanup_worker"
    ), patch(
        "app.services.whatsapp.transaction_dispatcher.validate_order_outbox_durability_config"
    ), patch(
        "app.services.whatsapp.transaction_dispatcher.start_order_outbox_worker"
    ) as mock_existing_outbox, patch(
        "app.services.ctwa_fulfillment_service.process_pending_onlineboost_fulfillments",
        side_effect=_fake_process,
    ):
        import asyncio

        await main_mod.startup_event()
        task = ctwa_fulfillment_service._fulfillment_worker_task
        assert task is not None
        assert not task.done()
        # Singleton invariant: repeated start returns the exact same task
        assert ctwa_fulfillment_service.start_onlineboost_fulfillment_worker(interval_seconds=30) is task
        # Existing Order Outbox worker remains registered untouched
        mock_existing_outbox.assert_called_once_with(interval_seconds=15)
        await asyncio.sleep(0.05)
        assert worker_ran["count"] >= 1
        await main_mod.shutdown_event()
        assert ctwa_fulfillment_service._fulfillment_worker_task is None


@pytest.mark.asyncio
async def test_p1b_concurrent_claim_single_telegram_call_and_stale_lease_recovery():
    """P1-B: Two concurrent workers claiming 1 row -> exact 1 Telegram invite; expired lease is reclaimed."""
    import asyncio
    import threading
    from datetime import datetime, timedelta, timezone

    order_id = "ORD-OB-CONC-001"
    idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
    now = datetime.now(timezone.utc)
    lock = threading.Lock()
    outbox_rows = {
        idemp_key: {
            "id": "row-conc-1",
            "idempotency_key": idemp_key,
            "order_id": order_id,
            "payload": json.dumps({"order_id": order_id, "verified_amount": 298400}),
            "status": "PENDING",
            "delivery_status": "PENDING",
            "retry_count": 0,
            "attempt_count": 0,
            "locked_by": None,
            "locked_at": None,
            "next_attempt_at": now - timedelta(seconds=5),
            "next_retry_at": now - timedelta(seconds=5),
            "last_error": None,
        }
    }
    stored_order = {
        "id": order_id,
        "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298400,
        "customer_name": "Raka",
        "customer_phone": "6281200009111",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }

    class _LockedCursor:
        def __init__(self):
            self._rows = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            s = " ".join(str(sql).split())
            self.rowcount = 0
            with lock:
                if "SELECT status FROM public.payment_outbox_events" in s:
                    row = outbox_rows.get(params[0])
                    self._rows = [{"status": row["status"]}] if row else []
                elif "SET payload = COALESCE(payload, '{}'::jsonb) ||" in s:
                    patch_json, _ts, idemp_k, owner = params
                    r = outbox_rows.get(idemp_k)
                    if r and r["status"] == "DELIVERING" and r.get("locked_by") == owner:
                        p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                        p_dict.update(json.loads(patch_json))
                        r["payload"] = json.dumps(p_dict)
                        self._rows = [dict(r)]
                        self.rowcount = 1
                elif "WITH stale_ambiguous AS" in s:
                    check_now = params[1]
                    phase = params[2]
                    quarantined = []
                    for r in outbox_rows.values():
                        p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                        if (
                            r["status"] == "DELIVERING"
                            and r["delivery_status"] == "PENDING"
                            and r["next_attempt_at"] <= check_now
                            and p_dict.get("external_phase", "") == phase
                        ):
                            r["status"] = "REQUIRES_RECONCILIATION"
                            r["delivery_status"] = "FAILED"
                            r["locked_by"] = None
                            r["locked_at"] = None
                            quarantined.append({"id": r["id"], "order_id": r["order_id"]})
                    self._rows = quarantined
                    self.rowcount = len(quarantined)
                elif "WITH claimable AS" in s:
                    check_now = params[1]
                    excluded_phase = params[3]
                    owner = params[5]
                    lease_until = params[7]
                    claimed = []
                    for r in outbox_rows.values():
                        p_dict = json.loads(r["payload"]) if isinstance(r.get("payload"), str) else dict(r.get("payload") or {})
                        is_due = r["status"] in ("PENDING", "RETRYING", "FAILED") and r["delivery_status"] in ("PENDING", "FAILED") and r["next_retry_at"] <= check_now
                        is_stale = (
                            r["status"] == "DELIVERING"
                            and r["delivery_status"] == "PENDING"
                            and r["next_attempt_at"] <= check_now
                            and p_dict.get("external_phase", "") != excluded_phase
                        )
                        if is_due or is_stale:
                            r["status"] = "DELIVERING"
                            r["delivery_status"] = "PENDING"
                            r["locked_by"] = owner
                            r["locked_at"] = check_now
                            r["next_attempt_at"] = lease_until
                            claimed.append(dict(r))
                    self._rows = claimed
                    self.rowcount = len(claimed)
                elif "SET status = 'FULFILLED'" in s:
                    row_id, owner = params[-2], params[-1]
                    for r in outbox_rows.values():
                        if r["id"] == row_id and r["status"] == "DELIVERING" and r["locked_by"] == owner:
                            r["status"] = "FULFILLED"
                            r["delivery_status"] = "DELIVERED"
                            r["locked_by"] = None
                            r["locked_at"] = None
                            self.rowcount = 1
                elif "UPDATE orders" in s or "INSERT INTO public.telegram_single_use_tokens" in s:
                    self.rowcount = 1

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _LockedConn:
        def cursor(self, **kwargs):
            return _LockedCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    fake_sb = MagicMock()
    fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[stored_order]
    )
    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {
        "ok": True,
        "result": {"invite_link": "https://t.me/+exclusive_claim_link", "member_limit": 1},
    }

    async def _slow_tg(*args, **kwargs):
        await asyncio.sleep(0.05)
        return ok_resp

    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _LockedConn(),
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
        new_callable=AsyncMock,
    ), patch(
        "httpx.AsyncClient.post",
        side_effect=_slow_tg,
    ) as mock_tg:
        res_a, res_b = await asyncio.gather(
            ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                now_utc=now, worker_id="worker_A", lease_seconds=120
            ),
            ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                now_utc=now, worker_id="worker_B", lease_seconds=120
            ),
        )
        assert res_a["claimed"] + res_b["claimed"] == 1
        assert res_a["fulfilled"] + res_b["fulfilled"] == 1
        assert mock_tg.call_count == 1
        assert outbox_rows[idemp_key]["status"] == "FULFILLED"

        # Stale lease recovery: simulate a crashed-worker row holding an expired DELIVERING lease
        # BEFORE external HTTP request started (safe to reclaim).
        ctwa_fulfillment_service._ISSUED_TELEGRAM_LINKS_CACHE.clear()
        stored_order["metadata"] = {"sku_id": ONLINEBOOST_BATCH1_SKU}
        outbox_rows[idemp_key].update(
            {
                "status": "DELIVERING",
                "delivery_status": "PENDING",
                "payload": json.dumps(
                    {
                        "order_id": order_id,
                        "verified_amount": 298400,
                        "external_phase": "PRE_SEND_SAFE_RETRY",
                    }
                ),
                "locked_by": "crashed_worker_X",
                "locked_at": now - timedelta(minutes=10),
                "next_attempt_at": now - timedelta(seconds=1),
            }
        )
        res_c = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
            now_utc=now, worker_id="worker_C", lease_seconds=120
        )
        assert res_c["claimed"] == 1
        assert res_c["fulfilled"] == 1
        assert outbox_rows[idemp_key]["status"] == "FULFILLED"
        assert outbox_rows[idemp_key]["locked_by"] is None
        assert mock_tg.call_count == 2


@pytest.mark.asyncio
async def test_p1c_invite_persistence_failure_quarantines_without_success_or_duplicate():
    """P1-C: Telegram succeeds but DB invite persistence fails -> NO FULFILLED, NO SUCCESS, NO 2nd invite."""
    order_id = "ORD-OB-AMBIG-001"
    idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
    outbox_rows: dict[str, dict] = {}
    stored_order = {
        "id": order_id,
        "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298300,
        "customer_name": "Nadia",
        "customer_phone": "6281200009222",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }

    class _FailInvitePersistCursor:
        def __init__(self):
            self._rows = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            s = " ".join(str(sql).split())
            self.rowcount = 0
            if "UPDATE orders" in s or "INSERT INTO public.telegram_single_use_tokens" in s:
                raise RuntimeError("simulated DB failure persisting Telegram invite")
            elif "INSERT INTO public.payment_outbox_events" in s:
                if "'DELIVERING', 'PENDING'" in s and len(params or ()) == 12:
                    existing = outbox_rows.get(params[5])
                    if existing and existing["status"] in ("FULFILLED", "REQUIRES_RECONCILIATION"):
                        self._rows = [dict(existing)]
                    else:
                        outbox_rows[params[5]] = {
                            "id": "outbox-ambig-1",
                            "idempotency_key": params[5],
                            "order_id": params[4],
                            "payload": params[2],
                            "status": "DELIVERING",
                            "delivery_status": "PENDING",
                            "locked_by": params[6],
                            "last_error": None,
                        }
                        self._rows = [dict(outbox_rows[params[5]])]
                else:
                    existing = outbox_rows.get(params[5])
                    if existing and existing["status"] == "FULFILLED":
                        self._rows = [dict(existing)]
                    else:
                        outbox_rows[params[5]] = {
                            "id": "outbox-ambig-1",
                            "idempotency_key": params[5],
                            "order_id": params[4],
                            "payload": params[2],
                            "status": "REQUIRES_RECONCILIATION",
                            "delivery_status": "FAILED",
                            "last_error": params[6],
                        }
                        self._rows = [dict(outbox_rows[params[5]])]
                self.rowcount = 1
            elif "SELECT status FROM public.payment_outbox_events" in s:
                row = outbox_rows.get(params[0])
                self._rows = [{"status": row["status"]}] if row else []
            elif "WITH stale_ambiguous AS" in s:
                self._rows = []
            elif "WITH claimable AS" in s:
                # REQUIRES_RECONCILIATION must never be claimed for automatic retry
                self._rows = [
                    dict(r)
                    for r in outbox_rows.values()
                    if r["status"] in ("PENDING", "RETRYING", "FAILED")
                ]
                self.rowcount = len(self._rows)

        def fetchone(self):
            return self._rows[0] if self._rows else None

        def fetchall(self):
            return list(self._rows)

    class _FailInvitePersistConn:
        def cursor(self, **kwargs):
            return _FailInvitePersistCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    failing_sb = MagicMock()
    failing_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[stored_order]
    )
    failing_sb.table.return_value.update.return_value.eq.return_value.execute.side_effect = RuntimeError("sb update failed")

    ok_resp = MagicMock()
    ok_resp.status_code = 200
    ok_resp.json.return_value = {
        "ok": True,
        "result": {"invite_link": "https://t.me/+ambiguous_invite", "member_limit": 1},
    }

    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=failing_sb,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _FailInvitePersistConn(),
    ), patch(
        "app.services.ctwa_fulfillment_service.mark_onlineboost_fulfillment_outbox_fulfilled",
    ) as mock_mark_fulfilled, patch(
        "httpx.AsyncClient.post",
        new_callable=AsyncMock,
        return_value=ok_resp,
    ) as mock_tg:
        res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            amount=298300,
        )
        assert res["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
        assert res["status"] != "SUCCESS"
        assert res["reconciliation_required"] is True
        mock_mark_fulfilled.assert_not_called()
        assert outbox_rows[idemp_key]["status"] == "REQUIRES_RECONCILIATION"
        assert mock_tg.await_count == 1

        # Simulate process restart (clear in-memory cache): neither worker nor direct replay calls Telegram again
        ctwa_fulfillment_service._ISSUED_TELEGRAM_LINKS_CACHE.clear()
        w_res = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments()
        assert w_res["claimed"] == 0
        replay_res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            amount=298300,
        )
        assert replay_res["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
        assert mock_tg.await_count == 1


# =============================================================================
# FINAL P1-C REMEDIATION & REAL POSTGRESQL CONCURRENCY ACCEPTANCE TESTS
# =============================================================================

@pytest.mark.asyncio
async def test_p1c_telegram_timeout_quarantines_no_second_call():
    """P1-C1: ReadTimeout & HTTP 502 after EXTERNAL_REQUEST_STARTED quarantine (0 retry); pre-send failure sends 0 HTTP."""
    import httpx

    for case_idx, (suffix, side_effect) in enumerate(
        [
            ("TIMEOUT", httpx.ReadTimeout("simulated Telegram read timeout")),
            ("HTTP502", MagicMock(status_code=502, text="Bad Gateway")),
        ]
    ):
        order_id = f"ORD-OB-AMBIG-{suffix}-{case_idx}"
        idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
        outbox_rows: dict[str, dict] = {}
        call_order: list[str] = []
        stored_order = {
            "id": order_id,
            "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
            "tenant_slug": "onlineboost",
            "product_id": ONLINEBOOST_BATCH1_SLUG,
            "gross_amount": 298222,
            "customer_name": "Sari",
            "customer_phone": "6281200009331",
            "status": "PAID",
            "payment_status": "PAID",
            "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
        }

        class _PhaseCursor:
            def __init__(self):
                self._rows = []
                self.rowcount = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                s = " ".join(str(sql).split())
                self.rowcount = 0
                if "SELECT status FROM public.payment_outbox_events" in s:
                    row = outbox_rows.get(params[0])
                    self._rows = [{"status": row["status"]}] if row else []
                elif "INSERT INTO public.payment_outbox_events" in s:
                    if "'DELIVERING', 'PENDING'" in s and len(params or ()) == 12:
                        call_order.append("PHASE_EXTERNAL_REQUEST_STARTED_COMMITTED")
                        outbox_rows[params[5]] = {
                            "id": f"outbox-{suffix}",
                            "idempotency_key": params[5],
                            "order_id": params[4],
                            "payload": params[2],
                            "status": "DELIVERING",
                            "delivery_status": "PENDING",
                            "locked_by": params[6],
                            "last_error": None,
                        }
                        self._rows = [dict(outbox_rows[params[5]])]
                    elif "'REQUIRES_RECONCILIATION'" in s:
                        call_order.append("QUARANTINED")
                        outbox_rows[params[5]] = {
                            "id": f"outbox-{suffix}",
                            "idempotency_key": params[5],
                            "order_id": params[4],
                            "payload": params[2],
                            "status": "REQUIRES_RECONCILIATION",
                            "delivery_status": "FAILED",
                            "last_error": params[6],
                        }
                        self._rows = [dict(outbox_rows[params[5]])]
                    else:
                        raise AssertionError(f"Unexpected non-quarantine outbox status insert: {s}")
                    self.rowcount = 1
                elif "WITH stale_ambiguous AS" in s:
                    self._rows = []
                elif "WITH claimable AS" in s:
                    self._rows = [
                        dict(r)
                        for r in outbox_rows.values()
                        if r["status"] in ("PENDING", "RETRYING", "FAILED")
                    ]
                    self.rowcount = len(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

            def fetchall(self):
                return list(self._rows)

        class _PhaseConn:
            def cursor(self, **kwargs):
                return _PhaseCursor()

            def commit(self):
                pass

            def rollback(self):
                pass

            def close(self):
                pass

        async def _tg_post(*args, **kwargs):
            call_order.append("TELEGRAM_HTTP_POST")
            if isinstance(side_effect, Exception):
                raise side_effect
            return side_effect

        fake_sb = MagicMock()
        fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = (
            MagicMock(data=[stored_order])
        )
        with patch.dict(
            os.environ,
            {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
            clear=False,
        ), patch(
            "app.services.ctwa_fulfillment_service.get_supabase",
            return_value=fake_sb,
        ), patch(
            "app.core.database.get_db_connection",
            side_effect=lambda: _PhaseConn(),
        ), patch(
            "httpx.AsyncClient.post",
            side_effect=_tg_post,
        ) as mock_tg:
            res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                order_id=order_id,
                amount=298222,
            )
            assert res["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
            assert res["reconciliation_required"] is True
            assert outbox_rows[idemp_key]["status"] == "REQUIRES_RECONCILIATION"
            assert call_order[:2] == ["PHASE_EXTERNAL_REQUEST_STARTED_COMMITTED", "TELEGRAM_HTTP_POST"]
            assert "QUARANTINED" in call_order
            assert json.loads(outbox_rows[idemp_key]["payload"])["ambiguous_external_outcome"] is True
            assert mock_tg.call_count == 1

            # Retry worker & direct replay MUST produce ZERO second Telegram call
            ctwa_fulfillment_service._ISSUED_TELEGRAM_LINKS_CACHE.clear()
            w_res = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments()
            assert w_res["claimed"] == 0
            r_replay = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                order_id=order_id,
                amount=298222,
            )
            assert r_replay["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
            assert mock_tg.call_count == 1

    # Also verify: failure persisting EXTERNAL_REQUEST_STARTED aborts fail-closed with 0 Telegram call
    fail_order = {
        "id": "ORD-OB-PRESEND-FAIL",
        "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298222,
        "customer_name": "Sari",
        "customer_phone": "6281200009331",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }
    fake_sb_pre = MagicMock()
    fake_sb_pre.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = (
        MagicMock(data=[fail_order])
    )
    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb_pre,
    ), patch(
        "app.services.ctwa_fulfillment_service._get_outbox_status_for_order",
        return_value="",
    ), patch(
        "app.services.ctwa_fulfillment_service.mark_onlineboost_fulfillment_external_started",
        side_effect=ctwa_fulfillment_service.OutboxPreSendError("db write failed before send"),
    ), patch(
        "httpx.AsyncClient.post",
        new_callable=AsyncMock,
    ) as mock_tg_zero:
        res_pre = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id="ORD-OB-PRESEND-FAIL",
            amount=298222,
        )
        assert res_pre["status"] == "OUTBOX_PERSISTENCE_FAILED"
        assert res_pre["durable_recovery_persisted"] is False
        mock_tg_zero.assert_not_called()


@pytest.mark.asyncio
async def test_p1c_stale_lease_after_external_started_quarantines_no_retry():
    """P1-C2: Expired DELIVERING lease with external_phase=EXTERNAL_REQUEST_STARTED is quarantined (0 Telegram call)."""
    from datetime import datetime, timedelta, timezone

    order_id = "ORD-OB-STALE-EXT-STARTED"
    idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
    now = datetime.now(timezone.utc)
    outbox_rows = {
        idemp_key: {
            "id": "row-stale-ext-1",
            "idempotency_key": idemp_key,
            "order_id": order_id,
            "payload": json.dumps(
                {
                    "order_id": order_id,
                    "verified_amount": 298211,
                    "external_phase": ctwa_fulfillment_service.EXTERNAL_PHASE_REQUEST_STARTED,
                    "external_request_started_at": (now - timedelta(minutes=5)).isoformat(),
                }
            ),
            "status": "DELIVERING",
            "delivery_status": "PENDING",
            "retry_count": 0,
            "attempt_count": 1,
            "locked_by": "crashed_worker_after_send",
            "locked_at": now - timedelta(minutes=5),
            "next_attempt_at": now - timedelta(seconds=10),
            "next_retry_at": now - timedelta(seconds=10),
            "last_error": None,
        }
    }

    class _StaleExtCursor:
        def __init__(self):
            self._rows = []
            self.rowcount = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql, params=None):
            s = " ".join(str(sql).split())
            self.rowcount = 0
            if "WITH stale_ambiguous AS" in s:
                check_now, phase = params[1], params[2]
                quarantined = []
                for r in outbox_rows.values():
                    p_dict = json.loads(r["payload"])
                    if (
                        r["status"] == "DELIVERING"
                        and r["delivery_status"] == "PENDING"
                        and r["next_attempt_at"] <= check_now
                        and p_dict.get("external_phase") == phase
                    ):
                        r["status"] = "REQUIRES_RECONCILIATION"
                        r["delivery_status"] = "FAILED"
                        r["locked_by"] = None
                        r["locked_at"] = None
                        r["last_error"] = "STALE_LEASE_AFTER_EXTERNAL_REQUEST_STARTED"
                        quarantined.append({"id": r["id"], "order_id": r["order_id"]})
                self._rows = quarantined
                self.rowcount = len(quarantined)
            elif "WITH claimable AS" in s:
                check_now, excluded_phase = params[1], params[3]
                claimed = []
                for r in outbox_rows.values():
                    p_dict = json.loads(r["payload"])
                    is_due = r["status"] in ("PENDING", "RETRYING", "FAILED") and r["delivery_status"] in ("PENDING", "FAILED")
                    is_stale = (
                        r["status"] == "DELIVERING"
                        and r["delivery_status"] == "PENDING"
                        and r["next_attempt_at"] <= check_now
                        and p_dict.get("external_phase") != excluded_phase
                    )
                    if is_due or is_stale:
                        claimed.append(dict(r))
                self._rows = claimed
                self.rowcount = len(claimed)

        def fetchall(self):
            return list(self._rows)

    class _StaleExtConn:
        def cursor(self, **kwargs):
            return _StaleExtCursor()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    with patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _StaleExtConn(),
    ), patch(
        "httpx.AsyncClient.post",
        new_callable=AsyncMock,
    ) as mock_tg:
        summary = await ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
            now_utc=now,
            worker_id="sweeper_worker",
        )
        assert summary["quarantined"] == 1
        assert summary["claimed"] == 0
        assert summary["processed"] == 0
        assert outbox_rows[idemp_key]["status"] == "REQUIRES_RECONCILIATION"
        assert outbox_rows[idemp_key]["delivery_status"] == "FAILED"
        assert outbox_rows[idemp_key]["locked_by"] is None
        mock_tg.assert_not_called()


@pytest.mark.asyncio
async def test_p1c_quarantine_lookup_failure_fails_closed():
    """P1-C3: DB failure reading outbox quarantine status raises OutboxLookupError -> halts fail-closed (0 Telegram)."""
    from types import SimpleNamespace
    from app.routes import xendit as xendit_route

    order_id = "ORD-OB-LOOKUP-ERR-001"
    stored_order = {
        "id": order_id,
        "tenant_id": "e12acd29-6c18-487b-ade7-5422878c1c36",
        "tenant_slug": "onlineboost",
        "product_id": ONLINEBOOST_BATCH1_SLUG,
        "gross_amount": 298200,
        "customer_name": "Tono",
        "customer_phone": "6281200009332",
        "status": "PAID",
        "payment_status": "PAID",
        "metadata": {"sku_id": ONLINEBOOST_BATCH1_SKU},
    }
    fake_sb = MagicMock()
    fake_sb.table.return_value.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(
        data=[stored_order]
    )

    with patch(
        "app.core.database.get_db_connection",
        side_effect=RuntimeError("postgres connection refused during quarantine check"),
    ):
        with pytest.raises(ctwa_fulfillment_service.OutboxLookupError):
            ctwa_fulfillment_service._get_outbox_status_for_order(order_id)

    with patch.dict(
        os.environ,
        {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
        clear=False,
    ), patch(
        "app.services.ctwa_fulfillment_service.get_supabase",
        return_value=fake_sb,
    ), patch(
        "app.core.database.get_db_connection",
        side_effect=RuntimeError("postgres connection refused during quarantine check"),
    ), patch(
        "httpx.AsyncClient.post",
        new_callable=AsyncMock,
    ) as mock_tg:
        res = await ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            amount=298200,
        )
        assert res["status"] == "OUTBOX_LOOKUP_FAILED"
        assert res["error_code"] == "OUTBOX_LOOKUP_UNAVAILABLE"
        mock_tg.assert_not_called()

    # Active webhook path must map OUTBOX_LOOKUP_FAILED -> HTTP 503 (never 200 SUCCESS)
    payload = {
        "id": "evt_ob_lookup_fail",
        "external_id": order_id,
        "status": "PAID",
        "currency": "IDR",
        "amount": 298200,
    }
    persisted_order = {
        "order_id": order_id,
        "canonical_tenant_id": DUMMY_OB_UUID,
        "tenant_slug": "onlineboost",
        "gross_amount": 298200,
        "sku_id": "OB-BATCH1-299K",
        "tenant_metadata": {},
        "order_metadata": {"sku_id": "OB-BATCH1-299K"},
    }
    fake_cred = SimpleNamespace(
        canonical_tenant_id=DUMMY_OB_UUID,
        credential_profile_id=DUMMY_OB_PROFILE_ID,
        expected_provider_account_id=DUMMY_OB_ACCOUNT_ID,
        matched_secret_version_id="v1",
    )
    fake_cap = SimpleNamespace(order_id=order_id, verified_amount=298200)
    with patch.object(
        xendit_route, "_lookup_persisted_order_sync", return_value=persisted_order
    ), patch.object(
        xendit_route.CredentialProfileMapper,
        "resolve_and_verify_callback_secret",
        return_value=fake_cred,
    ), patch.object(
        xendit_route.TrustedSettlementVerificationBoundary,
        "verify_pg_webhook_and_issue_capability",
        return_value=fake_cap,
    ), patch.object(
        xendit_route, "_get_provenance_signer_and_verifier", return_value=(MagicMock(), MagicMock())
    ), patch.object(
        xendit_route,
        "commit_verified_settlement_transaction",
        return_value={"status": "PERSISTED", "sku_id": "OB-BATCH1-299K", "verified_amount": 298200},
    ), patch.object(
        xendit_route.xendit_service, "mark_settled"
    ), patch(
        "app.services.onlineboost_hybrid_router.onlineboost_hybrid_router.fulfill_paid_order",
        new_callable=AsyncMock,
        return_value={
            "status": "OUTBOX_LOOKUP_FAILED",
            "error_code": "OUTBOX_LOOKUP_UNAVAILABLE",
            "reconciliation_required": False,
        },
    ):
        wh_res = await xendit_route.process_xendit_webhook_core(
            payload, {"x-callback-token": "tok"}, raw_body=json.dumps(payload)
        )
        assert wh_res["http_status"] == 503
        assert wh_res["response"]["error_code"] == "OUTBOX_LOOKUP_UNAVAILABLE"


def test_p1b_real_postgres_dual_connection_skip_locked_claim():
    """Real PostgreSQL 15 dual-connection FOR UPDATE SKIP LOCKED race & stale-phase quarantine test.

    Must execute and PASS (never skip) in Cloud CI job `waba-hybrid-dual-routers-audit`.
    """
    import asyncio
    import threading
    from datetime import datetime, timedelta, timezone
    import psycopg2
    from app.core.security.test_isolation_guard import (
        assert_disposable_postgres_target,
        verify_connected_postgres_is_disposable,
    )

    dsn = os.getenv("DATABASE_URL", "").strip()
    require_pg = os.getenv("TEST_REQUIRE_DISPOSABLE_SERVICES") == "1"
    if not dsn:
        if require_pg:
            pytest.fail("DATABASE_URL must be configured when TEST_REQUIRE_DISPOSABLE_SERVICES=1")
        pytest.skip("Offline local run without disposable PostgreSQL DATABASE_URL")

    assert_disposable_postgres_target(dsn=dsn, allow_if_unconfigured=False)
    try:
        setup_conn = psycopg2.connect(dsn, connect_timeout=5)
    except Exception as conn_err:
        if require_pg:
            pytest.fail(f"Disposable PostgreSQL is required in CI but unreachable: {conn_err}")
        pytest.skip(f"Offline local run without reachable disposable PostgreSQL: {conn_err}")

    verify_connected_postgres_is_disposable(setup_conn)

    suffix = os.urandom(4).hex()
    order_id = f"ORD-OB-REALPG-{suffix}"
    stale_order_id = f"ORD-OB-REALPG-STALE-{suffix}"
    idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_id)
    stale_idemp_key = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(stale_order_id)
    now = datetime.now(timezone.utc)

    try:
        with setup_conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS public.telegram_single_use_tokens (
                    token TEXT PRIMARY KEY,
                    order_id TEXT,
                    invite_link TEXT,
                    claimed BOOLEAN DEFAULT FALSE,
                    expires_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    tenant_id TEXT
                );
                """
            )
            cur.execute(
                """
                INSERT INTO public.orders (
                    id, tenant_id, tenant_slug, product_id, product_title,
                    gross_amount, customer_name, customer_phone,
                    status, payment_status, metadata
                )
                VALUES (%s, %s, 'onlineboost', %s, 'OnlineBoost Founding Batch 1',
                        298111, 'Bima', '6281200009333',
                        'PAID', 'PAID', %s::jsonb);
                """,
                (
                    order_id,
                    ctwa_fulfillment_service.ONLINEBOOST_CANONICAL_TENANT_ID,
                    ONLINEBOOST_BATCH1_SLUG,
                    json.dumps({"sku_id": ONLINEBOOST_BATCH1_SKU}),
                ),
            )
            cur.execute(
                """
                INSERT INTO public.payment_outbox_events (
                    aggregate_id, event_type, payload, canonical_tenant_id,
                    order_id, provider, idempotency_key,
                    status, delivery_status, attempt_count, retry_count,
                    next_attempt_at, next_retry_at, updated_at
                )
                VALUES (
                    %s, %s, %s::jsonb, %s,
                    %s, 'XENDIT', %s,
                    'PENDING', 'PENDING', 0, 0,
                    %s, %s, %s
                );
                """,
                (
                    order_id,
                    ctwa_fulfillment_service.ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                    json.dumps({"order_id": order_id, "verified_amount": 298111, "sku_id": ONLINEBOOST_BATCH1_SKU}),
                    ctwa_fulfillment_service.ONLINEBOOST_CANONICAL_TENANT_ID,
                    order_id,
                    idemp_key,
                    now - timedelta(seconds=10),
                    now - timedelta(seconds=10),
                    now,
                ),
            )
        setup_conn.commit()

        # Synchronize 2 separate real psycopg2 connections right before executing the CTE claim SQL.
        barrier = threading.Barrier(2, timeout=10.0)
        thread_seen_claim: set[int] = set()
        seen_lock = threading.Lock()
        results: dict[str, dict] = {}
        errors: list[BaseException] = []

        def _real_pg_conn():
            c = psycopg2.connect(dsn, connect_timeout=5)
            tid = threading.get_ident()
            should_wait = False
            with seen_lock:
                if tid not in thread_seen_claim:
                    thread_seen_claim.add(tid)
                    should_wait = True
            if should_wait:
                barrier.wait()
            return c

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "ok": True,
            "result": {"invite_link": f"https://t.me/+realpg_{suffix}", "member_limit": 1},
        }

        async def _slow_tg(*args, **kwargs):
            await asyncio.sleep(0.05)
            return ok_resp

        with patch.dict(
            os.environ,
            {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
            clear=False,
        ), patch(
            "app.core.database.get_db_connection",
            side_effect=_real_pg_conn,
        ), patch(
            "app.services.ctwa_fulfillment_service.get_supabase",
            return_value=None,
        ), patch(
            "app.services.whatsapp.cloud_api.send_whatsapp_text",
            new_callable=AsyncMock,
        ), patch(
            "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
            new_callable=AsyncMock,
        ), patch(
            "httpx.AsyncClient.post",
            side_effect=_slow_tg,
        ) as mock_tg:
            def _run_worker(worker_name: str):
                try:
                    results[worker_name] = asyncio.run(
                        ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                            now_utc=now,
                            worker_id=worker_name,
                            limit=5,
                            lease_seconds=120,
                        )
                    )
                except BaseException as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_run_worker, args=(f"realpg_w1_{suffix}",))
            t2 = threading.Thread(target=_run_worker, args=(f"realpg_w2_{suffix}",))
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)

            assert not errors, f"Real PG worker thread raised error: {errors!r}"
            assert len(results) == 2
            w1_res, w2_res = list(results.values())
            assert w1_res["claimed"] + w2_res["claimed"] == 1
            assert w1_res["fulfilled"] + w2_res["fulfilled"] == 1
            assert mock_tg.call_count == 1

            with setup_conn.cursor() as cur:
                cur.execute(
                    "SELECT status, delivery_status, payload->>'external_phase', locked_by "
                    "FROM public.payment_outbox_events WHERE idempotency_key = %s;",
                    (idemp_key,),
                )
                row = cur.fetchone()
                assert row == ("FULFILLED", "DELIVERED", "EXTERNAL_REQUEST_STARTED", None)

                cur.execute(
                    "SELECT invite_link FROM public.telegram_single_use_tokens WHERE order_id = %s;",
                    (order_id,),
                )
                tok_row = cur.fetchone()
                assert tok_row == (f"https://t.me/+realpg_{suffix}",)

            # Part 2: Real PostgreSQL P1-C2 stale-lease quarantine after EXTERNAL_REQUEST_STARTED
            with setup_conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.payment_outbox_events (
                        aggregate_id, event_type, payload, canonical_tenant_id,
                        order_id, provider, idempotency_key,
                        status, delivery_status, attempt_count, retry_count,
                        locked_by, locked_at, next_attempt_at, next_retry_at, updated_at
                    )
                    VALUES (
                        %s, %s, %s::jsonb, %s,
                        %s, 'XENDIT', %s,
                        'DELIVERING', 'PENDING', 1, 0,
                        'crashed_realpg_worker', %s, %s, %s, %s
                    );
                    """,
                    (
                        stale_order_id,
                        ctwa_fulfillment_service.ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                        json.dumps(
                            {
                                "order_id": stale_order_id,
                                "verified_amount": 298111,
                                "external_phase": ctwa_fulfillment_service.EXTERNAL_PHASE_REQUEST_STARTED,
                            }
                        ),
                        ctwa_fulfillment_service.ONLINEBOOST_CANONICAL_TENANT_ID,
                        stale_order_id,
                        stale_idemp_key,
                        now - timedelta(minutes=10),
                        now - timedelta(seconds=15),
                        now - timedelta(minutes=10),
                        now,
                    ),
                )
            setup_conn.commit()

            with patch(
                "app.core.database.get_db_connection",
                side_effect=lambda: psycopg2.connect(dsn, connect_timeout=5),
            ):
                stale_summary = asyncio.run(
                    ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                        now_utc=now,
                        worker_id=f"realpg_sweeper_{suffix}",
                        limit=5,
                    )
                )
            assert stale_summary["quarantined"] == 1
            assert stale_summary["claimed"] == 0
            assert mock_tg.call_count == 1

            with setup_conn.cursor() as cur:
                cur.execute(
                    "SELECT status, delivery_status, locked_by "
                    "FROM public.payment_outbox_events WHERE idempotency_key = %s;",
                    (stale_idemp_key,),
                )
                assert cur.fetchone() == ("REQUIRES_RECONCILIATION", "FAILED", None)
    finally:
        try:
            with setup_conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.telegram_single_use_tokens WHERE order_id IN (%s, %s);",
                    (order_id, stale_order_id),
                )
                cur.execute(
                    "DELETE FROM public.payment_outbox_events WHERE idempotency_key IN (%s, %s);",
                    (idemp_key, stale_idemp_key),
                )
                cur.execute("DELETE FROM public.orders WHERE id IN (%s, %s);", (order_id, stale_order_id))
            setup_conn.commit()
        finally:
            setup_conn.close()


def test_p1_real_postgres_direct_webhook_safe_retry_and_ambiguous_quarantine():
    """Real PostgreSQL 15 end-to-end verification of direct webhook safe-retry vs ambiguous quarantine.

    Must execute and PASS (never skip) in Cloud CI job `waba-hybrid-dual-routers-audit`.
    Verifies all 6 CTO acceptance steps plus owner-isolation & terminal-state guardrails:
    1. Direct webhook persists durable intent in public.payment_outbox_events.
    2. Telegram returns HTTP 429 (TelegramPreSendError).
    3. Real PG row transitions to PENDING / PRE_SEND_SAFE_RETRY / locked_by IS NULL (NOT DELIVERING).
    4. Retry worker runs once next_attempt_at is due (not before).
    5. Telegram succeeds -> invite & token persisted -> outbox row transitions to FULFILLED.
    6. Timeout / HTTP 502 on direct webhook stays quarantined REQUIRES_RECONCILIATION with 0 retries.
    """
    import asyncio
    from datetime import datetime, timedelta, timezone
    import httpx
    import psycopg2
    from app.core.security.test_isolation_guard import (
        assert_disposable_postgres_target,
        verify_connected_postgres_is_disposable,
    )

    dsn = os.getenv("DATABASE_URL", "").strip()
    require_pg = os.getenv("TEST_REQUIRE_DISPOSABLE_SERVICES") == "1"
    if not dsn:
        if require_pg:
            pytest.fail("DATABASE_URL must be configured when TEST_REQUIRE_DISPOSABLE_SERVICES=1")
        pytest.skip("Offline local run without disposable PostgreSQL DATABASE_URL")

    assert_disposable_postgres_target(dsn=dsn, allow_if_unconfigured=False)
    try:
        setup_conn = psycopg2.connect(dsn, connect_timeout=5)
    except Exception as conn_err:
        if require_pg:
            pytest.fail(f"Disposable PostgreSQL is required in CI but unreachable: {conn_err}")
        pytest.skip(f"Offline local run without reachable disposable PostgreSQL: {conn_err}")

    verify_connected_postgres_is_disposable(setup_conn)

    suffix = os.urandom(4).hex()
    order_retry = f"ORD-OB-DIR-RETRY-{suffix}"
    order_timeout = f"ORD-OB-DIR-TOUT-{suffix}"
    order_http502 = f"ORD-OB-DIR-502-{suffix}"
    order_other = f"ORD-OB-DIR-OTHER-{suffix}"
    key_retry = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_retry)
    key_timeout = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_timeout)
    key_http502 = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_http502)
    key_other = ctwa_fulfillment_service.build_fulfillment_outbox_idempotency_key(order_other)
    all_orders = (order_retry, order_timeout, order_http502, order_other)
    all_keys = (key_retry, key_timeout, key_http502, key_other)
    now = datetime.now(timezone.utc)

    try:
        with setup_conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS public.telegram_single_use_tokens (
                    token TEXT PRIMARY KEY,
                    order_id TEXT,
                    invite_link TEXT,
                    claimed BOOLEAN DEFAULT FALSE,
                    expires_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    tenant_id TEXT
                );
                """
            )
            for oid, amt, name, phone in (
                (order_retry, 298411, "Citra", "6281200009411"),
                (order_timeout, 298412, "Dina", "6281200009412"),
                (order_http502, 298413, "Eko", "6281200009413"),
            ):
                cur.execute(
                    """
                    INSERT INTO public.orders (
                        id, tenant_id, tenant_slug, product_id, product_title,
                        gross_amount, customer_name, customer_phone,
                        status, payment_status, metadata
                    )
                    VALUES (%s, %s, 'onlineboost', %s, 'OnlineBoost Founding Batch 1',
                            %s, %s, %s, 'PAID', 'PAID', %s::jsonb);
                    """,
                    (
                        oid,
                        ctwa_fulfillment_service.ONLINEBOOST_CANONICAL_TENANT_ID,
                        ONLINEBOOST_BATCH1_SLUG,
                        amt,
                        name,
                        phone,
                        json.dumps({"sku_id": ONLINEBOOST_BATCH1_SKU}),
                    ),
                )
            # Seed a separate DELIVERING row owned by another worker to verify owner isolation.
            cur.execute(
                """
                INSERT INTO public.payment_outbox_events (
                    aggregate_id, event_type, payload, canonical_tenant_id,
                    order_id, provider, idempotency_key,
                    status, delivery_status, attempt_count, retry_count,
                    locked_by, locked_at, next_attempt_at, next_retry_at, updated_at
                )
                VALUES (
                    %s, %s, %s::jsonb, %s,
                    %s, 'XENDIT', %s,
                    'DELIVERING', 'PENDING', 1, 0,
                    'other_worker_owner', %s, %s, %s, %s
                );
                """,
                (
                    order_other,
                    ctwa_fulfillment_service.ONLINEBOOST_FULFILLMENT_EVENT_TYPE,
                    json.dumps(
                        {
                            "order_id": order_other,
                            "external_phase": ctwa_fulfillment_service.EXTERNAL_PHASE_REQUEST_STARTED,
                        }
                    ),
                    ctwa_fulfillment_service.ONLINEBOOST_CANONICAL_TENANT_ID,
                    order_other,
                    key_other,
                    now,
                    now + timedelta(seconds=120),
                    now,
                    now,
                ),
            )
        setup_conn.commit()

        reject_429 = MagicMock()
        reject_429.status_code = 429
        reject_429.text = "Too Many Requests"
        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {
            "ok": True,
            "result": {"invite_link": f"https://t.me/+safe_retry_{suffix}", "member_limit": 1},
        }
        http_502 = MagicMock()
        http_502.status_code = 502
        http_502.text = "Bad Gateway"

        with patch.dict(
            os.environ,
            {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
            clear=False,
        ), patch(
            "app.core.database.get_db_connection",
            side_effect=lambda: psycopg2.connect(dsn, connect_timeout=5),
        ), patch(
            "app.services.ctwa_fulfillment_service.get_supabase",
            return_value=None,
        ), patch(
            "app.services.whatsapp.cloud_api.send_whatsapp_text",
            new_callable=AsyncMock,
        ), patch(
            "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_purchase",
            new_callable=AsyncMock,
        ), patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            side_effect=[reject_429, ok_resp],
        ) as mock_tg:
            # Steps 1-2: Direct webhook creates durable intent & Telegram returns HTTP 429
            res_429 = asyncio.run(
                ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                    order_id=order_retry,
                    amount=298411,
                )
            )
            assert res_429["status"] == "PENDING_TELEGRAM_LINK"
            assert res_429["durable_recovery_persisted"] is True
            assert mock_tg.await_count == 1

            # Step 3: Verify REAL PG row transitioned cleanly out of DELIVERING/EXTERNAL_REQUEST_STARTED
            with setup_conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT status, delivery_status, payload->>'external_phase',
                           locked_by, locked_at, last_error, next_attempt_at, next_retry_at
                    FROM public.payment_outbox_events
                    WHERE idempotency_key = %s;
                    """,
                    (key_retry,),
                )
                row = cur.fetchone()
                assert row is not None
                st, dst, phase, locked_by, locked_at, last_err, next_att, next_ret = row
                assert st == "PENDING"
                assert dst == "PENDING"
                assert phase == "PRE_SEND_SAFE_RETRY"
                assert locked_by is None
                assert locked_at is None
                assert "HTTP 429" in (last_err or "")
                assert next_att > now
                assert next_ret > now

            # Guardrail: releasing another worker's active DELIVERING row with wrong owner MUST fail
            with pytest.raises(RuntimeError, match="SAFE_RETRY_RELEASE_CLAIM_LOST"):
                ctwa_fulfillment_service.release_onlineboost_fulfillment_to_safe_retry(
                    order_id=order_other,
                    owner_id="wrong_caller_owner",
                    last_error="should fail",
                )
            with setup_conn.cursor() as cur:
                cur.execute(
                    "SELECT status, locked_by, payload->>'external_phase' "
                    "FROM public.payment_outbox_events WHERE idempotency_key = %s;",
                    (key_other,),
                )
                assert cur.fetchone() == ("DELIVERING", "other_worker_owner", "EXTERNAL_REQUEST_STARTED")

            # Step 4a: Before next_attempt_at is due, worker does NOT claim it
            early_summary = asyncio.run(
                ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                    now_utc=now,
                    worker_id=f"realpg_early_{suffix}",
                    limit=10,
                )
            )
            assert early_summary["claimed"] == 0
            assert mock_tg.await_count == 1

            # Step 4b-5: Once due, worker retries, Telegram succeeds, invite/token stored, row FULFILLED
            due_summary = asyncio.run(
                ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                    now_utc=next_ret + timedelta(seconds=1),
                    worker_id=f"realpg_retry_{suffix}",
                    limit=10,
                )
            )
            assert due_summary["claimed"] == 1
            assert due_summary["fulfilled"] == 1
            assert mock_tg.await_count == 2

            with setup_conn.cursor() as cur:
                cur.execute(
                    "SELECT status, delivery_status, locked_by "
                    "FROM public.payment_outbox_events WHERE idempotency_key = %s;",
                    (key_retry,),
                )
                assert cur.fetchone() == ("FULFILLED", "DELIVERED", None)

                cur.execute(
                    "SELECT download_url, metadata->>'telegram_single_invite_link' "
                    "FROM public.orders WHERE id = %s;",
                    (order_retry,),
                )
                assert cur.fetchone() == (
                    f"https://t.me/+safe_retry_{suffix}",
                    f"https://t.me/+safe_retry_{suffix}",
                )

                cur.execute(
                    "SELECT invite_link FROM public.telegram_single_use_tokens WHERE order_id = %s;",
                    (order_retry,),
                )
                assert cur.fetchone() == (f"https://t.me/+safe_retry_{suffix}",)

            # Guardrail: safe-retry release MUST NOT downgrade a FULFILLED row
            with pytest.raises(RuntimeError, match="SAFE_RETRY_RELEASE_CLAIM_LOST"):
                ctwa_fulfillment_service.release_onlineboost_fulfillment_to_safe_retry(
                    order_id=order_retry,
                    owner_id="any_owner",
                    last_error="must not downgrade",
                )

        # Step 6: Comparison — ReadTimeout & HTTP 502 on direct webhook quarantine & never auto-retry
        with patch.dict(
            os.environ,
            {"TELEGRAM_ONLINEBOOST_BOT_TOKEN": "123456:dummy_ob_bot_token"},
            clear=False,
        ), patch(
            "app.core.database.get_db_connection",
            side_effect=lambda: psycopg2.connect(dsn, connect_timeout=5),
        ), patch(
            "app.services.ctwa_fulfillment_service.get_supabase",
            return_value=None,
        ), patch(
            "httpx.AsyncClient.post",
            new_callable=AsyncMock,
            side_effect=[httpx.ReadTimeout("simulated realpg timeout"), http_502],
        ) as mock_tg_ambig:
            r_tout = asyncio.run(
                ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                    order_id=order_timeout,
                    amount=298412,
                )
            )
            r_502 = asyncio.run(
                ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                    order_id=order_http502,
                    amount=298413,
                )
            )
            assert r_tout["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
            assert r_tout["reconciliation_required"] is True
            assert r_502["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
            assert r_502["reconciliation_required"] is True
            assert mock_tg_ambig.await_count == 2

            with setup_conn.cursor() as cur:
                for k in (key_timeout, key_http502):
                    cur.execute(
                        "SELECT status, delivery_status, locked_by, payload->>'external_phase' "
                        "FROM public.payment_outbox_events WHERE idempotency_key = %s;",
                        (k,),
                    )
                    assert cur.fetchone() == (
                        "REQUIRES_RECONCILIATION",
                        "FAILED",
                        None,
                        "EXTERNAL_REQUEST_STARTED",
                    )

            # Guardrail: safe-retry release MUST NOT downgrade REQUIRES_RECONCILIATION
            with pytest.raises(RuntimeError, match="SAFE_RETRY_RELEASE_CLAIM_LOST"):
                ctwa_fulfillment_service.release_onlineboost_fulfillment_to_safe_retry(
                    order_id=order_timeout,
                    owner_id="any_owner",
                    last_error="must not downgrade quarantine",
                )

            # Worker far in future + direct replay produce ZERO additional Telegram calls
            far_future = now + timedelta(hours=1)
            ambig_summary = asyncio.run(
                ctwa_fulfillment_service.process_pending_onlineboost_fulfillments(
                    now_utc=far_future,
                    worker_id=f"realpg_post_ambig_{suffix}",
                    limit=10,
                )
            )
            # Only order_other (expired DELIVERING with EXTERNAL_REQUEST_STARTED) is quarantined; 0 claimed
            assert ambig_summary["claimed"] == 0
            assert ambig_summary["processed"] == 0
            assert ambig_summary["quarantined"] == 1
            replay_tout = asyncio.run(
                ctwa_fulfillment_service.fulfill_onlineboost_ctwa_order(
                    order_id=order_timeout,
                    amount=298412,
                )
            )
            assert replay_tout["status"] == "AMBIGUOUS_EXTERNAL_OUTCOME"
            assert mock_tg_ambig.await_count == 2
    finally:
        try:
            with setup_conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM public.telegram_single_use_tokens WHERE order_id IN %s;",
                    (all_orders,),
                )
                cur.execute(
                    "DELETE FROM public.payment_outbox_events WHERE idempotency_key IN %s;",
                    (all_keys,),
                )
                cur.execute("DELETE FROM public.orders WHERE id IN %s;", (all_orders,))
            setup_conn.commit()
        finally:
            setup_conn.close()


# =============================================================================
# MICRO-PR #63 REGRESSION TESTS — TRAFFIC_SPLITTER -> GUARD 3 WIRING (TESTS A–D)
# =============================================================================

def _make_valid_ob_tenant_metadata(
    *,
    canonical_tenant_id: str = DUMMY_OB_UUID,
    profile_status: str = "ACTIVE",
    environment: str = "production",
    profiles: dict | None = None,
) -> dict:
    if profiles is None:
        profiles = {
            DUMMY_OB_PROFILE_ID: {
                "credential_profile_id": DUMMY_OB_PROFILE_ID,
                "canonical_tenant_id": canonical_tenant_id,
                "provider": "XENDIT",
                "verification_method": "XENDIT_CALLBACK_TOKEN",
                "expected_provider_account_id": DUMMY_OB_ACCOUNT_ID,
                "environment": environment,
                "profile_status": profile_status,
                "verification_secrets": [
                    {
                        "secret_version_id": "v1",
                        "secret_ref": "env://XENDIT_CALLBACK_TOKEN",
                        "status": "ACTIVE",
                        "created_at_utc": "2026-12-01T00:00:00Z",
                    }
                ],
                "updated_at_utc": "2026-12-01T00:00:00Z",
            }
        }
    return {
        "payment_config": {
            "active_provider": "XENDIT",
            "credential_profiles": profiles,
        }
    }


def _make_pr63_prod_env() -> dict[str, str]:
    env = _make_valid_allowlist_env()
    env["APP_ENV"] = "production"
    env["PILOT_INTERNAL_WHITELIST"] = "6281200000222,6281200002222"
    return env


def _make_nfm_reply_msg(wamid: str = "wamid.PR63NFM") -> dict:
    return {
        "id": wamid,
        "type": "interactive",
        "interactive": {
            "type": "nfm_reply",
            "nfm_reply": {
                "response_json": json.dumps(
                    {
                        "name": "Budi Santoso",
                        "email": "budi@example.com",
                        # Untrusted spoofed fields in Flow payload must be ignored
                        "tenant_id": "99999999-9999-9999-9999-999999999999",
                        "checkout_purpose": "SAAS_BILLING_SHOP",
                        "credential_profile_id": "spoof_profile_id",
                        "amount": 1000,
                    }
                )
            },
        },
    }


@pytest.mark.asyncio
async def test_pr63_a_traffic_splitter_flow_non_whitelist_passes_guard3_held_by_guard4():
    """Test A: Non-whitelist Flow (...7168) passes Guard 3 and is held by Guard 4 with WA priority-queue reply."""
    from types import SimpleNamespace

    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=_make_valid_ob_tenant_metadata(),
    )
    raw_msg = _make_nfm_reply_msg("wamid.PR63A")
    trace = WebhookExecutionTrace("wamid.PR63A", ONLINEBOOST_PHONE_NUMBER_ID, "6281215567168", "")

    order_inserts: list[str] = []

    class _CountOrderConn:
        def cursor(self, **kwargs):
            cur = MagicMock()

            def _exec(sql, params=None):
                if "INSERT INTO" in str(sql).upper() and "ORDERS" in str(sql).upper():
                    order_inserts.append(str(sql))

            cur.execute.side_effect = _exec
            cur.__enter__.return_value = cur
            cur.__exit__.return_value = False
            return cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    with patch.dict(os.environ, _make_pr63_prod_env(), clear=False), patch(
        "app.services.academy_service.persist_hold_registration_intent",
        return_value=(True, "memory", False),
    ) as mock_persist_hold, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.HOLD1"}]},
    ) as mock_wa_text, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_xendit, patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _CountOrderConn(),
    ):
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281215567168",
            incoming_text="",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg=raw_msg,
            trace=trace,
        )

        assert res["action"] == "GATEKEEPER_STRICT_HOLD"
        assert res["status"] == "strict_hold"
        assert res["order_id"] is None
        assert "antrean prioritas" in (res.get("reply") or "").lower()
        assert mock_persist_hold.call_count == 1
        assert mock_wa_text.await_count == 1
        sent_text = mock_wa_text.call_args.kwargs.get("text") or mock_wa_text.call_args.args[1]
        assert "antrean prioritas" in sent_text.lower()
        assert len(order_inserts) == 0
        mock_xendit.assert_not_called()


@pytest.mark.asyncio
async def test_pr63_b_traffic_splitter_flow_whitelist_passes_guard3_and_guard4_creates_order_and_qris():
    """Test B: Whitelist Flow (...0222) passes Guard 3 & Guard 4 -> 1 PENDING Rp 299k order & mocked QRIS."""
    from types import SimpleNamespace

    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=_make_valid_ob_tenant_metadata(),
    )
    raw_msg = _make_nfm_reply_msg("wamid.PR63B")
    trace = WebhookExecutionTrace("wamid.PR63B", ONLINEBOOST_PHONE_NUMBER_ID, "6281200000222", "")
    fake_qr = "00020101021254062985005802ID5909BoonTrack6304ABCD"
    order_inserts: list[str] = []

    class _OrderInsertConn:
        def cursor(self, **kwargs):
            cur = MagicMock()

            def _exec(sql, params=None):
                s = " ".join(str(sql).split()).upper()
                if "INSERT INTO" in s and "ORDERS" in s:
                    order_inserts.append(s)
                cur.rowcount = 1

            cur.execute.side_effect = _exec
            cur.__enter__.return_value = cur
            cur.__exit__.return_value = False
            return cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    pr63_env = _make_pr63_prod_env()
    pr63_env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    mock_adapter_pr63 = MagicMock()
    mock_adapter_pr63.create_dynamic_qris = AsyncMock(
        return_value={
            "qr_id": "qr_pr63_mock_001",
            "qr_string": fake_qr,
            "invoice_url": "https://checkout.xendit.co/web/pr63_mock_001",
        }
    )

    with patch.dict(os.environ, pr63_env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _OrderInsertConn(),
    ), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
        return_value=mock_adapter_pr63,
    ) as mock_adapter_cls_pr63, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy_pr63, patch(
        "app.services.onlineboost_hybrid_router.generate_qris_png_bytes",
        return_value=b"\x89PNGFAKE",
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.IMG_PR63"}]},
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ):
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281200000222",
            incoming_text="",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg=raw_msg,
            trace=trace,
        )

        assert res["status"] == "success"
        assert res["action"] == "GATEKEEPER_QRIS_ISSUED"
        assert str(res["order_id"]).startswith("ORD-OB-")
        assert res["sku_id"] == ONLINEBOOST_BATCH1_SKU
        assert int(res["total_amount"]) == 299000
        assert "Rp 299.000" in res["reply"]
        assert "kode unik" not in res["reply"].lower()
        assert len(order_inserts) == 1
        assert mock_adapter_cls_pr63.call_count == 1
        assert mock_adapter_pr63.create_dynamic_qris.await_count == 1
        assert mock_adapter_pr63.create_dynamic_qris.call_args.kwargs["amount"] == 299000
        mock_legacy_pr63.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "wrong_phone_number_id",
        "tenant_mismatch",
        "profile_missing",
        "profile_inactive",
        "profile_ambiguous",
    ],
)
async def test_pr63_c_traffic_splitter_invalid_identity_or_profile_fails_closed_guard3(case):
    """Test C: Wrong phone_number_id, tenant mismatch, or missing/inactive/ambiguous profile fails closed in Guard 3."""
    from types import SimpleNamespace

    phone_id = ONLINEBOOST_PHONE_NUMBER_ID
    meta = _make_valid_ob_tenant_metadata()
    if case == "wrong_phone_number_id":
        phone_id = "9999999999999999"
    elif case == "tenant_mismatch":
        meta = _make_valid_ob_tenant_metadata(canonical_tenant_id="aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    elif case == "profile_missing":
        meta = _make_valid_ob_tenant_metadata(profiles={})
    elif case == "profile_inactive":
        meta = _make_valid_ob_tenant_metadata(profile_status="INACTIVE")
    elif case == "profile_ambiguous":
        p1 = dict(_make_valid_ob_tenant_metadata()["payment_config"]["credential_profiles"][DUMMY_OB_PROFILE_ID])
        p2 = dict(p1)
        p2["credential_profile_id"] = "prof_ob_test_002"
        p2["expected_provider_account_id"] = "acct_ob_test_002"
        meta = _make_valid_ob_tenant_metadata(
            profiles={
                DUMMY_OB_PROFILE_ID: p1,
                "prof_ob_test_002": p2,
            }
        )

    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=meta,
    )
    raw_msg = _make_nfm_reply_msg(f"wamid.PR63C_{case}")
    trace = WebhookExecutionTrace(f"wamid.PR63C_{case}", phone_id, "6281200000222", "")
    order_inserts: list[str] = []

    class _FailIfOrderInsertedConn:
        def cursor(self, **kwargs):
            cur = MagicMock()

            def _exec(sql, params=None):
                if "INSERT INTO" in str(sql).upper() and "ORDERS" in str(sql).upper():
                    order_inserts.append(str(sql))

            cur.execute.side_effect = _exec
            cur.__enter__.return_value = cur
            cur.__exit__.return_value = False
            return cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    with patch.dict(os.environ, _make_pr63_prod_env(), clear=False), patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_xendit, patch(
        "app.core.database.get_db_connection",
        side_effect=lambda: _FailIfOrderInsertedConn(),
    ):
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281200000222",
            incoming_text="",
            phone_number_id=phone_id,
            contact_name="Budi",
            raw_msg=raw_msg,
            trace=trace,
        )

        assert res["status"] == "rejected"
        assert res["error_code"] == "XENDIT_FIRST_PARTY_NOT_AUTHORIZED"
        assert res["order_id"] is None
        assert len(order_inserts) == 0
        mock_xendit.assert_not_called()


@pytest.mark.asyncio
async def test_pr63_d_other_channels_and_non_flow_messages_receive_no_checkout_auth_params():
    """Test D: Non-Flow text, mismatched phone_number_id, other WABA, and webchat get no checkout auth params."""
    from types import SimpleNamespace
    from app.services.unified_conversation_service import unified_conversation_engine

    ob_meta = _make_valid_ob_tenant_metadata()
    ob_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=ob_meta,
    )

    with patch.dict(os.environ, _make_pr63_prod_env(), clear=False), patch(
        "app.services.onlineboost_hybrid_router.onlineboost_hybrid_router.process_inbound",
        new_callable=AsyncMock,
        return_value={"success": True, "status": "success", "action": "AUTO_REPLY", "reply": "OK"},
    ) as spy_process:
        # 1. Non-Flow text message on official OnlineBoost WABA -> no checkout_purpose / credential_profile
        await TenantWebhookRouter.handle(
            tenant_context=ob_ctx,
            sender_phone="6281200000222",
            incoming_text="halo info harga",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg={"id": "wamid.PR63D_TEXT", "type": "text", "text": {"body": "halo info harga"}},
            trace=WebhookExecutionTrace("wamid.PR63D_TEXT", ONLINEBOOST_PHONE_NUMBER_ID, "6281200000222", "halo"),
        )
        kw_text = spy_process.call_args.kwargs
        assert kw_text["checkout_purpose"] is None
        assert kw_text["credential_profile"] is None
        assert kw_text["resolved_canonical_tenant_id"] == DUMMY_OB_UUID

        # 2. Mismatched phone_number_id even with nfm_reply -> all 3 checkout auth params remain None
        spy_process.reset_mock()
        await TenantWebhookRouter.handle(
            tenant_context=ob_ctx,
            sender_phone="6281200000222",
            incoming_text="",
            phone_number_id="9999999999999999",
            contact_name="Budi",
            raw_msg=_make_nfm_reply_msg("wamid.PR63D_WRONG_PID"),
            trace=WebhookExecutionTrace("wamid.PR63D_WRONG_PID", "9999999999999999", "6281200000222", ""),
        )
        kw_wrong = spy_process.call_args.kwargs
        assert kw_wrong["checkout_purpose"] is None
        assert kw_wrong["credential_profile"] is None
        assert kw_wrong["resolved_canonical_tenant_id"] is None

        # 3. Other tenant / WABA -> OnlineBoostHybridRouter is never invoked
        spy_process.reset_mock()
        other_ctx = SimpleNamespace(
            tenant_id="22222222-3333-4444-8555-666666666666",
            slug="other-shop",
            tenant_slug="other-shop",
            name="Other Shop",
            tenant_name="Other Shop",
            metadata={},
        )
        with patch(
            "app.services.unified_conversation_service.unified_conversation_engine.process_chat",
            new_callable=AsyncMock,
            return_value={"success": True, "reply": "Halo dari toko lain"},
        ), patch(
            "app.services.whatsapp.cloud_api.send_whatsapp_text",
            new_callable=AsyncMock,
        ):
            await TenantWebhookRouter.handle(
                tenant_context=other_ctx,
                sender_phone="6281200000222",
                incoming_text="halo",
                phone_number_id="8888888888888888",
                contact_name="Budi",
                raw_msg={"id": "wamid.PR63D_OTHER", "type": "text", "text": {"body": "halo"}},
                trace=WebhookExecutionTrace("wamid.PR63D_OTHER", "8888888888888888", "6281200000222", "halo"),
            )
        spy_process.assert_not_called()

    # 4. Webchat (unified_conversation_service.py) remains fail-closed in Guard 3
    with patch.dict(os.environ, _make_pr63_prod_env(), clear=False), patch(
        "app.services.unified_conversation_service.onboarding_service.get_tenant_details_by_slug",
        return_value={
            "tenant": {
                "id": DUMMY_OB_UUID,
                "slug": "onlineboost",
                "name": "OnlineBoost",
                "metadata": ob_meta,
            }
        },
    ), patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_xendit_wc:
        wc_res = await unified_conversation_engine.process_chat(
            tenant_slug="onlineboost",
            message="mau bayar qris sekarang",
            sender_id="6281200000222",
            sender_name="Budi",
            channel="webchat",
        )
        assert wc_res["success"] is False
        assert wc_res["error_code"] == "XENDIT_FIRST_PARTY_NOT_AUTHORIZED"
        mock_xendit_wc.assert_not_called()


# =============================================================================
# MICRO-PR #64 ACCEPTANCE TESTS — OPSI 1 XENDITADAPTER PRODUCTION ROUTING
# =============================================================================

def _make_order_tracking_conn(executed_sqls: list[tuple[str, object]]):
    class _TrackConn:
        def cursor(self, **kwargs):
            cur = MagicMock()

            def _exec(sql, params=None):
                executed_sqls.append((" ".join(str(sql).split()), params))
                cur.rowcount = 1

            cur.execute.side_effect = _exec
            cur.__enter__.return_value = cur
            cur.__exit__.return_value = False
            return cur

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    return _TrackConn


@pytest.mark.asyncio
async def test_pr64_01_production_uses_xendit_adapter_bound_single_qr_call_no_legacy():
    """PR #64 #1: APP_ENV=production + BOONTRACK_DEPLOYMENT_ENV=production -> 1x XenditAdapter /qr_codes, 0 legacy."""
    from types import SimpleNamespace

    fake_qr = "00020101021254062985005802ID5909BoonTrack6304PR64"
    env = _make_pr63_prod_env()
    env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    executed: list[tuple[str, object]] = []
    http_calls: list[str] = []
    posted_payloads: list[dict] = []

    fake_http_resp = MagicMock()
    fake_http_resp.status_code = 201
    fake_http_resp.text = "{}"
    fake_http_resp.json.return_value = {
        "id": "qr_pr64_live_mock",
        "qr_string": fake_qr,
        "status": "ACTIVE",
        "amount": 299000,
    }

    async def _fake_post(self, url, *args, **kwargs):
        http_calls.append(str(url))
        posted_payloads.append(kwargs.get("json") or {})
        assert str(url).endswith("/qr_codes")
        assert "/v2/invoices" not in str(url)
        return fake_http_resp

    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=_make_valid_ob_tenant_metadata(),
    )
    raw_msg = _make_nfm_reply_msg("wamid.PR64_01")
    trace = WebhookExecutionTrace("wamid.PR64_01", ONLINEBOOST_PHONE_NUMBER_ID, "6281200000222", "")

    with patch.dict(os.environ, env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=_make_order_tracking_conn(executed),
    ), patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "httpx.AsyncClient.post",
        new=_fake_post,
    ), patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy, patch(
        "app.services.onlineboost_hybrid_router.generate_qris_png_bytes",
        return_value=b"\x89PNGFAKE",
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.IMG_PR64"}]},
    ) as mock_img, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ):
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281200000222",
            incoming_text="",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg=raw_msg,
            trace=trace,
        )

    assert res["status"] == "success"
    assert res["action"] == "GATEKEEPER_QRIS_ISSUED"
    assert res["total_amount"] == 299000
    assert "Rp 299.000" in res["reply"]
    assert "kode unik" not in res["reply"].lower()
    assert "diskon kode" not in res["reply"].lower()
    assert "potongan" not in res["reply"].lower()
    assert len(http_calls) == 1
    assert http_calls[0].endswith("/qr_codes")
    assert "/v2/invoices" not in http_calls[0]
    assert posted_payloads[0]["amount"] == 299000
    mock_legacy.assert_not_called()
    mock_img.assert_awaited_once()
    assert "Rp 299.000" in mock_img.call_args.kwargs["caption"]
    assert "kode unik" not in mock_img.call_args.kwargs["caption"].lower()
    inserts = [(s, p) for s, p in executed if s.upper().startswith("INSERT INTO ORDERS")]
    updates = [(s, p) for s, p in executed if s.upper().startswith("UPDATE ORDERS")]
    assert len(inserts) == 1
    assert inserts[0][1][4] == 299000
    ins_meta = json.loads(inserts[0][1][8])
    assert ins_meta["base_amount"] == 299000
    assert ins_meta["unique_code"] == 0
    assert ins_meta["unique_code_system"] == "NONE"
    assert len(updates) == 1
    upd_meta = json.loads(updates[0][1][1])
    assert upd_meta["canonical_tenant_id"] == DUMMY_OB_UUID
    assert upd_meta["credential_profile_id"] == DUMMY_OB_PROFILE_ID
    assert upd_meta["payment_stage"] == "QRIS_ISSUED"
    assert upd_meta["unique_code"] == 0
    assert upd_meta["unique_code_system"] == "NONE"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("app_env", "deploy_env"),
    [
        ("production", "staging"),
        ("staging", "production"),
    ],
)
async def test_pr64_02_production_marker_mismatch_fails_closed_marks_order_failed(app_env, deploy_env):
    """PR #64 #2: APP_ENV vs BOONTRACK_DEPLOYMENT_ENV mismatch fails closed, marks order FAILED, 0 calls."""
    from types import SimpleNamespace

    env = _make_valid_allowlist_env()
    env["APP_ENV"] = app_env
    env["BOONTRACK_DEPLOYMENT_ENV"] = deploy_env
    env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    allowlist_cfg = json.loads(env["BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON"])
    allowlist_cfg["environment"] = deploy_env
    env["BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON"] = json.dumps(allowlist_cfg)
    prof_env = "production" if deploy_env == "production" else "sandbox"
    prof = SimpleNamespace(**{**_make_valid_credential_profile().__dict__, "environment": prof_env})
    executed: list[tuple[str, object]] = []

    with patch.dict(os.environ, env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=_make_order_tracking_conn(executed),
    ), patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
    ) as mock_img:
        gk = await onlineboost_hybrid_router.execute_deterministic_gatekeeper(
            phone="6281200002222",
            name="Budi",
            email="budi@example.com",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=prof,
        )

    assert gk["status"] == "QRIS_GENERATION_FAILED"
    assert gk["error_code"] == "PRODUCTION_ENV_MARKER_MISMATCH"
    assert gk["order_id"] is None
    assert gk["qris_payload"] == ""
    mock_adapter_cls.assert_not_called()
    mock_legacy.assert_not_called()
    mock_img.assert_not_called()
    updates = [(s, p) for s, p in executed if s.upper().startswith("UPDATE ORDERS")]
    assert len(updates) == 1
    assert updates[0][1][0] == "FAILED"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "xnd_development_dummy_not_prod",
        "test_fallback_mock_key",
    ],
)
async def test_pr64_03_invalid_or_missing_prod_key_fails_closed_no_mock_fallback(bad_key):
    """PR #64 #3: Empty or non-production XENDIT_SECRET_KEY in production fails closed (0 provider call, FAILED)."""
    env = _make_pr63_prod_env()
    env["XENDIT_SECRET_KEY"] = bad_key
    executed: list[tuple[str, object]] = []

    with patch.dict(os.environ, env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=_make_order_tracking_conn(executed),
    ), patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
    ) as mock_img:
        gk = await onlineboost_hybrid_router.execute_deterministic_gatekeeper(
            phone="6281200002222",
            name="Budi",
            email="budi@example.com",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=_make_valid_credential_profile(),
        )

    assert gk["status"] == "QRIS_GENERATION_FAILED"
    assert gk["error_code"] == "XENDIT_PRODUCTION_KEY_INVALID"
    assert gk["order_id"] is None
    mock_adapter_cls.assert_not_called()
    mock_legacy.assert_not_called()
    mock_img.assert_not_called()
    updates = [(s, p) for s, p in executed if s.upper().startswith("UPDATE ORDERS")]
    assert len(updates) == 1
    assert updates[0][1][0] == "FAILED"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["missing", "inactive", "wrong_env", "tenant_mismatch"])
async def test_pr64_04_05_invalid_profile_or_tenant_mismatch_in_production_fails_closed(case):
    """PR #64 #4 & #5: Invalid credential profile or tenant mismatch -> 0 XenditAdapter call, 0 legacy, 0 QRIS."""
    from types import SimpleNamespace

    env = _make_pr63_prod_env()
    env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    prof = None
    if case == "inactive":
        prof = SimpleNamespace(**{**_make_valid_credential_profile().__dict__, "profile_status": "INACTIVE"})
    elif case == "wrong_env":
        prof = SimpleNamespace(**{**_make_valid_credential_profile().__dict__, "environment": "sandbox"})
    elif case == "tenant_mismatch":
        prof = SimpleNamespace(
            **{
                **_make_valid_credential_profile().__dict__,
                "canonical_tenant_id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
            }
        )

    with patch.dict(os.environ, env, clear=False), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
    ) as mock_img:
        gk = await onlineboost_hybrid_router.execute_deterministic_gatekeeper(
            phone="6281200002222",
            name="Budi",
            email="budi@example.com",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=prof,
        )

    assert gk["status"] == "NOT_AUTHORIZED"
    assert gk["error_code"] == "XENDIT_FIRST_PARTY_NOT_AUTHORIZED"
    mock_adapter_cls.assert_not_called()
    mock_legacy.assert_not_called()
    mock_img.assert_not_called()


@pytest.mark.asyncio
async def test_pr64_06_non_whitelist_phone_production_zero_adapter_and_priority_reply():
    """PR #64 #6: Guard 4 blocks non-whitelist (...7168) before XenditAdapter init (0 order, 0 QRIS, WA sent)."""
    from types import SimpleNamespace

    env = _make_pr63_prod_env()
    env["XENDIT_SECRET_KEY"] = "xnd_production_dummy_test_only_not_real"
    tenant_ctx = SimpleNamespace(
        tenant_id=DUMMY_OB_UUID,
        slug="onlineboost",
        tenant_slug="onlineboost",
        name="OnlineBoost",
        tenant_name="OnlineBoost",
        metadata=_make_valid_ob_tenant_metadata(),
    )
    executed: list[tuple[str, object]] = []

    with patch.dict(os.environ, env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=_make_order_tracking_conn(executed),
    ), patch(
        "app.services.academy_service.persist_hold_registration_intent",
        return_value=(True, "memory", False),
    ), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
    ) as mock_legacy, patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_text",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.PR64_HOLD"}]},
    ) as mock_wa:
        res = await TenantWebhookRouter.handle(
            tenant_context=tenant_ctx,
            sender_phone="6281215567168",
            incoming_text="",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            contact_name="Budi",
            raw_msg=_make_nfm_reply_msg("wamid.PR64_06"),
            trace=WebhookExecutionTrace("wamid.PR64_06", ONLINEBOOST_PHONE_NUMBER_ID, "6281215567168", ""),
        )

    assert res["action"] == "GATEKEEPER_STRICT_HOLD"
    assert res["status"] == "strict_hold"
    assert res["order_id"] is None
    assert mock_wa.await_count == 1
    mock_adapter_cls.assert_not_called()
    mock_legacy.assert_not_called()
    assert not any("INSERT INTO ORDERS" in s.upper() for s, _ in executed)


@pytest.mark.asyncio
async def test_pr64_07_08_zero_in_memory_payment_intents_dependency_and_non_prod_legacy_path():
    """PR #64 #7 & #8: Production path adds 0 PAYMENT_INTENTS dependency; non-prod keeps legacy xendit_service."""
    from app.services.reconciliation_service import PAYMENT_INTENTS

    PAYMENT_INTENTS.clear()
    allowlist_cfg = {
        "schema_version": 1,
        "environment": "sandbox",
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
    non_prod_env = {
        "APP_ENV": "test",
        "BOONTRACK_DEPLOYMENT_ENV": "sandbox",
        "BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON": json.dumps(allowlist_cfg),
        "ENABLE_ACADEMY_DIRECT_CHECKOUT": "true",
        "ONLINEBOOST_PAYMENT_STRICT_HOLD": "false",
        "PILOT_INTERNAL_WHITELIST": "6281200002222",
    }
    from types import SimpleNamespace

    sandbox_prof = SimpleNamespace(**{**_make_valid_credential_profile().__dict__, "environment": "sandbox"})
    executed: list[tuple[str, object]] = []
    with patch.dict(os.environ, non_prod_env, clear=False), patch(
        "app.core.database.get_db_connection",
        side_effect=_make_order_tracking_conn(executed),
    ), patch(
        "app.services.onlineboost_hybrid_router.get_supabase",
        return_value=None,
    ), patch(
        "app.services.payment.gateway_xendit.XenditAdapter",
    ) as mock_adapter_cls, patch(
        "app.services.xendit_service.xendit_service.create_dynamic_qris",
        new_callable=AsyncMock,
        return_value={
            "qr_id": "qr_sandbox_legacy",
            "qr_string": "00020101021254062985005802ID5909BoonTrack6304SBOX",
            "invoice_url": "https://checkout.xendit.co/web/sandbox_legacy",
        },
    ) as mock_legacy, patch(
        "app.services.onlineboost_hybrid_router.generate_qris_png_bytes",
        return_value=b"\x89PNGFAKE",
    ), patch(
        "app.services.whatsapp.cloud_api.send_whatsapp_image",
        new_callable=AsyncMock,
        return_value={"messages": [{"id": "wamid.SBOX"}]},
    ), patch(
        "app.modules.tracking.capi_dispatcher.capi_dispatcher.dispatch_initiate_checkout",
        new_callable=AsyncMock,
    ):
        gk = await onlineboost_hybrid_router.execute_deterministic_gatekeeper(
            phone="6281200002222",
            name="Budi",
            email="budi@example.com",
            phone_number_id=ONLINEBOOST_PHONE_NUMBER_ID,
            checkout_purpose="ONLINEBOOST_FRONT_PAGE_BATCH1",
            resolved_canonical_tenant_id=DUMMY_OB_UUID,
            credential_profile=sandbox_prof,
        )

    assert gk["status"] == "GATEKEEPER_EXECUTED"
    assert gk["total_amount"] == 299000
    assert gk["downward_code"] == 0
    assert gk["unique_code"] == 0
    mock_adapter_cls.assert_not_called()
    mock_legacy.assert_awaited_once()
    assert mock_legacy.call_args.kwargs["amount"] == 299000
    assert len(PAYMENT_INTENTS) == 0
