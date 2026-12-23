from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import os
import re
import uuid
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable
from zoneinfo import ZoneInfo

from src.core.security_logger import security_audit
from src.core.ai_safety import (
    BOOKING_FAILURE_REPLY,
    BOOKING_RECEIVED_REPLY,
    replay_requires_intervention,
)
from src.core.billing.suspension import is_org_suspended
from src.core.billing.quota_reservations import KnowledgeRevoked, QuotaLease
from src.core.ai_reliability.runtime import runtime_enabled
from src.core.ai_reliability.guardrails_v2 import claims_booking_completion_v2
from src.core.channels.base import ChannelOutboundPort
from src.core.channels.delivery import DeliveryUnconfirmed, provider_message_id
from src.core.channels.instagram_adapter import InstagramOutboundAdapter
from src.core.channels.router import OutboundChannelRouter
from src.core.channels.whatsapp_adapter import WhatsAppOutboundAdapter
from src.core.guardrails.feedback import rileva_feedback_emoji
from src.core.inbound.legacy_pipeline import LegacyInboundPipeline
from src.core.inbound.models import ProcessingOutcome
from src.core.notifications.email_service import enqueue_escalation
from src.core.receptionist.conversation_orchestrator import ConversationOrchestrator
from src.core.receptionist.models import OrchestrationInput
from src.whatsapp.config import AppConfig, load_tenant_config

logger = logging.getLogger(__name__)

HEARTBEAT_INTERVAL = 30
ORG_SUSPENDED_REPLY = "Grazie per averci scritto, ti risponderemo al piu' presto."
DISCLOSURE_TEXT = (
    "Ciao! Sono l'assistente automatico di {nome}, un sistema di intelligenza "
    "artificiale. Scrivi OPERATORE se vuoi parlare con una persona."
)
DISCLOSURE_TEXT_EN = (
    "Hi! I'm the AI assistant for {nome}. Type OPERATORE to speak to a person."
)
HUMAN_WAIT_REPLY = "Ti passo una persona dello staff, un attimo!"
HUMAN_WAIT_REPLY_EN = "I'll connect you with a member of our staff. One moment, please!"
_DISCLOSURES = {
    "it": DISCLOSURE_TEXT, "en": DISCLOSURE_TEXT_EN,
    "fr": "Bonjour ! Je suis l’assistant IA de {nome}. Écrivez OPERATORE pour parler à une personne.",
    "de": "Hallo! Ich bin der KI-Assistent von {nome}. Für ein Gespräch mit dem Team schreibe OPERATORE.",
    "es": "¡Hola! Soy el asistente de IA de {nome}. Escribe OPERATORE para hablar con una persona.",
}
_WAIT_REPLIES = {
    "it": HUMAN_WAIT_REPLY, "en": HUMAN_WAIT_REPLY_EN,
    "fr": "Je vous mets en relation avec notre équipe. Un instant, s’il vous plaît.",
    "de": "Ich leite die Anfrage an unser Team weiter. Einen Moment bitte.",
    "es": "Te pongo en contacto con nuestro equipo. Un momento, por favor.",
}


@dataclass(frozen=True)
class BookingApplicationResult:
    requires_staff: bool
    persisted_state: str | None = None


def _booking_application_result(booking: dict | None) -> BookingApplicationResult:
    if not isinstance(booking, dict):
        return BookingApplicationResult(True)
    state = str(booking.get("stato", "")).lower()
    if state in {"confermata", "confermato", "confirmed"} and not booking.get("richiede_intervento"):
        return BookingApplicationResult(False, "confirmed")
    if state in {"in_attesa", "da_verificare", "pending"}:
        return BookingApplicationResult(True, "pending")
    return BookingApplicationResult(True)


def _get_proc_symbol(name: str, default_val: Any) -> Any:
    from unittest.mock import AsyncMock, MagicMock
    if isinstance(default_val, (AsyncMock, MagicMock)):
        return default_val
    import sys
    mod = sys.modules.get("src.whatsapp.inbound_processor")
    if mod and hasattr(mod, name):
        val = getattr(mod, name)
        if isinstance(val, (AsyncMock, MagicMock)) or val is not default_val:
            return val
    return default_val


def _extract_from(content: dict) -> str:
    if not isinstance(content, dict):
        return ""
    return str(content.get("from") or content.get("from_") or "").strip()


def _explicit_booking_intent(newest_first: list[str]) -> bool:
    """Conservative deterministic customer authorization, never model output.

    An ambiguous continuation may use a recent explicit customer request, but
    a later denial/cancellation stops the search and requires a human.
    """
    return _booking_request_index(newest_first) is not None


def _claims_booking_completion(text: str) -> bool:
    """Recognize explicit completion claims across all 5 supported languages (IT/EN/FR/DE/ES)."""
    return re.search(
        # Italian
        r"\b(?:prenotazione|appuntamento)\s+(?:(?:è|e'|risulta|[èe] stat[ao])\s+)?"
        r"(?:confermat[ao]|annullat[ao]|cancellat[ao]|fissat[ao]|spostat[ao])\b"
        # English
        r"|\b(?:your\s+)?(?:booking|appointment|reservation)\s+(?:(?:is|was|has been)\s+)?"
        r"(?:confirmed|cancelled|canceled|rescheduled|booked)\b"
        # French
        r"|\b(?:votre\s+|la\s+)?(?:r[ée]servation|rendez-vous)\s+(?:(?:est|a [ée]t[ée])\s+)?"
        r"(?:confirm[ée]e?|annul[ée]e?|d[ée]plac[ée]e?|reprogramm[ée]e?)\b"
        # German (supports verb-final clauses with short intervening adverbials)
        r"|\b(?:ihre?\s+|die\s+|der\s+)?(?:buchung|reservierung|termin)\s+(?:(?:ist|wurde)\s+(?:[^.!?;,\s]+\s+){0,6})?"
        r"(?:best[äa]tigt|storniert|abgesagt|verschoben|gebucht)\b"
        # Spanish
        r"|\b(?:tu\s+|su\s+|la\s+)?(?:reserva|cita)\s+(?:(?:est[áa]|fue|ha sido)\s+)?"
        r"(?:confirmad[ao]|cancelad[ao]|anulad[ao]|reprogramad[ao])\b",
        text, flags=re.IGNORECASE,
    ) is not None


def _booking_request_index(newest_first: list[str]) -> int | None:
    for index, text in enumerate(newest_first):
        normalized = (text or "").strip().lower()
        if re.search(r"\b(non|annulla|cancella|cancel|don't|do not)\b", normalized):
            return None
        if re.search(
            r"^(?:(?:ciao|salve|buongiorno|buonasera)[,! ]+)?"
            r"(?:(?:vorrei|voglio|desidero|posso|potrei|vogliamo|vorremmo)\s+prenotare\b"
            r"|prenot(?:a|o)\b|(?:i would like to|i want to|please)\s+(?:book|reserve)\b)",
            normalized,
        ):
            return index
        if not re.fullmatch(
            r"(?:(?:s[iì]|ok|va bene|confermo|perfetto)(?:[,! ]+grazie)?"
            r"|(?:alle?\s+)?\d{1,2}[:.]\d{2}(?:\s+per\s+(?:\d{1,2}|due|tre|quattro)"
            r"\s*(?:persone|coperti)?)?|(?:siamo|per)\s+\d{1,2}\s*(?:persone|coperti)?)"
            r"[.! ]*", normalized,
        ):
            return None
    return None


