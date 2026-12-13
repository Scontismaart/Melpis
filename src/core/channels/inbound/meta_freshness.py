"""Age limits on signed Meta fragments, independent of delivery headers/batching."""
import logging
import os
import re
import time

from src.core.gdpr.guard import ErasureBlocked

logger = logging.getLogger(__name__)
MAX_AGE = 24 * 60 * 60
MAX_FUTURE_SKEW = 300


def resume_after() -> int | None:
    """Exclusive epoch-second boundary set by operators on isolated restores."""
    value = os.getenv("MELPIS_META_RESUME_AFTER")
    if value is None:
        return None
    if not re.fullmatch(r"[1-9][0-9]{9}", value):
        raise RuntimeError("Invalid Meta restore boundary")
    return int(value)


def eligible(timestamp, *, instagram=False) -> bool:
    # Only the fragment's own time is covered by the signed body and survives
    # regrouping. Neither receipt time nor a batch-level timestamp can replace it.
    if instagram:
        if type(timestamp) is not int or not 10**12 <= timestamp < 10**13:
            return False
        seconds = timestamp // 1000
    else:
        if not isinstance(timestamp, str) or not re.fullmatch(r"[0-9]{10}", timestamp):
            return False
        seconds = int(timestamp)
    now = time.time()
    cutoff = resume_after()
    return (cutoff is None or seconds > cutoff + MAX_FUTURE_SKEW) and now - MAX_AGE < seconds <= now + MAX_FUTURE_SKEW


def review_required(org_id, channel, trace_id, timestamp=None):
    # The operator reviews the original in Meta. No event ID, sender, text,
    # button label or payload in diagnostics.
    raw = str(timestamp)
    event_time = raw if re.fullmatch(r"[0-9]{10}([0-9]{3})?", raw) else "unknown"
    logger.warning("meta_manual_review_required organization_id=%s channel=%s trace_id=%s event_time=%s",
                   org_id, channel, trace_id, event_time)


async def defer_message(repo, org_id, channel, sender, text, trace_id, timestamp=None):
    """No ordinary message, conversation, AI job or booking evidence for stale input."""
    from src.whatsapp.service import OPT_OUT_KEYWORDS, _normalize_text
    from src.core.db.repositories.contact_repo import ContactRepository
    from src.core.workers.webhook_inbox_worker import TransactionPool

    review_required(org_id, channel, trace_id, timestamp)
    normalized = _normalize_text(text or "")
    if not any(re.search(r"(?<!\w)" + re.escape(word) + r"(?!\w)", normalized)
               for words in OPT_OUT_KEYWORDS.values() for word in words):
        return
    # The intake barrier precedes contact creation. The contact upsert holds
    # the row lock until consent, opt-out and audit commit together. Repeated
    # STOPs on an already suppressed contact do not append duplicate evidence.
    async with repo.pool.acquire() as conn, conn.transaction():
        contacts = ContactRepository(TransactionPool(conn))
        try:
            contact = await contacts.get_or_create_contact(org_id, sender)
        except ErasureBlocked:
            return
        if not contact["marketing_opt_out"] or contact["consent_status"] != "withdrawn":
            await contacts.record_consent_event(
                contact["id"], "opt_out", "keyword_match", organization_id=org_id,
            )


async def whatsapp_fragments(repo, org_id, value, trace_id):
    """Keep good siblings in a mixed batch. Drop stale contact profiles too."""
    messages = []
    statuses = []
    for msg in value.messages or ():
        button = msg.interactive.button_reply if msg.interactive else None
        if button and any((label or "").strip().casefold() in
                          {"stop", "opt_out", "opt-out", "opt out", "unsubscribe", "disiscrivi"}
                          for label in (button.id, button.title)):
            # Even a timely consent command must not become an AI job.
            await defer_message(repo, org_id, "whatsapp", msg.from_, "stop", trace_id, msg.timestamp)
            continue
        if eligible(msg.timestamp):
            messages.append(msg)
        else:
            parts = [msg.text.body] if msg.text else []
            if button:
                parts.extend([button.id, button.title or ""])
            await defer_message(repo, org_id, "whatsapp", msg.from_,
                                " ".join(parts), trace_id, msg.timestamp)
    for status in value.statuses or ():
        if eligible(status.timestamp):
            statuses.append(status)
        else:
            review_required(org_id, "whatsapp_status", trace_id, status.timestamp)
    senders = {message.from_ for message in messages}
    value.contacts = [c for c in value.contacts or () if c.wa_id in senders] or None
    value.messages = messages or None
    value.statuses = statuses or None
    return bool(messages or statuses)


def restrictive_template(value, org_id, trace_id):
    # No trustworthy per-template event clock. A callback can disable a
    # template, never authorize use. Approval requires provider reconciliation.
    if value.message_template_status in {"REJECTED", "DISABLED", "PAUSED"}:
        return True
    review_required(org_id, "whatsapp_template", trace_id)
    return False
