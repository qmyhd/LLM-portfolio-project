"""Owner-side SQL of the Discord routes as it was before Task 7 (message times by post time since the timing fix) (whitespace-normalised)."""

OWNER_SQL = {'ideas_context': ['SELECT message_id, content, author, timestamp, channel FROM discord_messages '
                   'WHERE message_id = :msg_id',
                   '(SELECT message_id, content, author, timestamp, channel FROM discord_messages '
                   'WHERE channel = :channel AND timestamp <= :ts ORDER BY timestamp DESC LIMIT '
                   ':before) UNION ALL (SELECT message_id, content, author, timestamp, channel '
                   'FROM discord_messages WHERE channel = :channel AND timestamp > :ts ORDER BY '
                   'timestamp ASC LIMIT :after) ORDER BY timestamp ASC'],
 'ideas_parsed': ['SELECT COUNT(*) FROM discord_parsed_ideas dpi WHERE COALESCE(dpi.is_noise, '
                  'false) = false',
                  'SELECT dpi.id, dpi.message_id, dpi.idea_text, dpi.idea_summary, '
                  'dpi.primary_symbol, dpi.symbols, dpi.labels, dpi.direction, dpi.action, '
                  'dpi.is_noise, dpi.confidence, dpi.parsed_at, dpi.review_status, '
                  'dpi.review_notes, dpi.attribution_kind, dpi.attributed_person_id, '
                  'dpi.thesis_bucket, dpi.filing_type, dpi.filing_period, dpi.institution_name, '
                  'dm.content AS message_content, dm.author AS message_author, dm.channel AS '
                  'message_channel, dm."timestamp"::timestamptz AS message_created_at FROM discord_parsed_ideas '
                  'dpi LEFT JOIN discord_messages dm ON dm.message_id = dpi.message_id WHERE '
                  'COALESCE(dpi.is_noise, false) = false ORDER BY dpi.parsed_at DESC NULLS LAST, '
                  'dpi.id LIMIT :limit OFFSET :offset'],
 'sentiment_feed': ['SELECT dm.message_id, dm.author, dm.channel, dm.channel_type, dm.content, '
                    'dm.tickers_detected, dm.sentiment_score, dm."timestamp"::timestamptz AS created_at, dpi.id AS parsed_id, '
                    'dpi.primary_symbol AS parsed_primary_symbol, dpi.symbols AS parsed_symbols, '
                    'dpi.direction AS parsed_direction, dpi.action AS parsed_action, '
                    'dpi.instrument AS parsed_instrument, dpi.confidence AS parsed_confidence, '
                    'dpi.idea_text AS parsed_idea_text, dpi.labels AS parsed_labels, dpi.levels AS '
                    'parsed_levels FROM discord_messages dm LEFT JOIN discord_parsed_ideas dpi ON '
                    'dpi.message_id::text = dm.message_id AND dpi.is_noise IS NOT TRUE WHERE '
                    "dm.\"timestamp\"::timestamptz > NOW() - (:days || ' days')::INTERVAL AND dm.content IS NOT "
                    "NULL AND dm.content != '' AND COALESCE(dm.is_bot, false) = false AND "
                    'COALESCE(dm.is_command, false) = false AND COALESCE(dm.parse_status, '
                    "'pending') NOT IN ('noise', 'skipped') ORDER BY dm.\"timestamp\"::timestamptz DESC NULLS LAST "
                    'LIMIT :limit'],
 'sentiment_messages': ['SELECT dpi.id, dpi.message_id, dpi.primary_symbol, dpi.direction, '
                        'dpi.idea_text, dpi.labels, dm.author, dm.channel, dm."timestamp"::timestamptz AS created_at FROM '
                        'discord_parsed_ideas dpi LEFT JOIN discord_messages dm ON '
                        'dpi.message_id::text = dm.message_id WHERE UPPER(dpi.primary_symbol) = '
                        ':symbol ORDER BY dm."timestamp"::timestamptz DESC NULLS LAST LIMIT :limit OFFSET '
                        ':offset',
                        'SELECT COUNT(*) AS total FROM discord_parsed_ideas WHERE '
                        'UPPER(primary_symbol) = :symbol'],
 'sentiment_summary': ['SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE dpi.direction = '
                       "'bullish') AS bull, COUNT(*) FILTER (WHERE dpi.direction = 'bearish') AS "
                       "bear, COUNT(*) FILTER (WHERE dpi.direction = 'neutral') AS neut, "
                       'MIN(dm."timestamp"::timestamptz) AS first_at, MAX(dm."timestamp"::timestamptz) AS last_at FROM '
                       'discord_parsed_ideas dpi LEFT JOIN discord_messages dm ON '
                       'dpi.message_id::text = dm.message_id WHERE UPPER(dpi.primary_symbol) = '
                       ':symbol AND ( dm."timestamp"::timestamptz IS NULL OR dm."timestamp"::timestamptz >= NOW() - (:days || '
                       "' days')::interval )"],
 'stock_context': ['SELECT message_id, content, author, timestamp, channel FROM discord_messages '
                   'WHERE message_id = :msg_id',
                   '(SELECT message_id, content, author, timestamp, channel FROM discord_messages '
                   'WHERE channel = :channel AND timestamp <= :ts AND LOWER(author) NOT IN '
                   "('qbot') AND content NOT LIKE '!%' AND content NOT LIKE '/%' AND "
                   "LENGTH(COALESCE(content, '')) >= 5 ORDER BY timestamp DESC LIMIT :before) "
                   'UNION ALL (SELECT message_id, content, author, timestamp, channel FROM '
                   'discord_messages WHERE channel = :channel AND timestamp > :ts AND '
                   "LOWER(author) NOT IN ('qbot') AND content NOT LIKE '!%' AND content NOT LIKE "
                   "'/%' AND LENGTH(COALESCE(content, '')) >= 5 ORDER BY timestamp ASC LIMIT "
                   ':after) ORDER BY timestamp ASC'],
 'stock_ideas': ['SELECT dpi.id, dpi.message_id, dpi.primary_symbol, dpi.symbols, dpi.direction, dpi.labels, '
                 'dpi.confidence, dpi.levels, dpi.idea_text, dpi.idea_summary, dpi.parsed_at, '
                 'dm.author, dm."timestamp"::timestamptz AS created_at, dm.channel FROM discord_parsed_ideas dpi LEFT JOIN '
                 'discord_messages dm ON dpi.message_id::text = dm.message_id WHERE '
                 '(UPPER(dpi.primary_symbol) = :symbol OR :symbol = ANY(dpi.symbols)) ORDER BY '
                 'dm."timestamp"::timestamptz DESC NULLS LAST LIMIT :limit',
                 'SELECT COUNT(*) as cnt FROM discord_parsed_ideas dpi WHERE '
                 '(UPPER(dpi.primary_symbol) = :symbol OR :symbol = ANY(dpi.symbols))']}