def _booking_values_match(rows, proposal, source_timestamp, *, default_coperti=None,
                          timezone_name="Europe/Rome") -> bool:
    """Only explicit, unambiguous customer facts authorize mandatory values."""
    if proposal is None:
        return False
    dates, times, parties = set(), set(), set()
    words = {"uno": 1, "una": 1, "due": 2, "tre": 3, "quattro": 4,
             "cinque": 5, "sei": 6, "sette": 7, "otto": 8, "nove": 9, "dieci": 10}
    number = r"\d{1,2}|uno|una|due|tre|quattro|cinque|sei|sette|otto|nove|dieci"
    for row in rows:
        if row["created_at"] > source_timestamp:
            return False
        try:
            anchor = row["created_at"].astimezone(ZoneInfo(timezone_name)).date()
        except (ValueError, KeyError):
            return False
        text = (row["content_text"] or "").lower()
        for match in re.finditer(r"\b\d{4}-\d{2}-\d{2}\b", text):
            try:
                dates.add(date.fromisoformat(match.group()).isoformat())
            except ValueError:
                return False
        for match in re.finditer(r"\b(\d{1,2})[/.](\d{1,2})[/.](\d{4})\b", text):
            try:
                dates.add(date(int(match[3]), int(match[2]), int(match[1])).isoformat())
            except ValueError:
                return False
        for word, offset in (("oggi", 0), ("domani", 1), ("dopodomani", 2)):
            if re.search(rf"\b{word}\b", text):
                dates.add((anchor + timedelta(days=offset)).isoformat())
        for match in re.finditer(r"(?<![\d./])(\d{1,2})[:.](\d{2})(?![\d./])", text):
            hour, minute = int(match[1]), int(match[2])
            if hour > 23 or minute > 59:
                return False
            times.add(f"{hour:02d}:{minute:02d}")
        for match in re.finditer(r"\balle\s+(\d{1,2})(?![\d:.])\b", text):
            hour = int(match[1])
            if hour > 23:
                return False
            times.add(f"{hour:02d}:00")
        for pattern in (rf"\b(?:per|siamo|in)\s+({number})(?![\d/:.-])\b",
                        rf"\b({number})\s+(?:persone|coperti)\b"):
            for match in re.finditer(pattern, text):
                value = match[1]
                parties.add(int(value) if value.isdigit() else words[value])
    if not parties and type(default_coperti) is int and default_coperti > 0:
        parties.add(default_coperti)
    return (dates == {proposal.data} and times == {proposal.ora}
            and parties == {proposal.coperti})


def _booking_action_is_fresh(source, proposal) -> bool:
    now = source["verified_now"]
    if not timedelta(0) <= now - source["created_at"] <= timedelta(minutes=30):
        return False
    try:
        org_timezone = ZoneInfo(source.get("timezone") or "Europe/Rome")
        local = datetime.fromisoformat(f"{proposal.data}T{proposal.ora}")
        valid_slots = []
        for fold in (0, 1):
            candidate = local.replace(tzinfo=org_timezone, fold=fold)
            if candidate.astimezone(timezone.utc).astimezone(org_timezone).replace(tzinfo=None) == local:
                valid_slots.append(candidate)
        if not valid_slots or len({slot.utcoffset() for slot in valid_slots}) != 1:
            return False
        return valid_slots[0].astimezone(timezone.utc) > now.astimezone(timezone.utc)
    except (ValueError, KeyError):
        return False


def _customer_name_from_messages(rows) -> str | None:
    """Only a customer's explicit self-identification can supply a name."""
    names = set()
    for row in rows:
        text = row["content_text"] or ""
        match = re.search(
            r"\bmi\s+chiamo\s+([A-Za-zÀ-ÖØ-öø-ÿ'’-]{2,40}"
            r"(?:\s+[A-Za-zÀ-ÖØ-öø-ÿ'’-]{2,40})?)\b", text, re.IGNORECASE,
        )
        if match:
            names.add(" ".join(match[1].split()))
    return next(iter(names)) if len(names) == 1 else None


async def decorate_with_disclosure(
    org_id, from_number: str, testo: str, repo, nome_attivita: str = "Attivita"
) -> tuple[str, uuid.UUID | None]:
    if not from_number:
        return testo, None
    contact = await repo.get_or_create_contact(org_id, from_number)
    if contact.get("ai_disclosure_sent_at"):
        return testo, None
    return DISCLOSURE_TEXT.format(nome=nome_attivita) + "\n\n" + testo, contact["id"]


