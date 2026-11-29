SET lock_timeout = '5s';
SET statement_timeout = '5min';

-- Bind a new completion to the source present in the same transaction.
-- Older completion rows have no verified source and are not backfilled.
ALTER TABLE public.ordinary_booking_completion_evidence
    ADD COLUMN IF NOT EXISTS booking_source_at_completion text;

CREATE OR REPLACE FUNCTION public.ordinary_bind_completion_source() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    SELECT b.source_message_id INTO NEW.booking_source_at_completion
    FROM public.bookings b WHERE b.organization_id=NEW.organization_id AND b.id=NEW.booking_id;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_bind_completion_source()
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;
DROP TRIGGER IF EXISTS ordinary_bind_completion_source ON public.ordinary_booking_completion_evidence;
CREATE TRIGGER ordinary_bind_completion_source BEFORE INSERT ON public.ordinary_booking_completion_evidence
    FOR EACH ROW EXECUTE FUNCTION public.ordinary_bind_completion_source();

-- Extend the existing signed ordinary booking commitment. The map of exact
-- backup preimages lives inside the signed plan, never in a second journal.
CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_plan(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT CASE WHEN EXISTS (
   SELECT FROM public.bookings b WHERE b.organization_id=p_org AND b.id=p_booking
    AND (b.richiede_deposito OR b.payment_status<>'none' OR b.payment_link<>''
      OR b.payment_link_created_at IS NOT NULL OR b.deposit_amount_minor IS NOT NULL
      OR b.deposit_currency IS NOT NULL OR b.deposit_session_id IS NOT NULL
      OR b.google_event_id IS NOT NULL OR b.calendar_confirm_pending
      OR b.reminder_status<>'none' OR b.reminder_sent_at IS NOT NULL OR b.reminder_responded_at IS NOT NULL))
   OR EXISTS(SELECT FROM public.external_booking_sync x WHERE x.organization_id=p_org AND x.internal_booking_id=p_booking)
  THEN NULL ELSE '{}'::jsonb END
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_cleanup(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT public.ordinary_booking_dependency_plan(p_org,p_booking)='{}'::jsonb AND p_plan->'dependencies'='{}'::jsonb
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_verify(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT p_plan->'dependencies'='{}'::jsonb AND NOT EXISTS(
  SELECT FROM public.external_booking_sync x WHERE x.organization_id=p_org AND x.internal_booking_id=p_booking)
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_preimage(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT CASE WHEN public.ordinary_booking_dependency_plan(p_org,p_booking)='{}'::jsonb THEN '{}'::jsonb END
$$;

REVOKE ALL ON FUNCTION public.ordinary_booking_dependency_plan(uuid,uuid),
 public.ordinary_booking_dependency_cleanup(uuid,uuid,jsonb),
 public.ordinary_booking_dependency_verify(uuid,uuid,jsonb),
 public.ordinary_booking_dependency_preimage(uuid,uuid)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- Source aliases are an internal source UUID or the provider message ID.
-- The latter is represented by a tenant-bound digest in the commitment.
CREATE OR REPLACE FUNCTION public.ordinary_booking_source_digest(p_org uuid,p_key text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE SET search_path=pg_catalog AS $$
 SELECT encode(sha256(convert_to('melpis:booking-source:v1:'||p_org::text||':'||p_key,'UTF8')),'hex')
$$;
REVOKE ALL ON FUNCTION public.ordinary_booking_source_digest(uuid,text)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE UNIQUE INDEX IF NOT EXISTS ordinary_linked_source_uuid_fence
 ON public.ordinary_booking_purge_bindings(organization_id,(plan#>>'{source,message_id}'))
 WHERE plan->>'kind'='ordinary_managed_booking_linked_candidate_v1'
   AND plan#>>'{source,message_id}' IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ordinary_linked_source_digest_fence
 ON public.ordinary_booking_purge_bindings(organization_id,(plan#>>'{source,provider_sha256}'))
 WHERE plan->>'kind'='ordinary_managed_booking_linked_candidate_v1'
   AND plan#>>'{source,provider_sha256}' IS NOT NULL;

CREATE OR REPLACE FUNCTION public.ordinary_linked_source_reject_replay()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE source_key text; provider_key text; message_key text; booking_key uuid;
BEGIN
 IF TG_TABLE_NAME='bookings' THEN source_key:=NEW.source_message_id;
 ELSIF TG_TABLE_NAME='booking_confirmation_outbox' THEN
  source_key:=NEW.inbound_message_id::text; booking_key:=NEW.booking_id;
 ELSIF TG_TABLE_NAME='messages' THEN
  IF NEW.direction='inbound' THEN RETURN NEW; END IF;
  source_key:=substring(NEW.idempotency_key FROM '^booking-confirm:'||NEW.organization_id::text||':(.+)$');
 ELSE source_key:=NEW.message_id::text;
 END IF;
 IF source_key IS NULL AND booking_key IS NULL THEN RETURN NEW; END IF;
 PERFORM pg_advisory_xact_lock_shared(hashtextextended(NEW.organization_id::text,606));
 IF source_key IS NOT NULL THEN
  IF source_key ~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' THEN
   SELECT wam_id INTO message_key FROM public.messages
    WHERE organization_id=NEW.organization_id AND id=source_key::uuid;
  END IF;
  provider_key:=public.ordinary_booking_source_digest(NEW.organization_id,coalesce(message_key,source_key));
 END IF;
 IF EXISTS(SELECT FROM public.ordinary_booking_purge_bindings f
    WHERE f.organization_id=NEW.organization_id
      AND f.plan->>'kind'='ordinary_managed_booking_linked_candidate_v1'
      AND (f.booking_id=booking_key OR f.plan#>>'{source,message_id}'=source_key
           OR f.plan#>>'{source,provider_sha256}'=provider_key)) THEN
  RAISE EXCEPTION 'Booking source rejected by retention replay fence' USING ERRCODE='55000';
 END IF;
 RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_linked_source_reject_replay()
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

DROP TRIGGER IF EXISTS ordinary_linked_source_reject_replay ON public.bookings;
CREATE TRIGGER ordinary_linked_source_reject_replay BEFORE INSERT OR UPDATE OF source_message_id,organization_id
 ON public.bookings FOR EACH ROW EXECUTE FUNCTION public.ordinary_linked_source_reject_replay();
DROP TRIGGER IF EXISTS ordinary_linked_source_reject_replay ON public.messages;
CREATE TRIGGER ordinary_linked_source_reject_replay BEFORE INSERT OR UPDATE OF idempotency_key,organization_id
 ON public.messages FOR EACH ROW EXECUTE FUNCTION public.ordinary_linked_source_reject_replay();
DROP TRIGGER IF EXISTS ordinary_linked_source_reject_replay ON public.booking_confirmation_outbox;
CREATE TRIGGER ordinary_linked_source_reject_replay BEFORE INSERT OR UPDATE OF inbound_message_id,booking_id,organization_id
 ON public.booking_confirmation_outbox FOR EACH ROW EXECUTE FUNCTION public.ordinary_linked_source_reject_replay();
DROP TRIGGER IF EXISTS ordinary_linked_source_reject_replay ON public.booking_worker_claims;
CREATE TRIGGER ordinary_linked_source_reject_replay BEFORE INSERT OR UPDATE OF message_id,claim_id,organization_id
 ON public.booking_worker_claims FOR EACH ROW EXECUTE FUNCTION public.ordinary_linked_source_reject_replay();
DROP TRIGGER IF EXISTS ordinary_linked_source_reject_replay ON c24_private.worker_capabilities;
CREATE TRIGGER ordinary_linked_source_reject_replay BEFORE INSERT OR UPDATE OF message_id,organization_id
 ON c24_private.worker_capabilities FOR EACH ROW EXECUTE FUNCTION public.ordinary_linked_source_reject_replay();

-- A confirmation ID alone does not authorize cascading another category.
-- Check all existing FK-backed secondary copies across tenants, then recheck
-- under exclusive row locks immediately before consuming the plan.
CREATE OR REPLACE FUNCTION public.ordinary_confirmation_has_other_copies(p_messages uuid[])
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
 SELECT EXISTS(SELECT FROM public.message_feedback WHERE message_id=ANY(p_messages))
     OR EXISTS(SELECT FROM public.booking_conversation_requests
                WHERE source_message_id=ANY(p_messages) OR prompt_message_id=ANY(p_messages))
     OR EXISTS(SELECT FROM public.booking_conversation_states WHERE source_message_id=ANY(p_messages))
     OR EXISTS(SELECT FROM public.inbound_worker_receipts WHERE message_id=ANY(p_messages))
     OR EXISTS(SELECT FROM public.booking_worker_claims WHERE message_id=ANY(p_messages))
$$;
REVOKE ALL ON FUNCTION public.ordinary_confirmation_has_other_copies(uuid[])
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- Inventory only booking-owned confirmation copies with exact source lineage.
-- The original inbound message and accounting remain under their own policies.
CREATE OR REPLACE FUNCTION public.ordinary_linked_booking_source(p_org uuid,p_booking uuid,p_source text,p_conversation uuid,p_subject uuid)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE m public.messages%ROWTYPE; inbox uuid; receipt_count integer; worker_count integer;
 outbound_ids uuid[]; outbox_ids uuid[]; capability_ids uuid[];
BEGIN
 IF p_source IS NULL THEN RETURN 'null'::jsonb; END IF;
 IF p_source !~ '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' THEN RETURN NULL; END IF;
 SELECT * INTO m FROM public.messages x WHERE x.organization_id=p_org AND x.id=p_source::uuid
  AND x.conversation_id=p_conversation AND x.c24_original_subject_id=p_subject
  AND x.wam_id IS NOT NULL AND x.direction='inbound' AND x.status='handled';
 IF NOT FOUND THEN RETURN NULL; END IF;
 SELECT count(*),(array_agg(r.inbox_id ORDER BY r.inbox_id))[1] INTO receipt_count,inbox
 FROM public.inbound_worker_receipts r JOIN public.meta_webhook_inbox i
   ON (i.organization_id,i.id)=(r.organization_id,r.inbox_id)
 WHERE r.organization_id=p_org AND r.message_id=m.id AND i.channel='whatsapp' AND i.status='completed';
 IF receipt_count<>1 OR EXISTS(SELECT FROM c24_private.worker_context w
      WHERE w.organization_id=p_org AND (w.booking_id=p_booking OR w.message_id=m.id))
    OR EXISTS(SELECT FROM public.booking_worker_claims c WHERE c.organization_id=p_org
      AND c.message_id=m.id AND c.lease_until>clock_timestamp())
    OR EXISTS(SELECT FROM public.bookings b WHERE b.organization_id=p_org AND b.id<>p_booking
      AND b.source_message_id IN (m.id::text,m.wam_id)) THEN RETURN NULL; END IF;

 SELECT count(*) INTO worker_count FROM public.booking_allocation_requests r
 WHERE r.organization_id=p_org AND r.booking_id=p_booking AND r.actor_kind='inbound_worker';
 IF worker_count>1 OR (worker_count=1 AND NOT EXISTS (
   SELECT FROM public.booking_allocation_requests r
   JOIN public.inbound_worker_operations o ON (o.organization_id,o.inbox_id,o.message_id,o.operation_id)
     =(r.organization_id,r.service_inbox_id,r.service_message_id,r.service_operation_id)
   JOIN public.usage_events u ON (u.organization_id,u.id)=(o.organization_id,o.operation_id)
   WHERE r.organization_id=p_org AND r.booking_id=p_booking AND r.actor_kind='inbound_worker'
     AND r.action='allocate' AND r.outcome='allocated' AND r.service_inbox_id=inbox AND r.service_message_id=m.id
     AND u.event_type='system.quota_reservation' AND u.metadata->>'state'='committed'
 )) THEN RETURN NULL; END IF;

 SELECT coalesce(array_agg(w.capability_id ORDER BY w.capability_id),ARRAY[]::uuid[]) INTO capability_ids
 FROM c24_private.worker_capabilities w WHERE w.organization_id=p_org AND w.booking_id=p_booking
   AND w.message_id=m.id AND w.consumed_at IS NOT NULL AND w.completed_at IS NOT NULL AND w.payload IS NULL;
 IF cardinality(capability_ids)<>worker_count OR EXISTS(SELECT FROM c24_private.worker_capabilities w
   WHERE w.organization_id=p_org AND (w.booking_id=p_booking OR w.message_id=m.id)
     AND NOT(w.capability_id=ANY(capability_ids))) THEN RETURN NULL; END IF;

 SELECT coalesce(array_agg(o.id ORDER BY o.id),ARRAY[]::uuid[]),
        coalesce(array_agg(o.outbound_message_id ORDER BY o.outbound_message_id),ARRAY[]::uuid[])
 INTO outbox_ids,outbound_ids FROM public.booking_confirmation_outbox o JOIN public.messages x
  ON (x.organization_id,x.id)=(o.organization_id,o.outbound_message_id)
 WHERE o.organization_id=p_org AND o.booking_id=p_booking AND o.inbound_message_id=m.id AND o.status='scheduled'
  AND x.direction='outbound' AND x.conversation_id=p_conversation AND x.status IN ('sent','delivered','read','failed')
  AND x.idempotency_key='booking-confirm:'||p_org::text||':'||m.id::text;
 IF cardinality(outbox_ids)>1 OR (worker_count=1 AND cardinality(outbox_ids)<>1)
    OR public.ordinary_confirmation_has_other_copies(outbound_ids)
    OR EXISTS(SELECT FROM public.message_delivery_attempts a WHERE a.message_id=ANY(outbound_ids)
       AND a.status IN ('pending','processing','sending_ambiguous'))
    OR EXISTS(SELECT FROM public.contact_consent_log c WHERE c.triggering_message_id=ANY(outbound_ids))
    OR EXISTS(SELECT FROM public.booking_confirmation_outbox o WHERE o.organization_id=p_org
       AND (o.booking_id=p_booking OR o.inbound_message_id=m.id) AND NOT(o.id=ANY(outbox_ids)))
    OR EXISTS(SELECT FROM public.messages x WHERE x.organization_id=p_org
       AND x.idempotency_key='booking-confirm:'||p_org::text||':'||m.id::text
       AND NOT(x.id=ANY(outbound_ids))) THEN RETURN NULL; END IF;
 RETURN jsonb_build_object('message_id',m.id,'provider_sha256',public.ordinary_booking_source_digest(p_org,m.wam_id),
  'inbox_id',inbox,'outbound_ids',outbound_ids,'outbox_ids',outbox_ids,'capability_ids',capability_ids);
END $$;
REVOKE ALL ON FUNCTION public.ordinary_linked_booking_source(uuid,uuid,text,uuid,uuid)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- Preserve the existing SQL116 planner requirements for the legacy kinds.
CREATE OR REPLACE FUNCTION public.ordinary_booking_retention_plan_locked(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE b public.bookings%ROWTYPE; e public.ordinary_booking_completion_evidence%ROWTYPE;
 a public.booking_allocation_sets%ROWTYPE; policy_version text; requests uuid[]; claim_count integer;
 source jsonb; dependencies jsonb;
BEGIN
 IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
   WHERE oid='public.ordinary_booking_completion_evidence'::regclass)) THEN
  RAISE EXCEPTION 'Ordinary booking review requires the lifecycle owner' USING ERRCODE='42501'; END IF;
 IF current_setting('transaction_isolation')<>'read committed' THEN
  RAISE EXCEPTION 'Ordinary booking review requires a read committed transaction' USING ERRCODE='25000'; END IF;
 IF p_org IS NULL OR p_booking IS NULL OR NOT pg_try_advisory_xact_lock(hashtextextended(p_org::text,606))
    OR NOT public.ordinary_completed_booking_retention_eligible(p_org,p_booking) THEN RETURN NULL; END IF;
 SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking;
 SELECT * INTO e FROM public.ordinary_booking_completion_evidence WHERE organization_id=p_org AND booking_id=p_booking;
 SELECT * INTO a FROM public.booking_allocation_sets WHERE organization_id=p_org AND booking_id=p_booking;
 SELECT version INTO policy_version FROM public.gdpr_policies WHERE organization_id=p_org
  AND category='completed_bookings_and_stays' AND approved_at<=clock_timestamp()
  ORDER BY approved_at DESC,version DESC LIMIT 1;
 IF b.id IS NULL OR e.booking_id IS NULL OR a.booking_id IS NULL OR policy_version IS NULL
    OR b.origine NOT IN ('Dashboard','WhatsApp')
    OR (b.origine='WhatsApp' AND b.source_message_id IS NULL)
    OR b.source_message_id IS DISTINCT FROM e.booking_source_at_completion
    OR b.id_conversazione IS DISTINCT FROM e.conversation_id::text
    OR public.booking_provenance_is_quarantined(p_org,p_booking)
    OR (e.conversation_id IS NOT NULL AND NOT EXISTS(
        SELECT 1 FROM public.conversations c WHERE c.organization_id=p_org
          AND c.id=e.conversation_id AND c.contact_id=e.subject_id AND c.deleted_at IS NULL))
    OR b.richiede_intervento
    OR a.temporal_kind<>'minutes' OR a.state<>'active' OR a.ends_at>e.completed_at
    OR a.timezone<>e.timezone OR a.booking_calendar_revision<>b.calendar_revision THEN RETURN NULL; END IF;

 source:=public.ordinary_linked_booking_source(p_org,p_booking,b.source_message_id,e.conversation_id,e.subject_id);
 dependencies:=public.ordinary_booking_dependency_plan(p_org,p_booking);
 IF source IS NULL OR dependencies IS NULL
    OR (source='null'::jsonb AND EXISTS(SELECT FROM public.booking_confirmation_outbox o
         WHERE o.organization_id=p_org AND o.booking_id=p_booking))
    OR (source='null'::jsonb AND EXISTS(SELECT FROM c24_private.worker_capabilities w
         WHERE w.organization_id=p_org AND w.booking_id=p_booking))
    OR EXISTS(SELECT FROM c24_private.worker_context w WHERE w.organization_id=p_org AND w.booking_id=p_booking)
    OR EXISTS(SELECT 1 FROM public.booking_stay_purge_fences f WHERE f.organization_id=p_org AND f.booking_id=p_booking)
    OR EXISTS(SELECT 1 FROM public.messages m WHERE m.organization_id=p_org
       AND (strpos(m.idempotency_key,p_booking::text)>0 OR m.status IN ('processing','queued','sending_ambiguous','received_pending_ai')))
    OR EXISTS(SELECT 1 FROM public.meta_webhook_inbox i WHERE i.organization_id=p_org AND i.status NOT IN ('completed','failed'))
    OR EXISTS(SELECT 1 FROM public.usage_events u WHERE u.organization_id=p_org
      AND (strpos(u.metadata::text,p_booking::text)>0
       OR (u.event_type='system.provider_attempt' AND u.metadata->>'accounting_status'='unresolved')
       OR (u.event_type='system.quota_reservation' AND u.metadata->>'state'='reserved')))
    OR EXISTS(SELECT 1 FROM public.event_log log WHERE log.organization_id=p_org
       AND (log.source_id=p_booking OR strpos(log.dettagli::text,p_booking::text)>0))
    OR EXISTS(SELECT 1 FROM public.audit_log log WHERE log.organization_id=p_org
       AND (log.target_id=p_booking OR strpos(log.details::text,p_booking::text)>0))
    OR EXISTS(SELECT 1 FROM public.governance_outbox o WHERE o.organization_id=p_org AND strpos(o.payload::text,p_booking::text)>0)
    OR EXISTS(SELECT 1 FROM public.billing_checkout_intents i WHERE i.organization_id=p_org
       AND (strpos(i.payload::text,p_booking::text)>0 OR strpos(i.request_key,p_booking::text)>0)) THEN RETURN NULL; END IF;

 SELECT count(*) INTO claim_count FROM public.booking_resource_allocations r WHERE r.organization_id=p_org AND r.booking_id=p_booking;
 IF claim_count NOT BETWEEN 1 AND 128 OR EXISTS(SELECT 1 FROM public.booking_resource_allocations r
   WHERE r.organization_id=p_org AND r.booking_id=p_booking
    AND (r.state,r.allocation_revision,r.catalog_revision,r.starts_at,r.ends_at)
     IS DISTINCT FROM (a.state,a.allocation_revision,a.catalog_revision,a.starts_at,a.ends_at)) THEN RETURN NULL; END IF;
 SELECT array_agg(q.request_id ORDER BY q.request_id) INTO requests FROM (
  SELECT r.request_id FROM public.booking_allocation_requests r
   WHERE r.organization_id=p_org AND r.booking_id=p_booking ORDER BY r.request_id LIMIT 1001) q;
 IF requests IS NULL OR cardinality(requests) NOT BETWEEN 1 AND 1000
    OR EXISTS(SELECT 1 FROM public.booking_allocation_requests r
       WHERE r.organization_id=p_org AND r.booking_id=p_booking
        AND (r.outcome='unknown' OR (r.actor_kind='human' AND (r.service_inbox_id IS NOT NULL
             OR r.service_message_id IS NOT NULL OR r.service_operation_id IS NOT NULL))
             OR (r.actor_kind<>'human' AND (source='null'::jsonb OR r.actor_kind<>'inbound_worker'
               OR r.service_inbox_id::text IS DISTINCT FROM source->>'inbox_id'
               OR r.service_message_id::text IS DISTINCT FROM source->>'message_id'))))
    OR (SELECT count(*) FROM public.booking_allocation_requests r
       WHERE r.organization_id=p_org AND r.booking_id=p_booking AND r.action='replace' AND r.outcome='replaced'
        AND r.mutation_hash='4efaf69010ad344b83ca9cb9d9f206f54629aa5e356c79c015e959ddb5599eb6'
        AND r.created_at=e.completed_at AND r.applied_allocation_revision=a.allocation_revision
        AND r.catalog_revision=a.catalog_revision)<>1
    OR EXISTS(SELECT 1 FROM public.booking_stay_tombstones t WHERE t.organization_id=p_org AND t.request_id=ANY(requests))
    OR EXISTS(SELECT 1 FROM public.gdpr_retention_holds h WHERE h.organization_id=p_org
       AND (h.scope='organization' OR (h.scope='subject' AND h.scope_id=e.subject_id)
            OR (h.scope='conversation' AND h.scope_id=e.conversation_id)
            OR (h.scope='record' AND (h.scope_id=p_booking OR h.scope_id=ANY(requests)
              OR h.scope_id::text IN (source->>'message_id',source->>'inbox_id')
              OR source->'outbox_ids' ? h.scope_id::text OR source->'outbound_ids' ? h.scope_id::text
              OR source->'capability_ids' ? h.scope_id::text)))
       AND NOT EXISTS(SELECT 1 FROM public.gdpr_retention_hold_events v WHERE v.organization_id=p_org
          AND v.hold_id=h.hold_id AND v.kind='released')) THEN RETURN NULL; END IF;
 RETURN jsonb_build_object('kind','ordinary_managed_booking_candidate_v1','organization_id',p_org,
  'booking_id',p_booking,'subject_id',e.subject_id,'policy_version',policy_version,
  'completed_at',to_char(e.completed_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
  'timezone',e.timezone,'allocation_revision',a.allocation_revision,'request_ids',requests,
  'deletion_authorized',false)
  || CASE WHEN source<>'null'::jsonb OR dependencies<>'{}'::jsonb THEN
       jsonb_build_object('kind','ordinary_managed_booking_linked_candidate_v1','conversation_id',e.conversation_id,
                          'source',source,'dependencies',dependencies)
     WHEN e.conversation_id IS NULL THEN '{}'::jsonb ELSE
       jsonb_build_object('kind','ordinary_managed_booking_conversation_candidate_v1',
                          'conversation_id',e.conversation_id) END;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_booking_retention_plan_locked(uuid,uuid)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- Fingerprint the scoped backup preimage, including evidence that can differ
-- legitimately from the current source before the final booking transition.
-- Snapshot contents stay in PostgreSQL and only the digest leaves this call.
CREATE OR REPLACE FUNCTION public.ordinary_linked_booking_preimage(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS text LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public
 SET TimeZone='UTC' SET DateStyle='ISO, MDY' AS $$
DECLARE b public.bookings%ROWTYPE; e public.ordinary_booking_completion_evidence%ROWTYPE;
 source jsonb; backup_source jsonb; deps jsonb; snapshot jsonb; source_id uuid; conv uuid; subject uuid;
 outbound_ids uuid[] := ARRAY[]::uuid[];
BEGIN
 IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
     WHERE oid='public.ordinary_booking_purge_bindings'::regclass))
    OR current_setting('transaction_isolation')<>'read committed' THEN
  RAISE EXCEPTION 'Linked booking commitment requires the lifecycle owner' USING ERRCODE='42501';
 END IF;
 IF p_plan->>'kind' IS DISTINCT FROM 'ordinary_managed_booking_linked_candidate_v1'
    OR p_org::text IS DISTINCT FROM p_plan->>'organization_id'
    OR p_booking::text IS DISTINCT FROM p_plan->>'booking_id'
    OR NOT pg_try_advisory_xact_lock(hashtextextended(p_org::text,606)) THEN RETURN NULL; END IF;
 source:=p_plan->'source';
 subject:=(p_plan->>'subject_id')::uuid;
 conv:=(p_plan->>'conversation_id')::uuid;
 source_id:=(source->>'message_id')::uuid;
 SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking;
 SELECT * INTO e FROM public.ordinary_booking_completion_evidence WHERE organization_id=p_org AND booking_id=p_booking;
 SELECT array(SELECT (jsonb_array_elements_text(source->'outbound_ids'))::uuid) INTO outbound_ids;

 IF (b.id IS NOT NULL AND (
      b.contact_id IS DISTINCT FROM subject OR b.id_conversazione IS DISTINCT FROM conv::text
      OR b.source_message_id IS DISTINCT FROM source_id::text OR b.origine NOT IN ('Dashboard','WhatsApp')
      OR b.no_show_at IS NOT NULL OR b.richiede_intervento
      OR NOT EXISTS(SELECT FROM public.contacts c WHERE c.organization_id=p_org AND c.id=subject)
      OR (conv IS NOT NULL AND NOT EXISTS(SELECT FROM public.conversations c
          WHERE c.organization_id=p_org AND c.id=conv AND c.contact_id=subject AND c.deleted_at IS NULL))))
    OR (e.booking_id IS NOT NULL AND (e.subject_id IS DISTINCT FROM subject OR e.conversation_id IS DISTINCT FROM conv
       OR e.booking_source_at_completion IS DISTINCT FROM source_id::text
       OR e.completed_at IS DISTINCT FROM (p_plan->>'completed_at')::timestamptz OR e.timezone IS DISTINCT FROM p_plan->>'timezone'))
    OR EXISTS(SELECT FROM public.booking_stays WHERE organization_id=p_org AND booking_id=p_booking)
    OR (source_id IS NOT NULL AND EXISTS(SELECT FROM public.bookings other
        WHERE other.organization_id=p_org AND other.id<>p_booking
          AND (other.source_message_id=source_id::text OR
               public.ordinary_booking_source_digest(p_org,other.source_message_id)=source->>'provider_sha256')))
    OR public.booking_provenance_is_quarantined(p_org,p_booking)
    OR EXISTS(SELECT FROM c24_private.worker_context w WHERE w.organization_id=p_org
        AND (w.booking_id=p_booking OR w.message_id=source_id))
    OR EXISTS(SELECT FROM public.booking_allocation_requests r WHERE r.organization_id=p_org
       AND ((r.booking_id=p_booking AND (NOT(p_plan->'request_ids' ? r.request_id::text) OR r.outcome='unknown'))
            OR (p_plan->'request_ids' ? r.request_id::text AND r.booking_id<>p_booking)))
    OR EXISTS(SELECT FROM public.booking_stay_tombstones t WHERE t.organization_id=p_org AND p_plan->'request_ids' ? t.request_id::text)
    OR EXISTS(SELECT FROM public.gdpr_retention_holds h WHERE h.organization_id=p_org
       AND (h.scope='organization' OR (h.scope='subject' AND h.scope_id=subject)
            OR (h.scope='conversation' AND h.scope_id=conv)
            OR (h.scope='record' AND (h.scope_id IN (p_booking,source_id)
              OR p_plan->'request_ids' ? h.scope_id::text OR source->>'inbox_id'=h.scope_id::text
              OR source->'outbox_ids' ? h.scope_id::text OR source->'outbound_ids' ? h.scope_id::text
              OR source->'capability_ids' ? h.scope_id::text
              OR EXISTS(SELECT FROM public.message_delivery_attempts d
                WHERE d.message_id=ANY(outbound_ids) AND d.id=h.scope_id))))
       AND NOT EXISTS(SELECT FROM public.gdpr_retention_hold_events v
         WHERE v.organization_id=p_org AND v.hold_id=h.hold_id AND v.kind='released')) THEN RETURN NULL; END IF;

 IF source_id IS NULL OR NOT EXISTS(SELECT FROM public.messages WHERE organization_id=p_org AND id=source_id) THEN
  -- A backup predating the source is provable only when all source-owned
  -- artifacts are absent. The same signed barrier is installed on replay.
  IF (source_id IS NOT NULL AND b.id IS NOT NULL)
     OR EXISTS(SELECT FROM public.booking_confirmation_outbox o WHERE o.organization_id=p_org
           AND (o.booking_id=p_booking OR o.inbound_message_id=source_id))
     OR EXISTS(SELECT FROM c24_private.worker_capabilities w WHERE w.organization_id=p_org
           AND (w.booking_id=p_booking OR w.message_id=source_id))
     OR EXISTS(SELECT FROM public.messages m WHERE m.organization_id=p_org
           AND (m.id=ANY(outbound_ids) OR (source_id IS NOT NULL AND
              public.ordinary_booking_source_digest(p_org,m.wam_id)=source->>'provider_sha256'))) THEN RETURN NULL; END IF;
  backup_source:='null'::jsonb;
 ELSE
  backup_source:=public.ordinary_linked_booking_source(p_org,p_booking,source_id::text,conv,subject);
  IF backup_source IS NULL OR
     (backup_source-'outbound_ids'-'outbox_ids'-'capability_ids') IS DISTINCT FROM
       (source-'outbound_ids'-'outbox_ids'-'capability_ids')
     OR NOT((source->'outbound_ids') @> (backup_source->'outbound_ids'))
     OR NOT((source->'outbox_ids') @> (backup_source->'outbox_ids'))
     OR NOT((source->'capability_ids') @> (backup_source->'capability_ids'))
     OR EXISTS(SELECT FROM public.messages m WHERE m.id=ANY(outbound_ids)
          AND (m.organization_id<>p_org OR NOT(backup_source->'outbound_ids' ? m.id::text)))
     OR EXISTS(SELECT FROM public.booking_confirmation_outbox o WHERE source->'outbox_ids' ? o.id::text
          AND (o.organization_id<>p_org OR NOT(backup_source->'outbox_ids' ? o.id::text)))
     OR EXISTS(SELECT FROM c24_private.worker_capabilities w WHERE source->'capability_ids' ? w.capability_id::text
          AND (w.organization_id<>p_org OR NOT(backup_source->'capability_ids' ? w.capability_id::text)))
     THEN RETURN NULL; END IF;
 END IF;
 deps:=public.ordinary_booking_dependency_preimage(p_org,p_booking);
 IF deps IS NULL THEN RETURN NULL; END IF;
 SELECT jsonb_build_array(p_org,p_booking,to_jsonb(b),to_jsonb(e),backup_source,deps,
    (SELECT to_jsonb(a) FROM public.booking_allocation_sets a WHERE a.organization_id=p_org AND a.booking_id=p_booking),
    (SELECT jsonb_agg(to_jsonb(r) ORDER BY r.request_id) FROM public.booking_allocation_requests r
      WHERE r.organization_id=p_org AND r.booking_id=p_booking),
    (SELECT jsonb_agg(to_jsonb(a) ORDER BY a.resource_id) FROM public.booking_resource_allocations a
      WHERE a.organization_id=p_org AND a.booking_id=p_booking),
    (SELECT to_jsonb(c) FROM public.booking_worker_claims c WHERE c.organization_id=p_org AND c.message_id=source_id),
    (SELECT jsonb_agg(to_jsonb(w) ORDER BY w.capability_id) FROM c24_private.worker_capabilities w
      WHERE w.organization_id=p_org AND w.booking_id=p_booking),
    (SELECT jsonb_agg(to_jsonb(o) ORDER BY o.id) FROM public.booking_confirmation_outbox o
      WHERE o.organization_id=p_org AND o.booking_id=p_booking),
    (SELECT jsonb_agg(to_jsonb(m) ORDER BY m.id) FROM public.messages m
      WHERE m.organization_id=p_org AND m.id=ANY(outbound_ids)),
    (SELECT jsonb_agg(to_jsonb(d) ORDER BY d.id) FROM public.message_delivery_attempts d
      JOIN public.messages m ON m.id=d.message_id WHERE m.organization_id=p_org AND m.id=ANY(outbound_ids))
 ) INTO snapshot;
 RETURN encode(sha256(convert_to(snapshot::text,'UTF8')),'hex');
END $$;
REVOKE ALL ON FUNCTION public.ordinary_linked_booking_preimage(uuid,uuid,jsonb)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION public.ordinary_verify_booking_retention_purge(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
 SELECT EXISTS(SELECT 1 FROM public.ordinary_booking_purge_bindings b
   JOIN public.booking_stay_purge_fences f ON f.organization_id=b.organization_id AND f.booking_id=b.booking_id
   WHERE b.organization_id=p_org AND b.booking_id=p_booking AND b.plan=p_plan
     AND f.purge_kind='ordinary' AND f.purpose='retention' AND f.operation_id IS NULL
     AND f.original_subject_id::text=b.plan->>'subject_id' AND f.policy_version=b.plan->>'policy_version'
     AND f.receipt_count=jsonb_array_length(b.plan->'request_ids')
     AND (SELECT COALESCE(jsonb_agg(t.request_id ORDER BY t.request_id),'[]'::jsonb)
       FROM public.booking_stay_tombstones t WHERE t.organization_id=p_org AND t.booking_id=p_booking)=b.plan->'request_ids'
     AND NOT EXISTS(SELECT 1 FROM public.booking_stay_tombstones t WHERE t.organization_id=p_org AND t.booking_id=p_booking
       AND (t.original_subject_id,t.purpose,t.operation_id,t.policy_version)
          IS DISTINCT FROM (f.original_subject_id,f.purpose,f.operation_id,f.policy_version)))
  AND NOT EXISTS(SELECT 1 FROM public.bookings WHERE organization_id=p_org AND id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.ordinary_booking_completion_evidence WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_stays WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_stay_completion_evidence WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_allocation_requests WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_allocation_sets WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_resource_allocations WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.booking_confirmation_outbox WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.external_booking_sync WHERE organization_id=p_org AND internal_booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM c24_private.worker_capabilities WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM c24_private.worker_context WHERE organization_id=p_org AND booking_id=p_booking)
  AND NOT EXISTS(SELECT 1 FROM public.messages WHERE organization_id=p_org AND strpos(idempotency_key,p_booking::text)>0)
  AND CASE WHEN p_plan->>'kind'='ordinary_managed_booking_linked_candidate_v1' THEN
       public.ordinary_booking_dependency_verify(p_org,p_booking,p_plan)
       AND NOT EXISTS(SELECT FROM public.bookings other WHERE other.organization_id=p_org
         AND (other.source_message_id=p_plan#>>'{source,message_id}' OR
              public.ordinary_booking_source_digest(p_org,other.source_message_id)=p_plan#>>'{source,provider_sha256}'))
       AND NOT EXISTS(SELECT FROM public.booking_worker_claims WHERE organization_id=p_org
         AND message_id::text=p_plan#>>'{source,message_id}')
       AND NOT EXISTS(SELECT FROM c24_private.worker_capabilities WHERE organization_id=p_org
         AND message_id::text=p_plan#>>'{source,message_id}')
       AND NOT EXISTS(SELECT FROM public.messages WHERE organization_id=p_org
         AND p_plan->'source'->'outbound_ids' ? id::text)
       ELSE true END;
$$;
REVOKE ALL ON FUNCTION public.ordinary_verify_booking_retention_purge(uuid,uuid,jsonb)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION public.ordinary_apply_linked_booking_retention(
 p_org uuid,p_booking uuid,p_plan jsonb,p_checkpoint_sha256 text,p_sequence bigint,p_inventory_sha256 text,
 p_backup_id text DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE claim record; requests uuid[]; outbound_ids uuid[]; source_id uuid; subject uuid;
 digest text; frozen_at timestamptz:=clock_timestamp();
BEGIN
 IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
       WHERE oid='public.ordinary_booking_purge_bindings'::regclass))
    OR current_setting('transaction_isolation')<>'read committed' OR current_setting('transaction_read_only')<>'off' THEN
  RAISE EXCEPTION 'Linked ordinary purge requires a write read committed owner transaction' USING ERRCODE='42501';
 END IF;
 IF p_org IS NULL OR p_booking IS NULL OR p_sequence IS NULL OR p_sequence<1
    OR p_checkpoint_sha256 IS NULL OR p_checkpoint_sha256 !~ '^[0-9a-f]{64}$'
    OR p_inventory_sha256 IS NULL OR p_inventory_sha256 !~ '^[0-9a-f]{64}$'
    OR p_plan->>'kind' IS DISTINCT FROM 'ordinary_managed_booking_linked_candidate_v1'
    OR p_org::text IS DISTINCT FROM p_plan->>'organization_id' OR p_booking::text IS DISTINCT FROM p_plan->>'booking_id'
    OR p_plan->'deletion_authorized' IS DISTINCT FROM 'false'::jsonb
    OR jsonb_typeof(p_plan->'preimages') IS DISTINCT FROM 'object'
    OR p_plan->'preimages'='{}'::jsonb THEN RETURN false; END IF;
 PERFORM 1 FROM public.organizations WHERE id=p_org FOR NO KEY UPDATE NOWAIT;
 IF NOT FOUND OR NOT pg_try_advisory_xact_lock(hashtextextended(p_org::text,606)) THEN RETURN false; END IF;
 IF public.ordinary_verify_booking_retention_purge(p_org,p_booking,p_plan) THEN RETURN true; END IF;

 IF p_backup_id IS NULL THEN
  IF public.ordinary_booking_retention_plan_locked(p_org,p_booking) IS DISTINCT FROM (p_plan-'preimages') THEN
   RETURN false;
  END IF;
 ELSE
  -- The application has already authenticated the exact checkpoint and
  -- inventory. A replay can use its matching preimage only in an isolated
  -- database whose CONNECT grants and active sessions are owner-only.
  IF NOT EXISTS(SELECT FROM pg_database d WHERE d.datname=current_database()
       AND d.datname ~ '^melpis_(restore_drill_[0-9a-f]{16,32}|c24_restore_dst_[0-9a-f]{12})$'
       AND current_user=pg_get_userbyid(d.datdba)
       AND NOT EXISTS(SELECT FROM aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
          WHERE a.privilege_type='CONNECT' AND a.grantee<>d.datdba)
       AND NOT EXISTS(SELECT FROM pg_stat_activity a WHERE a.datid=d.oid
          AND a.backend_type='client backend' AND a.pid<>pg_backend_pid())) THEN RETURN false; END IF;
 END IF;
 IF NOT EXISTS(SELECT FROM (
        SELECT * FROM public.gdpr_policies p WHERE p.organization_id=p_org
         AND p.category='completed_bookings_and_stays' AND p.approved_at<=frozen_at
        ORDER BY approved_at DESC,version DESC LIMIT 1
       ) p WHERE p.version=p_plan->>'policy_version' AND p.valid_until>frozen_at AND p.erasure_allowed
          AND NOT p.legal_hold AND p.retention_days IS NULL AND p.retention_calendar_months BETWEEN 1 AND 12
          AND frozen_at>=(((p_plan->>'completed_at')::timestamptz AT TIME ZONE (p_plan->>'timezone'))
                    + make_interval(months=>p.retention_calendar_months)) AT TIME ZONE (p_plan->>'timezone'))
 THEN RETURN false; END IF;
 PERFORM 1 FROM public.bookings WHERE organization_id=p_org AND id=p_booking FOR UPDATE NOWAIT;
 PERFORM 1 FROM public.booking_allocation_sets WHERE organization_id=p_org AND booking_id=p_booking FOR UPDATE NOWAIT;
 PERFORM 1 FROM public.messages m WHERE m.organization_id=p_org
    AND p_plan->'source'->'outbound_ids' ? m.id::text ORDER BY m.id FOR UPDATE NOWAIT;
 FOR claim IN SELECT resource_id FROM public.booking_resource_allocations
   WHERE organization_id=p_org AND booking_id=p_booking ORDER BY resource_id FOR UPDATE NOWAIT LOOP
  IF NOT pg_try_advisory_xact_lock(hashtextextended('allocation-resource|'||p_org::text||'|'||claim.resource_id,725)) THEN
   RETURN false;
  END IF;
 END LOOP;
 digest:=public.ordinary_linked_booking_preimage(p_org,p_booking,p_plan);
 IF digest IS NULL OR (p_backup_id IS NOT NULL AND digest IS DISTINCT FROM p_plan->'preimages'->>p_backup_id)
    OR (p_backup_id IS NULL AND public.ordinary_booking_retention_plan_locked(p_org,p_booking)
        IS DISTINCT FROM (p_plan-'preimages')) THEN RETURN false; END IF;

 source_id:=(p_plan#>>'{source,message_id}')::uuid;
 subject:=(p_plan->>'subject_id')::uuid;
 SELECT array(SELECT jsonb_array_elements_text(p_plan->'request_ids')::uuid),
        array(SELECT jsonb_array_elements_text(p_plan->'source'->'outbound_ids')::uuid)
   INTO requests,outbound_ids;
 INSERT INTO public.ordinary_booking_purge_bindings(organization_id,booking_id,plan,checkpoint_sha256,
   checkpoint_sequence,inventory_sha256,bound_transaction_id,bound_backend_pid)
 VALUES(p_org,p_booking,p_plan,p_checkpoint_sha256,p_sequence,p_inventory_sha256,txid_current(),pg_backend_pid());
 INSERT INTO public.booking_stay_purge_fences(organization_id,booking_id,original_subject_id,purpose,operation_id,
   policy_version,receipt_count,purge_kind)
 VALUES(p_org,p_booking,subject,'retention',NULL,p_plan->>'policy_version',cardinality(requests),'ordinary');
 INSERT INTO public.booking_stay_tombstones(organization_id,request_id,booking_id,original_subject_id,purpose,operation_id,policy_version)
 SELECT p_org,request_id,p_booking,subject,'retention',NULL,p_plan->>'policy_version' FROM unnest(requests) AS request_id;

 IF public.ordinary_booking_dependency_cleanup(p_org,p_booking,p_plan) IS DISTINCT FROM true THEN
  RAISE EXCEPTION 'Linked dependency disposition could not be applied' USING ERRCODE='55000';
 END IF;
 DELETE FROM public.booking_confirmation_outbox WHERE organization_id=p_org AND booking_id=p_booking
   AND p_plan->'source'->'outbox_ids' ? id::text;
 DELETE FROM public.message_delivery_attempts d USING public.messages m
   WHERE d.message_id=m.id AND m.organization_id=p_org AND m.id=ANY(outbound_ids);
 DELETE FROM public.messages m WHERE m.organization_id=p_org AND m.id=ANY(outbound_ids);
 DELETE FROM c24_private.worker_capabilities WHERE organization_id=p_org AND booking_id=p_booking
   AND message_id=source_id AND p_plan->'source'->'capability_ids' ? capability_id::text;
 DELETE FROM public.booking_worker_claims WHERE organization_id=p_org AND message_id=source_id;
 DELETE FROM public.booking_resource_allocations WHERE organization_id=p_org AND booking_id=p_booking;
 DELETE FROM public.booking_allocation_sets WHERE organization_id=p_org AND booking_id=p_booking;
 DELETE FROM public.ordinary_booking_completion_evidence WHERE organization_id=p_org AND booking_id=p_booking;
 DELETE FROM public.bookings WHERE organization_id=p_org AND id=p_booking;
 IF NOT public.ordinary_verify_booking_retention_purge(p_org,p_booking,p_plan) THEN
  RAISE EXCEPTION 'Linked ordinary retention postconditions not met' USING ERRCODE='55000';
 END IF;
 RETURN true;
EXCEPTION WHEN lock_not_available THEN RETURN false;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_apply_linked_booking_retention(uuid,uuid,jsonb,text,bigint,text,text)
 FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

RESET lock_timeout;
RESET statement_timeout;
