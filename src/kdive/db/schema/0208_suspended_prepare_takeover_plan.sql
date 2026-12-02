-- Restore the plan for an interrupted prepare under an authenticated teardown watermark (#3806).
CREATE OR REPLACE FUNCTION public.resolve_allocating_external_boot_preparation_plan(
    p_peer_incarnation text, p_authority_id uuid, p_generation bigint
) RETURNS jsonb
LANGUAGE sql SECURITY DEFINER SET search_path = '' STABLE AS $$
    WITH claimant AS (
        SELECT a.*
        FROM public.external_boot_authorities AS a
        JOIN public.worker_incarnations AS w ON w.incarnation = a.worker_incarnation
        JOIN public.jobs AS j ON j.id = a.job_id AND j.attempt = a.job_attempt
        WHERE pg_has_role(session_user, 'kdive_provider_authority', 'member')
          AND w.incarnation = p_peer_incarnation AND w.state = 'active' AND w.fence_protocol = 4
          AND a.id = p_authority_id AND a.generation = p_generation
          AND a.state IN ('allocating', 'current')
          AND j.state = 'running' AND j.worker_id = p_peer_incarnation
          AND j.lease_expires_at > clock_timestamp()
    ),
    pending_prepare AS (
        SELECT original.*, activation.materialization
        FROM claimant AS a
        JOIN public.external_boot_authority_journal_heads AS h
          ON (h.system_id, h.authority_instance) = (a.system_id, a.authority_instance)
        JOIN public.external_boot_authorities AS original
          ON original.id::text = h.suspended_operation->>'authority_id'
         AND original.generation::text = h.suspended_operation->>'generation'
        JOIN public.external_boot_activations AS activation ON activation.id = original.activation_id
        WHERE a.purpose = 'teardown' AND a.operation = 'teardown' AND a.state = 'allocating'
          AND h.pending_takeover->>'authority_id' = a.id::text
          AND h.pending_takeover->>'generation' = a.generation::text
          AND h.pending_takeover->>'operation_identity' = a.operation_identity
          AND h.pending_takeover->>'request_digest' = a.operation_digest
          AND h.phase <> 'takeover-superseded'
          AND h.suspended_operation->>'purpose' = 'activate'
          AND h.suspended_operation->>'operation' = 'prepare'
          AND h.suspended_operation->>'system_id' = a.system_id::text
          AND h.suspended_operation->>'activation_id' = a.activation_id::text
          AND h.suspended_operation->>'run_id' = a.run_id::text
          AND h.suspended_operation->>'provider_kind' = a.provider_kind
          AND h.suspended_operation->>'authority_instance' = a.authority_instance
          AND h.suspended_operation->>'plan_identity' = a.plan_identity
          AND original.purpose = 'activate' AND original.operation = 'activate'
          AND original.state = 'superseded' AND original.generation < a.generation
          AND (original.system_id, original.activation_id, original.run_id, original.plan_identity,
               original.provider_kind, original.authority_instance, original.allocation_id) =
              (a.system_id, a.activation_id, a.run_id, a.plan_identity,
               a.provider_kind, a.authority_instance, a.allocation_id)
          AND (activation.system_id, activation.run_id, activation.plan_identity) =
              (original.system_id, original.run_id, original.plan_identity)
          AND activation.materialization->>'plan_identity' = a.plan_identity
          AND activation.materialization #>> '{ownership,system_id}' = a.system_id::text
          AND activation.materialization #>> '{ownership,run_id}' = a.run_id::text
          AND EXISTS (
              SELECT 1 FROM public.derive_external_boot_preparation_binding(
                  jsonb_build_object(
                      'authority_id', original.id, 'generation', original.generation,
                      'system_id', original.system_id, 'activation_id', original.activation_id,
                      'run_id', original.run_id, 'plan_identity', original.plan_identity,
                      'purpose', original.purpose, 'provider_kind', original.provider_kind,
                      'authority_instance', original.authority_instance,
                      'worker_incarnation', original.worker_incarnation,
                      'root_operation', original.operation,
                      'root_operation_identity', original.operation_identity,
                      'root_operation_digest', original.operation_digest
                  ), 'prepare'
              ) AS derived
              WHERE derived.operation_identity = h.suspended_operation->>'operation_identity'
                AND derived.operation_digest = h.suspended_operation->>'request_digest'
          )
    ), suspended AS (
        SELECT * FROM pending_prepare
        UNION ALL
        -- After terminal projection clears suspended_operation, recheck the committed proof
        -- before physical reclamation. The service compares this owner to the exact file record.
        SELECT original.*, activation.materialization
        FROM claimant AS a
        JOIN public.external_boot_authority_acknowledgements AS ack ON ack.authority_id = a.id
        JOIN public.external_boot_authority_journal_heads AS h
          ON (h.system_id, h.authority_instance, h.generation, h.authority_id) =
             (a.system_id, a.authority_instance, a.generation, a.id)
        JOIN public.external_boot_activations AS activation ON activation.id = a.activation_id
        JOIN LATERAL (
            SELECT earlier.* FROM public.external_boot_authorities AS earlier
            JOIN public.external_boot_authority_acknowledgements AS earlier_ack
              ON earlier_ack.authority_id = earlier.id AND earlier_ack.generation = earlier.generation
            WHERE (earlier.system_id, earlier.activation_id, earlier.run_id, earlier.plan_identity,
                   earlier.provider_kind, earlier.authority_instance, earlier.allocation_id) =
                  (a.system_id, a.activation_id, a.run_id, a.plan_identity,
                   a.provider_kind, a.authority_instance, a.allocation_id)
              AND earlier.generation < a.generation AND earlier.state = 'superseded'
              AND earlier.purpose = 'activate' AND earlier.operation = 'activate'
            ORDER BY earlier.generation DESC LIMIT 1
        ) AS original ON true
        WHERE a.operation = 'teardown' AND a.purpose = 'teardown' AND a.state = 'current'
          AND a.provider_kind = 'local-libvirt'
          AND h.pending_takeover IS NULL AND h.suspended_operation IS NULL
    ), materializers AS (
        -- An adoption replaces two receipt fields. Only acknowledged activations on the same
        -- boot job can supply those fields; the job's current attempt may have advanced.
        SELECT a.*
        FROM suspended AS s
        JOIN public.external_boot_authorities AS a
          ON (a.job_id, a.system_id, a.allocation_id, a.run_id, a.activation_id,
              a.plan_identity, a.provider_kind, a.authority_instance) =
             (s.job_id, s.system_id, s.allocation_id, s.run_id, s.activation_id,
              s.plan_identity, s.provider_kind, s.authority_instance)
        JOIN public.external_boot_authority_acknowledgements AS ack
          ON (ack.authority_id, ack.generation, ack.system_id, ack.authority_instance,
              ack.operation_identity, ack.operation_digest) =
             (a.id, a.generation, a.system_id, a.authority_instance,
              a.operation_identity, a.operation_digest)
        WHERE a.operation = 'activate' AND a.purpose = 'activate' AND a.state = 'superseded'
          AND a.generation <= s.generation AND a.job_attempt <= s.job_attempt
    ), committed AS (
        SELECT audit.journal_sequence, audit.journal_digest, audit.authority_id,
               audit.generation, audit.operation_identity, audit.operation_digest,
               count(*) OVER () AS commits
        FROM materializers AS a
        JOIN public.external_boot_authority_audit AS audit
          ON (audit.authority_id, audit.generation, audit.job_id, audit.job_attempt,
              audit.system_id, audit.allocation_id, audit.run_id, audit.activation_id,
              audit.plan_identity, audit.provider_kind, audit.authority_instance,
              audit.worker_incarnation, audit.purpose) =
             (a.id, a.generation, a.job_id, a.job_attempt, a.system_id, a.allocation_id,
              a.run_id, a.activation_id, a.plan_identity, a.provider_kind, a.authority_instance,
              a.worker_incarnation, a.purpose)
        WHERE audit.operation = 'materialize' AND audit.outcome = 'result_committed'
    ), plan_owner AS (
        SELECT a.job_id, a.job_attempt, a.system_id, a.run_id, a.plan_identity, NULL::jsonb AS proof
        FROM claimant AS a WHERE a.purpose = 'activate' AND a.operation = 'activate'
        UNION ALL
        SELECT s.job_id, s.job_attempt, s.system_id, s.run_id, s.plan_identity,
               jsonb_build_object(
                   'prepare_owner', s.id, 'prepare_generation', s.generation,
                   'materialization', s.materialization, 'sequence', c.journal_sequence,
                   'digest', c.journal_digest, 'authority_id', c.authority_id,
                   'generation', c.generation, 'operation_identity', c.operation_identity,
                   'operation_digest', c.operation_digest, 'owners', (
                       SELECT jsonb_object_agg(m.generation::text, m.id)
                       FROM materializers AS m WHERE m.generation >= c.generation
                   )
               )
        FROM suspended AS s
        JOIN materializers AS owner ON owner.id = s.id
        JOIN committed AS c ON c.commits = 1 AND c.journal_sequence IS NOT NULL
           AND c.journal_digest IS NOT NULL
    )
    SELECT CASE WHEN a.proof IS NULL THEN j.payload->'external_boot_plan_v1' ELSE
        jsonb_build_object('plan', j.payload->'external_boot_plan_v1', 'commit', a.proof) END
    FROM plan_owner AS a
    JOIN public.jobs AS j ON j.id = a.job_id AND j.attempt >= a.job_attempt
    WHERE jsonb_typeof(j.payload->'external_boot_plan_v1') = 'object'
      AND j.payload #>> '{external_boot_plan_v1,ownership,system_id}' = a.system_id::text
      AND j.payload #>> '{external_boot_plan_v1,ownership,run_id}' = a.run_id::text
      AND 'sha256:' || encode(sha256(
          convert_to('kdive-external-boot-plan-v1', 'UTF8') || decode('00', 'hex') ||
          convert_to(public.canonical_external_boot_authority_json(
              j.payload->'external_boot_plan_v1'
          ), 'UTF8')
      ), 'hex') = a.plan_identity
$$;

-- Preserve the two 0197 routes and add the anchored same-job re-entry.
CREATE OR REPLACE FUNCTION public.resolve_external_boot_system_teardown_dispatch_binding(
    p_system_id uuid
) RETURNS TABLE (activation_id uuid, run_id uuid, plan_identity text, provider_kind text,
                 authority_instance text)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' VOLATILE AS $$
BEGIN
    RETURN QUERY
    WITH newest AS (
        SELECT activation.id, activation.run_id, activation.plan_identity, activation.state
        FROM public.external_boot_activations AS activation
        WHERE activation.system_id = p_system_id
        ORDER BY activation.created_at DESC, activation.id DESC
        LIMIT 1
    )
    SELECT newest.id, newest.run_id, newest.plan_identity,
           authority.provider_kind, authority.authority_instance
    FROM newest
    JOIN LATERAL (
        SELECT a.provider_kind, a.authority_instance
        FROM public.external_boot_authorities AS a
        WHERE a.activation_id = newest.id
          AND a.system_id = p_system_id
          AND a.run_id = newest.run_id
          AND a.plan_identity = newest.plan_identity
          AND a.state IN ('current', 'retired')
        ORDER BY a.generation DESC
        LIMIT 1
    ) AS authority ON true
    WHERE newest.state <> 'torn_down'
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_activation_settlements AS settlement
          WHERE settlement.activation_id = newest.id AND settlement.settled_at IS NOT NULL
      )
    UNION ALL
    SELECT newest.id, newest.run_id, newest.plan_identity,
           job.payload #>> '{external_boot_authority_v1,provider_kind}',
           job.payload #>> '{external_boot_authority_v1,authority_instance}'
    FROM newest
    JOIN public.jobs AS job
      ON job.kind = 'boot'
     AND job.payload ->> 'run_id' = newest.run_id::text
     AND job.payload #>> '{external_boot_authority_v1,activation_id}' = newest.id::text
     AND job.payload #>> '{external_boot_authority_v1,run_id}' = newest.run_id::text
     AND job.payload #>> '{external_boot_authority_v1,system_id}' = p_system_id::text
     AND job.payload #>> '{external_boot_authority_v1,plan_identity}' = newest.plan_identity
     AND job.payload #>> '{external_boot_authority_v1,purpose}' = 'activate'
    WHERE newest.state = 'preparing'
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authorities AS a WHERE a.activation_id = newest.id
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_activation_settlements AS settlement
          WHERE settlement.activation_id = newest.id AND settlement.settled_at IS NOT NULL
      );
    IF FOUND THEN RETURN; END IF;
    -- Serialize the fallback with authority allocation and journal completion through the
    -- caller's recycle transaction. Contention is a refusal; the next statement takes a
    -- fresh snapshot after both locks. Ordinary dispatch above acquires no extra locks.
    IF NOT EXISTS (
        SELECT 1 FROM public.jobs AS retry
        WHERE retry.dedup_key = p_system_id::text || ':teardown' AND retry.kind = 'teardown'
          AND retry.state = 'running' AND retry.attempt = retry.max_attempts
          AND retry.lease_expires_at < clock_timestamp()
    ) THEN RETURN; END IF;
    IF NOT pg_try_advisory_xact_lock(hashtextextended('kdive:system:' || p_system_id::text, 2125))
    THEN RETURN; END IF;
    IF NOT pg_try_advisory_xact_lock(hashtextextended('kdive:system:' || p_system_id::text, 2126))
    THEN RETURN; END IF;

    RETURN QUERY
    WITH newest AS (
        SELECT activation.id, activation.run_id, activation.plan_identity, activation.state
        FROM public.external_boot_activations AS activation
        WHERE activation.system_id = p_system_id
        ORDER BY activation.created_at DESC, activation.id DESC
        LIMIT 1
    )
    -- A fresh admin may recycle only the same unacknowledged, expired job. This route
    -- does not acknowledge its authority, complete cleanup or authorize capacity release.
    SELECT newest.id, newest.run_id, newest.plan_identity, t.provider_kind, t.authority_instance
    FROM newest
    JOIN public.systems AS sy ON sy.id = p_system_id
    JOIN public.external_boot_authorities AS t
      ON (t.activation_id, t.run_id, t.plan_identity, t.system_id, t.allocation_id) =
         (newest.id, newest.run_id, newest.plan_identity, sy.id, sy.allocation_id)
    JOIN public.external_boot_authority_counters AS counter
      ON (counter.system_id, counter.last_generation) = (t.system_id, t.generation)
    JOIN public.jobs AS j ON (j.id, j.attempt, j.worker_id) =
                             (t.job_id, t.job_attempt, t.worker_incarnation)
    JOIN public.external_boot_authority_journal_heads AS h
      ON (h.authority_instance, h.system_id, h.authority_id, h.generation) =
         (t.authority_instance, t.system_id, t.id, t.generation)
    JOIN public.external_boot_authorities AS original
      ON original.id::text = h.suspended_operation->>'authority_id'
     AND original.generation::text = h.suspended_operation->>'generation'
     AND (original.system_id, original.allocation_id, original.activation_id, original.run_id,
          original.plan_identity, original.provider_kind, original.authority_instance) =
         (t.system_id, t.allocation_id, t.activation_id, t.run_id, t.plan_identity,
          t.provider_kind, t.authority_instance)
    WHERE newest.state = 'preparing' AND sy.state NOT IN ('torn_down', 'reprovisioning')
      AND t.provider_kind = 'local-libvirt' AND t.state = 'allocating'
      AND t.purpose = 'teardown' AND t.operation = 'teardown'
      AND j.kind = 'teardown' AND j.state = 'running' AND j.attempt = j.max_attempts
      AND j.lease_expires_at <= clock_timestamp() AND j.dedup_key = sy.id::text || ':teardown'
      AND j.payload = jsonb_build_object('system_id', sy.id, 'external_boot_authority_v1',
          jsonb_build_object('activation_id', t.activation_id, 'run_id', t.run_id,
              'system_id', sy.id, 'plan_identity', t.plan_identity, 'purpose', t.purpose,
              'provider_kind', t.provider_kind, 'authority_instance', t.authority_instance,
              'operation', t.operation, 'operation_identity', t.operation_identity))
      AND h.phase = 'watermark-installed' AND h.operation_identity = t.operation_identity
      AND h.pending_takeover = jsonb_build_object(
          'authority_id', t.id, 'generation', t.generation, 'operation_identity', t.operation_identity,
          'attempt_id', t.id, 'request_digest', t.operation_digest,
          'watermark_sequence', h.sequence, 'watermark_digest', h.digest)
      AND h.head_record @> jsonb_build_object(
          'authority_id', t.id, 'generation', t.generation, 'attempt_id', t.id,
          'system_id', sy.id, 'run_id', t.run_id, 'activation_id', t.activation_id,
          'plan_identity', t.plan_identity, 'purpose', t.purpose, 'operation', t.operation,
          'operation_identity', t.operation_identity, 'operation_digest', t.operation_digest,
          'provider_kind', t.provider_kind, 'authority_instance', t.authority_instance,
          'phase', h.phase, 'sequence', h.sequence)
      AND h.digest = 'sha256:' || encode(sha256(convert_to(
          public.canonical_external_boot_authority_json(h.head_record), 'UTF8')), 'hex')
      AND original.purpose = 'activate' AND original.operation = 'activate'
      AND original.state = 'superseded' AND original.generation < t.generation
      AND h.suspended_operation @> jsonb_build_object(
          'purpose', 'activate', 'operation', 'prepare', 'phase', 'mutation-started',
          'system_id', sy.id, 'run_id', t.run_id, 'activation_id', t.activation_id,
          'plan_identity', t.plan_identity, 'provider_kind', t.provider_kind,
          'authority_instance', t.authority_instance)
      AND EXISTS (
          SELECT 1 FROM public.derive_external_boot_preparation_binding(
              jsonb_build_object(
                  'authority_id', original.id, 'generation', original.generation,
                  'system_id', original.system_id, 'activation_id', original.activation_id,
                  'run_id', original.run_id, 'plan_identity', original.plan_identity,
                  'purpose', original.purpose, 'provider_kind', original.provider_kind,
                  'authority_instance', original.authority_instance,
                  'worker_incarnation', original.worker_incarnation,
                  'root_operation', original.operation,
                  'root_operation_identity', original.operation_identity,
                  'root_operation_digest', original.operation_digest
              ), 'prepare'
          ) AS derived
          WHERE derived.operation_identity = h.suspended_operation->>'operation_identity'
            AND derived.operation_digest = h.suspended_operation->>'request_digest'
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authorities AS other
          WHERE other.activation_id = newest.id AND other.id <> t.id AND other.state <> 'superseded'
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authority_journal_heads AS other
          WHERE other.system_id = sy.id AND other.authority_instance <> t.authority_instance
            AND other.pending_takeover IS NOT NULL
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_authority_acknowledgements AS ack
          WHERE ack.authority_id = t.id
      )
      AND NOT EXISTS (
          SELECT 1 FROM public.external_boot_activation_settlements AS settlement
          WHERE settlement.activation_id = newest.id AND settlement.settled_at IS NOT NULL
      )
    FOR UPDATE OF j SKIP LOCKED;
END;
$$;
