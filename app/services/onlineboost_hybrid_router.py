"""app/services/onlineboost_hybrid_router.py
-------------------------------------------
Single Hybrid Router for Official WABA OnlineBoost (6288226098088).

Replaces active runtime calls to legacy academy and CTWA state engines
specifically for the 'onlineboost' tenant path while preserving 100% of the
verified E2E chain:
  MAU (alumni_cpm_metode_rahasia_v1)
    -> WhatsApp Flow ID 2300801600652020 (no endpoint; name, email)
    -> nfm_reply (name, email)
    -> Create PENDING order Rp 299.000 (minus 3-digit downward unique code)
       + Xendit Dynamic QRIS image + alternate checkout link
    -> Xendit webhook PAID
    -> Single-use Telegram invite link (member_limit=1, 24h expiry, idempotent)

Security & Guardrail Invariants:
- Zero calls to legacy academy or CTWA state engines.
- Payment guards remain fail-closed:
    1) ENABLE_ACADEMY_DIRECT_CHECKOUT
    2) ONLINEBOOST_PAYMENT_STRICT_HOLD (+ pilot whitelist + durable hold intent)
    3) Xendit first-party allowlist (BOONTRACK_XENDIT_FIRST_PARTY_ALLOWLIST_JSON)
- Zero static QRIS fallback.
- Sensitive payment/settlement/activation/credential queries never hit LLM.
- Reads greeting_message, ai_knowledge, faqs, sales_policy, and auto_replies
  dynamically from tenants.metadata with clean Rp 299.000 SSOT defaults.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from app.modules.tracking.capi_dispatcher import capi_dispatcher
from app.services.auto_reply_service import match_auto_reply_rule
from app.services.ctwa_fulfillment_service import (
    format_idr,
    fulfill_onlineboost_ctwa_order,
)
from app.services.qris_generator import generate_qris_png_bytes
from app.services.whatsapp import cloud_api
from app.services.whatsapp_service import get_supabase, normalize_phone_number
from app.services.xendit_service import xendit_service
from app.utils.qris_generator import generate_unique_code

logger = logging.getLogger("ONLINEBOOST_HYBRID_ROUTER")

# ============================================================================
# SSOT CONSTANTS (25 DES 2026) — ONLINEBOOST FOUNDING BATCH 1
# ============================================================================

ONLINEBOOST_TENANT_SLUG: str = "onlineboost"
ONLINEBOOST_PHONE_NUMBER_ID: str = "1419090974617162"
ONLINEBOOST_WABA_DISPLAY_PHONE: str = "6288226098088"
ONLINEBOOST_BATCH1_NAME: str = "OnlineBoost Founding Batch 1"
ONLINEBOOST_BATCH1_PRICE_IDR: int = 299000
ONLINEBOOST_BATCH1_SKU: str = "OB-BATCH1-299K"
ONLINEBOOST_BATCH1_SLUG: str = "tiket-inkubasi-onlineboost-batch-1"
ONLINEBOOST_FLOW_ID: str = "2300801600652020"
ONLINEBOOST_FLOW_TOKEN: str = "onlineboost_batch1_299k_reg"
ONLINEBOOST_FLOW_CTA: str = "Daftar & Amankan Slot"
ONLINEBOOST_LANDING_PAGE_URL: str = (
    "https://onlineboost.boontrack.shop/p/tiket-inkubasi-onlineboost-batch-1"
)
ONLINEBOOST_TEMPLATE_SOURCE: str = "alumni_cpm_metode_rahasia_v1"

MAX_AI_SENTENCES: int = 3
MAX_AI_CHARS: int = 480

EMAIL_REGEX = re.compile(r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+")
FAST_TRACK_PATTERN = re.compile(
    r"Halo Admin, saya atas nama (.+?) \((.+?)\) sudah daftar kelas",
    re.IGNORECASE,
)

# Template & Flow Trigger Patterns (0 LLM tokens)
FLOW_TRIGGER_EXACT: Set[str] = {
    "mau",
    "saya mau",
    "mau daftar",
    "daftar",
    "daftar sekarang",
    "ikut kelas",
    "mau ikut",
}
FLOW_TRIGGER_REGEX = re.compile(
    r"(?i)(^\s*mau\s*[!.]*$|tertarik\s+ikut\s+kelas|saya\s+tertarik\s+ikut\s+kelas|"
    r"alumni_cpm_metode_rahasia_v1|amankan\s+slot\s+batch\s*1)"
)

QRIS_INTENT_KEYWORDS: Tuple[str, ...] = (
    "saya mau bayar via qris",
    "mau bayar via qris",
    "bayar via qris",
    "bayar qris",
    "mau bayar qris",
    "minta qris",
    "kirim qris",
    "transfer qris",
    "qris 299",
    "bayar lewat qris",
    "mau transfer qris",
    "minta qrisnya",
    "kirim qrisnya",
    "minta qris dong",
)

SENSITIVE_NON_LLM_PATTERN = re.compile(
    r"(?i)(\brefund\b|\bchargeback\b|\bsettlement\b|\bapi[\s_-]?key\b|\bsecret\b|"
    r"\btoken\b|\botp\b|\bpassword\b|\bkredensial\b|\bcredential\b|"
    r"\bverifikasi\s+manual\b|\bstatus\s+pembayaran\b|\bcek\s+mutasi\b|"
    r"\baktivasi\s+bt-|\bmanual\s+paid\b)"
)

# Built-in 0-token waitlist fallbacks (used only when tenants.metadata.auto_replies
# has not yet configured explicit rules for the 4 waitlist classes).
DEFAULT_WAITLIST_RULES: List[Dict[str, Any]] = [
    {
        "id": "default_waitlist_meta_ads",
        "trigger": "waitlist meta ads",
        "match_type": "contains",
        "reply_text": (
            "Minat Kakak untuk *Waitlist Kelas Meta Ads* sudah kami catat. "
            "Sambil menunggu jadwal dibuka, Kakak bisa pelajari OnlineBoost Founding Batch 1 "
            f"(Rp 299.000 sekali bayar) di {ONLINEBOOST_LANDING_PAGE_URL} atau balas *MAU*."
        ),
    },
    {
        "id": "default_waitlist_tiktok_ads",
        "trigger": "waitlist tiktok ads",
        "match_type": "contains",
        "reply_text": (
            "Minat Kakak untuk *Waitlist Kelas TikTok Ads* sudah kami catat. "
            "Info program aktif OnlineBoost Founding Batch 1 (Rp 299.000 sekali bayar): "
            f"{ONLINEBOOST_LANDING_PAGE_URL} atau balas *MAU*."
        ),
    },
    {
        "id": "default_waitlist_google_ads",
        "trigger": "waitlist google ads",
        "match_type": "contains",
        "reply_text": (
            "Minat Kakak untuk *Waitlist Kelas Google Ads* sudah kami catat. "
            "Info program aktif OnlineBoost Founding Batch 1 (Rp 299.000 sekali bayar): "
            f"{ONLINEBOOST_LANDING_PAGE_URL} atau balas *MAU*."
        ),
    },
    {
        "id": "default_waitlist_konten_ai",
        "trigger": "waitlist konten",
        "match_type": "contains",
        "reply_text": (
            "Minat Kakak untuk *Waitlist Kelas Konten & Creative* sudah kami catat. "
            "Info program aktif OnlineBoost Founding Batch 1 (Rp 299.000 sekali bayar): "
            f"{ONLINEBOOST_LANDING_PAGE_URL} atau balas *MAU*."
        ),
    },
]

DEFAULT_GREETING_MESSAGE: str = (
    f"Halo Kak! Selamat datang di *{ONLINEBOOST_BATCH1_NAME}* (Rp 299.000 sekali bayar).\n\n"
    f"Info lengkap program: {ONLINEBOOST_LANDING_PAGE_URL}\n"
    "Balas *MAU* untuk membuka formulir pendaftaran resmi, atau ketik *INFO* / *HARGA*."
)

DEFAULT_INFO_REPLY: str = (
    f"*{ONLINEBOOST_BATCH1_NAME}* — Investasi *Rp 299.000 sekali bayar*.\n\n"
    "Peserta memperoleh bimbingan intensif, integrasi bot WhatsApp & alur checkout otomatis, "
    "serta akses eksklusif Supergroup Telegram setelah pembayaran terverifikasi.\n\n"
    f"Halaman resmi: {ONLINEBOOST_LANDING_PAGE_URL}\n"
    "Balas *MAU* untuk mengisi formulir pendaftaran sekarang."
)

DEFAULT_HARGA_REPLY: str = (
    f"Harga resmi *{ONLINEBOOST_BATCH1_NAME}* adalah *Rp 299.000 sekali bayar*.\n\n"
    f"Detail & checkout resmi: {ONLINEBOOST_LANDING_PAGE_URL}\n"
    "Balas *MAU* untuk langsung menerima formulir pendaftaran WhatsApp."
)

SENSITIVE_GUARD_REPLY: str = (
    "Untuk keamanan transaksi, permintaan terkait status pembayaran, settlement, refund, "
    "aktivasi, atau kredensial tidak diproses oleh asisten AI. "
    "Mohon tunggu verifikasi otomatis sistem atau balas dengan nomor order Anda untuk pengecekan tim kami."
)


def _mask_email(email: str) -> str:
    if not email or "@" not in email:
        return "***"
    user, domain = email.split("@", 1)
    masked_user = (user[:1] + "*") if len(user) <= 2 else (user[:2] + "*" * (len(user) - 2))
    return f"{masked_user}@{domain}"


def _is_valid_email(email: Any) -> bool:
    if not email or not isinstance(email, str):
        return False
    return bool(re.match(r"^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$", email.strip()))


def _is_valid_name(name: Any) -> bool:
    if not name or not isinstance(name, str):
        return False
    clean = name.strip()
    if len(clean) < 2 or len(clean) > 80:
        return False
    return bool(re.search(r"[a-zA-Z]", clean))


def _bound_reply(text: str, max_sentences: int = MAX_AI_SENTENCES, max_chars: int = MAX_AI_CHARS) -> str:
    """Unwrap JSON provider output if needed and cap reply to max 2-3 sentences."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    if raw.startswith("{") or raw.startswith("```"):
        try:
            from app.services.ai_gateway.models import parse_ai_quick_actions_response

            parsed_text, _ = parse_ai_quick_actions_response(raw)
            if parsed_text:
                raw = parsed_text
        except Exception:
            pass
    cleaned = re.sub(r"\s+", " ", raw).strip()
    if not cleaned:
        return ""
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    bounded = " ".join(s.strip() for s in sentences[:max_sentences] if s.strip())
    if len(bounded) > max_chars:
        cutoff = bounded[: max_chars - 1].rsplit(" ", 1)[0].strip()
        bounded = (cutoff or bounded[: max_chars - 1]).rstrip(".,;:") + "…"
    return bounded


class OnlineBoostHybridRouter:
    """Unified Hybrid Router for OnlineBoost WABA (6288226098088)."""

    def __init__(self) -> None:
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self._dispatched_flow_keys: Set[str] = set()

    def get_session(self, phone: str) -> Dict[str, Any]:
        clean_phone = normalize_phone_number(phone) or str(phone or "").strip()
        if clean_phone in self.sessions:
            return self.sessions[clean_phone]
        session: Dict[str, Any] = {
            "phone": clean_phone,
            "tenant_slug": ONLINEBOOST_TENANT_SLUG,
            "current_state": "STATE_0",
            "first_contact_at": datetime.now(timezone.utc).isoformat(),
            "lead_name": None,
            "lead_email": None,
            "selected_package": ONLINEBOOST_BATCH1_SLUG,
            "sku_id": ONLINEBOOST_BATCH1_SKU,
            "order_id": None,
            "invoice_id": None,
            "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
            "unique_code": 0,
            "is_settled": False,
        }
        self.sessions[clean_phone] = session
        return session

    def reset_session(self, phone: str) -> None:
        clean_phone = normalize_phone_number(phone) or str(phone or "").strip()
        self.sessions.pop(clean_phone, None)
        self.sessions.pop(str(phone or "").strip(), None)
        for key in [k for k in self._dispatched_flow_keys if clean_phone in k]:
            self._dispatched_flow_keys.discard(key)

    def reset_all_state(self) -> None:
        """Clear in-memory router state (used by automated tests)."""
        self.sessions.clear()
        self._dispatched_flow_keys.clear()

    @classmethod
    def parse_inbound_lead(
        cls,
        raw_msg: Optional[Dict[str, Any]] = None,
        incoming_text: Optional[str] = None,
    ) -> Optional[Tuple[str, str]]:
        """Extract strictly whitelisted (name, email) from nfm_reply or text fallback.

        Never trusts client-supplied tenant_id, price, SKU, or credential profile fields.
        """
        if isinstance(raw_msg, dict):
            interactive = raw_msg.get("interactive")
            if isinstance(interactive, dict) and interactive.get("type") == "nfm_reply":
                nfm = interactive.get("nfm_reply")
                if not isinstance(nfm, dict):
                    return None
                resp_raw = nfm.get("response_json", {})
                if isinstance(resp_raw, str):
                    try:
                        data = json.loads(resp_raw)
                    except Exception:
                        logger.warning("[ONLINEBOOST_ROUTER] Invalid JSON in nfm_reply response_json")
                        return None
                elif isinstance(resp_raw, dict):
                    data = resp_raw
                else:
                    return None

                if not isinstance(data, dict):
                    return None

                name = str(data.get("name") or data.get("full_name") or "").strip()
                email = str(data.get("email") or "").strip().lower()
                if _is_valid_name(name) and _is_valid_email(email):
                    logger.info(
                        "[ONLINEBOOST_ROUTER] Parsed valid nfm_reply lead (%s)",
                        _mask_email(email),
                    )
                    return name, email
                return None

        text_str = str(incoming_text or "")
        if not text_str and isinstance(raw_msg, dict):
            text_str = str((raw_msg.get("text") or {}).get("body") or "").strip()

        if text_str:
            name_line = re.search(r"(?im)^\s*nama\s*:\s*(.+)$", text_str)
            email_line = re.search(r"(?im)^\s*email\s*:\s*(.+)$", text_str)
            if name_line and email_line:
                name_val = re.split(
                    r"(?i)\s*(?:\\n|\n)?\s*email\s*:", name_line.group(1).strip()
                )[0].strip()
                email_match = EMAIL_REGEX.search(email_line.group(1).strip().lower())
                if email_match:
                    email_val = email_match.group(0).lower().strip()
                    if _is_valid_name(name_val) and _is_valid_email(email_val):
                        return name_val, email_val

            match = FAST_TRACK_PATTERN.search(text_str)
            if match:
                name_val = match.group(1).strip()
                email_val = match.group(2).strip().lower()
                if _is_valid_name(name_val) and _is_valid_email(email_val):
                    return name_val, email_val

        return None

    async def _load_tenant_metadata(
        self, provided_metadata: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        if isinstance(provided_metadata, dict) and provided_metadata:
            return provided_metadata
        try:
            from app.services.tenant_context_resolver import tenant_context_resolver

            ctx = await tenant_context_resolver.resolve_tenant(ONLINEBOOST_TENANT_SLUG)
            if ctx and isinstance(getattr(ctx, "metadata", None), dict):
                return ctx.metadata
        except Exception as exc:
            logger.debug("[ONLINEBOOST_ROUTER] Tenant metadata resolver note: %s", exc)
        return {}

    def _build_bounded_system_prompt(self, metadata: Dict[str, Any]) -> str:
        ai_knowledge = metadata.get("ai_knowledge") if isinstance(metadata.get("ai_knowledge"), dict) else {}
        ai_name = str(ai_knowledge.get("ai_name") or "Asisten OnlineBoost").strip()
        tone = str(ai_knowledge.get("tone") or "ramah, singkat, profesional").strip()
        custom_prompt = str(ai_knowledge.get("system_prompt") or "").strip()
        sales_policy = str(metadata.get("sales_policy") or "").strip()
        faqs = metadata.get("faqs") if isinstance(metadata.get("faqs"), list) else []

        faq_lines: List[str] = []
        for item in faqs[:10]:
            if isinstance(item, dict):
                q = str(item.get("question") or item.get("q") or "").strip()
                a = str(item.get("answer") or item.get("a") or "").strip()
                if q and a:
                    faq_lines.append(f"- Q: {q} | A: {a}")

        sections = [
            f"Anda adalah {ai_name} untuk {ONLINEBOOST_BATCH1_NAME} (gaya bahasa: {tone}).",
            f"Fakta SSOT resmi: Harga Rp 299.000 sekali bayar, SKU {ONLINEBOOST_BATCH1_SKU}, "
            f"halaman resmi {ONLINEBOOST_LANDING_PAGE_URL}. "
            "Jawab maksimal 2-3 kalimat ringkas. Jangan pernah mengarang harga, diskon, status pembayaran, atau kredensial.",
        ]
        if custom_prompt:
            sections.append(f"Panduan tenant: {custom_prompt[:800]}")
        if sales_policy:
            sections.append(f"Kebijakan penjualan: {sales_policy[:500]}")
        if faq_lines:
            sections.append("FAQ resmi:\n" + "\n".join(faq_lines))
        return "\n\n".join(sections)

    async def _maybe_send_text(
        self,
        *,
        send_outbound: bool,
        to_phone: str,
        text: str,
        phone_number_id: str,
    ) -> None:
        if not send_outbound or not text or not to_phone:
            return
        try:
            await cloud_api.send_whatsapp_text(
                to_phone=to_phone,
                text=text,
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                phone_number_id=phone_number_id,
            )
        except Exception as exc:
            logger.warning("[ONLINEBOOST_ROUTER] WA text dispatch note: %s", exc)

    async def execute_deterministic_gatekeeper(
        self,
        *,
        phone: str,
        name: str,
        email: str,
        phone_number_id: Optional[str] = None,
        ctwa_clid: Optional[str] = None,
        checkout_purpose: Optional[str] = None,
        resolved_canonical_tenant_id: Optional[str] = None,
        credential_profile: Optional[Dict[str, Any]] = None,
        send_outbound: bool = True,
    ) -> Dict[str, Any]:
        """Fail-closed Pre-LLM Gatekeeper creating Rp 299.000 order + Dynamic QRIS."""
        clean_phone = normalize_phone_number(phone) or str(phone or "").strip()
        if not clean_phone:
            raise ValueError("customer_phone wajib diisi")
        if not _is_valid_name(name):
            raise ValueError("customer_name wajib diisi minimal 2 karakter valid")
        if not _is_valid_email(email):
            raise ValueError("customer_email wajib diisi dengan format email valid")

        clean_name = name.strip()
        clean_email = email.strip().lower()
        resolved_phone_id = (phone_number_id or ONLINEBOOST_PHONE_NUMBER_ID).strip()
        session = self.get_session(clean_phone)

        if session.get("current_state") == "STATE_LEAD_QUEUED" and session.get("lead_email") == clean_email:
            hold_caption = (
                f"Halo Kak {clean_name}! Data pendaftaran Kakak ({clean_email}) sudah tersimpan "
                "dalam antrean prioritas Batch 1. Gerbang pembayaran resmi masih dalam masa persiapan rilis (strict hold)."
            )
            return {
                "status": "STRICT_HOLD",
                "strict_hold": True,
                "idempotent_reentry": True,
                "order_id": None,
                "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "qris_payload": "",
                "caption": hold_caption,
            }

        session["lead_name"] = clean_name
        session["lead_email"] = clean_email

        # Payment Guard 1: ENABLE_ACADEMY_DIRECT_CHECKOUT (fail-closed)
        from app.services.academy_service import (
            is_onlineboost_payment_held,
            mask_phone_for_log,
            persist_hold_registration_intent,
            require_academy_direct_checkout_enabled,
        )

        require_academy_direct_checkout_enabled(
            "onlineboost_hybrid_router.execute_deterministic_gatekeeper"
        )

        # Payment Guard 2: Global ONLINEBOOST_PAYMENT_STRICT_HOLD (when explicitly 'true'/unset)
        import os as _os

        _hold_env = _os.getenv("ONLINEBOOST_PAYMENT_STRICT_HOLD", "true").strip().lower()
        if _hold_env not in ("false", "0", "off", "no"):
            logger.info(
                "[ONLINEBOOST_ROUTER] Global strict hold active; queuing lead %s (%s).",
                mask_phone_for_log(clean_phone),
                _mask_email(clean_email),
            )
            persisted, persist_backend, is_duplicate = persist_hold_registration_intent(
                phone=clean_phone,
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                source_stage="ONLINEBOOST_FLOW_SUBMISSION",
                intent_text=f"{clean_name} <{clean_email}>",
                lead_name=clean_name,
                lead_email=clean_email,
            )
            if not persisted:
                failure_caption = (
                    f"Mohon maaf Kak {clean_name}, pencatatan antrean sementara mengalami gangguan "
                    "dan pembayaran Batch 1 masih dalam status strict hold. Silakan coba kembali sebentar lagi."
                )
                await self._maybe_send_text(
                    send_outbound=send_outbound,
                    to_phone=clean_phone,
                    text=failure_caption,
                    phone_number_id=resolved_phone_id,
                )
                return {
                    "status": "HOLD_PERSISTENCE_FAILED",
                    "strict_hold": True,
                    "persisted": False,
                    "persistence_backend": persist_backend,
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "qris_payload": "",
                    "caption": failure_caption,
                }
            session["current_state"] = "STATE_LEAD_QUEUED"
            hold_caption = (
                f"Terima kasih Kak {clean_name}! Data pendaftaran Kakak ({clean_email}) sudah kami catat "
                "dalam antrean prioritas OnlineBoost Founding Batch 1 (Rp 299.000). "
                "Saat ini gerbang pembayaran masih dalam strict hold; informasi lanjutan akan dikirim ke WhatsApp ini."
            )
            await self._maybe_send_text(
                send_outbound=send_outbound,
                to_phone=clean_phone,
                text=hold_caption,
                phone_number_id=resolved_phone_id,
            )
            return {
                "status": "STRICT_HOLD",
                "strict_hold": True,
                "persisted": True,
                "persistence_backend": persist_backend,
                "idempotent_reentry": is_duplicate,
                "order_id": None,
                "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "qris_payload": "",
                "caption": hold_caption,
            }

        # Payment Guard 3: First-party Xendit Dynamic QRIS Allowlist (fail-closed)
        # Enforced unconditionally whenever global strict hold is lifted so callers
        # without an authorized allowlist tuple are denied with ERROR_CODE_NOT_AUTHORIZED.
        from app.core.security.xendit_first_party_allowlist import (
            ERROR_CODE_NOT_AUTHORIZED,
            XenditFirstPartyAllowlistError,
            enforce_direct_xendit_qris_allowlist,
        )

        try:
            enforce_direct_xendit_qris_allowlist(
                checkout_purpose=checkout_purpose,
                resolved_canonical_tenant_id=resolved_canonical_tenant_id,
                credential_profile=credential_profile,
                caller="onlineboost_hybrid_router.execute_deterministic_gatekeeper",
            )
        except XenditFirstPartyAllowlistError as allow_err:
            return {
                "status": "NOT_AUTHORIZED",
                "error_code": ERROR_CODE_NOT_AUTHORIZED,
                "reason": allow_err.reason,
                "strict_hold": False,
                "order_id": None,
                "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "qris_payload": "",
                "caption": "Mohon maaf Kak, gerbang pembayaran resmi saat ini belum diotorisasi.",
            }

        # Payment Guard 4: Pilot whitelist isolation (even after allowlist check)
        if is_onlineboost_payment_held(clean_phone):
            logger.info(
                "[ONLINEBOOST_ROUTER] Pilot whitelist hold active; queuing lead %s (%s).",
                mask_phone_for_log(clean_phone),
                _mask_email(clean_email),
            )
            persisted, persist_backend, is_duplicate = persist_hold_registration_intent(
                phone=clean_phone,
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                source_stage="ONLINEBOOST_FLOW_SUBMISSION",
                intent_text=f"{clean_name} <{clean_email}>",
                lead_name=clean_name,
                lead_email=clean_email,
            )
            if not persisted:
                failure_caption = (
                    f"Mohon maaf Kak {clean_name}, pencatatan antrean sementara mengalami gangguan "
                    "dan pembayaran Batch 1 masih dalam status strict hold. Silakan coba kembali sebentar lagi."
                )
                await self._maybe_send_text(
                    send_outbound=send_outbound,
                    to_phone=clean_phone,
                    text=failure_caption,
                    phone_number_id=resolved_phone_id,
                )
                return {
                    "status": "HOLD_PERSISTENCE_FAILED",
                    "strict_hold": True,
                    "persisted": False,
                    "persistence_backend": persist_backend,
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "qris_payload": "",
                    "caption": failure_caption,
                }

            session["current_state"] = "STATE_LEAD_QUEUED"
            hold_caption = (
                f"Terima kasih Kak {clean_name}! Data pendaftaran Kakak ({clean_email}) sudah kami catat "
                "dalam antrean prioritas OnlineBoost Founding Batch 1 (Rp 299.000). "
                "Saat ini gerbang pembayaran masih dalam strict hold; informasi lanjutan akan dikirim ke WhatsApp ini."
            )
            await self._maybe_send_text(
                send_outbound=send_outbound,
                to_phone=clean_phone,
                text=hold_caption,
                phone_number_id=resolved_phone_id,
            )
            return {
                "status": "STRICT_HOLD",
                "strict_hold": True,
                "persisted": True,
                "persistence_backend": persist_backend,
                "idempotent_reentry": is_duplicate,
                "order_id": None,
                "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "qris_payload": "",
                "caption": hold_caption,
            }

        # All guards passed -> create PENDING order Rp 299.000 minus downward unique code
        downward_code = generate_unique_code(min_val=100, max_val=999)
        total_amount = ONLINEBOOST_BATCH1_PRICE_IDR - downward_code
        order_id = f"ORD-OB-{uuid.uuid4().hex[:8].upper()}"
        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()

        from app.services.referral_attribution_service import get_attribution_snapshot_for_order

        attr_snapshot = get_attribution_snapshot_for_order(session)
        order_metadata: Dict[str, Any] = {
            "flow_id": ONLINEBOOST_FLOW_ID,
            "flow_token": ONLINEBOOST_FLOW_TOKEN,
            "template_source": ONLINEBOOST_TEMPLATE_SOURCE,
            "base_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
            "unique_code": downward_code,
            "unique_code_system": "DOWNWARD",
            "product_slug": ONLINEBOOST_BATCH1_SLUG,
            "sku_id": ONLINEBOOST_BATCH1_SKU,
            "sku": ONLINEBOOST_BATCH1_SKU,
            "payment_provider": "XENDIT",
            "payment_stage": "INITIATING",
            "ctwa_clid": ctwa_clid,
        }
        if attr_snapshot:
            order_metadata.update(attr_snapshot)

        # P2 (Order-First): Persist canonical PENDING order to authoritative DB
        # STRICTLY BEFORE calling xendit_service.create_dynamic_qris() so DB failures
        # never leave orphaned payment objects in Xendit.
        persisted_supabase = False
        persisted_pg = False

        sb = get_supabase()
        if sb:
            try:
                sb_res = sb.table("orders").insert(
                    {
                        "id": order_id,
                        "tenant_slug": ONLINEBOOST_TENANT_SLUG,
                        "product_id": ONLINEBOOST_BATCH1_SLUG,
                        "product_title": ONLINEBOOST_BATCH1_NAME,
                        "gross_amount": total_amount,
                        "customer_name": clean_name,
                        "customer_phone": clean_phone,
                        "customer_email": clean_email,
                        "status": "PENDING",
                        "metadata": order_metadata,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    }
                ).execute()
                if sb_res is not None:
                    persisted_supabase = True
            except Exception as sb_err:
                logger.warning("[ONLINEBOOST_ROUTER] Supabase initial order insert error: %s", sb_err)

        try:
            from app.core.database import get_db_connection

            conn = get_db_connection()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO orders (
                            id, tenant_slug, product_id, product_title, gross_amount,
                            customer_name, customer_phone, customer_email, status, metadata,
                            created_at, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'PENDING', %s, %s, %s)
                        ON CONFLICT (id) DO UPDATE SET
                            gross_amount = EXCLUDED.gross_amount,
                            metadata = EXCLUDED.metadata,
                            updated_at = NOW();
                        """,
                        (
                            order_id,
                            ONLINEBOOST_TENANT_SLUG,
                            ONLINEBOOST_BATCH1_SLUG,
                            ONLINEBOOST_BATCH1_NAME,
                            total_amount,
                            clean_name,
                            clean_phone,
                            clean_email,
                            json.dumps(order_metadata),
                            now,
                            now,
                        ),
                    )
                    conn.commit()
                    persisted_pg = True
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
        except Exception as pg_err:
            logger.warning("[ONLINEBOOST_ROUTER] Postgres initial order insert error: %s", pg_err)

        if not (persisted_supabase or persisted_pg):
            logger.error(
                "[ONLINEBOOST_ROUTER CRITICAL] Failed to persist canonical PENDING order %s "
                "to both Supabase and PostgreSQL. Aborting BEFORE Xendit call (0 orphan payment).",
                order_id,
            )
            session["current_state"] = "STATE_ORDER_PERSISTENCE_FAILED"
            return {
                "status": "ORDER_PERSISTENCE_FAILED",
                "error_code": "ORDER_PERSISTENCE_FAILED",
                "error": "Failed to persist canonical PENDING order before calling payment provider.",
                "order_id": None,
                "total_amount": total_amount,
                "qris_payload": "",
                "caption": (
                    f"Mohon maaf Kak {clean_name}, pencatatan pesanan sedang mengalami kendala sementara "
                    "sehingga kode QRIS belum kami terbitkan. Silakan coba kembali beberapa saat lagi."
                ),
            }

        def _update_persisted_order(new_status: str, new_meta: Dict[str, Any]) -> bool:
            upd_sb = False
            upd_pg = False
            if sb and persisted_supabase:
                try:
                    sb.table("orders").update(
                        {
                            "status": new_status,
                            "metadata": new_meta,
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                        }
                    ).eq("id", order_id).execute()
                    upd_sb = True
                except Exception as sb_upd_err:
                    logger.warning("[ONLINEBOOST_ROUTER] Supabase order update error: %s", sb_upd_err)
            if persisted_pg:
                try:
                    from app.core.database import get_db_connection as _get_conn

                    conn_u = _get_conn()
                    try:
                        with conn_u.cursor() as cur_u:
                            cur_u.execute(
                                """
                                UPDATE orders
                                SET status = %s,
                                    metadata = %s,
                                    updated_at = NOW()
                                WHERE id = %s;
                                """,
                                (new_status, json.dumps(new_meta), order_id),
                            )
                            conn_u.commit()
                            upd_pg = True
                    finally:
                        try:
                            conn_u.close()
                        except Exception:
                            pass
                except Exception as pg_upd_err:
                    logger.warning("[ONLINEBOOST_ROUTER] Postgres order update error: %s", pg_upd_err)
            return upd_sb or upd_pg

        # Phase 2: Fail-closed gateway selection (PR #64 Opsi 1).
        # - Both APP_ENV and BOONTRACK_DEPLOYMENT_ENV == "production" -> profile-bound XenditAdapter (Live).
        # - Marker mismatch (only one is "production") -> fail-closed FAILED order, 0 provider calls, 0 fallback.
        # - Both non-production -> legacy xendit_service singleton (dev/test compatibility only).
        import os as _os_gw

        _app_env = (_os_gw.getenv("APP_ENV") or "").strip().lower()
        _deploy_env = (_os_gw.getenv("BOONTRACK_DEPLOYMENT_ENV") or "").strip().lower()
        _is_app_prod = _app_env == "production"
        _is_deploy_prod = _deploy_env == "production"

        xendit_qr_res: Dict[str, Any] = {}
        xendit_err_msg = ""
        xendit_err_code = ""
        qr_metadata: Dict[str, Any] = {
            "product_name": ONLINEBOOST_BATCH1_NAME,
            "product_slug": ONLINEBOOST_BATCH1_SLUG,
            "sku_id": ONLINEBOOST_BATCH1_SKU,
            "customer_name": clean_name,
            "ctwa_clid": ctwa_clid,
        }
        try:
            if _is_app_prod != _is_deploy_prod:
                xendit_err_code = "PRODUCTION_ENV_MARKER_MISMATCH"
                raise RuntimeError(
                    "PRODUCTION_ENV_MARKER_MISMATCH: APP_ENV and BOONTRACK_DEPLOYMENT_ENV must both be 'production' for live Xendit."
                )

            if _is_app_prod and _is_deploy_prod:
                prof = credential_profile
                prof_provider = str(
                    prof.get("provider") if isinstance(prof, dict) else getattr(prof, "provider", "") or ""
                ).strip().upper()
                prof_status = str(
                    prof.get("profile_status") if isinstance(prof, dict) else getattr(prof, "profile_status", "") or ""
                ).strip().upper()
                prof_env = str(
                    prof.get("environment") if isinstance(prof, dict) else getattr(prof, "environment", "") or ""
                ).strip().lower()
                prof_id = str(
                    prof.get("credential_profile_id")
                    if isinstance(prof, dict)
                    else getattr(prof, "credential_profile_id", "") or ""
                ).strip()
                prof_tenant_id = str(
                    prof.get("canonical_tenant_id")
                    if isinstance(prof, dict)
                    else getattr(prof, "canonical_tenant_id", "") or ""
                ).strip().lower()
                clean_canonical_tid = str(resolved_canonical_tenant_id or "").strip().lower()

                if (
                    prof is None
                    or prof_provider != "XENDIT"
                    or prof_status != "ACTIVE"
                    or prof_env != "production"
                    or not prof_id
                ):
                    xendit_err_code = "CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION"
                    raise RuntimeError(
                        "CREDENTIAL_PROFILE_REQUIRED_FOR_PRODUCTION: Active production Xendit credential profile required."
                    )
                if not clean_canonical_tid or prof_tenant_id != clean_canonical_tid:
                    xendit_err_code = "CREDENTIAL_PROFILE_TENANT_MISMATCH"
                    raise RuntimeError(
                        "CREDENTIAL_PROFILE_TENANT_MISMATCH: Credential profile tenant does not match resolved canonical tenant."
                    )

                live_secret_key = (_os_gw.getenv("XENDIT_SECRET_KEY") or "").strip()
                if not live_secret_key or not live_secret_key.startswith("xnd_production_"):
                    xendit_err_code = "XENDIT_PRODUCTION_KEY_INVALID"
                    raise RuntimeError(
                        "XENDIT_PRODUCTION_KEY_INVALID: XENDIT_SECRET_KEY must be non-empty and start with 'xnd_production_' in production."
                    )

                from app.services.payment.gateway_xendit import XenditAdapter

                qr_metadata.update(
                    {
                        "canonical_tenant_id": clean_canonical_tid,
                        "credential_profile_id": prof_id,
                    }
                )
                order_metadata["canonical_tenant_id"] = clean_canonical_tid
                order_metadata["credential_profile_id"] = prof_id

                adapter = XenditAdapter(
                    secret_key=live_secret_key,
                    env="production",
                    is_sandbox=False,
                    credential_profile=prof,
                    canonical_tenant_id=clean_canonical_tid,
                )
                xendit_qr_res = await adapter.create_dynamic_qris(
                    external_id=order_id,
                    amount=total_amount,
                    tenant_id=ONLINEBOOST_TENANT_SLUG,
                    customer_phone=clean_phone,
                    metadata=qr_metadata,
                )
            else:
                xendit_qr_res = await xendit_service.create_dynamic_qris(
                    external_id=order_id,
                    amount=total_amount,
                    tenant_id=ONLINEBOOST_TENANT_SLUG,
                    customer_phone=clean_phone,
                    metadata=qr_metadata,
                )
        except Exception as x_err:
            xendit_err_msg = str(x_err)
            logger.warning("[ONLINEBOOST_ROUTER] Xendit create_dynamic_qris error: %s", x_err)
            xendit_qr_res = {}

        qris_payload = str((xendit_qr_res or {}).get("qr_string") or "").strip()
        if not qris_payload or not qris_payload.startswith("000201"):
            failed_meta = {
                **order_metadata,
                "payment_stage": "QRIS_GENERATION_FAILED",
                "payment_error": xendit_err_msg or "Invalid or empty EMVCo QR payload from Xendit",
            }
            if xendit_err_code:
                failed_meta["payment_error_code"] = xendit_err_code
            _update_persisted_order("FAILED", failed_meta)
            session["current_state"] = "STATE_QRIS_FAILED"
            return {
                "status": "QRIS_GENERATION_FAILED",
                "error_code": xendit_err_code or "QRIS_GENERATION_FAILED",
                "error": xendit_err_code or "Failed to acquire authoritative dynamic QRIS from payment gateway",
                "order_id": None,
                "total_amount": total_amount,
                "qris_payload": "",
                "caption": (
                    f"Mohon maaf Kak {clean_name}, gerbang pembayaran resmi sedang mengalami kendala. "
                    f"Silakan coba kembali atau kunjungi {ONLINEBOOST_LANDING_PAGE_URL}."
                ),
            }

        invoice_url = str((xendit_qr_res or {}).get("invoice_url") or "").strip()
        alternate_url = invoice_url or ONLINEBOOST_LANDING_PAGE_URL
        qr_png_bytes = generate_qris_png_bytes(qris_payload)

        order_metadata.update(
            {
                "qris_payload": qris_payload,
                "qr_id": (xendit_qr_res or {}).get("qr_id"),
                "invoice_url": invoice_url,
                "alternate_checkout_url": alternate_url,
                "payment_stage": "QRIS_ISSUED",
            }
        )
        if not _update_persisted_order("PENDING", order_metadata):
            logger.error(
                "[ONLINEBOOST_ROUTER CRITICAL] Failed attaching Xendit QRIS metadata to order %s. "
                "Aborting QRIS dispatch (fail-closed).",
                order_id,
            )
            session["current_state"] = "STATE_ORDER_PERSISTENCE_FAILED"
            return {
                "status": "ORDER_PERSISTENCE_FAILED",
                "error_code": "ORDER_PERSISTENCE_FAILED",
                "error": "Failed to persist payment metadata on canonical order before dispatching QRIS.",
                "order_id": None,
                "total_amount": total_amount,
                "qris_payload": "",
                "caption": (
                    f"Mohon maaf Kak {clean_name}, pembaruan data pembayaran sedang mengalami kendala sementara "
                    "sehingga kode QRIS belum kami kirimkan. Silakan coba kembali beberapa saat lagi."
                ),
            }

        session.update(
            {
                "current_state": "STATE_PAYMENT_PENDING",
                "order_id": order_id,
                "invoice_id": order_id,
                "unique_code": downward_code,
                "total_amount": total_amount,
                "invoice_url": invoice_url,
            }
        )

        total_formatted = format_idr(total_amount)
        qris_caption = (
            f"📋 *TAGIHAN RESMI {ONLINEBOOST_BATCH1_NAME.upper()}*\n\n"
            f"Hai Kak *{clean_name}*! Data pendaftaran Kakak sudah kami catat.\n\n"
            f"Detail Pembayaran:\n"
            f"• Program: *{ONLINEBOOST_BATCH1_NAME}*\n"
            f"• SKU: `{ONLINEBOOST_BATCH1_SKU}`\n"
            f"• No. Order: `{order_id}`\n"
            f"• Harga Resmi: Rp 299.000\n"
            f"• Diskon Kode Unik: -Rp {downward_code}\n"
            f"• *TOTAL TAGIHAN PRESISI: Rp {total_formatted}*\n\n"
            "📲 Silakan scan kode QRIS di atas melalui m-Banking atau E-Wallet.\n"
            f"Link alternatif checkout resmi:\n👉 {alternate_url}\n\n"
            "Link akses single-use Telegram Supergroup akan dikirim otomatis begitu pembayaran terverifikasi! 🚀"
        )

        send_image_res = None
        try:
            send_image_res = await cloud_api.send_whatsapp_image(
                to_phone=clean_phone,
                image_path_or_bytes=qr_png_bytes,
                caption=qris_caption,
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                phone_number_id=resolved_phone_id,
            )
        except Exception as img_err:
            logger.warning("[ONLINEBOOST_ROUTER] QRIS image send note: %s", img_err)
            await self._maybe_send_text(
                send_outbound=True,
                to_phone=clean_phone,
                text=qris_caption,
                phone_number_id=resolved_phone_id,
            )

        capi_res = None
        try:
            capi_res = await capi_dispatcher.dispatch_initiate_checkout(
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                phone=clean_phone,
                total_amount=float(total_amount),
                product_ids=[ONLINEBOOST_BATCH1_SLUG],
                ctwa_clid=ctwa_clid,
            )
        except Exception as capi_err:
            logger.warning("[ONLINEBOOST_ROUTER] CAPI InitiateCheckout note: %s", capi_err)

        return {
            "status": "GATEKEEPER_EXECUTED",
            "order_id": order_id,
            "sku_id": ONLINEBOOST_BATCH1_SKU,
            "base_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
            "total_amount": total_amount,
            "downward_code": downward_code,
            "qris_payload": qris_payload,
            "invoice_url": invoice_url,
            "alternate_checkout_url": alternate_url,
            "name": clean_name,
            "email": clean_email,
            "phone": clean_phone,
            "caption": qris_caption,
            "image_dispatch": send_image_res,
            "capi_dispatch": capi_res,
        }

    async def process_inbound(
        self,
        *,
        phone: str,
        incoming_text: str,
        sender_name: Optional[str] = None,
        history: Optional[List[Dict[str, Any]]] = None,
        raw_msg: Optional[Dict[str, Any]] = None,
        phone_number_id: Optional[str] = None,
        ctwa_clid: Optional[str] = None,
        tenant_metadata: Optional[Dict[str, Any]] = None,
        send_whatsapp_outbound: bool = True,
        checkout_purpose: Optional[str] = None,
        resolved_canonical_tenant_id: Optional[str] = None,
        credential_profile: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Single unified inbound handler for OnlineBoost WABA (text + nfm_reply)."""
        clean_phone = normalize_phone_number(phone) or str(phone or "").strip()
        resolved_phone_id = (phone_number_id or ONLINEBOOST_PHONE_NUMBER_ID).strip()

        # 0. Meta Opt-Out Compliance & Suppression Check
        from app.services.phone_suppression_service import (
            is_opt_out_keyword,
            is_phone_suppressed,
            record_durable_suppression,
        )

        if is_opt_out_keyword(incoming_text):
            persisted, _ = record_durable_suppression(
                phone=clean_phone,
                tenant_id=ONLINEBOOST_TENANT_SLUG,
                reason=f"USER_REQUESTED_OPT_OUT_{str(incoming_text or '').strip().upper()}",
            )
            self.reset_session(clean_phone)
            if not persisted:
                return {
                    "success": False,
                    "status": "error",
                    "action": "suppression_failed",
                    "suppressed": False,
                    "reply": "",
                    "order_id": None,
                    "total_amount": 0,
                }
            opt_out_msg = (
                "Anda telah berhasil berhenti berlangganan dari notifikasi ini. "
                "Kirim 'START' kapan saja untuk mengaktifkan kembali."
            )
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=opt_out_msg,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "opt_out_confirmed",
                "action": "opt_out_confirmed",
                "suppressed": True,
                "reply": opt_out_msg,
                "reply_text": opt_out_msg,
                "order_id": None,
                "total_amount": 0,
            }

        if is_phone_suppressed(clean_phone, tenant_id=ONLINEBOOST_TENANT_SLUG):
            return {
                "success": False,
                "status": "suppressed",
                "action": "suppressed_silent_drop",
                "reply": "",
                "reply_text": "",
                "order_id": None,
                "total_amount": 0,
            }

        session = self.get_session(clean_phone)

        from app.services.referral_attribution_service import (
            apply_referral_attribution_to_session,
            extract_referral_marker,
        )

        q, raw_ref_code = extract_referral_marker(str(incoming_text or "").strip())
        if raw_ref_code:
            apply_referral_attribution_to_session(
                session, raw_ref_code, tenant_id=ONLINEBOOST_TENANT_SLUG
            )
        if sender_name and not session.get("lead_name"):
            session["lead_name"] = sender_name

        q_lower = q.lower().strip()
        metadata = await self._load_tenant_metadata(tenant_metadata)
        meta_auto_replies = (
            metadata.get("auto_replies")
            if isinstance(metadata.get("auto_replies"), list)
            else []
        )

        # 1. Lead / nfm_reply / QRIS Payment Intent -> Pre-LLM Gatekeeper
        lead_detected = self.parse_inbound_lead(raw_msg=raw_msg, incoming_text=q)
        is_flow_submission = (
            isinstance(raw_msg, dict)
            and raw_msg.get("type") == "interactive"
            and (raw_msg.get("interactive") or {}).get("type") == "nfm_reply"
        )
        if is_flow_submission and not lead_detected:
            session["current_state"] = "STATE_REGISTRATION_INVALID"
            recovery_reply = (
                "Mohon maaf Kak, data pendaftaran belum valid. "
                "Pastikan nama lengkap (minimal 2 karakter) dan email aktif sudah benar, "
                "lalu kirim ulang formulir pendaftaran."
            )
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=recovery_reply,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": False,
                "status": "rejected",
                "action": "REGISTRATION_VALIDATION_FAILED",
                "reply": recovery_reply,
                "reply_text": recovery_reply,
                "order_id": None,
                "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "current_state": "STATE_REGISTRATION_INVALID",
            }

        if not lead_detected and any(kw in q_lower for kw in QRIS_INTENT_KEYWORDS):
            extracted_name = sender_name or session.get("lead_name") or "Kakak"
            extracted_email = session.get("lead_email") or f"{clean_phone}@customer.boontrack.com"
            lead_detected = (extracted_name, extracted_email)

        if lead_detected:
            full_name, email = lead_detected
            from app.services.academy_service import (
                ACADEMY_CHECKOUT_DISABLED_ERROR_CODE,
                ACADEMY_CHECKOUT_DISABLED_WA_REPLY,
                AcademyDirectCheckoutDisabledError,
            )

            try:
                gk_result = await self.execute_deterministic_gatekeeper(
                    phone=clean_phone,
                    name=full_name,
                    email=email,
                    phone_number_id=resolved_phone_id,
                    ctwa_clid=ctwa_clid,
                    checkout_purpose=checkout_purpose,
                    resolved_canonical_tenant_id=resolved_canonical_tenant_id,
                    credential_profile=credential_profile,
                    send_outbound=send_whatsapp_outbound,
                )
            except AcademyDirectCheckoutDisabledError:
                await self._maybe_send_text(
                    send_outbound=send_whatsapp_outbound,
                    to_phone=clean_phone,
                    text=ACADEMY_CHECKOUT_DISABLED_WA_REPLY,
                    phone_number_id=resolved_phone_id,
                )
                return {
                    "success": True,
                    "status": "disabled",
                    "action": ACADEMY_CHECKOUT_DISABLED_ERROR_CODE,
                    "error_code": ACADEMY_CHECKOUT_DISABLED_ERROR_CODE,
                    "reply": ACADEMY_CHECKOUT_DISABLED_WA_REPLY,
                    "reply_text": ACADEMY_CHECKOUT_DISABLED_WA_REPLY,
                    "order_id": None,
                    "total_amount": 0,
                    "current_state": "STATE_CHECKOUT_DISABLED_PHASE1",
                }

            if gk_result.get("strict_hold"):
                caption = gk_result.get("caption") or ""
                return {
                    "success": True,
                    "status": "strict_hold",
                    "action": "GATEKEEPER_STRICT_HOLD",
                    "reply": caption,
                    "reply_text": caption,
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "current_state": "STATE_LEAD_QUEUED",
                }

            if gk_result.get("status") == "NOT_AUTHORIZED":
                return {
                    "success": False,
                    "status": "rejected",
                    "action": gk_result.get("error_code"),
                    "error_code": gk_result.get("error_code"),
                    "reason": gk_result.get("reason"),
                    "reply": gk_result.get("caption") or "",
                    "reply_text": gk_result.get("caption") or "",
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "current_state": "STATE_PAYMENT_NOT_AUTHORIZED",
                }

            if gk_result.get("status") == "ORDER_PERSISTENCE_FAILED":
                caption = gk_result.get("caption") or ""
                return {
                    "success": False,
                    "status": "error",
                    "action": "ORDER_PERSISTENCE_FAILED",
                    "error_code": "ORDER_PERSISTENCE_FAILED",
                    "reply": caption,
                    "reply_text": caption,
                    "qris_payload": "",
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "current_state": "STATE_ORDER_PERSISTENCE_FAILED",
                }

            if gk_result.get("status") == "QRIS_GENERATION_FAILED":
                caption = gk_result.get("caption") or ""
                return {
                    "success": False,
                    "status": "error",
                    "action": "GATEKEEPER_FAILED",
                    "reply": caption,
                    "reply_text": caption,
                    "order_id": None,
                    "total_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "current_state": "STATE_QRIS_FAILED",
                }

            qris_payload = str(gk_result.get("qris_payload") or "").strip()
            qr_img_url = ""
            if qris_payload:
                qr_encoded = urllib.parse.quote(qris_payload)
                qr_img_url = f"https://api.qrserver.com/v1/create-qr-code/?data={qr_encoded}&size=400x400"

            caption = gk_result.get("caption") or ""
            return {
                "success": True,
                "status": "success",
                "action": "GATEKEEPER_QRIS_ISSUED",
                "reply": caption,
                "reply_text": caption,
                "media_url": qr_img_url,
                "qr_code_url": qr_img_url,
                "qris_payload": qris_payload,
                "invoice_url": gk_result.get("invoice_url"),
                "alternate_checkout_url": gk_result.get("alternate_checkout_url"),
                "order_id": gk_result.get("order_id"),
                "sku_id": ONLINEBOOST_BATCH1_SKU,
                "base_amount": ONLINEBOOST_BATCH1_PRICE_IDR,
                "total_amount": gk_result.get("total_amount"),
                "downward_code": gk_result.get("downward_code"),
                "current_state": "STATE_PAYMENT_PENDING",
            }

        # 2. Existing Hold / Pending Payment State Replies
        if session.get("current_state") in ("STATE_LEAD_QUEUED", "STATE_HOLD_QUEUED"):
            from app.services.academy_service import is_onlineboost_payment_held

            if is_onlineboost_payment_held(clean_phone):
                queued_reply = (
                    "Halo Kak! Minat pendaftaran Kakak sudah tercatat di antrean prioritas "
                    f"{ONLINEBOOST_BATCH1_NAME}. Begitu gerbang pembayaran resmi dibuka, "
                    "instruksi lanjutan akan langsung kami kirimkan ke nomor ini."
                )
                return {
                    "success": True,
                    "status": "strict_hold",
                    "action": "PAYMENT_STRICT_HOLD",
                    "strict_hold": True,
                    "idempotent_reentry": True,
                    "reply": queued_reply,
                    "reply_text": queued_reply,
                    "current_state": session.get("current_state"),
                }

        # 3. 0-Token MAU / WhatsApp Flow Trigger (Flow ID 2300801600652020)
        is_flow_trigger = (
            q_lower in FLOW_TRIGGER_EXACT or bool(FLOW_TRIGGER_REGEX.search(q))
        )
        if is_flow_trigger:
            matched_mau_rule = match_auto_reply_rule(meta_auto_replies, q) if meta_auto_replies else None
            flow_intro = (
                str(
                    (matched_mau_rule or {}).get("reply_text")
                    or (matched_mau_rule or {}).get("reply")
                    or ""
                ).strip()
                or (
                    f"Halo Kak! Siap mengamankan slot *{ONLINEBOOST_BATCH1_NAME}* "
                    "(Rp 299.000 sekali bayar).\n\n"
                    "Silakan lengkapi nama & email aktif melalui formulir WhatsApp di bawah ini "
                    f"atau baca info lengkapnya di {ONLINEBOOST_LANDING_PAGE_URL}."
                )
            )
            inbound_msg_id = str((raw_msg or {}).get("id") or "").strip()
            idempotency_key = (
                f"{inbound_msg_id}_{clean_phone}" if inbound_msg_id else f"flow_sent_{clean_phone}"
            )
            # P2-01: Mark idempotency key ONLY AFTER Meta Flow API confirms success.
            # Failed dispatches remain retryable on subsequent inbound messages.
            flow_dispatched = False
            flow_failed = False
            if idempotency_key not in self._dispatched_flow_keys:
                try:
                    flow_resp = await cloud_api.send_whatsapp_flow(
                        to_phone=clean_phone,
                        flow_id=ONLINEBOOST_FLOW_ID,
                        flow_token=ONLINEBOOST_FLOW_TOKEN,
                        flow_cta=ONLINEBOOST_FLOW_CTA,
                        header_text="OnlineBoost Batch 1",
                        body_text=flow_intro[:1000],
                        flow_action="navigate",
                        flow_action_payload={"screen": "REGISTRATION"},
                        tenant_id=ONLINEBOOST_TENANT_SLUG,
                        phone_number_id=resolved_phone_id,
                    )
                    if isinstance(flow_resp, dict) and (
                        bool(flow_resp.get("messages")) or flow_resp.get("success") is True
                    ):
                        self._dispatched_flow_keys.add(idempotency_key)
                        flow_dispatched = True
                    else:
                        flow_failed = True
                        logger.warning(
                            "[ONLINEBOOST_ROUTER] WhatsApp Flow send returned unconfirmed response; leaving idempotency key unset for retry."
                        )
                except Exception as flow_err:
                    flow_failed = True
                    logger.warning("[ONLINEBOOST_ROUTER] WhatsApp Flow send failed (retryable): %s", flow_err)

            if flow_failed:
                return {
                    "success": False,
                    "status": "error",
                    "action": "FLOW_DISPATCH_FAILED",
                    "flow_id": ONLINEBOOST_FLOW_ID,
                    "flow_dispatched": False,
                    "retryable": True,
                    "sku_id": ONLINEBOOST_BATCH1_SKU,
                    "price_idr": ONLINEBOOST_BATCH1_PRICE_IDR,
                    "landing_page_url": ONLINEBOOST_LANDING_PAGE_URL,
                    "llm_used": False,
                    "reply": (
                        "Mohon maaf Kak, formulir pendaftaran sementara gagal terkirim. "
                        "Silakan balas *MAU* kembali beberapa saat lagi."
                    ),
                    "reply_text": (
                        "Mohon maaf Kak, formulir pendaftaran sementara gagal terkirim. "
                        "Silakan balas *MAU* kembali beberapa saat lagi."
                    ),
                    "current_state": session.get("current_state"),
                }

            session["current_state"] = "STATE_FLOW_SENT"
            return {
                "success": True,
                "status": "success",
                "action": "SEND_REGISTRATION_FLOW",
                "flow_id": ONLINEBOOST_FLOW_ID,
                "flow_dispatched": flow_dispatched,
                "sku_id": ONLINEBOOST_BATCH1_SKU,
                "price_idr": ONLINEBOOST_BATCH1_PRICE_IDR,
                "landing_page_url": ONLINEBOOST_LANDING_PAGE_URL,
                "llm_used": False,
                "reply": flow_intro,
                "reply_text": flow_intro,
                "current_state": "STATE_FLOW_SENT",
            }

        # 4. Sensitive Payment / Settlement / Activation / Credential Guard (0 LLM tokens)
        if SENSITIVE_NON_LLM_PATTERN.search(q):
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=SENSITIVE_GUARD_REPLY,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "success",
                "action": "SENSITIVE_NON_LLM_GUARD",
                "llm_used": False,
                "reply": SENSITIVE_GUARD_REPLY,
                "reply_text": SENSITIVE_GUARD_REPLY,
                "current_state": session.get("current_state"),
            }

        # 5. 0-Token tenants.metadata.auto_replies (halo, info, harga, 4 waitlist kelas, dll.)
        if meta_auto_replies:
            matched_rule = match_auto_reply_rule(meta_auto_replies, q)
            if matched_rule:
                rule_reply = str(
                    matched_rule.get("reply_text")
                    or matched_rule.get("reply")
                    or matched_rule.get("response")
                    or ""
                ).strip()
                if rule_reply:
                    await self._maybe_send_text(
                        send_outbound=send_whatsapp_outbound,
                        to_phone=clean_phone,
                        text=rule_reply,
                        phone_number_id=resolved_phone_id,
                    )
                    return {
                        "success": True,
                        "status": "success",
                        "action": "AUTO_REPLY_MATCH",
                        "matched_trigger": matched_rule.get("trigger") or matched_rule.get("keyword"),
                        "llm_used": False,
                        "reply": rule_reply,
                        "reply_text": rule_reply,
                        "current_state": session.get("current_state"),
                    }

        # Built-in 0-token waitlist fallbacks when metadata rules are absent
        default_waitlist = match_auto_reply_rule(DEFAULT_WAITLIST_RULES, q)
        if default_waitlist:
            wl_reply = str(default_waitlist.get("reply_text") or "").strip()
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=wl_reply,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "success",
                "action": "AUTO_REPLY_MATCH",
                "matched_trigger": default_waitlist.get("trigger"),
                "llm_used": False,
                "reply": wl_reply,
                "reply_text": wl_reply,
                "current_state": session.get("current_state"),
            }

        # Built-in 0-token halo / info / harga fallbacks reading greeting_message from metadata
        if q_lower in ("halo", "hai", "hi", "hello", "p", "tes", "test", "menu", "start"):
            greeting = str(metadata.get("greeting_message") or "").strip() or DEFAULT_GREETING_MESSAGE
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=greeting,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "success",
                "action": "AUTO_REPLY_GREETING",
                "llm_used": False,
                "reply": greeting,
                "reply_text": greeting,
                "current_state": session.get("current_state"),
            }

        if q_lower in ("info", "info kelas", "minta info") or re.search(r"(?i)\binfo\b", q_lower) and len(q_lower) <= 25:
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=DEFAULT_INFO_REPLY,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "success",
                "action": "AUTO_REPLY_INFO",
                "llm_used": False,
                "reply": DEFAULT_INFO_REPLY,
                "reply_text": DEFAULT_INFO_REPLY,
                "current_state": session.get("current_state"),
            }

        if q_lower in ("harga", "biaya", "berapa") or any(
            kw in q_lower for kw in ("berapa harga", "harganya berapa", "biaya kelas")
        ):
            await self._maybe_send_text(
                send_outbound=send_whatsapp_outbound,
                to_phone=clean_phone,
                text=DEFAULT_HARGA_REPLY,
                phone_number_id=resolved_phone_id,
            )
            return {
                "success": True,
                "status": "success",
                "action": "AUTO_REPLY_HARGA",
                "llm_used": False,
                "reply": DEFAULT_HARGA_REPLY,
                "reply_text": DEFAULT_HARGA_REPLY,
                "current_state": session.get("current_state"),
            }

        # 6. Bounded AI Concierge driven by tenants.metadata (ai_knowledge, faqs, sales_policy)
        system_prompt = self._build_bounded_system_prompt(metadata)
        ai_text: Optional[str] = None
        llm_used = False
        try:
            from app.services.ai_gateway.gateway import ai_gateway
            from app.services.ai_gateway.models import AgentProfile

            raw_ai = await ai_gateway.generate_for_agent(
                agent_profile=AgentProfile.BUYER_ASSISTANT,
                user_message=q,
                system_prompt=system_prompt,
                context={
                    "tenant_slug": ONLINEBOOST_TENANT_SLUG,
                    "feature": "onlineboost_hybrid_concierge",
                    "max_sentences": MAX_AI_SENTENCES,
                    "max_chars": MAX_AI_CHARS,
                },
            )
            if raw_ai and isinstance(raw_ai, str):
                ai_text = _bound_reply(raw_ai)
                llm_used = bool(ai_text)
        except Exception as ai_err:
            logger.warning("[ONLINEBOOST_ROUTER] Bounded AI fallback triggered: %s", ai_err)

        reply_text = ai_text or str(metadata.get("greeting_message") or "").strip() or DEFAULT_INFO_REPLY
        await self._maybe_send_text(
            send_outbound=send_whatsapp_outbound,
            to_phone=clean_phone,
            text=reply_text,
            phone_number_id=resolved_phone_id,
        )
        return {
            "success": True,
            "status": "success",
            "action": "BOUNDED_AI_CONCIERGE" if llm_used else "CONCIERGE_FALLBACK",
            "llm_used": llm_used,
            "reply": reply_text,
            "reply_text": reply_text,
            "current_state": session.get("current_state"),
        }

    async def fulfill_paid_order(
        self,
        *,
        order_id: str,
        buyer_name: Optional[str] = None,
        buyer_phone: Optional[str] = None,
        amount: Optional[int] = None,
        ctwa_clid: Optional[str] = None,
        chat_id: Optional[str] = None,
        bot_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Post-payment fulfillment delegating to single-use Telegram invite issuance."""
        return await fulfill_onlineboost_ctwa_order(
            order_id=order_id,
            buyer_name=buyer_name,
            buyer_phone=buyer_phone,
            amount=amount if amount is not None else ONLINEBOOST_BATCH1_PRICE_IDR,
            tenant_id=ONLINEBOOST_TENANT_SLUG,
            ctwa_clid=ctwa_clid,
            chat_id=chat_id,
            bot_token=bot_token,
        )


# Module-level singleton
onlineboost_hybrid_router = OnlineBoostHybridRouter()