# Sentiment routes since the 12/14 sentiment rework: market-sims is dropped everywhere, and the
# summary reads the ideas themselves for the recency-weighted score (bots, commands, noise dropped).
OWNER_SQL.update({'sentiment_feed': ['SELECT dm.message_id, dm.author, dm.channel, dm.channel_type, dm.content, '
                    'dm.tickers_detected, dm.sentiment_score, dm."timestamp"::timestamptz AS '
                    'created_at, dpi.id AS parsed_id, dpi.primary_symbol AS parsed_primary_symbol, '
                    'dpi.symbols AS parsed_symbols, dpi.direction AS parsed_direction, dpi.action '
                    'AS parsed_action, dpi.instrument AS parsed_instrument, dpi.confidence AS '
                    'parsed_confidence, dpi.idea_text AS parsed_idea_text, dpi.labels AS '
                    'parsed_labels, dpi.levels AS parsed_levels FROM discord_messages dm LEFT JOIN '
                    'discord_parsed_ideas dpi ON dpi.message_id::text = dm.message_id AND '
                    'dpi.is_noise IS NOT TRUE WHERE dm."timestamp"::timestamptz > NOW() - (:days '
                    "|| ' days')::INTERVAL AND dm.content IS NOT NULL AND dm.content != '' AND "
                    'COALESCE(dm.is_bot, false) = false AND COALESCE(dm.is_command, false) = false '
                    "AND COALESCE(dm.parse_status, 'pending') NOT IN ('noise', 'skipped') AND "
                    "COALESCE(dm.channel, '') NOT ILIKE '%market-sims%' ORDER BY "
                    'dm."timestamp"::timestamptz DESC NULLS LAST LIMIT :limit'],
 'sentiment_messages': ['SELECT dpi.id, dpi.message_id, dpi.primary_symbol, dpi.direction, '
                        'dpi.idea_text, dpi.labels, dm.author, dm.channel, '
                        'dm."timestamp"::timestamptz AS created_at FROM discord_parsed_ideas dpi '
                        'LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id '
                        "WHERE UPPER(dpi.primary_symbol) = :symbol AND COALESCE(dm.channel, '') "
                        'NOT ILIKE \'%market-sims%\' ORDER BY dm."timestamp"::timestamptz DESC '
                        'NULLS LAST LIMIT :limit OFFSET :offset',
                        'SELECT COUNT(*) AS total FROM discord_parsed_ideas dpi LEFT JOIN '
                        'discord_messages dm ON dpi.message_id::text = dm.message_id WHERE '
                        "UPPER(dpi.primary_symbol) = :symbol AND COALESCE(dm.channel, '') NOT "
                        "ILIKE '%market-sims%'"],
 'sentiment_summary': ['SELECT dpi.id, dpi.message_id, UPPER(dpi.primary_symbol) AS symbol, '
                       'dpi.direction, dpi.confidence, dpi.attribution_kind, '
                       "COALESCE(NULLIF(dpi.idea_summary, ''), dpi.idea_text) AS idea_text, "
                       'dm.author, dm.author_id, dm."timestamp"::timestamptz AS posted_at FROM '
                       'discord_parsed_ideas dpi LEFT JOIN discord_messages dm ON '
                       'dpi.message_id::text = dm.message_id WHERE (dm.message_id IS NOT NULL AND '
                       'dm.is_bot IS NOT TRUE AND dm.is_command IS NOT TRUE AND dpi.is_noise IS '
                       "NOT TRUE AND COALESCE(dm.channel, '') NOT ILIKE '%market-sims%') AND "
                       'dm."timestamp"::timestamptz >= NOW() - (:days || \' days\')::interval AND '
                       'UPPER(dpi.primary_symbol) = :symbol ORDER BY dm."timestamp"::timestamptz']})
