"""tests/test_whatsapp_gateway_routes.py
Integration & Whitelabel Branding Tests for BoonTrack WhatsApp Engine routes.
"""

import pytest
from fastapi.testclient import TestClient
from unittest.mock import patch, AsyncMock
from app.main import app

client = TestClient(app)

_TEST_TENANT_UUID = "11111111-1111-4111-8111-111111111111"
_TEST_INTERNAL_SECRET = "test-internal-gateway-secret-min-32-chars"


def _auth_connect_env(monkeypatch, slug="onlineboost", tenant_uuid=_TEST_TENANT_UUID):
    monkeypatch.setenv("WHATSAPP_NON_WABA_ENABLED", "true")
    monkeypatch.setenv("INTERNAL_API_SECRET", _TEST_INTERNAL_SECRET)
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "test-evo-webhook-secret-123")
    return patch(
        "app.services.whatsapp.evolution_security.resolve_canonical_tenant_record",
        return_value={
            "id": tenant_uuid,
            "slug": slug,
            "tier": "PRO_SCALE",
            "status": "active",
            "metadata": {},
        },
    )


def test_growth_session_connect_whitelabel_message(monkeypatch):
    """Memverifikasi bahwa endpoint connect yang terotorisasi mengembalikan pesan resmi BoonTrack WhatsApp Engine tanpa menyebut pihak ketiga."""
    with _auth_connect_env(monkeypatch, slug="onlineboost"), patch(
        "app.services.whatsapp_service.get_or_create_evolution_session",
        new_callable=AsyncMock,
    ) as mock_evo:
        mock_evo.return_value = {
            "success": True,
            "provider": "EVOLUTION",
            "instance_name": f"bt_{_TEST_TENANT_UUID}",
            "base64": "fake_qr_b64",
            "code": "2@qr",
            "status": "PENDING_QR",
        }
        res = client.post(
            "/api/v1/whatsapp/sessions/onlineboost/connect",
            headers={"x-internal-secret": _TEST_INTERNAL_SECRET},
        )
        assert res.status_code == 200
        data = res.json()
        assert data["success"] is True
        assert "BoonTrack WhatsApp Engine" in data["message"]
        assert "baileys" not in data["message"].lower()


@pytest.mark.asyncio
async def test_inbound_process_whitelabel_channel():
    """Memverifikasi inbound process berhasil dan mencatat channel 'boontrack_whatsapp_engine'."""
    with patch("app.routes.whatsapp_gateway_routes.commerce_ai_engine.generate_commerce_response", new_callable=AsyncMock) as mock_ai, \
         patch("app.routes.whatsapp_gateway_routes.log_to_supabase_messages", new_callable=AsyncMock) as mock_log:
        
        mock_ai.return_value = "Halo dari toko! Ada yang bisa kami bantu?"
        
        payload = {
            "tenant_slug": "onlineboost",
            "sender_phone": "628123456789",
            "message_body": "Halo mau tanya produk",
            "sender_name": "Budi"
        }
        res = client.post("/api/v1/whatsapp/inbound-process", json=payload)
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "success"
        assert len(data["reply_text"]) > 0
        
        # Periksa channel logging yang dipanggil
        calls = mock_log.call_args_list
        assert len(calls) >= 1
        for call in calls:
            assert call.kwargs.get("channel") == "boontrack_whatsapp_engine"
            assert "baileys" not in call.kwargs.get("channel", "").lower()


