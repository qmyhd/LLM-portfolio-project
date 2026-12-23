"""
Chat API routes for AI-powered stock analysis.

Endpoints:
- POST /stocks/{ticker}/chat - Chat with AI about a stock
"""

import logging
import os
from typing import NamedTuple, Optional

from fastapi import APIRouter, HTTPException, Path, Request
from openai import OpenAI
from pydantic import BaseModel, Field

from app.privacy import guest_human_message_clause, viewer_of
from app.routes.stocks import _position_weight
from src.bucket import BucketQuery, bucket_filter_sql, validate_bucket
from src.db import execute_sql
from src.price_service import get_latest_close

logger = logging.getLogger(__name__)
router = APIRouter()


class _AvgCostPhrase(NamedTuple):
    owner: str  # appended after "You own N shares of SYM"
    guest: str  # completes the "about X% of the portfolio, " sentence


def _avg_cost_phrase(raw) -> _AvgCostPhrase:
    """Average-cost wording for the prompt. A missing, null, zero or invalid cost is
    left out entirely: the bot must never state a number that is not real."""
    try:
        cost = float(raw) if raw is not None else 0.0
    except (TypeError, ValueError):
        cost = 0.0
    if not cost > 0:  # also rejects NaN and negatives
        return _AvgCostPhrase(owner="", guest="average cost unknown.")
    return _AvgCostPhrase(
        owner=f" at avg cost ${cost:.2f}", guest=f"average cost ${cost:.2f} per share."
    )


# Caps keep a single request from sending a huge prompt to OpenAI. `context`
# is appended to the system prompt, so it gets a cap of its own.
CHAT_MESSAGE_MAX_CHARS = 4_000
CHAT_CONTEXT_MAX_CHARS = 8_000


class ChatRequest(BaseModel):
    """Chat request body. Over-long fields are rejected with a 422."""

    message: str = Field(..., min_length=1, max_length=CHAT_MESSAGE_MAX_CHARS)
    context: str | None = Field(default=None, max_length=CHAT_CONTEXT_MAX_CHARS)


class ChatResponse(BaseModel):
    """Chat response."""

    response: str
    sources: list[str]


