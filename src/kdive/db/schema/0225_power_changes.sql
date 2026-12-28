-- Record a power action before its provider call (#3989).
--
-- The workers are stopped during this migration (docs/operating/install.md). A cycle or a reset that
-- is still marked as running was therefore cut off, and nobody recorded whether it had restarted the
-- guest. Another attempt could restart it a second time, so the job ends here.
DO $$
DECLARE
    v_failed bigint;
BEGIN
    UPDATE public.jobs
    SET state = 'failed', error_category = 'infrastructure_failure',
        failure_context = failure_context || pg_catalog.jsonb_build_object(
            'failure_detail_reason', 'power_not_repeated',
            'failure_message', 'an upgrade of KDIVE interrupted this action, and the guest may have '
                'restarted; look at the console, then call control.power again if it is needed')
    WHERE kind = 'power' AND state = 'running' AND payload->>'action' IN ('cycle', 'reset');
    GET DIAGNOSTICS v_failed = ROW_COUNT;
    RAISE LOG 'migration 0225 failed % power jobs that were marked as running', v_failed;
END
$$;

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'boot', 'debug_detach',
        'power_on', 'power_off', 'power_cycle', 'power_reset'
    ));

-- As in 0223, but a power job starts the change that its action names. A resume has none.
CREATE OR REPLACE FUNCTION public.begin_effect(
    p_job_id uuid, p_worker text, p_credential_hash bytea, p_claim_number integer,
    p_system_id uuid, p_operation text, p_domain_name text, p_local_endpoint text
) RETURNS SETOF public.effects
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF public.lock_job_claim(p_job_id, p_worker, p_credential_hash, p_claim_number)
       IS DISTINCT FROM 'current' THEN
        RETURN;
    END IF;
    PERFORM 1 FROM public.jobs AS j
    WHERE j.id = p_job_id
      AND (j.kind = p_operation
           OR (j.kind = 'reprovision' AND p_operation IN ('teardown', 'provision'))
           OR (j.kind = 'power' AND p_operation = 'power_' || (j.payload->>'action')))
      AND CASE WHEN j.kind IN ('install', 'boot') THEN EXISTS (
              SELECT 1 FROM public.runs AS r
              WHERE r.id::pg_catalog.text = j.payload->>'run_id' AND r.system_id = p_system_id
          ) ELSE j.payload->>'system_id' = p_system_id::pg_catalog.text END;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'a worker may only start the change that its job names'
            USING ERRCODE = '42501';
    END IF;
    RETURN QUERY
    INSERT INTO public.effects (
        system_id, job_id, claim_number, worker, operation, domain_name, local_endpoint
    ) VALUES (
        p_system_id, p_job_id, p_claim_number, p_worker, p_operation, p_domain_name,
        p_local_endpoint
    ) RETURNING *;
END
$$;
