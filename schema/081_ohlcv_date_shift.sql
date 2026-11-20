-- =======================================================================
-- Databento ohlcv-1d bars were stored one calendar day early: ts_event is the
-- session date at 00:00 UTC, and the collector converted it to New York time
-- (previous evening). All databento rows fell Sun-Thu. The collector is fixed;
-- this shifts the stored rows +1 day.
--
-- A plain UPDATE ... SET date = date + 1 would collide on the (symbol, date)
-- key mid-statement, so rows are copied, deleted and reinserted.
--
-- NOT YET APPLIED to production. Run only after approval.

BEGIN;

DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM ohlcv_daily
    WHERE source = 'databento' AND extract(isodow FROM date) IN (5, 6)
  ) THEN
    RAISE EXCEPTION 'ohlcv_daily already has Fri/Sat databento rows; shift looks applied or non-uniform';
  END IF;
END $$;

CREATE TEMP TABLE shifted AS
SELECT symbol, date + 1 AS date, open, high, low, close, volume,
       created_at, now() AS updated_at, source
FROM ohlcv_daily
WHERE source = 'databento';

DELETE FROM ohlcv_daily WHERE source = 'databento';

INSERT INTO ohlcv_daily (symbol, date, open, high, low, close, volume, created_at, updated_at, source)
SELECT symbol, date, open, high, low, close, volume, created_at, updated_at, source
FROM shifted;

INSERT INTO public.schema_migrations (version, description)
VALUES ('081_ohlcv_date_shift',
        'Shift stored Databento ohlcv_daily dates +1 day (collector used NY-time date, one day early)')
ON CONFLICT (version) DO NOTHING;

COMMIT;
