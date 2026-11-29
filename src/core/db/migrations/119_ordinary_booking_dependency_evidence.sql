SET lock_timeout = '5s';
SET statement_timeout = '5min';

ALTER TABLE public.external_booking_sync ADD COLUMN IF NOT EXISTS calendar_retention_id uuid;

-- Preserve only verified deposit facts independently of the booking. No
-- migration backfill, policy seed, provider dispatch or data removal.
CREATE TABLE IF NOT EXISTS c24_private.booking_stripe_deposit_evidence (
    organization_id uuid NOT NULL REFERENCES public.organizations(id),
    booking_id uuid NOT NULL,
    receipt_id uuid NOT NULL DEFAULT gen_random_uuid(),
    event_id text NOT NULL CHECK (octet_length(event_id) BETWEEN 1 AND 255),
    session_id text NOT NULL CHECK (octet_length(session_id) BETWEEN 1 AND 255),
    payment_intent_id text CHECK (payment_intent_id IS NULL OR octet_length(payment_intent_id) BETWEEN 1 AND 255),
    amount_minor bigint NOT NULL CHECK (amount_minor > 0),
    currency text NOT NULL CHECK (currency ~ '^[a-z]{3}$'),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (organization_id,booking_id),
    UNIQUE (organization_id,booking_id,receipt_id),
    UNIQUE (organization_id,session_id),
    FOREIGN KEY (event_id,organization_id)
        REFERENCES public.processed_stripe_events(event_id,organization_id) ON DELETE RESTRICT
);

