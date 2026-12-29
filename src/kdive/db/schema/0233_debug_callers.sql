-- Name the user who asked for a debugger call, whatever its result is (#4088).
--
-- The caller is saved with the change, before the call. Rows from before this migration, the changes
-- of jobs, and a gdb that the server ends by itself have no caller. The new IDs are no foreign keys,
-- like object_id: a record must neither keep its session or change from being removed nor lose the ID.

ALTER TABLE public.effects
    ADD COLUMN requested_by text,
    ADD COLUMN requested_agent_session text,
    ADD COLUMN debug_session uuid;

-- The change that an entry is about, and its caller if another principal wrote the entry.
ALTER TABLE public.audit_log
    ADD COLUMN change_id uuid,
    ADD COLUMN on_behalf_of text;
-- The detach of gdb asks who ended its session.
CREATE INDEX audit_log_debug_session_end_idx ON public.audit_log (object_id)
    WHERE tool = 'debug.end_session';
GRANT INSERT (change_id, on_behalf_of) ON TABLE public.audit_log TO kdive_reconciler;

-- As in 0221, with the caller. A server that does not name one is older than this schema.
DROP FUNCTION public.begin_service_effect(uuid, bytea, uuid, text, text, text);
CREATE FUNCTION public.begin_service_effect(
    p_change_id uuid, p_credential_hash bytea, p_system_id uuid, p_operation text,
    p_domain_name text, p_local_endpoint text,
    p_requested_by text, p_requested_agent_session text, p_debug_session uuid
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
        id, system_id, service_run, operation, domain_name, local_endpoint,
        requested_by, requested_agent_session, debug_session
    ) VALUES (
        p_change_id, p_system_id, v_run, p_operation, p_domain_name, p_local_endpoint,
        p_requested_by, p_requested_agent_session, p_debug_session
    ) RETURNING *;
END
$$;
REVOKE ALL ON FUNCTION
    public.begin_service_effect(uuid, bytea, uuid, text, text, text, text, text, uuid)
FROM PUBLIC;
GRANT EXECUTE ON FUNCTION
    public.begin_service_effect(uuid, bytea, uuid, text, text, text, text, text, uuid)
TO kdive_server, kdive_reconciler;
