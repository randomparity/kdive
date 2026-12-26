-- 0218_resource_host_block.sql — close a host whose KDIVE host ID is not the accepted one (#3941,
-- ADR 0903).
--
-- A row without a `host_block` is open: it may take new work, if nothing else forbids it. Any other
-- row is closed. A duplicate keeps the ID too, because its guests occupy the same machine.
ALTER TABLE public.resources
    ADD COLUMN accepted_host_id uuid,
    ADD COLUMN host_block text DEFAULT 'not_read'
        CONSTRAINT resources_host_block_check
        CHECK (host_block IN ('not_read', 'missing', 'changed', 'duplicate')),
    ADD CONSTRAINT resources_open_has_host_id_check
        CHECK (host_block IS NOT NULL OR accepted_host_id IS NOT NULL);

-- Start from the IDs that the reconciler already read. Of several rows for one machine, one opens.
UPDATE public.resources
SET accepted_host_id = host_id, host_block = 'duplicate'
WHERE host_id IS NOT NULL;

UPDATE public.resources
SET host_block = NULL
WHERE id IN (
    SELECT DISTINCT ON (accepted_host_id) id
    FROM public.resources
    WHERE accepted_host_id IS NOT NULL
    ORDER BY accepted_host_id, cordoned, created_at, id
);

CREATE UNIQUE INDEX resources_one_open_row_per_host
    ON public.resources (accepted_host_id) WHERE host_block IS NULL;