-- An owner-reviewed accounting disposition is scoped to the precise receipt.
-- It permits the booking content lifecycle, never expiry of retained facts.
CREATE TABLE IF NOT EXISTS c24_private.booking_stripe_deposit_dispositions (
    organization_id uuid NOT NULL,
    booking_id uuid NOT NULL,
    receipt_id uuid NOT NULL,
    approval_id uuid NOT NULL DEFAULT gen_random_uuid(),
    reference text NOT NULL CHECK (reference ~ '^[A-Za-z0-9_./:-]{1,200}$'),
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    valid_until timestamptz NOT NULL CHECK (isfinite(valid_until) AND valid_until > approved_at),
    revoked_at timestamptz CHECK (revoked_at IS NULL OR revoked_at >= approved_at),
    PRIMARY KEY (organization_id,booking_id,receipt_id,approval_id),
    FOREIGN KEY (organization_id,booking_id,receipt_id)
        REFERENCES c24_private.booking_stripe_deposit_evidence(organization_id,booking_id,receipt_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS booking_stripe_deposit_disposition_history
    ON c24_private.booking_stripe_deposit_dispositions
    (organization_id,booking_id,receipt_id,approved_at DESC,approval_id DESC);

-- The operation is an exact, owner-authorized disposition for an already
-- verified external copy. It shares the existing Calendar writer and fence.
CREATE TABLE IF NOT EXISTS c24_private.booking_calendar_dispositions (
    organization_id uuid NOT NULL REFERENCES public.organizations(id),
    booking_id uuid NOT NULL,
    receipt_id uuid NOT NULL,
    sync_id uuid NOT NULL,
    connection_epoch uuid NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    target_sha256 text NOT NULL CHECK (target_sha256 ~ '^[0-9a-f]{64}$'),
    reference text NOT NULL CHECK (reference ~ '^[A-Za-z0-9_./:-]{1,200}$'),
    approved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    valid_until timestamptz NOT NULL CHECK (isfinite(valid_until) AND valid_until > approved_at),
    revoked_at timestamptz CHECK (revoked_at IS NULL OR revoked_at >= approved_at),
    verified_at timestamptz,
    supersedes_receipt_id uuid,
    PRIMARY KEY (organization_id,receipt_id),
    UNIQUE (organization_id,booking_id,sync_id,receipt_id),
    UNIQUE (organization_id,supersedes_receipt_id),
    FOREIGN KEY (organization_id,booking_id,sync_id,supersedes_receipt_id)
        REFERENCES c24_private.booking_calendar_dispositions(organization_id,booking_id,sync_id,receipt_id)
        ON DELETE RESTRICT,
    CHECK (supersedes_receipt_id IS DISTINCT FROM receipt_id),
    CHECK (verified_at IS NULL OR verified_at >= approved_at OR supersedes_receipt_id IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS booking_calendar_initial_booking_scope
    ON c24_private.booking_calendar_dispositions(organization_id,booking_id) WHERE supersedes_receipt_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS booking_calendar_initial_sync_scope
    ON c24_private.booking_calendar_dispositions(organization_id,sync_id) WHERE supersedes_receipt_id IS NULL;

ALTER TABLE c24_private.booking_stripe_deposit_evidence ENABLE ROW LEVEL SECURITY;
ALTER TABLE c24_private.booking_stripe_deposit_dispositions ENABLE ROW LEVEL SECURITY;
ALTER TABLE c24_private.booking_calendar_dispositions ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON c24_private.booking_stripe_deposit_evidence,
    c24_private.booking_stripe_deposit_dispositions,c24_private.booking_calendar_dispositions
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

CREATE OR REPLACE FUNCTION c24_private.booking_dependency_fence() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$
BEGIN
    IF TG_OP='UPDATE' AND TG_TABLE_NAME='booking_calendar_dispositions'
        AND (to_jsonb(NEW) - 'verified_at')=(to_jsonb(OLD) - 'verified_at') THEN
        -- The Calendar worker already holds the shared tenant fence.
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(NEW.organization_id::text,606));
    IF TG_OP='INSERT' AND TG_TABLE_NAME='booking_calendar_dispositions' THEN
        IF NEW.verified_at IS NOT NULL AND NOT EXISTS(
            SELECT FROM c24_private.booking_calendar_dispositions prior
            WHERE prior.organization_id=NEW.organization_id AND prior.booking_id=NEW.booking_id
              AND prior.sync_id=NEW.sync_id AND prior.receipt_id=NEW.supersedes_receipt_id
              AND (prior.connection_epoch,prior.revision,prior.target_sha256,prior.verified_at)
                  =(NEW.connection_epoch,NEW.revision,NEW.target_sha256,NEW.verified_at)
              AND prior.approved_at<=NEW.approved_at
        ) THEN
            RAISE EXCEPTION 'Calendar reapproval must reuse the exact prior verification' USING ERRCODE='42501';
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION c24_private.booking_dependency_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog,public AS $$
DECLARE empty_relation boolean;
BEGIN
    IF TG_OP='TRUNCATE' AND current_user=pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid=TG_RELID)) THEN
        EXECUTE format('SELECT NOT EXISTS(SELECT FROM %I.%I)',TG_TABLE_SCHEMA,TG_TABLE_NAME) INTO empty_relation;
        IF empty_relation THEN RETURN NULL; END IF;
    END IF;
    IF TG_OP='UPDATE' AND TG_TABLE_NAME <> 'booking_stripe_deposit_evidence'
        AND (to_jsonb(NEW) - 'revoked_at' - 'verified_at')
             = (to_jsonb(OLD) - 'revoked_at' - 'verified_at')
        AND ((to_jsonb(OLD)->>'revoked_at') IS NULL OR
             (to_jsonb(NEW)->>'revoked_at')=(to_jsonb(OLD)->>'revoked_at'))
        AND ((to_jsonb(OLD)->>'verified_at') IS NULL OR
             (to_jsonb(NEW)->>'verified_at')=(to_jsonb(OLD)->>'verified_at')) THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'Booking dependency evidence is immutable' USING ERRCODE='42501';
END $$;

DO $guards$
DECLARE relation text;
BEGIN
    FOREACH relation IN ARRAY ARRAY[
        'booking_stripe_deposit_evidence','booking_stripe_deposit_dispositions','booking_calendar_dispositions'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS dependency_immutable ON c24_private.%I', relation);
        EXECUTE format('CREATE TRIGGER dependency_immutable BEFORE UPDATE OR DELETE ON c24_private.%I '
            'FOR EACH ROW EXECUTE FUNCTION c24_private.booking_dependency_immutable()', relation);
        EXECUTE format('DROP TRIGGER IF EXISTS dependency_no_truncate ON c24_private.%I', relation);
        EXECUTE format('CREATE TRIGGER dependency_no_truncate BEFORE TRUNCATE ON c24_private.%I '
            'FOR EACH STATEMENT EXECUTE FUNCTION c24_private.booking_dependency_immutable()', relation);
        IF relation <> 'booking_stripe_deposit_evidence' THEN
            EXECUTE format('DROP TRIGGER IF EXISTS dependency_fence ON c24_private.%I', relation);
            EXECUTE format('CREATE TRIGGER dependency_fence BEFORE INSERT OR UPDATE ON c24_private.%I '
                'FOR EACH ROW EXECUTE FUNCTION c24_private.booking_dependency_fence()', relation);
        END IF;
    END LOOP;
END $guards$;

-- Called only within the existing Stripe webhook transaction, after its
-- deduplicated event and payment state have been written.
CREATE OR REPLACE FUNCTION public.ordinary_record_stripe_deposit(
    p_org uuid,p_booking uuid,p_event text,p_session text,p_intent text
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE b public.bookings%ROWTYPE;
BEGIN
    SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking FOR UPDATE;
    IF NOT FOUND OR b.payment_status <> 'paid' OR b.deposit_session_id IS DISTINCT FROM p_session
        OR b.deposit_amount_minor IS NULL OR b.deposit_currency IS NULL
        OR NOT EXISTS(SELECT FROM public.processed_stripe_events s
                      WHERE s.organization_id=p_org AND s.event_id=p_event
                        AND s.xmin=pg_current_xact_id()::xid)
        OR public.booking_provenance_is_quarantined(p_org,p_booking) THEN
        RETURN false;
    END IF;
    INSERT INTO c24_private.booking_stripe_deposit_evidence
        (organization_id,booking_id,event_id,session_id,payment_intent_id,amount_minor,currency)
    VALUES(p_org,p_booking,p_event,p_session,p_intent,b.deposit_amount_minor,b.deposit_currency)
    ON CONFLICT(organization_id,booking_id) DO NOTHING;
    RETURN EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence s
        WHERE s.organization_id=p_org AND s.booking_id=p_booking AND s.session_id=p_session
          AND s.amount_minor=b.deposit_amount_minor AND s.currency=b.deposit_currency
          AND s.payment_intent_id IS NOT DISTINCT FROM p_intent);
END $$;
REVOKE ALL ON FUNCTION public.ordinary_record_stripe_deposit(uuid,uuid,text,text,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.ordinary_record_stripe_deposit(uuid,uuid,text,text,text) TO service_role;

CREATE OR REPLACE FUNCTION public.ordinary_stripe_deposit_matches(
    p_org uuid,p_booking uuid,p_session text,p_intent text,p_amount bigint,p_currency text
) RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
    SELECT EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence e
        JOIN public.processed_stripe_events s ON s.organization_id=e.organization_id AND s.event_id=e.event_id
        WHERE e.organization_id=p_org AND e.booking_id=p_booking AND e.session_id=p_session
          AND e.payment_intent_id IS NOT DISTINCT FROM p_intent AND e.amount_minor=p_amount AND e.currency=p_currency)
$$;
REVOKE ALL ON FUNCTION public.ordinary_stripe_deposit_matches(uuid,uuid,text,text,bigint,text) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.ordinary_stripe_deposit_matches(uuid,uuid,text,text,bigint,text) TO service_role;

CREATE OR REPLACE FUNCTION c24_private.booking_calendar_target(
    p_org uuid,p_booking uuid,p_calendar text,p_epoch uuid
) RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path=pg_catalog AS $$
    SELECT encode(sha256(convert_to(jsonb_build_array(
        'ordinary-booking-calendar-v1',p_org::text,p_booking::text,p_calendar,p_epoch::text
    )::text,'UTF8')),'hex')
$$;

-- Overlapping holds are conservative, including category-specific or record
-- holds on the disposition itself. The existing tenant fence orders changes.
CREATE OR REPLACE FUNCTION c24_private.booking_dependency_held(
    p_org uuid,p_booking uuid,p_receipt uuid
) RETURNS boolean LANGUAGE sql STABLE SET search_path=pg_catalog,pg_temp AS $$
    SELECT EXISTS(SELECT FROM public.gdpr_retention_holds h
        JOIN public.ordinary_booking_completion_evidence e
          ON e.organization_id=h.organization_id AND e.booking_id=p_booking
        WHERE h.organization_id=p_org
          AND (h.scope='organization' OR (h.scope='subject' AND h.scope_id=e.subject_id)
            OR (h.scope='conversation' AND h.scope_id=e.conversation_id)
            OR (h.scope='record' AND (h.scope_id IN (p_booking,p_receipt) OR EXISTS(
                SELECT FROM c24_private.booking_calendar_dispositions prior
                WHERE prior.organization_id=h.organization_id AND prior.booking_id=p_booking
                  AND prior.receipt_id=h.scope_id))))
          AND NOT EXISTS(SELECT FROM public.gdpr_retention_hold_events released
            WHERE released.organization_id=h.organization_id AND released.hold_id=h.hold_id
              AND released.kind='released'))
$$;

CREATE OR REPLACE FUNCTION public.ordinary_authorize_calendar_retention(
    p_org uuid,p_booking uuid,p_receipt uuid,p_reference text,p_valid_until timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE s public.external_booking_sync%ROWTYPE; b public.bookings%ROWTYPE;
    prior c24_private.booking_calendar_dispositions%ROWTYPE;
    target text; reuse_verification boolean := false;
BEGIN
    IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
        WHERE oid='c24_private.booking_calendar_dispositions'::regclass)) THEN
        RAISE EXCEPTION 'Calendar retention requires the lifecycle owner' USING ERRCODE='42501';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed'
        OR p_receipt IS NULL OR p_valid_until IS NULL OR NOT isfinite(p_valid_until)
        OR p_valid_until <= clock_timestamp() THEN RETURN false; END IF;
    PERFORM 1 FROM public.organizations WHERE id=p_org FOR NO KEY UPDATE;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_org::text,606));
    IF NOT public.ordinary_completed_booking_retention_eligible(p_org,p_booking)
        OR public.booking_provenance_is_quarantined(p_org,p_booking)
        OR c24_private.booking_dependency_held(p_org,p_booking,p_receipt) THEN RETURN false; END IF;
    SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking FOR UPDATE;
    SELECT q.* INTO s FROM public.external_booking_sync q
      WHERE q.organization_id=p_org AND q.internal_booking_id=p_booking AND q.provider='google'
        AND q.calendar_lease_token IS NULL
        AND q.calendar_applied_revision=b.calendar_revision AND q.calendar_desired_revision=b.calendar_revision
      FOR UPDATE OF q;
    IF NOT FOUND THEN RETURN false; END IF;
    target:=c24_private.booking_calendar_target(p_org,p_booking,s.calendar_id,s.calendar_connection_epoch);
    IF s.calendar_retention_id IS NULL THEN
        IF s.sync_status<>'succeeded' OR s.calendar_dispatch_state<>'verified'
            OR s.calendar_action IS NULL OR s.calendar_action NOT IN ('upsert','authoritative')
            OR EXISTS(SELECT FROM c24_private.booking_calendar_dispositions d
                WHERE d.organization_id=p_org AND (d.sync_id=s.id OR d.booking_id=p_booking))
            THEN RETURN false; END IF;
    ELSE
        SELECT * INTO prior FROM c24_private.booking_calendar_dispositions d
          WHERE d.organization_id=p_org AND d.booking_id=p_booking AND d.sync_id=s.id
            AND d.receipt_id=s.calendar_retention_id;
        IF NOT FOUND OR c24_private.booking_dependency_held(p_org,p_booking,prior.receipt_id)
            OR (prior.revoked_at IS NULL AND prior.valid_until>clock_timestamp())
            OR (prior.target_sha256,prior.connection_epoch,prior.revision)
               IS DISTINCT FROM (target,s.calendar_connection_epoch,s.calendar_applied_revision)
            OR s.calendar_action IS DISTINCT FROM 'delete'
            THEN RETURN false; END IF;
        IF prior.verified_at IS NOT NULL THEN
            IF s.sync_status<>'succeeded' OR s.calendar_dispatch_state<>'verified'
                OR s.calendar_verified_at IS NULL OR s.calendar_verified_at<prior.verified_at
                OR s.external_booking_id IS NOT NULL OR s.calendar_event_etag IS NOT NULL
                OR b.google_event_id IS NOT NULL OR b.calendar_confirm_pending
                THEN RETURN false; END IF;
            reuse_verification:=true;
        ELSIF s.sync_status NOT IN ('pending','pending_retry','blocked','failed')
            OR s.calendar_dispatch_state NOT IN ('not_sent','verified')
            THEN RETURN false;
        END IF;
    END IF;
    IF NOT reuse_verification AND (
        NOT EXISTS(SELECT FROM public.google_calendar_credentials c WHERE c.organization_id=p_org
            AND c.connection_epoch=s.calendar_connection_epoch AND c.calendar_id=s.calendar_id
            AND c.connection_status='connected' AND c.sync_enabled)
        OR s.external_booking_id IS DISTINCT FROM encode(sha256(convert_to(
            'melpis-calendar-v1:'||p_org::text||':'||p_booking::text,'UTF8')),'hex')
        OR b.google_event_id IS DISTINCT FROM s.external_booking_id OR s.calendar_event_etag IS NULL
    ) THEN RETURN false; END IF;
    INSERT INTO c24_private.booking_calendar_dispositions(organization_id,booking_id,receipt_id,sync_id,
        connection_epoch,revision,target_sha256,reference,valid_until,supersedes_receipt_id,verified_at)
    VALUES(p_org,p_booking,p_receipt,s.id,s.calendar_connection_epoch,s.calendar_applied_revision,
        target,p_reference,p_valid_until,s.calendar_retention_id,prior.verified_at);
    IF reuse_verification THEN
        -- Renewal changes authority only. Keep the exact verification and
        -- terminal queue state so no provider operation can be dispatched.
        UPDATE public.external_booking_sync SET calendar_retention_id=p_receipt WHERE organization_id=p_org AND id=s.id;
    ELSE
        UPDATE public.external_booking_sync SET calendar_action='delete',calendar_retention_id=p_receipt,
            sync_status='pending',retry_count=0,updated_at=NOW()
          WHERE organization_id=p_org AND id=s.id;
    END IF;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_authorize_calendar_retention(uuid,uuid,uuid,text,timestamptz)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

