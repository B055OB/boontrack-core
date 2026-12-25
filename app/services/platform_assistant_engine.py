"""app/services/platform_assistant_engine.py
-----------------------------------------
Platform Assistant Engine (BoonTrack Business Concierge).

ADR REV-1 Compliant:
- Persona: BoonTrack Business Concierge — Layanan Orkestrasi & Solusi Digital PT Boontrack Inovasi Digital.
- Context: Enforces TrustedSessionContext (role=ANONYMOUS, ownership_domain="PLATFORM").
- Tool Calling: All read queries route through ToolExecutionGateway via public_read_tools.
- Meta Compliance: Polite, concise, professional Indonesian, with assistance footer on first message.
"""

from __future__ import annotations

import os
import re
import logging
from typing import Any, Dict, Optional
from uuid import UUID

from app.schemas.rev1_contracts import (
    RoleEnum,
    TrustedSessionContext,
)
from app.services.tools.public_read_tools import execute_public_tool
from app.core.rev1.exceptions import PermissionDeniedError, AuthorizationError

logger = logging.getLogger("PLATFORM_ASSISTANT_ENGINE")

# Well-known Platform Tenant UUID (constant invariant)
PLATFORM_TENANT_ID = UUID("00000000-0000-0000-0000-000000000001")

ASSISTANT_NAME = "BoonTrack Business Concierge — Layanan Orkestrasi & Solusi Digital PT Boontrack Inovasi Digital"
ASSISTANT_NAME_EN = "BoonTrack Business Concierge — Enterprise Orchestration & Digital Solutions PT Boontrack Inovasi Digital"

FOOTER_HELP_TEXT = "Ketik 'BANTUAN' untuk berbicara langsung dengan tim representatif kami."
FOOTER_HELP_TEXT_EN = "Type 'HELP' to connect directly with our human representative."

ONBOARDING_LEAD_KEYWORDS = [
    "solution architect",
    "audit otomasi bisnis",
    "klaim review arsitektur",
]

ONBOARDING_LEAD_CONFIRMATION_RESPONSE = (
    "Halo! Terima kasih telah melengkapi formulir audit otomasi bisnis di BoonTrack. 🚀\n\n"
    "Data bisnis dan kebutuhan Anda sudah berhasil dicatat di control plane kami. "
    "Tim Solution Architect kami sedang meninjau rancangan integrasi dan menyiapkan simulasi demo pilot 14 hari Anda.\n\n"
    "Representatif kami akan segera menghubungi Anda. Jika ingin konfirmasi jadwal demo lebih cepat, "
    "Anda juga dapat langsung chat tim kami via:\n"
    "👉 https://wa.me/6281977655099?text=Halo%2C%20saya%20sudah%20mengisi%20form%20audit%20BoonTrack%20dan%20ingin%20jadwalkan%20demo%20pilot%20segera.\n\n"
    "Mohon ditunggu sebentar ya!"
)

BANTUAN_REPRESENTATIVE_RESPONSE = (
    "Halo! Untuk berbicara langsung dengan tim representatif kami, silakan klik tautan berikut:\n"
    "👉 https://wa.me/6281977655099"
)

BOONTRACK_SHOP_URL = "https://boontrack.shop"
ONLINEBOOST_BUNDLING_URL = "https://onlineboost.boontrack.shop/p/tiket-inkubasi-onlineboost-batch-1"

PLATFORM_KEYWORD_YT_RESPONSE = (
    "Halo! Terima kasih sudah menyimak video YouTube BoonTrack. 🚀\n\n"
    "Anda dapat daftar gratis dan langsung mencoba BoonTrack Shop di:\n"
    f"👉 {BOONTRACK_SHOP_URL}\n\n"
    "Tersedia juga program kolaborasi promo bundling 1 tahun bersama OnlineBoost Founding Batch 1:\n"
    f"👉 {ONLINEBOOST_BUNDLING_URL}"
)

