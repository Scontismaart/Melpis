SET lock_timeout = '5s';
SET statement_timeout = '5min';

-- Both states use the SQL117 uniqueness constraint. No live digest is moved
-- through a gap where a second worker could acquire it. The migration does
-- not backfill a conclusion or enable any expiry.
ALTER TABLE public.webhook_idempotency
    ALTER COLUMN created_at DROP NOT NULL,
    ADD COLUMN IF NOT EXISTS organization_id uuid,
    ADD COLUMN IF NOT EXISTS concluded_at timestamptz,
    ADD COLUMN IF NOT EXISTS replay_review_at timestamptz,
    ADD COLUMN IF NOT EXISTS replay_approval_sha256 text;

ALTER TABLE public.webhook_idempotency
    DROP CONSTRAINT IF EXISTS webhook_receipt_lifecycle_shape,
    ADD CONSTRAINT webhook_receipt_lifecycle_shape CHECK (
        (created_at IS NOT NULL AND replay_review_at IS NULL AND replay_approval_sha256 IS NULL
            AND ((organization_id IS NULL AND concluded_at IS NULL)
                 OR (organization_id IS NOT NULL AND concluded_at IS NOT NULL
                     AND concluded_at >= created_at)))
        OR
        (created_at IS NULL AND concluded_at IS NULL AND organization_id IS NOT NULL
            AND replay_review_at IS NOT NULL AND isfinite(replay_review_at)
            AND replay_approval_sha256 IS NOT NULL
            AND replay_approval_sha256 ~ '^[0-9a-f]{64}$')
    );

CREATE INDEX IF NOT EXISTS webhook_replay_proof_scope
    ON public.webhook_idempotency (organization_id, receipt_key_sha256)
    WHERE created_at IS NULL;
REVOKE ALL ON public.webhook_idempotency FROM PUBLIC, anon, authenticated;
REVOKE ALL ON public.webhook_idempotency FROM service_role;
GRANT INSERT(receipt_key_sha256), SELECT(receipt_key_sha256)
    ON public.webhook_idempotency TO service_role;

