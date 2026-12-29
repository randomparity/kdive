-- Record a forced crash before its provider call, and whether the guest crashed (#3989).

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'boot', 'debug_detach',
        'power_on', 'power_off', 'power_cycle', 'power_reset', 'force_crash'
    ));

-- One row for each call that should crash a guest. seen_at stays empty until the provider has
-- evidence that the guest crashed after mark, which names the moment before the call.
CREATE TABLE public.guest_crashes (
    id uuid PRIMARY KEY REFERENCES public.effects (id),
    system_id uuid NOT NULL REFERENCES public.systems (id),
    mark text NOT NULL,
    seen_at timestamptz
);
CREATE INDEX guest_crashes_system_id_idx ON public.guest_crashes (system_id);

GRANT SELECT, INSERT, UPDATE (seen_at) ON TABLE public.guest_crashes TO kdive_worker;
-- The reconciler goes on asking after the job has ended. An on-demand pass has the server role.
GRANT SELECT, UPDATE (seen_at) ON TABLE public.guest_crashes TO kdive_reconciler, kdive_server;

-- The workers are stopped during this migration (docs/operating/install.md). A crash job that is
-- still marked as running was therefore cut off, and one that waits after a counted attempt had
-- failed. Nobody recorded whether the guest was asked to crash, and a second request could damage a
-- dump that is being written. Its System stays as it is: one that is crashing has no row here, so it
-- is never called crashed.
DO $$
DECLARE
    v_failed bigint;
BEGIN
    UPDATE public.jobs
    SET state = 'failed', error_category = 'infrastructure_failure',
        failure_context = failure_context || pg_catalog.jsonb_build_object(
            'failure_detail_reason', 'crash_not_repeated',
            'failure_message', 'this forced crash was unfinished when KDIVE was upgraded, and the '
                'guest may have crashed; look at the console and at systems.get. If the System is '
                'crashing, call systems.reprovision or systems.teardown. Both lose what the guest '
                'still holds')
    WHERE kind = 'force_crash' AND (state = 'running' OR (state = 'queued' AND attempt > 0));
    GET DIAGNOSTICS v_failed = ROW_COUNT;
    RAISE LOG 'migration 0226 failed % unfinished force_crash jobs', v_failed;
END
$$;
