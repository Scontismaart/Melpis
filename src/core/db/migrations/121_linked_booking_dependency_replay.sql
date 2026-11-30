SET lock_timeout = '5s';
SET statement_timeout = '5min';

-- Record which physical original proof was present in a historical clone.
-- Current decisions remain in the independently authenticated v5 snapshot.
CREATE TABLE IF NOT EXISTS c24_private.booking_dependency_replay_bindings (
    organization_id uuid NOT NULL,
    booking_id uuid NOT NULL,
    calendar_receipt_id uuid,
    stripe_receipt_id uuid,
    PRIMARY KEY(organization_id,booking_id),
    CHECK (calendar_receipt_id IS NOT NULL OR stripe_receipt_id IS NOT NULL),
    FOREIGN KEY (organization_id,calendar_receipt_id)
        REFERENCES c24_private.booking_calendar_dispositions(organization_id,receipt_id) ON DELETE RESTRICT,
    FOREIGN KEY (organization_id,booking_id,stripe_receipt_id)
        REFERENCES c24_private.booking_stripe_deposit_evidence(organization_id,booking_id,receipt_id) ON DELETE RESTRICT
);
ALTER TABLE c24_private.booking_dependency_replay_bindings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON c24_private.booking_dependency_replay_bindings
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;
DROP TRIGGER IF EXISTS dependency_replay_immutable ON c24_private.booking_dependency_replay_bindings;
CREATE TRIGGER dependency_replay_immutable BEFORE UPDATE OR DELETE ON c24_private.booking_dependency_replay_bindings
    FOR EACH ROW EXECUTE FUNCTION c24_private.booking_dependency_immutable();
DROP TRIGGER IF EXISTS dependency_replay_no_truncate ON c24_private.booking_dependency_replay_bindings;
CREATE TRIGGER dependency_replay_no_truncate BEFORE TRUNCATE ON c24_private.booking_dependency_replay_bindings
    FOR EACH STATEMENT EXECUTE FUNCTION c24_private.booking_dependency_immutable();

CREATE OR REPLACE FUNCTION c24_private.booking_dependency_digest(p_value jsonb)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    SELECT encode(sha256(convert_to(p_value::text,'UTF8')),'hex')
$$;

CREATE OR REPLACE FUNCTION c24_private.booking_calendar_replay_proof(p_current c24_private.booking_calendar_dispositions)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp
SET TimeZone='UTC' SET DateStyle='ISO, MDY' AS $$
    SELECT jsonb_build_object('verification_receipt_id',d.receipt_id,
        'verification_sha256',c24_private.booking_dependency_digest(jsonb_build_array(
            d.organization_id,d.booking_id,d.sync_id,d.receipt_id,d.connection_epoch,
            d.revision,d.target_sha256,d.verified_at)))
    FROM c24_private.booking_calendar_dispositions d
    LEFT JOIN c24_private.booking_calendar_dispositions prior
      ON prior.organization_id=d.organization_id AND prior.receipt_id=d.supersedes_receipt_id
    WHERE (d.organization_id,d.booking_id,d.sync_id,d.connection_epoch,d.revision,d.target_sha256,d.verified_at)
        =(p_current.organization_id,p_current.booking_id,p_current.sync_id,p_current.connection_epoch,
          p_current.revision,p_current.target_sha256,p_current.verified_at)
        AND prior.verified_at IS NULL
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_authority(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp
SET TimeZone='UTC' SET DateStyle='ISO, MDY' AS $$
    SELECT jsonb_build_object('organization_id',p_org,'booking_id',p_booking)
      || coalesce((
        SELECT jsonb_build_object('calendar',jsonb_build_object(
            'receipt_id',d.receipt_id,'approved_at',d.approved_at,'valid_until',d.valid_until,'revoked_at',d.revoked_at,
            'decision_sha256',c24_private.booking_dependency_digest(to_jsonb(d)))
            || c24_private.booking_calendar_replay_proof(d))
        FROM c24_private.booking_calendar_dispositions d
        WHERE d.organization_id=p_org AND d.booking_id=p_booking
            AND NOT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions successor
                WHERE successor.organization_id=d.organization_id AND successor.supersedes_receipt_id=d.receipt_id)
      ),'{}'::jsonb)
      || coalesce((
        SELECT jsonb_build_object('stripe_deposit',jsonb_build_object(
            'receipt_id',e.receipt_id,'approval_id',d.approval_id,'approved_at',d.approved_at,
            'valid_until',d.valid_until,'revoked_at',d.revoked_at,
            'decision_sha256',c24_private.booking_dependency_digest(to_jsonb(d)),
            'fact_sha256',c24_private.booking_dependency_digest(jsonb_build_array(to_jsonb(e),to_jsonb(s)))))
        FROM c24_private.booking_stripe_deposit_evidence e
        JOIN public.processed_stripe_events s
          ON s.organization_id=e.organization_id AND s.event_id=e.event_id
        JOIN c24_private.booking_stripe_deposit_dispositions d
          ON (d.organization_id,d.booking_id,d.receipt_id)=(e.organization_id,e.booking_id,e.receipt_id)
        WHERE e.organization_id=p_org AND e.booking_id=p_booking
        ORDER BY d.approved_at DESC,d.approval_id DESC LIMIT 1
      ),'{}'::jsonb)