-- The caller supplies only digests inserted by this transaction. Check the
-- actual leased inbox completion and enforce the transaction ID at the DB
-- boundary so a duplicate or legacy key cannot acquire a conclusion.
CREATE OR REPLACE FUNCTION public.conclude_webhook_receipts(
    p_org uuid, p_inbox uuid, p_receipts bytea[]
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE
    v_completed_at timestamptz;
    v_count integer;
    v_xid xid := mod(pg_current_xact_id()::text::numeric,4294967296)::text::xid;
BEGIN
    SELECT completed_at INTO v_completed_at
      FROM public.meta_webhook_inbox
     WHERE organization_id=p_org AND id=p_inbox
       AND status='completed' AND lease_token IS NULL AND xmin=v_xid;
    IF v_completed_at IS NULL OR p_receipts IS NULL
       OR array_position(p_receipts,NULL) IS NOT NULL THEN RETURN false; END IF;

    UPDATE public.webhook_idempotency
       SET organization_id=p_org, concluded_at=v_completed_at
     WHERE receipt_key_sha256=ANY(p_receipts) AND xmin=v_xid
       AND created_at IS NOT NULL AND organization_id IS NULL AND concluded_at IS NULL;
    GET DIAGNOSTICS v_count=ROW_COUNT;
    IF v_count<>cardinality(p_receipts) THEN
        RAISE EXCEPTION 'Webhook receipt conclusion attribution failed' USING ERRCODE='55000';
    END IF;
    RETURN true;
END $$;
REVOKE ALL ON FUNCTION public.conclude_webhook_receipts(uuid,uuid,bytea[])
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.conclude_webhook_receipts(uuid,uuid,bytea[]) TO service_role;

CREATE OR REPLACE FUNCTION public.webhook_replay_hold_clear(p_org uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    -- Without verified fragment-level subject/record lineage, an applicable
    -- scoped hold might cover this digest and defers removal.
    SELECT NOT EXISTS (
        SELECT FROM public.gdpr_retention_holds h
         WHERE h.organization_id=p_org AND h.category IN ('technical_receipts','security_evidence')
           AND NOT EXISTS(SELECT FROM public.gdpr_retention_hold_events v
                WHERE v.organization_id=h.organization_id AND v.hold_id=h.hold_id AND v.kind='released')
    );
$$;
REVOKE ALL ON FUNCTION public.webhook_replay_hold_clear(uuid)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.webhook_ordinary_policy_current(p_org uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT EXISTS (
        SELECT FROM (
            SELECT erasure_allowed,legal_hold,retention_days,valid_until
              FROM public.gdpr_policies
             WHERE organization_id=p_org AND category='technical_receipts' AND approved_at<=statement_timestamp()
             ORDER BY approved_at DESC,version DESC LIMIT 1
        ) policy
        WHERE policy.erasure_allowed AND NOT policy.legal_hold AND policy.retention_days=90
          AND policy.valid_until>statement_timestamp()
    ) AND public.webhook_replay_hold_clear(p_org);
$$;
REVOKE ALL ON FUNCTION public.webhook_ordinary_policy_current(uuid)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.webhook_receipt_replay_due(p_org uuid,p_digest bytea)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT EXISTS(
        SELECT FROM public.webhook_idempotency
         WHERE organization_id=p_org AND receipt_key_sha256=p_digest
           AND created_at IS NOT NULL AND concluded_at <= statement_timestamp() - interval '90 days'
    ) AND public.webhook_ordinary_policy_current(p_org);
$$;
REVOKE ALL ON FUNCTION public.webhook_receipt_replay_due(uuid,bytea)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.webhook_replay_disposition_current(
    p_org uuid,p_review_at timestamptz,p_approval text
) RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT EXISTS (
        SELECT FROM (
            SELECT legal_hold,valid_until,approval_reference
              FROM public.gdpr_policies
             WHERE organization_id=p_org AND category='security_evidence' AND approved_at<=statement_timestamp()
             ORDER BY approved_at DESC,version DESC LIMIT 1
        ) policy
        WHERE NOT policy.legal_hold AND policy.valid_until=p_review_at
          AND p_review_at>statement_timestamp()
          AND encode(sha256(convert_to(policy.approval_reference,'UTF8')),'hex')=p_approval
    );
$$;
REVOKE ALL ON FUNCTION public.webhook_replay_disposition_current(uuid,timestamptz,text)
    FROM PUBLIC, anon, authenticated, service_role;

CREATE OR REPLACE FUNCTION public.apply_webhook_replay_proof(
    p_org uuid,p_digest bytea,p_review_at timestamptz,p_approval text,p_restore boolean
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE
    v_row public.webhook_idempotency%ROWTYPE;
BEGIN
    IF current_user IS DISTINCT FROM session_user OR current_user IS DISTINCT FROM
       pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.webhook_idempotency'::regclass))
       OR current_setting('transaction_isolation')<>'read committed' OR p_org IS NULL
       OR p_digest IS NULL OR octet_length(p_digest)<>32 OR p_review_at IS NULL
       OR NOT isfinite(p_review_at) OR p_approval IS NULL OR p_approval !~ '^[0-9a-f]{64}$'
       OR p_restore IS NULL THEN RETURN false; END IF;

    IF p_restore AND NOT EXISTS(
        SELECT FROM pg_database d WHERE d.datname=current_database()
          AND d.datname ~ '^melpis_(restore_drill_[0-9a-f]{16,32}|c24_restore_dst_[0-9a-f]{12})$'
          AND current_user=pg_get_userbyid(d.datdba)
          AND NOT EXISTS(SELECT FROM aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
              WHERE a.privilege_type='CONNECT' AND a.grantee<>d.datdba)
          AND NOT EXISTS(SELECT FROM pg_stat_activity a WHERE a.datid=d.oid
              AND a.backend_type='client backend' AND a.pid<>pg_backend_pid())
    ) THEN RETURN false; END IF;

    PERFORM pg_advisory_xact_lock(hashtextextended(p_org::text,606));
    SELECT * INTO v_row FROM public.webhook_idempotency WHERE receipt_key_sha256=p_digest FOR UPDATE;
    IF FOUND AND v_row.organization_id IS DISTINCT FROM p_org THEN RETURN false; END IF;
    IF FOUND AND v_row.created_at IS NULL THEN
        RETURN (v_row.replay_review_at,v_row.replay_approval_sha256)
            IS NOT DISTINCT FROM (p_review_at,p_approval);
    END IF;
    IF NOT p_restore THEN
        IF NOT public.webhook_replay_disposition_current(p_org,p_review_at,p_approval)
           OR NOT public.webhook_receipt_replay_due(p_org,p_digest) THEN
            RETURN false;
        END IF;
    ELSIF NOT FOUND THEN
        -- The signed proof can be newer than the restored preimage.
        INSERT INTO public.webhook_idempotency(
            receipt_key_sha256,created_at,organization_id,replay_review_at,replay_approval_sha256
        ) VALUES(p_digest,NULL,p_org,p_review_at,p_approval)
        ON CONFLICT (receipt_key_sha256) DO NOTHING;
        RETURN FOUND;
    ELSIF NOT public.webhook_ordinary_policy_current(p_org) THEN
        -- A pinned historical disposition cannot override a currently
        -- reconciled hold or withdrawn ordinary policy.
        RETURN false;
    END IF;

    UPDATE public.webhook_idempotency
       SET created_at=NULL,concluded_at=NULL,organization_id=p_org,
           replay_review_at=p_review_at,replay_approval_sha256=p_approval
     WHERE receipt_key_sha256=p_digest;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION public.apply_webhook_replay_proof(uuid,bytea,timestamptz,text,boolean)
    FROM PUBLIC, anon, authenticated, service_role;

RESET lock_timeout;
RESET statement_timeout;
