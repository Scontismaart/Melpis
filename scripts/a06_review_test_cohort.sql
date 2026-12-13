-- SQL115 owner, Staging only, READ ONLY. Counts are booking counts except
-- where marked. Never use this inventory alone as a deletion authority.
WITH cohort AS (
    SELECT q.organization_id, q.booking_id, r.booking_id IS NOT NULL AS released
    FROM public.booking_provenance_quarantine q
    LEFT JOIN public.booking_provenance_quarantine_releases r USING (organization_id, booking_id)
    WHERE q.reason_code='historical_provenance_unverified'
), review AS (
    SELECT c.*, b.id IS NOT NULL AS present, b.contact_id IS NOT NULL AS linked_contact,
        b.source_message_id IS NOT NULL OR nullif(b.id_conversazione,'') IS NOT NULL AS conversation,
        b.google_event_id IS NOT NULL OR b.calendar_confirm_pending
            OR EXISTS (SELECT FROM public.external_booking_sync x
                       WHERE x.internal_booking_id=c.booking_id) AS provider_link,
        b.richiede_deposito OR b.payment_status IS DISTINCT FROM 'none'
            OR b.payment_link IS DISTINCT FROM '' OR b.payment_link_created_at IS NOT NULL
            OR b.deposit_amount_minor IS NOT NULL OR b.deposit_currency IS NOT NULL
            OR b.deposit_session_id IS NOT NULL AS payment,
        b.reminder_status IS DISTINCT FROM 'none' OR b.reminder_sent_at IS NOT NULL
            OR b.reminder_responded_at IS NOT NULL OR b.richiede_intervento AS follow_up,
        EXISTS (SELECT FROM public.booking_confirmation_outbox o WHERE o.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM public.messages m WHERE m.organization_id=c.organization_id
                       AND strpos(m.idempotency_key,c.booking_id::text)>0)
            OR EXISTS (SELECT FROM c24_private.worker_capabilities w WHERE w.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM c24_private.worker_context w WHERE w.booking_id=c.booking_id)
            AS delivery,
        EXISTS (SELECT FROM public.booking_allocation_sets a WHERE a.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM public.booking_allocation_requests a WHERE a.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM public.booking_stays s WHERE s.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM public.ordinary_booking_completion_evidence e WHERE e.booking_id=c.booking_id)
            OR EXISTS (SELECT FROM public.booking_stay_purge_fences f WHERE f.booking_id=c.booking_id)
            AS operational,
        EXISTS (SELECT FROM public.usage_events u WHERE u.organization_id=c.organization_id
                AND strpos(u.metadata::text,c.booking_id::text)>0)
            OR EXISTS (SELECT FROM public.billing_checkout_intents i WHERE i.organization_id=c.organization_id
                       AND (strpos(i.payload::text,c.booking_id::text)>0 OR strpos(i.request_key,c.booking_id::text)>0))
            AS economic_link,
        EXISTS (SELECT FROM public.audit_log a WHERE a.organization_id=c.organization_id
                AND (a.target_id=c.booking_id OR strpos(a.details::text,c.booking_id::text)>0))
            OR EXISTS (SELECT FROM public.event_log e WHERE e.organization_id=c.organization_id
                       AND (e.source_id=c.booking_id OR strpos(e.dettagli::text,c.booking_id::text)>0))
            OR EXISTS (SELECT FROM public.governance_outbox o WHERE o.organization_id=c.organization_id
                       AND strpos(o.payload::text,c.booking_id::text)>0) AS indirect_ref
    FROM cohort c LEFT JOIN public.bookings b ON (b.organization_id,b.id)=(c.organization_id,c.booking_id)
)
SELECT count(*) AS enrolled, count(DISTINCT organization_id) AS organizations,
    encode(sha256(convert_to(string_agg(organization_id::text||'/'||booking_id::text, ','
        ORDER BY organization_id,booking_id),'UTF8')),'hex') AS pair_digest,
    count(*) FILTER (WHERE released) AS released, count(*) FILTER (WHERE present) AS present,
    count(*) FILTER (WHERE linked_contact) AS linked_contact,
    count(*) FILTER (WHERE conversation) AS conversation, count(*) FILTER (WHERE provider_link) AS provider_link,
    count(*) FILTER (WHERE payment) AS payment, count(*) FILTER (WHERE follow_up) AS follow_up,
    count(*) FILTER (WHERE delivery) AS delivery, count(*) FILTER (WHERE operational) AS operational,
    count(*) FILTER (WHERE economic_link) AS economic_link, count(*) FILTER (WHERE indirect_ref) AS indirect_ref,
    (SELECT count(*) FROM public.gdpr_retention_holds h
     WHERE h.organization_id IN (SELECT organization_id FROM cohort)
       AND NOT EXISTS (SELECT FROM public.gdpr_retention_hold_events e
                       WHERE e.organization_id=h.organization_id AND e.hold_id=h.hold_id AND e.kind='released')) AS open_holds,
    (SELECT count(*) FROM public.gdpr_export_chunks x
     WHERE x.organization_id IN (SELECT organization_id FROM cohort)) AS export_chunks
FROM review;
