-- Keep an object as long as a signed download link to it is valid (#3942, ADR 0902).
--
-- A row says that a link to the object is valid until a time, or that the removal of the object has
-- begun. A removal begins only when no link is valid, and no link is given after that. This is not a
-- column of artifacts or image_catalog, because a link can outlive the row of its image.

CREATE TABLE public.object_downloads (
    object_key text PRIMARY KEY,
    protected_until timestamptz,
    removal_started_at timestamptz,
    CHECK (num_nonnulls(protected_until, removal_started_at) = 1)
);

-- The server gives links and also removes objects, in ops.reconcile_now.
GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.object_downloads
    TO kdive_server, kdive_worker, kdive_reconciler;
