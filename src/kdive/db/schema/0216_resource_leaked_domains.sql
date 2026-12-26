-- 0216_resource_leaked_domains.sql — remember the leaked domains of a host (#3941, ADR 0111).
--
-- Maps a domain name to 'removing', 'uninspected' or 'inspected'. The first two stop new placement
-- on the host. ``cordoned`` stays the operator's own switch.
ALTER TABLE public.resources
    ADD COLUMN leaked_domains jsonb NOT NULL DEFAULT '{}'::jsonb
    CONSTRAINT resources_leaked_domains_object
    CHECK (pg_catalog.jsonb_typeof(leaked_domains) = 'object');
