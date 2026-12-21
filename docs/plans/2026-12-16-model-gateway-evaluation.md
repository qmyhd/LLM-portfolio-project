# Model gateway evaluation: Experiential Labs (12/16/2026)

**Decision (Qais, 12/16): skip this gateway.** No code or config was changed, and the two bugs found along the way
are parked, not fixed. Start at **Next steps** to pick this up again.

## Why we skipped it

- **The offer was over.** `gpt-6.3-astra:free` returned 403: "The free gpt-6.3-astra promotion ended on
  December 13, 2026." The paid version was listed at $8 in / $40 out per million tokens.
- **Free accounts pay with their data.** The [privacy policy](https://experientiallabs.ai/privacy) (effective
  11/17/2026, sections 12 and 13) says free-plan prompts and outputs are stored by default, then de-identified and
  licensed to AI developers and data resellers. There is no opt-out, and the data can be kept indefinitely. Paid
  plans are opt-in only.
- **This app sends private data to its models:** positions, average costs and Discord messages written by others.
- **Claude Code was not routed through it either.** Sessions carry project files and connected-tool data. The
  vendor's "isolated" trial run loads those too, so it was not run.

Free limits at the time: 10 requests/min and 250K tokens/min per core model, 1M tokens/day shared.

## What we tested

The real `triage_message()` and `parse_message()` code, with the OpenAI client swapped in memory and invented
messages only. Each model also got two plain summary requests.

| Model | Triage | Parse | Summary | Seconds per parse |
|---|---|---|---|---|
| `gpt-6-luna:free` | 4/4 | 3/3 | 2/2 | 3 to 5 |
| `deepseek-v4.1-flash-1017:free` | 4/4 | 3/3 | 2/2 | 4 to 8 |
| `clef:free` | 0/4 | 0/3 | 0/2 | Not a chat model; it has its own decisions endpoint |

This is a small test, and **the current models were not run for comparison**. It shows the two models work with our
strict JSON schema. It does not show they are better than what we have.

Cases used, to rebuild the test:

- **Triage:** "lol nice one" and "!help positions" are noise. A memory-price opinion with no ticker and "Trimmed a
  third of my AMD" are not.
- **Parse:** (1) AMD and PLTR in one message with support, target, entry and stop levels; (2) an AAPL 180 call with
  expiry and premium; (3) a Berkshire 13F, which must not be recorded as the sender's own trade.

## Bugs found, not fixed

Both were present on `main` (`bc11f6c`) and `swarm/integration` (`0396539`) on 12/16.

### 1. AI stock summaries always use the backup text

- **Seen:** all 5 rows in `stock_analysis_cache` have a `model_used` ending in `-fallback` (latest 11/20/2026).
- **Likely cause, not confirmed:** `_generate_narrative` in `src/analysis/consensus.py` sends `max_tokens` and
  `temperature` to `gpt-5` / `gpt-5-mini`. GPT-5 reasoning models are expected to reject these and need
  `max_completion_tokens`.
- **Other possible cause:** bug 2, if the server has the same package conflict.
- **To confirm:** look for "OpenAI narrative generation failed" in the server log. The traceback names the cause.
- **Probably also affected:** the thesis interview and synthesis. `_chat_json` in `app/routes/profiles.py` sends the
  same settings to `gpt-5-mini`.
- **When fixing:** reasoning tokens count toward the limit, so 200 may be too low and return empty text.

### 2. OpenAI calls crash in the local `.venv`

- **Seen:** every call fails with `RecursionError` in `ssl.py`, before reaching the network.
- **Cause:** `pip_system_certs` 5.3 (installed by `databento`) patches Python's SSL at startup. The HTTP library under
  `openai` 3.45.0 (`httpcore2`) uses its own copy of `truststore`, and the two loop.
- **Workaround that worked, with certificate checks still on:**

  ```python
  import ssl, certifi
  from openai import OpenAI, DefaultHttpxClient

  ctx = ssl.create_default_context(cafile=certifi.where())
  client = OpenAI(http_client=DefaultHttpxClient(verify=ctx))
  ```

- **Not checked:** whether the server has this combination. `requirements.txt` only sets minimum versions
  (`openai>=1.98.0`, `databento>=0.40.0`), so a fresh install could pick it up.

## Next steps

1. Check the server log and its installed `openai`, `pip_system_certs` and `truststore` versions.
2. Fix bug 1 in `consensus.py` and `profiles.py`, with a test on the request settings. Then re-run one analysis and
   check that `model_used` no longer ends in `-fallback`.
3. Fix bug 2 by pinning versions or sharing one client setup. Six files currently build their own client:
   `chat.py`, `ideas.py`, `profiles.py`, `consensus.py`, `journal_generator.py` and `openai_parser.py`.
4. **Try GPT-6 Luna directly through OpenAI**, not a gateway. It was listed at $0.10 in / $0.50 out per million
   tokens. Check that our account has it, then compare it with `gpt-5-mini` and `gpt-5.1` on at least 30 hand-graded
   invented messages. This spends OpenAI money, so ask Qais first.
5. If it wins, change `_PREFERRED_MODELS` in `src/nlp/openai_parser.py`. The parser ignores the `OPENAI_MODEL_*`
   names in `.env`. Chat, refine and profile models do read theirs.

## If we look at a gateway again

- Read the privacy policy for the exact plan first. A "no training" or "zdr" tag on a model describes the model
  provider; the gateway can still keep or license the data.
- Get the live model list from `/v1/models` and confirm the advertised name works before planning around it.
- Use invented messages until the data terms are acceptable. Never send positions or Discord text to a free plan.
- Never paste a key into chat or a file in this repo, which is public. The key used on 12/16 was pasted into a chat,
  so it should be revoked.
