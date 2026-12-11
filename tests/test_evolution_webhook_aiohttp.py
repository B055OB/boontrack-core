import asyncio
import os
import sys
import unittest
from unittest.mock import patch, AsyncMock
from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, unittest_run_loop

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from app.routes.whatsapp_gateway_routes import (
    process_evolution_webhook_payload,
    register_whatsapp_gateway_routes,
)

class TestEvolutionWebhookIntegration(AioHTTPTestCase):
    async def get_application(self):
        app = web.Application()
        register_whatsapp_gateway_routes(app)
        return app

    def test_routes_registered(self):
        registered_paths = [r.get_info().get("path") or r.get_info().get("formatter") for r in self.app.router.routes()]
        print("Registered routes in aiohttp:", registered_paths)
        self.assertIn("/api/v1/whatsapp/webhook/evolution/{tenant_slug}", registered_paths)
        self.assertIn("/api/v1/whatsapp/webhook/evolution", registered_paths)
        self.assertIn("/api/v1/whatsapp/evolution/webhook", registered_paths)
        self.assertIn("/api/v1/whatsapp/inbound-process", registered_paths)

    @unittest_run_loop
    async def test_self_message_filtered(self):
        payload = {
            "event": "messages.upsert",
            "instance": "tenant_kurastorenkrw",
            "data": {
                "key": {
                    "remoteJid": "628123456789@s.whatsapp.net",
                    "fromMe": True
                },
                "message": {
                    "conversation": "Pesan dari bot sendiri"
                }
            }
        }
        with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=None):
            res = await process_evolution_webhook_payload(payload)
        self.assertEqual(res.get("status"), "ignored")
        self.assertEqual(res.get("reason"), "SECURITY_UNMAPPED_WHATSAPP_INSTANCE")

    @unittest_run_loop
    async def test_group_message_filtered(self):
        payload = {
            "event": "messages.upsert",
            "instance": "tenant_kurastorenkrw",
            "data": {
                "key": {
                    "remoteJid": "1203630248292839@g.us",
                    "fromMe": False
                },
                "message": {
                    "conversation": "Pesan di grup"
                }
            }
        }
        with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=None):
            res = await process_evolution_webhook_payload(payload)
        self.assertEqual(res.get("status"), "ignored")
        self.assertEqual(res.get("reason"), "SECURITY_UNMAPPED_WHATSAPP_INSTANCE")

    @unittest_run_loop
    async def test_broadcast_message_filtered(self):
        payload = {
            "event": "messages.upsert",
            "instance": "tenant_kurastorenkrw",
            "data": {
                "key": {
                    "remoteJid": "status@broadcast",
                    "fromMe": False
                },
                "message": {
                    "conversation": "Status update"
                }
            }
        }
        with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=None):
            res = await process_evolution_webhook_payload(payload)
        self.assertEqual(res.get("status"), "ignored")
        self.assertEqual(res.get("reason"), "SECURITY_UNMAPPED_WHATSAPP_INSTANCE")

    @unittest_run_loop
    async def test_valid_inbound_customer_message(self):
        payload = {
            "event": "messages.upsert",
            "instance": "tenant_kurastorenkrw",
            "data": {
                "key": {
                    "remoteJid": "628123456789@s.whatsapp.net",
                    "fromMe": False,
                    "id": "MSG123456"
                },
                "pushName": "Budi Hartono",
                "message": {
                    "conversation": "Halo admin, berapa biaya jasa cuci toren?"
                }
            }
        }

        with patch("app.routes.whatsapp_gateway_routes.get_connection_by_instance", return_value=None), \
             patch("httpx.AsyncClient.post", new_callable=AsyncMock) as mock_post, \
             patch.dict(os.environ, {"EVOLUTION_WEBHOOK_SECRET": "test-aiohttp-webhook-secret"}):
            mock_post.return_value.status_code = 200
            mock_post.return_value.text = '{"success": true}'

            # B07: Core aiohttp Evolution webhook consumer is retired (410 Gone; Inbox is Single Canonical Ingress)
            resp = await self.client.post(
                "/api/v1/whatsapp/webhook/evolution/kurastorenkrw",
                json=payload,
                headers={"x-evolution-webhook-secret": "test-aiohttp-webhook-secret"},
            )
            self.assertEqual(resp.status, 410)
            data = await resp.json()
            self.assertEqual(data.get("status"), "retired")
            self.assertEqual(data.get("code"), "EVOLUTION_WEBHOOK_RETIRED_USE_INBOX_CANONICAL")
            self.assertFalse(mock_post.called)

if __name__ == "__main__":
    unittest.main()
