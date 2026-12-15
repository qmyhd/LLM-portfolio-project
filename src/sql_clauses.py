"""SQL fragments shared by `app` and `src`, kept here so `src` never imports `app`."""


def guest_human_message_clause(dm_alias: str = "dm") -> str:
    """SQL condition (no leading AND) a non-owner's Discord-derived rows must carry.

    A row is shown only when its `discord_messages` row exists and is human-written, so a
    bot post (fill notices, order notes), a missing message and an unknown `is_bot` are all
    hidden. With a LEFT JOIN from `discord_parsed_ideas` it behaves as an inner join.
    """
    return f"({dm_alias}.message_id IS NOT NULL AND {dm_alias}.is_bot = false)"


def not_market_sims(dm: str = "dm") -> str:
    """SQL condition (no leading AND): the message is not in the market-sims channel."""
    return f"COALESCE({dm}.channel, '') NOT ILIKE '%market-sims%'"


def sentiment_source_clause(dm: str = "dm", dpi: str = "dpi") -> str:
    """SQL condition (no leading AND) for ideas that may move a sentiment score."""
    return (
        f"({dm}.message_id IS NOT NULL AND {dm}.is_bot IS NOT TRUE "
        f"AND {dm}.is_command IS NOT TRUE AND {dpi}.is_noise IS NOT TRUE "
        f"AND {not_market_sims(dm)})"
    )
