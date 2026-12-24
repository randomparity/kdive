-- Number every claim of a job (#3940).
--
-- A recycled job restarts its attempt count, so an earlier holder could match a later claim.
-- claim_number only rises. These functions now check it instead of the attempt:
-- heartbeat_worker_job, complete_worker_job, fail_worker_job and
-- commit_external_boot_authority_result. The other functions that finish external-boot and
-- authority jobs still check the attempt, and change nothing without a current authority for it.

ALTER TABLE public.jobs
    ADD COLUMN claim_number integer NOT NULL DEFAULT 0 CHECK (claim_number >= 0);

-- Stop the server, reconciler and workers first: older code rejects job rows with this column.
-- A job already running gets the number its worker knows, the attempt it was given. Triggers are
-- off so that this does not change updated_at.
ALTER TABLE public.jobs DISABLE TRIGGER USER;
UPDATE public.jobs SET claim_number = attempt WHERE attempt > 0;
ALTER TABLE public.jobs ENABLE TRIGGER USER;

DO $migration$
DECLARE
    v_function regprocedure;
    v_definition text;
    v_fence constant text := 'attempt = p_attempt';
    v_claim constant text := E'        attempt = attempt + 1,\n';
    v_boot_claim constant text := E'       OR v_job.attempt <> p_attempt THEN\n';
    v_boot_repeat constant text := E'       OR v_job.attempt <> p_attempt\n';
    v_build_use constant text := E'      AND attempt = p_attempt;\n    RETURN true;';
BEGIN
    v_function := 'public.claim_worker_job(text,bytea,interval,text[])'::regprocedure;
    v_definition := pg_get_functiondef(v_function);
    IF cardinality(string_to_array(v_definition, v_claim)) <> 2 THEN
        RAISE EXCEPTION 'worker claim has an unexpected shape for %', v_function;
    END IF;
    EXECUTE replace(
        v_definition, v_claim, v_claim || E'        claim_number = claim_number + 1,\n'
    );

    FOREACH v_function IN ARRAY ARRAY[
        'public.heartbeat_worker_job(uuid,bytea,integer,interval)'::regprocedure,
        'public.complete_worker_job(uuid,bytea,integer,text)'::regprocedure,
        'public.fail_worker_job(uuid,bytea,integer,text,jsonb,boolean)'::regprocedure
    ] LOOP
        v_definition := pg_get_functiondef(v_function);
        -- A build use has no claim number; the job row is locked and already checked here.
        v_definition := replace(
            v_definition, v_build_use,
            E'      AND attempt = (SELECT j.attempt FROM public.jobs AS j WHERE j.id = p_job_id);\n'
            '    RETURN true;'
        );
        IF cardinality(string_to_array(v_definition, v_fence)) <> (
            CASE WHEN v_definition LIKE '%investigation_build_uses%' THEN 3 ELSE 2 END
        ) THEN
            RAISE EXCEPTION 'worker job fence has an unexpected shape for %', v_function;
        END IF;
        v_definition := replace(v_definition, v_fence, 'claim_number = p_claim_number');
        v_definition := replace(v_definition, 'p_attempt', 'p_claim_number');
        -- An input parameter cannot be renamed in place, so the function is replaced.
        EXECUTE format('DROP FUNCTION %s', v_function);
        EXECUTE v_definition;
    END LOOP;

    -- A Run's boot jobs share one row, which is recycled. The authority records the attempt, so
    -- the rest of the function takes that from the job once the claim is checked.
    v_function := 'public.commit_external_boot_authority_result(bytea,uuid,integer,uuid,bigint,'
        'uuid,uuid,uuid,text,text,text,text,text,text,bigint,text,text,jsonb)';
    v_definition := pg_get_functiondef(v_function);
    IF cardinality(string_to_array(v_definition, v_boot_claim)) <> 2
       OR cardinality(string_to_array(v_definition, v_boot_repeat)) <> 2
       OR cardinality(string_to_array(v_definition, 'p_attempt')) <> 10 THEN
        RAISE EXCEPTION 'external boot commit has an unexpected shape for %', v_function;
    END IF;
    v_definition := replace(
        v_definition, v_boot_claim, replace(v_boot_claim, 'attempt <> p_attempt',
        'claim_number <> p_claim_number')
    );
    v_definition := replace(v_definition, v_boot_repeat, '');
    v_definition := replace(v_definition, 'p_attempt integer', 'p_claim_number integer');
    v_definition := replace(
        v_definition, 'p_attempt IS NULL OR p_attempt <= 0',
        'p_claim_number IS NULL OR p_claim_number <= 0'
    );
    v_definition := replace(v_definition, 'p_attempt', 'v_job.attempt');
    EXECUTE format('DROP FUNCTION %s', v_function);
    EXECUTE v_definition;
END
$migration$;

REVOKE ALL ON FUNCTION
    public.heartbeat_worker_job(uuid, bytea, integer, interval),
    public.complete_worker_job(uuid, bytea, integer, text),
    public.fail_worker_job(uuid, bytea, integer, text, jsonb, boolean),
    public.commit_external_boot_authority_result(
        bytea, uuid, integer, uuid, bigint, uuid, uuid, uuid, text, text, text, text, text, text,
        bigint, text, text, jsonb
    )
FROM PUBLIC, kdive_server, kdive_reconciler, kdive_lifecycle_witness;
GRANT EXECUTE ON FUNCTION
    public.heartbeat_worker_job(uuid, bytea, integer, interval),
    public.complete_worker_job(uuid, bytea, integer, text),
    public.fail_worker_job(uuid, bytea, integer, text, jsonb, boolean),
    public.commit_external_boot_authority_result(
        bytea, uuid, integer, uuid, bigint, uuid, uuid, uuid, text, text, text, text, text, text,
        bigint, text, text, jsonb
    )
TO kdive_worker;