PLATFORM_KEYWORD_STUDIO_RESPONSE = (
    "Halo! Untuk eksplorasi Studio, demo interaktif, dan info paket resmi BoonTrack Shop, "
    "silakan daftar gratis di:\n"
    f"👉 {BOONTRACK_SHOP_URL}\n\n"
    "Jika tertarik dengan program kolaborasi promo bundling 1 tahun bersama OnlineBoost Founding Batch 1, "
    "detail resminya tersedia di:\n"
    f"👉 {ONLINEBOOST_BUNDLING_URL}"
)

PLATFORM_TRANSACTION_GUARD_RESPONSE = (
    "Untuk keamanan, pertanyaan terkait pembayaran, settlement, refund, aktivasi akun, "
    "atau kredensial tidak diproses oleh asisten AI. "
    "Gunakan format resmi `AKTIVASI BT-XXXX` untuk aktivasi atau ketik `BANTUAN` untuk terhubung dengan tim kami."
)

PLATFORM_CONCIERGE_SYSTEM_PROMPT = (
    "Anda adalah asisten resmi BoonTrack (PT Boontrack Inovasi Digital). "
    "Jawab pertanyaan umum hanya berdasarkan informasi resmi BoonTrack: platform orkestrasi bisnis, "
    "BoonTrack Shop (https://boontrack.shop), WhatsApp Business API resmi Meta, POS, IoT Doorlock, "
    "dan kolaborasi promo bundling 1 tahun bersama OnlineBoost Founding Batch 1 "
    "(https://onlineboost.boontrack.shop/p/tiket-inkubasi-onlineboost-batch-1). "
    "WAJIB singkat maksimal 2-3 kalimat. DILARANG membahas/mengonfirmasi status pembayaran, "
    "settlement, refund, aktivasi akun, OTP, token, atau kredensial apa pun."
)

MAX_PLATFORM_AI_SENTENCES = 3
MAX_PLATFORM_AI_CHARS = 480

YT_KEYWORD_PATTERN = re.compile(
    r"(?i)(\byt\b|lihat\s+video\s+di\s+youtube|tertarik\s+coba\s+shop)"
)
STUDIO_KEYWORD_PATTERN = re.compile(r"(?i)\b(studio|demo|pricing)\b")
SENSITIVE_PLATFORM_PATTERN = re.compile(
    r"(?i)(\bpembayaran\b|\bbayar\b|\bpayment\b|\bsettlement\b|\blunas\b|\brefund\b|"
    r"\binvoice\b|\btagihan\b|\btransfer\b|\bqris\b|\baktivasi\b|\bactivation\b|"
    r"\botp\b|\btoken\b|\bapi[\s_-]?key\b|\bsecret\b|\bpassword\b|\bkredensial\b|\bcredential\b)"
)
PURE_GREETING_PATTERN = re.compile(
    r"(?i)^(?:(?:halo|hai|hi|hello|hey|p|tes|test)"
    r"(?:\s+(?:there|all|team|boontrack|good\s+(?:morning|afternoon|evening)|"
    r"selamat\s+(?:pagi|siang|sore|malam)|pagi|siang|sore|malam))?"
    r"|(?:selamat\s+(?:pagi|siang|sore|malam)|good\s+(?:morning|afternoon|evening)"
    r"|assalamu'?alaikum|start|menu))[!.,\s]*$"
)


def _bound_concierge_reply(text: str) -> str:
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
    bounded = " ".join(s.strip() for s in sentences[:MAX_PLATFORM_AI_SENTENCES] if s.strip())
    if len(bounded) > MAX_PLATFORM_AI_CHARS:
        cutoff = bounded[: MAX_PLATFORM_AI_CHARS - 1].rsplit(" ", 1)[0].strip()
        bounded = (cutoff or bounded[: MAX_PLATFORM_AI_CHARS - 1]).rstrip(".,;:") + "…"
    return bounded

# Rule-based regex patterns for English language detection
ENGLISH_PATTERNS = [
    r"\bhello\b",
    r"\bhi\b",
    r"\bhey\b",
    r"\bhi\s+boontrack\b",
    r"\binterested\b",
    r"\bactivation\b",
    r"\benglish\b",
    r"\benterprise\s+solutions?\b",
    r"\bcustom\s+app\b",
    r"\bpricing\b",
    r"\bfeatures?\b",
    r"\bhow\s+to\b",
    r"\bwhat\s+is\b",
    r"\bhelp\b",
]


