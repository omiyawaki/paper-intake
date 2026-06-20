# paper_intake

Automates getting academic papers into glean from multiple sources, with an LLM-based relevance filter that decides what's worth saving. The active backend runs on `work` so publisher PDF fetches originate from Union's network.

## Sources

| Trigger | Mechanism |
|---|---|
| Google Scholar email alerts | launchd ticks every 5 min, polls iCloud INBOX directly via IMAP without a Mail.app dependency; routes new alerts through the worker |
| Journal RSS feeds | launchd same tick, polls per-feed-cadence with conditional GET; runs items through 4-LLM council relevance filter before the worker |
| Manual / Claude Code | `worker.py --add <DOI \| arXiv ID \| URL>`, or via the `add-paper` skill |

All three converge on the same `_process_paper` pipeline: classify → dedup (against glean's index) → quick-add to glean → strip noise (abstract, bogus pages) → fetch PDF → supersession check → inventory regen.

If DOI extraction succeeds but CrossRef verification temporarily 404s, the worker queues the item in `pending_verify.json` and retries later with exponential backoff instead of leaving the source alert in the inbox forever. Exhausted retries move to `pending_verify_gaveup.json` for manual review.

## Relevance filter

For RSS items and any future source that needs filtering, four LLMs vote in parallel (the "council"):

- Claude (Sonnet/Haiku) via `claude --print` (Max subscription)
- Codex via `codex exec` (OpenAI subscription)
- Gemini via `agy --print` (Google Antigravity CLI)
- Grok via `grok -p` (xAI / local ~/.grok CLI, sandboxed read-only)

Majority wins. Ties / save-vs-skip disagreements demote to `maybe` for human review. The filter reads two profile files:

- `interests.md`: auto-generated topic profile. Regenerate it from the library with `build_interests.py`.
- `interests_context.md`: hand-curated philosophical preferences. Do not auto-regenerate this file.

User decisions on `maybe` items are captured in `decisions.jsonl` and replayed as few-shot calibration in subsequent filter calls.

## Layout

```
worker.py              core add pipeline
resolver.py            DOI extraction, normalization, CrossRef metadata
pdf_fetch.py           headless Chromium PDF acquisition
supersession.py        preprint→journal merge logic
retry_queue.py         delayed re-check queue for not-yet-indexed DOIs
publishers.json        URL→DOI patterns (data-driven, editable)
inventory.py           regenerate library_publishers.md
build_interests.py     regenerate interests.md from library
relevance_filter.py    4-LLM (claude+codex+gemini+grok) consensus classifier
routing.py             shared save/maybe/skip + journal name helpers (used by poller)
custom_poller.py       active direct RSS poller (feeds.json + conditional GET + cadence)
cadence.py             per-feed poll cadence learning
feeds.json             list of monitored journal RSS/Atom feeds (edit freely)
decisions.py           user-decision capture (CLI: accept / reject / show)
eval_filter.py         labeled-set evaluation harness for the filter
recover_state.py       rebuild feed_state.json from live feed contents
deploy.sh              rsync code/config to the backend host work without runtime state

interests.md           auto-generated
interests_context.md   hand-curated
library_publishers.md  local generated DOI-prefix inventory (git-ignored)

install/
  com.miyawaki.paperintake.plist      work-only launchd polling job
  mm/*.plist                          legacy backend plists, installed on work
  mb/*.plist                          legacy local-frontend plists for mb only
  skills/add-paper/SKILL.md           Claude Code skill
  install.sh                          installs by host role; disables stale home jobs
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
- Edit `interests_context.md` to your preferences
- Generate first `interests.md`: `python3 build_interests.py --bootstrap 3`

Only `work` should run the backend LaunchAgents. Running the installer on
`home` disables stale paper-intake jobs there instead of reinstalling them.

## Known machine-specific paths

The code currently has hardcoded paths under `/Users/miyawaki/`. To port to another username, search-and-replace those paths or set up symlinks.

See `SETUP.md` for full operational details.
