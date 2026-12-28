-- Record a diagnostic SysRq command before its provider call (#3989).

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'boot', 'debug_detach',
        'power_on', 'power_off', 'power_cycle', 'power_reset', 'force_crash', 'diagnostic_sysrq'
    ));

-- The workers are stopped during this migration (docs/operating/install.md). A SysRq job that is
-- still marked as running was therefore cut off, and one that waits after a counted attempt had
-- failed. Nobody recorded whether the guest got the command, so the job ends here.
DO $$
DECLARE
    v_failed bigint;
BEGIN
    UPDATE public.jobs
    SET state = 'failed', error_category = 'infrastructure_failure',
        failure_context = failure_context || pg_catalog.jsonb_build_object(
            'failure_detail_reason', 'sysrq_not_repeated',
            'failure_message', 'this command was unfinished when KDIVE was upgraded, and the guest '
                'may have run it; call control.diagnostic_sysrq again if it is needed')
    WHERE kind = 'diagnostic_sysrq' AND (state = 'running' OR (state = 'queued' AND attempt > 0));
    GET DIAGNOSTICS v_failed = ROW_COUNT;
    RAISE LOG 'migration 0227 failed % unfinished diagnostic_sysrq jobs', v_failed;
END
$$;
