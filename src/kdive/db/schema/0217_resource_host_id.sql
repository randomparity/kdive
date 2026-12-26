-- 0217_resource_host_id.sql — the last KDIVE host ID that a host reported (#3941, ADR 0903).
--
-- NULL means that the host reported none, or was not read yet. No constraint makes it unique: two
-- rows with the same ID are how KDIVE sees that they are one machine.
ALTER TABLE public.resources
    ADD COLUMN host_id uuid;