-- NULL means normal Calendar work. false means a retention-bound queue row
-- must stop. true requires the exact current lease, policy, and target.
CREATE OR REPLACE FUNCTION public.ordinary_calendar_retention_claim(
    p_org uuid,p_sync uuid,p_token uuid,p_fence bigint
) RETURNS boolean LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE d c24_private.booking_calendar_dispositions%ROWTYPE;
BEGIN
    SELECT x.* INTO d FROM c24_private.booking_calendar_dispositions x
      JOIN public.external_booking_sync q ON q.organization_id=x.organization_id AND q.id=x.sync_id
        AND q.calendar_retention_id=x.receipt_id
      WHERE x.organization_id=p_org AND x.sync_id=p_sync;
    IF NOT FOUND THEN RETURN NULL; END IF;
    RETURN d.revoked_at IS NULL AND d.verified_at IS NULL AND d.valid_until>clock_timestamp()
        AND NOT public.booking_provenance_is_quarantined(p_org,d.booking_id)
        AND public.ordinary_completed_booking_retention_eligible(p_org,d.booking_id)
        AND NOT c24_private.booking_dependency_held(p_org,d.booking_id,d.receipt_id)
        AND EXISTS(SELECT FROM public.external_booking_sync q JOIN public.google_calendar_credentials c
            ON c.organization_id=q.organization_id AND c.connection_epoch=q.calendar_connection_epoch
            AND c.calendar_id=q.calendar_id AND c.connection_status='connected' AND c.sync_enabled
          WHERE q.organization_id=p_org AND q.id=p_sync AND q.internal_booking_id=d.booking_id
            AND q.provider='google' AND q.calendar_retention_id=d.receipt_id
            AND q.calendar_action='delete' AND q.calendar_claimed_action='delete'
            AND q.calendar_lease_token=p_token AND q.calendar_fence=p_fence AND q.calendar_lease_until>clock_timestamp()
            AND q.sync_status='processing' AND q.calendar_desired_revision=d.revision
            AND q.calendar_claimed_revision=d.revision AND q.calendar_connection_epoch=d.connection_epoch
            AND c24_private.booking_calendar_target(p_org,d.booking_id,q.calendar_id,d.connection_epoch)=d.target_sha256);
