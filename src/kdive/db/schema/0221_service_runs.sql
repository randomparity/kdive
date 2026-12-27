-- Let one run of the server or reconciler own a recorded change that has no job (#3989).
--
-- A row in service_runs is one start of one of these services. Only the lifecycle witness records
-- its start and its end. The credential is checked against this table alone, so it cannot claim a
-- job or act as a worker, and a worker's credential cannot start a change of a service. Rows are
-- kept, like those of worker_incarnations. No deployment records a run yet; the systemd units will.

CREATE TABLE public.service_runs (
    id uuid PRIMARY KEY,
    service text NOT NULL CHECK (service IN ('server', 'reconciler')),
    host text NOT NULL CHECK (octet_length(host) BETWEEN 1 AND 255),
    -- The form that workers store. Another form of the same ID would look like a reboot.
    boot_id text NOT NULL
        CHECK (boot_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
    credential_hash bytea NOT NULL UNIQUE CHECK (octet_length(credential_hash) = 32),
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ended_at timestamptz
);

ALTER TABLE public.effects
    ALTER COLUMN job_id DROP NOT NULL,
    ALTER COLUMN claim_number DROP NOT NULL,
    ALTER COLUMN worker DROP NOT NULL,
    ADD COLUMN service_run uuid REFERENCES public.service_runs (id),
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'debug_detach'
    )),
    -- A service makes only the changes that no job makes, and the other way round.
    ADD CONSTRAINT effects_one_owner CHECK (
        CASE WHEN operation = 'debug_detach'
             THEN service_run IS NOT NULL AND num_nonnulls(job_id, claim_number, worker) = 0
             ELSE service_run IS NULL AND num_nulls(job_id, claim_number, worker) = 0
        END
    ),
    DROP CONSTRAINT effects_closed_by_check,
    ADD CONSTRAINT effects_closed_by_check CHECK (
        closed_by = 'recovery'
        OR closed_by = CASE WHEN service_run IS NULL THEN 'worker' ELSE 'service' END
    ),
    DROP CONSTRAINT effects_worker_closes_after_return,
    ADD CONSTRAINT effects_owner_closes_after_return
        CHECK (closed_by = 'recovery' OR returned_at IS NOT NULL);

-- Every run that can own a change, with the host and boot that it ran in. Both are NULL for a
-- worker in a container, and where they were recorded as empty, so that they prove nothing. A
-- service in a container has no row in service_runs.
CREATE VIEW public.effect_owners AS
SELECT w.incarnation AS worker,
       NULL::uuid AS service_run,
       w.state = 'terminated' AS ended,
       w.recorded_at AS started_at,
       CASE WHEN w.authority_kind = 'local'
            THEN NULLIF(w.authority_binding->>'host', '') END AS host,
       CASE WHEN w.authority_kind = 'local'
            THEN NULLIF(w.authority_binding->>'boot_id', '') END AS boot_id
FROM public.worker_incarnations AS w
UNION ALL
SELECT NULL, s.id, s.ended_at IS NOT NULL, s.started_at, s.host, s.boot_id
FROM public.service_runs AS s;

REVOKE ALL ON TABLE public.service_runs, public.effect_owners
    FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;

-- As in 0212, for either owner. worker_ended is also about a service run. A later run of either
-- kind proves the reboot, if its host has the same name and another boot ID.
CREATE OR REPLACE FUNCTION public.effect_proofs(p_effect_id uuid)
RETURNS TABLE (worker_ended boolean, host_rebooted boolean)
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT e.returned_at IS NOT NULL OR o.ended,
           e.local_endpoint IS NOT NULL AND EXISTS (
               SELECT 1 FROM public.effect_owners AS later
               WHERE later.started_at > e.begun_at
                 AND later.host = o.host
                 AND later.boot_id <> o.boot_id
           )
    FROM public.effects AS e
    JOIN public.effect_owners AS o ON o.worker = e.worker OR o.service_run = e.service_run
    WHERE e.id = p_effect_id
$$;

CREATE OR REPLACE FUNCTION public.effect_made_in_boot(p_effect_id uuid, p_boot_id text)
RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1
        FROM public.effects AS e
        JOIN public.effect_owners AS o ON o.worker = e.worker OR o.service_run = e.service_run
        WHERE e.id = p_effect_id AND o.boot_id = p_boot_id
    )
