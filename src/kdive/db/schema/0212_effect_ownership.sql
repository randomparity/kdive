-- Let a worker write only the changes of a job it holds (#3940).
--
-- 0211 let any worker write any row of effects, so one worker could release another's hold.
-- Workers now write through begin_effect and record_effect_return, which check the credential,
-- the claim, and that the row belongs to that job.

ALTER TABLE public.effects
    -- How the worker reached its provider, when that provider ran on the worker's own host.
    -- Without it, nothing about this host says anything about the provider.
    ADD COLUMN local_endpoint text CHECK (octet_length(local_endpoint) BETWEEN 1 AND 1024);

REVOKE INSERT ON TABLE public.effects FROM kdive_worker;
REVOKE UPDATE (returned_at, closed_at, result, closed_by) ON TABLE public.effects
    FROM kdive_worker;

-- Save a change before its call. Returns no row when the worker no longer holds the job.
CREATE FUNCTION public.begin_effect(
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
      AND j.kind = p_operation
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

-- Record that the worker's own call returned, and close the change if p_result is set. Returns
-- false when another claim has taken over or the change is already closed.
CREATE FUNCTION public.record_effect_return(
    p_effect_id uuid, p_credential_hash bytea, p_result text
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_effect public.effects;
BEGIN
    SELECT * INTO v_effect FROM public.effects WHERE id = p_effect_id;
    IF NOT FOUND OR public.lock_job_claim(
        v_effect.job_id, v_effect.worker, p_credential_hash, v_effect.claim_number
    ) IS NULL THEN
        RETURN false;
    END IF;
    UPDATE public.effects
    SET returned_at = COALESCE(returned_at, clock_timestamp()),
        closed_at = CASE WHEN p_result IS NOT NULL THEN clock_timestamp() END,
        result = p_result,
        closed_by = CASE WHEN p_result IS NOT NULL THEN 'worker' END
    WHERE id = p_effect_id AND closed_at IS NULL;
    RETURN FOUND;
END
$$;

-- As in 0211, but a reboot of the worker's host proves nothing about a provider elsewhere.
CREATE OR REPLACE FUNCTION public.effect_proofs(p_effect_id uuid)
RETURNS TABLE (worker_ended boolean, host_rebooted boolean)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT e.returned_at IS NOT NULL OR w.state = 'terminated',
           e.local_endpoint IS NOT NULL AND EXISTS (
               SELECT 1 FROM public.worker_incarnations AS later
               WHERE later.authority_kind = 'local'
                 AND w.authority_kind = 'local'
                 AND later.recorded_at > e.begun_at
                 AND later.authority_binding->>'host' = w.authority_binding->>'host'
                 AND later.authority_binding->>'boot_id' <> w.authority_binding->>'boot_id'
           )
    FROM public.effects AS e
    JOIN public.worker_incarnations AS w ON w.incarnation = e.worker
    WHERE e.id = p_effect_id
$$;

-- Whether the change was made during one boot of one host. The boot ID itself stays private.
CREATE FUNCTION public.effect_made_in_boot(p_effect_id uuid, p_boot_id text) RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM public.effects AS e
        JOIN public.worker_incarnations AS w ON w.incarnation = e.worker
        WHERE e.id = p_effect_id
          AND w.authority_kind = 'local'
          AND w.authority_binding->>'boot_id' = p_boot_id
    )
$$;

-- Put a job back in the queue because its System is held. Waiting gives the attempt back.
CREATE FUNCTION public.requeue_held_worker_job(
    p_job_id uuid, p_worker text, p_credential_hash bytea, p_claim_number integer
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF public.lock_job_claim(p_job_id, p_worker, p_credential_hash, p_claim_number) IS NULL THEN
        RETURN false;
    END IF;
    UPDATE public.jobs
    SET state = 'queued', attempt = attempt - 1, worker_id = NULL, lease_expires_at = NULL,
        heartbeat_at = NULL
    WHERE id = p_job_id
      AND state = 'running'
      AND worker_id = p_worker
      AND NOT (payload ?| ARRAY['external_boot_authority_v1', 'authority_system_v1']);
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION
    public.begin_effect(uuid, text, bytea, integer, uuid, text, text, text),
    public.record_effect_return(uuid, bytea, text),
    public.effect_made_in_boot(uuid, text),
    public.requeue_held_worker_job(uuid, text, bytea, integer)
FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;
GRANT EXECUTE ON FUNCTION
    public.begin_effect(uuid, text, bytea, integer, uuid, text, text, text),
    public.record_effect_return(uuid, bytea, text),
    public.requeue_held_worker_job(uuid, text, bytea, integer)
TO kdive_worker;
GRANT EXECUTE ON FUNCTION public.effect_made_in_boot(uuid, text)
    TO kdive_server, kdive_reconciler;
