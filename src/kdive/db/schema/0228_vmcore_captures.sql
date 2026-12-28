-- Record a vmcore capture before its provider call (#3943).

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'boot', 'debug_detach',
        'power_on', 'power_off', 'power_cycle', 'power_reset', 'force_crash', 'diagnostic_sysrq',
        'capture_vmcore'
    ));

-- As in 0225, but a capture names its System through its Run, as an install and a boot do.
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
      AND CASE WHEN j.kind IN ('install', 'boot', 'capture_vmcore') THEN EXISTS (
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

-- A System crashes at most once, because no state leads from 'crashed' back to a running guest. So a
-- System that is still 'crashed' still has the same crash.
CREATE UNIQUE INDEX guest_crashes_one_seen ON public.guest_crashes (system_id)
    WHERE seen_at IS NOT NULL;

-- The change that wrote the pair. It is empty in the rows of older captures and imported cores.
ALTER TABLE public.vmcore_capture_executions
    ADD COLUMN change_id uuid UNIQUE REFERENCES public.effects (id);

-- The workers are stopped during this migration (docs/operating/install.md). A capture job that is
-- still marked as running was therefore cut off, and one that waits after a counted attempt had
-- failed. Neither recorded a change, so nothing would keep other work away from what is left of the
-- first call. A job that has not begun runs as usual.
DO $$
DECLARE
    v_failed bigint;
BEGIN
    UPDATE public.jobs
    SET state = 'failed', error_category = 'infrastructure_failure',
        failure_context = failure_context || pg_catalog.jsonb_build_object(
            'failure_detail_reason', 'capture_not_repeated',
            'failure_message', 'this capture was unfinished when KDIVE was upgraded, so it was ended '
                'and no core was saved; KDIVE did not remove the dump from the guest')
    WHERE kind = 'capture_vmcore' AND (state = 'running' OR (state = 'queued' AND attempt > 0));
    GET DIAGNOSTICS v_failed = ROW_COUNT;
    RAISE LOG 'migration 0228 failed % unfinished capture_vmcore jobs', v_failed;
END
$$;