@pytest.mark.asyncio
async def test_evolution_webhook_image_message_upload_r2(monkeypatch):
    """Memverifikasi bahwa webhook Evolution API dengan imageMessage (bersecret sah) mengupload media ke R2 dan menyertakan media_url."""
    import base64
    monkeypatch.setenv("EVOLUTION_WEBHOOK_SECRET", "test-evo-webhook-secret-123")
    dummy_bytes = b"fake_image_binary_content"
    dummy_b64 = base64.b64encode(dummy_bytes).decode("utf-8")
    expected_r2_url = "https://pub-cdf9b905df884053a60ef8bdb777d463.r2.dev/media/test12345.jpg"

    with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance") as mock_get_conn, \
         patch("app.routes.whatsapp_gateway_routes.upload_media_to_r2") as mock_r2, \
         patch("app.routes.whatsapp_gateway_routes.log_to_supabase_messages", new_callable=AsyncMock) as mock_log, \
         patch("app.routes.whatsapp_gateway_routes.process_inbound_message", new_callable=AsyncMock) as mock_process:

        mock_get_conn.return_value = {
            "tenant_id": "test-uuid-onlineboost",
            "tenant_slug": "onlineboost",
            "instance_name": "onlineboost",
            "mode": "DEDICATED",
            "channel_type": "DEDICATED",
            "phone_number": "6288226098088",
        }
        mock_r2.return_value = expected_r2_url
        mock_process.return_value = {"reply_text": "Terima kasih atas kiriman gambarnya!"}

        payload = {
            "event": "messages.upsert",
            "instance": "onlineboost",
            "data": {
                "key": {
                    "remoteJid": "628987654321@s.whatsapp.net",
                    "fromMe": False,
                    "id": "MSG_IMG_001"
                },
                "message": {
                    "imageMessage": {
                        "caption": "Bukti transfer",
                        "mimetype": "image/jpeg",
                        "base64": dummy_b64
                    }
                }
            }
        }

        from app.routes.whatsapp_gateway_routes import process_evolution_webhook_payload

        with patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_evo_send:
            mock_evo_send.return_value.status_code = 200
            # B07: HTTP webhook consumer on Core is retired (410 Gone); Inbox is Single Canonical Ingress
            http_res = client.post(
                "/api/v1/whatsapp/webhook/evolution/onlineboost",
                json=payload,
                headers={"x-evolution-webhook-secret": "test-evo-webhook-secret-123"},
            )
            assert http_res.status_code == 410
            assert http_res.json()["code"] == "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL"

            # Internal media pipeline helper remains unit-testable directly without exposing parallel HTTP consumer
            data = await process_evolution_webhook_payload(payload, "onlineboost")
            assert data["status"] == "success"
            assert data["media_url"] == expected_r2_url

            # Pastikan upload_media_to_r2 dipanggil dengan bytes yang di-decode
            mock_r2.assert_called_once()
            call_kwargs = mock_r2.call_args[1]
            assert call_kwargs["file_bytes"] == dummy_bytes
            assert "MSG_IMG_001" in call_kwargs["file_name"]

            # Pastikan log_to_supabase_messages dipanggil dengan parameter media_url untuk pesan user
            user_calls = [c for c in mock_log.call_args_list if c.kwargs.get("sender") == "user"]
            assert len(user_calls) >= 1
            log_kwargs = user_calls[0].kwargs
            assert log_kwargs["media_url"] == expected_r2_url
            assert log_kwargs["text"] == "Bukti transfer"
            assert log_kwargs["user_phone"] == "628987654321"


@pytest.mark.asyncio
async def test_connect_error_branch_no_name_error(monkeypatch):
    """
    P0 FIX VERIFICATION:
    Memastikan tidak ada NameError (clean_tenant -> resolved_tenant) saat socket Baileys/Evolution
    mengembalikan error terdegradasi atau melemparkan exception tak terduga (via POST, bukan GET force=true).
    """
    with _auth_connect_env(monkeypatch, slug="tenant_err"):
        # 1. Kasus respons terdegradasi (success=False)
        with patch("app.services.whatsapp_service.get_or_create_evolution_session", new_callable=AsyncMock) as mock_evo:
            mock_evo.return_value = {
                "success": False,
                "error": "Baileys socket disconnect 408",
                "disconnect_reason": "SOCKET_TIMEOUT"
            }
            res = client.post(
                "/api/v1/whatsapp/sessions/tenant_err/connect?force=true",
                headers={"x-internal-secret": _TEST_INTERNAL_SECRET},
            )
            assert res.status_code == 502
            data = res.json()
            assert data["success"] is False
            assert data["tenant_slug"] == "tenant_err"
            assert data["status"] == "DEGRADED"
            assert data["disconnect_reason"] == "SOCKET_TIMEOUT"

        # 2. Kasus Exception tak terduga dari network/socket
        with patch("app.services.whatsapp_service.get_or_create_evolution_session", new_callable=AsyncMock) as mock_evo_exc:
            mock_evo_exc.side_effect = ConnectionResetError("Connection reset by peer")
            res = client.post(
                "/api/v1/whatsapp/sessions/tenant_err/connect?force=true",
                headers={"x-internal-secret": _TEST_INTERNAL_SECRET},
            )
            assert res.status_code == 502
            data = res.json()
            assert data["success"] is False
            assert data["tenant_slug"] == "tenant_err"
            assert data["disconnect_reason"] == "GATEWAY_UNREACHABLE"
            assert "Connection reset by peer" in data["error"]


