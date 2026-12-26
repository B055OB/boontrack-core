"""app/services/unified_conversation_service.py
Unified Conversation Engine (Storefront Webchat & Evolution WhatsApp Gateway).

Menjamin:
1. Engine deterministik terpadu antara Webchat (shop.boontrack.com/[slug]) dan WhatsApp (Evolution API).
2. 3 Static Welcome Buttons berbasis 6 Kategori Bisnis Resmi (PHYSICAL, FOOD, FIELD_SERVICE, PROFESSIONAL_SERVICE, DIGITAL, CREATOR_AGENCY).
3. Zero-Hallucination Safe Guard:
   - Data produk riil dari Supabase (tabel products & bookings).
   - Katalog kosong -> Pesan resmi & alihkan ke status CS unassigned.
   - Produk di luar database -> Respons sopan penolakan & trigger antrean CS unassigned.
   - Suhu LLM terkunci di temperature: 0.0 (deterministik murni).
"""

import re
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple

from app.services.onboarding_service import onboarding_service
from app.services.whatsapp_service import get_tenant_products_from_db
from app.services.rotary_routing_service import rotary_routing_service
from app.services.ai_engine import commerce_ai_engine

logger = logging.getLogger("UNIFIED_CONVERSATION_ENGINE")

# 6 Kategori Bisnis Resmi & 3 Tombol Statis Default
CATEGORY_WELCOME_BUTTONS: Dict[str, List[str]] = {
    "PHYSICAL": [
        "📦 Cek Katalog & Promo",
        "🚚 Cek Ongkir & Resi",
        "💬 Hubungi Live CS",
    ],
    "FOOD": [
        "🛵 Pesan Antar (Delivery)",
        "🥡 Ambil di Resto (Takeaway)",
        "📍 Lokasi & Jam Dapur",
    ],
    "FIELD_SERVICE": [
        "📅 Jadwalkan Servis/Teknisi",
        "💰 Tarif & Area Layanan",
        "🛠️ Konsultasi CS",
    ],
    "PROFESSIONAL_SERVICE": [
        "📝 Jadwal Konsultasi/Janji Temu",
        "📋 Portofolio & Brief",
        "🚗 Simulasi/Paket Layanan",
    ],
    "DIGITAL": [
        "⚡ Akses Download & Materi",
        "🔑 Kendala Akun & Lisensi",
        "📚 Kurikulum Produk",
    ],
    "CREATOR_AGENCY": [
        "📊 Rate Card & Paket Endorse",
        "📦 Kirim Brief/Sampel",
        "📅 Jadwal Live Talent",
    ],
}

CATEGORY_WELCOME_BUTTONS["PUBLIC_SERVICE"] = [
    "🏛️ Syarat Layanan & Surat",
    "📱 Aktivasi IKD / KTP Online",
    "📝 Lapor / Aduan Warga",
]

EMPTY_CATALOG_MESSAGE = (
    "Halo! Katalog produk/layanan kami sedang disiapkan oleh admin. "
    "Ada yang bisa kami bantu secara langsung?"
)

UNKNOWN_PRODUCT_MESSAGE = (
    "Mohon maaf Kak, varian/produk tersebut belum tersedia di katalog kami. "
    "Pertanyaan Kakak kami teruskan ke tim admin ya."
)

GREETING_TRIGGERS = {
    "halo", "halo kak", "halo min", "hai", "hai kak", "hi", "pagi", "selamat pagi",
    "siang", "selamat siang", "sore", "selamat sore", "malam", "selamat malam",
    "assalamualaikum", "assalam", "permisi", "tes", "test", "ping", "p", "start",
    "menu", "bantuan", "info", "mulai", "greeting"
}

PRODUCT_INQUIRY_KEYWORDS = [
    "ada", "apakah ada", "punya", "jual", "ready", "apakah jual", "varian",
    "tersedia", "stok", "stock", "beli", "order", "mau cari", "nyari", "apakah menyediakan"
]


