"""Single Calendar writer: fences, explicit uncertainty and verified finalization."""
import asyncio
from contextlib import suppress
import json
import os
from uuid import UUID

from googleapiclient.errors import HttpError

from src.core.calendar.availability import AvailabilityStatus, aware_utc
from src.core.calendar.connection import CalendarUnavailable, authority_from, calendar_worker_fence
from src.core.calendar.service import event_id_for, google_authorization_unavailable


def _deletion_verified(event, claim):
    # Google may omit ownership properties from a cancelled event. Match the
    # exact ID requested on the claim's calendar before accepting the tombstone.
    return event is None or (
        event.get("status") == "cancelled"
        and event.get("id") == event_id_for(claim["organization_id"], claim["internal_booking_id"])
    )


class CalendarLifecycle:
    def __init__(self, service):
        self.service, self.queue = service, service.queue

    async def heartbeat(self, claim):
        while True:
            await asyncio.sleep(10)
            if not await self.queue.renew(claim):
                return

    async def process(self, limit, **scope):
        claims = await self.queue.claim(limit, **scope)
        for claim in claims:
            heartbeat = asyncio.create_task(self.heartbeat(claim))
            try:
                # One network cycle per tenant, including optional and authoritative writers.
                async with self.service.repo.pool.acquire() as conn:
                    key = f"calendar-worker:{claim['organization_id']}"
                    locked = await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1,605))", key)
                    if not locked:
                        await self.queue.fail(claim, "worker_busy", uncertain=claim["recovery"])
                        continue
                    try:
                        # Enrollment takes this exact organization fence
                        # exclusively. Keep it through the entire provider cycle.
                        org = str(claim["organization_id"])
                        if not await conn.fetchval("SELECT pg_try_advisory_lock_shared(hashtextextended($1::text,606))", org):
                            continue
                        try:
                            with calendar_worker_fence(org):
                                await self.run(claim)
                        finally:
                            if not conn.is_closed():
                                await asyncio.shield(conn.execute("SELECT pg_advisory_unlock_shared(hashtextextended($1::text,606))", org))
                    finally:
                        if not conn.is_closed():
                            await asyncio.shield(conn.execute("SELECT pg_advisory_unlock(hashtextextended($1,605))", key))
            except asyncio.CancelledError:
                # A potentially dispatched request is left durable for GET-only recovery.
                raise
            except HttpError as exc:
                unauthorized = google_authorization_unavailable(exc)
                if unauthorized:
                    await self.service.connection.mark_error(claim["organization_id"], claim["calendar_connection_epoch"],
                                                             "authorization_unavailable", reconnect=True)
                await self.queue.fail(claim, "authorization_unavailable" if unauthorized else "provider_unavailable",
                    uncertain=claim.get("dispatched", claim["recovery"]), blocked=unauthorized)
            except Exception:
                await self.queue.fail(claim, "provider_unavailable", uncertain=claim.get("dispatched", claim["recovery"]))
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
        return len(claims)

    async def run(self, claim):
        s = self.service
        if not await self.queue.current(claim, require_revision=not claim["recovery"]):
            await self.queue.fail(claim, "context_changed", uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        retention = claim.get("calendar_retention_id") is not None
        if retention and (os.getenv("GDPR_PROVIDER_ERASURE_EXECUTION_ENABLED") != "true"
                or not await self.queue.retention_claim(claim)):
            await self.queue.fail(claim, "retention_authorization_unavailable",
                                  uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        async with s.repo.pool.acquire() as conn:
            from src.core.bookings.provenance_quarantine import booking_is_quarantined
            if await booking_is_quarantined(conn, claim["organization_id"], claim["internal_booking_id"]):
                return
            booking = await conn.fetchrow("""SELECT b.*,
                    f.organization_id IS NOT NULL AS c24_sector_fenced
                FROM bookings b
                LEFT JOIN booking_sector_admission_fences f
                  ON f.organization_id=$1 AND f.organization_id=b.organization_id
                WHERE b.organization_id=$1 AND b.id=$2""",
                claim["organization_id"], claim["internal_booking_id"])
        if booking:
            booking = dict(booking)
            # Calendar is an external processor. Optional free text remains
            # internal until provider-account retention and deletion controls
            # are verified, regardless of internal note classification.
            booking["note"] = ""
        if booking and booking.get("c24_sector_fenced") and (
            booking.get("calendar_confirm_pending") or claim["calendar_claimed_action"] == "authoritative"
        ):
            # Sector admission has no Calendar-authoritative lifecycle yet.
            # Keep a possibly dispatched request uncertain for later recovery.
            await self.queue.fail(claim, "sector_authority_unsupported",
                                  uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        connection = await s.connection.row(claim["organization_id"])
        try:
            provider = await s._build_service(claim["organization_id"], claim["calendar_connection_epoch"])
        except CalendarUnavailable as exc:
            await self.queue.fail(claim, exc.code, uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        event = await s.read_event(provider, claim)
        action = claim["calendar_claimed_action"]
        if action == "delete" and _deletion_verified(event, claim):
            await self.finish_delete(claim, event)
            return
        if event is not None and not s.owned(event, claim):
            await self.queue.fail(claim, "event_ownership_conflict", uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        if retention and (
            event.get("status") != "confirmed"
            or event.get("extendedProperties", {}).get("private", {}).get("connection_epoch")
                != str(claim["calendar_connection_epoch"])
            or event.get("extendedProperties", {}).get("private", {}).get("revision")
                != str(claim["calendar_claimed_revision"])
        ):
            await self.queue.fail(claim, "retention_target_unverified",
                                  uncertain=claim["recovery"], blocked=not claim["recovery"])
            return
        body = await s.event_body(dict(booking), claim) if booking and action != "delete" else None
        digest = body["extendedProperties"]["private"]["payload_hash"] if body else None
        if claim["recovery"]:
            if action == "delete":
                if event.get("status") != "confirmed":
                    await self.queue.fail(claim, "event_status_unverified", uncertain=True)
                    return
                if not event.get("etag"):
                    await self.queue.fail(claim, "event_etag_missing", uncertain=True, blocked=True)
                    return
                request = provider.events().delete(
                    calendarId=claim["calendar_id"], eventId=event["id"]
                )
                request.headers["If-Match"] = event["etag"]
                if not await self.queue.dispatch(claim, "delete"):
                    await self.queue.fail(claim, "recovery_delete_not_claimed", uncertain=True)
                    return
                claim["dispatched"] = True
                try:
                    await s.execute(request)
                except HttpError as exc:
                    if exc.resp.status not in (404, 409, 412):
                        raise
                observed = await s.read_event(provider, claim)
                if not _deletion_verified(observed, claim):
                    await self.queue.fail(claim, "delete_unverified", uncertain=True)
                    return
                await self.finish_delete(claim, observed)
                return
            if not event or not body or not digest:
                # 404 does not prove that the old request will never arrive.
                await self.queue.fail(claim, "outcome_unverified", uncertain=True)
                return
            if event.get("status") == "cancelled":
                await self.queue.fail(claim, "event_cancelled", blocked=True)
                return
            if event.get("status") != "confirmed":
                await self.queue.fail(claim, "event_status_unverified", uncertain=True)
                return
            if not s.matches(event, claim, digest):
                revision = booking.get("calendar_revision")
                if revision is not None and revision != claim["calendar_claimed_revision"]:
                    await self.queue.fail(claim, "superseded_recovery", uncertain=True)
                    return
                if not event.get("etag"):
                    await self.queue.fail(claim, "event_etag_missing", uncertain=True, blocked=True)
                    return
                if not await self.queue.dispatch(claim, digest):
                    await self.queue.fail(claim, "recovery_update_not_claimed", uncertain=True)
                    return
                claim["calendar_payload_hash"] = digest
                claim["dispatched"] = True
                request = provider.events().update(
                    calendarId=claim["calendar_id"], eventId=event["id"], body=body
                )
                request.headers["If-Match"] = event["etag"]
                try:
                    await s.execute(request)
                except HttpError as exc:
                    if exc.resp.status not in (409, 412):
                        raise
                event = await s.read_event(provider, claim)
            if not event or not s.matches(event, claim, digest):
                await self.queue.fail(claim, "recovery_update_unverified", uncertain=True)
                return
            claim["calendar_payload_hash"] = digest
            if action == "authoritative" and not await self.verify_slot(provider, claim, connection, event, body):
                return
            await self.queue.verified(claim, event["id"], event["etag"], self.finalize)
            return
        if action == "delete":
            if not event.get("etag"):
                await self.queue.fail(claim, "event_etag_missing", blocked=True)
                return
            request = provider.events().delete(calendarId=claim["calendar_id"], eventId=event["id"])
            request.headers["If-Match"] = event["etag"]
            if not await self.queue.dispatch(claim, "delete"):
                return
            claim["dispatched"] = True
            await s.execute(request)
            observed = await s.read_event(provider, claim)
            if not _deletion_verified(observed, claim):
                await self.queue.fail(claim, "delete_unverified", uncertain=True)
                return
            await self.finish_delete(claim, observed)
            return
        if not body or not digest:
            await self.queue.fail(claim, "booking_unavailable", blocked=True)
            return
        claim["calendar_payload_hash"] = digest
        if action == "authoritative" and not await self.verify_slot(provider, claim, connection, event, body):
            return
        if event and event.get("status") == "cancelled":
            # Stable IDs are tombstoned. Never resurrect a cancellation on retry.
            await self.queue.fail(claim, "event_cancelled", blocked=True)
            return
        if not event or not s.matches(event, claim, digest):
            if event and not event.get("etag"):
                await self.queue.fail(claim, "event_etag_missing", blocked=True)
                return
            if event:
                request = provider.events().update(calendarId=claim["calendar_id"], eventId=event["id"], body=body)
                request.headers["If-Match"] = event["etag"]
            else:
                request = provider.events().insert(calendarId=claim["calendar_id"], body=body)
            if not await self.queue.dispatch(claim, digest):
                return
            claim["dispatched"] = True
            try:
                await s.execute(request)
            except HttpError as exc:
                if exc.resp.status not in (409, 412):
                    raise
                # Even a conflict is reconciled by reading the exact desired version.
            event = await s.read_event(provider, claim)
        if not event or not s.matches(event, claim, digest):
            await self.queue.fail(claim, "mutation_unverified", uncertain=claim.get("dispatched", False), blocked=True)
            return
        if action == "authoritative" and not await self.verify_slot(provider, claim, connection, event, body, allow_superseded=True):
            return
        await self.queue.verified(claim, event["id"], event["etag"], self.finalize)

    async def finish_delete(self, claim, observed):
        if not claim.get("calendar_retention_id"):
            await self.queue.verified(claim, None, None)
            return
        # Business cancellation can use a tombstone. Retention needs an exact
        # absence verified on the still-accessible calendar (see read_event).
        if observed is not None:
            await self.queue.fail(claim, "retention_absence_unverified",
                                  uncertain=claim.get("dispatched", claim["recovery"]), blocked=True)
            return
        await self.queue.verified(claim, None, None, retention_absence=True)

    async def verify_slot(self, provider, claim, connection, event, body=None, *, allow_superseded=False):
        candidate = body or event
        start, end = aware_utc(candidate["start"]["dateTime"]), aware_utc(candidate["end"]["dateTime"])
        # A GET recovery can encounter our own event: exclude only that exact owned event.
        result = await self.service.availability_excluding_event(
            claim["organization_id"], start, end, connection=connection, service=provider,
            event_id=event["id"] if event else None,
        )
        if result.status != AvailabilityStatus.FREE or result.checked_at is None:
            await self.queue.fail(claim, "slot_busy" if result.status == AvailabilityStatus.BUSY else "availability_unknown",
                                  uncertain=claim["recovery"], blocked=not claim["recovery"])
            return False
        if not await self.queue.availability_checked(claim, result.checked_at):
            return False
        return await self.queue.current(claim, require_revision=not (claim["recovery"] or allow_superseded))

    async def finalize(self, conn, booking, sync):
        """No network: atomically revalidate intent, local capacity, policy and proof."""
        if (not booking["calendar_confirm_pending"] or booking["stato"] != "in_attesa"
                or booking["calendar_revision"] != sync["calendar_applied_revision"]):
            return
        org = booking["organization_id"]
        config = await conn.fetchrow("SELECT config,capienze_orarie FROM booking_settings WHERE organization_id=$1", org)
        if authority_from(dict(config) if config else None) != "google_authoritative":
            return
        capacities = config["capienze_orarie"] or {}
        if isinstance(capacities, str):
            capacities = json.loads(capacities)
        capacity = capacities.get(f"{booking['ora'].hour:02d}:00", 40)
        used = await conn.fetchval("""SELECT COALESCE(SUM(coperti),0) FROM bookings WHERE organization_id=$1
            AND data=$2 AND EXTRACT(HOUR FROM ora)=$3 AND id<>$4
            AND stato IN ('in_attesa','confermata','da_verificare','completata')""", org, booking["data"], booking["ora"].hour, booking["id"])
        valid = type(capacity) is int and int(used) + booking["coperti"] <= capacity
        organization = await conn.fetchrow("SELECT timezone,business_profile FROM organizations WHERE id=$1 FOR SHARE", org)
        expected = self.service.event_body_for(booking, sync, organization["timezone"])
        valid = valid and expected["extendedProperties"]["private"]["payload_hash"] == sync["calendar_payload_hash"]
        if sync["calendar_inbound_message_id"]:
            latest = await conn.fetchval("""SELECT id FROM messages WHERE organization_id=$1 AND conversation_id=$2
                AND direction='inbound' ORDER BY created_at DESC,id DESC LIMIT 1""", org, UUID(str(booking["id_conversazione"])))
            from src.core.bookings.auto_policy import parse_and_validate_auto_booking
            root = json.loads(config["config"]) if isinstance(config["config"], str) else config["config"]
            profile = organization["business_profile"] or {}
            if isinstance(profile, str):
                profile = json.loads(profile)
            decision = parse_and_validate_auto_booking({"config": root, "capienze_orarie": capacities}, organization["timezone"],
                {"service": "ristorante/tavolo", "date": booking["data"].isoformat(), "time": booking["ora"].strftime("%H:%M"),
                 "party_size": booking["coperti"], "duration_minutes": 60})
            valid = valid and latest == sync["calendar_inbound_message_id"] and decision.accepted and profile.get("verticale") == "ristorante"
        if not valid:
            # Remove an event obtained for a superseded intent. Never confirm it.
            await conn.execute("""UPDATE bookings SET stato='da_verificare',calendar_confirm_pending=FALSE,
                richiede_intervento=TRUE,updated_at=NOW() WHERE organization_id=$1 AND id=$2""", org, booking["id"])
            await conn.execute("""UPDATE external_booking_sync SET calendar_action='delete',sync_status='pending',
                sync_error='confirmation_revalidation_failed' WHERE organization_id=$1 AND id=$2""", org, sync["id"])
            return
        updated = dict(await conn.fetchrow("""UPDATE bookings SET stato='confermata',calendar_confirm_pending=FALSE,
            richiede_intervento=FALSE,updated_at=NOW() WHERE organization_id=$1 AND id=$2 RETURNING *""", org, booking["id"]))
        if sync["calendar_inbound_message_id"] or sync["calendar_notification_channel"]:
            from src.core.db.repositories.booking_repo import BookingRepository
            await BookingRepository(self.service.repo.pool).enqueue_calendar_confirmation(
                conn, updated, sync["calendar_inbound_message_id"], sync["calendar_notification_channel"])