@router.post("/{ticker}/chat", response_model=ChatResponse)
def chat_about_stock(
    http_request: Request,
    ticker: str = Path(..., description="Stock ticker symbol"),
    request: ChatRequest | None = None,
    bucket: str | None = BucketQuery,
):
    """
    Chat with AI about a stock using OpenAI.

    Plain ``def`` on purpose: the OpenAI client and the DB calls block, so
    FastAPI runs this in its threadpool rather than stalling the event loop
    (and every other request) for the 5-20 s an OpenAI call takes.

    The AI has access to:
    - Recent trading ideas from Discord
    - Current price and change data
    - Position information if owned

    Pass ``?bucket=<name>`` to scope the position context to a single
    strategy bucket. Ideas and price data remain stock-wide.

    Args:
        ticker: Stock ticker symbol
        request: Chat message and optional context
        bucket: Strategy bucket filter for position context only.

    Returns:
        AI response with sources used
    """
    symbol = ticker.upper()
    sees_money = viewer_of(http_request).sees_money
    bucket = validate_bucket(bucket)
    bucket_clause, bucket_params = bucket_filter_sql(bucket, alias="acc")

    if request is None:
        raise HTTPException(status_code=400, detail="Request body is required")

    try:
        # Gather context about the stock
        context_parts = []
        sources = []

        # Get current price
        current_price = get_latest_close(symbol)
        if current_price:
            context_parts.append(f"Current price of {symbol}: ${current_price:.2f}")
            sources.append("OHLCV data")

        # Get recent ideas
        # Non-owners never see ideas parsed from bot-written messages (fills, order notices).
        bot_clause = "" if sees_money else f"AND {guest_human_message_clause('dm')}"
        ideas_data = execute_sql(
            f"""
            SELECT
                dpi.direction,
                dpi.labels,
                dpi.idea_text,
                dm."timestamp"::timestamptz AS created_at,
                dm.author
            FROM discord_parsed_ideas dpi
            LEFT JOIN discord_messages dm ON dpi.message_id::text = dm.message_id
            WHERE UPPER(dpi.primary_symbol) = :symbol
              {bot_clause}
            ORDER BY dm."timestamp"::timestamptz DESC
            LIMIT 5
            """,
            params={"symbol": symbol},
            fetch_results=True,
        )

        if ideas_data:
            ideas_context = f"\n\nRecent trading ideas for {symbol}:\n"
            for idea in ideas_data:
                idea_dict = (
                    dict(idea._mapping) if hasattr(idea, "_mapping") else dict(idea)
                )
                direction = idea_dict.get("direction") or "neutral"
                labels = idea_dict.get("labels") or []
                raw_text = (idea_dict.get("idea_text") or "")[:200]
                author = idea_dict.get("author") or "Unknown"
                ideas_context += f"- [{direction.upper()}] {', '.join(labels) if labels else 'No labels'}: \"{raw_text}\" - {author}\n"
            context_parts.append(ideas_context)
            sources.append("Discord trading ideas")

        # Get position if owned — aggregated across (bucket-scoped) accounts.
        position_data = execute_sql(
            f"""
            SELECT
                SUM(p.quantity) AS quantity,
                CASE WHEN SUM(p.quantity) > 0
                    THEN SUM(p.quantity * p.average_buy_price) / SUM(p.quantity)
                    ELSE NULL
                END AS average_buy_price
            FROM positions p
            LEFT JOIN accounts acc ON acc.id = p.account_id
            WHERE UPPER(p.symbol) = :symbol
              AND p.quantity > 0
              AND COALESCE(acc.connection_status, 'connected') != 'deleted'
              {bucket_clause}
            """,
            params={"symbol": symbol, **bucket_params},
            fetch_results=True,
        )

        if position_data:
            pos = (
                dict(position_data[0]._mapping)
                if hasattr(position_data[0], "_mapping")
                else dict(position_data[0])
            )
            qty = pos.get("quantity") or 0
            avg_cost_text = _avg_cost_phrase(pos.get("average_buy_price"))
            if sees_money:
                context_parts.append(
                    f"\nYou own {qty} shares of {symbol}{avg_cost_text.owner}"
                )
                sources.append("Portfolio positions")
            elif qty > 0:
                _, weight = _position_weight(symbol)
                if weight is not None:
                    context_parts.append(
                        f"\nThe portfolio holds {symbol}: about {weight:.1f}% of the portfolio, "
                        f"{avg_cost_text.guest}"
                    )
                    sources.append("Portfolio positions")

        # Build system prompt
        system_prompt = f"""You are an expert stock analyst assistant for the LLM Portfolio Journal.
You help analyze stocks and provide insights based on available data.

Available context:
{chr(10).join(context_parts)}

Guidelines:
- Be concise but thorough
- Cite the sources when referencing data
- Acknowledge uncertainty when appropriate
- Do not provide specific buy/sell recommendations
- Focus on analysis and education
"""

        if not sees_money:
            system_prompt += (
                "- Never state or estimate share counts, dollar position sizes "
                "or the portfolio's total value.\n"
            )

        # Additional context from user (the client's text is ignored for non-owners)
        if sees_money and request.context:
            system_prompt += f"\n\nAdditional context from user: {request.context}"

        # Call OpenAI
        client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))

        completion = client.chat.completions.create(
            model=os.getenv("OPENAI_MODEL_CHAT", "gpt-4o-mini"),
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": request.message},
            ],
            max_tokens=1000,
            temperature=0.7,
        )

        response_text = (
            completion.choices[0].message.content or "I couldn't generate a response."
        )

        return ChatResponse(
            response=response_text,
            sources=sources,
        )

    except Exception as e:
        logger.error(f"Error in chat for {symbol}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="The AI chat failed; try again shortly"
        ) from e
