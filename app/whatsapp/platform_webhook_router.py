"""app/whatsapp/platform_webhook_router.py
----------------------------------------
Platform Webhook Router for official WABA account (+62 851-8183-0080).

ADR REV-1 Compliant 5-Lane Pipeline:
1. Jalur 1 — Compliance Guard (Meta WABA Opt-Out Policy: STOP/BERHENTI/UNSUBSCRIBE) -> Zero LLM call, early return.
2. Jalur 2 — Deterministic Activation Command (^AKTIVASI BT-[A-Za-z0-9]{4}$) -> Zero LLM leak, early return.
3. Jalur 3 — Human Handover Interceptor (BANTUAN/CS/OPERATOR/HUMAN/ADMIN or IN_PROGRESS) -> AI muted, early return.
4. Jalur 4 — Rate Limit Guard (Atomic Lua / async Lock) -> Fail-Closed (HTTP 503) on Redis outage, 429 on quota exhaustion.
5. Jalur 5 — Conversational Execution via PlatformAssistantEngine -> TrustedSessionContext, Meta compliance footer.
"""

from __future__ import annotations

import os
import re
import logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, Optional, Set
from uuid import UUID, uuid4

from app.schemas.rev1_contracts import (
    RoleEnum,
    SupportTicket,
    SupportTicketState,
    TrustedSessionContext,
)
from app.core.rev1.exceptions import (
    FailClosedSecurityError,
    InvalidActivationTokenError,
    QuotaExceededError,
)
from app.core.rev1.gateway import (
    ConcurrencyRateLimiter,
    DeterministicInterceptionGuard,
    HumanHandOffManager,
)
from app.services.platform_assistant_engine import (
    PLATFORM_TENANT_ID,
    platform_assistant_engine,
    detect_language,
)
from app.services.whatsapp_service import normalize_phone_number, get_supabase
from app.services.whatsapp.cloud_api import send_whatsapp_text

logger = logging.getLogger("PLATFORM_WEBHOOK_ROUTER")

# Official Meta Compliance & System Messages
OPT_OUT_KEYWORDS = {"STOP", "BERHENTI", "BATAL", "UNSUBSCRIBE"}
OPT_OUT_RESPONSE = (
    "Anda telah berhasil berhenti berlangganan dari notifikasi BoonTrack. "
    "Kirim 'START' kapan saja untuk mengaktifkan kembali."
)

ESCALATION_KEYWORDS = {"BANTUAN", "CS", "OPERATOR", "HUMAN", "ADMIN", "HELP"}
HANDOVER_RESPONSE = (
    "Permintaan Anda telah dialihkan ke representatif resmi BoonTrack. "
    "Tim kami akan segera membalas pesan ini."
)
HANDOVER_RESPONSE_EN = (
    "Your request has been forwarded to a BoonTrack official representative. "
    "Our team will assist you shortly."
)

QUOTA_EXCEEDED_RESPONSE = (
    "Batas interaksi harian Anda telah tercapai. "
    "Untuk informasi lebih lanjut, silakan hubungi tim kami di support@boontrack.com."
)

MAINTENANCE_FAIL_CLOSED_RESPONSE = (
    "Layanan sistem kami sedang dalam pemeliharaan berkala. "
    "Silakan coba beberapa saat lagi."
)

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