class InboundProcessingService:
    """
    Servizio applicativo puro che orchestra la pipeline dei 12 step per l'elaborazione
    di messaggi inbound multicanale (WhatsApp & Instagram).
    """

    def __init__(
        self,
        app_config: AppConfig,
        repo: Any,
        service: Any = None,
        booking_service: Any = None,
        orchestrator: ConversationOrchestrator | None = None,
        channel_router: OutboundChannelRouter | None = None,
        send_reply_fn: Callable | None = None,
        finalize_fn: Callable | None = None,
    ):
        self.app_config = app_config
        self.repo = repo
        self.service = service
        self.booking_service = booking_service

        # Feature flags: l'orchestrator è configurabile da AppConfig o env
        self.use_orchestrator = getattr(
            app_config, "use_conversation_orchestrator", False
        ) or (
            os.getenv("USE_CONVERSATION_ORCHESTRATOR", "false").lower()
            in ("true", "1", "yes")
        )
        self.shadow_orchestrator = (
            os.getenv("SHADOW_ORCHESTRATOR", "false").lower() in ("true", "1", "yes")
        )

        if orchestrator is not None:
            self.orchestrator = orchestrator
        elif self.use_orchestrator or self.shadow_orchestrator:
            self.orchestrator = ConversationOrchestrator(
                org_repo=getattr(repo, "org_repo", repo),
                doc_repo=getattr(repo, "doc_repo", repo),
                billing_repo=getattr(repo, "billing_repo", repo),
                conv_repo=getattr(repo, "conv_repo", repo),
                booking_service=booking_service,
                fast_path_matcher=service.fast_path_match if service else None,
            )
        else:
            self.orchestrator = None

        if channel_router is not None:
            self.channel_router = channel_router
        else:
            wa_adapter = WhatsAppOutboundAdapter(service)
            ig_adapter = InstagramOutboundAdapter(
                repo, getattr(app_config, "encryption_key", "")
            )
            self.channel_router = OutboundChannelRouter(
                {"whatsapp": wa_adapter, "instagram": ig_adapter}
            )

        self.legacy_pipeline = LegacyInboundPipeline(repo, booking_service)
        self._send_reply_fn = send_reply_fn
        self._finalize_fn = finalize_fn

    async def _heartbeat_loop(self, msg_id, organization_id):
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                await self.repo.update_heartbeat(msg_id, organization_id)
        except asyncio.CancelledError:
            pass

    async def _finalize_message(
        self,
        msg_id: str,
        handling_type: str = "ai_handled",
        organization_id: Any = None,
        meta_message_id: str | None = None,
        **kwargs,
    ) -> bool:
        if self._finalize_fn:
            return await self._finalize_fn(
                msg_id,
                handling_type=handling_type,
                meta_message_id=meta_message_id,
                organization_id=organization_id,
            )
        if meta_message_id:
            await self.repo.mark_message_sent(msg_id, meta_message_id, organization_id)
        return await self.repo.try_mark_replied(
            msg_id, handling_type=handling_type, organization_id=organization_id
        )

    async def _send_reply(
        self,
        org_id,
        msg: dict,
        content: dict,
        tenant_config,
        testo_risposta: str,
        handling_type: str = "ai_handled",
    ) -> dict:
        if self._send_reply_fn:
            result = await self._send_reply_fn(
                org_id, msg, content, tenant_config, testo_risposta, handling_type
            )
            provider_message_id(result)
            return result
        canale = msg.get("canale") or "whatsapp"
        to_dest = _extract_from(content)
        adapter = self.channel_router.get_adapter(canale)
        # Chiave deterministica per inbound: doppio processing dello stesso
        # messaggio riusa la riga esistente (mai doppio invio Meta; invio se
        # la riga non e' mai partita). Non tocca i custom _send_reply_fn.
        reply_key = f"reply:{msg.get('id')}" if msg.get("id") else None
        res = await adapter.send_reply(
            org_id=org_id,
            to_destination=to_dest,
            text=testo_risposta,
            tenant_config=tenant_config,
            handling_type=handling_type,
            idempotency_key=reply_key,
        )
        if not res.success:
            raise DeliveryUnconfirmed(res.error or "Outbound delivery failed")
        result = res.raw_response or {"wam_id": res.wam_id}
        provider_message_id(result)
        return result

    async def _send_automated_reply(
        self, org_id, msg, content, tenant_config, text, nome, *, handling_type="ai_handled", dedup=False, knowledge_epoch=None,
    ):
        decorate = _get_proc_symbol("decorate_with_disclosure", decorate_with_disclosure)
        sender = _extract_from(content)
        decorated, contact_id = await decorate(org_id, sender, text, self.repo, nome)
        guard = getattr(type(self.repo), "ai_disclosure_guard", None)
        first = contact_id is not None and guard is not None
        scope = guard(self.repo, org_id, contact_id, postgres_dsn=self.app_config.postgres_dsn) if first else nullcontext(True)
        async with scope as acquired:
            if not acquired:
                raise DeliveryUnconfirmed("First AI disclosure is being sent")
            if first:
                decorated, contact_id = await decorate(org_id, sender, text, self.repo, nome)
            if contact_id is not None and runtime_enabled():
                from src.core.ai_reliability.runtime import _detect_language
                if decorated == DISCLOSURE_TEXT.format(nome=nome) + "\n\n" + text:
                    language = _detect_language(msg.get("content_text") or "")
                    decorated = _DISCLOSURES[language].format(nome=nome) + "\n\n" + text
            if sender and msg.get("id"):
                # A receipt on this or another reply can change the contact marker.
                # On retry, preserve only the known disclosure variant of the
                # authorized text and let the adapter validate the full payload.
                lookup = getattr(self.repo, "check_idempotency", None)
                if lookup is not None:
                    existing = await lookup(str(org_id), f"reply:{msg['id']}")
                    if isinstance(existing, dict) and existing.get("direction") == "outbound":
                        stored = existing.get("content_text")
                        for template in _DISCLOSURES.values():
                            prefix, suffix = template.split("{nome}", 1)
                            ending = suffix + "\n\n" + text
                            if (isinstance(stored, str) and len(stored) > len(prefix) + len(ending)
                                    and stored.startswith(prefix) and stored.endswith(ending)):
                                decorated = stored
                                break
            if knowledge_epoch is not None:
                # Read entitlement and version together before saving outbound
                # dedup or dispatching, immediately before transport send.
                from src.core.documenti.access import snapshot_allows_rag
                from src.core.guardrails.validator import guardrails_v2_enabled
                try:
                    async with asyncio.timeout(3), self.repo.pool.acquire() as conn:
                        row = await conn.fetchrow(
                            "SELECT *,clock_timestamp() AS verified_now FROM organizations WHERE id=$1",
                            uuid.UUID(str(org_id)),
                        )
                    valid = (runtime_enabled() and guardrails_v2_enabled() and type(knowledge_epoch) is int
                             and row is not None and row["knowledge_epoch"] == knowledge_epoch
                             and snapshot_allows_rag(dict(row), org_id))
                except Exception:
                    valid = False
                if not valid:
                    raise KnowledgeRevoked("Knowledge access changed before dispatch")
            if dedup:
                await self.repo.save_outbound_dedup(msg["id"], org_id, decorated)
            result = await self._send_reply(org_id, msg, content, tenant_config, decorated, handling_type)
            if contact_id is not None:
                try:
                    await self.repo.mark_ai_disclosure_sent(contact_id, org_id)
                except Exception:
                    # An unrecorded receipt can repeat the disclosure on a later
                    # reply. It must never suppress disclosure or replay this send.
                    logger.warning("disclosure=receipt_not_persisted organization_id=%s message_id=%s", org_id, msg["id"])
            return result, decorated

    async def _escalate(self, org_id, msg, content, tenant_config, text, handling_type="escalated", *, ai_name=None, knowledge_epoch=None):
        """Create the staff ticket regardless of courtesy-message delivery."""
        if runtime_enabled() and handling_type == "escalated" and text:
            from src.core.guardrails.validator import FALLBACK_STAFF_TEXT
            from src.core.ai_reliability.runtime import _detect_language
            if text in (FALLBACK_STAFF_TEXT, HUMAN_WAIT_REPLY):
                language = _detect_language(msg.get("content_text") or "")
                if language != "it":
                    text = _WAIT_REPLIES[language]
        try:
            conv = await self.repo.escalate_to_human(str(msg["conversation_id"]), org_id)
            if not conv and runtime_enabled():
                current = await self.repo.get_conversation(str(msg["conversation_id"]), org_id)
                if not current or current.get("ticket_status") not in {"PENDING_STAFF", "CLAIMED"}:
                    raise RuntimeError("Staff handoff was not persisted")
                text = ""  # An existing ticket owns the courtesy notice.
            if conv:
                try:
                    _get_proc_symbol("enqueue_escalation", enqueue_escalation)(
                        org_id=str(org_id), conversation_id=str(msg["conversation_id"]),
                        contact_name=_extract_from(content) or "cliente",
                        pool=getattr(self.repo, "pool", None),
                    )
                except Exception as alert_exc:
                    # DB ticket PENDING_STAFF is already committed and authoritative.
                    # Never roll back or re-enter escalation on alert dispatch failure.
                    logger.warning(
                        "escalation_alert_enqueue_failed organization_id=%s "
                        "conversation_id=%s message_id=%s trace_id=%s error_type=%s",
                        org_id,
                        msg.get("conversation_id"),
                        msg.get("id"),
                        msg.get("trace_id", "unavailable"),
                        type(alert_exc).__name__,
                    )
        except Exception:
            logger.exception("Escalation failed org_id=%s message_id=%s", org_id, msg["id"])
            await self.repo.record_processing_failure(msg["id"], org_id, "escalation_failed")
            return ProcessingOutcome(action="error", handling_type="escalation_failed")

        meta_id = None
        try:
            if text:
                if ai_name is None:
                    res = await self._send_reply(org_id, msg, content, tenant_config, text, handling_type)
                else:
                    res, _ = await self._send_automated_reply(
                        org_id, msg, content, tenant_config, text, ai_name, handling_type=handling_type, knowledge_epoch=knowledge_epoch,
                    )
                meta_id = provider_message_id(res)
        except Exception:
            # The deterministic staff transition already succeeded. Retrying
            # the inbound message could invoke the LLM or the courtesy send a
            # second time, so keep the human escalation authoritative. The
            # outbound row (when created) remains queued/ambiguous for explicit
            # reconciliation and this structured error is observable without
            # logging message content or credentials.
            logger.exception(
                "escalation_notice_delivery_failed organization_id=%s "
                "conversation_id=%s message_id=%s trace_id=%s",
                org_id,
                msg.get("conversation_id"),
                msg.get("id"),
                msg.get("trace_id", "unavailable"),
            )

        await self._finalize_message(
            msg["id"],
            handling_type=handling_type,
            meta_message_id=meta_id,
            organization_id=org_id,
        )
        return ProcessingOutcome(action="handled", handling_type=handling_type, richiede_umano=True)

    async def process_message(self, msg: dict) -> ProcessingOutcome:
        async with QuotaLease() as lease:
            return await self._process_message(msg, lease)

    async def _booking_context(self, org_id, msg, proposal, *, conn=None,
                               require_latest=False, require_explicit_party=False):
        """Read-only, tenant-scoped proof of an unconsumed customer request."""
        if str(msg.get("organization_id")) != str(org_id):
            return None
        async def read_context(conn):
            source = await conn.fetchrow(
                """SELECT m.content,m.conversation_id,m.created_at,m.billed_at,c.canale,o.business_profile,o.timezone,
                          o.subscription_status,o.subscription_id,o.trial_start,o.trial_end,
                          o.current_period_start,o.current_period_end,o.ai_accounting_blocked,
                          clock_timestamp() AS verified_now
                     FROM messages m JOIN conversations c
                       ON c.id=m.conversation_id AND c.organization_id=m.organization_id
                     JOIN organizations o ON o.id=m.organization_id
                    WHERE m.organization_id=$1 AND c.organization_id=$1 AND o.id=$1 AND m.id=$2
                      AND m.direction='inbound' AND m.deleted_at IS NULL""",
                uuid.UUID(str(org_id)), uuid.UUID(str(msg["id"])),
            )
            if source is None or str(source["conversation_id"]) != str(msg.get("conversation_id")):
                return None
            if require_latest:
                newest = await conn.fetchval(
                    """SELECT id FROM messages WHERE organization_id=$1 AND conversation_id=$2
                         AND direction='inbound' AND deleted_at IS NULL
                        ORDER BY created_at DESC,id DESC LIMIT 1""",
                    uuid.UUID(str(org_id)), source["conversation_id"],
                )
                if str(newest) != str(msg["id"]):
                    return None
            # A stored reply may be delivered after admission is blocked, but
            # it cannot authorize a new privileged booking in that state.
            from src.core.billing.quota_reservations import QuotaConflict, _period
            if source["ai_accounting_blocked"]:
                return None
            try:
                _period(dict(source), source["verified_now"], uuid.UUID(str(org_id)))
            except QuotaConflict:
                return None
            history = await conn.fetch(
                """SELECT id,content_text,created_at FROM messages
                    WHERE organization_id=$1 AND conversation_id=$2
                      AND direction='inbound' AND deleted_at IS NULL
                      AND created_at <= $3 AND created_at >= $3 - interval '30 minutes'
                    ORDER BY (id=$4) DESC,created_at DESC,id DESC LIMIT 20""",
                uuid.UUID(str(org_id)), source["conversation_id"], source["created_at"],
                uuid.UUID(str(msg["id"])),
            )
            request_index = _booking_request_index([row["content_text"] for row in history])
            if request_index is None:
                return None
            from src.core.verticals import get_vertical_strategy
            profile = source["business_profile"] or {}
            if isinstance(profile, str):
                profile = json.loads(profile)
            strategy = get_vertical_strategy(profile.get("verticale"), organization_id=str(org_id))
            if not _booking_values_match(
                history[:request_index + 1], proposal, source["created_at"],
                default_coperti=None if require_explicit_party else strategy.default_coperti,
                timezone_name=dict(source).get("timezone") or "Europe/Rome",
            ):
                return None
            if request_index > 0 and source["billed_at"] is None and await conn.fetchval(
                """SELECT EXISTS(SELECT 1 FROM bookings b JOIN messages m
                       ON m.id::text=b.source_message_id AND m.organization_id=b.organization_id
                     WHERE b.organization_id=$1 AND m.organization_id=$1 AND m.conversation_id=$2
                       AND m.created_at >= $3 AND b.source_message_id<>$4)""",
                uuid.UUID(str(org_id)), source["conversation_id"],
                history[request_index]["created_at"], str(msg["id"]),
            ):
                return None
            verified = dict(source)
            verified["booking_source_message_id"] = str(history[request_index]["id"])
            verified["customer_name"] = _customer_name_from_messages(history[:request_index + 1])
            return verified
        if conn is not None:
            return await read_context(conn)
        async with self.repo.pool.acquire() as acquired:
            return await read_context(acquired)

    async def _apply_committed_booking(self, org_id, msg, content, canonical) -> BookingApplicationResult:
        """Apply an A04-committed A05 proposal only through the private worker.

        No BookingService/legacy writer fallback is allowed here: the worker
        rechecks A04, tenant ingress, customer intent, the fixed restaurant
        policy and allocation catalog, then commits booking/receipt/outbox in
        one private transaction. A failure never refunds the response quota.
        """
        from src.models.schemas import RispostaOutput

        response = RispostaOutput.model_validate(canonical)
        pren = response.prenotazione
        if response.richiede_umano or pren is None:
            return BookingApplicationResult(False)
        if not (pren.data and pren.ora and pren.coperti):
            return BookingApplicationResult(True)
        from src.core.db.inbound_worker_provenance import private_booking_worker_enabled
        private_pool = getattr(self, "private_booking_pool", None)
        application_pool = getattr(self, "private_booking_application_pool", None)
        if not private_booking_worker_enabled() or private_pool is None:
            return BookingApplicationResult(True)
        if application_pool is None:
            return BookingApplicationResult(True)
        try:
            from src.core.bookings.worker_authority import WorkerBookingAuthority
            booking_id = await WorkerBookingAuthority().process_a05_booking(
                private_pool, org_id, msg["id"], canonical,
                application_pool=application_pool,
            )
            if not booking_id:
                return BookingApplicationResult(True)
            return BookingApplicationResult(False)
        except Exception as exc:
            logger.warning("inbound=postcommit_booking_requires_staff organization_id=%s message_id=%s error_type=%s",
                           org_id, msg.get("id"), type(exc).__name__)
            return BookingApplicationResult(True)

    async def _process_message(self, msg: dict, lease: QuotaLease) -> ProcessingOutcome:
        v2 = runtime_enabled()
        org_id = msg["organization_id"]
        text = msg.get("content_text", "")
        content = msg.get("content", {})
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except Exception:
                content = {}
        if not isinstance(content, dict):
            content = {}
        canale = msg.get("canale") or "whatsapp"

        # STOP is a consent command. It must be persisted even when the
        # organization has exhausted its paid message quota.
        if self.service:
            from src.core.ai_reliability.flags import _env_bool
            if v2 or _env_bool("MELPIS_AI_REL_MULTILINGUAL_TZ"):
                from src.core.ai_reliability.fact_contract import is_safe_opt_out
                opt_out = {"is_opt_out": is_safe_opt_out(text), "confidence": "high"}
            else:
                opt_out = await self.service.check_opt_out(text)
            if opt_out["is_opt_out"]:
                from_number = _extract_from(content)
                contact = await self.repo.get_or_create_contact(org_id, from_number)
                await self.repo.record_consent_event(
                    contact_id=contact["id"],
                    event_type="opt_out",
                    method="keyword_match",
                    triggering_message_id=msg["id"],
                    matched_text=text,
                    organization_id=org_id,
                )
                security_audit(
                    "consent_opt_out",
                    contact_id=str(contact["id"]),
                    organization_id=str(org_id),
                )
                await self._finalize_message(
                    msg["id"], handling_type="opt_out", organization_id=org_id
                )
                return ProcessingOutcome(action="handled", handling_type="opt_out")

        # ── STEP 1: Quota Check & Claim Atomico (P0 Concorrenza) ──────────────
        claim_result = await self.repo.claim_message_for_processing(msg["id"], org_id)
        status = claim_result.get("status")
        if status in ("not_found", "already_sent"):
            return ProcessingOutcome(action="ignored", handling_type=status)
        if status == "currently_processing":
            logger.info(
                "Message %s is currently being processed by another worker. Yielding.",
                msg["id"],
            )
            return ProcessingOutcome(action="yielded", handling_type="currently_processing")

        if status == "legacy_charge_pending":
            logger.warning(
                "inbound=legacy_charge_pending organization_id=%s message_id=%s trace_id=%s",
                org_id, msg["id"], msg.get("trace_id", "unavailable"),
            )
            return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")

        if status == "quota_exceeded":
            cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
            tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
            return await self._escalate(org_id, msg, content, tenant_config,
                "Stiamo ricevendo troppe richieste, attendi l'operatore.", "quota_exceeded")

        # A lookup-error quarantine remains restricted even if classification
        # later recovers; the persisted envelope must never enter the model.
        from src.core.bookings.privacy_boundary import QUARANTINE_TEXT
        if text == QUARANTINE_TEXT:
            cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
            tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
            return await self._escalate(org_id, msg, content, tenant_config,
                                        HUMAN_WAIT_REPLY, "classification_quarantine")

        # ── STEP 3: Richiesta Operatore Umano (Invariante 11) ─────────────────
        if self.service:
            wants_human = await self.service.check_human_request(text)
            if wants_human:
                cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
                tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
                return await self._escalate(org_id, msg, content, tenant_config, HUMAN_WAIT_REPLY)
            if await self.service.check_human_request(text, "en"):
                cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
                tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
                profile = getattr(tenant_config, "business_profile", None)
                if not isinstance(profile, dict):
                    profile = await self.repo.get_org_business_profile(org_id)
                if isinstance(profile, dict) and "en" in (profile.get("lingue_supportate") or []):
                    return await self._escalate(org_id, msg, content, tenant_config, HUMAN_WAIT_REPLY_EN)

        # ── STEP 4: Feedback Emoji Customer (👍 / 👎) ──────────────────────────
        feedback_emoji = rileva_feedback_emoji(text)
        if feedback_emoji:
            await self._handle_feedback_emoji(org_id, msg, feedback_emoji)
            return ProcessingOutcome(action="handled", handling_type="feedback")

        # ── STEP 5: Booking Reminder Reply ────────────────────────────────────
        if self.booking_service:
            booking_reply = await self.booking_service.handle_reminder_reply(
                org_id, _extract_from(content), text
            )
            if booking_reply == "handoff":
                cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
                tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
                return await self._escalate(
                    org_id, msg, content, tenant_config, "", handling_type="escalated"
                )
            if booking_reply:
                await self._finalize_message(
                    msg["id"], handling_type="automation", organization_id=org_id
                )
                return ProcessingOutcome(action="handled", handling_type="automation")

        # ── STEP 6: Sospensione Tenant (Invariante 8) ──────────────────────────
        state = await self.repo.get_org_subscription_state(org_id)
        generation_blocked = not state or state.get("ai_accounting_blocked") or is_org_suspended(
            state.get("subscription_status"), state.get("trial_end")
        )
        # A marker only permits reaching strict A04 replay verification below;
        # it cannot grant a fresh reservation/provider call. Do not replace an
        # already committed answer merely because new generation is blocked.
        if generation_blocked and claim_result.get("ai_reply_cache") is None:
            logger.warning(
                "org_id=%s message_id=%s event=org_suspended — risposta AI inibita",
                org_id,
                msg["id"],
            )
            cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
            tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
            try:
                res = await self._send_reply(
                    org_id,
                    msg,
                    content,
                    tenant_config,
                    ORG_SUSPENDED_REPLY,
                    handling_type="automation",
                )
                meta_id = provider_message_id(res)
                await self._finalize_message(
                    msg["id"],
                    handling_type="suspended",
                    meta_message_id=meta_id,
                    organization_id=org_id,
                )
            except Exception as e:
                logger.error("Org suspended message send failed for %s: %s", msg["id"], e)
                return ProcessingOutcome(action="error", handling_type="delivery_failed", error=str(e))
            return ProcessingOutcome(action="handled", handling_type="suspended")

        # ── STEP 7: Ticket Claimed da Operatore Staff ──────────────────────────
        get_conv_fn = getattr(self.repo, "get_conversation", None)
        if get_conv_fn is not None:
            conv_res = get_conv_fn(str(msg["conversation_id"]), org_id)
            conversation = await conv_res if inspect.isawaitable(conv_res) else conv_res
            if (
                isinstance(conversation, dict)
                and (conversation.get("ticket_status") == "CLAIMED"
                     or (runtime_enabled() and conversation.get("ticket_status") == "PENDING_STAFF"))
            ):
                logger.info(
                    "Ticket %s is with staff, skipping AI response for message %s",
                    msg["conversation_id"],
                    msg["id"],
                )
                await self._finalize_message(
                    msg["id"],
                    handling_type="escalated" if conversation["ticket_status"] == "PENDING_STAFF" else "claimed_by_operator",
                    organization_id=org_id,
                )
                if conversation["ticket_status"] == "PENDING_STAFF":
                    return ProcessingOutcome(action="handled", handling_type="escalated", richiede_umano=True)
                return ProcessingOutcome(action="handled", handling_type="claimed_by_operator")

        # ── STEP 8: Profilo Business & Configurazione Tenant ───────────────────
        cfg_loader = _get_proc_symbol("load_tenant_config", load_tenant_config)
        tenant_config = await cfg_loader(org_id, self.app_config, self.repo)
        if tenant_config is not None:
            business_profile_raw = (
                getattr(tenant_config, "business_profile", None) or {}
            )
        else:
            business_profile_raw = await self.repo.get_org_business_profile(org_id) or {}
        if isinstance(business_profile_raw, str):
            try:
                business_profile_raw = json.loads(business_profile_raw)
            except Exception:
                business_profile_raw = {}
        if not isinstance(business_profile_raw, dict):
            business_profile_raw = {}

        # Privacy gates AI and replay. Deterministic operator requests,
        # reminders and feedback retain their established handling.
        from src.core.bookings.privacy_boundary import medical_restricted_for_inbound
        from src.core.db.inbound_worker_provenance import private_booking_worker_enabled
        if await medical_restricted_for_inbound(
            self.repo, org_id, business_profile_raw, text=text,
            allow_administrative=private_booking_worker_enabled() and canale == "whatsapp",
        ):
            return await self._escalate(
                org_id, msg, content, tenant_config, HUMAN_WAIT_REPLY, "medical_handoff",
            )

        if (private_booking_worker_enabled() and canale == "whatsapp"
                and re.fullmatch(r"CONFIRM [0-9a-f-]{36}", text)):
            from src.core.bookings.conversation_state import StateConflict
            from src.core.db.repositories.booking_allocation_repo import AllocationDenied, AllocationUnavailable
            from src.core.db.repositories.booking_conversation_repo import (
                BookingConversationRepository, ConversationStateDenied, ConversationStateUnavailable,
            )
            handling = "booking_details_confirmed"
            try:
                result = await BookingConversationRepository(self.repo.pool).apply_worker_source(
                    org_id, msg["conversation_id"], msg["id"],
                )
                if not result["details_confirmed_current"]:
                    handling = "booking_confirmation_rejected"
            except (ConversationStateDenied, ConversationStateUnavailable, StateConflict,
                    AllocationDenied, AllocationUnavailable):
                handling = "booking_confirmation_rejected"
            await self._finalize_message(msg["id"], handling_type=handling, organization_id=org_id)
            return ProcessingOutcome(action="handled", handling_type=handling)

        # Keep the old outbound-dedup marker for compatibility checks, but
        # never deliver it as an authority. Any cache/dedup marker means this
        # can be a retry after a committed AI answer whose delivery failed;
        # verify the immutable A04 record before a deterministic fast path can
        # produce a different response.
        outbound_dedup = await self.repo.get_outbound_dedup(msg["organization_id"], msg["id"])

        from src.core.billing.quota_reservations import QuotaOperation, QuotaReservations
        try:
            source_id = uuid.UUID(str(msg["id"]))
            payload_hash = hashlib.sha256(json.dumps(
                {"organization_id": str(org_id), "message_id": str(source_id),
                 "channel": canale, "text": text},
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")).hexdigest()
            quota_operation = QuotaOperation(
                organization_id=uuid.UUID(str(org_id)), source_id=source_id,
                channel="inbound", payload_hash=payload_hash,
            )
            quota_reservations = QuotaReservations(getattr(self.repo, "pool", None))
        except Exception as exc:
            logger.error(
                "inbound=quota_operation_unavailable organization_id=%s message_id=%s error_type=%s",
                org_id, msg.get("id", "unavailable"), type(exc).__name__,
            )
            return ProcessingOutcome(action="error", handling_type="quota_reservation_unavailable")
        reservation = None
        quota_ticket = None
        replay_marker_present = (
            claim_result.get("ai_reply_cache") is not None or outbound_dedup is not None
        )
        delivery_epoch = None
        is_deterministic_reply = False

        def policy_changed():
            from src.core.guardrails.validator import guardrails_v2_enabled
            return runtime_enabled() != v2 or (v2 and not guardrails_v2_enabled())

        def replay_blocked(record):
            return (policy_changed() or (record.get("inbound_runtime") == "v2") != v2
                    or (v2 and type(record.get("knowledge_epoch")) is not int))

        async def revoked_handoff():
            # A prior delivery may already have succeeded. Never replace its
            # payload under the same idempotency key.
            return await self._escalate(org_id, msg, content, tenant_config, "")

        async def generation_handoff():
            # Only before committing a canonical response. The staff ticket is
            # authoritative even if the courtesy message cannot be delivered.
            from src.core.ai_reliability.runtime import _detect_language

            if policy_changed():
                return await revoked_handoff()
            english = _detect_language(text) == "en" or re.search(
                r"\b(?:can (?:you|i)|could you|i['’]d like|what(?:'s| is)|how (?:many|long)|hello|hi there)\b",
                text, re.I,
            )
            return await self._escalate(
                org_id, msg, content, tenant_config,
                HUMAN_WAIT_REPLY_EN if english else HUMAN_WAIT_REPLY,
            )

        if replay_marker_present:
            try:
                reservation = await quota_reservations.reserve(quota_operation)
            except Exception as exc:
                if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                    return await revoked_handoff()
                logger.warning(
                    "inbound=quota_replay_verification_failed organization_id=%s message_id=%s error_type=%s",
                    org_id, msg["id"], type(exc).__name__,
                )
                return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")

            replay_status = reservation.get("status") if reservation else None
            if replay_status == "replay":
                if replay_blocked(reservation):
                    return await revoked_handoff()
                cached = reservation.get("response")
                if isinstance(cached, str):
                    try:
                        cached = json.loads(cached)
                    except ValueError:
                        cached = None
                if not isinstance(cached, dict) or not isinstance(
                    cached.get("risposta", cached.get("text")), str
                ):
                    return ProcessingOutcome(action="error", handling_type="quota_replay_unavailable")
                claim_result["ai_reply_cache"] = {
                    "text": cached.get("risposta", cached.get("text", "")),
                    "richiede_umano": bool(cached.get("richiede_umano", False)),
                    "motivo": cached.get("motivo", ""),
                }
            elif replay_status == "in_progress":
                return ProcessingOutcome(action="yielded", handling_type="currently_processing")
            elif replay_status == "reserved":
                # A marker without a committed A04 response is legacy or
                # inconsistent state. No provider call has started in this
                # retry, so release only this fresh reservation and fail shut.
                ticket = reservation.get("ticket")
                if ticket is not None:
                    lease.bind(quota_reservations, quota_operation, ticket)
                    try:
                        await quota_reservations.release(quota_operation, ticket)
                    except Exception as exc:
                        logger.warning(
                            "inbound=quota_replay_release_deferred organization_id=%s message_id=%s error_type=%s",
                            org_id, msg["id"], type(exc).__name__,
                        )
                logger.warning(
                    "inbound=unverified_replay_marker organization_id=%s message_id=%s",
                    org_id, msg["id"],
                )
                return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")
            else:
                # Exhausted quota, stale leases, malformed state and unknown
                # results cannot authorize delivery of a cached response.
                return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")

        # ── STEP 9: Fast-Path Statico ──────────────────────────────────────────
        # Genuine new messages retain the non-billable deterministic path.
        # Marked retries bypass it and proceed only with the A04 ledger result.
        if policy_changed():
            return await revoked_handoff()
        if not v2 and not replay_marker_present and self.service:
            fast_reply = await self.service.fast_path_match(text, business_profile_raw)
            if fast_reply:
                nome = business_profile_raw.get("nome") or "Attivita"
                try:
                    res, _ = await self._send_automated_reply(org_id, msg, content, tenant_config, fast_reply, nome)
                    meta_id = provider_message_id(res)
                    await self._finalize_message(
                        msg["id"],
                        handling_type="ai_handled",
                        meta_message_id=meta_id,
                        organization_id=org_id,
                    )
                except Exception as e:
                    logger.error("Fast reply send failed for %s: %s", msg["id"], e)
                    return ProcessingOutcome(action="error", handling_type="delivery_failed", error=str(e))
                return ProcessingOutcome(action="handled", handling_type="ai_handled")

        # ── STEP 11: Cognitive Orchestration ──────────────────────────────────
        risposta_text = ""
        richiede_umano = False
        esito = None
        intent_result = None
        pren = None
        q_emb = None
        variante_prompt = "control"
        canonical_response = None
        # Global kill switch (ARRESTO): block new generations before reserving
        # quota or invoking any provider, escalating cleanly to staff so the
        # customer never gets a silent drop or a false confirmation.
        from src.core.commercial_ai_profile import is_stop_mode
        if reservation is None and not replay_marker_present and is_stop_mode():
            logger.warning(
                "inbound=ai_spend_stopped organization_id=%s message_id=%s",
                org_id, msg["id"],
            )
            return await self._escalate(
                org_id, msg, content, tenant_config,
                HUMAN_WAIT_REPLY, "ai_spend_stopped",
            )

        # Existing cache/dedup markers were already validated before fast path.
        # New AI work reserves here before any provider work.
        if reservation is None:
            try:
                reservation = await quota_reservations.reserve(quota_operation)
            except Exception as exc:
                if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                    return await revoked_handoff()
                logger.error(
                    "inbound=quota_reservation_unavailable organization_id=%s message_id=%s error_type=%s",
                    org_id, msg["id"], type(exc).__name__,
                )
                return ProcessingOutcome(action="error", handling_type="quota_reservation_unavailable")

        reservation_status = reservation.get("status") if reservation else None
        if reservation_status == "quota_exceeded":
            return await self._escalate(
                org_id, msg, content, tenant_config,
                "Stiamo ricevendo molte richieste, ti risponderà un operatore.",
                "quota_exceeded",
            )
        if reservation_status == "replay":
            if replay_blocked(reservation):
                return await revoked_handoff()
            cached = reservation.get("response")
            if isinstance(cached, str):
                try:
                    cached = json.loads(cached)
                except ValueError:
                    cached = None
            if not isinstance(cached, dict):
                return ProcessingOutcome(action="error", handling_type="quota_replay_unavailable")
            claim_result["ai_reply_cache"] = cached
        elif reservation_status == "reserved":
            quota_ticket = reservation.get("ticket")
            if quota_ticket is None:
                return ProcessingOutcome(action="error", handling_type="quota_ticket_unavailable")
            lease.bind(quota_reservations, quota_operation, quota_ticket)
            # Ignore any preexisting unverified cache; a reservation would have
            # rejected it in QuotaReservations._lock before reaching this path.
            claim_result["ai_reply_cache"] = None
        elif reservation_status == "in_progress":
            return ProcessingOutcome(action="yielded", handling_type="currently_processing")
        else:
            # In particular, an expired lease is not evidence that the
            # provider did not run. Leave its reservation pending.
            return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")

        async def release_quota_if_safe():
            nonlocal quota_ticket
            if quota_ticket is None or quota_reservations is None:
                return
            try:
                await quota_reservations.release(quota_operation, quota_ticket)
            except Exception as exc:
                logger.warning(
                    "inbound=quota_release_deferred organization_id=%s message_id=%s error_type=%s",
                    org_id, msg["id"], type(exc).__name__,
                )
            quota_ticket = None
            await lease.stop()

        structured_booking_fields = {"booking_state_proposal", "booking_catalog_revision"}

        def claims_completion(answer):
            return _claims_booking_completion(answer) or (v2 and claims_booking_completion_v2(answer))

        def booking_notice(candidate, *, structured, source_intent=None):
            proposal = candidate.prenotazione
            if not (structured or proposal is not None
                    or source_intent == "booking"
                    or claims_completion(candidate.risposta)
                    or _explicit_booking_intent([text])):
                return None
            if not candidate.richiede_umano and (
                structured or (proposal and proposal.data and proposal.ora and proposal.coperti)
            ):
                return BOOKING_RECEIVED_REPLY
            return BOOKING_FAILURE_REPLY

        def apply_canonical(payload, *, replay=False):
            nonlocal canonical_response, risposta_text, richiede_umano, pren
            from src.models.schemas import RispostaOutput
            payload = json.loads(payload) if isinstance(payload, str) else payload
            parsed = RispostaOutput.model_validate(payload)
            canonical_response = parsed.model_dump(mode="json")
            risposta_text = parsed.risposta
            richiede_umano = parsed.richiede_umano
            pren = parsed.prenotazione
            if replay and claims_completion(parsed.risposta):
                # Keep safe historical replies byte-for-byte for outbound dedup.
                notice = booking_notice(
                    parsed, structured=structured_booking_fields.issubset(payload),
                )
                if notice:
                    risposta_text = notice
                    richiede_umano = richiede_umano or notice == BOOKING_FAILURE_REPLY

        async def commit_quota_if_valid(final_response, *, allow_nonbillable=False, source_intent=None):
            nonlocal quota_ticket, risposta_text, richiede_umano, delivery_epoch
            if quota_ticket is None or quota_reservations is None:
                return
            if policy_changed():
                raise KnowledgeRevoked("Inbound policy changed during generation")
            if final_response is None:
                if allow_nonbillable:
                    if v2:
                        if not richiede_umano:
                            raise KnowledgeRevoked("Unverified commercial response")
                        from src.core.guardrails.validator import FALLBACK_STAFF_TEXT
                        risposta_text = FALLBACK_STAFF_TEXT
                    await release_quota_if_safe()
                    return
                raise RuntimeError("A04 final response proof missing")
            # A pure escalation is not a customer-facing commercial final.
            # A guardrail-approved substantive answer remains billable even
            # when it also asks staff to follow up.
            from src.core.guardrails.validator import FALLBACK_STAFF_TEXT
            from src.models.schemas import RispostaOutput
            payload = json.loads(final_response.serialized)
            structured = isinstance(payload, dict) and structured_booking_fields.issubset(payload)
            if structured:
                # Preserve the sealed, catalog-bound C2.4 proposal across the
                # A04 commit. Revalidate it against the current published
                # tenant catalog before guardrails or canonical wording edits.
                from src.core.bookings.catalog_contracts import validate_catalog_json
                from src.core.bookings.conversation_state import StructuredConversationResponse
                from src.core.db.repositories.booking_catalog_repo import (
                    BookingCatalogRepository, canonical as catalog_canonical,
                )
                from src.core.db.repositories.booking_repo import BookingRepository

                catalog_state = await BookingCatalogRepository(
                    BookingRepository(self.repo.pool)
                ).read(org_id)
                if catalog_state.get("published") is None:
                    raise RuntimeError("Published booking catalog unavailable at A04 commit")
                scoped_catalog = validate_catalog_json(
                    catalog_canonical(catalog_state["published"]),
                    organization_id=uuid.UUID(str(org_id)),
                )
                candidate = StructuredConversationResponse.model_validate_json(
                    final_response.serialized,
                    context={"catalog": scoped_catalog,
                             "organization_id": uuid.UUID(str(org_id))},
                )
            else:
                candidate = RispostaOutput.model_validate(payload)
            notice = booking_notice(candidate, structured=structured, source_intent=source_intent)
            handoff_only = (
                candidate.categoria.strip().casefold() == "escalation"
                or candidate.risposta.strip() in {FALLBACK_STAFF_TEXT, BOOKING_FAILURE_REPLY}
            )
            if ((candidate.richiede_umano and handoff_only)
                    or (notice == BOOKING_FAILURE_REPLY and not structured)):
                await release_quota_if_safe()
                risposta_text = notice or (FALLBACK_STAFF_TEXT if v2 else candidate.risposta)
                richiede_umano = True
                return
            proposal = candidate.prenotazione
            if (proposal and proposal.data and proposal.ora and proposal.coperti
                    and not candidate.richiede_umano):
                authorized = await self._booking_context(org_id, msg, proposal)
                if (authorized is None or self.booking_service is None
                        or not _booking_action_is_fresh(authorized, proposal)):
                    await release_quota_if_safe()
                    risposta_text = BOOKING_FAILURE_REPLY
                    richiede_umano = True
                    return
            if notice and candidate.risposta != notice:
                # Booking persistence happens after A04 commits. Use the
                # server-owned receipt for the canonical reply and delivery.
                candidate = candidate.model_copy(update={"risposta": notice})
                from src.core.billing.quota_reservations import validate_final_response
                final_response = validate_final_response(
                    quota_operation, quota_ticket, candidate, knowledge_epoch=final_response.knowledge_epoch,
                )
            if v2:
                delivery_epoch = getattr(final_response, "knowledge_epoch", None)
                if type(delivery_epoch) is not int:
                    raise KnowledgeRevoked("Missing evidence")
            await lease.checkpoint()
            if policy_changed():
                raise KnowledgeRevoked("Inbound policy changed before commit")
            persisted = await quota_reservations.commit(quota_operation, quota_ticket, final_response)
            quota_ticket = None
            await lease.stop()
            if policy_changed():
                raise KnowledgeRevoked("Inbound policy changed during commit")
            apply_canonical(persisted)
            await apply_structured_state(persisted)

        async def apply_structured_state(persisted):
            if not private_booking_worker_enabled() or "booking_state_proposal" not in persisted:
                return
            from src.core.db.repositories.booking_conversation_repo import (
                BookingConversationRepository, ConversationStateDenied, ConversationStateUnavailable,
            )
            from src.core.bookings.conversation_state import StateConflict
            from src.core.db.repositories.booking_allocation_repo import AllocationDenied, AllocationUnavailable
            try:
                await BookingConversationRepository(self.repo.pool).apply_worker_source(
                    org_id, msg["conversation_id"], msg["id"],
                )
            except (ConversationStateDenied, ConversationStateUnavailable, StateConflict,
                    AllocationDenied, AllocationUnavailable) as exc:
                logger.info("Structured state refused organization_id=%s message_id=%s reason=%s",
                            org_id, msg["id"], type(exc).__name__)

        if outbound_dedup and reservation_status == "reserved":
            # A dedup row without a committed A04 record is a legacy or
            # inconsistent answer. No provider request has started, so release
            # this new reservation and require reconciliation instead of
            # trusting the row or invoking AI again.
            await release_quota_if_safe()
            logger.warning(
                "inbound=unverified_outbound_dedup organization_id=%s message_id=%s",
                org_id, msg["id"],
            )
            return ProcessingOutcome(action="error", handling_type="quota_reconciliation_required")

        if policy_changed():
            await release_quota_if_safe()
            return await revoked_handoff()
        if reservation_status == "replay":
            if v2:
                delivery_epoch = reservation.get("knowledge_epoch")
                if reservation.get("inbound_runtime") != "v2" or type(delivery_epoch) is not int:
                    return await revoked_handoff()
            apply_canonical(reservation["response"], replay=True)
            await apply_structured_state(reservation["response"])
        elif self.use_orchestrator:
            ai_cached = claim_result.get("ai_reply_cache")
            if ai_cached:
                if isinstance(ai_cached, dict):
                    risposta_text = ai_cached.get("text", ai_cached.get("risposta", ""))
                    richiede_umano = bool(ai_cached.get("richiede_umano", False))
                elif isinstance(ai_cached, str):
                    try:
                        parsed = json.loads(ai_cached)
                        if isinstance(parsed, dict):
                            risposta_text = parsed.get("text", parsed.get("risposta", ""))
                            richiede_umano = bool(parsed.get("richiede_umano", False))
                        else:
                            risposta_text = parsed
                    except Exception:
                        risposta_text = ai_cached
            elif await self.repo.check_booking_exists(msg["id"], org_id):
                existing_booking = await self.repo.get_booking_for_message(org_id, msg["id"])
                risposta_text = "Richiesta di prenotazione già registrata. Lo staff può verificarne lo stato."
                richiede_umano = replay_requires_intervention(existing_booking)
                await release_quota_if_safe()
            else:
                heartbeat_task = asyncio.ensure_future(
                    self._heartbeat_loop(msg["id"], org_id)
                )
                out = None
                try:
                    req = OrchestrationInput(
                        organization_id=org_id,
                        message_id=msg["id"],
                        conversation_id=str(msg.get("conversation_id", "")),
                        text=text,
                        channel=canale,
                        sender_phone=_extract_from(content),
                        sender_name=content.get("from") or content.get("from_") or "",
                        business_profile=business_profile_raw,
                        is_simulation=False,
                        record_billing_usage=True,
                        quota_operation=quota_operation,
                        quota_ticket=quota_ticket,
                    )
                    out = await self.orchestrator.orchestrate(req)
                    risposta_text = out.response_text
                    richiede_umano = out.richiede_umano
                    if v2 and out.source == "fast_path":
                        await release_quota_if_safe()
                        return await revoked_handoff()
                    if v2 and out.source in {"deterministic_clarify", "deterministic_availability"}:
                        if type(out._knowledge_epoch) is not int:
                            await release_quota_if_safe()
                            return await revoked_handoff()
                        delivery_epoch = out._knowledge_epoch
                        is_deterministic_reply = True
                        await release_quota_if_safe()
                    elif out.source in {"fast_path", "manual_gate"}:
                        await release_quota_if_safe()
                    else:
                        await commit_quota_if_valid(
                            out._quota_final, allow_nonbillable=out._quota_exempt is True,
                            source_intent=out.intent,
                        )
                except Exception as exc:
                    await release_quota_if_safe()
                    if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                        return await revoked_handoff()
                    from src.core.provider_budget import SpendDenied
                    if isinstance(exc, SpendDenied) or is_stop_mode():
                        logger.warning(
                            "inbound=ai_budget_blocked organization_id=%s message_id=%s error_type=%s",
                            org_id, msg["id"], type(exc).__name__,
                        )
                        return await self._escalate(
                            org_id, msg, content, tenant_config,
                            HUMAN_WAIT_REPLY, "ai_budget_blocked",
                        )
                    logger.error(
                        "inbound=generation_or_commit_failed organization_id=%s message_id=%s error_type=%s",
                        org_id, msg["id"], type(exc).__name__,
                    )
                    if v2 and out is None:
                        return await generation_handoff()
                    return ProcessingOutcome(action="error", handling_type="ai_generation_failed")
                finally:
                    heartbeat_task.cancel()
        else:
            # Esecuzione isolata nel modulo quarantenato LegacyInboundPipeline
            try:
                legacy_res = await self.legacy_pipeline.execute(
                    org_id=org_id,
                    msg=msg,
                    text=text,
                    content=content,
                    canale=canale,
                    business_profile_raw=business_profile_raw,
                    state=state,
                    claim_result=claim_result,
                    heartbeat_coro=self._heartbeat_loop,
                    quota_operation=quota_operation,
                    quota_ticket=quota_ticket,
                )
            except Exception as exc:
                await release_quota_if_safe()
                if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                    return await revoked_handoff()
                from src.core.provider_budget import SpendDenied
                if isinstance(exc, SpendDenied) or is_stop_mode():
                    logger.warning(
                        "inbound=legacy_ai_budget_blocked organization_id=%s message_id=%s error_type=%s",
                        org_id, msg["id"], type(exc).__name__,
                    )
                    return await self._escalate(
                        org_id, msg, content, tenant_config,
                        HUMAN_WAIT_REPLY, "ai_budget_blocked",
                    )
                logger.error(
                    "inbound=legacy_generation_failed organization_id=%s message_id=%s error_type=%s",
                    org_id, msg["id"], type(exc).__name__,
                )
                if v2:
                    return await generation_handoff()
                return ProcessingOutcome(action="error", handling_type="ai_generation_failed")
            if v2 and legacy_res.handled:
                richiede_umano = legacy_res.richiede_umano
                risposta_text = legacy_res.response_text
            if legacy_res.handled:
                if (v2 and getattr(legacy_res, "motivo", None) == "clarification_required"
                        and not legacy_res.richiede_umano):
                    if type(getattr(legacy_res, "knowledge_epoch", None)) is not int:
                        await release_quota_if_safe()
                        return await revoked_handoff()
                    delivery_epoch = legacy_res.knowledge_epoch
                    await release_quota_if_safe()
                else:
                    try:
                        await commit_quota_if_valid(
                            legacy_res.quota_final,
                            allow_nonbillable=legacy_res.quota_exempt,
                            source_intent=getattr(legacy_res.intent_result, "intent", None),
                        )
                    except Exception as exc:
                        await release_quota_if_safe()
                        if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                            return await revoked_handoff()
                        logger.error(
                            "inbound=quota_commit_failed organization_id=%s message_id=%s error_type=%s",
                            org_id, msg["id"], type(exc).__name__,
                        )
                        return ProcessingOutcome(action="error", handling_type="quota_commit_failed")
                if policy_changed():
                    return await revoked_handoff()
                if canonical_response is not None:
                    proposal = canonical_response.get("prenotazione")
                    if isinstance(proposal, dict):
                        booking_result = await self._apply_committed_booking(
                            org_id, msg, content, canonical_response,
                        )
                        richiede_umano = richiede_umano or booking_result.requires_staff
                nome = business_profile_raw.get("nome") or "Attivita"
                if richiede_umano:
                    return await self._escalate(
                        org_id, msg, content, tenant_config, risposta_text, ai_name=nome, knowledge_epoch=delivery_epoch,
                    )
                response = risposta_text if canonical_response is not None else legacy_res.response_text
                try:
                    res, _ = await self._send_automated_reply(org_id, msg, content, tenant_config, response, nome, knowledge_epoch=delivery_epoch)
                    meta_id = provider_message_id(res)
                    await self._finalize_message(
                        msg["id"],
                        handling_type="ai_handled",
                        meta_message_id=meta_id,
                        organization_id=org_id,
                    )
                except Exception as e:
                    if v2 and isinstance(e, KnowledgeRevoked):
                        return await revoked_handoff()
                    from src.whatsapp.service import DeliveryUnconfirmed
                    if not isinstance(e, DeliveryUnconfirmed):
                        try:
                            await self.repo.record_processing_failure(msg["id"], org_id, "meta_send_failed")
                        except Exception:
                            pass
                    logger.error(
                        "Legacy reply send failed organization_id=%s message_id=%s trace_id=%s error_type=%s",
                        org_id, msg["id"], msg.get("trace_id", "unavailable"), type(e).__name__,
                    )
                    return ProcessingOutcome(action="error", handling_type="delivery_failed", error=str(e))
                return ProcessingOutcome(action="handled", handling_type="ai_handled")

            risposta_text = legacy_res.response_text
            richiede_umano = legacy_res.richiede_umano
            esito = legacy_res.esito
            intent_result = legacy_res.intent_result
            pren = legacy_res.pren
            q_emb = legacy_res.q_emb
            variante_prompt = legacy_res.variante_prompt
            try:
                await commit_quota_if_valid(
                    legacy_res.quota_final,
                    allow_nonbillable=legacy_res.quota_exempt,
                    source_intent=getattr(intent_result, "intent", None),
                )
            except Exception as exc:
                await release_quota_if_safe()
                if (v2 or policy_changed()) and isinstance(exc, KnowledgeRevoked):
                    return await revoked_handoff()
                logger.error(
                    "inbound=quota_commit_failed organization_id=%s message_id=%s error_type=%s",
                    org_id, msg["id"], type(exc).__name__,
                )
                return ProcessingOutcome(action="error", handling_type="quota_commit_failed")

            if self.shadow_orchestrator and self.orchestrator and quota_operation is None:
                try:
                    shadow_req = OrchestrationInput(
                        organization_id=org_id,
                        message_id=msg["id"],
                        conversation_id=str(msg.get("conversation_id", "")),
                        text=text,
                        channel=canale,
                        sender_phone=_extract_from(content),
                        sender_name=content.get("from") or content.get("from_") or "",
                        business_profile=business_profile_raw,
                        is_simulation=True,
                        record_billing_usage=True,
                    )
                    shadow_out = await self.orchestrator.orchestrate(shadow_req)
                    logger.info(
                        "[SHADOW_ORCHESTRATOR] msg_id=%s legacy_len=%d orch_len=%d orch_source=%s channel=%s",
                        msg["id"],
                        len(risposta_text),
                        len(shadow_out.response_text),
                        shadow_out.source,
                        canale,
                    )
                except Exception as shadow_err:
                    logger.warning("[SHADOW_ORCHESTRATOR] Comparison error: %s", shadow_err)

        # Only durable, guardrail-approved data may authorize this deterministic
        # application action. Replay resumes it without another provider call.
        if policy_changed():
            return await revoked_handoff()
        if canonical_response is not None:
            booking_result = await self._apply_committed_booking(org_id, msg, content, canonical_response)
            richiede_umano = richiede_umano or booking_result.requires_staff

        # ── STEP 12: Consegna Outbound & Finalizzazione ─────────────────────────
        nome_attivita = (business_profile_raw or {}).get("nome") or "Attivita"

        if richiede_umano:
            return await self._escalate(org_id, msg, content, tenant_config, risposta_text, ai_name=nome_attivita, knowledge_epoch=delivery_epoch)

        try:
            res, decorated = await self._send_automated_reply(
                org_id, msg, content, tenant_config, risposta_text, nome_attivita,
                dedup=not is_deterministic_reply, knowledge_epoch=delivery_epoch,
            )
            meta_message_id = provider_message_id(res)
            await self._finalize_message(
                msg["id"],
                handling_type="ai_handled",
                meta_message_id=meta_message_id,
                organization_id=org_id,
            )
        except Exception as e:
            if v2 and isinstance(e, KnowledgeRevoked):
                return await revoked_handoff()
            from src.whatsapp.service import DeliveryUnconfirmed
            if not isinstance(e, DeliveryUnconfirmed):
                try:
                    await self.repo.record_processing_failure(msg["id"], org_id, "meta_send_failed")
                except Exception:
                    pass
            logger.error("Meta send failed for %s: %s", msg["id"], type(e).__name__)
            return ProcessingOutcome(
                action="error",
                error=str(e),
                response_text=risposta_text,
            )

        # Se in modalità legacy e sussistono le condizioni, salva in FAQ Cache
        if (
            not v2 and not self.use_orchestrator
            and esito
            and intent_result
            and intent_result.intent == "faq"
            and getattr(esito, "azione", "") != "block"
            and not richiede_umano
            and not (pren and pren.data and pren.ora and pren.coperti)
        ):
            from src.core.guardrails import faq_cache

            if faq_cache.cache_enabled():
                try:
                    await faq_cache.salva_in_cache(
                        str(org_id),
                        text,
                        risposta_text,
                        self.repo,
                        q_emb=q_emb,
                        prompt_variant=variante_prompt,
                        expected_epoch=getattr(legacy_res, "knowledge_epoch", None),
                    )
                except Exception as e:
                    logger.warning("FAQ cache store failed for org %s msg %s: %s", org_id, msg["id"], e)

        return ProcessingOutcome(
            action="handled",
            handling_type="ai_handled",
            meta_message_id=meta_message_id,
            response_text=decorated,
        )

    async def _handle_feedback_emoji(self, org_id, msg, value: str):
        try:
            ultimo_ai = await self.repo.get_last_ai_outbound_message(
                org_id, str(msg["conversation_id"])
            )
            if ultimo_ai:
                await self.repo.registra_feedback(
                    organization_id=org_id,
                    message_id=ultimo_ai["id"],
                    conversation_id=str(msg["conversation_id"]),
                    source="customer_emoji",
                    value=value,
                )
                logger.info(
                    "feedback cliente %s su risposta AI %s (org %s)",
                    value,
                    ultimo_ai["id"],
                    org_id,
                )
        except Exception as e:
            logger.error("Registrazione feedback emoji fallita msg %s: %s", msg["id"], e)
        await self._finalize_message(
            msg["id"], handling_type="feedback", organization_id=org_id
        )
