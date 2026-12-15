-- =======================================================================
-- Migration 083: Split checks
-- =======================================================================
-- One row per symbol whose splits were read from Yahoo successfully. The
-- stock page uses it to tell a big price move Yahoo lists no split for (a
-- real move) from a split nobody has recorded. Needs 082 (stock_splits).
-- Safe to run twice.

BEGIN;

-- checked_at is how far the check reaches: normally when it ran. When Yahoo
-- lists a split the stored bars do not confirm yet, it is set back to before
-- that split, so the check says nothing about that date or later.
-- listed_splits is how many splits Yahoo lists, stored in stock_splits or not.
CREATE TABLE IF NOT EXISTS public.split_checks (
    symbol         text PRIMARY KEY,
    checked_at     timestamptz NOT NULL,
    listed_splits  int NOT NULL
);
ALTER TABLE public.split_checks ENABLE ROW LEVEL SECURITY;

INSERT INTO public.schema_migrations (version, description)
VALUES ('083_split_checks',
        'split_checks: last successful Yahoo split check per symbol')
ON CONFLICT (version) DO NOTHING;

COMMIT;