@pytest.mark.asyncio
async def test_canonical_and_alias_routes(monkeypatch):
    """
    Memverifikasi route kanonis dan aliases dengan otorisasi internal:
    - GET ?force=true ditolak 405 METHOD_NOT_ALLOWED
    - GET read-only dan POST ?force=true diizinkan untuk caller terautentikasi
    """
    from app.routes.whatsapp_gateway_routes import _LAST_CONNECT_CACHE
    _LAST_CONNECT_CACHE.clear()

    alias_uuid = "33333333-3333-4333-8333-333333333333"
    with _auth_connect_env(monkeypatch, slug="alias_tenant", tenant_uuid=alias_uuid), patch(
        "app.services.whatsapp_service.get_or_create_evolution_session",
        new_callable=AsyncMock,
    ) as mock_evo:
        mock_evo.return_value = {
            "success": True,
            "provider": "EVOLUTION",
            "instance_name": f"bt_{alias_uuid}",
            "base64": "fake_qr_base64",
            "code": "12345678",
            "status": "PENDING_QR",
            "message": "Sesi QR WhatsApp terhubung melalui BoonTrack WhatsApp Engine (BoonTrack Gateway)."
        }

        auth_headers = {"x-internal-secret": _TEST_INTERNAL_SECRET}

        # GET ?force=true must fail with 405
        res_get_force = client.get("/api/v1/whatsapp/sessions/alias_tenant/connect?force=true", headers=auth_headers)
        assert res_get_force.status_code == 405

        # Canonical GET (no force) -> strictly read-only, NEVER calls get_or_create_evolution_session
        with patch(
            "app.routes.whatsapp_gateway_routes.get_evolution_session_status_readonly",
            new_callable=AsyncMock,
            return_value={
                "success": True,
                "status": "DISCONNECTED",
                "read_only": True,
                "tenant_slug": "alias_tenant",
                "tenant_id": alias_uuid,
                "instance_name": f"bt_{alias_uuid}",
            },
        ) as mock_ro:
            res_canon_get = client.get("/api/v1/whatsapp/sessions/alias_tenant/connect", headers=auth_headers)
            assert res_canon_get.status_code == 200
            assert res_canon_get.json()["tenant_slug"] == "alias_tenant"
            assert res_canon_get.json()["read_only"] is True
            assert mock_ro.call_count == 1
            assert mock_evo.call_count == 0

        # Canonical POST
        res_canon_post = client.post("/api/v1/whatsapp/sessions/alias_tenant/connect?force=true", headers=auth_headers)
        assert res_canon_post.status_code == 200
        assert res_canon_post.json()["tenant_slug"] == "alias_tenant"

        # Legacy Alias POST without prefix
        res_legacy_post = client.post("/sessions/alias_tenant/connect?force=true", headers=auth_headers)
        assert res_legacy_post.status_code == 200
        assert res_legacy_post.json()["tenant_slug"] == "alias_tenant"

        # Scoped Alias POST
        res_scoped_post = client.post("/api/v1/whatsapp/connect?tenant_slug=alias_tenant&force=true", headers=auth_headers)
        assert res_scoped_post.status_code == 200
        assert res_scoped_post.json()["tenant_slug"] == "alias_tenant"

        # Legacy Root Alias POST
        res_root_post = client.post("/connect?tenant_slug=alias_tenant&force=true", headers=auth_headers)
        assert res_root_post.status_code == 200
        assert res_root_post.json()["tenant_slug"] == "alias_tenant"


