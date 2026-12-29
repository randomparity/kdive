-- Record the digests of a published core (#3943).

-- The base64 SHA-256 of each object, as the capture sent it to the store. They are empty in the rows of
-- cores that were published before this migration and of imported ones.
ALTER TABLE public.vmcore_capture_executions
    ADD COLUMN raw_sha256 text,
    ADD COLUMN redacted_sha256 text;

-- As in 0229, but a worker saves both digests when it publishes its pair, and not before.
CREATE OR REPLACE FUNCTION public.protect_recorded_vmcores() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_open boolean;
    v_result text;
    v_published text[] := ARRAY['state', 'published_at', 'captured_at', 'raw_version_id',
                                'redacted_version_id', 'raw_sha256', 'redacted_sha256'];
    v_key text := '/runs/' || NEW.run_id || '/vmcore-' || NEW.method || '-' || NEW.id;
BEGIN
    IF NOT pg_has_role(session_user, 'kdive_worker', 'member')
       OR pg_has_role(session_user, 'kdive_reconciler', 'member') THEN
        RETURN NEW;
    END IF;
    SELECT e.closed_at IS NULL, e.result INTO v_open, v_result
    FROM public.effects AS e JOIN public.jobs AS j ON j.id = e.job_id
    WHERE e.id = NEW.change_id AND e.operation = 'capture_vmcore'
      AND j.id = NEW.job_id AND j.attempt = NEW.job_attempt
      AND j.claim_number = e.claim_number AND j.state = 'running'
      AND j.payload->>'run_id' = NEW.run_id::text AND j.payload->>'method' = NEW.method;
    IF TG_OP = 'INSERT' THEN
        IF v_open AND NEW.state = 'capturing' AND NOT NEW.legacy
           AND right(NEW.raw_key, length(v_key)) = v_key
           AND NEW.redacted_key = NEW.raw_key || '-redacted'
           AND num_nonnulls(NEW.published_at, NEW.captured_at, NEW.raw_version_id,
                            NEW.redacted_version_id, NEW.raw_tombstone_version_id,
                            NEW.redacted_tombstone_version_id, NEW.retry_at,
                            NEW.raw_sha256, NEW.redacted_sha256) = 0 THEN
            RETURN NEW;
        END IF;
    ELSIF NOT v_open AND v_result = 'completed'
          AND OLD.state = 'capturing' AND NEW.state = 'published'
          AND num_nulls(NEW.raw_sha256, NEW.redacted_sha256) = 0
          AND to_jsonb(NEW) - v_published = to_jsonb(OLD) - v_published THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'a worker may only record and publish the vmcore of a running capture'
        USING ERRCODE = '42501';
END
$$;
