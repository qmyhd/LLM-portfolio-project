-- =======================================================================
-- Migration 082: Trade-story tables
-- =======================================================================
-- Splits (for compute-time price adjustment), recovered fill prices, calls
-- extracted from notes and their scores, owner trade reviews, and owner
-- settings. Safe to run twice.

BEGIN;

-- ratio is new shares per old share: 0.1 is a 1-for-10 reverse split.
CREATE TABLE IF NOT EXISTS public.stock_splits (
    symbol      text NOT NULL,
    ex_date     date NOT NULL,
    ratio       numeric(18,8) NOT NULL CHECK (ratio > 0),
    source      text NOT NULL DEFAULT 'yahoo',
    created_at  timestamptz DEFAULT now(),
    PRIMARY KEY (symbol, ex_date)
);
ALTER TABLE public.stock_splits ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS public.order_price_recovery (
    brokerage_order_id text PRIMARY KEY
        REFERENCES public.orders (brokerage_order_id) ON DELETE CASCADE,
    price       numeric(18,6) NOT NULL,
    activity_id text NOT NULL,
    created_at  timestamptz DEFAULT now()
);
ALTER TABLE public.order_price_recovery ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS public.trade_calls (
    id          bigserial PRIMARY KEY,
    message_id  text NOT NULL,
    symbol      text NOT NULL,
    kind        text NOT NULL
        CHECK (kind IN ('direction', 'target', 'zone', 'support', 'resistance', 'stop')),
    dir         smallint CHECK (dir IN (-1, 1)),
    low         numeric,
    high        numeric,
    value       numeric,
    horizon     text,
    label       text NOT NULL,
    quote       text,
    source      text NOT NULL
        CHECK (source IN ('parser_v1', 'extractor_v2', 'owner')),
    confidence  numeric,
    idea_id     uuid,
    created_at  timestamptz DEFAULT now(),
    updated_at  timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_trade_calls_symbol ON public.trade_calls (symbol);
CREATE INDEX IF NOT EXISTS idx_trade_calls_message_symbol
    ON public.trade_calls (message_id, symbol);
ALTER TABLE public.trade_calls ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS public.call_scores (
    call_id        bigint PRIMARY KEY
        REFERENCES public.trade_calls (id) ON DELETE CASCADE,
    ref_date       date,
    ref_close      numeric,
    verdict        text NOT NULL
        CHECK (verdict IN ('right', 'wrong', 'neutral', 'unscoreable', 'pending')),
    result         jsonb NOT NULL,
    prices_version text NOT NULL,
    computed_at    timestamptz DEFAULT now()
);
ALTER TABLE public.call_scores ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS public.trade_reviews (
    brokerage_order_id text PRIMARY KEY,
    tags        text[] NOT NULL DEFAULT '{}',
    notes       text,
    updated_at  timestamptz DEFAULT now()
);
ALTER TABLE public.trade_reviews ENABLE ROW LEVEL SECURITY;

-- One row per (note, symbol) the owner has edited, even when the edit left zero
-- claims. sync_parser_calls skips marked pairs, so an owner-saved empty claim
-- list is not refilled from the parser.
CREATE TABLE IF NOT EXISTS public.trade_call_overrides (
    message_id  text NOT NULL,
    symbol      text NOT NULL,
    created_at  timestamptz DEFAULT now(),
    PRIMARY KEY (message_id, symbol)
);
ALTER TABLE public.trade_call_overrides ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS public.owner_settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz DEFAULT now()
);
ALTER TABLE public.owner_settings ENABLE ROW LEVEL SECURITY;

INSERT INTO public.owner_settings (key, value)
VALUES ('trade_story_min_usd', '5')
ON CONFLICT (key) DO NOTHING;

INSERT INTO public.schema_migrations (version, description)
VALUES ('082_trade_stories',
        'trade-story tables: stock_splits, order_price_recovery, trade_calls, call_scores, trade_reviews, trade_call_overrides, owner_settings')
ON CONFLICT (version) DO NOTHING;

COMMIT;
