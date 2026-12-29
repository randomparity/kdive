-- Record a debugger call before it is made (#3989).
--
-- 'capture_vmcore' comes from 0228. Only a service makes the debugger's changes, and no job does.

ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check CHECK (operation IN (
        'provision', 'teardown', 'authorize_ssh_key', 'install', 'boot',
        'power_on', 'power_off', 'power_cycle', 'power_reset', 'force_crash', 'diagnostic_sysrq',
        'capture_vmcore',
        'debug_attach', 'debug_continue', 'debug_interrupt', 'debug_step', 'debug_breakpoint',
        'debug_watchpoint', 'debug_detach'
    )),
    DROP CONSTRAINT effects_one_owner,
    ADD CONSTRAINT effects_one_owner CHECK (
        CASE WHEN pg_catalog.starts_with(operation, 'debug_')
             THEN service_run IS NOT NULL AND num_nonnulls(job_id, claim_number, worker) = 0
             ELSE service_run IS NULL AND num_nulls(job_id, claim_number, worker) = 0
        END
    );