$$;
REVOKE ALL ON FUNCTION public.ordinary_booking_dependency_authority(uuid,uuid)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION c24_private.booking_dependency_replay_quarantine()
RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
    SELECT current_user=session_user AND current_setting('transaction_isolation')='read committed'
        AND current_user=pg_get_userbyid((SELECT relowner FROM pg_class
            WHERE oid='public.ordinary_booking_purge_bindings'::regclass))
        AND EXISTS(SELECT FROM pg_database d WHERE d.datname=current_database()
            AND d.datname ~ '^melpis_(restore_drill_[0-9a-f]{16,32}|c24_restore_dst_[0-9a-f]{12})$'
            AND current_user=pg_get_userbyid(d.datdba)
            AND NOT EXISTS(SELECT FROM aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
                WHERE a.privilege_type='CONNECT' AND a.grantee<>d.datdba)
            AND NOT EXISTS(SELECT FROM pg_stat_activity a WHERE a.datid=d.oid
                AND a.backend_type='client backend' AND a.pid<>pg_backend_pid()))
$$;

CREATE OR REPLACE FUNCTION c24_private.booking_dependency_replay_held(
    p_org uuid,p_booking uuid,p_plan jsonb,p_scope_id uuid
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
    SELECT EXISTS(SELECT FROM public.gdpr_retention_holds h
        WHERE h.organization_id=p_org
          AND (h.scope='organization'
            OR (h.scope='subject' AND h.scope_id::text=p_plan->>'subject_id')
            OR (h.scope='conversation' AND h.scope_id::text=p_plan->>'conversation_id')
            OR (h.scope='record' AND h.scope_id IN (p_booking,p_scope_id)))
          AND NOT EXISTS(SELECT FROM public.gdpr_retention_hold_events released
            WHERE released.organization_id=h.organization_id AND released.hold_id=h.hold_id
              AND released.kind='released'))
$$;

-- A committed source retention purge leaves the original provider facts
-- available for review while its older encrypted images are recoverable.
-- A new decision must target that exact retained fact and replace only the
-- latest expired or revoked decision. No booking or queue is recreated.
CREATE OR REPLACE FUNCTION public.ordinary_reauthorize_purged_booking_dependency(
    p_org uuid,p_booking uuid,p_expected_checkpoint text,p_provider text,
    p_expected_decision text,p_expected_fact text,p_new_id uuid,p_reference text,p_valid_until timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE binding public.ordinary_booking_purge_bindings%ROWTYPE;
    c c24_private.booking_calendar_dispositions%ROWTYPE;
    d c24_private.booking_stripe_deposit_dispositions%ROWTYPE;
    snapshot jsonb; dependency jsonb; decided_at timestamptz;
BEGIN
    IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
        WHERE oid='public.ordinary_booking_purge_bindings'::regclass)) OR current_user<>session_user THEN
        RAISE EXCEPTION 'Purged booking dependency reauthorization requires the lifecycle owner' USING ERRCODE='42501';
    END IF;
    IF current_setting('transaction_isolation')<>'read committed'
        OR current_database() ~ '^melpis_(restore_drill_[0-9a-f]{16,32}|c24_restore_dst_[0-9a-f]{12})$'
        OR p_provider IS NULL OR p_provider NOT IN ('calendar','stripe_deposit')
        OR p_new_id IS NULL OR p_reference IS NULL OR p_reference !~ '^[A-Za-z0-9_./:-]{1,200}$'
        OR p_valid_until IS NULL OR NOT isfinite(p_valid_until) THEN RETURN false; END IF;
    PERFORM 1 FROM public.organizations WHERE id=p_org FOR NO KEY UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_org::text,606));
    decided_at:=clock_timestamp();
    SELECT * INTO binding FROM public.ordinary_booking_purge_bindings
        WHERE organization_id=p_org AND booking_id=p_booking;
    IF NOT FOUND OR binding.checkpoint_sha256 IS DISTINCT FROM p_expected_checkpoint
        OR binding.plan->>'kind' IS DISTINCT FROM 'ordinary_managed_booking_linked_candidate_v1'
        OR NOT coalesce(binding.plan->'dependencies' ? p_provider,false)
        OR NOT public.ordinary_verify_booking_retention_purge(p_org,p_booking,binding.plan)
        OR EXISTS(SELECT FROM c24_private.booking_dependency_replay_bindings
            WHERE organization_id=p_org AND booking_id=p_booking)
        OR p_valid_until<=decided_at
        OR c24_private.booking_dependency_replay_held(p_org,p_booking,binding.plan,p_new_id)
        OR NOT EXISTS(SELECT FROM (
            SELECT * FROM public.gdpr_policies p WHERE p.organization_id=p_org
              AND p.category='completed_bookings_and_stays' AND p.approved_at<=decided_at
            ORDER BY approved_at DESC,version DESC LIMIT 1
        ) p WHERE p.version=binding.plan->>'policy_version' AND p.valid_until>decided_at
            AND p.erasure_allowed AND NOT p.legal_hold AND p.retention_days IS NULL
            AND p.retention_calendar_months BETWEEN 1 AND 12)
        THEN RETURN false; END IF;
    snapshot:=public.ordinary_booking_dependency_authority(p_org,p_booking)->p_provider;
    dependency:=binding.plan->'dependencies'->p_provider;
    IF snapshot IS NULL OR p_expected_decision IS NULL OR p_expected_fact IS NULL
        OR snapshot->>'decision_sha256' IS DISTINCT FROM p_expected_decision
        OR (snapshot->>'approved_at')::timestamptz>=decided_at
        OR (snapshot->>'revoked_at' IS NULL AND (snapshot->>'valid_until')::timestamptz>decided_at)
        THEN RETURN false; END IF;

    IF p_provider='calendar' THEN
        SELECT * INTO c FROM c24_private.booking_calendar_dispositions
            WHERE organization_id=p_org AND booking_id=p_booking AND receipt_id::text=snapshot->>'receipt_id';
        IF NOT FOUND OR c.verified_at IS NULL
            OR snapshot->>'verification_sha256' IS DISTINCT FROM p_expected_fact
            OR NOT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions prior
                WHERE prior.organization_id=p_org AND prior.booking_id=p_booking
                    AND prior.receipt_id::text=dependency->>'receipt_id'
                    AND (prior.sync_id,prior.connection_epoch,prior.revision,prior.target_sha256,prior.verified_at)
                        =(c.sync_id,c.connection_epoch,c.revision,c.target_sha256,c.verified_at))
            OR EXISTS(SELECT FROM c24_private.booking_calendar_dispositions h WHERE h.organization_id=p_org
                AND (h.receipt_id=p_new_id OR (h.booking_id=p_booking
                    AND c24_private.booking_dependency_replay_held(p_org,p_booking,binding.plan,h.receipt_id))))
            THEN RETURN false; END IF;
        INSERT INTO c24_private.booking_calendar_dispositions(
            organization_id,booking_id,receipt_id,sync_id,connection_epoch,revision,target_sha256,
            reference,approved_at,valid_until,verified_at,supersedes_receipt_id)
        VALUES(p_org,p_booking,p_new_id,c.sync_id,c.connection_epoch,c.revision,c.target_sha256,
            p_reference,decided_at,p_valid_until,c.verified_at,c.receipt_id);
    ELSE
        SELECT * INTO d FROM c24_private.booking_stripe_deposit_dispositions
            WHERE organization_id=p_org AND booking_id=p_booking
                AND receipt_id::text=snapshot->>'receipt_id' AND approval_id::text=snapshot->>'approval_id';
        IF NOT FOUND OR snapshot->>'fact_sha256' IS DISTINCT FROM p_expected_fact
            OR d.receipt_id::text IS DISTINCT FROM dependency->>'receipt_id'
            OR c24_private.booking_dependency_replay_held(p_org,p_booking,binding.plan,d.receipt_id)
            OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_dispositions h WHERE h.organization_id=p_org
                AND (h.approval_id=p_new_id OR ((h.booking_id,h.receipt_id)=(p_booking,d.receipt_id)
                    AND c24_private.booking_dependency_replay_held(p_org,p_booking,binding.plan,h.approval_id))))
            THEN RETURN false; END IF;
        INSERT INTO c24_private.booking_stripe_deposit_dispositions(
            organization_id,booking_id,receipt_id,approval_id,reference,approved_at,valid_until)
        VALUES(p_org,p_booking,d.receipt_id,p_new_id,p_reference,decided_at,p_valid_until);
    END IF;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_reauthorize_purged_booking_dependency(uuid,uuid,text,text,text,text,uuid,text,timestamptz)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- Reuse the original terminal provider fact in a historical clone only.
