-- =======================================================================
-- Migration 083: Split checks
-- =======================================================================
-- One row per symbol whose splits were looked up on Yahoo. The stock page
-- uses it to tell a big price move that Yahoo's own prices show too (a real
-- move) from a split nobody has recorded. Needs 082 (stock_splits).
-- Safe to run twice.

BEGIN;

-- checked_at is the last check Yahoo answered, and bars_through the newest
-- stored bar that check compared. checked_at and listed_splits stay NULL
-- until then: such a row is not a check.
-- listed_splits is how many splits Yahoo lists, stored in stock_splits or not.
-- real_moves holds the dates of stored one-day moves of 1.4x or more that
-- Yahoo's split-adjusted prices show as well. A big move that is not in it is
-- not known to be real: Yahoo may use the ticker for another company.
-- no_data_at is set when Yahoo returned no price history, and cleared by the
-- next check it answers.
CREATE TABLE IF NOT EXISTS public.split_checks (
    symbol         text PRIMARY KEY,
    checked_at     timestamptz,
    bars_through   date,
    listed_splits  int,
    real_moves     date[] NOT NULL DEFAULT '{}',
    no_data_at     timestamptz
);
ALTER TABLE public.split_checks ENABLE ROW LEVEL SECURITY;

INSERT INTO public.schema_migrations (version, description)
VALUES ('083_split_checks',
        'split_checks: last successful Yahoo split check per symbol')
ON CONFLICT (version) DO NOTHING;

COMMIT;
