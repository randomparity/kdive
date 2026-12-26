-- 0219_ssh_key_changes.sql — let a job that adds an SSH key to a guest record that change (#3941).
--
-- begin_effect already lets a job start the change that its own kind names, so only the list of
-- operations grows.
ALTER TABLE public.effects
    DROP CONSTRAINT effects_operation_check,
    ADD CONSTRAINT effects_operation_check
        CHECK (operation IN ('provision', 'teardown', 'authorize_ssh_key'));
