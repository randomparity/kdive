-- Record an install before its provider call, and let its hold pin the build (#3942).
--
-- The workers are stopped during this migration (docs/operating/install.md). An install that is
-- still marked as running was therefore cut off, and its next attempt starts again. From now on
-- the open row in effects says that an install is running, so no such mark is written any more.
DO $$
DECLARE
    v_removed bigint;
BEGIN
    DELETE FROM public.run_steps WHERE step = 'install' AND state = 'running';
    GET DIAGNOSTICS v_removed = ROW_COUNT;
    RAISE LOG 'migration 0220 removed % install steps that were marked as running', v_removed;
END
$$;

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check
        CHECK (operation IN ('provision', 'teardown', 'authorize_ssh_key', 'install'));

-- As in 0214, but an install job names its Run, and the change is to the System of that Run.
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
           OR (j.kind = 'reprovision' AND p_operation IN ('teardown', 'provision')))
      AND CASE WHEN j.kind = 'install' THEN EXISTS (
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

-- An install no longer writes a row of its own to keep its build. Rows that an older worker left
-- keep their build until an operator releases them with ops.recover_build_use.
DROP FUNCTION public.acquire_investigation_build_use(uuid, uuid, uuid, uuid, integer, bytea);
DROP FUNCTION public.release_investigation_build_use(uuid, bytea);
