-- #3796, ADR-0623. Drain the provider authority and its shielded requests before upgrading.
DO $$
DECLARE
    v_partial uuid;
BEGIN
    SELECT ownership.system_id INTO v_partial
    FROM public.authority_system_ownership AS ownership
    JOIN public.authority_system_attempts AS predecessor
      ON predecessor.id=ownership.current_attempt_id
    WHERE predecessor.state='terminal' AND predecessor.consumed_at IS NULL
      AND ownership.journal_sequence>predecessor.terminal_head_sequence
      AND ownership.journal_phase IN ('watermark-installed','takeover-superseded')
    LIMIT 1;
    IF FOUND THEN
        RAISE EXCEPTION 'partial confirmed authority takeover for System %', v_partial
            USING HINT='Drain authority requests and investigate the retained journal before retrying.';
    END IF;
END
$$;

-- Retained receipts and takeover records have only scalar fields. Encode values separately
-- so whitespace and escaping inside bindings survive; sort the ASCII field names.
CREATE FUNCTION public.authority_system_canonical_scalar_object(p_object jsonb)
RETURNS text LANGUAGE sql IMMUTABLE STRICT SET search_path = '' AS $$
    SELECT '{' || string_agg(to_jsonb(key)::text || ':' || value::text,','
                              ORDER BY key COLLATE "C") || '}'
    FROM jsonb_each(p_object)
$$;
REVOKE ALL ON FUNCTION public.authority_system_canonical_scalar_object(jsonb)
FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness,
     kdive_provider_authority;

-- Does the existing ownership head authenticate exactly the three non-mutating takeover
-- records of the preallocated successor following this immutable provision receipt?
CREATE FUNCTION public.authority_system_quarantine_takeover_matches(
    p_owner public.authority_system_ownership, p_attempt public.authority_system_attempts
) RETURNS boolean LANGUAGE plpgsql STABLE SET search_path = '' AS $$
DECLARE
    v_candidate public.authority_system_attempts%ROWTYPE;
    v_binding jsonb;
    v_expected_proof jsonb;
    v_observation_digest text;
    v_record jsonb;
    v_canonical text;
    v_phase text;
    v_sequence bigint := p_attempt.terminal_head_sequence;
    v_digest text := p_attempt.terminal_head_digest;
BEGIN
    IF (p_owner.state='teardown-requested' AND p_owner.first_activation_id IS NULL
        AND p_owner.current_attempt_id=p_attempt.id AND p_attempt.system_id=p_owner.system_id
        AND p_attempt.operation='provision' AND p_attempt.state='terminal'
        AND p_attempt.receipt_disposition='retained-quarantine' AND p_attempt.consumed_at IS NULL
        AND p_owner.journal_sequence-v_sequence=3
        AND p_owner.journal_phase='takeover-acknowledged') IS NOT TRUE THEN
        RETURN false;
    END IF;
    SELECT * INTO v_candidate FROM public.authority_system_attempts
    WHERE system_id=p_owner.system_id AND state='allocating' AND operation='provision'
      AND job_id=p_attempt.job_id AND job_attempt>p_attempt.job_attempt
      AND generation-p_attempt.generation=1;
    IF NOT FOUND THEN RETURN false; END IF;

    v_binding := jsonb_build_object(
        'system_id',p_owner.system_id, 'allocation_id',p_owner.allocation_id,
        'resource_id',p_owner.resource_id, 'provider_kind',p_owner.provider_kind,
        'resource_name',p_owner.resource_name, 'authority_instance',p_owner.authority_instance,
        'profile_identity',p_owner.profile_identity, 'root_identity',p_owner.root_identity,
        'bootstrap_identity',p_owner.bootstrap_identity, 'operation','provision');
    v_observation_digest := convert_from(p_attempt.receipt_bytes,'UTF8')::jsonb->>'observation_digest';
    v_expected_proof := v_binding || jsonb_build_object(
        'schema','authority-system-proof-v1','disposition','retained-quarantine',
        'authority_id',p_attempt.id,'attempt_id',p_attempt.request_attempt_id,
        'generation',p_attempt.generation,'operation_digest',p_attempt.operation_digest,
        'operation_identity',p_attempt.operation_identity,'observation_digest',v_observation_digest);
    IF (v_observation_digest ~ '^sha256:[0-9a-f]{64}$') IS NOT TRUE
       OR p_attempt.receipt_bytes IS DISTINCT FROM
          convert_to(public.authority_system_canonical_scalar_object(v_expected_proof),'UTF8')
       OR p_attempt.receipt_digest IS DISTINCT FROM 'sha256:' || encode(sha256(
           convert_to('kdive-authority-system-proof-v1','UTF8') || decode('00','hex') ||
           p_attempt.receipt_bytes),'hex') THEN
        RETURN false;
    END IF;

    v_binding := v_binding || jsonb_build_object(
        'schema','authority-system-journal-v1','authority_id',v_candidate.id,
        'attempt_id',v_candidate.request_attempt_id,'generation',v_candidate.generation,
        'operation_digest',v_candidate.operation_digest,
        'operation_identity',v_candidate.operation_identity,'observation',NULL,'outcome',NULL);
    FOREACH v_phase IN ARRAY ARRAY[
        'watermark-installed','takeover-superseded','takeover-acknowledged'
    ] LOOP
        v_sequence := v_sequence+1;
        v_record := v_binding || jsonb_build_object(
            'phase',v_phase,'sequence',v_sequence,'previous_digest',v_digest);
        v_canonical := public.authority_system_canonical_scalar_object(v_record);
        v_digest := 'sha256:' || encode(sha256(convert_to('kdive-authority-system-journal-v1',
            'UTF8') || decode('00','hex') || convert_to(v_canonical,'UTF8')),'hex');
    END LOOP;
    RETURN p_owner.journal_digest IS NOT DISTINCT FROM v_digest
       AND p_owner.journal_record IS NOT DISTINCT FROM
           v_record || jsonb_build_object('canonical_record',v_canonical);
