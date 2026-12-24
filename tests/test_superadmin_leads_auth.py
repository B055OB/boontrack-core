"""Unit tests for server-authoritative SUPERADMIN JWT guard on onboarding leads routes.

Proves both FastAPI and aiohttp handlers enforce:
- Missing / invalid / expired / missing-sub token -> 401 (0 DB calls)
- Non-SUPERADMIN roles (OWNER, CS, MERCHANT, AFFILIATE_MANAGER, ADMIN) -> 403 (0 DB calls)
- Supabase user_metadata.role spoofing -> 403 (0 DB calls)
- Valid Core SUPERADMIN or Supabase app_metadata.role=SUPERADMIN -> 200
- POST /api/v1/tenant/onboard remains accessible for intake.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from aiohttp.test_utils import make_mocked_request
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.jwt_secret import encode_jwt_token_strict
from app.routes.tenant_onboard_routes import (
    aiohttp_get_superadmin_leads,
    aiohttp_update_lead_status,
    tenant_intake_router,
)


_SAMPLE_LEAD = {
    "id": "lead-001",
    "brand_name": "Kopi Maju",
    "industry": "F&B",
    "pic_name": "Budi",
    "whatsapp": "628123456789",
    "pain_points": "Manual chat",
    "desired_outcome": "Auto WA",
    "channels_config": {},
    "hardware_config": {},
    "feature_flags": {},
    "status": "PROSPECT_PILOT_REQUESTED",
    "created_at": "2026-12-24T00:00:00Z",
}


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(tenant_intake_router)
    return TestClient(app)


def _exp(minutes: int = 10) -> int:
    return int((datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp())


def _core_token(role: str | None = "SUPERADMIN", *, sub: str | None = "u-1", exp_minutes: int = 10) -> str:
    payload = {"exp": _exp(exp_minutes)}
    if sub is not None:
        payload["sub"] = sub
    if role is not None:
        payload["role"] = role
    return encode_jwt_token_strict(payload, realm="core")


def _supabase_token(*, app_role: str | None = None, user_role: str | None = None, sub: str = "u-supa") -> str:
    payload = {"sub": sub, "role": "authenticated", "exp": _exp(10)}
    if app_role is not None:
        payload["app_metadata"] = {"role": app_role}
    if user_role is not None:
        payload["user_metadata"] = {"role": user_role}
    return encode_jwt_token_strict(payload, realm="supabase")


def _mock_service() -> MagicMock:
    svc = MagicMock()
    svc.list_prospects.return_value = [_SAMPLE_LEAD]
    svc.update_status.return_value = {**_SAMPLE_LEAD, "status": "FOLLOWED_UP"}
    svc.create_prospect.return_value = _SAMPLE_LEAD
    return svc


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Basic abcdef"},
        {"Authorization": "Bearer not.a.valid.jwt"},
        {"Authorization": f"Bearer {_core_token('SUPERADMIN', exp_minutes=-5)}"},
        {"Authorization": f"Bearer {_core_token('SUPERADMIN', sub=None)}"},
    ],
)
def test_fastapi_leads_rejects_unauthenticated_401_zero_db_calls(headers):
    client = _make_client()
    svc = _mock_service()
    with patch("app.routes.tenant_onboard_routes.prospect_service", svc):
        r_get = client.get("/api/v1/superadmin/leads", headers=headers)
        r_patch = client.patch(
            "/api/v1/superadmin/leads/lead-001/status",
            json={"status": "FOLLOWED_UP"},
            headers=headers,
        )
    assert r_get.status_code == 401
    assert r_patch.status_code == 401
    svc.list_prospects.assert_not_called()
    svc.update_status.assert_not_called()


@pytest.mark.parametrize("role", ["OWNER", "CS", "MERCHANT", "AFFILIATE_MANAGER", "ADMIN", ""])
def test_fastapi_leads_rejects_non_superadmin_403_zero_db_calls(role):
    client = _make_client()
    svc = _mock_service()
    headers = {"Authorization": f"Bearer {_core_token(role)}"}
    with patch("app.routes.tenant_onboard_routes.prospect_service", svc):
        r_get = client.get("/api/v1/superadmin/leads", headers=headers)
        r_patch = client.patch(
            "/api/v1/superadmin/leads/lead-001/status",
            json={"status": "FOLLOWED_UP"},
            headers=headers,
        )
    assert r_get.status_code == 403
    assert r_patch.status_code == 403
    svc.list_prospects.assert_not_called()
    svc.update_status.assert_not_called()


def test_fastapi_leads_rejects_supabase_user_metadata_role_spoof():
    client = _make_client()
    svc = _mock_service()
    spoof_tok = _supabase_token(app_role="OWNER", user_role="SUPERADMIN")
    headers = {"Authorization": f"Bearer {spoof_tok}"}
    with patch("app.routes.tenant_onboard_routes.prospect_service", svc):
        r_get = client.get("/api/v1/superadmin/leads", headers=headers)
        r_patch = client.patch(
            "/api/v1/superadmin/leads/lead-001/status",
            json={"status": "FOLLOWED_UP"},
            headers=headers,
        )
    assert r_get.status_code == 403
    assert r_patch.status_code == 403
    svc.list_prospects.assert_not_called()
    svc.update_status.assert_not_called()


def test_fastapi_leads_allows_valid_core_and_supabase_superadmin_200():
    client = _make_client()
    for token in (
        _core_token("SUPERADMIN"),
        _supabase_token(app_role="SUPERADMIN"),
    ):
        svc = _mock_service()
        headers = {"Authorization": f"Bearer {token}"}
        with patch("app.routes.tenant_onboard_routes.prospect_service", svc):
            r_get = client.get("/api/v1/superadmin/leads", headers=headers)
            r_patch = client.patch(
                "/api/v1/superadmin/leads/lead-001/status",
                json={"status": "FOLLOWED_UP"},
                headers=headers,
            )
        assert r_get.status_code == 200
        assert r_get.json()["count"] == 1
        assert r_patch.status_code == 200
        assert r_patch.json()["data"]["status"] == "FOLLOWED_UP"
        svc.list_prospects.assert_called_once()
        svc.update_status.assert_called_once_with("lead-001", "FOLLOWED_UP")


def test_fastapi_onboard_intake_remains_public():
    client = _make_client()
    svc = _mock_service()
    payload = {
        "brand_name": "Kopi Maju",
        "industry": "F&B",
        "pic_name": "Budi",
        "whatsapp": "08123456789",
        "pain_points": "Manual chat",
        "desired_outcome": "Auto WA",
        "channels": {"whatsapp": True, "telegram": False, "discord": False},
        "hardware": {"none": True, "printer": False, "doorlock": False, "nfc": False},
    }
    with patch("app.routes.tenant_onboard_routes.prospect_service", svc), patch(
        "app.routes.tenant_onboard_routes.dispatch_meta_lead_event"
    ):
        res = client.post("/api/v1/tenant/onboard", json=payload)
    assert res.status_code == 201
    svc.create_prospect.assert_called_once()


def test_aiohttp_leads_handlers_enforce_401_403_200():
    svc = _mock_service()
    with patch("app.routes.tenant_onboard_routes.prospect_service", svc):
        # 401 without token
        r1 = asyncio.run(aiohttp_get_superadmin_leads(make_mocked_request("GET", "/api/v1/superadmin/leads")))
        r2 = asyncio.run(
            aiohttp_update_lead_status(
                make_mocked_request("PATCH", "/api/v1/superadmin/leads/lead-001/status", match_info={"lead_id": "lead-001"})
            )
        )
        assert r1.status == 401
        assert r2.status == 401
        svc.list_prospects.assert_not_called()
        svc.update_status.assert_not_called()

        # 403 non-SUPERADMIN
        bad_headers = {"Authorization": f"Bearer {_core_token('CS')}"}
        r3 = asyncio.run(
            aiohttp_get_superadmin_leads(
                make_mocked_request("GET", "/api/v1/superadmin/leads", headers=bad_headers)
            )
        )
        r4 = asyncio.run(
            aiohttp_update_lead_status(
                make_mocked_request(
                    "PATCH",
                    "/api/v1/superadmin/leads/lead-001/status",
                    headers=bad_headers,
                    match_info={"lead_id": "lead-001"},
                )
            )
        )
        assert r3.status == 403
        assert r4.status == 403
        svc.list_prospects.assert_not_called()
        svc.update_status.assert_not_called()

        # 200 valid SUPERADMIN
        ok_headers = {"Authorization": f"Bearer {_core_token('SUPERADMIN')}"}
        r5 = asyncio.run(
            aiohttp_get_superadmin_leads(
                make_mocked_request("GET", "/api/v1/superadmin/leads", headers=ok_headers)
            )
        )
        assert r5.status == 200
        svc.list_prospects.assert_called_once()