END $$;
REVOKE ALL ON FUNCTION public.ordinary_calendar_retention_claim(uuid,uuid,uuid,bigint) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.ordinary_calendar_retention_claim(uuid,uuid,uuid,bigint) TO service_role;

-- A successful readback under exact live credentials is recorded before the
-- queue finalization in the same transaction. Business cancellations never
-- call this function. The application cannot change the target or authority.
CREATE OR REPLACE FUNCTION public.ordinary_record_calendar_retention(
    p_org uuid,p_sync uuid,p_token uuid,p_fence bigint
) RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    IF public.ordinary_calendar_retention_claim(p_org,p_sync,p_token,p_fence) IS DISTINCT FROM true THEN
        RETURN false;
    END IF;
    UPDATE c24_private.booking_calendar_dispositions SET verified_at=clock_timestamp()
      WHERE organization_id=p_org AND sync_id=p_sync AND verified_at IS NULL
        AND receipt_id=(SELECT q.calendar_retention_id FROM public.external_booking_sync q
                        WHERE q.organization_id=p_org AND q.id=p_sync);
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_record_calendar_retention(uuid,uuid,uuid,bigint) FROM PUBLIC,anon,authenticated;
GRANT EXECUTE ON FUNCTION public.ordinary_record_calendar_retention(uuid,uuid,uuid,bigint) TO service_role;