END
$$;
REVOKE ALL ON FUNCTION public.authority_system_quarantine_takeover_matches(
    public.authority_system_ownership, public.authority_system_attempts)
FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness,
     kdive_provider_authority;

-- Preserve role grants and the intervening fixes to the three existing entry points.
DO $$
DECLARE
    v_change record;
    v_definition text;
BEGIN
    FOR v_change IN SELECT * FROM (VALUES
        ('public.resolve_allocating_authority_system_attempt(text,uuid,bigint)'::regprocedure,
         $old$      AND job.attempt=attempt.job_attempt AND job.lease_expires_at>clock_timestamp()$old$,
         $new$      AND job.attempt=attempt.job_attempt AND job.lease_expires_at>clock_timestamp()
      AND NOT EXISTS (
          SELECT 1 FROM public.authority_system_attempts AS predecessor
          WHERE predecessor.system_id=owner.system_id AND predecessor.state='terminal'
            AND predecessor.consumed_at IS NULL)$new$),
        ('public.advance_authority_system_journal_head(text,uuid,bigint,bigint,text,jsonb,bytea)'
         ::regprocedure,
         $old$    v_phase := p_record->>'phase';$old$,
         $new$    IF v_attempt.state='allocating' AND EXISTS (
        SELECT 1 FROM public.authority_system_attempts AS predecessor
        WHERE predecessor.system_id=v_system_id AND predecessor.state='terminal'
          AND predecessor.consumed_at IS NULL
    ) THEN
        RETURN QUERY SELECT 'superseded'::text,NULL::bigint,NULL::text; RETURN;
    END IF;
    v_phase := p_record->>'phase';$new$),
        ('public.repair_terminal_authority_system_attempts(integer)'::regprocedure,
         $old$           OR v_owner.journal_sequence<>v_attempt.terminal_head_sequence
           OR v_owner.journal_digest<>v_attempt.terminal_head_digest$old$,
         $new$           OR ((v_owner.journal_sequence IS DISTINCT FROM v_attempt.terminal_head_sequence
                OR v_owner.journal_digest IS DISTINCT FROM v_attempt.terminal_head_digest)
               AND NOT public.authority_system_quarantine_takeover_matches(v_owner,v_attempt))$new$)
    ) AS changes(signature, old_text, new_text)
    LOOP
        v_definition := pg_get_functiondef(v_change.signature);
        IF (length(v_definition)-length(replace(v_definition,v_change.old_text,'')))
            <>length(v_change.old_text) THEN
            RAISE EXCEPTION 'unexpected definition for % during quarantine takeover upgrade',
                v_change.signature;
        END IF;
        EXECUTE replace(v_definition,v_change.old_text,v_change.new_text);
    END LOOP;
END
$$;
