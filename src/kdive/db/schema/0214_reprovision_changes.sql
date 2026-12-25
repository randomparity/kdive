-- Let a reprovision job record the two calls that it makes (#3941).
--
-- A reprovision tears the old guest down and provisions a new one. Each call is its own change, so
-- its job may start a teardown or a provision. A job of any other kind may still start only the
-- change that it is named after. The rest is the function that 0212 left.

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
      AND j.payload->>'system_id' = p_system_id::pg_catalog.text;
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
