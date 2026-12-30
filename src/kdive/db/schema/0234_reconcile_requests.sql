-- Let ops.reconcile_now ask the reconciler for a pass and read its result (#4090, ADR 0785).
--
-- A row is one request. The server may only add it, with its ID, and read it. It cannot write the
-- result, the time or anything that changes the pass. The reconciler writes the report of a pass
-- that started after the row was committed, and removes old rows.

CREATE TABLE public.reconcile_requests (
    id uuid PRIMARY KEY,
    requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    report jsonb,
    CHECK ((finished_at IS NULL) = (report IS NULL))
);

REVOKE ALL ON TABLE public.reconcile_requests
    FROM PUBLIC, kdive_server, kdive_worker, kdive_reconciler, kdive_lifecycle_witness;
GRANT SELECT, INSERT (id) ON TABLE public.reconcile_requests TO kdive_server;
GRANT SELECT, UPDATE (finished_at, report), DELETE ON TABLE public.reconcile_requests
    TO kdive_reconciler;
