-- Record a change to a System before the provider call that makes it (#3940).
--
-- A row without closed_at is a hold: the call may still be changing the System, so nothing else
-- may change it. No operation writes rows yet; provision and teardown will.

CREATE TABLE public.effects (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    system_id uuid NOT NULL REFERENCES public.systems (id),
    job_id uuid NOT NULL REFERENCES public.jobs (id),
    claim_number integer NOT NULL CHECK (claim_number > 0),
    worker text NOT NULL REFERENCES public.worker_incarnations (incarnation),
    operation text NOT NULL CHECK (operation IN ('provision', 'teardown')),
    domain_name text NOT NULL CHECK (octet_length(domain_name) BETWEEN 1 AND 255),
    begun_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- The worker's own record that its call ended, with or without a definite reply.
    returned_at timestamptz,
    closed_at timestamptz,
    result text CHECK (result IN ('completed', 'nothing', 'partial', 'unknown')),
    closed_by text CHECK (closed_by IN ('worker', 'recovery')),
    CONSTRAINT effects_closed_together
        CHECK (num_nulls(closed_at, result, closed_by) IN (0, 3)),
    CONSTRAINT effects_worker_closes_after_return
        CHECK (closed_by IS DISTINCT FROM 'worker' OR returned_at IS NOT NULL)
);
CREATE UNIQUE INDEX effects_one_hold_per_system
    ON public.effects (system_id) WHERE closed_at IS NULL;
CREATE INDEX effects_job_claim ON public.effects (job_id, claim_number);

REVOKE ALL ON TABLE public.effects
    FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;
GRANT SELECT ON TABLE public.effects TO kdive_server, kdive_worker, kdive_reconciler;
GRANT INSERT ON TABLE public.effects TO kdive_worker;
GRANT UPDATE (returned_at, closed_at, result, closed_by) ON TABLE public.effects
    TO kdive_worker;
GRANT UPDATE (closed_at, result, closed_by) ON TABLE public.effects
    TO kdive_server, kdive_reconciler;

-- The hold that keeps a job from starting, if any. Only kinds that change a System are listed.
-- Authority-marked jobs keep their own rules until 0.6.0 removes them.
CREATE FUNCTION public.job_hold(p_kind text, p_payload jsonb) RETURNS uuid
LANGUAGE sql
STABLE
SET search_path = ''
AS $$
    SELECT e.id
    FROM public.effects AS e
    WHERE e.closed_at IS NULL
      AND p_kind IN (
          'provision', 'reprovision', 'teardown', 'install', 'boot', 'power', 'force_crash',
          'diagnostic_sysrq', 'snapshot', 'restore', 'delete_snapshot', 'plug_device',
          'unplug_device', 'force_unplug_device', 'authorize_ssh_key', 'capture_vmcore',
          'capture_traffic'
      )
      AND NOT (p_payload ?| ARRAY['external_boot_authority_v1', 'authority_system_v1'])
      AND (
          e.system_id::text = p_payload->>'system_id'
          OR EXISTS (
              SELECT 1 FROM public.runs AS r
              WHERE r.system_id = e.system_id AND r.id::text = p_payload->>'run_id'
          )
      )
    LIMIT 1
$$;

-- What is already proved about the caller of an unfinished change. A later worker service run on
-- the same host under another boot ID shows that the host rebooted. Only yes or no leaves here,
-- because worker, boot and host identities are private.
CREATE FUNCTION public.effect_proofs(p_effect_id uuid)
RETURNS TABLE (worker_ended boolean, host_rebooted boolean)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = ''
AS $$
    SELECT e.returned_at IS NOT NULL OR w.state = 'terminated',
           EXISTS (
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

-- Lock a claimed job and say how much authority its worker still has: 'current' may start and
-- finish changes, 'ended' may only close its own row, and NULL means another claim took over.
CREATE FUNCTION public.lock_job_claim(
    p_job_id uuid, p_worker_id text, p_credential_hash bytea, p_claim_number integer
) RETURNS text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = ''
AS $$
DECLARE
    v_job public.jobs;
BEGIN
    PERFORM 1 FROM public.authenticate_worker_incarnation(p_credential_hash) AS w
    WHERE w.incarnation = p_worker_id;
    IF NOT FOUND THEN
        RETURN NULL;
    END IF;
    SELECT * INTO v_job FROM public.jobs WHERE id = p_job_id FOR UPDATE;
    IF NOT FOUND OR v_job.claim_number IS DISTINCT FROM p_claim_number THEN
        RETURN NULL;
    END IF;
    IF v_job.state = 'running' AND v_job.worker_id = p_worker_id
       AND v_job.lease_expires_at > clock_timestamp() THEN
        RETURN 'current';
    END IF;
    RETURN 'ended';
END
$$;

REVOKE ALL ON FUNCTION
    public.job_hold(text, jsonb),
    public.effect_proofs(uuid),
    public.lock_job_claim(uuid, text, bytea, integer)
FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;
GRANT EXECUTE ON FUNCTION public.job_hold(text, jsonb) TO kdive_server;
GRANT EXECUTE ON FUNCTION public.effect_proofs(uuid) TO kdive_server, kdive_reconciler;
GRANT EXECUTE ON FUNCTION public.lock_job_claim(uuid, text, bytea, integer) TO kdive_worker;

-- A job whose System is held waits in the queue, so waiting uses up no attempt.
DO $migration$
DECLARE
    v_function constant regprocedure :=
        'public.claim_worker_job(text,bytea,interval,text[])'::regprocedure;
    v_definition constant text := pg_get_functiondef(v_function);
    v_lane constant text := E'          AND j.dispatch_lane = ANY(p_accepted_lanes)\n';
BEGIN
    IF cardinality(string_to_array(v_definition, v_lane)) <> 2 THEN
        RAISE EXCEPTION 'worker claim has an unexpected shape for %', v_function;
    END IF;
    EXECUTE replace(
        v_definition, v_lane,
        v_lane || E'          AND public.job_hold(j.kind, j.payload) IS NULL\n'
    );
END
$migration$;
