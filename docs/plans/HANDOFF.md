# Handoff: where the LLM-portfolio work stands (updated 12/21/2026)

Read this first when picking the work up on another machine or in a new Claude chat.

**This repo is public.** The detailed state (rollout steps, build ledgers, agent reports, screenshots, decisions)
is in Qais's private TFA Hub repo, folder `10-builds/llm-portfolio/`. **Read its `README.md` next**; it says exactly
where things stand and what to do. If you can't find that folder on this machine, ask Qais for the Hub's location
or to clone it. Never copy anything from it into this repo.

## The short version

| Release | Branches | State on 12/21 |
|---|---|---|
| Plan 1, roles and sign-in | merged | Live since 11/16 |
| **Release 1**: guest view, trade stories, sentiment, vitals, fixes | `swarm/integration` in both repos | Built, reviewed and tested. Rolled out by Qais, step by step, from the Hub's `ROLLOUT-1.md` |
| **Release 2**: new look, speed, calculation fixes | `polish/speed` and `polish/calculations` here, `polish/foundation` in the frontend | Base finished; the remaining pages, the merge and a review are not |
| Note reads | `feat/note-reads` | Planned, waits |

## How to check instead of trusting this file

- Release 1 backend live: `git fetch origin`, then `git merge-base --is-ancestor origin/swarm/integration origin/main` succeeds.
- Database step done: `select version from schema_migrations order by version desc limit 5;` shows 081, 082 and 083.

## Standing rules

- Qais pushes, merges and runs every live step. Nothing goes to the live database, server or `main` without a clear go.
- Commit only on feature branches. Don't rewrite history unasked.
- When a step needs Qais at a terminal, say which terminal, which folder and which language, with exact commands and what
  good output looks like.
- Never read or print `.env`. Never commit `data/security-review-2026-11-10.md`.
- Never loosen the Robinhood read-only guard (`.claude/hooks/robinhood_readonly_guard.py`).
- Ask before anything that spends OpenAI money.
- Work in `C:\github\dev\...` only, never in an old copy under OneDrive.
- No sample data in the app. The `market-sims` channel is never parsed.

## Setting up a new machine

| Thing | What to do |
|---|---|
| `.venv` | `py -3.12 -m venv .venv`, then `.venv\Scripts\python -m pip install -r requirements.txt -r requirements-dev.txt -c constraints.txt` |
| Frontend packages | `npm ci` in the frontend repo's `frontend/` folder |
| `.env` | Only needed for scripts that touch the live database. The tests don't need it. Qais copies it by hand |
| `data/` | Gitignored on purpose |

Older context: `docs/plans/2026-11-12-next-round-backlog.md` (master list; new requests go in its Inbox).