$$;

-- Record that a service started. The same start may be recorded again while the run lasts; other
-- facts for its ID, an ID whose run has ended, or the credential of another run are refused.
CREATE FUNCTION public.record_service_start(
    p_run_id uuid, p_service text, p_host text, p_boot_id text, p_credential_hash bytea
) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    INSERT INTO public.service_runs (id, service, host, boot_id, credential_hash)
    VALUES (p_run_id, p_service, p_host, p_boot_id, p_credential_hash)
    ON CONFLICT DO NOTHING;
    IF NOT FOUND AND NOT EXISTS (
        SELECT 1 FROM public.service_runs
        WHERE id = p_run_id AND service = p_service AND host = p_host AND boot_id = p_boot_id
          AND credential_hash = p_credential_hash AND ended_at IS NULL
    ) THEN
        RAISE EXCEPTION 'this service run or its credential is already recorded with other facts, or has ended'
            USING ERRCODE = '23505';
    END IF;
END
$$;

-- Record that a run ended. The first end stays; recording it again changes nothing. Returns false
-- for a run that was never recorded. Waits for a change that the run is saving at this moment.
CREATE FUNCTION public.record_service_end(p_run_id uuid) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
SET lock_timeout = '5s'
AS $$
BEGIN
    UPDATE public.service_runs SET ended_at = clock_timestamp()
    WHERE id = p_run_id AND ended_at IS NULL;
    RETURN EXISTS (SELECT 1 FROM public.service_runs WHERE id = p_run_id);
END
$$;

-- The caller's own run, or NULL if the credential is unknown, the run has ended, or the caller has
-- the database role of another service. The lock keeps the run's end out until the caller commits.
CREATE FUNCTION public.lock_service_run(p_credential_hash bytea) RETURNS uuid
LANGUAGE sql
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT s.id FROM public.service_runs AS s
    WHERE s.credential_hash = p_credential_hash
      AND s.ended_at IS NULL
      AND pg_has_role(session_user, 'kdive_' || s.service, 'member')
    FOR SHARE
$$;

-- Save a change of a service before its call. Returns no row when the run may not start one.
CREATE FUNCTION public.begin_service_effect(
    p_change_id uuid, p_credential_hash bytea, p_system_id uuid, p_operation text,
    p_domain_name text, p_local_endpoint text
) RETURNS SETOF public.effects
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_run constant uuid := public.lock_service_run(p_credential_hash);
BEGIN
    IF v_run IS NULL THEN
        RETURN;
    END IF;
    RETURN QUERY
    INSERT INTO public.effects (
        id, system_id, service_run, operation, domain_name, local_endpoint
    ) VALUES (
        p_change_id, p_system_id, v_run, p_operation, p_domain_name, p_local_endpoint
    ) RETURNING *;
END
$$;

-- As record_effect_return, for a change of the caller's own run.
CREATE FUNCTION public.record_service_effect_return(
    p_effect_id uuid, p_credential_hash bytea, p_result text
) RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_run constant uuid := public.lock_service_run(p_credential_hash);
BEGIN
    UPDATE public.effects
    SET returned_at = COALESCE(returned_at, clock_timestamp()),
        closed_at = CASE WHEN p_result IS NOT NULL THEN clock_timestamp() END,
        result = p_result,
        closed_by = CASE WHEN p_result IS NOT NULL THEN 'service' END
    WHERE id = p_effect_id AND service_run = v_run AND closed_at IS NULL;
    RETURN FOUND;
END
$$;

REVOKE ALL ON FUNCTION
    public.record_service_start(uuid, text, text, text, bytea),
    public.record_service_end(uuid),
    public.lock_service_run(bytea),
    public.begin_service_effect(uuid, bytea, uuid, text, text, text),
    public.record_service_effect_return(uuid, bytea, text)
FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;
GRANT EXECUTE ON FUNCTION
    public.record_service_start(uuid, text, text, text, bytea),
    public.record_service_end(uuid)
TO kdive_lifecycle_witness;
GRANT EXECUTE ON FUNCTION
    public.begin_service_effect(uuid, bytea, uuid, text, text, text),
    public.record_service_effect_return(uuid, bytea, text)
TO kdive_server, kdive_reconciler;
