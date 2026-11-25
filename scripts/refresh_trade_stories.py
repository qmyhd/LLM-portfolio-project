#!/usr/bin/env python3
"""Refresh trade stories: rebuild parser calls, then recompute scores.

Runs sync_parser_calls then refresh_scores and prints a short JSON summary of
both. A dry run by default (both with apply=False, nothing written); --apply
writes. Exits non-zero if either raises.

Usage:
    python scripts/refresh_trade_stories.py            # dry run
    python scripts/refresh_trade_stories.py --apply
"""

import argparse
import json
import sys

import _script_env


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="Write (default is dry run)")
    ap.add_argument("--dry-run", action="store_true", help="Default; accepted for clarity")
    args = ap.parse_args(argv)
    if args.apply and args.dry_run:
        ap.error("--apply and --dry-run are mutually exclusive")
    _script_env.bootstrap()
    from src.trade_story.calls import sync_parser_calls
    from src.trade_story.scoring import refresh_scores

    summary: dict = {"applied": args.apply}
    try:
        summary["calls"] = sync_parser_calls(apply=args.apply)
        summary["scores"] = refresh_scores(apply=args.apply)
    except Exception as e:
        summary["error"] = f"{type(e).__name__}: {e}"
        print(json.dumps(summary, indent=2, default=str))
        return 1
    print(json.dumps(summary, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