CREATE OR REPLACE FUNCTION public.ordinary_calendar_retention_marker() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE expected uuid;
BEGIN
    IF TG_OP='DELETE' THEN
        IF OLD.calendar_retention_id IS NOT NULL AND NOT EXISTS(
            SELECT FROM public.ordinary_booking_purge_bindings b
            WHERE b.organization_id=OLD.organization_id AND b.booking_id=OLD.internal_booking_id
                AND b.bound_transaction_id=txid_current() AND b.bound_backend_pid=pg_backend_pid()
                AND b.plan#>>'{dependencies,calendar,receipt_id}'=OLD.calendar_retention_id::text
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
DROP TRIGGER IF EXISTS ordinary_calendar_retention_marker ON public.external_booking_sync;
CREATE TRIGGER ordinary_calendar_retention_marker BEFORE INSERT OR DELETE OR UPDATE OF calendar_retention_id,organization_id,id,internal_booking_id
  ON public.external_booking_sync FOR EACH ROW EXECUTE FUNCTION public.ordinary_calendar_retention_marker();

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_plan(p_org uuid,p_booking uuid)
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE b public.bookings%ROWTYPE; q public.external_booking_sync%ROWTYPE;
    d c24_private.booking_calendar_dispositions%ROWTYPE; f c24_private.booking_stripe_deposit_evidence%ROWTYPE;
    plan jsonb := '{}'::jsonb;
BEGIN
    SELECT * INTO b FROM public.bookings WHERE organization_id=p_org AND id=p_booking;
    IF NOT FOUND THEN
        IF EXISTS(SELECT FROM public.external_booking_sync WHERE organization_id=p_org AND internal_booking_id=p_booking)
            OR EXISTS(SELECT FROM c24_private.booking_calendar_dispositions
                WHERE organization_id=p_org AND booking_id=p_booking)
            OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence
                WHERE organization_id=p_org AND booking_id=p_booking) THEN RETURN NULL; END IF;
        RETURN plan;
    END IF;
    IF b.calendar_confirm_pending OR b.reminder_status<>'none'
        OR b.reminder_sent_at IS NOT NULL OR b.reminder_responded_at IS NOT NULL THEN RETURN NULL; END IF;

    IF EXISTS(SELECT FROM public.external_booking_sync s WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking) THEN
        IF (SELECT count(*) FROM public.external_booking_sync s
             WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking)<>1 THEN RETURN NULL; END IF;
        SELECT * INTO q FROM public.external_booking_sync s WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking;
        SELECT * INTO d FROM c24_private.booking_calendar_dispositions x WHERE x.organization_id=p_org
          AND x.booking_id=p_booking AND x.sync_id=q.id AND x.receipt_id=q.calendar_retention_id;
        IF NOT FOUND OR q.provider<>'google' OR q.calendar_action IS DISTINCT FROM 'delete'
            OR q.sync_status<>'succeeded' OR q.calendar_dispatch_state<>'verified' OR q.calendar_lease_token IS NOT NULL
            OR q.external_booking_id IS NOT NULL OR b.google_event_id IS NOT NULL
            OR d.verified_at IS NULL OR d.revoked_at IS NOT NULL OR d.valid_until<=clock_timestamp()
            OR (d.revision,d.connection_epoch) IS DISTINCT FROM (q.calendar_applied_revision,q.calendar_connection_epoch)
            OR (d.revision,d.revision) IS DISTINCT FROM (b.calendar_revision,q.calendar_desired_revision)
            OR d.target_sha256 IS DISTINCT FROM c24_private.booking_calendar_target(p_org,p_booking,q.calendar_id,q.calendar_connection_epoch)
            OR c24_private.booking_dependency_held(p_org,p_booking,d.receipt_id) THEN RETURN NULL; END IF;
        plan := plan || jsonb_build_object('calendar',jsonb_build_object('receipt_id',d.receipt_id,
             'target_sha256',d.target_sha256,'revision',d.revision,'epoch',d.connection_epoch));
    ELSIF b.google_event_id IS NOT NULL OR EXISTS(SELECT FROM c24_private.booking_calendar_dispositions
        WHERE organization_id=p_org AND booking_id=p_booking) THEN RETURN NULL;
    END IF;

    IF b.richiede_deposito OR b.payment_status<>'none' OR b.payment_link<>'' OR b.payment_link_created_at IS NOT NULL
        OR b.deposit_amount_minor IS NOT NULL OR b.deposit_currency IS NOT NULL OR b.deposit_session_id IS NOT NULL
        OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence WHERE organization_id=p_org AND booking_id=p_booking) THEN
        SELECT * INTO f FROM c24_private.booking_stripe_deposit_evidence s
          WHERE s.organization_id=p_org AND s.booking_id=p_booking;
        IF NOT FOUND OR b.payment_status<>'paid'
            OR (b.deposit_session_id,b.deposit_amount_minor,b.deposit_currency)
                IS DISTINCT FROM (f.session_id,f.amount_minor,f.currency)
            OR c24_private.booking_dependency_held(p_org,p_booking,f.receipt_id)
            OR EXISTS(SELECT FROM c24_private.booking_stripe_deposit_dispositions x
                WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.receipt_id=f.receipt_id
                  AND c24_private.booking_dependency_held(p_org,p_booking,x.approval_id))
            OR NOT EXISTS(SELECT FROM (
                SELECT x.valid_until,x.revoked_at FROM c24_private.booking_stripe_deposit_dispositions x
                 WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.receipt_id=f.receipt_id
                   AND x.approved_at<=clock_timestamp()
                 ORDER BY x.approved_at DESC,x.approval_id DESC LIMIT 1
            ) latest WHERE latest.valid_until>clock_timestamp() AND latest.revoked_at IS NULL)
            THEN RETURN NULL; END IF;
        plan := plan || jsonb_build_object('stripe_deposit',jsonb_build_object('receipt_id',f.receipt_id));
    END IF;
    RETURN plan;