class PlatformWebhookRouter:
    """
    Official Meta Cloud API platform inbound router.
    Strictly coordinates the 5-lane execution pipeline.
    """

    ACTIVATION_REGEX = re.compile(r"^AKTIVASI\s+BT-[A-Za-z0-9]{4}$")

    # In-memory session state stores (support tickets, rate limiters, first-seen senders)
    _tickets: Dict[str, SupportTicket] = {}
    _rate_limiters: Dict[str, ConcurrencyRateLimiter] = {}
    _seen_senders: Set[str] = set()
    _redis_connected: bool = True  # Can be toggled for testing or health check

    @classmethod
    def set_redis_health(cls, is_connected: bool) -> None:
        """Helper to simulate Redis health status."""
        cls._redis_connected = is_connected

    @classmethod
    def get_or_create_ticket(cls, sender_phone: str) -> SupportTicket:
        """Retrieves or creates a support ticket for a sender."""
        if sender_phone not in cls._tickets:
            cls._tickets[sender_phone] = SupportTicket(
                ticket_id=uuid4(),
                tenant_id=PLATFORM_TENANT_ID,
                customer_id=sender_phone,
                state=SupportTicketState.PENDING,
            )
        return cls._tickets[sender_phone]

    @classmethod
    def get_or_create_rate_limiter(cls, sender_phone: str, initial_quota: int = 5) -> ConcurrencyRateLimiter:
        """Retrieves or creates a concurrency rate limiter for a sender."""
        if sender_phone not in cls._rate_limiters:
            cls._rate_limiters[sender_phone] = ConcurrencyRateLimiter(initial_quota=initial_quota)
        return cls._rate_limiters[sender_phone]

    @classmethod
    def reset_state(cls) -> None:
        """Reset internal stores for clean test runs."""
        cls._tickets.clear()
        cls._rate_limiters.clear()
        cls._seen_senders.clear()
        cls._redis_connected = True

    @classmethod
    async def handle(
        cls,
        sender_phone: str,
        incoming_text: str,
        phone_number_id: str,
        raw_msg: Optional[Dict[str, Any]] = None,
        trace: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """
        Processes inbound platform WhatsApp messages through the 5-lane pipeline.
        """
        raw_msg = raw_msg or {}
        clean_text = incoming_text.strip()
        sender_clean = normalize_phone_number(sender_phone) or sender_phone

        if trace:
            trace.route_type = "PLATFORM_TRANSACTIONAL"
            trace.target_tenant = "boontrack-platform"

        def _log(step: str, msg: str):
            logger.info(f"[PlatformWebhookRouter.{step}] {msg}")
            if trace and hasattr(trace, "log_step"):
                trace.log_step(f"PlatformWebhookRouter.{step}", msg)

        _log("Inbound", f"Received message from '{sender_clean}': '{clean_text[:40]}'")

        # Secondary defense against empty messages
        if not clean_text:
            if trace:
                trace.early_return = True
                trace.response_status = 200
            return {
                "status": "ignored",
                "reason": "EMPTY_TEXT_SECONDARY_GUARD",
                "purpose": "PLATFORM_TRANSACTIONAL",
            }

        # PERSIST INBOUND USER MESSAGE TO SUPABASE (CS SMART CHATBOX QUEUE)
        if clean_text and sender_clean:
            try:
                from app.services.whatsapp.cloud_api import log_to_supabase_messages
                await log_to_supabase_messages(
                    sender="user",
                    text=clean_text,
                    tenant_id=str(PLATFORM_TENANT_ID),
                    channel="whatsapp",
                    user_phone=sender_clean,
                    user_name="Pelanggan",
                    metadata={
                        "direction": "inbound",
                        "phone_number_id": phone_number_id,
                        "wamid": (raw_msg or {}).get("id"),
                    }
                )
            except Exception as _p_log_err:
                logger.debug(f"[PlatformWebhookRouter] Inbound log error: {_p_log_err}")

        # =====================================================================
        # JALUR 1: Compliance Guard (Wajib Meta WABA Policy - Opt-Out Evaluation)
        # MUST be evaluated BEFORE ingress pipeline, circuit breaker, or rate limits
        # =====================================================================
        from app.services.phone_suppression_service import (
            is_opt_out_keyword,
            record_durable_suppression,
            is_phone_suppressed,
        )
        if is_opt_out_keyword(clean_text):
            _log("ComplianceGuard", f"Matched opt-out keyword '{clean_text.upper()}'. Zero LLM call.")
            target_tenant = "boontrack-platform"

            persisted, persistence_src = record_durable_suppression(
                phone=sender_clean,
                tenant_id=target_tenant,
                reason=f"USER_OPT_OUT_{clean_text.upper()}",
            )

            try:
                from app.services.academy_service import academy_bot
                academy_bot.reset_session(sender_clean, tenant_id=target_tenant)
            except Exception:
                pass

            if not persisted:
                _log("ComplianceGuard.SuppressionError", f"Failed to record suppression for {sender_clean} on {target_tenant}")
                res = {
                    "status": "error",
                    "action": "opt_out_failed",
                    "lane": "COMPLIANCE_GUARD",
                    "message": "Suppression persistence unavailable. Retrying via webhook provider.",
                    "tenant": target_tenant,
                    "early_return": True,
                }
                if trace:
                    trace.early_return = True
                    trace.response_status = 503
                    trace.response_payload = res
                return res

            try:
                await send_whatsapp_text(
                    to_phone=sender_clean,
                    text=OPT_OUT_RESPONSE,
                    tenant_id=target_tenant,
                    phone_number_id=phone_number_id,
                )
            except Exception as e:
                _log("ComplianceGuard.DispatchError", str(e))

            res = {
                "status": "success",
                "action": "opt_out",
                "lane": "COMPLIANCE_GUARD",
                "reply": OPT_OUT_RESPONSE,
                "persistence": persistence_src,
                "tenant": target_tenant,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 200
                trace.response_payload = res
            return res

        # Check if caller is already suppressed for this tenant (canonical platform identity & aliases)
        target_tenant = "boontrack-platform"
        if is_phone_suppressed(sender_clean, target_tenant):
            _log("ComplianceGuard.Suppressed", f"Sender {sender_clean} is suppressed for {target_tenant}. Dropping promotional/marketing dispatch.")
            res = {
                "status": "suppressed",
                "action": "suppressed_silent_drop",
                "lane": "COMPLIANCE_GUARD",
                "tenant": target_tenant,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 200
                trace.response_payload = res
            return res

        # =====================================================================
        # 7-LAYER INGRESS WEBHOOK PROTECTION & CIRCUIT BREAKER (§4.2, §8.4, §9.8)
        # =====================================================================
        from app.services.ingress_pipeline import ingress_pipeline
        wa_msg_id = (raw_msg or {}).get("id") or (raw_msg or {}).get("key", {}).get("id")
        ingress_decision = await ingress_pipeline.evaluate_ingress(
            tenant_slug="boontrack-platform",
            sender_phone=sender_clean,
            incoming_text=clean_text,
            wa_message_id=wa_msg_id,
            from_me=False,
            is_waba=True,
            is_transactional=False,
            raw_payload=raw_msg,
        )
        if not ingress_decision.allowed:
            _log("IngressPipelineGuard", f"Blocked by 7-layer pipeline: {ingress_decision.action} ({ingress_decision.reason})")
            if trace:
                trace.early_return = True
                trace.response_status = ingress_decision.status_code
            return {
                "status": "ignored",
                "action": ingress_decision.action,
                "reason": ingress_decision.reason,
                "early_return": True,
            }

        # =====================================================================
        # JALUR 2: Deterministic Activation Command
        # =====================================================================
        if DeterministicInterceptionGuard.is_activation_candidate(clean_text):
            _log("DeterministicActivation", f"Candidate activation detected: '{clean_text}'. Zero LLM leak guaranteed.")
            try:
                interception = DeterministicInterceptionGuard.evaluate_inbound_message(clean_text)
                schema = interception["schema"]
                token_suffix = schema.token_code.replace("BT-", "").strip().upper()
                
                # Execute deterministic database/onboarding validation
                activation_result = await cls._process_activation(
                    token_suffix=token_suffix,
                    sender_phone=sender_clean,
                    phone_number_id=phone_number_id,
                    raw_text=clean_text,
                    trace=trace,
                    is_user_initiated=True,
                    raw_msg=raw_msg,
                )
                if trace:
                    trace.early_return = True
                    trace.response_status = trace.response_status or 200
                    trace.response_payload = activation_result
                return activation_result

            except InvalidActivationTokenError as iate:
                _log("DeterministicActivation.Rejected", f"Malformed token: {iate}")
                reject_msg = (
                    "Format kode aktivasi tidak valid. "
                    "Gunakan format resmi: AKTIVASI BT-XXXX (sesuai kode verifikasi di browser)."
                )
                try:
                    await send_whatsapp_text(
                        to_phone=sender_clean,
                        text=reject_msg,
                        tenant_id="shop",
                        phone_number_id=phone_number_id,
                    )
                except Exception:
                    pass

                res = {
                    "status": "rejected",
                    "lane": "DETERMINISTIC_ACTIVATION",
                    "error": "INVALID_ACTIVATION_TOKEN",
                    "detail": str(iate),
                    "reply": reject_msg,
                    "early_return": True,
                }
                if trace:
                    trace.early_return = True
                    trace.response_status = 200
                    trace.response_payload = res
                return res

        # =====================================================================
        # JALUR 3: Human Handover Interceptor (ADR REV-1 Compliant)
        # =====================================================================
        ticket = cls.get_or_create_ticket(sender_clean)
        words = set(re.findall(r"\b\w+\b", clean_text.upper()))
        is_escalation_intent = bool(words & ESCALATION_KEYWORDS) or (clean_text.upper() in ESCALATION_KEYWORDS)

        if is_escalation_intent or ticket.is_ai_muted():
            _log("HumanHandover", f"Handover triggered (escalation={is_escalation_intent}, state={ticket.state}). AI muted.")
            if ticket.state == SupportTicketState.PENDING:
                HumanHandOffManager.assign_to_human(ticket, agent_id="boontrack-support-queue")

            handover_reply = (
                HANDOVER_RESPONSE_EN
                if detect_language(clean_text) == "en"
                else HANDOVER_RESPONSE
            )

            try:
                await send_whatsapp_text(
                    to_phone=sender_clean,
                    text=handover_reply,
                    tenant_id="shop",
                    phone_number_id=phone_number_id,
                )
            except Exception as e:
                _log("HumanHandover.DispatchError", str(e))

            res = {
                "status": "success",
                "action": "human_handover",
                "lane": "HUMAN_HANDOVER",
                "ticket_id": str(ticket.ticket_id),
                "state": ticket.state.value,
                "ai_muted": ticket.is_ai_muted(),
                "reply": handover_reply,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 200
                trace.response_payload = res
            return res

        # =====================================================================
        # JALUR 2.4: BoonTrack Academy Warm Launch Alumni State Machine (State 0 & 1)
        # =====================================================================
        try:
            from app.services.academy_service import (
                AcademyDirectCheckoutDisabledError,
                academy_bot,
                build_academy_checkout_disabled_response,
                is_academy_direct_checkout_enabled,
                is_academy_direct_checkout_intent,
                is_academy_trigger_message,
            )
            if (
                is_academy_trigger_message(clean_text)
                or academy_bot.is_in_active_flow(sender_clean)
                or is_academy_direct_checkout_intent(clean_text, sender_phone=sender_clean, raw_msg=raw_msg)
            ):
                target_tenant = "boontrack-platform"
                try:
                    from app.services.tenant_context_resolver import tenant_context_resolver
                    resolved_t = await tenant_context_resolver.resolve_by_phone_number_id(phone_number_id)
                    if resolved_t and getattr(resolved_t, "slug", None):
                        target_tenant = resolved_t.slug
                except Exception:
                    pass

                # Platform Ingress Default-Deny Gate (Phase 1):
                # Never allow Academy direct payment/invoice/QRIS/order generation through PlatformWebhookRouter
                # when ENABLE_ACADEMY_DIRECT_CHECKOUT is not explicitly "true".
                if not is_academy_direct_checkout_enabled() and is_academy_direct_checkout_intent(
                    clean_text,
                    sender_phone=sender_clean,
                    tenant_id=target_tenant,
                    raw_msg=raw_msg,
                ):
                    _log(
                        "AcademyCheckoutGuard",
                        f"Blocked Academy direct checkout intent on PlatformWebhookRouter ({target_tenant}).",
                    )
                    disabled_res = build_academy_checkout_disabled_response(
                        tenant_id=target_tenant,
                        channel="PLATFORM_WEBHOOK_ROUTER",
                        purpose="PLATFORM_TRANSACTIONAL",
                    )
                    try:
                        await send_whatsapp_text(
                            to_phone=sender_clean,
                            text=disabled_res["reply"],
                            tenant_id=target_tenant,
                            phone_number_id=phone_number_id,
                        )
                    except Exception as _disp_err:
                        _log("AcademyCheckoutGuard.DispatchError", str(_disp_err))
                    if trace:
                        trace.early_return = True
                        trace.response_status = 200
                        trace.response_payload = disabled_res
                    return disabled_res

                # Never route OnlineBoost WABA (6288226098088 / 1419090974617162) into legacy academy_bot.
                if target_tenant == "onlineboost" or str(phone_number_id or "").strip() == "1419090974617162":
                    _log("OnlineBoostIsolation", "Skipping legacy academy_bot on PlatformWebhookRouter for onlineboost.")
                    academy_res = None
                else:
                    academy_res = None
                    if is_academy_trigger_message(clean_text, tenant_id=target_tenant) or academy_bot.is_in_active_flow(sender_clean, tenant_id=target_tenant):
                        try:
                            academy_res = await academy_bot.process_inbound(
                                sender_phone=sender_clean,
                                incoming_text=clean_text,
                                contact_name="Pelanggan",
                                phone_number_id=phone_number_id,
                                tenant_id=target_tenant,
                                raw_msg=raw_msg,
                            )
                        except AcademyDirectCheckoutDisabledError:
                            _log(
                                "AcademyCheckoutGuard",
                                f"Caught AcademyDirectCheckoutDisabledError on PlatformWebhookRouter ({target_tenant}).",
                            )
                            disabled_res = build_academy_checkout_disabled_response(
                                tenant_id=target_tenant,
                                channel="PLATFORM_WEBHOOK_ROUTER",
                                purpose="PLATFORM_TRANSACTIONAL",
                            )
                            try:
                                await send_whatsapp_text(
                                    to_phone=sender_clean,
                                    text=disabled_res["reply"],
                                    tenant_id=target_tenant,
                                    phone_number_id=phone_number_id,
                                )
                            except Exception as _disp_err:
                                _log("AcademyCheckoutGuard.DispatchError", str(_disp_err))
                            if trace:
                                trace.early_return = True
                                trace.response_status = 200
                                trace.response_payload = disabled_res
                            return disabled_res
                if academy_res and academy_res.get("handled"):
                    _log("AcademyBot", f"Handled by Academy State Machine ({target_tenant}): State {academy_res.get('state')}")
                    if trace:
                        trace.early_return = True
                        trace.response_status = 200
                        trace.response_payload = academy_res
                    return academy_res
        except Exception as _acad_err:
            logger.error(f"[PLATFORM_ACADEMY_BOT_ERROR] {_acad_err}", exc_info=True)

        # =====================================================================
        # JALUR 2.5: Storefront Context-Aware Sales Conversation (P0 Upgrade)
        # Mendeteksi prefilled message dari etalase: (Ref: tenant_slug#product_slug)
        # Menghasilkan first response natural & Quick Reply buttons, melewati generic greeting.
        # =====================================================================
        try:
            from app.services.waba_sales_service import handle_waba_storefront_sales_inbound
            sales_result = await handle_waba_storefront_sales_inbound(
                sender_phone=sender_clean,
                incoming_text=clean_text,
                phone_number_id=phone_number_id,
                raw_msg=raw_msg,
                trace=trace,
            )
            if sales_result and sales_result.get("handled"):
                _log("StorefrontSales", f"Handled by Storefront Context Sales (action={sales_result.get('action')}). Early return.")
                return sales_result
        except Exception as _sales_err:
            logger.error(f"[WABA_SALES_ROUTER_ERROR] {_sales_err}", exc_info=True)

        # =====================================================================
        # JALUR 2.6: Onboarding Pilot Lead Intent Handler
        # Mendeteksi pesan lead dari form onboarding (audit otomasi bisnis, solution architect, klaim review arsitektur).
        # Mencegah menu greeting default / link onboarding ulang.
        # =====================================================================
        if any(kw in clean_text.lower() for kw in ONBOARDING_LEAD_KEYWORDS):
            _log("OnboardingLeadIntent", f"Detected onboarding lead from {sender_clean}. Bypassing default greeting & onboarding link.")

            # 1. Tandai tiket / sesi untuk handover ke Solution Architect
            ticket = cls.get_or_create_ticket(sender_clean)
            ticket.state = SupportTicketState.IN_PROGRESS
            ticket.assigned_agent_id = "solution-architect-queue"
            if not hasattr(ticket, "metadata") or ticket.metadata is None:
                ticket.metadata = {}
            ticket.metadata["lead_status"] = "ONBOARDING_LEAD"
            ticket.metadata["handover_ready"] = True
            ticket.metadata["lead_source"] = "onboarding_audit_form"

            # 2. Mutasi status sesi di session store & database
            try:
                from app.services.session_store import _save_to_db
                _save_to_db(
                    phone=sender_clean,
                    tenant_slug="boontrack-platform",
                    state="ONBOARDING_LEAD",
                    context={
                        "status": "ONBOARDING_LEAD",
                        "handover_ready": True,
                        "intent": "AUDIT_OTOMASI_BISNIS",
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                )
            except Exception as _sess_err:
                logger.debug(f"[OnboardingLeadIntent] Session DB save note: {_sess_err}")

            # 3. Mutasi tabel conversations & contacts di PostgreSQL/Supabase
            try:
                from app.core.database import get_db_connection
                _conn = get_db_connection()
                try:
                    with _conn.cursor() as _cur:
                        _cur.execute(
                            """
                            UPDATE conversations
                            SET status = 'unassigned',
                                lead_state = 'ONBOARDING_LEAD',
                                bot_mode = 'HUMAN_ACTIVE',
                                bot_paused = TRUE,
                                updated_at = NOW()
                            WHERE phone_number = %s OR customer_phone = %s;
                            """,
                            (sender_clean, sender_clean)
                        )
                        _cur.execute(
                            """
                            UPDATE contacts
                            SET contact_status = 'ACTIVE',
                                lifecycle_stage = 'ONBOARDING_LEAD',
                                updated_at = NOW()
                            WHERE clean_phone = %s;
                            """,
                            (sender_clean,)
                        )
                        _conn.commit()
                finally:
                    _conn.close()
            except Exception as _pg_err:
                logger.debug(f"[OnboardingLeadIntent] Postgres update note: {_pg_err}")

            supabase = get_supabase()
            if supabase:
                try:
                    supabase.table("conversations").update({
                        "lead_state": "ONBOARDING_LEAD",
                        "status": "ready_for_handover",
                        "bot_mode": "HUMAN_ACTIVE",
                        "bot_paused": True,
                    }).or_(f"phone_number.eq.{sender_clean},customer_phone.eq.{sender_clean}").execute()
                except Exception as _sb_conv_err:
                    logger.debug(f"[OnboardingLeadIntent] Supabase conv update note: {_sb_conv_err}")

                try:
                    supabase.table("contacts").update({
                        "contact_status": "ACTIVE",
                        "lifecycle_stage": "ONBOARDING_LEAD",
                    }).eq("clean_phone", sender_clean).execute()
                except Exception as _sb_cnt_err:
                    logger.debug(f"[OnboardingLeadIntent] Supabase contact update note: {_sb_cnt_err}")

            # 4. Kirim respons konfirmasi terstruktur
            try:
                await send_whatsapp_text(
                    to_phone=sender_clean,
                    text=ONBOARDING_LEAD_CONFIRMATION_RESPONSE,
                    tenant_id="shop",
                    phone_number_id=phone_number_id,
                )
                _log("OnboardingLeadIntent.Dispatch", f"Onboarding confirmation sent to {sender_clean}")
            except Exception as e:
                _log("OnboardingLeadIntent.DispatchError", str(e))

            res = {
                "status": "success",
                "action": "onboarding_lead_confirmation",
                "lane": "ONBOARDING_LEAD_HANDLER",
                "ticket_id": str(ticket.ticket_id),
                "state": "ONBOARDING_LEAD",
                "handover_ready": True,
                "ai_muted": True,
                "reply": ONBOARDING_LEAD_CONFIRMATION_RESPONSE,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 200
                trace.response_payload = res
            return res


        # =====================================================================
        # JALUR 4: Rate Limit Guard (Atomic Lua / async Lock in Redis)
        # =====================================================================
        rate_limiter = cls.get_or_create_rate_limiter(sender_clean)
        try:
            await rate_limiter.acquire_quota(redis_connected=cls._redis_connected)
            _log("RateLimitGuard", f"Quota acquired. Remaining: {rate_limiter.remaining_quota}")
        except FailClosedSecurityError:
            # Redis Outage -> FAIL-CLOSED
            logger.critical(
                f"[SECURITY_AUDIT] SECURITY_FAIL_CLOSED_REDIS_ERROR: Inbound message from {sender_clean} "
                f"rejected due to Redis outage. Zero bypass to LLM allowed."
            )
            _log("RateLimitGuard.FailClosed", "Redis outage -> Fail-Closed activated (HTTP 503)")
            try:
                await send_whatsapp_text(
                    to_phone=sender_clean,
                    text=MAINTENANCE_FAIL_CLOSED_RESPONSE,
                    tenant_id="shop",
                    phone_number_id=phone_number_id,
                )
            except Exception:
                pass

            res = {
                "status": "error",
                "lane": "RATE_LIMIT_GUARD",
                "error": "SECURITY_FAIL_CLOSED_REDIS_ERROR",
                "message": MAINTENANCE_FAIL_CLOSED_RESPONSE,
                "reply": MAINTENANCE_FAIL_CLOSED_RESPONSE,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 503
                trace.response_payload = res
            return res

        except QuotaExceededError:
            _log("RateLimitGuard.Exceeded", f"Quota exhausted for sender {sender_clean} (HTTP 429)")
            try:
                await send_whatsapp_text(
                    to_phone=sender_clean,
                    text=QUOTA_EXCEEDED_RESPONSE,
                    tenant_id="shop",
                    phone_number_id=phone_number_id,
                )
            except Exception:
                pass

            res = {
                "status": "error",
                "lane": "RATE_LIMIT_GUARD",
                "error": "QUOTA_EXCEEDED",
                "message": QUOTA_EXCEEDED_RESPONSE,
                "reply": QUOTA_EXCEEDED_RESPONSE,
                "early_return": True,
            }
            if trace:
                trace.early_return = True
                trace.response_status = 429
                trace.response_payload = res
            return res

        # =====================================================================
        # JALUR 5: Conversational Execution via PlatformAssistantEngine
        # =====================================================================
        _log("ConversationalExecution", f"Passing to PlatformAssistantEngine for {sender_clean}")
        
        context = TrustedSessionContext(
            context_id=uuid4(),
            tenant_id=PLATFORM_TENANT_ID,
            role=RoleEnum.ANONYMOUS,
            authenticated=True,
            metadata={"ownership_domain": "PLATFORM"},
        )

        is_first = sender_clean not in cls._seen_senders
        cls._seen_senders.add(sender_clean)

        assistant_reply = await platform_assistant_engine.generate_response(
            user_text=clean_text,
            context=context,
            is_first_message=is_first,
        )

        try:
            await send_whatsapp_text(
                to_phone=sender_clean,
                text=assistant_reply,
                tenant_id="shop",
                phone_number_id=phone_number_id,
            )
            _log("ConversationalExecution.Dispatch", f"Reply sent ({len(assistant_reply)} chars)")
        except Exception as e:
            _log("ConversationalExecution.DispatchError", str(e))

        res = {
            "status": "success",
            "action": "conversational_reply",
            "lane": "CONVERSATIONAL_EXECUTION",
            "reply": assistant_reply,
            "early_return": False,
        }
        if trace:
            trace.early_return = False
            trace.response_status = 200
            trace.response_payload = res
        return res

    @classmethod
    async def _process_activation(
        cls,
        token_suffix: str,
        sender_phone: str,
        phone_number_id: str,
        raw_text: str,
        trace: Optional[Any] = None,
        is_user_initiated: bool = True,
        raw_msg: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Deterministic activation validator against DB / Onboarding Service.
        """
        canonical_token = f"BT-{token_suffix}"
        clean_phone = normalize_phone_number(sender_phone) or re.sub(r"\D", "", sender_phone)

        supabase = get_supabase()
        matched_tenant = None
        is_from_db = False

        if supabase:
            try:
                candidate_tenants = []
                for token_val in [canonical_token, token_suffix, canonical_token.lower()]:
                    res = (
                        supabase.table("tenants")
                        .select("*")
                        .filter("metadata->>wa_verification_token", "eq", token_val)
                        .execute()
                    )
                    if res and res.data:
                        candidate_tenants.extend(res.data)
                        break

                if candidate_tenants:
                    matched_tenant = candidate_tenants[0]
                    is_from_db = True
            except Exception as db_err:
                logger.error(f"[PlatformActivation] DB Error: {db_err}")
                if trace and hasattr(trace, "early_return"):
                    trace.early_return = True
                    trace.response_status = 503
                return {
                    "status": "error",
                    "error": "DATABASE_UNAVAILABLE",
                    "message": "Database is temporarily unreachable. Controlled failure returned.",
                }

        # Fallback to in-memory onboarding service for testing / dev mode
        if not matched_tenant:
            try:
                from app.services.onboarding_service import onboarding_service
                for t_slug, t_data in onboarding_service._tenants_by_slug.items():
                    t_meta = t_data.get("metadata") or {}
                    cand_tokens = [
                        str(t_meta.get("wa_verification_token") or t_data.get("wa_verification_token") or "").upper().strip(),
                        str(t_meta.get("code") or t_data.get("code") or "").upper().strip(),
                        str(t_meta.get("token") or t_data.get("token") or "").upper().strip(),
                    ]
                    if any(ct in (canonical_token, token_suffix) for ct in cand_tokens if ct):
                        matched_tenant = t_data
                        break
            except Exception:
                pass

        if not matched_tenant:
            fail_msg = (
                f"Kode verifikasi {canonical_token} tidak ditemukan. "
                "Pastikan Anda memasukkan kode yang tertera di browser pendaftaran BoonTrack."
            )
            if is_user_initiated:
                try:
                    await send_whatsapp_text(
                        to_phone=clean_phone,
                        text=fail_msg,
                        tenant_id="shop",
                        phone_number_id=phone_number_id,
                    )
                except Exception:
                    pass

            return {
                "status": "rejected",
                "lane": "DETERMINISTIC_ACTIVATION",
                "reason": "REGISTRATION_NOT_FOUND",
                "verified": False,
                "token": canonical_token,
                "reply": fail_msg,
                "early_return": True,
            }

        # Verify idempotency
        current_status = str(matched_tenant.get("status") or "").lower().strip()
        allowed_pending = ["pending_wa_verification", "pending", "pending_activation", "unverified", "trial"]
        if current_status not in allowed_pending and not matched_tenant.get("is_active") is False:
            already_active_msg = "Nomor WhatsApp Anda sudah terverifikasi sebelumnya. Silakan lanjutkan pengaturan toko di browser."
            return {
                "status": "success",
                "action": "store_activation",
                "lane": "DETERMINISTIC_ACTIVATION",
                "idempotency_hit": True,
                "verified": True,
                "tenant_slug": matched_tenant.get("slug"),
                "token": canonical_token,
                "reply": already_active_msg,
                "early_return": True,
            }

        # Perform activation
        tenant_slug = matched_tenant.get("slug")
        success_msg = (
            "Selamat! Nomor WhatsApp Anda berhasil diverifikasi untuk akun BoonTrack. "
            "Silakan lanjutkan pengaturan toko Anda di browser."
        )

        meta = matched_tenant.get("metadata") or {}
        meta["wa_verification_status"] = "verified"
        meta["wa_verified"] = True
        meta["is_verified"] = True
        meta["phone"] = clean_phone
        meta["whatsapp_number"] = clean_phone
        meta["wa_verified_at"] = datetime.now(timezone.utc).isoformat()
        matched_tenant["status"] = "active"
        matched_tenant["is_active"] = True
        matched_tenant["metadata"] = meta

        if supabase and is_from_db:
            try:
                tenant_id = matched_tenant.get("id")
                if tenant_id:
                    supabase.table("tenants").update({
                        "status": "active",
                        "is_active": True,
                        "metadata": meta,
                    }).eq("id", tenant_id).execute()
            except Exception as e:
                logger.error(f"[PlatformActivation] DB Update error: {e}")

        try:
            await send_whatsapp_text(
                to_phone=clean_phone,
                text=success_msg,
                tenant_id="shop",
                phone_number_id=phone_number_id,
            )
        except Exception:
            pass

        return {
            "status": "success",
            "action": "store_activation",
            "lane": "DETERMINISTIC_ACTIVATION",
            "verified": True,
            "tenant_slug": tenant_slug,
            "token": canonical_token,
            "reply": success_msg,
            "free_form_dispatched": True,
            "messaging_window": "USER_INITIATED",
            "early_return": True,
        }