@pytest.mark.asyncio
async def test_in_flight_lock_and_idempotency_cache(monkeypatch):
    """
    Memverifikasi locking & 15-second result caching:
    Dua request paralel/berurutan dalam kurun waktu 15 detik hanya memicu 1 kali pemanggilan
    ke underlying get_or_create_evolution_session.
    """
    from app.routes.whatsapp_gateway_routes import _LAST_CONNECT_CACHE
    _LAST_CONNECT_CACHE.pop("22222222-2222-4222-8222-222222222222", None)
    _LAST_CONNECT_CACHE.pop("idemp_tenant", None)

    idemp_uuid = "22222222-2222-4222-8222-222222222222"
    with _auth_connect_env(monkeypatch, slug="idemp_tenant", tenant_uuid=idemp_uuid), patch(
        "app.services.whatsapp_service.get_or_create_evolution_session",
        new_callable=AsyncMock,
    ) as mock_evo:
        mock_evo.return_value = {
            "success": True,
            "provider": "EVOLUTION",
            "instance_name": f"bt_{idemp_uuid}",
            "base64": "cached_qr_1",
            "code": "87654321",
            "status": "PENDING_QR",
        }

        auth_headers = {"x-internal-secret": _TEST_INTERNAL_SECRET}

        # Request 1 (POST miss cache)
        res1 = client.post("/api/v1/whatsapp/sessions/idemp_tenant/connect", headers=auth_headers)
        assert res1.status_code == 200
        assert res1.json()["base64"] == "cached_qr_1"

        # Request 2 (POST hit cache < 15s)
        res2 = client.post("/api/v1/whatsapp/sessions/idemp_tenant/connect", headers=auth_headers)
        assert res2.status_code == 200
        assert res2.json()["base64"] == "cached_qr_1"

        # Hanya dipanggil 1 kali ke gateway backend
        assert mock_evo.call_count == 1


def test_aiohttp_route_registration():
    """
    Memverifikasi bahwa register_whatsapp_gateway_routes mendaftarkan seluruh
    canonical path dan aliases ke aiohttp web.Application.
    """
    from aiohttp import web
    from app.routes.whatsapp_gateway_routes import register_whatsapp_gateway_routes

    app_aio = web.Application()
    register_whatsapp_gateway_routes(app_aio)

    registered_paths = {
        (r.method, r.resource.canonical)
        for r in app_aio.router.routes()
    }

    assert ("GET", "/api/v1/whatsapp/sessions/{tenant_slug}/connect") in registered_paths
    assert ("POST", "/api/v1/whatsapp/sessions/{tenant_slug}/connect") in registered_paths
    assert ("GET", "/api/v1/whatsapp/connect") in registered_paths
    assert ("POST", "/api/v1/whatsapp/connect") in registered_paths
    assert ("GET", "/sessions/{tenant_slug}/connect") in registered_paths
    assert ("POST", "/sessions/{tenant_slug}/connect") in registered_paths
    assert ("GET", "/connect") in registered_paths
    assert ("POST", "/connect") in registered_paths


def test_evolution_api_key_missing_raises_runtime_error(monkeypatch):
    """
    Memverifikasi validasi startup Evolution API:
    Jika secret EVOLUTION_API_KEY tidak ditemukan di env, modul wajib melempar
    RuntimeError('EVOLUTION_API_KEY environment variable is missing').
    """
    import importlib
    import dotenv

    # Hapus seluruh environment key Evolution
    monkeypatch.delenv("EVOLUTION_API_KEY", raising=False)
    monkeypatch.delenv("AUTHENTICATION_API_KEY", raising=False)
    monkeypatch.delenv("WA_GATEWAY_INTERNAL_API_KEY", raising=False)
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: None)

    import app.services.whatsapp.evolution as evo_mod

    with pytest.raises(RuntimeError, match="EVOLUTION_API_KEY environment variable is missing"):
        importlib.reload(evo_mod)

    # Kembalikan state dengan reload normal
    monkeypatch.setenv("EVOLUTION_API_KEY", "test_restore_key")
    importlib.reload(evo_mod)


@pytest.mark.asyncio
async def test_send_whatsapp_text_fail_closed_on_credential_resolution_error():
    """
    Memverifikasi fail-closed behavior send_whatsapp_text:
    Jika get_wa_credentials melempar CredentialResolutionError (misal tenant onlineboost tanpa koneksi unik),
    send_whatsapp_text menangkap exception tersebut, me-log error, dan return None tanpa melempar 500 / crashing.
    """
    from app.services.whatsapp.cloud_api import send_whatsapp_text
    from app.services.whatsapp.credentials import CredentialResolutionError

    with patch("app.services.whatsapp.cloud_api.get_wa_credentials", side_effect=CredentialResolutionError("No unique active WhatsApp connection for tenant 'onlineboost'")):
        result = await send_whatsapp_text(
            to_phone="628123456789",
            text="Halo testing",
            tenant_id="onlineboost",
        )
        assert result is None




