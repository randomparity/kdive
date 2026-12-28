-- Protect recorded cores against wrong writes by a worker (#3943).

-- A worker may add the pair that its unfinished change is about to write, and may publish it once.
-- The other roles retire cores.
CREATE FUNCTION public.protect_recorded_vmcores() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
BEGIN
    IF NOT pg_has_role(session_user, 'kdive_worker', 'member')
       OR pg_has_role(session_user, 'kdive_reconciler', 'member') THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'INSERT' THEN
        PERFORM 1 FROM public.effects AS e JOIN public.jobs AS j ON j.id = e.job_id
        WHERE e.id = NEW.change_id AND e.closed_at IS NULL AND e.operation = 'capture_vmcore'
          AND j.id = NEW.job_id AND j.attempt = NEW.job_attempt
          AND j.claim_number = e.claim_number AND j.state = 'running'
          AND j.payload->>'run_id' = NEW.run_id::text AND j.payload->>'method' = NEW.method;
        IF FOUND AND NEW.state = 'capturing' AND NOT NEW.legacy
           AND num_nonnulls(NEW.published_at, NEW.captured_at, NEW.raw_version_id,
                            NEW.redacted_version_id, NEW.raw_tombstone_version_id,
                            NEW.redacted_tombstone_version_id, NEW.retry_at) = 0 THEN
            RETURN NEW;
        END IF;
    ELSIF OLD.state = 'capturing' AND NEW.state = 'published'
          AND to_jsonb(NEW) - ARRAY['state', 'published_at', 'captured_at', 'raw_version_id',
                                    'redacted_version_id']
            = to_jsonb(OLD) - ARRAY['state', 'published_at', 'captured_at', 'raw_version_id',
                                    'redacted_version_id'] THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'a worker may only record and publish the vmcore of its own capture'
        USING ERRCODE = '42501';
END
$$;
REVOKE ALL ON FUNCTION public.protect_recorded_vmcores() FROM PUBLIC;
CREATE TRIGGER protect_recorded_vmcores
    BEFORE INSERT OR UPDATE ON public.vmcore_capture_executions
    FOR EACH ROW EXECUTE FUNCTION public.protect_recorded_vmcores();
