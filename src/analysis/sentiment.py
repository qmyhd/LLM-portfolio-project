"""Sentiment agent — 3-source sentiment aggregation.

Entirely deterministic (no LLM calls). Aggregates sentiment from
Discord ideas and company news; a Discord-ideas proxy is reported at weight 0.

Data sources: discord_parsed_ideas (joined to discord_messages for post time), OpenBB news.
Discord ideas follow the gauge's rules (``sentiment_score``): a message counts once,
recent notes weigh more, undated ideas are dropped.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from src.analysis.credibility import CredibilityResolver
from src.analysis.models import AnalysisInput, AnalystSignal, IdeaData, NewsItem
from src.analysis.sentiment_score import PRIOR_WEIGHT, Idea, parse_confidence, to_utc, weights

logger = logging.getLogger(__name__)


# Source weights. ``discord_sentiment`` is reported but carries no weight: it is
# derived from the same parsed ideas as ``discord_ideas`` (discord_messages.sentiment_score
# is never written), so weighting it counted every idea twice.
SOURCE_WEIGHTS: dict[str, float] = {
    "discord_ideas": 0.625,
    "discord_sentiment": 0.0,
    "news": 0.375,
}

# Simple keyword lists for news headline sentiment
_BULLISH_KEYWORDS = frozenset({
    "beat", "beats", "surge", "surges", "rally", "rallies", "soar", "soars",
    "upgrade", "upgraded", "outperform", "buy", "bullish", "record", "high",
    "growth", "strong", "profit", "gains", "positive", "exceeds", "exceeded",
})

_BEARISH_KEYWORDS = frozenset({
    "miss", "misses", "plunge", "plunges", "crash", "crashes", "tank", "tanks",
    "downgrade", "downgraded", "underperform", "sell", "bearish", "low",
    "decline", "weak", "loss", "losses", "negative", "fails", "failed", "warning",
    "layoff", "layoffs", "cut", "cuts", "recall",
})


DIRECTION_SCORE = {"long": 1.0, "bullish": 1.0, "short": -1.0, "bearish": -1.0}


def _parse_idea_date(date_str: str) -> datetime | None:
    """Parse an idea's post time. Returns None on failure.

    The orchestrator passes ``str(datetime)`` (``2026-12-01 14:23:00.162000+00:00``);
    the old strptime formats never matched it, so recency weighting was silently off.
    """
    return to_utc(date_str)


def _score_discord_ideas(
    ideas: list[IdeaData],
    symbol: str = "",
    resolver=None,
) -> tuple[str, float, dict]:
    """Score sentiment from Discord parsed ideas.

    Each idea weighs confidence x 0.5^(age / 14 days) / k (see ``sentiment_score.weights``;
    k = ideas its message contributed, so a message counts once; undated ideas are dropped), and
    the average is shrunk toward 0 by one fresh "no view" (``PRIOR_WEIGHT``), so a
    single idea cannot read as full conviction. Direction mapping:
    - long/bullish -> +1
    - short/bearish -> -1
    - neutral/mixed -> 0

    Credibility weighting (optional): when ``resolver`` is provided, each idea's
    weight is additionally scaled by its author's effective credibility
    multiplier for ``symbol`` (spec §5). A fully-muted author (multiplier 0.0)
    is dropped from the adjusted average entirely. ``resolver=None`` reproduces
    the legacy, credibility-free behaviour exactly. The returned signal and
    confidence use the credibility-ADJUSTED score; the unadjusted baseline is
    preserved under ``metrics["credibility"]`` for explainability.
    """
    now = datetime.now(tz=timezone.utc)

    # Same rules as the gauge: undated ideas are dropped, and a message the parser split
    # into k ideas counts once (each idea 1/k). An idea with no message_id is its own message.
    dated: list[IdeaData] = []
    scored: list[Idea] = []
    for idea in ideas:
        posted = _parse_idea_date(idea.created_at)
        if posted is None:
            continue
        scored.append(
            Idea(
                message_id=idea.message_id or f"idea-{len(dated)}",
                symbol=None,
                direction=idea.direction.lower(),
                confidence=parse_confidence(idea.confidence),
                posted_at=posted,
                mine=False,
                key=str(len(dated)),
            )
        )
        dated.append(idea)
    ideas = dated

    base_num = 0.0  # baseline accumulators (all multipliers forced to 1.0)
    base_den = 0.0
    adj_num = 0.0  # credibility-adjusted accumulators
    adj_den = 0.0
    bullish_count = 0
    bearish_count = 0
    contributors: list[dict] = []

    for scored_idea, base_w in weights(scored, now):
        idea = ideas[int(scored_idea.key)]
        direction_score = float(DIRECTION_SCORE.get(idea.direction.lower(), 0.0))

        # Baseline always accumulates with a neutral (1.0) credibility weight.
        base_num += direction_score * base_w
        base_den += base_w

        # Adjusted accumulates with the author's credibility multiplier.
        mult = 1.0
        if resolver is not None:
            res = resolver.multiplier(idea.author_id)
            mult = res.multiplier
            if res.person_id is not None and mult != 1.0:
                contributors.append({
                    "author_id": idea.author_id,
                    "person": res.person_name,
                    "tiers": res.tiers,
                    "effective_mult": round(mult, 4),
                })
        if mult != 0.0:
            adj_num += direction_score * base_w * mult
            adj_den += base_w * mult
        # mult == 0.0 (fully muted) -> idea dropped from the adjusted average

        if direction_score > 0:
            bullish_count += 1
        elif direction_score < 0:
            bearish_count += 1

    baseline_score = base_num / (base_den + PRIOR_WEIGHT) if base_den > 0 else 0.0
    adjusted_score = adj_num / (adj_den + PRIOR_WEIGHT) if adj_den > 0 else 0.0

    total_ideas = len(ideas)
    metrics = {
        "idea_count": total_ideas,
        "bullish_count": bullish_count,
        "bearish_count": bearish_count,
        "bullish_pct": round(bullish_count / total_ideas * 100, 1) if total_ideas > 0 else 0.0,
        "avg_confidence": round(sum(i.confidence for i in ideas) / total_ideas, 3) if total_ideas > 0 else 0.0,
        "weighted_score": round(adjusted_score, 4),
        "evidence_weight": round(adj_den, 3),
        "credibility": {
            "baseline_score": round(baseline_score, 4),
            "adjusted_score": round(adjusted_score, 4),
            "delta": round(adjusted_score - baseline_score, 4),
            "contributors": contributors[:5],
        },
    }

    # No surviving ideas (none in-window, or every author fully muted) -> no signal.
    if adj_den == 0:
        return "neutral", 0.0, metrics

    if adjusted_score > 0.2:
        signal = "bullish"
    elif adjusted_score < -0.2:
        signal = "bearish"
    else:
        signal = "neutral"
    confidence = min(abs(adjusted_score), 1.0)

    return signal, confidence, metrics


def _score_discord_sentiment(ideas: list[IdeaData]) -> tuple[str, float, dict]:
    """Proxy for Discord message sentiment using idea confidence and direction.

    Reported for the panel only (``SOURCE_WEIGHTS`` gives it no weight): it re-reads
    the same parsed ideas as ``discord_ideas``, so weighting it would count them twice.
    """
    if not ideas:
        return "neutral", 0.0, {"message_count": 0, "compound_score": 0.0}

    # Simple proxy: use idea direction + confidence as sentiment
    scores = []
    for idea in ideas:
        direction_map = {"long": 0.5, "bullish": 0.5, "short": -0.5, "bearish": -0.5}
        base_score = direction_map.get(idea.direction.lower(), 0.0)
        scores.append(base_score * idea.confidence)

    avg_score = sum(scores) / len(scores) if scores else 0.0

    if avg_score > 0.1:
        signal = "bullish"
    elif avg_score < -0.1:
        signal = "bearish"
    else:
        signal = "neutral"

    confidence = min(abs(avg_score) * 2, 1.0)

    return signal, confidence, {"message_count": len(ideas), "compound_score": round(avg_score, 4)}


def _classify_headline(title: str) -> float:
    """Simple keyword-based headline sentiment. Returns -1 to +1."""
    words = set(title.lower().split())
    bull = len(words & _BULLISH_KEYWORDS)
    bear = len(words & _BEARISH_KEYWORDS)
    if bull + bear == 0:
        return 0.0
    return (bull - bear) / (bull + bear)


def _score_news(news: list[NewsItem]) -> tuple[str, float, dict]:
    """Score sentiment from company news headlines."""
    if not news:
        return "neutral", 0.0, {"article_count": 0, "avg_sentiment": 0.0}

    scores = []
    for item in news:
        if item.sentiment_score is not None:
            scores.append(item.sentiment_score)
        else:
            scores.append(_classify_headline(item.title))

    avg_score = sum(scores) / len(scores) if scores else 0.0

    if avg_score > 0.2:
        signal = "bullish"
    elif avg_score < -0.2:
        signal = "bearish"
    else:
        signal = "neutral"

    confidence = min(abs(avg_score), 1.0)

    return signal, confidence, {"article_count": len(news), "avg_sentiment": round(avg_score, 4)}


async def run(input: AnalysisInput) -> AnalystSignal:
    """Run sentiment analysis across 3 sources.

    Deterministic — no LLM or network calls.
    """
    SIGNAL_MAP = {"bullish": 1.0, "neutral": 0.0, "bearish": -1.0}

    sources: dict[str, tuple[str, float, dict]] = {}

    # Build the credibility resolver once per run, only when there are
    # attributable authors. Fully fail-safe: any issue -> score without it.
    resolver = None
    author_ids = [idea.author_id for idea in input.ideas if idea.author_id]
    if author_ids:
        try:
            resolver = CredibilityResolver.for_ideas(input.ticker, author_ids)
        except Exception:
            logger.warning("Credibility resolver unavailable; scoring without it", exc_info=True)
            resolver = None

    sources["discord_ideas"] = _score_discord_ideas(input.ideas, symbol=input.ticker, resolver=resolver)
    sources["discord_sentiment"] = _score_discord_sentiment(input.ideas)
    sources["news"] = _score_news(input.news)

    # Weighted combination
    total_weighted_signal = 0.0
    total_weight = 0.0

    for name, (signal, confidence, _) in sources.items():
        weight = SOURCE_WEIGHTS[name]
        if confidence > 0 and weight > 0:
            total_weighted_signal += SIGNAL_MAP[signal] * weight * confidence
            total_weight += weight * confidence

    if total_weight == 0:
        overall_signal = "neutral"
        overall_confidence = 0.0
    else:
        normalized = total_weighted_signal / total_weight
        if normalized > 0.2:
            overall_signal = "bullish"
        elif normalized < -0.2:
            overall_signal = "bearish"
        else:
            overall_signal = "neutral"
        overall_confidence = min(abs(normalized), 1.0)

    # Collect all metrics
    all_metrics: dict = {}
    for name, (sig, conf, metrics) in sources.items():
        all_metrics[name] = {"signal": sig, "confidence": conf, **metrics}

    # Surface the credibility breakdown at the top level for API/frontend
    # consumers (spec §7). It originates in the discord_ideas source; the
    # nested copy under all_metrics["discord_ideas"] is kept for source-level
    # debugging.
    cred = all_metrics.get("discord_ideas", {}).get("credibility")
    if cred is not None:
        all_metrics["credibility"] = cred

    parts = [f"{name}={sig}({conf:.0%})" for name, (sig, conf, _) in sources.items()]
    reasoning = f"{overall_signal} ({overall_confidence:.0%}): " + ", ".join(parts)

    return AnalystSignal(
        agent_id="sentiment",
        signal=overall_signal,
        confidence=overall_confidence,
        reasoning=reasoning[:200],
        metrics=all_metrics,
    )