def resolve_tumbuh_kembang_product(
    query_text: str,
    history: Optional[List[Dict[str, Any]]] = None,
    catalog: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Resolves matching product for tumbuh-kembang-anak from current query or previous conversation turns."""
    cat = catalog or []
    q_low = str(query_text or "").lower()

    product_patterns = [
        (("happyeating", "gtm", "mpasi", "anti-gtm", "anti gtm", "makan"), ["happyeating"]),
        (("panduan", "stimulasi", "cerdas", "modul", "ebook", "e-book"), ["panduan-stimulasianakcerdas"]),
        (("play", "grow", "cirebon"), ["play-n-grow-cirebon"]),
        (("klinis", "dokter anak", "screening dokter", "skrining dokter"), ["konsultasi-dokter"]),
        (("eat", "grow", "konsul chat", "chat gtm", "harys"), ["eat-and-grow-konsultasi-chat-gtm-anak"]),
    ]

    # 1. Check current query
    for keywords, target_slugs in product_patterns:
        if any(kw in q_low for kw in keywords):
            for p in cat:
                p_slug = str(p.get("slug") or p.get("id") or "").lower()
                if any(ts in p_slug for ts in target_slugs):
                    return p

    # 2. Check history
    if history and isinstance(history, list):
        for msg in reversed(history[-5:]):
            h_text = str(msg.get("content") or msg.get("text") or msg.get("message") or "").lower()
            for keywords, target_slugs in product_patterns:
                if any(kw in h_text for kw in keywords):
                    for p in cat:
                        p_slug = str(p.get("slug") or p.get("id") or "").lower()
                        if any(ts in p_slug for ts in target_slugs):
                            return p

    # 3. Default to primary product or catalog[0]
    for p in cat:
        if str(p.get("slug") or "") in ("happyeating", "eat-and-grow-konsultasi-chat-gtm-anak"):
            return p
    return cat[0] if cat else {}



def normalize_business_category(category_input: Optional[str]) -> str:
    """Normalisasi string kategori ke 6 kategori kanonikal."""
    raw = str(category_input or "").strip().upper()
    if not raw:
        return "PHYSICAL"

    if any(k in raw for k in ("PUBLIC_SERVICE", "B2G", "GOV", "KELURAHAN", "DESA", "LAYANAN_PUBLIK", "CIVIC", "PEMKOT")):
        return "PUBLIC_SERVICE"
    if any(k in raw for k in ("FOOD", "FNB", "CULINARY", "RESTO", "KULINER", "MAKANAN", "MINUMAN", "DAPUR")):
        return "FOOD"
    if any(k in raw for k in ("FIELD_SERVICE", "FIELD", "SERVICE_FIELD", "TOREN", "TEKNISI", "SERVIS", "REPARASI", "AC", "SEDOT")):
        return "FIELD_SERVICE"
    if any(k in raw for k in ("PROFESSIONAL_SERVICE", "PRO_SERVICE", "PROFESSIONAL", "CONSULTANT", "KONSULTAN", "AGENCY_PRO", "LEGAL", "KLINIK", "DOKTER")):
        return "PROFESSIONAL_SERVICE"
    if any(k in raw for k in ("DIGITAL", "DIGITAL_PRODUCT", "COURSE", "EBOOK", "SOFTWARE", "SAAS", "LICENSE", "LISENSI", "KELAS", "MASTERCLASS")):
        return "DIGITAL"
    if any(k in raw for k in ("CREATOR_AGENCY", "CREATOR", "TALENT", "ENDORSE", "INFLUENCER", "KOL", "UGC", "MANAGEMENT")):
        return "CREATOR_AGENCY"
    if any(k in raw for k in ("PHYSICAL", "PHYSICAL_RETAIL", "RETAIL", "COMMERCE", "PRODUK", "FASHION", "SKINCARE", "HERBAL")):
        return "PHYSICAL"

    return "PHYSICAL"


def get_welcome_buttons_for_category(category: str) -> List[str]:
    """Mengambil 3 welcome buttons statis sesuai kategori bisnis (returns isolated list copy)."""
    canon_cat = normalize_business_category(category)
    return list(CATEGORY_WELCOME_BUTTONS.get(canon_cat, CATEGORY_WELCOME_BUTTONS["PHYSICAL"]))


class UnifiedConversationEngine:
    """
    Engine Percakapan Terpadu & Deterministik untuk Seluruh Channel (Webchat & WhatsApp).
    """

    @staticmethod
    def is_initial_greeting(message: str, history: Optional[List[Dict[str, Any]]] = None) -> bool:
        """Mendeteksi apakah percakapan merupakan sapaan awal pembuka."""
        # JIKA SUDAH ADA RIWAYAT OBROLAN, BUKAN INITIAL GREETING!
        if history and len(history) > 0:
            return False
        clean_msg = re.sub(r"[^\w\s]", "", message.lower()).strip()
        if not clean_msg:
            return True
        if clean_msg in GREETING_TRIGGERS:
            return True
        # Jika belum ada riwayat obrolan dan pesan pendek (< 15 karakter)
        if not history and len(clean_msg) <= 12 and any(clean_msg.startswith(g) for g in ["halo", "hai", "hi", "selamat"]):
            return True
        return False

    @staticmethod
    def detect_unlisted_product_inquiry(message: str, catalog: List[Dict[str, Any]]) -> Tuple[bool, Optional[str]]:
        """
        Mendeteksi jika pelanggan menanyakan produk/varian tertentu yang TIDAK ada di katalog riil.
        Returns: (is_unknown_inquiry, candidate_query)
        """
        if not catalog:
            return False, None

        clean_text = message.lower().strip()
        # Jika pertanyaan umum menanyakan produk/katalog yang tersedia, jangan anggap unlisted product
        if any(g in clean_text for g in ["apa saja", "apa ja", "daftar produk", "katalog", "list produk", "semua produk", "produk apa", "tanya produk", "produk yang tersedia"]):
            return False, None

        has_inquiry_intent = any(re.search(rf"\b{re.escape(kw)}\b", clean_text) for kw in PRODUCT_INQUIRY_KEYWORDS)
        if not has_inquiry_intent:
            return False, None

        # Kumpulkan seluruh kata kunci produk yang ada di database
        catalog_tokens = set()
        for item in catalog:
            title = str(item.get("title") or item.get("name") or "").lower()
            desc = str(item.get("description") or "").lower()
            # Tokenize title & desc
            tokens = re.findall(r"\b[a-z0-9_-]{3,}\b", title + " " + desc)
            catalog_tokens.update(tokens)

        # Cari token dalam pertanyaan user yang mengindikasikan nama objek/produk
        user_words = [w for w in re.findall(r"\b[a-z0-9_-]{3,}\b", clean_text) if w not in {
            "apakah", "ada", "punya", "jual", "ready", "kak", "min", "saya", "mau",
            "cari", "tolong", "bisa", "berapa", "harga", "untuk", "dan", "atau",
            "yang", "ini", "itu", "nya", "apakah", "kami", "dong", "gan", "sis", "stok",
            "halo", "tanya", "produk", "layanan", "jasa", "apa", "saja", "tersedia", "katalog", "daftar"
        }]

        # Jika user menyebutkan kata benda/produk spesifik (>= 1 kata)
        if user_words:
            # Hitung apakah ada token yang cocok dengan katalog
            matches = [w for w in user_words if w in catalog_tokens]
            # Jika user menanyakan produk spesifik dan sama sekali tidak ada yang match di katalog
            if not matches:
                return True, " ".join(user_words)

        return False, None

    async def process_chat(
        self,
        tenant_slug: str,
        message: str,
        sender_id: str,
        sender_name: str = "Pelanggan",
        channel: str = "webchat",
        history: Optional[List[Dict[str, Any]]] = None,
        button_id: Optional[str] = None,
        image_base64: Optional[str] = None,
        mime_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Memproses pesan secara deterministik:
        1. Resolve profile tenant & kategori bisnis.
        2. Ambil data produk riil dari Supabase.
        3. Validasi greeting awal -> Kembalikan sapaan resmi + 3 tombol statis.
        4. Guardrail katalog kosong -> Respon resmi & mutasi ke status unassigned.
        5. Guardrail produk di luar database -> Respon penolakan & mutasi ke status unassigned.
        6. Interceptor tombol cepat & booking jasa.
        7. LLM inference deterministik (temperature: 0.0) / Multimodal visual pipeline.
        """
        clean_slug = str(tenant_slug or "").strip().lower()
        if not clean_slug:
            return {"reply_text": "Halo! Silakan hubungi admin toko melalui tautan resmi kami.", "buttons": []}
        q = (message or "").strip()
        if image_base64 and (not q or q == "[Gambar diterima]"):
            q = "Tolong analisa gambar ini sesuai konteks toko."
        q_lower = q.lower()

        from app.services.whatsapp_service import normalize_phone_number, get_supabase
        clean_phone = normalize_phone_number(sender_id) if any(c.isdigit() for c in str(sender_id)) else str(sender_id)
        supabase = get_supabase()

        # Step 0A: Auto-load Conversation History jika belum disediakan (Single Source of Truth)
        if (history is None or len(history) == 0) and clean_phone:
            try:
                from app.services.conversation_history_service import get_recent_chat_history
                history = await get_recent_chat_history(clean_slug, clean_phone, limit=10)
            except Exception as _hist_err:
                logger.debug(f"[UNIFIED ENGINE HISTORY FETCH WARN] {_hist_err}")

        # Step 0: Inbound Message Drop saat Paused / Handover to Human
        if supabase and clean_phone:
            try:
                s_res = (
                    supabase.from_("conversation_sessions")
                    .select("id, current_state, is_paused, paused_until, paused_at, paused_by")
                    .eq("tenant_id", clean_slug)
                    .eq("user_identifier", clean_phone)
                    .maybe_single()
                    .execute()
                )
                if s_res and s_res.data:
                    s_data = s_res.data
                    is_state_paused = s_data.get("current_state") in ("HANDOVER_TO_HUMAN", "PAUSED")
                    is_flag_paused = bool(s_data.get("is_paused"))
                    p_until = s_data.get("paused_until")
                    is_active_pause = False
                    if is_state_paused or is_flag_paused:
                        if p_until:
                            try:
                                p_dt = datetime.fromisoformat(str(p_until).replace("Z", "+00:00"))
                                if p_dt > datetime.now(timezone.utc):
                                    is_active_pause = True
                            except Exception:
                                is_active_pause = True
                        else:
                            is_active_pause = True

                    clean_p = "".join(c for c in str(clean_phone or "") if c.isdigit())
                    is_core_tester = clean_p in ("6281215567168", "081215567168", "81215567168") or clean_p.endswith("81215567168")

                    if is_active_pause and not is_core_tester:
                        logger.info(
                            f"[UNIFIED CONVERSATION ENGINE] Sesi untuk '{clean_phone}' (tenant='{clean_slug}') "
                            f"sedang dalam status HANDOVER_TO_HUMAN/PAUSED hingga {p_until}. "
                            "DROP inbound message agar owner/CS manusia membalas manual."
                        )
                        return {
                            "success": True,
                            "reply": None,
                            "reply_text": None,
                            "tenant_slug": clean_slug,
                            "business_category": "DIGITAL",
                            "action": "DROP_PAUSED",
                            "bot_paused": True,
                            "current_state": "HANDOVER_TO_HUMAN",
                            "type": "NONE",
                            "unassigned_triggered": False,
                        }
            except Exception as _chk_err:
                logger.warning(f"[SESSION_PAUSE_CHECK_WARN] {_chk_err}")

        # 0.5. PUBLIC SERVICE / B2G TENANT INTERCEPTOR (Kelurahan Margasari, etc.)
        if (
            clean_slug in ("margasari", "kelurahan-margasari", "kelurahan-indra", "bale-pananggeuhan", "bale_pananggeuhan")
        ):
            from app.modules.public_services.service import public_service_service
            res = await public_service_service.handle_query(
                user_text=q,
                user_id=clean_phone,
                session_id=f"{channel}:{clean_phone}",
                channel=channel,
                tenant_id=clean_slug
            )
            reply_text = res.get("reply", "")
            return {
                "success": True,
                "reply": reply_text,
                "reply_text": reply_text,
                "tenant_slug": clean_slug,
                "business_category": "PUBLIC_SERVICE",
                "quick_actions": get_welcome_buttons_for_category("PUBLIC_SERVICE"),
                "action": "PUBLIC_SERVICE_INFO",
                "type": "TEXT",
                "ticket": res.get("ticket"),
                "unassigned_triggered": False,
            }

        # 1. Resolve Tenant Profile & Kategori Bisnis
        details = onboarding_service.get_tenant_details_by_slug(clean_slug) or {}
        tenant_obj = details.get("tenant", {}) if details else {}
        persona = details.get("persona", {}) if details else {}
        ai_k = details.get("ai_knowledge", {}) if details else {}

        raw_category = tenant_obj.get("category") or tenant_obj.get("vertical") or details.get("category") or "PHYSICAL"
        business_category = normalize_business_category(raw_category)
        welcome_buttons = get_welcome_buttons_for_category(business_category)

        store_name = tenant_obj.get("name") or clean_slug.replace("-", " ").title()
        tenant_meta = tenant_obj.get("metadata") or {}
        if not isinstance(tenant_meta, dict):
            tenant_meta = {}

        if business_category == "PUBLIC_SERVICE" or tenant_meta.get("template_code") == "PUBLIC_SERVICE_V1" or tenant_meta.get("business_type") == "B2G":
            from app.modules.public_services.service import public_service_service
            res = await public_service_service.handle_query(
                user_text=q,
                user_id=clean_phone,
                session_id=f"{channel}:{clean_phone}",
                channel=channel,
                tenant_id=clean_slug
            )
            reply_text = res.get("reply", "")
            return {
                "success": True,
                "reply": reply_text,
                "reply_text": reply_text,
                "tenant_slug": clean_slug,
                "business_category": "PUBLIC_SERVICE",
                "quick_actions": get_welcome_buttons_for_category("PUBLIC_SERVICE"),
                "action": "PUBLIC_SERVICE_INFO",
                "type": "TEXT",
                "ticket": res.get("ticket"),
                "unassigned_triggered": False,
            }

        from app.whatsapp.traffic_splitter import get_tenant_greeting_message
        welcome_msg = get_tenant_greeting_message(
            store_name=store_name,
            tenant_slug=clean_slug,
            tenant_meta=tenant_meta,
        )

        # 1.5. HANDOVER ESCALATION INTERCEPTOR (Pilihan '2', chat langsung dengan owner / Kang Sakti / CS)
        clean_q = re.sub(r"[^\w\s]", "", q_lower).strip()

        # Guard: Jika user sedang dalam sesi memilih nomor produk di katalog (misal pilih produk #2), jangan cegat sebagai handover
        is_in_product_menu = False
        try:
            from app.services.whatsapp_menu_flow_service import whatsapp_menu_flow_service
            menu_sess = whatsapp_menu_flow_service.get_session(clean_slug, clean_phone)
            if menu_sess and menu_sess.current_state in ("selecting_product", "viewing_product", "viewing_testimonials"):
                is_in_product_menu = True
        except Exception:
            pass

        from app.services.ai.grounding import is_handover_intent as check_handover_intent, HANDOVER_TRANSITION_REPLY
        has_explicit_owner_kw = check_handover_intent(q)
        is_digit_2_handover = (
            not is_in_product_menu and (
                clean_q in ("2", "2.", "dua", "opsi 2", "pilihan 2", "nomor 2", "no 2", "chat langsung", "chat owner")
                or q_lower.startswith("2 ")
            )
        )
        is_handover_intent = has_explicit_owner_kw or is_digit_2_handover

        if is_handover_intent:
            logger.info(f"[HANDOVER_TO_HUMAN] Detected escalation intent from '{clean_phone}' for tenant '{clean_slug}': '{q[:60]}'")

            # 1. Pesan konfirmasi transisi CUKUP SATU KALI SAJA
            handover_msg = HANDOVER_TRANSITION_REPLY

            # 2. Kunci State Session: HANDOVER_TO_HUMAN, is_paused = True, paused_until = now() + 24 hours
            now_dt = datetime.now(timezone.utc)
            paused_until_dt = now_dt + timedelta(hours=24)
            now_iso = now_dt.isoformat()
            session_payload = {
                "tenant_id": clean_slug,
                "session_id": f"wa_{clean_slug}_{clean_phone}",
                "channel": channel.upper(),
                "user_identifier": clean_phone,
                "current_state": "HANDOVER_TO_HUMAN",
                "is_paused": True,
                "paused_at": now_iso,
                "paused_by": "user_request_human",
                "paused_until": paused_until_dt.isoformat(),
                "updated_at": now_iso,
                "metadata": {
                    "paused_reason": "user_request_human",
                    "paused_at": now_iso,
                    "paused_by": "user_request_human",
                    "trigger_text": q[:100],
                },
            }
            if supabase and clean_phone:
                try:
                    ex = supabase.from_("conversation_sessions").select("id").eq("tenant_id", clean_slug).eq("user_identifier", clean_phone).maybe_single().execute()
                    if ex and ex.data:
                        supabase.from_("conversation_sessions").update(session_payload).eq("id", ex.data["id"]).execute()
                    else:
                        supabase.from_("conversation_sessions").insert(session_payload).execute()
                except Exception as _upsert_err:
                    logger.warning(f"[SESSION_UPSERT_WARN] {_upsert_err}")

            # 3. Mark unassigned & update Postgres conversations table
            try:
                rotary_routing_service.ensure_conversation_and_mark_unassigned(
                    tenant_id=clean_slug,
                    phone_or_session=clean_phone,
                    contact_name=sender_name,
                    reason=f"HANDOVER_TO_HUMAN: {q[:60]}"
                )
                conn = rotary_routing_service._get_connection()
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE conversations
                        SET bot_paused = TRUE, bot_mode = 'HUMAN_ACTIVE', updated_at = NOW()
                        WHERE tenant_id = %s AND (phone_number = %s OR phone_number LIKE %s);
                        """,
                        (clean_slug, clean_phone, f"%{clean_phone[-8:]}")
                    )
                    conn.commit()
                conn.close()
            except Exception as _rr_err:
                logger.warning(f"[ROTARY_HANDOVER_WARN] {_rr_err}")

            return {
                "success": True,
                "reply": handover_msg,
                "reply_text": handover_msg,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": [],
                "action": "HANDOVER_TO_HUMAN",
                "bot_paused": True,
                "current_state": "HANDOVER_TO_HUMAN",
                "type": "TEXT",
                "unassigned_triggered": True,
            }

        # 1.8 HYBRID ROUTER: Tenant 'onlineboost' (SSOT Rp 299.000 & Flow 2300801600652020)
        if not image_base64 and clean_slug == "onlineboost":
            from app.services.onlineboost_hybrid_router import onlineboost_hybrid_router
            ob_res = await onlineboost_hybrid_router.process_inbound(
                phone=sender_id,
                incoming_text=q,
                sender_name=sender_name,
                history=history,
                tenant_metadata=tenant_meta,
                send_whatsapp_outbound=False,
            )
            if ob_res and ob_res.get("reply"):
                return {
                    "success": bool(ob_res.get("success", True)),
                    "error_code": ob_res.get("error_code"),
                    "reason": ob_res.get("reason"),
                    "reply": ob_res["reply"],
                    "reply_text": ob_res["reply"],
                    "media_url": ob_res.get("media_url"),
                    "qr_code_url": ob_res.get("qr_code_url"),
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": ob_res.get("action", "STATE_TRANSITION"),
                    "current_state": ob_res.get("current_state"),
                    "type": ob_res.get("type", "TEXT"),
                    "unassigned_triggered": False,
                }

        # 2. Ambil Katalog Produk Riil dari Database Supabase
        db_name, catalog = get_tenant_products_from_db(clean_slug)
        if not catalog and details.get("products"):
            catalog = details.get("products", [])
        if db_name and not tenant_obj.get("name"):
            store_name = db_name

        # 3. Handle Greeting Awal / Percakapan Baru (hanya untuk teks murni tanpa gambar)
        is_greeting = not bool(image_base64) and (self.is_initial_greeting(q, history) or (button_id == "START_GREETING"))
        if is_greeting:
            show_menu_flag = tenant_meta.get("show_menu_on_greeting")
            if isinstance(show_menu_flag, str):
                show_menu_flag = show_menu_flag.lower() in ("true", "1", "yes")
            elif show_menu_flag is not None:
                show_menu_flag = bool(show_menu_flag)

            has_custom_greeting = bool(
                tenant_meta.get("greeting_message")
                or tenant_meta.get("custom_greeting_message")
                or tenant_meta.get("welcome_message")
                or (tenant_meta.get("ai_knowledge") or {}).get("greeting_message")
                or (tenant_meta.get("whatsapp_settings") or {}).get("greeting_message")
            )
            has_embedded_options = any(w in welcome_msg.lower() for w in ["balas 1", "balas \"1\"", "balas '1'", "1.", "1 -", "opsi 1"])

            should_append_menu = (
                show_menu_flag is True
                or (show_menu_flag is not False and not has_custom_greeting)
            )

            if not should_append_menu or has_embedded_options or not welcome_buttons:
                greeting_text = welcome_msg
                greeting_actions = []
                greeting_action_name = "GREETING"
            else:
                greeting_text = (
                    f"{welcome_msg}\n\n"
                    f"Silakan pilih menu cepat berikut untuk memulai:\n"
                    f"1. {welcome_buttons[0]}\n"
                    f"2. {welcome_buttons[1]}\n"
                    f"3. {welcome_buttons[2]}"
                )
                greeting_actions = welcome_buttons
                greeting_action_name = "SHOW_MENU"

            return {
                "success": True,
                "reply": greeting_text,
                "reply_text": greeting_text,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": greeting_actions,
                "action": greeting_action_name,
                "type": "TEXT",
                "unassigned_triggered": False,
            }

        # 3.5 STRICT GROUNDING INTERCEPTOR (SOP Terima Beres / Setup Toko, Reader 5 Accounts & CAPI/Customer Sync)
        # STRICT TENANT GUARD: Hanya aktif jika clean_slug == 'boontrack'
        if not image_base64 and clean_slug == "boontrack":
            from app.services.ai.grounding import (
                is_setup_toko_intent,
                generate_setup_toko_consultation_reply,
                is_reader_inquiry_intent,
                generate_reader_account_explanation_reply,
                is_capi_or_sync_inquiry_intent,
                generate_capi_and_sync_explanation_reply,
            )
            if is_setup_toko_intent(q, tenant_slug=clean_slug):
                sop_reply = generate_setup_toko_consultation_reply(tenant_slug=clean_slug)
                return {
                    "success": True,
                    "reply": sop_reply,
                    "reply_text": sop_reply,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "CONSULTATION_DIRECT_CHECKOUT",
                    "type": "TEXT",
                    "unassigned_triggered": False,
                }
            if is_reader_inquiry_intent(q, tenant_slug=clean_slug):
                reader_reply = generate_reader_account_explanation_reply(tenant_slug=clean_slug)
                return {
                    "success": True,
                    "reply": reader_reply,
                    "reply_text": reader_reply,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "READER_EXPLANATION",
                    "type": "TEXT",
                    "unassigned_triggered": False,
                }
            if is_capi_or_sync_inquiry_intent(q, tenant_slug=clean_slug):
                capi_reply = generate_capi_and_sync_explanation_reply(customer_name=sender_name, tenant_slug=clean_slug)
                return {
                    "success": True,
                    "reply": capi_reply,
                    "reply_text": capi_reply,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "CAPI_SYNC_EXPLANATION",
                    "type": "TEXT",
                    "unassigned_triggered": False,
                }

        # 4. ZERO-HALLUCINATION SAFE GUARD 1: Katalog Kosong
        if not catalog or len(catalog) == 0:
            logger.info(f"[Zero-Hallucination Safe Guard] Tenant '{clean_slug}' has empty catalog. Handing over to unassigned CS queue.")
            # Alihkan tiket percakapan ke status CS 'unassigned' di tabel conversations
            rotary_routing_service.ensure_conversation_and_mark_unassigned(
                tenant_id=clean_slug,
                phone_or_session=sender_id,
                contact_name=sender_name,
                reason="EMPTY_CATALOG_HANDOVER"
            )
            return {
                "success": True,
                "reply": EMPTY_CATALOG_MESSAGE,
                "reply_text": EMPTY_CATALOG_MESSAGE,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": welcome_buttons,
                "action": "CS_HANDOVER",
                "type": "TEXT",
                "unassigned_triggered": True,
            }

        # 5. ZERO-HALLUCINATION SAFE GUARD 2: Pertanyaan Produk di Luar Database (hanya untuk teks murni tanpa gambar)
        if not image_base64:
            is_unknown, queried_item = self.detect_unlisted_product_inquiry(q, catalog)
            if is_unknown:
                logger.info(
                    f"[Zero-Hallucination Safe Guard] User inquired about unknown product '{queried_item}' "
                    f"not in database for '{clean_slug}'. Triggering unassigned CS queue."
                )
                rotary_routing_service.ensure_conversation_and_mark_unassigned(
                    tenant_id=clean_slug,
                    phone_or_session=sender_id,
                    contact_name=sender_name,
                    reason=f"UNKNOWN_PRODUCT_QUERY: {queried_item}"
                )
                return {
                    "success": True,
                    "reply": UNKNOWN_PRODUCT_MESSAGE,
                    "reply_text": UNKNOWN_PRODUCT_MESSAGE,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "CS_HANDOVER",
                    "type": "TEXT",
                    "unassigned_triggered": True,
                }

        # 6. Interceptor Cek Katalog / Tombol Statis Relevan
        CATALOG_OPEN_INTENT_TRIGGERS = [
            "cek katalog", "katalog", "daftar promo", "daftar harga", "menu", "tarif",
            "ada produk apa saja", "ada produk apa", "produk apa saja", "produk apa ja",
            "lihat menu", "lihat katalog", "daftar produk", "list produk", "semua produk",
            "produk yang tersedia", "layanan apa saja", "apa saja produknya", "pilihan produk",
            "jual apa saja", "jual apa", "ada apa saja"
        ]
        if any(w in q_lower for w in CATALOG_OPEN_INTENT_TRIGGERS):
            is_tka = clean_slug in ("tumbuh-kembang-anak", "tumbuhkembanganak", "tumbuh_kembang_anak")
            salutation_word = "Ayah/Bunda" if is_tka else "Kakak"
            storefront_base = "https://konsul.littlebitefeeding.com" if is_tka else f"https://shop.boontrack.com/{clean_slug}"
            catalog_lines = []
            for idx, p in enumerate(catalog[:8], 1):
                p_title = p.get("title") or p.get("name") or f"Item {idx}"
                p_price = float(p.get("promo_price") or p.get("price") or 0)
                promo_txt = f" (Promo: Rp{p_price:,.0f})" if p.get("promo_price") else ""
                p_slug = str(p.get("slug") or p.get("id") or "").strip()
                p_url = f"{storefront_base}/p/{p_slug}" if p_slug else storefront_base
                catalog_lines.append(f"{idx}. {p_title} - Rp{p_price:,.0f}{promo_txt}\n   Link Checkout: {p_url}")
            
            catalog_summary = "\n\n".join(catalog_lines)
            closing_cta = (
                f"Ada materi edukasi atau paket yang ingin {salutation_word} tanyakan lebih lanjut, "
                f"atau ingin kami bantu terbitkan QRIS pembayarannya langsung? Cukup infokan Nama Lengkap & Email aktif {salutation_word} ya 😊"
                if is_tka else
                f"Ada item yang ingin Kakak tanyakan lebih lanjut atau langsung dipesan?"
            )
            reply = (
                f"Berikut daftar produk & layanan resmi *{store_name}*:\n\n"
                f"{catalog_summary}\n\n"
                f"🌐 Toko Resmi: {storefront_base}\n\n"
                f"{closing_cta}"
            )
            return {
                "success": True,
                "reply": reply,
                "reply_text": reply,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": welcome_buttons,
                "action": "SHOW_CATALOG",
                "type": "TEXT",
                "unassigned_triggered": False,
            }

        # 6.2 NATIVE LEAD CAPTURE & DYNAMIC QRIS (Tumbuh Kembang Anak Direct Closing)
        email_match = re.search(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', q)
        if email_match and clean_slug in ("tumbuh-kembang-anak", "tumbuhkembanganak", "tumbuh_kembang_anak"):
            extracted_email = email_match.group(0).lower().strip()
            name_match = re.search(r'(?:nama|name)\s*[:=]\s*([^\n,]+)', q, re.IGNORECASE)
            extracted_name = name_match.group(1).strip() if name_match else (sender_name if (sender_name and sender_name != "Kakak") else "Ayah/Bunda")

            target_prod = resolve_tumbuh_kembang_product(q, history=history, catalog=catalog)
            prod_title = target_prod.get("title") or target_prod.get("name") or "Layanan Tumbuh Kembang Anak"
            prod_price = float(target_prod.get("promo_price") or target_prod.get("price") or 0)
            prod_slug = str(target_prod.get("slug") or target_prod.get("id") or "").strip()

            try:
                from app.services.whatsapp_service import get_supabase
                sb = get_supabase()
                if sb:
                    sb.table("leads").insert({
                        "tenant_slug": clean_slug,
                        "customer_name": extracted_name,
                        "customer_phone": clean_phone,
                        "customer_email": extracted_email,
                        "status": "QUALIFIED",
                        "source": "whatsapp_native_checkout",
                    }).execute()
            except Exception as _lead_err:
                logger.debug(f"[TUMBUH_KEMBANG_LEAD_WARN] {_lead_err}")

            from app.services.whatsapp.commerce import generate_fast_track_checkout_response
            try:
                fast_reply, invoice, _ = await generate_fast_track_checkout_response(
                    tenant_slug=clean_slug,
                    from_phone=clean_phone or sender_id,
                    contact_name=extracted_name,
                    product_key=prod_slug,
                )
                qr_media_target = invoice.get("media_url") or invoice.get("qr_code_url") or invoice.get("image_url")
                fast_reply_clean = re.sub(r"\b(Kak|Kakak)\b", "Ayah/Bunda", fast_reply, flags=re.IGNORECASE)

                closing_reply = (
                    f"Terima kasih Ayah/Bunda *{extracted_name}*! 🙏\n\n"
                    f"Data pendaftaran telah kami catat:\n"
                    f"• *Nama:* {extracted_name}\n"
                    f"• *Email:* {extracted_email}\n"
                    f"• *Paket:* {prod_title} (Rp{prod_price:,.0f})\n\n"
                    f"{fast_reply_clean}"
                )
                return {
                    "success": True,
                    "reply": closing_reply,
                    "reply_text": closing_reply,
                    "media_url": qr_media_target,
                    "qr_code_url": qr_media_target,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "DIRECT_PAYMENT_INSTRUCTIONS",
                    "type": "MEDIA" if qr_media_target else "TEXT",
                    "unassigned_triggered": False,
                }
            except Exception as _tka_inv_err:
                logger.error(f"[TKA_CHECKOUT_ERROR] {_tka_inv_err}")

        # 6.5 Interceptor Pembayaran Langsung via WhatsApp / Nomor Rekening
        DIRECT_PAY_TRIGGERS = [
            "mau bayar", "bayar via wa", "bayar lewat wa",
            "transfer via wa", "minta no rekening", "minta nomor rekening",
            "nomor rekeningnya", "rekening mana", "transfer ke mana",
            "mau bayar saja", "bisa bayar lewat wa", "mau bayar sekarang",
            "kirim rekening", "minta rekening", "bayar via transfer",
            "mau bayar via transfer", "minta qris", "kirim qris", "scan qris",
            "bayar qris", "minta barcode", "kirim barcode", "cara bayar",
            "ambil scale bundle", "ambil paket starter", "mau scale bundle",
            "mau starter", "ambil paket", "mau transfer", "mau tf"
        ]
        if any(w in q_lower for w in DIRECT_PAY_TRIGGERS):
            # Special Handling: Tumbuh Kembang Anak SELLER_NATIVE_QRIS Dynamic Issuance
            if clean_slug in ("tumbuh-kembang-anak", "tumbuhkembanganak", "tumbuh_kembang_anak"):
                target_prod = resolve_tumbuh_kembang_product(q, history=history, catalog=catalog)
                from app.services.whatsapp.commerce import generate_fast_track_checkout_response
                fast_reply, invoice, _ = await generate_fast_track_checkout_response(
                    tenant_slug=clean_slug,
                    from_phone=clean_phone or sender_id,
                    contact_name=sender_name if (sender_name and sender_name != "Kakak") else "Ayah/Bunda",
                    product_key=target_prod.get("slug") or target_prod.get("id"),
                )
                qr_media_target = invoice.get("media_url") or invoice.get("qr_code_url") or invoice.get("image_url")
                fast_reply_clean = re.sub(r"\b(Kak|Kakak)\b", "Ayah/Bunda", fast_reply, flags=re.IGNORECASE)
                return {
                    "success": True,
                    "reply": fast_reply_clean,
                    "reply_text": fast_reply_clean,
                    "media_url": qr_media_target,
                    "qr_code_url": qr_media_target,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "DIRECT_PAYMENT_INSTRUCTIONS",
                    "type": "MEDIA" if qr_media_target else "TEXT",
                    "unassigned_triggered": False,
                }
            # Dynamic Multi-Tenant Payment Isolation (Zero Hardcoded Bank/QRIS)
            p_provider = str(
                tenant_meta.get("payment_provider")
                or (tenant_meta.get("payment_config") or {}).get("provider")
                or tenant_obj.get("payment_provider")
                or ""
            ).lower().strip()
            p_settings = tenant_meta.get("payment_settings") or {}
            p_config = tenant_meta.get("payment_config") or {}
            bank_accounts = tenant_meta.get("bank_accounts") or p_settings.get("bank_accounts") or p_config.get("bank_accounts") or []

            # 1. Dynamic Product Detection
            target_prod = None
            if catalog:
                for p in catalog:
                    p_slug_test = str(p.get("slug") or "").lower()
                    p_title_test = str(p.get("title") or p.get("name") or "").lower()
                    if ("starter" in q_lower and "starter" in (p_slug_test + p_title_test)) or \
                       (("scale" in q_lower or "bundle" in q_lower) and ("scale" in (p_slug_test + p_title_test) or "bundle" in (p_slug_test + p_title_test))) or \
                       ("cpm" in q_lower and "cpm" in (p_slug_test + p_title_test)) or \
                       ("adsense" in q_lower and "adsense" in (p_slug_test + p_title_test)):
                        target_prod = p
                        break

                # For onlineboost: SSOT Rp 299.000 (OnlineBoost Founding Batch 1)
                if not target_prod and clean_slug == "onlineboost":
                    target_prod = {
                        "title": "OnlineBoost Founding Batch 1",
                        "name": "OnlineBoost Founding Batch 1",
                        "price": 299000,
                        "promo_price": 299000,
                        "slug": "tiket-inkubasi-onlineboost-batch-1",
                        "id": "tiket-inkubasi-onlineboost-batch-1",
                    }

                if not target_prod and catalog:
                    target_prod = catalog[0]

            target_prod = target_prod or {}
            prod_name = target_prod.get("title") or target_prod.get("name") or (
                "OnlineBoost Founding Batch 1" if clean_slug == "onlineboost" else f"Layanan {tenant_name}"
            )
            prod_price = int(float(target_prod.get("promo_price") or target_prod.get("price") or (299000 if clean_slug == "onlineboost" else 0)))
            prod_slug = str(target_prod.get("slug") or target_prod.get("id") or ("tiket-inkubasi-onlineboost-batch-1" if clean_slug == "onlineboost" else "")).strip()
            checkout_url = f"https://shop.boontrack.com/{clean_slug}/p/{prod_slug}?checkout=true" if prod_slug else f"https://shop.boontrack.com/{clean_slug}"
            price_fmt = f"Rp {prod_price:,.0f}".replace(",", ".")

            # 2. XENDIT QRIS FLOW: In-Chat QRIS Image via Xendit API (Rp 149.000 Pas / Exact Amount)
            if p_provider == "xendit" or clean_slug == "onlineboost":
                from app.core.security.xendit_first_party_allowlist import (
                    ERROR_CODE_NOT_AUTHORIZED,
                    XenditFirstPartyAllowlistError,
                    enforce_direct_xendit_qris_allowlist,
                )
                try:
                    enforce_direct_xendit_qris_allowlist(
                        checkout_purpose=None,
                        resolved_canonical_tenant_id=(tenant_obj.get("id") or tenant_meta.get("tenant_id")),
                        credential_profile=None,
                        caller="unified_conversation_service",
                    )
                except XenditFirstPartyAllowlistError as allow_err:
                    fail_msg = "Mohon maaf Kak, gerbang pembayaran QRIS otomatis saat ini belum diotorisasi."
                    return {
                        "success": False,
                        "error_code": ERROR_CODE_NOT_AUTHORIZED,
                        "reason": allow_err.reason,
                        "reply": fail_msg,
                        "reply_text": fail_msg,
                        "media_url": None,
                        "qr_code_url": None,
                        "tenant_slug": clean_slug,
                        "business_category": business_category,
                        "quick_actions": welcome_buttons,
                        "action": ERROR_CODE_NOT_AUTHORIZED,
                        "type": "TEXT",
                        "unassigned_triggered": False,
                    }

                import uuid
                from app.services.xendit_service import xendit_service

                clean_inv_slug = str(clean_slug).replace("_", "-").lower()[:8]
                external_id = f"INV-{clean_inv_slug.upper()}-{uuid.uuid4().hex[:6].upper()}"

                qr_media_url = None
                try:
                    xendit_qr = await xendit_service.create_dynamic_qris(
                        external_id=external_id,
                        amount=prod_price,
                        tenant_id=clean_slug,
                        customer_phone=sender_id,
                        metadata={"product_name": prod_name, "product_slug": prod_slug}
                    )
                    qr_media_url = xendit_qr.get("qr_code_url")
                except Exception as _xerr:
                    logger.error(f"[XENDIT_QRIS_CREATE_ERROR] Failed for {clean_slug}: {_xerr}")

                caption = (
                    f"Berikut Barcode QRIS Resmi untuk Pembayaran Kakak ✨\n\n"
                    f"📦 *Nama Paket:* {prod_name}\n"
                    f"💰 *Nominal Pas:* *{price_fmt}*\n"
                    f"⏱️ *Batas Waktu Pembayaran:* 15 Menit\n"
                    f"📄 *No. Invoice:* `{external_id}`\n\n"
                    f"💡 *Catatan:* Bisa di-screenshot lalu scan menggunakan m-Banking (BCA, Mandiri, BRI, BNI, dll) atau E-Wallet apa saja (GoPay, OVO, DANA, ShopeePay).\n\n"
                    f"⚡ *Sistem Terverifikasi Otomatis:* Setelah pembayaran selesai, sistem akan langsung mengirimkan link akses kelas ke WhatsApp ini secara instan!"
                )

                return {
                    "success": True,
                    "reply": caption,
                    "reply_text": caption,
                    "media_url": qr_media_url,
                    "qr_code_url": qr_media_url,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "DIRECT_PAYMENT_INSTRUCTIONS",
                    "type": "MEDIA" if qr_media_url else "TEXT",
                    "unassigned_triggered": False,
                }

            # 3. Dynamic Bank Accounts Flow (for tenants with configured bank accounts)
            if bank_accounts and isinstance(bank_accounts, list) and len(bank_accounts) > 0:
                first_acc = bank_accounts[0]
                b_name = first_acc.get("bank_name") or first_acc.get("bank") or "Bank Transfer"
                b_acc = first_acc.get("account_number") or first_acc.get("number") or "-"
                b_holder = first_acc.get("account_holder") or first_acc.get("name") or tenant_name

                pay_reply = (
                    f"Bisa banget, Kak! Pembayaran *{prod_name}* ({price_fmt}) "
                    f"bisa langsung ditransfer ke rekening resmi kami ya:\n\n"
                    f"🏛️ *Bank Tujuan:* {b_name}\n"
                    f"💳 *No. Rekening:* `{b_acc}`\n"
                    f"👤 *Atas Nama:* {b_holder}\n"
                    f"💰 *Nominal Tagihan:* {price_fmt}\n\n"
                    f"Atau Kakak juga bisa bayar instan via website resmi:\n"
                    f"🔗 {checkout_url}\n\n"
                    f"📸 *Setelah transfer, silakan kirimkan bukti transfer ke chat ini agar diverifikasi oleh sistem.*"
                )
                return {
                    "success": True,
                    "reply": pay_reply,
                    "reply_text": pay_reply,
                    "tenant_slug": clean_slug,
                    "business_category": business_category,
                    "quick_actions": welcome_buttons,
                    "action": "DIRECT_PAYMENT_INSTRUCTIONS",
                    "type": "TEXT",
                    "unassigned_triggered": False,
                }

            # 4. Standard Web Checkout Fallback
            web_reply = (
                f"Halo Kak! Untuk pemesanan dan pembayaran *{prod_name}* ({price_fmt}), "
                f"Kakak bisa langsung menyelesaikan transaksi melalui link resmi toko kami berikut ya:\n\n"
                f"🔗 {checkout_url}\n\n"
                f"Setelah transaksi selesai, sistem akan langsung memproses pesanan Kakak."
            )
            return {
                "success": True,
                "reply": web_reply,
                "reply_text": web_reply,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": welcome_buttons,
                "action": "DIRECT_PAYMENT_INSTRUCTIONS",
                "type": "TEXT",
                "unassigned_triggered": False,
            }

        if any(w in q_lower for w in ["live cs", "hubungi cs", "chat cs", "admin"]):
            rotary_routing_service.ensure_conversation_and_mark_unassigned(
                tenant_id=clean_slug,
                phone_or_session=sender_id,
                contact_name=sender_name,
                reason="USER_REQUESTED_LIVE_CS"
            )
            cs_reply = "Pesan Kakak sudah kami teruskan ke antrean Tim Live CS. Mohon ditunggu sebentar ya Kak, CS kami akan segera merespons."
            return {
                "success": True,
                "reply": cs_reply,
                "reply_text": cs_reply,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": welcome_buttons,
                "action": "CS_HANDOVER",
                "type": "TEXT",
                "unassigned_triggered": True,
            }

        # 7. Entitlement Guard (ARCHITECTURE.md): CHECKOUT_LITE dilarang keras eksekusi LLM
        tenant_tier = str(tenant_obj.get("tier") or "").strip().upper()
        if (
            tenant_tier == "CHECKOUT_LITE"
            or "checkout_lite" in clean_slug
            or "checkout-lite" in clean_slug
        ):
            logger.warning(
                f"[ENTITLEMENT_PROTECTION_BLOCKED] Tenant '{clean_slug}' is on tier CHECKOUT_LITE. "
                "Skipping LLM execution in unified_conversation_engine."
            )
            from app.whatsapp.traffic_splitter import get_tenant_greeting_message
            static_reply = get_tenant_greeting_message(
                store_name=store_name,
                tenant_slug=clean_slug,
                tenant_meta=tenant_meta,
            )
            return {
                "success": True,
                "reply": static_reply,
                "reply_text": static_reply,
                "tenant_slug": clean_slug,
                "business_category": business_category,
                "quick_actions": welcome_buttons,
                "action": "CS_HANDOVER",
                "type": "TEXT",
                "unassigned_triggered": True,
            }

        # 7. Eksekusi LLM Deterministik (temperature: 0.0) via CommerceAIEngine
        llm_reply = await commerce_ai_engine.generate_commerce_response(
            tenant_slug=clean_slug,
            user_message=q,
            user_phone=sender_id,
            user_name=sender_name,
            button_id=button_id,
            history=history,
            image_base64=image_base64,
            mime_type=mime_type,
        )

        # 8. Deduct session quota if eligible (24-hour unique sender window per architecture §3.1, §4.2, §8.4)
        try:
            from app.services.quota_service import quota_service
            await quota_service.decrement_session_quota_if_eligible(clean_slug, sender_id)
        except Exception as _q_err:
            logger.warning(f"[QUOTA_DEDUCT_WARN] Failed to decrement quota for {clean_slug}: {_q_err}")

        return {
            "success": True,
            "reply": llm_reply,
            "reply_text": llm_reply,
            "tenant_slug": clean_slug,
            "business_category": business_category,
            "quick_actions": welcome_buttons,
            "action": "NONE",
            "type": "TEXT",
            "unassigned_triggered": False,
        }


# Singleton Engine Instance
unified_conversation_engine = UnifiedConversationEngine()