END $$;

-- Review the same immutable deposit evidence under a new explicitly scoped
-- approval. A revoked or expired decision remains in the private history.
CREATE OR REPLACE FUNCTION public.ordinary_authorize_stripe_deposit_retention(
    p_org uuid,p_booking uuid,p_receipt uuid,p_approval uuid,p_reference text,p_valid_until timestamptz
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE prior c24_private.booking_stripe_deposit_dispositions%ROWTYPE; now_at timestamptz;
BEGIN
    IF current_user IS DISTINCT FROM pg_get_userbyid((SELECT relowner FROM pg_class
        WHERE oid='c24_private.booking_stripe_deposit_dispositions'::regclass)) THEN
        RAISE EXCEPTION 'Stripe deposit retention requires the lifecycle owner' USING ERRCODE='42501';
    END IF;
    IF current_setting('transaction_isolation') <> 'read committed'
        OR p_approval IS NULL OR p_valid_until IS NULL OR NOT isfinite(p_valid_until) THEN RETURN false; END IF;
    PERFORM 1 FROM public.organizations WHERE id=p_org FOR NO KEY UPDATE;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended(p_org::text,606));
    now_at:=clock_timestamp();
    IF p_valid_until<=now_at OR NOT public.ordinary_completed_booking_retention_eligible(p_org,p_booking)
        OR public.booking_provenance_is_quarantined(p_org,p_booking)
        OR c24_private.booking_dependency_held(p_org,p_booking,p_receipt)
        OR c24_private.booking_dependency_held(p_org,p_booking,p_approval)
        OR NOT EXISTS(SELECT FROM c24_private.booking_stripe_deposit_evidence f
            WHERE f.organization_id=p_org AND f.booking_id=p_booking AND f.receipt_id=p_receipt) THEN RETURN false; END IF;
    SELECT * INTO prior FROM c24_private.booking_stripe_deposit_dispositions x
      WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.receipt_id=p_receipt
      ORDER BY x.approved_at DESC,x.approval_id DESC LIMIT 1;
    IF FOUND AND (prior.approved_at>=now_at OR (prior.revoked_at IS NULL AND prior.valid_until>now_at)
        OR c24_private.booking_dependency_held(p_org,p_booking,prior.approval_id)) THEN RETURN false; END IF;
    INSERT INTO c24_private.booking_stripe_deposit_dispositions(
        organization_id,booking_id,receipt_id,approval_id,reference,approved_at,valid_until)
    VALUES(p_org,p_booking,p_receipt,p_approval,p_reference,now_at,p_valid_until);
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION public.ordinary_authorize_stripe_deposit_retention(uuid,uuid,uuid,uuid,text,timestamptz)
    FROM PUBLIC,anon,authenticated,service_role,melpis_c24_retention,melpis_c24_booking_worker;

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
   FROM public.ordinary_booking_dependency_plan(p_org,p_booking) dependencies