-- The current decision is authenticated by the application before this call.
-- A newer or different local decision, a hold, or any changed fact blocks.
CREATE OR REPLACE FUNCTION c24_private.booking_dependency_replay_plan(p_org uuid,p_booking uuid,p_plan jsonb,p_authority jsonb)
RETURNS jsonb LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp
SET TimeZone='UTC' SET DateStyle='ISO, MDY' AS $$
DECLARE deps jsonb:=p_plan->'dependencies'; calendar jsonb:=p_authority->'calendar';
    stripe jsonb:=p_authority->'stripe_deposit'; local_authority jsonb;
    b public.bookings%ROWTYPE; q public.external_booking_sync%ROWTYPE;
    d c24_private.booking_calendar_dispositions%ROWTYPE;
    f c24_private.booking_stripe_deposit_evidence%ROWTYPE;
    ledger_digest text; replay_plan jsonb:='{}'::jsonb; already_applied boolean;
    decision jsonb; scope_id uuid;
BEGIN
    IF NOT c24_private.booking_dependency_replay_quarantine()
        OR p_authority->>'organization_id' IS DISTINCT FROM p_org::text
        OR p_authority->>'booking_id' IS DISTINCT FROM p_booking::text
        OR jsonb_typeof(deps) IS DISTINCT FROM 'object' OR deps='{}'::jsonb
        OR (deps ? 'calendar') IS DISTINCT FROM (calendar IS NOT NULL)
        OR (deps ? 'stripe_deposit') IS DISTINCT FROM (stripe IS NOT NULL)
        OR NOT pg_try_advisory_xact_lock(hashtextextended(p_org::text,606)) THEN RETURN NULL; END IF;
    FOR decision IN SELECT value FROM jsonb_each(p_authority - 'organization_id' - 'booking_id') LOOP
        scope_id:=coalesce(decision->>'approval_id',decision->>'receipt_id')::uuid;
        IF NOT coalesce((decision->>'approved_at')::timestamptz<=clock_timestamp()
            AND (decision->>'valid_until')::timestamptz>clock_timestamp(),false)
            OR decision->'revoked_at' IS DISTINCT FROM 'null'::jsonb
            OR c24_private.booking_dependency_replay_held(p_org,p_booking,p_plan,scope_id) THEN RETURN NULL; END IF;
    END LOOP;
    SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking;
    already_applied:=NOT FOUND AND EXISTS(SELECT FROM public.ordinary_booking_purge_bindings x
        WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.plan=p_plan);
    IF NOT already_applied AND (b.id IS NULL OR b.calendar_confirm_pending OR b.reminder_status<>'none'
        OR b.reminder_sent_at IS NOT NULL OR b.reminder_responded_at IS NOT NULL) THEN RETURN NULL; END IF;
    local_authority:=public.ordinary_booking_dependency_authority(p_org,p_booking);

    IF calendar IS NOT NULL THEN
        IF already_applied THEN
            SELECT disposition.* INTO d FROM c24_private.booking_calendar_dispositions disposition
            WHERE disposition.organization_id=p_org AND disposition.booking_id=p_booking
              AND disposition.receipt_id=coalesce(
                (SELECT r.calendar_receipt_id FROM c24_private.booking_dependency_replay_bindings r
                    WHERE r.organization_id=p_org AND r.booking_id=p_booking),
                (deps#>>'{calendar,receipt_id}')::uuid);
        ELSE
            SELECT * INTO q FROM public.external_booking_sync
            WHERE organization_id=p_org AND internal_booking_id=p_booking;
            IF NOT FOUND OR q.provider IS DISTINCT FROM 'google' OR q.calendar_action IS DISTINCT FROM 'delete'
                OR q.sync_status<>'succeeded' OR q.calendar_dispatch_state<>'verified'
                OR q.calendar_lease_token IS NOT NULL OR q.external_booking_id IS NOT NULL
                OR q.calendar_event_etag IS NOT NULL OR b.google_event_id IS NOT NULL
                OR (SELECT count(*) FROM public.external_booking_sync
                    WHERE organization_id=p_org AND internal_booking_id=p_booking)<>1 THEN RETURN NULL; END IF;
            SELECT * INTO d FROM c24_private.booking_calendar_dispositions
            WHERE organization_id=p_org AND booking_id=p_booking
                AND sync_id=q.id AND receipt_id=q.calendar_retention_id;
            IF NOT FOUND OR q.calendar_verified_at IS NULL OR q.calendar_verified_at<d.verified_at
                OR (d.revision,d.connection_epoch) IS DISTINCT FROM (q.calendar_applied_revision,q.calendar_connection_epoch)
                OR (d.revision,d.revision) IS DISTINCT FROM (b.calendar_revision,q.calendar_desired_revision)
                OR d.target_sha256 IS DISTINCT FROM
                    c24_private.booking_calendar_target(p_org,p_booking,q.calendar_id,q.calendar_connection_epoch)
                THEN RETURN NULL; END IF;
        END IF;
        IF d.receipt_id IS NULL OR d.verified_at IS NULL
            OR (d.target_sha256,d.revision::text,d.connection_epoch::text)
                IS DISTINCT FROM (deps#>>'{calendar,target_sha256}',deps#>>'{calendar,revision}',deps#>>'{calendar,epoch}')
            OR c24_private.booking_calendar_replay_proof(d) IS DISTINCT FROM
                (calendar - 'receipt_id' - 'approved_at' - 'valid_until' - 'revoked_at' - 'decision_sha256')
            OR local_authority#>>'{calendar,receipt_id}' IS DISTINCT FROM d.receipt_id::text
            OR (local_authority->'calendar' IS DISTINCT FROM calendar
                AND ((local_authority#>>'{calendar,approved_at}')::timestamptz >= (calendar->>'approved_at')::timestamptz
                    OR local_authority#>>'{calendar,receipt_id}'=calendar->>'receipt_id'))
            OR EXISTS(SELECT FROM c24_private.booking_calendar_dispositions h
                WHERE h.organization_id=p_org AND h.booking_id=p_booking
                  AND c24_private.booking_dependency_replay_held(p_org,p_booking,p_plan,h.receipt_id))
            THEN RETURN NULL; END IF;
        replay_plan:=jsonb_build_object('calendar',jsonb_build_object('receipt_id',d.receipt_id,
            'target_sha256',d.target_sha256,'revision',d.revision,'epoch',d.connection_epoch));
    ELSIF b.google_event_id IS NOT NULL OR local_authority ? 'calendar' OR EXISTS(
        SELECT FROM public.external_booking_sync WHERE organization_id=p_org AND internal_booking_id=p_booking
    ) THEN RETURN NULL; END IF;

    IF stripe IS NOT NULL THEN
        SELECT * INTO f FROM c24_private.booking_stripe_deposit_evidence
            WHERE organization_id=p_org AND booking_id=p_booking;
        IF NOT FOUND OR f.receipt_id::text IS DISTINCT FROM stripe->>'receipt_id'
            OR f.receipt_id::text IS DISTINCT FROM deps#>>'{stripe_deposit,receipt_id}'
            OR (NOT already_applied AND (b.payment_status<>'paid'
                OR (b.deposit_session_id,b.deposit_amount_minor,b.deposit_currency)
                    IS DISTINCT FROM (f.session_id,f.amount_minor,f.currency)))
            OR c24_private.booking_dependency_replay_held(p_org,p_booking,p_plan,f.receipt_id)
            OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_dispositions h
                WHERE h.organization_id=p_org AND h.booking_id=p_booking AND h.receipt_id=f.receipt_id
                  AND c24_private.booking_dependency_replay_held(p_org,p_booking,p_plan,h.approval_id))
            OR (local_authority->'stripe_deposit' IS DISTINCT FROM stripe
                AND ((local_authority#>>'{stripe_deposit,approved_at}')::timestamptz >= (stripe->>'approved_at')::timestamptz
                    OR local_authority#>>'{stripe_deposit,approval_id}'=stripe->>'approval_id'))
            THEN RETURN NULL; END IF;
        SELECT c24_private.booking_dependency_digest(jsonb_build_array(to_jsonb(f),to_jsonb(s)))
          INTO ledger_digest FROM public.processed_stripe_events s
          WHERE s.organization_id=p_org AND s.event_id=f.event_id;
        IF ledger_digest IS DISTINCT FROM stripe->>'fact_sha256' THEN RETURN NULL; END IF;
        replay_plan:=replay_plan||jsonb_build_object('stripe_deposit',jsonb_build_object('receipt_id',f.receipt_id));
    ELSIF b.richiede_deposito OR b.payment_status<>'none' OR b.payment_link<>'' OR b.payment_link_created_at IS NOT NULL
        OR b.deposit_session_id IS NOT NULL OR b.deposit_amount_minor IS NOT NULL OR b.deposit_currency IS NOT NULL
        OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence
            WHERE organization_id=p_org AND booking_id=p_booking) THEN RETURN NULL; END IF;
    RETURN replay_plan;
END $$;

-- SQL118 still owns A1 and runs unchanged. The wrappers scope its existing
-- dependency hooks to one authenticated, isolated backup operation.
CREATE OR REPLACE FUNCTION c24_private.booking_dependency_replay_context(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
    SELECT CASE WHEN c24_private.booking_dependency_replay_quarantine()
        AND context->>'organization_id'=p_org::text AND context->>'booking_id'=p_booking::text
        THEN context->'dependencies' END
    FROM (SELECT nullif(current_setting('melpis.booking_dependency_replay',true),'')::jsonb AS context) state
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_preimage(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
 SELECT CASE WHEN dependencies IS NULL THEN NULL WHEN dependencies='{}'::jsonb THEN dependencies
    ELSE jsonb_build_object(
       'dependency_sha256',encode(sha256(convert_to(jsonb_build_array(
          dependencies,
          (SELECT jsonb_build_array(b.google_event_id,b.calendar_confirm_pending,b.calendar_revision,
             b.richiede_deposito,b.payment_status,b.deposit_session_id,b.deposit_amount_minor,b.deposit_currency,
             b.reminder_status,b.reminder_sent_at,b.reminder_responded_at)
           FROM public.bookings b WHERE b.organization_id=p_org AND b.id=p_booking),
          (SELECT jsonb_agg(jsonb_build_array(s.id,s.provider,s.external_booking_id,s.sync_status,
             s.calendar_action,s.calendar_desired_revision,s.calendar_applied_revision,s.calendar_dispatch_state,
             s.calendar_connection_epoch,s.calendar_retention_id,s.calendar_id,s.calendar_lease_token)
             ORDER BY s.id) FROM public.external_booking_sync s
              WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking)
       )::text,'UTF8')),'hex')) END
   FROM (SELECT coalesce(c24_private.booking_dependency_replay_context(p_org,p_booking),
       public.ordinary_booking_dependency_plan(p_org,p_booking)) AS dependencies) scoped
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_cleanup(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE dependencies jsonb:=p_plan->'dependencies';
    historical jsonb:=c24_private.booking_dependency_replay_context(p_org,p_booking);
BEGIN
    IF NOT EXISTS(SELECT FROM public.ordinary_booking_purge_bindings x
        WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.plan=p_plan
          AND x.bound_transaction_id=txid_current() AND x.bound_backend_pid=pg_backend_pid())
        OR dependencies IS NULL THEN RETURN false; END IF;
    IF historical IS NULL THEN
        IF public.ordinary_booking_dependency_plan(p_org,p_booking) IS DISTINCT FROM dependencies THEN RETURN false; END IF;
    ELSE
        dependencies:=historical;
        INSERT INTO c24_private.booking_dependency_replay_bindings(
            organization_id,booking_id,calendar_receipt_id,stripe_receipt_id)
        VALUES(p_org,p_booking,(historical#>>'{calendar,receipt_id}')::uuid,
            (historical#>>'{stripe_deposit,receipt_id}')::uuid);
    END IF;
    IF dependencies ? 'calendar' THEN
        DELETE FROM public.external_booking_sync s WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking
          AND s.provider='google' AND s.calendar_retention_id=(dependencies#>>'{calendar,receipt_id}')::uuid;
        IF NOT FOUND THEN RETURN false; END IF;
    END IF;
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_verify(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_typeof(p_plan->'dependencies')='object'
    AND NOT EXISTS(SELECT FROM public.external_booking_sync x WHERE x.organization_id=p_org AND x.internal_booking_id=p_booking)
    AND (NOT (p_plan->'dependencies' ? 'calendar') OR EXISTS(
        SELECT FROM c24_private.booking_calendar_dispositions d WHERE d.organization_id=p_org AND d.booking_id=p_booking
         AND d.receipt_id::text=coalesce(
            (SELECT r.calendar_receipt_id::text FROM c24_private.booking_dependency_replay_bindings r
                WHERE r.organization_id=p_org AND r.booking_id=p_booking),
            p_plan#>>'{dependencies,calendar,receipt_id}')
         AND d.target_sha256=p_plan#>>'{dependencies,calendar,target_sha256}'
         AND d.revision::text=p_plan#>>'{dependencies,calendar,revision}'
         AND d.connection_epoch::text=p_plan#>>'{dependencies,calendar,epoch}'
         AND d.verified_at IS NOT NULL))
    AND (NOT (p_plan->'dependencies' ? 'stripe_deposit') OR EXISTS(
        SELECT FROM c24_private.booking_stripe_deposit_evidence e JOIN public.processed_stripe_events s
          ON s.organization_id=e.organization_id AND s.event_id=e.event_id
         WHERE e.organization_id=p_org AND e.booking_id=p_booking
           AND e.receipt_id::text=p_plan#>>'{dependencies,stripe_deposit,receipt_id}'))
$$;

-- PostgreSQL checks SET privilege when CREATE FUNCTION stores a custom
-- parameter. A managed migration owner can set it locally at execution time.
-- Clear caller state before verifying authority and restore it on normal exit.
-- The exception block rolls back the local setting along with any writes.
CREATE OR REPLACE FUNCTION public.ordinary_linked_booking_backup_preimage(p_org uuid,p_booking uuid,p_plan jsonb,p_authority jsonb)
RETURNS text LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    prior_context text:=coalesce(current_setting('melpis.booking_dependency_replay',true),'');
    historical jsonb;
    preimage text;
BEGIN
    PERFORM set_config('melpis.booking_dependency_replay','',true);
    historical:=c24_private.booking_dependency_replay_plan(p_org,p_booking,p_plan,p_authority);
    IF historical IS NOT NULL THEN
        PERFORM set_config('melpis.booking_dependency_replay',
            jsonb_build_object('organization_id',p_org,'booking_id',p_booking,'dependencies',historical)::text,true);
        preimage:=public.ordinary_linked_booking_preimage(p_org,p_booking,p_plan);
    END IF;
    PERFORM set_config('melpis.booking_dependency_replay',prior_context,true);
    RETURN preimage;
EXCEPTION WHEN OTHERS THEN
    RAISE;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_linked_booking_backup_preimage(uuid,uuid,jsonb,jsonb)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION public.ordinary_apply_linked_booking_backup_retention(
    p_org uuid,p_booking uuid,p_plan jsonb,p_checkpoint_sha256 text,p_sequence bigint,p_inventory_sha256 text,
    p_backup_id text,p_authority jsonb
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    prior_context text:=coalesce(current_setting('melpis.booking_dependency_replay',true),'');
    historical jsonb;
    applied boolean:=false;
BEGIN
    IF p_backup_id IS NULL THEN RETURN false; END IF;
    PERFORM set_config('melpis.booking_dependency_replay','',true);
    historical:=c24_private.booking_dependency_replay_plan(p_org,p_booking,p_plan,p_authority);
    IF historical IS NOT NULL THEN
        PERFORM set_config('melpis.booking_dependency_replay',
            jsonb_build_object('organization_id',p_org,'booking_id',p_booking,'dependencies',historical)::text,true);
        applied:=public.ordinary_apply_linked_booking_retention(
            p_org,p_booking,p_plan,p_checkpoint_sha256,p_sequence,p_inventory_sha256,p_backup_id);
    END IF;
    PERFORM set_config('melpis.booking_dependency_replay',prior_context,true);
    RETURN applied;
EXCEPTION WHEN OTHERS THEN
    RAISE;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_apply_linked_booking_backup_retention(uuid,uuid,jsonb,text,bigint,text,text,jsonb)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION public.ordinary_calendar_retention_marker() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE expected uuid;
BEGIN
    IF TG_OP='DELETE' THEN
        IF OLD.calendar_retention_id IS NOT NULL AND NOT EXISTS(
            SELECT FROM public.ordinary_booking_purge_bindings b
            WHERE b.organization_id=OLD.organization_id AND b.booking_id=OLD.internal_booking_id
                AND b.bound_transaction_id=txid_current() AND b.bound_backend_pid=pg_backend_pid()
                AND (b.plan#>>'{dependencies,calendar,receipt_id}'=OLD.calendar_retention_id::text
                    OR (c24_private.booking_dependency_replay_context(OLD.organization_id,OLD.internal_booking_id)
                            #>>'{calendar,receipt_id}'=OLD.calendar_retention_id::text
                        AND EXISTS(SELECT FROM c24_private.booking_dependency_replay_bindings r
                            WHERE r.organization_id=OLD.organization_id AND r.booking_id=OLD.internal_booking_id
                              AND r.calendar_receipt_id=OLD.calendar_retention_id)))
        ) THEN
            RAISE EXCEPTION 'Calendar retention authorization cannot be detached' USING ERRCODE='42501';
        END IF;
        RETURN OLD;
    END IF;
    SELECT d.receipt_id INTO expected FROM c24_private.booking_calendar_dispositions d
      WHERE d.organization_id=NEW.organization_id AND d.booking_id=NEW.internal_booking_id
        AND NOT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions replacement
                       WHERE replacement.organization_id=d.organization_id
                         AND replacement.supersedes_receipt_id=d.receipt_id);
    IF expected IS NOT NULL AND NOT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions d
        WHERE d.organization_id=NEW.organization_id AND d.booking_id=NEW.internal_booking_id
          AND d.sync_id=NEW.id AND d.receipt_id=expected) THEN
        RAISE EXCEPTION 'Calendar retention authorization cannot be detached' USING ERRCODE='42501';
    END IF;
    IF NEW.calendar_retention_id IS DISTINCT FROM expected
        OR (TG_OP='UPDATE' AND OLD.calendar_retention_id IS NOT NULL
            AND ((NEW.organization_id,NEW.id,NEW.internal_booking_id)
                   IS DISTINCT FROM (OLD.organization_id,OLD.id,OLD.internal_booking_id)
                 OR (NEW.calendar_retention_id IS DISTINCT FROM OLD.calendar_retention_id
                    AND NOT EXISTS(SELECT FROM c24_private.booking_calendar_dispositions replacement
                        WHERE replacement.organization_id=OLD.organization_id AND replacement.sync_id=OLD.id
                          AND replacement.booking_id=OLD.internal_booking_id
                          AND replacement.receipt_id=NEW.calendar_retention_id
                          AND replacement.supersedes_receipt_id=OLD.calendar_retention_id)))) THEN
        RAISE EXCEPTION 'Calendar retention authorization cannot be detached' USING ERRCODE='42501';
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_calendar_retention_marker() FROM PUBLIC,anon,authenticated,service_role;
REVOKE ALL ON FUNCTION c24_private.booking_dependency_digest(jsonb),
    c24_private.booking_calendar_replay_proof(c24_private.booking_calendar_dispositions),
    c24_private.booking_dependency_replay_quarantine(),
    c24_private.booking_dependency_replay_held(uuid,uuid,jsonb,uuid),
    c24_private.booking_dependency_replay_plan(uuid,uuid,jsonb,jsonb),
    c24_private.booking_dependency_replay_context(uuid,uuid)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

RESET lock_timeout;
RESET statement_timeout;
