"""Shared env/bootstrap for scripts (same pattern as backfill_ohlcv.py).

Importing this only puts the project root on sys.path; call bootstrap() from
main() so importing a script (e.g. in tests) never touches env or secrets.
"""

import sys
from pathlib import Path

project_root = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project_root))


def bootstrap() -> None:
    from dotenv import load_dotenv

    load_dotenv(project_root / ".env")
    from src.env_bootstrap import bootstrap_env

    bootstrap_env()