$$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_cleanup(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
DECLARE dependencies jsonb:=p_plan->'dependencies';
BEGIN
    IF NOT EXISTS(SELECT FROM public.ordinary_booking_purge_bindings x
        WHERE x.organization_id=p_org AND x.booking_id=p_booking AND x.plan=p_plan
          AND x.bound_transaction_id=txid_current() AND x.bound_backend_pid=pg_backend_pid())
        OR dependencies IS NULL
        OR public.ordinary_booking_dependency_plan(p_org,p_booking) IS DISTINCT FROM dependencies
        THEN RETURN false; END IF;
    IF dependencies ? 'calendar' THEN
        DELETE FROM public.external_booking_sync s WHERE s.organization_id=p_org AND s.internal_booking_id=p_booking
          AND s.provider='google' AND s.calendar_retention_id=(dependencies#>>'{calendar,receipt_id}')::uuid;
        IF NOT FOUND THEN RETURN false; END IF;
    END IF;
    -- Financial facts and their existing event ledger never change.
    RETURN true;
END $$;

CREATE OR REPLACE FUNCTION public.ordinary_booking_dependency_verify(p_org uuid,p_booking uuid,p_plan jsonb)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,pg_temp AS $$
 SELECT jsonb_typeof(p_plan->'dependencies')='object'
    AND NOT EXISTS(SELECT FROM public.external_booking_sync x WHERE x.organization_id=p_org AND x.internal_booking_id=p_booking)
    AND (NOT (p_plan->'dependencies' ? 'calendar') OR EXISTS(
        SELECT FROM c24_private.booking_calendar_dispositions d WHERE d.organization_id=p_org AND d.booking_id=p_booking
         AND d.receipt_id::text=p_plan#>>'{dependencies,calendar,receipt_id}'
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

RESET lock_timeout;
RESET statement_timeout;
