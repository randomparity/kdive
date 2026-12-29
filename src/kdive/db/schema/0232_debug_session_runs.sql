-- Let a gdb session belong to one start of the server (#3989).
--
-- The gdb of a session is a process of that start and ends with it. The reconciler ends the
-- session then. A gdb session without a run was started before this migration, so its gdb is gone.

ALTER TABLE public.debug_sessions
    ADD COLUMN service_run uuid REFERENCES public.service_runs (id);

-- The caller's own run, as in lock_service_run, for a service that may not read service_runs.
CREATE FUNCTION public.own_service_run(p_credential_hash bytea) RETURNS uuid
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT public.lock_service_run(p_credential_hash)
$$;

-- Whether the witness recorded the end of the run, and with it that of all its processes. The worker
-- asks too, because it must not change a guest whose gdb was lost with its server.
CREATE FUNCTION public.service_run_ended(p_run_id uuid) RETURNS boolean
LANGUAGE sql
STABLE
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
    SELECT EXISTS (
        SELECT 1 FROM public.service_runs WHERE id = p_run_id AND ended_at IS NOT NULL
    )
$$;

REVOKE ALL ON FUNCTION public.own_service_run(bytea), public.service_run_ended(uuid) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.own_service_run(bytea) TO kdive_server;
GRANT EXECUTE ON FUNCTION public.service_run_ended(uuid)
    TO kdive_server, kdive_worker, kdive_reconciler;
