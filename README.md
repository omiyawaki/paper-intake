# paper_intake

Automates getting academic papers into Bookends from multiple sources, with an LLM-based relevance filter that decides what's worth saving.

## Sources

| Trigger | Mechanism |
|---|---|
| Google Scholar email alerts | launchd ticks every 5 min, polls iCloud INBOX directly via IMAP (no Mail.app dependency); routes new alerts through the worker |
| Journal RSS feeds | launchd same tick, polls per-feed-cadence with conditional GET; runs items through 3-LLM relevance filter before the worker |
| Manual / Claude Code | `worker.py --add <DOI \| arXiv ID \| URL>`, or via the `add-paper` skill |

All three converge on the same `_process_paper` pipeline: classify → dedup (against bibmatch index) → quick-add to Bookends → strip noise (abstract, bogus pages) → fetch PDF → supersession check → bibmatch sync → inventory regen.

If DOI extraction succeeds but CrossRef verification temporarily 404s, the worker queues the item in `pending_verify.json` and retries later with exponential backoff instead of leaving the source alert in the inbox forever. Exhausted retries move to `pending_verify_gaveup.json` for manual review.

## Relevance filter

For RSS items (and any future source where filtering is needed), three LLMs vote in parallel:

- Claude (Sonnet/Haiku) via `claude --print` (Max subscription)
- Codex via `codex exec` (OpenAI subscription)
- Gemini via `gemini --prompt` (Google account)

Majority wins. Ties / save-vs-skip disagreements demote to `maybe` for human review. The filter reads two profile files:

- `interests.md` — auto-generated topic profile (regenerable from library via `build_interests.py`)
- `interests_context.md` — hand-curated philosophical preferences (durable; never auto-regenerated)

User decisions on `maybe` items are captured in `decisions.jsonl` and replayed as few-shot calibration in subsequent filter calls.

## Layout

```
worker.py              core add pipeline (Bookends-side)
resolver.py            DOI extraction, normalization, CrossRef metadata
pdf_fetch.py           headless Chromium PDF acquisition
supersession.py        preprint→journal merge logic
retry_queue.py         delayed re-check queue for not-yet-indexed DOIs
publishers.json        URL→DOI patterns (data-driven, editable)
inventory.py           regenerate library_publishers.md
build_interests.py     regenerate interests.md from library
relevance_filter.py    3-LLM consensus classifier
nnw_reader.py          poll NNW DB → filter → worker
decisions.py           user-decision capture (CLI: accept / reject / show)
eval_filter.py         labeled-set evaluation harness for the filter
recover_state.py       rebuild feed_state.json from live feed contents
deploy.sh              rsync code/config to mm without runtime state

interests.md           auto-generated
interests_context.md   hand-curated
library_publishers.md  inventory of DOI prefixes in library

install/
  scholar_alerts_handler.applescript  Mail rule handler source
  com.miyawaki.paperintake.plist      launchd polling job
  skills/add-paper/SKILL.md           Claude Code skill
  install.sh                          copy + activate the above
```

## Install on a new machine

```bash
git clone <repo> ~/tools/paper_intake
cd ~/tools/paper_intake
pip3 install playwright
/usr/bin/python3 -m playwright install chromium
./install/install.sh
```

Then per `SETUP.md`:
- Configure the Mail.app rule to call `scholar_alerts_handler.scpt` for messages from `scholaralerts-noreply@google.com`
- Edit `interests_context.md` to your preferences
- Generate first `interests.md`: `python3 build_interests.py --bootstrap 3`

## Known machine-specific paths

The code currently has hardcoded paths under `/Users/miyawaki/`. To port to another username, search-and-replace those paths or set up symlinks.

See `SETUP.md` for full operational details.
