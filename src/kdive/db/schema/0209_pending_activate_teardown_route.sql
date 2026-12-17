-- #3808: admin teardown may route to the owner of a suspended PREPARE.
-- The lookup grants no provider mutation, adoption, cleanup credit, or job recycle.
CREATE FUNCTION public.resolve_pending_activate_teardown_dispatch_binding(p_system_id uuid)
RETURNS TABLE (activation_id uuid, run_id uuid, plan_identity text, provider_kind text,
               authority_instance text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' VOLATILE AS $$
BEGIN
    IF NOT pg_try_advisory_xact_lock(hashtextextended('kdive:system:' || p_system_id, 2125))
       OR NOT pg_try_advisory_xact_lock(hashtextextended('kdive:system:' || p_system_id, 2126))
    THEN RETURN; END IF;

    RETURN QUERY
    WITH newest AS (
        SELECT x.* FROM public.external_boot_activations AS x
        WHERE x.system_id = p_system_id ORDER BY x.created_at DESC, x.id DESC LIMIT 1
    )
    SELECT x.id, x.run_id, x.plan_identity, pending.provider_kind, pending.authority_instance
    FROM newest AS x
    JOIN public.systems AS sy ON sy.id = x.system_id
    JOIN public.external_boot_authorities AS pending
      ON (pending.system_id, pending.allocation_id, pending.activation_id, pending.run_id,
          pending.plan_identity) = (sy.id, sy.allocation_id, x.id, x.run_id, x.plan_identity)
    JOIN public.jobs AS boot ON boot.id = pending.job_id AND boot.attempt >= pending.job_attempt
    JOIN public.external_boot_authority_counters AS counter
      ON (counter.system_id, counter.last_generation) = (sy.id, pending.generation)
    JOIN public.external_boot_authority_journal_heads AS h
      ON (h.system_id, h.authority_instance, h.authority_id, h.generation) =
         (sy.id, pending.authority_instance, pending.id, pending.generation)
    JOIN public.external_boot_authorities AS previous
      ON previous.id::text = h.suspended_operation->>'authority_id'
     AND previous.generation::text = h.suspended_operation->>'generation'
     AND (previous.system_id, previous.allocation_id, previous.activation_id, previous.run_id,
          previous.plan_identity, previous.provider_kind, previous.authority_instance, previous.job_id) =
         (pending.system_id, pending.allocation_id, pending.activation_id, pending.run_id,
          pending.plan_identity, pending.provider_kind, pending.authority_instance, pending.job_id)
    JOIN public.external_boot_authority_acknowledgements AS ack
      ON (ack.authority_id, ack.generation, ack.system_id, ack.authority_instance,
          ack.operation_identity, ack.operation_digest) =
         (previous.id, previous.generation, previous.system_id, previous.authority_instance,
          previous.operation_identity, previous.operation_digest)
    CROSS JOIN LATERAL public.derive_external_boot_preparation_binding(jsonb_build_object(
        'authority_id', previous.id, 'generation', previous.generation,
        'system_id', sy.id, 'activation_id', x.id, 'run_id', x.run_id,
        'plan_identity', x.plan_identity, 'purpose', previous.purpose,
        'provider_kind', previous.provider_kind, 'authority_instance', previous.authority_instance,
        'worker_incarnation', previous.worker_incarnation, 'root_operation', previous.operation,
        'root_operation_identity', previous.operation_identity,
        'root_operation_digest', previous.operation_digest
    ), 'prepare') AS derived
    WHERE x.state = 'preparing' AND x.recovery_point IS NULL AND NOT x.cleanup_complete
      AND x.materialization->>'plan_identity' = x.plan_identity
      AND sy.state NOT IN ('torn_down', 'reprovisioning')
      AND pending.state = 'allocating' AND pending.purpose = 'activate' AND pending.operation = 'activate'
      AND boot.kind = 'boot' AND boot.payload->>'run_id' = x.run_id::text
      AND boot.payload->'external_boot_authority_v1' = jsonb_build_object(
          'activation_id', x.id, 'run_id', x.run_id, 'system_id', sy.id,
          'plan_identity', x.plan_identity, 'purpose', pending.purpose,
          'provider_kind', pending.provider_kind, 'authority_instance', pending.authority_instance,
          'operation', pending.operation, 'operation_identity', pending.operation_identity)
      AND 'sha256:' || encode(sha256(
          convert_to('kdive-external-boot-plan-v1', 'UTF8') || decode('00', 'hex') ||
          convert_to(public.canonical_external_boot_authority_json(
              boot.payload->'external_boot_plan_v1'), 'UTF8')), 'hex') = x.plan_identity
      AND previous.state = 'superseded' AND previous.generation < pending.generation
      AND previous.purpose = 'activate' AND previous.operation = 'activate'
      AND h.pending_takeover @> jsonb_build_object(
          'authority_id', pending.id, 'generation', pending.generation, 'attempt_id', pending.id,
          'operation_identity', pending.operation_identity, 'request_digest', pending.operation_digest)
      AND h.suspended_operation @> jsonb_build_object(
          'phase', 'observed', 'operation', 'prepare', 'purpose', 'activate',
          'system_id', sy.id, 'activation_id', x.id, 'run_id', x.run_id, 'plan_identity', x.plan_identity,
          'provider_kind', previous.provider_kind, 'authority_instance', previous.authority_instance,
          'operation_identity', derived.operation_identity, 'request_digest', derived.operation_digest)
      AND h.head_record @> jsonb_build_object(
          'sequence', h.sequence, 'phase', h.phase, 'system_id', sy.id, 'activation_id', x.id,
          'purpose', 'activate', 'run_id', x.run_id, 'plan_identity', x.plan_identity,
          'provider_kind', pending.provider_kind, 'authority_instance', pending.authority_instance)
      AND h.digest = 'sha256:' || encode(sha256(convert_to(
          public.canonical_external_boot_authority_json(h.head_record), 'UTF8')), 'hex')
      AND (
          (h.phase = 'observed'
           AND h.operation_identity = derived.operation_identity
           AND (h.pending_takeover->>'watermark_sequence')::bigint < h.sequence
           AND h.head_record @> jsonb_build_object(
               'authority_id', previous.id, 'generation', previous.generation, 'operation', 'prepare',
               'operation_identity', derived.operation_identity, 'operation_digest', derived.operation_digest,
               'attempt_id', h.suspended_operation->>'attempt_id')
           AND h.head_record #>> '{observation,category}' IN ('absent','target')
           AND h.head_record #>> '{observation,composite_state}' = 'sha256:' || encode(sha256(
               convert_to('kdive-external-boot-preparation-receipt-v1','UTF8') || decode('00','hex') ||
               convert_to(public.canonical_external_boot_authority_json(jsonb_build_object(
                   'state','absent', 'binding',jsonb_build_object('system_id',sy.id,'run_id',x.run_id,'activation_id',x.id),
                   'plan_identity',x.plan_identity, 'authority',jsonb_build_object('ref',
                       format('authority/%s/%s/%s',previous.id,previous.generation,h.suspended_operation->>'attempt_id')),
                   'operation_identity',derived.operation_identity,'materialization',NULL,'recovery_point',NULL
               )), 'UTF8')), 'hex'))
          OR
          (h.phase = 'watermark-installed'
           AND h.operation_identity = pending.operation_identity
           AND h.pending_takeover @> jsonb_build_object('watermark_sequence',h.sequence,'watermark_digest',h.digest)
           AND h.head_record @> jsonb_build_object(
               'authority_id',pending.id,'generation',pending.generation,'attempt_id',pending.id,
               'operation','activate','operation_identity',pending.operation_identity,
               'operation_digest',pending.operation_digest))
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authorities AS other
          WHERE other.system_id = sy.id AND other.id <> pending.id
            AND (other.state IN ('current','allocating')
                 OR (other.activation_id = x.id AND other.state <> 'superseded'))
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authority_journal_heads AS other
          WHERE other.system_id = sy.id AND other.authority_instance <> pending.authority_instance
            AND other.pending_takeover IS NOT NULL
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_activation_settlements AS settlement
          WHERE settlement.activation_id = x.id AND settlement.settled_at IS NOT NULL
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authority_acknowledgements AS a
          WHERE a.authority_id = pending.id
      );
END;
$$;

REVOKE ALL ON FUNCTION public.resolve_pending_activate_teardown_dispatch_binding(uuid) FROM PUBLIC,
    kdive_worker, kdive_reconciler, kdive_lifecycle_witness, kdive_provider_authority;
GRANT EXECUTE ON FUNCTION public.resolve_pending_activate_teardown_dispatch_binding(uuid) TO kdive_server;
