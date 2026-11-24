#!/usr/bin/env python3
"""Refresh trade stories: rebuild parser calls, then recompute scores.

Runs sync_parser_calls(apply=True) then refresh_scores(apply=True) and prints a
short JSON summary of both. Exits non-zero if either raises.
"""

import json
import sys

import _script_env


def main() -> int:
    _script_env.bootstrap()
    from src.trade_story.calls import sync_parser_calls
    from src.trade_story.scoring import refresh_scores

    summary: dict = {}
    try:
        summary["calls"] = sync_parser_calls(apply=True)
        summary["scores"] = refresh_scores(apply=True)
    except Exception as e:
        summary["error"] = f"{type(e).__name__}: {e}"
        print(json.dumps(summary, indent=2, default=str))
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
