-- Check for a hold again once the job is locked (#4012).
--
-- begin_effect locks the job row but does not change it. A claim that started before that change
-- was committed, for a job whose lease had just expired, therefore saw no hold and did not look
-- again after it got the lock. The second claim shut out the first worker, which could not record
-- the end of its call, so the System stayed held until that worker ended.
--
-- The job is now locked in one statement and claimed in the next, which sees the committed change.
-- If there is a hold, nothing is claimed; the next poll passes over this job. The rest is the
-- function that 0211 left, but with the search_path that 0212 uses instead of an empty one.

CREATE OR REPLACE FUNCTION public.claim_worker_job(
    p_worker_id text, p_credential_hash bytea, p_lease interval, p_accepted_lanes text[]
) RETURNS SETOF public.jobs
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_incarnation text;
    v_job_id uuid;
    v_lease_deadline timestamptz;
    v_server_time timestamptz;
BEGIN
    IF NOT pg_has_role(session_user, 'kdive_worker', 'member') THEN
        RAISE EXCEPTION 'worker authority is required' USING ERRCODE = '42501';
    END IF;
    IF p_worker_id IS NULL
       OR octet_length(p_worker_id) NOT BETWEEN 1 AND 512
       OR p_credential_hash IS NULL
       OR octet_length(p_credential_hash) <> 32
       OR p_accepted_lanes IS NULL THEN
        RAISE EXCEPTION 'worker claim facts are invalid' USING ERRCODE = '22023';
    END IF;
    SELECT w.incarnation INTO v_incarnation
    FROM public.worker_incarnations AS w
    WHERE w.credential_hash = p_credential_hash;
    IF v_incarnation IS NULL OR v_incarnation <> p_worker_id THEN
        RETURN;
    END IF;
    PERFORM pg_advisory_xact_lock(
        hashtextextended('kdive:worker-incarnation:' || v_incarnation, 1803)
    );
    PERFORM 1 FROM public.worker_incarnations AS w
    WHERE w.incarnation = v_incarnation
      AND w.credential_hash = p_credential_hash
      AND w.state = 'active'
      AND w.fence_protocol = 4
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    v_server_time := clock_timestamp();
    BEGIN
        v_lease_deadline := v_server_time + p_lease;
    EXCEPTION WHEN datetime_field_overflow THEN
        RAISE EXCEPTION
            'worker claim lease deadline must be after server time and at most 1 hour later; '
            'retry with a valid lease'
            USING ERRCODE = '22023';
    END;
    IF p_lease IS NULL
       OR v_lease_deadline <= v_server_time
       OR v_lease_deadline > v_server_time + interval '1 hour' THEN
        RAISE EXCEPTION
            'worker claim lease deadline must be after server time and at most 1 hour later; '
            'retry with a valid lease'
            USING ERRCODE = '22023';
    END IF;
    SELECT j.id INTO v_job_id
    FROM public.jobs AS j
    WHERE (
        j.state = 'queued'
        OR (j.state = 'running' AND j.lease_expires_at < v_server_time)
    )
      AND (j.attempt < j.max_attempts
           OR (j.attempt = j.max_attempts
               AND j.max_attempts < 2147483647
               AND public.has_acknowledged_external_boot_retry_proof(j)))
      AND j.dispatch_lane = ANY(p_accepted_lanes)
      AND public.job_hold(j.kind, j.payload) IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM public.authority_system_attempts AS authority_attempt
          WHERE authority_attempt.job_id = j.id
            AND authority_attempt.state = 'terminal'
            AND authority_attempt.consumed_at IS NULL
      )
      AND (
          j.kind <> 'capture_traffic'
          OR NOT EXISTS (
              SELECT 1
              FROM public.capture_operations AS o
              WHERE o.job_id = j.id
                AND (
                    o.state <> 'exited'
                    OR NOT o.process_absent
                    OR o.provider_quiescence = '{}'::jsonb
                    OR o.publication_state NOT IN ('published', 'discarded')
                    OR o.spool_disposed_at IS NULL
                )
          )
      )
    ORDER BY j.created_at
    FOR UPDATE OF j SKIP LOCKED
    LIMIT 1;
    RETURN QUERY
    UPDATE public.jobs AS j
    SET state = 'running',
        worker_id = v_incarnation,
        attempt = j.attempt + 1,
        claim_number = j.claim_number + 1,
        max_attempts = CASE
            WHEN j.attempt = j.max_attempts
            THEN public.consume_acknowledged_external_boot_retry_proof(j)
            ELSE j.max_attempts
        END,
        lease_expires_at = v_lease_deadline,
        heartbeat_at = v_server_time,
        current_capture_operation_id = CASE
            WHEN j.kind = 'capture_traffic' THEN NULL ELSE j.current_capture_operation_id
        END
    WHERE j.id = v_job_id
      AND public.job_hold(j.kind, j.payload) IS NULL
    RETURNING j.*;
END
$$;
