"""
app/services/whatsapp/evolution.py
--------------------------------------
Evolution API v2 adapter (Growth Plan - QR & Pairing Code).
"""
import asyncio
import os
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any, Tuple

import httpx

from app.services.whatsapp.credentials import normalize_phone_number
from app.services.whatsapp.evolution_security import (
    NON_WABA_CREDENTIAL_REF,
    NON_WABA_QR_TTL_SECONDS,
    get_canonical_evolution_instance_name,
    has_valid_non_waba_consent,
    is_valid_tenant_uuid,
    is_whatsapp_non_waba_enabled,
    resolve_canonical_evolution_webhook_config,
    resolve_canonical_tenant_record,
    sanitize_connection_metadata,
    validate_tenant_entitlement_for_evolution,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

from app.core.security.test_isolation_guard import (
    is_strict_test_guard_active,
    safe_load_dotenv,
)

safe_load_dotenv()

EVOLUTION_BASE_URL = (
    os.getenv("EVOLUTION_API_URL")
    or os.getenv("WA_GATEWAY_BASE_URL")
    or ("" if is_strict_test_guard_active() else "https://evolution-api-production-abb7.up.railway.app")
).rstrip("/")

EVOLUTION_API_KEY = (
    os.getenv("EVOLUTION_API_KEY")
    or os.getenv("AUTHENTICATION_API_KEY")
    or os.getenv("WA_GATEWAY_INTERNAL_API_KEY")
)

if not EVOLUTION_API_KEY:
    raise RuntimeError("EVOLUTION_API_KEY environment variable is missing")


def get_evolution_headers() -> Dict[str, str]:
    return {
        "apikey": EVOLUTION_API_KEY,
        "Content-Type": "application/json"
    }


def clean_evolution_base64_qr(raw_base64: Optional[str]) -> Optional[str]:
    """
    Membersihkan dan menormalisasi string base64 QR Code dari Evolution API v2:
    - Menghilangkan prefix dobel seperti 'data:image/png;base64,data:image/png;base64,...'
    - Memastikan format valid data URL 'data:image/png;base64,...' tanpa dobel prefix.
    """
    if not raw_base64 or not isinstance(raw_base64, str):
        return None
    val = raw_base64.strip()
    if not val:
        return None

    # Hapus nested/duplicate prefix data:image jika sudah ada
    while val.startswith("data:image"):
        comma_idx = val.find(",")
        if comma_idx != -1:
            rest = val[comma_idx + 1:].strip()
            if rest.startswith("data:image"):
                val = rest
            else:
                break
        else:
            break

    if not val.startswith("data:image"):
        val = f"data:image/png;base64,{val}"
    return val


def _reserve_pending_qr_before_create(
    sb: Any,
    *,
    verified_tenant_id: str,
    verified_tenant_slug: str,
    instance_name: str,
) -> Tuple[bool, Optional[str], Optional[str]]:
    # B02: Persist PENDING_QR reservation in DB strictly BEFORE POST /instance/create.
    if sb is None:
        return False, None, "SUPABASE_UNAVAILABLE"
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    qr_expires_iso = (now_dt + timedelta(seconds=NON_WABA_QR_TTL_SECONDS)).isoformat()
    try:
        res = sb.table("whatsapp_connections").upsert(
            {
                "tenant_id": verified_tenant_id,
                "tenant_slug": verified_tenant_slug,
                "instance_name": instance_name,
                "provider": "EVOLUTION",
                "channel_type": "BAILEYS",
                "ownership_domain": "TENANT",
                "credential_ref": NON_WABA_CREDENTIAL_REF,
                "status": "PENDING_QR",
                "is_connected": False,
                "connected_at": None,
                "qr_expires_at": qr_expires_iso,
                "cleanup_lease_until": None,
                "cleanup_lease_owner": None,
                "metadata": sanitize_connection_metadata(
                    {
                        "mode": "DEDICATED",
                        "instance_name": instance_name,
                        "tenant_slug": verified_tenant_slug,
                        "provider": "EVOLUTION",
                        "credential_ref": NON_WABA_CREDENTIAL_REF,
                    }
                ),
                "updated_at": now_iso,
            },
            on_conflict="instance_name",
        ).execute()
        if getattr(res, "error", None):
            return False, None, str(res.error)
        return True, qr_expires_iso, None
    except Exception as exc:
        return False, None, str(exc)


async def get_evolution_session_status_readonly(
    tenant_slug: str = "",
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    # B06: Strictly READ-ONLY Evolution session status check (ZERO DB writes, ZERO provider mutations).
    lookup_identifier = (tenant_id or tenant_slug or "").strip().lower()
    if not lookup_identifier:
        return {"success": False, "status_code": 400, "error": "tenant_slug or tenant_id is required"}

    try:
        from app.services.whatsapp_service import get_supabase

        sb = get_supabase()
    except Exception:
        sb = None

    tenant_record = resolve_canonical_tenant_record(lookup_identifier, supabase_client=sb)
    if not tenant_record or not is_valid_tenant_uuid(str(tenant_record.get("id") or "")):
        return {
            "success": False,
            "status_code": 403,
            "code": "INVALID_TENANT_UUID",
            "error": f"Tenant '{lookup_identifier}' tidak ditemukan atau tidak memiliki tenant_id UUID yang valid.",
        }

    verified_tenant_id = str(tenant_record["id"]).strip().lower()
    verified_tenant_slug = str(tenant_record.get("slug") or tenant_slug or verified_tenant_id).strip().lower()

    if not is_whatsapp_non_waba_enabled():
        return {
            "success": False,
            "status_code": 503,
            "status": "COMING_SOON",
            "code": "FEATURE_COMING_SOON",
            "disconnect_reason": "FEATURE_COMING_SOON",
            "tenant_id": verified_tenant_id,
            "tenant_slug": verified_tenant_slug,
            "error": "Fitur WhatsApp Connect (Non-WABA QR) masih berstatus Coming Soon dan dikunci oleh server.",
        }

    entitled, ent_code, ent_msg = validate_tenant_entitlement_for_evolution(
        tenant_record,
        supabase_client=sb,
    )
    if not entitled:
        return {
            "success": False,
            "status_code": 403,
            "code": ent_code,
            "tenant_id": verified_tenant_id,
            "tenant_slug": verified_tenant_slug,
            "error": ent_msg,
        }

    instance_name = get_canonical_evolution_instance_name(verified_tenant_id)
    existing_conn: Optional[Dict[str, Any]] = None
    try:
        if sb:
            db_res = (
                sb.table("whatsapp_connections")
                .select("id, instance_name, status, is_connected, phone_number, qr_expires_at, connected_at")
                .eq("tenant_id", verified_tenant_id)
                .eq("provider", "EVOLUTION")
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if db_res.data and len(db_res.data) > 0:
                existing_conn = db_res.data[0]
                registered_name = existing_conn.get("instance_name")
                if registered_name and str(registered_name).startswith("bt_"):
                    instance_name = str(registered_name)
    except Exception as db_err:
        logger.debug(f"[Evolution Readonly] DB lookup note: {db_err}")

    live_state = None
    live_phone = None
    if EVOLUTION_BASE_URL:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                state_res = await client.get(
                    f"{EVOLUTION_BASE_URL}/instance/connectionState/{instance_name}",
                    headers=get_evolution_headers(),
                )
                if state_res.status_code == 200:
                    data = state_res.json()
                    live_state = str(
                        (data.get("instance") or {}).get("state") or data.get("state") or ""
                    ).lower()
                    owner = (data.get("instance") or {}).get("ownerJid") or data.get("ownerJid") or ""
                    if owner:
                        live_phone = owner.split("@")[0] if "@" in owner else owner
        except Exception as state_err:
            logger.debug(f"[Evolution Readonly] connectionState note: {state_err}")

    if live_state in ("open", "connected"):
        resolved_phone = live_phone or (existing_conn or {}).get("phone_number")
        return {
            "success": True,
            "status": "CONNECTED",
            "connected": True,
            "is_connected": True,
            "read_only": True,
            "provider": "EVOLUTION",
            "mode": "DEDICATED",
            "instance_name": instance_name,
            "tenant_id": verified_tenant_id,
            "tenant_slug": verified_tenant_slug,
            "phone_number": resolved_phone,
            "connected_phone": resolved_phone,
            "qr_expires_at": None,
            "base64": None,
            "code": None,
            "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
        }

    db_status = str((existing_conn or {}).get("status") or "DISCONNECTED")
    db_connected = bool((existing_conn or {}).get("is_connected")) or db_status.upper() in ("CONNECTED", "OPEN")
    return {
        "success": True,
        "status": "CONNECTED" if db_connected else db_status,
        "connected": db_connected,
        "is_connected": db_connected,
        "read_only": True,
        "provider": "EVOLUTION",
        "mode": "DEDICATED",
        "instance_name": instance_name,
        "tenant_id": verified_tenant_id,
        "tenant_slug": verified_tenant_slug,
        "phone_number": (existing_conn or {}).get("phone_number"),
        "connected_phone": (existing_conn or {}).get("phone_number"),
        "qr_expires_at": (existing_conn or {}).get("qr_expires_at"),
        "base64": None,
        "code": None,
        "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
    }


async def _configure_and_verify_evolution_webhook(
    client: Any,
    *,
    instance_name: str,
    headers: Dict[str, str],
    canonical_webhook_cfg: Dict[str, Any],
) -> Tuple[bool, str, str]:
    # B03: Fail-closed webhook setup + mandatory read-back verification BEFORE returning QR.
    import hmac as _hmac

    expected_url = str(canonical_webhook_cfg.get("url") or "").strip().rstrip("/")
    expected_secret = str(
        (canonical_webhook_cfg.get("headers") or {}).get("x-evolution-webhook-secret") or ""
    ).strip()
    required_events = {str(ev).strip().upper() for ev in (canonical_webhook_cfg.get("events") or [])}

    try:
        set_res = await client.post(
            f"{EVOLUTION_BASE_URL}/webhook/set/{instance_name}",
            headers=headers,
            json={"webhook": canonical_webhook_cfg},
        )
    except Exception as set_exc:
        logger.error(f"[B03 WEBHOOK SETUP ERROR] /webhook/set/{instance_name} exception: {set_exc}")
        return False, "WEBHOOK_SETUP_FAILED", f"Gagal mengonfigurasi webhook Evolution: {set_exc}"

    set_status = int(getattr(set_res, "status_code", 0) or 0)
    if set_status not in (200, 201):
        logger.error(f"[B03 WEBHOOK SETUP FAILED] /webhook/set/{instance_name} returned HTTP {set_status}")
        return False, "WEBHOOK_SETUP_FAILED", f"Evolution /webhook/set mengembalikan HTTP {set_status}."

    try:
        find_res = await client.get(
            f"{EVOLUTION_BASE_URL}/webhook/find/{instance_name}",
            headers=headers,
        )
    except Exception as find_exc:
        logger.error(f"[B03 WEBHOOK READBACK ERROR] /webhook/find/{instance_name} exception: {find_exc}")
        return False, "WEBHOOK_READBACK_FAILED", f"Gagal melakukan read-back webhook Evolution: {find_exc}"

    find_status = int(getattr(find_res, "status_code", 0) or 0)
    if find_status != 200:
        logger.error(f"[B03 WEBHOOK READBACK FAILED] /webhook/find/{instance_name} returned HTTP {find_status}")
        return False, "WEBHOOK_READBACK_FAILED", f"Evolution /webhook/find mengembalikan HTTP {find_status}."

    try:
        raw_find = find_res.json()
    except Exception as json_exc:
        return False, "WEBHOOK_READBACK_FAILED", f"Respons read-back webhook bukan JSON valid: {json_exc}"

    wh_obj = raw_find.get("webhook") if isinstance(raw_find, dict) and isinstance(raw_find.get("webhook"), dict) else raw_find
    if not isinstance(wh_obj, dict):
        return False, "WEBHOOK_READBACK_MISMATCH", "Konfigurasi webhook hasil read-back tidak ditemukan."

    if wh_obj.get("enabled") is False:
        return False, "WEBHOOK_READBACK_MISMATCH", "Webhook Evolution berstatus disabled pada read-back."

    actual_url = str(wh_obj.get("url") or "").strip().rstrip("/")
    if not actual_url or actual_url != expected_url:
        return (
            False,
            "WEBHOOK_READBACK_MISMATCH",
            f"URL webhook read-back tidak cocok (expected '{expected_url}', got '{actual_url}').",
        )

    actual_events_raw = wh_obj.get("events") or []
    actual_events = {str(ev).strip().upper() for ev in actual_events_raw} if isinstance(actual_events_raw, list) else set()
    if not required_events.issubset(actual_events):
        return (
            False,
            "WEBHOOK_READBACK_MISMATCH",
            f"Daftar event webhook read-back tidak lengkap (missing: {sorted(required_events - actual_events)}).",
        )

    actual_headers_raw = wh_obj.get("headers") if isinstance(wh_obj.get("headers"), dict) else {}
    actual_secret = ""
    for hk, hv in actual_headers_raw.items():
        if str(hk).strip().lower() == "x-evolution-webhook-secret":
            actual_secret = str(hv or "").strip()
            break

    if not actual_secret or not _hmac.compare_digest(actual_secret.encode("utf-8"), expected_secret.encode("utf-8")):
        return (
            False,
            "WEBHOOK_READBACK_MISMATCH",
            "Header secret x-evolution-webhook-secret pada read-back tidak cocok (fail-closed).",
        )

    return True, "VERIFIED", "Evolution webhook setup & read-back verified."


async def get_or_create_evolution_session(
    tenant_slug: str = "",
    tenant_id: Optional[str] = None,
    force_refresh: bool = False,
) -> Dict[str, Any]:
    """Lifecycle-aware, fail-closed Evolution session provisioning & status helper.

    Enforces in sequence:
    (a) Valid canonical tenant_id UUID verified against database
    (b) Server-side release gate WHATSAPP_NON_WABA_ENABLED === 'true' (else 503 FEATURE_COMING_SOON)
    (c) Active whatsapp_engine entitlement
    (d) Explicit consent record before idempotent POST /instance/create (`PENDING_QR`, 5m TTL)
    """
    lookup_identifier = (tenant_id or tenant_slug or "").strip().lower()
    if not lookup_identifier:
        return {"success": False, "status_code": 400, "error": "tenant_slug or tenant_id is required"}

    try:
        from app.services.whatsapp_service import get_supabase

        sb = get_supabase()
    except Exception:
        sb = None

    # (a) Authoritative tenant UUID resolution
    tenant_record = resolve_canonical_tenant_record(lookup_identifier, supabase_client=sb)
    if not tenant_record or not is_valid_tenant_uuid(str(tenant_record.get("id") or "")):
        return {
            "success": False,
            "status_code": 403,
            "code": "INVALID_TENANT_UUID",
            "error": f"Tenant '{lookup_identifier}' tidak ditemukan atau tidak memiliki tenant_id UUID yang valid.",
        }

    verified_tenant_id = str(tenant_record["id"]).strip().lower()
    verified_tenant_slug = str(tenant_record.get("slug") or tenant_slug or verified_tenant_id).strip().lower()

    # (b) Explicit server-side release gate
    if not is_whatsapp_non_waba_enabled():
        return {
            "success": False,
            "status_code": 503,
            "status": "COMING_SOON",
            "code": "FEATURE_COMING_SOON",
            "disconnect_reason": "FEATURE_COMING_SOON",
            "tenant_id": verified_tenant_id,
            "tenant_slug": verified_tenant_slug,
            "error": "Fitur WhatsApp Connect (Non-WABA QR) masih berstatus Coming Soon dan dikunci oleh server.",
        }

    # (c) Active entitlement validation
    entitled, ent_code, ent_msg = validate_tenant_entitlement_for_evolution(
        tenant_record,
        supabase_client=sb,
    )
    if not entitled:
        return {
            "success": False,
            "status_code": 403,
            "code": ent_code,
            "tenant_id": verified_tenant_id,
            "tenant_slug": verified_tenant_slug,
            "error": ent_msg,
        }

    # Canonical instance naming (`bt_<tenant_uuid>`) & tenant-scoped DB lookup
    instance_name = get_canonical_evolution_instance_name(verified_tenant_id)
    existing_conn: Optional[Dict[str, Any]] = None
    try:
        if sb:
            db_res = (
                sb.table("whatsapp_connections")
                .select("id, instance_name, status, is_connected, connected_at, consent_version, consent_accepted_at, metadata")
                .eq("tenant_id", verified_tenant_id)
                .eq("provider", "EVOLUTION")
                .order("created_at", desc=True)
                .limit(1)
                .execute()
            )
            if db_res.data and len(db_res.data) > 0:
                existing_conn = db_res.data[0]
                registered_name = existing_conn.get("instance_name")
                if registered_name and str(registered_name).startswith("bt_"):
                    instance_name = str(registered_name)
    except Exception as db_lookup_err:
        logger.debug(f"[Evolution API] Lookup whatsapp_connections note: {db_lookup_err}")

    headers = get_evolution_headers()

    async with httpx.AsyncClient(timeout=25.0) as client:
        try:
            if force_refresh:
                try:
                    await client.delete(
                        f"{EVOLUTION_BASE_URL}/instance/logout/{instance_name}",
                        headers=headers,
                    )
                except Exception as logout_err:
                    logger.debug(f"[Evolution API] Force logout note on {instance_name}: {logout_err}")

            status_res = await client.get(
                f"{EVOLUTION_BASE_URL}/instance/connectionState/{instance_name}",
                headers=headers,
            )

            if status_res.status_code == 200:
                data = status_res.json()
                state = (data.get("instance", {}).get("state") or data.get("state") or "").lower()

                if state == "open":
                    owner = data.get("instance", {}).get("ownerJid") or data.get("ownerJid") or ""
                    phone_number = owner.split("@")[0] if "@" in owner else owner

                    if not phone_number:
                        try:
                            fetch_res = await client.get(
                                f"{EVOLUTION_BASE_URL}/instance/fetchInstances?instanceName={instance_name}",
                                headers=headers,
                            )
                            if fetch_res.status_code == 200:
                                fetch_data = fetch_res.json()
                                items = fetch_data if isinstance(fetch_data, list) else [fetch_data]
                                for item in items:
                                    name = item.get("name") or (item.get("instance") or {}).get("instanceName")
                                    if str(name).lower() == instance_name.lower():
                                        owner_candidate = item.get("ownerJid") or (item.get("instance") or {}).get("ownerJid") or item.get("number")
                                        if owner_candidate:
                                            owner = str(owner_candidate)
                                            phone_number = owner.split("@")[0] if "@" in owner else owner
                                            break
                        except Exception as fetch_err:
                            logger.debug(f"[Evolution API] fetchInstances phone lookup note: {fetch_err}")

                    if not phone_number:
                        meta = tenant_record.get("metadata") or {}
                        meta_phone = meta.get("whatsapp_number") or meta.get("wa_number") or meta.get("whatsapp") or meta.get("phone")
                        if meta_phone:
                            phone_number = str(meta_phone).strip()

                    now_iso = datetime.now(timezone.utc).isoformat()
                    try:
                        if sb:
                            sb.table("whatsapp_connections").upsert({
                                "tenant_id": verified_tenant_id,
                                "tenant_slug": verified_tenant_slug,
                                "instance_name": instance_name,
                                "provider": "EVOLUTION",
                                "channel_type": "BAILEYS",
                                "status": "CONNECTED",
                                "ownership_domain": "TENANT",
                                "credential_ref": NON_WABA_CREDENTIAL_REF,
                                "is_connected": True,
                                "connected_at": (existing_conn or {}).get("connected_at") or now_iso,
                                "qr_expires_at": None,
                                "cleanup_lease_until": None,
                                "cleanup_lease_owner": None,
                                "phone_number": phone_number or None,
                                "metadata": sanitize_connection_metadata({
                                    "mode": "DEDICATED",
                                    "instance_name": instance_name,
                                    "tenant_slug": verified_tenant_slug,
                                    "provider": "EVOLUTION",
                                    "credential_ref": NON_WABA_CREDENTIAL_REF,
                                    "phone_number": phone_number or None,
                                }),
                                "updated_at": now_iso,
                            }, on_conflict="instance_name").execute()
                    except Exception as upsert_err:
                        logger.warning(f"[Evolution API] Upsert whatsapp_connections open note: {upsert_err}")

                    return {
                        "success": True,
                        "status": "CONNECTED",
                        "connected": True,
                        "is_connected": True,
                        "provider": "EVOLUTION",
                        "mode": "DEDICATED",
                        "instance_name": instance_name,
                        "tenant_id": verified_tenant_id,
                        "tenant_slug": verified_tenant_slug,
                        "phone_number": phone_number or None,
                        "connected_phone": phone_number or None,
                        "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
                    }
                elif state in ("close", "refused", "disconnected"):
                    logger.info(f"[Evolution API] Instance {instance_name} berstatus '{state}'. Memulai restart socket...")
                    try:
                        await client.post(f"{EVOLUTION_BASE_URL}/instance/restart/{instance_name}", headers=headers)
                        await asyncio.sleep(1.5)
                    except Exception as restart_err:
                        logger.warning(f"[Evolution API] Restart note on {instance_name}: {restart_err}")

            # (d) Mandatory explicit consent + B03 webhook config + B02 reservation-first PENDING_QR BEFORE /instance/create
            webhook_ok, webhook_code, webhook_err, canonical_webhook_cfg = resolve_canonical_evolution_webhook_config(
                instance_name
            )
            if status_res.status_code in (404, 400):
                if not has_valid_non_waba_consent(verified_tenant_id, supabase_client=sb):
                    return {
                        "success": False,
                        "status_code": 403,
                        "code": "CONSENT_REQUIRED",
                        "tenant_id": verified_tenant_id,
                        "tenant_slug": verified_tenant_slug,
                        "error": "Persetujuan eksplisit risiko WhatsApp Non-WABA QR wajib disetujui sebelum membuat instance.",
                    }

                if not webhook_ok or not canonical_webhook_cfg:
                    return {
                        "success": False,
                        "status_code": 503,
                        "status": "DEGRADED",
                        "code": webhook_code,
                        "disconnect_reason": webhook_code,
                        "tenant_id": verified_tenant_id,
                        "tenant_slug": verified_tenant_slug,
                        "error": webhook_err,
                    }

                reserved_ok, _, reserve_err = _reserve_pending_qr_before_create(
                    sb,
                    verified_tenant_id=verified_tenant_id,
                    verified_tenant_slug=verified_tenant_slug,
                    instance_name=instance_name,
                )
                if not reserved_ok:
                    return {
                        "success": False,
                        "status_code": 503,
                        "status": "DEGRADED",
                        "code": "RESERVATION_FAILED",
                        "disconnect_reason": "RESERVATION_FAILED",
                        "tenant_id": verified_tenant_id,
                        "tenant_slug": verified_tenant_slug,
                        "error": f"Gagal mencadangkan PENDING_QR di database sebelum /instance/create: {reserve_err}",
                    }

                create_payload = {
                    "instanceName": instance_name,
                    "qrcode": True,
                    "integration": "WHATSAPP-BAILEYS",
                    "clientName": "BoonTrack Engine",
                    "browser": ["BoonTrack Engine", "Chrome", "1.0.0"],
                    "browserName": "BoonTrack Engine",
                    "webhook": canonical_webhook_cfg,
                }
                create_res = await client.post(
                    f"{EVOLUTION_BASE_URL}/instance/create",
                    headers=headers,
                    json=create_payload,
                )
                if getattr(create_res, "status_code", 201) not in (200, 201, 409):
                    return {
                        "success": False,
                        "status_code": 502,
                        "status": "DEGRADED",
                        "code": "INSTANCE_CREATE_FAILED",
                        "disconnect_reason": "INSTANCE_CREATE_FAILED",
                        "tenant_id": verified_tenant_id,
                        "tenant_slug": verified_tenant_slug,
                        "error": f"Evolution /instance/create gagal ({getattr(create_res, 'status_code', 'unknown')}).",
                    }
                await asyncio.sleep(1.0)

            # B03: Webhook configuration & read-back verification is MANDATORY (fail-closed) BEFORE returning QR
            if not webhook_ok or not canonical_webhook_cfg:
                return {
                    "success": False,
                    "status_code": 503,
                    "status": "DEGRADED",
                    "code": webhook_code,
                    "disconnect_reason": webhook_code,
                    "tenant_id": verified_tenant_id,
                    "tenant_slug": verified_tenant_slug,
                    "error": webhook_err,
                }

            wh_verified, wh_ver_code, wh_ver_err = await _configure_and_verify_evolution_webhook(
                client,
                instance_name=instance_name,
                headers=headers,
                canonical_webhook_cfg=canonical_webhook_cfg,
            )
            if not wh_verified:
                return {
                    "success": False,
                    "status_code": 503,
                    "status": "DEGRADED",
                    "code": wh_ver_code,
                    "disconnect_reason": wh_ver_code,
                    "tenant_id": verified_tenant_id,
                    "tenant_slug": verified_tenant_slug,
                    "error": wh_ver_err,
                }

            qr_res = await client.get(
                f"{EVOLUTION_BASE_URL}/instance/connect/{instance_name}",
                headers=headers,
            )

            if qr_res.status_code not in (200, 201) or (
                qr_res.status_code in (200, 201)
                and not (qr_res.json().get("base64") or (qr_res.json().get("qrcode") or {}).get("base64"))
                and not (qr_res.json().get("code") or (qr_res.json().get("qrcode") or {}).get("code"))
            ):
                logger.info(f"[Evolution API] Connect untuk {instance_name} perlu disegarkan (status {qr_res.status_code}). Melakukan restart socket...")
                try:
                    await client.post(f"{EVOLUTION_BASE_URL}/instance/restart/{instance_name}", headers=headers)
                    await asyncio.sleep(1.5)
                    qr_res = await client.get(
                        f"{EVOLUTION_BASE_URL}/instance/connect/{instance_name}",
                        headers=headers,
                    )
                except Exception as restart_err:
                    logger.warning(f"[Evolution API] Retry connect error on {instance_name}: {restart_err}")

            if qr_res.status_code in (200, 201):
                qr_data = qr_res.json()
                qr_raw = qr_data.get("code") or (qr_data.get("qrcode") or {}).get("code") or qr_data.get("pairingCode")
                qr_base64 = qr_data.get("base64") or (qr_data.get("qrcode") or {}).get("base64") or qr_data.get("qr_image")
                clean_b64 = clean_evolution_base64_qr(qr_base64)
                now_dt = datetime.now(timezone.utc)
                now_iso = now_dt.isoformat()
                qr_expires_iso = (now_dt + timedelta(seconds=NON_WABA_QR_TTL_SECONDS)).isoformat()

                try:
                    if sb:
                        sb.table("whatsapp_connections").upsert({
                            "tenant_id": verified_tenant_id,
                            "tenant_slug": verified_tenant_slug,
                            "instance_name": instance_name,
                            "provider": "EVOLUTION",
                            "channel_type": "BAILEYS",
                            "ownership_domain": "TENANT",
                            "credential_ref": NON_WABA_CREDENTIAL_REF,
                            "status": "PENDING_QR",
                            "is_connected": False,
                            "connected_at": None,
                            "qr_expires_at": qr_expires_iso,
                            "metadata": sanitize_connection_metadata({
                                "mode": "DEDICATED",
                                "instance_name": instance_name,
                                "tenant_slug": verified_tenant_slug,
                                "provider": "EVOLUTION",
                                "credential_ref": NON_WABA_CREDENTIAL_REF,
                            }),
                            "updated_at": now_iso,
                        }, on_conflict="instance_name").execute()
                except Exception as upsert_err:
                    logger.debug(f"[Evolution API] Upsert whatsapp_connections PENDING_QR note: {upsert_err}")

                return {
                    "success": True,
                    "status": "PENDING_QR",
                    "provider": "EVOLUTION",
                    "mode": "DEDICATED",
                    "instance_name": instance_name,
                    "tenant_id": verified_tenant_id,
                    "tenant_slug": verified_tenant_slug,
                    "qr_expires_at": qr_expires_iso,
                    "code": qr_raw,
                    "qr_raw": qr_raw,
                    "base64": clean_b64,
                    "qr_image": clean_b64,
                    "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
                }

            return {
                "success": False,
                "status": "DEGRADED",
                "disconnect_reason": "GATEWAY_SESSION_PENDING",
                "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
            }

        except Exception as e:
            logger.error(f"[Evolution API Handshake Error] {e}")
            return {
                "success": False,
                "status": "DEGRADED",
                "disconnect_reason": "GATEWAY_UNREACHABLE",
                "capabilities": {"qr_pairing": True, "pairing_code": True, "multi_agent": False},
            }


def is_valid_whatsapp_pairing_code(code_candidate: Any) -> bool:
    """
    Validasi resmi pairing code WhatsApp:
    - Panjang maksimal 12 karakter (biasanya 8 karakter alfanumerik, misal ABCD-1234).
    - TIDAK mengandung '@', '=', ',', ';', '/', atau karakter QR raw lainnya.
    - Mengandung tepat 8 karakter alfanumerik saat tanda strip/spasi dihapus.
    """
    if not code_candidate or not isinstance(code_candidate, str):
        return False
    candidate = code_candidate.strip()
    if "@" in candidate or "=" in candidate or "," in candidate or ";" in candidate or len(candidate) > 12:
        return False
    alphanumeric = "".join(c for c in candidate if c.isalnum()).upper()
    return len(alphanumeric) == 8


def format_whatsapp_pairing_code(raw_code: str) -> str:
    """Format kode pairing resmi WhatsApp ke pola 4-4 (XXXX-XXXX)."""
    alphanumeric = "".join(c for c in raw_code if c.isalnum()).upper()
    if len(alphanumeric) == 8:
        return f"{alphanumeric[:4]}-{alphanumeric[4:]}"
    return raw_code.strip()


async def request_evolution_pairing_code(
    tenant_slug: str,
    phone: str,
    tenant_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Meminta pairing code 8-digit resmi dengan tenant UUID, release gate, entitlement, dan consent check."""
    lookup_identifier = (tenant_id or tenant_slug or "").strip().lower()
    if not lookup_identifier:
        return {"success": False, "status_code": 400, "error": "tenant_slug or tenant_id is required"}

    try:
        from app.services.whatsapp_service import get_supabase

        sb = get_supabase()
    except Exception:
        sb = None

    tenant_record = resolve_canonical_tenant_record(lookup_identifier, supabase_client=sb)
    if not tenant_record or not is_valid_tenant_uuid(str(tenant_record.get("id") or "")):
        return {
            "success": False,
            "status_code": 403,
            "code": "INVALID_TENANT_UUID",
            "error": "Tenant UUID tidak terverifikasi.",
        }

    verified_tenant_id = str(tenant_record["id"]).strip().lower()
    clean_tenant = str(tenant_record.get("slug") or tenant_slug or verified_tenant_id).strip().lower()

    if not is_whatsapp_non_waba_enabled():
        return {
            "success": False,
            "status_code": 503,
            "code": "FEATURE_COMING_SOON",
            "status": "COMING_SOON",
            "error": "Fitur WhatsApp Connect (Non-WABA) masih berstatus Coming Soon.",
        }

    entitled, ent_code, ent_msg = validate_tenant_entitlement_for_evolution(
        tenant_record, supabase_client=sb
    )
    if not entitled:
        return {"success": False, "status_code": 403, "code": ent_code, "error": ent_msg}

    clean_phone = normalize_phone_number(phone)
    if not clean_phone or len(clean_phone) < 9:
        return {
            "success": False,
            "status_code": 400,
            "error": "Nomor WhatsApp tidak valid. Masukkan nomor dengan format internasional (awali 62, contoh: 628123456789).",
            "detail": "Nomor WhatsApp kosong atau tidak memenuhi standar E.164.",
        }

    instance_name = get_canonical_evolution_instance_name(verified_tenant_id)
    headers = get_evolution_headers()

    async with httpx.AsyncClient(timeout=25.0) as client:
        try:
            status_res = await client.get(
                f"{EVOLUTION_BASE_URL}/instance/connectionState/{instance_name}",
                headers=headers,
            )

            if status_res.status_code in (404, 400):
                if not has_valid_non_waba_consent(verified_tenant_id, supabase_client=sb):
                    return {
                        "success": False,
                        "status_code": 403,
                        "code": "CONSENT_REQUIRED",
                        "error": "Persetujuan eksplisit risiko WhatsApp Non-WABA QR wajib disetujui terlebih dahulu.",
                    }
                wh_ok, wh_code, wh_err, wh_cfg = resolve_canonical_evolution_webhook_config(instance_name)
                if not wh_ok or not wh_cfg:
                    return {
                        "success": False,
                        "status_code": 503,
                        "code": wh_code,
                        "error": wh_err,
                    }
                res_ok, _, res_err = _reserve_pending_qr_before_create(
                    sb,
                    verified_tenant_id=verified_tenant_id,
                    verified_tenant_slug=clean_tenant,
                    instance_name=instance_name,
                )
                if not res_ok:
                    return {
                        "success": False,
                        "status_code": 503,
                        "code": "RESERVATION_FAILED",
                        "error": f"Gagal mencadangkan PENDING_QR sebelum /instance/create: {res_err}",
                    }
                create_payload = {
                    "instanceName": instance_name,
                    "number": clean_phone,
                    "qrcode": True,
                    "integration": "WHATSAPP-BAILEYS",
                    "clientName": "BoonTrack Engine",
                    "browser": ["BoonTrack Engine", "Chrome", "1.0.0"],
                    "browserName": "BoonTrack Engine",
                    "webhook": wh_cfg,
                }
                create_res = await client.post(
                    f"{EVOLUTION_BASE_URL}/instance/create",
                    headers=headers,
                    json=create_payload,
                )
                logger.info(f"[Evolution API] POST /instance/create status={create_res.status_code}")
                await asyncio.sleep(1.5)
            elif status_res.status_code == 200:
                data = status_res.json()
                state = (data.get("instance", {}).get("state") or data.get("state") or "").lower()
                if state == "open":
                    owner = data.get("instance", {}).get("ownerJid") or ""
                    phone_number = owner.split("@")[0] if "@" in owner else owner
                    return {
                        "success": False,
                        "error": f"WhatsApp pada instance '{instance_name}' sudah terhubung aktif (nomor: {phone_number}).",
                        "detail": "Instance already authenticated and open.",
                        "status": "CONNECTED"
                    }
                elif state in ("close", "refused", "disconnected"):
                    logger.info(f"[Evolution API] Instance {instance_name} berstatus '{state}' (gagal taut sebelumnya). Memulai restart socket...")
                    try:
                        await client.post(f"{EVOLUTION_BASE_URL}/instance/restart/{instance_name}", headers=headers)
                        await asyncio.sleep(1.5)
                    except Exception as restart_err:
                        logger.warning(f"[Evolution API] Restart note on {instance_name}: {restart_err}")
        except Exception as check_err:
            logger.warning(f"[Evolution API] Error saat memeriksa instance {instance_name}: {check_err}")

        # B03: Enforce webhook setup & read-back verification BEFORE requesting pairing code
        pair_wh_ok, pair_wh_code, pair_wh_err, pair_wh_cfg = resolve_canonical_evolution_webhook_config(instance_name)
        if not pair_wh_ok or not pair_wh_cfg:
            return {"success": False, "status_code": 503, "code": pair_wh_code, "error": pair_wh_err}
        pair_ver_ok, pair_ver_code, pair_ver_err = await _configure_and_verify_evolution_webhook(
            client,
            instance_name=instance_name,
            headers=headers,
            canonical_webhook_cfg=pair_wh_cfg,
        )
        if not pair_ver_ok:
            return {"success": False, "status_code": 503, "code": pair_ver_code, "error": pair_ver_err}

        # 2. Panggil GET /instance/connect/{instance}?number={clean_phone}
        connect_url = f"{EVOLUTION_BASE_URL}/instance/connect/{instance_name}?number={clean_phone}"
        logger.info(f"[Evolution API] Meminta pairing code ke {connect_url}...")

        try:
            conn_res = await client.get(connect_url, headers=headers)
            res_data = conn_res.json() if conn_res.status_code in (200, 201) else {}
            if "base64" in res_data and res_data.get("base64"):
                res_data["base64"] = clean_evolution_base64_qr(res_data.get("base64"))
            raw_pairing = res_data.get("pairingCode")

            # Jika pairingCode belum terbit, trigger restart socket instance lalu ambil ulang pairing code
            if not raw_pairing:
                try:
                    await client.post(f"{EVOLUTION_BASE_URL}/instance/restart/{instance_name}", headers=headers)
                    await asyncio.sleep(1.5)
                    retry_res = await client.get(connect_url, headers=headers)
                    if retry_res.status_code in (200, 201):
                        res_data = retry_res.json()
                        if "base64" in res_data and res_data.get("base64"):
                            res_data["base64"] = clean_evolution_base64_qr(res_data.get("base64"))
                        raw_pairing = res_data.get("pairingCode")
                except Exception as restart_err:
                    logger.debug(f"[Evolution API] Restart note: {restart_err}")

            if raw_pairing and is_valid_whatsapp_pairing_code(str(raw_pairing)):
                code_formatted = format_whatsapp_pairing_code(str(raw_pairing))
                logger.info(f"[Evolution API] Berhasil menerima pairing code resmi: {code_formatted}")
                return {
                    "success": True,
                    "pairing_code": code_formatted,
                    "raw_code": str(raw_pairing),
                    "tenant_slug": clean_tenant,
                    "instance": instance_name,
                    "phone": clean_phone,
                    "message": f"Kode pairing resmi diterima dari BoonTrack Gateway: {code_formatted}"
                }
            elif conn_res.status_code not in (200, 201):
                err_text = conn_res.text
                logger.error(f"[Evolution API Error] Connect failed ({conn_res.status_code}): {err_text}")
                return {
                    "success": False,
                    "error": f"BoonTrack Gateway Error ({conn_res.status_code}): {err_text[:200]}",
                    "detail": err_text,
                    "status_code": conn_res.status_code
                }
            else:
                # Tanpa fake fallback!
                logger.warning(f"[Evolution API] Respons tidak memuat pairingCode valid: {res_data}")
                return {
                    "success": False,
                    "error": "BoonTrack Gateway belum menerbitkan kode pairing 8-digit resmi. Pastikan nomor HP aktif dan muat ulang sesi.",
                    "detail": res_data,
                    "status_code": 502
                }
        except Exception as conn_err:
            logger.error(f"[Evolution API Connection Error] {conn_err}")
            return {
                "success": False,
                "error": f"Tidak dapat terhubung ke server BoonTrack Gateway: {str(conn_err)}",
                "detail": str(conn_err),
                "status_code": 502
            }


# ---------------------------------------------------------------------------
# Outgoing Message Helpers (Interactive List & Buttons for APP_SHOP_V1)
# ---------------------------------------------------------------------------

def normalize_evolution_instance(instance: str) -> str:
    inst = str(instance or "").strip()
    if inst.lower() in ("app_shop_v1", "app_shop", "app-shop-v1", "app-shop", "boon"):
        return "boontrack-app-shop"
    return inst or "boontrack-app-shop"


async def send_evolution_list(
    number: str,
    title: str,
    description: str,
    button_text: str,
    sections: list,
    instance_name: str = "boontrack-app-shop",
    footer_text: str = "BoonTrack Official",
) -> Dict[str, Any]:
    """Sends an Interactive List message via Evolution API v2 (/message/sendList/{instance})."""
    actual_instance = normalize_evolution_instance(instance_name)
    clean_num = normalize_phone_number(number) or number
    headers = get_evolution_headers()
    payload = {
        "number": clean_num,
        "title": title,
        "description": description,
        "buttonText": button_text,
        "footerText": footer_text,
        "sections": sections,
    }
    url = f"{EVOLUTION_BASE_URL}/message/sendList/{actual_instance}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code in (200, 201):
                return {"success": True, "data": res.json()}
            logger.warning(f"[Evolution API sendList] Failed ({res.status_code}): {res.text}")
            return {"success": False, "error": res.text, "status_code": res.status_code}
        except Exception as e:
            logger.error(f"[Evolution API sendList Error] {e}")
            return {"success": False, "error": str(e)}


async def send_evolution_buttons(
    number: str,
    title: str,
    description: str,
    buttons: list,
    instance_name: str = "boontrack-app-shop",
    footer: str = "BoonTrack Official",
) -> Dict[str, Any]:
    """Sends an Interactive Buttons message via Evolution API v2 (/message/sendButtons/{instance})."""
    actual_instance = normalize_evolution_instance(instance_name)
    clean_num = normalize_phone_number(number) or number
    headers = get_evolution_headers()
    payload = {
        "number": clean_num,
        "title": title,
        "description": description,
        "footer": footer,
        "buttons": buttons,
    }
    url = f"{EVOLUTION_BASE_URL}/message/sendButtons/{actual_instance}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code in (200, 201):
                return {"success": True, "data": res.json()}
            logger.warning(f"[Evolution API sendButtons] Failed ({res.status_code}): {res.text}")
            return {"success": False, "error": res.text, "status_code": res.status_code}
        except Exception as e:
            logger.error(f"[Evolution API sendButtons Error] {e}")
            return {"success": False, "error": str(e)}


async def send_evolution_app_shop_catalog(
    number: str,
    instance_name: str = "boontrack-app-shop"
) -> Dict[str, Any]:
    """Helper to send internal package catalog for APP_SHOP_V1 via interactive List message."""
    actual_instance = normalize_evolution_instance(instance_name)
    sections = [
        {
            "title": "📦 PILIHAN PAKET BOONTRACK SHOP",
            "rows": [
                {
                    "title": "Paket Checkout Lite",
                    "description": "Rp 59.000/bln - Single page checkout, QRIS 0% fee",
                    "rowId": "pkg_checkout_lite"
                },
                {
                    "title": "Paket Starter",
                    "description": "Rp 199.000/bln - Multi-ekspedisi, katalog & bot WA",
                    "rowId": "pkg_starter"
                },
                {
                    "title": "Paket Pro Scale",
                    "description": "Rp 299.000/bln - Meta & TikTok CAPI + 2 CS Seats",
                    "rowId": "pkg_pro_scale"
                },
                {
                    "title": "Paket Enterprise",
                    "description": "Rp 499.000/bln - WABA resmi, broadcast, unlimited seats",
                    "rowId": "pkg_enterprise"
                },
            ]
        }
    ]
    return await send_evolution_list(
        number=number,
        title="🛍️ Katalog Paket Resmi BoonTrack Shop",
        description="Pilih paket langganan yang paling tepat untuk mengakselerasi penjualan tokomu:",
        button_text="Lihat Paket",
        sections=sections,
        instance_name=actual_instance,
        footer_text="BoonTrack Shop V1 • Closed Economic Loop"
    )


async def send_evolution_media(
    number: str,
    media_url: str,
    caption: str = "",
    media_type: str = "image",
    mimetype: Optional[str] = None,
    file_name: str = "qris_dinamis.png",
    instance_name: str = "boontrack-app-shop",
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Sends a media message (e.g. Dynamic QRIS PNG) via Evolution API v2 (/message/sendMedia/{instance})."""
    actual_instance = normalize_evolution_instance(instance_name)
    clean_num = normalize_phone_number(number) or number
    headers = get_evolution_headers()

    clean_media = str(media_url or "").strip()
    is_png = "quickchart.io" in clean_media.lower() or ".png" in clean_media.lower() or "qrserver" in clean_media.lower()
    media_ext = ".png" if is_png else (".webp" if ".webp" in clean_media.lower() else ".jpg")
    resolved_mime = mimetype or ("image/png" if is_png else ("image/webp" if media_ext == ".webp" else "image/jpeg"))

    outbound_opts = options or {"delay": 1200, "presence": "composing"}

    payload: Dict[str, Any] = {
        "number": clean_num,
        "mediatype": media_type or "image",
        "mimetype": resolved_mime,
        "caption": caption or "",
        "media": clean_media,
        "fileName": file_name or f"qris_dinamis{media_ext}",
        "options": outbound_opts,
    }

    url = f"{EVOLUTION_BASE_URL}/message/sendMedia/{actual_instance}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code in (200, 201):
                return {"success": True, "data": res.json(), "status_code": res.status_code}
            logger.warning(f"[Evolution API sendMedia] Failed ({res.status_code}) on instance '{actual_instance}': {res.text}")
            return {"success": False, "error": res.text, "status_code": res.status_code}
        except Exception as e:
            logger.error(f"[Evolution API sendMedia Error] on instance '{actual_instance}': {e}")
            return {"success": False, "error": str(e)}


async def get_base64_from_media_message(
    instance_name: str,
    message_payload: Dict[str, Any],
    convert_to_mp4: bool = False,
) -> Optional[str]:
    """
    Mengunduh representasi Base64 dari media WhatsApp (gambar/dokumen/audio) via Evolution API v2:
    Endpoint: POST /chat/getBase64FromMediaMessage/{instance}
    Payload: { "message": message_payload, "convertToMp4": false }
    Returns: string base64 dengan format data URL 'data:image/jpeg;base64,...' atau None jika gagal.
    """
    clean_instance = (instance_name or "").strip()
    if not clean_instance or not message_payload:
        return None

    # Normalisasi format payload pesan untuk Evolution API
    # Evolution API menerima: { "message": { "key": ..., "message": ... }, "convertToMp4": false }
    if isinstance(message_payload, dict) and "key" in message_payload and "message" in message_payload:
        msg_body = {
            "key": message_payload["key"],
            "message": message_payload["message"],
        }
    elif isinstance(message_payload, dict) and "key" in message_payload:
        msg_body = message_payload
    else:
        msg_body = message_payload

    headers = get_evolution_headers()
    url = f"{EVOLUTION_BASE_URL}/chat/getBase64FromMediaMessage/{clean_instance}"
    body = {
        "message": msg_body,
        "convertToMp4": convert_to_mp4,
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            res = await client.post(url, headers=headers, json=body)
            if res.status_code in (200, 201):
                res_data = res.json()
                b64 = (
                    res_data.get("base64")
                    or res_data.get("mediaBase64")
                    or res_data.get("media")
                    or (res_data.get("data") if isinstance(res_data.get("data"), str) else None)
                )
                if b64 and isinstance(b64, str):
                    b64 = b64.strip()
                    # Pastikan format data URL data:image/jpeg;base64,... jika belum ada prefix data:
                    if not b64.startswith("data:"):
                        mime = "image/jpeg"
                        if isinstance(message_payload, dict):
                            m_inner = message_payload.get("message", {}) if "message" in message_payload else message_payload
                            img_inner = m_inner.get("imageMessage", {}) if isinstance(m_inner, dict) else {}
                            if isinstance(img_inner, dict) and img_inner.get("mimetype"):
                                mime = img_inner["mimetype"]
                        b64 = f"data:{mime};base64,{b64}"
                    return b64
            else:
                logger.warning(
                    f"[Evolution Media] getBase64FromMediaMessage returned status {res.status_code} "
                    f"for instance '{clean_instance}': {res.text[:200]}"
                )
    except Exception as e:
        logger.warning(f"[Evolution Media Error] getBase64FromMediaMessage exception for '{clean_instance}': {e}")


async def send_evolution_text_message(
    number: str,
    text: str,
    instance_name: str = "boontrack-app-shop",
    options: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Sends a plain text message via Evolution API v2 (/message/sendText/{instance})."""
    actual_instance = normalize_evolution_instance(instance_name)
    clean_num = normalize_phone_number(number) or number
    headers = get_evolution_headers()
    outbound_opts = options or {"delay": 800, "presence": "composing", "linkPreview": False}
    payload = {
        "number": clean_num,
        "text": text,
        "textMessage": {"text": text},
        "options": outbound_opts,
    }
    url = f"{EVOLUTION_BASE_URL}/message/sendText/{actual_instance}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code in (200, 201):
                logger.info(f"[Evolution API sendText] Dispatched successfully to {clean_num} via {actual_instance} ({res.status_code})")
                return {"success": True, "data": res.json(), "status_code": res.status_code}
            logger.warning(f"[Evolution API sendText] Failed ({res.status_code}) on instance '{actual_instance}': {res.text}")
            return {"success": False, "error": res.text, "status_code": res.status_code}
        except Exception as e:
            logger.error(f"[Evolution API sendText Error] on instance '{actual_instance}': {e}")
            return {"success": False, "error": str(e)}
