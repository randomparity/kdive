-- Keep the position of console rotation in the database (#3989, ADR 0273).
--
-- It was an object in the store, written after the rows of the parts. Now the worker saves both in
-- one transaction that also checks its claim. held_back is guest text that is not yet in a part and
-- may hold a secret, so only the worker may read it.

CREATE TABLE public.console_cursors (
    system_id uuid PRIMARY KEY REFERENCES public.systems (id) ON DELETE CASCADE,
    file_offset bigint NOT NULL CHECK (file_offset >= 0),
    held_back bytea NOT NULL,
    next_index integer NOT NULL CHECK (next_index >= 0),
    generation integer NOT NULL CHECK (generation >= 0),
    boot_id text NOT NULL
);

GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.console_cursors TO kdive_worker;
-- The reconciler deletes the rows of Systems that are gone, also after a worker died.
GRANT SELECT (system_id), DELETE ON TABLE public.console_cursors TO kdive_reconciler;

-- The old positions cannot be read here. No boot is called 'before-0222', so the next rotation of a
-- System with parts starts a new generation and saves the log of the running boot again.
INSERT INTO public.console_cursors
    (system_id, file_offset, held_back, next_index, generation, boot_id)
SELECT a.owner_id, 0, '', 0,
       max(substring(a.object_key FROM '/console-part-([0-9]+)-[0-9]+$')::integer), 'before-0222'
FROM public.artifacts AS a
JOIN public.systems AS s ON s.id = a.owner_id
WHERE a.owner_kind = 'systems'
  AND a.object_key ~ '^local/systems/[^/]+/console-part-[0-9]+-[0-9]+$'
  AND s.state <> 'torn_down'
GROUP BY a.owner_id;

-- The worker now reads the boot together with the log and refuses a job that names one.
UPDATE public.jobs SET payload = payload - 'boot_id'
WHERE kind = 'console_rotate' AND state IN ('queued', 'running');