def detect_language(text: str) -> str:
    """
    Rule-based language detector for inbound messages.
    Returns 'en' if English greeting, prefilled inquiry, or keywords are matched,
    otherwise defaults to 'id'.
    """
    if not text or not isinstance(text, str):
        return "id"
    lower = text.lower()
    for pattern in ENGLISH_PATTERNS:
        if re.search(pattern, lower):
            return "en"
    return "id"


class PlatformAssistantEngine:
    """
    Official Platform Assistant Engine serving inbound conversations on the official WABA number.
    Ensures strict adherence to Meta Cloud API policies and ADR REV-1 security contracts.
    """

    def __init__(self):
        self.name = ASSISTANT_NAME
        self.name_en = ASSISTANT_NAME_EN

    def _format_catalog_reply(self, catalog_data: Dict[str, Any]) -> str:
        solutions = catalog_data.get("solutions", [])
        lines = [
            f"Halo! Saya *{self.name}*.",
            "",
            "Berikut adalah portofolio solusi resmi platform BoonTrack:",
        ]
        for idx, s in enumerate(solutions, 1):
            lines.append(f"{idx}. *{s['name']}*")
            lines.append(f"   {s['description']}")
        lines.append("")
        lines.append("Untuk eksplorasi portofolio solusi, rancang otomatisasi, & informasi resmi, silakan kunjungi website kami di:")
        lines.append("👉 https://boontrack.com")
        return "\n".join(lines)

    def _format_catalog_reply_en(self, catalog_data: Optional[Dict[str, Any]] = None) -> str:
        lines = [
            f"Hello! I am the *{self.name_en}*.",
            "",
            "Here is the official solutions portfolio of the BoonTrack enterprise platform:",
            "1. *BoonTrack Platform Orchestration*",
            "   Unified enterprise digital orchestration for multi-channel integration, automated workflow state machines, and real-time transaction processing.",
            "2. *WhatsApp Business API (Official Meta WABA)*",
            "   Official high-speed Meta Cloud API integration with verified green badge, interactive messaging (CTA/Quick Reply), and enterprise SLA.",
            "3. *BoonTrack POS (Point of Sale)*",
            "   Smart multi-outlet cloud POS system for retail & FnB with centralized catalog management and automated payment reconciliation.",
            "4. *IoT Doorlock & Smart Access Control*",
            "   Hardware-to-cloud access control with dynamic QR Code and RFID for gyms, co-working spaces, and modern offices.",
            "5. *BoonTrack Shop (Commerce Engine)*",
            "   Sub-second instant e-commerce storefront for physical and digital goods with WhatsApp checkout and automated QRIS payments.",
            "",
            "To explore our solutions portfolio, design custom automations, & learn more, please visit our official website at:",
            "👉 https://boontrack.com",
        ]
        return "\n".join(lines)

    def _format_shipping_reply(self, rates_data: Dict[str, Any]) -> str:
        origin = rates_data.get("origin")
        destination = rates_data.get("destination")
        weight_kg = rates_data.get("weight_kg", 1)
        rates = rates_data.get("rates", [])

        lines = [
            f"📦 *Estimasi Tarif Pengiriman Publik ({origin} ➔ {destination})*",
            f"Berat hitung: {weight_kg} kg",
            "",
        ]
        for r in rates:
            cost_str = f"Rp {r['cost']:,}".replace(",", ".")
            lines.append(f"• *{r['courier']}* ({r['service']}): {cost_str} (Estimasi: {r['etd']})")
        lines.append("")
        lines.append(rates_data.get("notes", "Tarif resmi acuan publik BoonTrack."))
        return "\n".join(lines)

    def _format_jobs_reply(self, jobs_data: Dict[str, Any]) -> str:
        jobs = jobs_data.get("jobs", [])
        lines = [
            "💼 *Peluang Karir Resmi Ekosistem BoonTrack*",
            f"Ditemukan {len(jobs)} posisi terbuka:",
            "",
        ]
        for j in jobs:
            lines.append(f"• *{j['title']}* ({j['type']})")
            lines.append(f"  Divisi: {j['department']} | Lokasi: {j['location']}")
            lines.append(f"  Kualifikasi: {j['requirements']}")
            lines.append("")
        lines.append(f"Kirim CV dan portofolio Anda ke: {jobs_data.get('contact_hr', 'hr@boontrack.com')}")
        lines.append(f"Portal resmi: {jobs_data.get('application_portal', 'https://careers.boontrack.com')}")
        return "\n".join(lines).strip()

    def _format_general_greeting(self) -> str:
        return (
            f"Halo! Saya *{self.name}*.\n\n"
            "Ada yang bisa kami bantu seputar solusi orkestrasi bisnis, aktivasi akun, integrasi WhatsApp Business API, atau layanan BoonTrack Shop hari ini?\n\n"
            "Untuk eksplorasi solusi platform, rancang otomatisasi, & informasi resmi, silakan kunjungi website kami di:\n"
            "👉 https://boontrack.com"
        )

    def _format_general_greeting_en(self) -> str:
        return (
            f"Hello! I am the *{self.name_en}*.\n\n"
            "How can we assist you with enterprise business orchestration, account activation, WhatsApp Business API integration, or BoonTrack Shop solutions today?\n\n"
            "To explore our solutions portfolio, design custom automations, & learn more, please visit our official website at:\n"
            "👉 https://boontrack.com"
        )

    def _format_kelasbos_consulting_reply(self, data: Dict[str, Any]) -> str:
        """
        Formats response with Fahami Digital Concierge persona:
        - Tone: Profesional, direct, edukatif, orientasi konsultasi bisnis.
        - Strict Guard: Fixed prices (no modification), only AVAILABLE slots.
        """
        services = data.get("services", [])
        slots = data.get("available_slots", [])
        booking_url = data.get("booking_url", "https://shop.boontrack.com/kelasbos")

        lines = [
            "Halo! Saya *Concierge Konsultasi Bisnis Kelas Bos (Fahami Digital)*.",
            "",
            "Kami mendampingi pelaku bisnis, UKM, dan brand untuk scale-up melalui perbaikan funnel konversi, sistem automasi WhatsApp, dan strategi paid traffic berbasis data nyata.",
            "",
            "📋 *Paket Layanan Konsultasi & Mentoring Resmi:*",
        ]

        for idx, s in enumerate(services, 1):
            price_val = int(s.get("price") or s.get("promo_price") or 0)
            cost_str = f"Rp {price_val:,}".replace(",", ".")
            title = s.get("title") or s.get("name")
            desc = s.get("description", "")
            lines.append(f"{idx}. *{title}* — {cost_str}")
            if desc:
                lines.append(f"   _{desc[:95]}..._" if len(desc) > 95 else f"   _{desc}_")

        lines.append("")
        lines.append("🗓️ *Jadwal Sesi Tersedia (Status: AVAILABLE):*")
        
        if slots:
            # Show up to 4 available upcoming slots
            for slot in slots[:4]:
                s_date = str(slot.get("slot_date"))
                s_time = slot.get("start_time")
                lines.append(f"• Tanggal {s_date}, Pukul {s_time} WIB (Tersedia)")
        else:
            lines.append("• Slot konsultasi minggu ini dapat dipilih langsung melalui kalender etalase.")

        lines.append("")
        lines.append("🔒 *Alur Pemesanan & Penguncian Slot:*")
        lines.append("1. Kunjungi etalase resmi:")
        lines.append(f"   👉 {booking_url}")
        lines.append("2. Pilih paket dan tentukan tanggal & jam sesi yang masih AVAILABLE.")
        lines.append("3. Lengkapi formulir & selesaikan pembayaran QRIS untuk mengunci slot (BOOKED).")
        lines.append("")
        lines.append("_Catatan: Seluruh tarif layanan bersifat tetap sesuai katalog resmi dan slot sesi dikunci otomatis setelah verifikasi pembayaran._")

        return "\n".join(lines).strip()

    async def generate_response(
        self,
        user_text: str,
        context: TrustedSessionContext,
        is_first_message: bool = False,
    ) -> str:
        """
        Generates conversational response using intent routing, public read tools via gateway,
        and Meta compliance formatting with dual-language (ID/EN) support.
        """
        clean_text = user_text.strip()
        lower_text = clean_text.lower()
        lang = detect_language(clean_text)
        logger.info(f"[PLATFORM_ASSISTANT] Processing inquiry ({lang}) for context {context.context_id}: '{clean_text[:60]}'")

        reply_body = ""

        # Intent -1: Storefront Context-Aware Sales Tag (Ref: tenant#product)
        from app.services.waba_sales_service import (
            extract_storefront_ref,
            get_storefront_product_context,
            build_context_aware_first_response
        )
        ref_match = extract_storefront_ref(clean_text)
        if ref_match:
            t_slug, p_slug = ref_match
            storefront_ctx = get_storefront_product_context(t_slug, p_slug)
            if storefront_ctx:
                return build_context_aware_first_response(storefront_ctx)

        # Intent -0.5: Onboarding Pilot Lead Intent Handler
        # Mendeteksi pesan lead dari form onboarding (audit otomasi bisnis, solution architect, klaim review arsitektur).
        # Mencegah menu greeting default / link onboarding ulang.
        if any(kw in lower_text for kw in ONBOARDING_LEAD_KEYWORDS):
            logger.info(f"[PLATFORM_ASSISTANT] Onboarding lead intent detected from text: '{clean_text[:50]}'. Returning structured confirmation.")
            return ONBOARDING_LEAD_CONFIRMATION_RESPONSE

        # Intent -0.4: Human Representative Escalation (BANTUAN)
        elif "bantuan" in lower_text or re.search(r"\bbantuan\b", lower_text):
            logger.info(f"[PLATFORM_ASSISTANT] BANTUAN escalation detected from text: '{clean_text[:50]}'. Returning representative link.")
            return BANTUAN_REPRESENTATIVE_RESPONSE

        # Intent -0.3: Deterministic 0-token Keyword Router (YT / STUDIO / DEMO / PRICING)
        is_portfolio_compound = any(
            kw in lower_text for kw in ("portfolio", "portofolio", "enterprise solutions", "solusi bisnis")
        )
        if YT_KEYWORD_PATTERN.search(clean_text):
            logger.info("[PLATFORM_ASSISTANT] Deterministic YT keyword route matched (0 LLM tokens).")
            reply_body = PLATFORM_KEYWORD_YT_RESPONSE
        elif STUDIO_KEYWORD_PATTERN.search(clean_text) and not is_portfolio_compound:
            logger.info("[PLATFORM_ASSISTANT] Deterministic STUDIO/DEMO/PRICING keyword route matched (0 LLM tokens).")
            reply_body = PLATFORM_KEYWORD_STUDIO_RESPONSE

        # Intent -0.2: Strict Non-LLM Guard for payment/settlement/activation/credentials
        elif SENSITIVE_PLATFORM_PATTERN.search(clean_text) and not is_portfolio_compound:
            logger.info("[PLATFORM_ASSISTANT] Sensitive transaction/credential inquiry blocked from LLM.")
            reply_body = PLATFORM_TRANSACTION_GUARD_RESPONSE

        # Intent 0: Kelas Bos / Business Consulting Inquiry (Tenant Concierge)
        elif (
            any(kw in lower_text for kw in [
                "kelasbos", "kelas bos", "fahami", "fahami digital", "konsultasi bisnis",
                "audit funnel", "audit bisnis", "mentoring bisnis", "jadwal konsultasi",
                "booking kelas", "booking sesi", "scale up bisnis"
            ])
            or context.metadata.get("tenant_slug") == "kelasbos"
        ):
            consulting_data = execute_public_tool(
                "get_tenant_consulting_catalog_and_slots",
                context=context,
                tenant_slug="kelasbos"
            )
            reply_body = self._format_kelasbos_consulting_reply(consulting_data)

        # Intent 1: Catalog & Solutions Inquiry (Bilingual keywords)
        elif (
            any(kw in lower_text for kw in [
                "katalog", "solusi", "layanan", "fitur", "produk", "pos", "iot",
                "doorlock", "shop", "waba", "whatsapp", "paket", "harga", "kelebihan",
                "catalog", "solutions", "solution", "portfolio", "features", "products", "pricing", "services", "interested"
            ])
        ):
            if lang == "en":
                reply_body = self._format_catalog_reply_en()
            else:
                catalog_data = execute_public_tool("get_public_solution_catalog", context=context)
                reply_body = self._format_catalog_reply(catalog_data)

        # Intent 2: Shipping Rate Inquiry
        elif any(kw in lower_text for kw in ["ongkir", "tarif", "pengiriman", "ekspedisi", "ongkos kirim", "shipping"]):
            origin = "Jakarta"
            destination = "Bandung" if "bandung" in lower_text else ("Surabaya" if "surabaya" in lower_text else "Jakarta")
            weight = 1000
            
            weight_match = re.search(r"(\d+)\s*(?:kg|kilo|gram|g)", lower_text)
            if weight_match:
                val = int(weight_match.group(1))
                weight = val * 1000 if "kg" in weight_match.group(0) or "kilo" in weight_match.group(0) else val

            rates_data = execute_public_tool(
                "check_shipping_rates",
                context=context,
                origin=origin,
                destination=destination,
                weight=weight,
            )
            reply_body = self._format_shipping_reply(rates_data)

        # Intent 3: Job & Career Inquiry
        elif any(kw in lower_text for kw in ["loker", "karir", "career", "lowongan", "kerja", "rekrutmen"]):
            keyword = ""
            if "engineer" in lower_text or "tech" in lower_text or "developer" in lower_text:
                keyword = "Engineer"
            elif "cs" in lower_text or "support" in lower_text or "operasi" in lower_text:
                keyword = "Operations"
            
            jobs_data = execute_public_tool("search_public_jobs", context=context, keyword=keyword)
            reply_body = self._format_jobs_reply(jobs_data)

        # Intent 4: Pure Greeting (deterministic) or General Question (Bounded AI Concierge)
        else:
            if PURE_GREETING_PATTERN.match(clean_text):
                reply_body = (
                    self._format_general_greeting_en()
                    if lang == "en"
                    else self._format_general_greeting()
                )
            else:
                ai_reply = None
                try:
                    from app.services.ai_gateway.gateway import ai_gateway
                    from app.services.ai_gateway.models import AgentProfile

                    raw_ai = await ai_gateway.generate_for_agent(
                        agent_profile=AgentProfile.PLATFORM_SUPPORT,
                        user_message=clean_text,
                        system_prompt=PLATFORM_CONCIERGE_SYSTEM_PROMPT,
                        context={
                            "ownership_domain": "PLATFORM",
                            "feature": "platform_bounded_concierge",
                            "max_sentences": MAX_PLATFORM_AI_SENTENCES,
                            "max_chars": MAX_PLATFORM_AI_CHARS,
                        },
                    )
                    if raw_ai and isinstance(raw_ai, str):
                        ai_reply = _bound_concierge_reply(raw_ai)
                except Exception as ai_err:
                    logger.warning(f"[PLATFORM_ASSISTANT] Bounded AI concierge fallback: {ai_err}")

                if ai_reply:
                    reply_body = ai_reply
                else:
                    reply_body = (
                        self._format_general_greeting_en()
                        if lang == "en"
                        else self._format_general_greeting()
                    )

        # Meta Compliance Policy: Append assistance footer on first message
        if is_first_message:
            footer = FOOTER_HELP_TEXT_EN if lang == "en" else FOOTER_HELP_TEXT
            reply_body = f"{reply_body}\n\n{footer}"

        return reply_body.strip()


# Module-level singleton
platform_assistant_engine = PlatformAssistantEngine()
