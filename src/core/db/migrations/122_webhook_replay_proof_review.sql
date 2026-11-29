SET lock_timeout = '5s';
SET statement_timeout = '5min';

-- Both minimization and renewal honor the same scoped and policy-level holds.
-- Protective insertion into an older restore with no receipt still does not
-- remove any metadata or authorize source processing.
CREATE OR REPLACE FUNCTION public.webhook_replay_hold_clear(p_org uuid)
RETURNS boolean LANGUAGE sql STABLE SECURITY INVOKER SET search_path=pg_catalog,public AS $$
    SELECT NOT EXISTS (
        SELECT FROM public.gdpr_retention_holds h
         WHERE h.organization_id=p_org AND h.category IN ('technical_receipts','security_evidence')
           AND NOT EXISTS(SELECT FROM public.gdpr_retention_hold_events v
                WHERE v.organization_id=h.organization_id AND v.hold_id=h.hold_id AND v.kind='released')
    ) AND NOT EXISTS (
        SELECT FROM (
            SELECT DISTINCT ON (category) legal_hold
              FROM public.gdpr_policies
             WHERE organization_id=p_org AND category IN ('technical_receipts','security_evidence')
               AND approved_at<=statement_timestamp()
             ORDER BY category,approved_at DESC,version DESC
        ) policy WHERE policy.legal_hold
    );
$$;
REVOKE ALL ON FUNCTION public.webhook_replay_hold_clear(uuid)
    FROM PUBLIC, anon, authenticated, service_role, melpis_c24_retention, melpis_c24_booking_worker;

-- Renew the review of an existing proof without releasing its global
-- uniqueness key. The live disposition must be approved in the policy
-- registry. A quarantined restore can replay a signed historical renewal.
CREATE OR REPLACE FUNCTION public.renew_webhook_replay_proof(
    p_org uuid,p_digest bytea,p_previous_review_at timestamptz,p_previous_approval text,
    p_review_at timestamptz,p_approval text,p_restore boolean
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path=pg_catalog,public AS $$
DECLARE
    v_previous_review timestamptz;
    v_previous_approval text;
BEGIN
    IF current_user IS DISTINCT FROM session_user OR current_user IS DISTINCT FROM
       pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.webhook_idempotency'::regclass))
       OR current_setting('transaction_isolation')<>'read committed'
       OR current_setting('transaction_read_only')<>'off' OR p_org IS NULL
       OR p_digest IS NULL OR octet_length(p_digest)<>32
       OR p_previous_review_at IS NULL OR NOT isfinite(p_previous_review_at)
       OR p_previous_approval IS NULL OR p_previous_approval !~ '^[0-9a-f]{64}$'
       OR p_review_at IS NULL OR NOT isfinite(p_review_at) OR p_review_at<=p_previous_review_at
       OR p_approval IS NULL OR p_approval !~ '^[0-9a-f]{64}$'
       OR p_approval=p_previous_approval OR p_restore IS NULL THEN RETURN false; END IF;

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
    SELECT replay_review_at,replay_approval_sha256 INTO v_previous_review,v_previous_approval
      FROM public.webhook_idempotency
     WHERE receipt_key_sha256=p_digest AND organization_id=p_org AND created_at IS NULL
       FOR UPDATE;
    IF NOT FOUND OR (v_previous_review,v_previous_approval)
       IS DISTINCT FROM (p_previous_review_at,p_previous_approval) THEN RETURN false; END IF;

    IF NOT public.webhook_replay_hold_clear(p_org) THEN RETURN false; END IF;
    IF NOT p_restore AND NOT public.webhook_replay_disposition_current(p_org,p_review_at,p_approval)
        THEN RETURN false; END IF;

    UPDATE public.webhook_idempotency
       SET replay_review_at=p_review_at,replay_approval_sha256=p_approval
     WHERE receipt_key_sha256=p_digest AND organization_id=p_org AND created_at IS NULL;
    RETURN FOUND;
END $$;
REVOKE ALL ON FUNCTION public.renew_webhook_replay_proof(
    uuid,bytea,timestamptz,text,timestamptz,text,boolean
) FROM PUBLIC, anon, authenticated, service_role, melpis_c24_retention, melpis_c24_booking_worker;

RESET lock_timeout;
RESET statement_timeout;
