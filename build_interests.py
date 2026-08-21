"""Build a draft `interests.md` from a sample of the user's glean library.

Samples ~200 recent + 50 older entries, hands the title/journal/author/year
list to an LLM (via the `grok` CLI by default) and asks it to characterize
the user's research interests as a structured profile.

The result is the LLM's first-pass guess. The user is expected to edit it.

Use --cli to specify a different LLM CLI (claude, grok, etc).
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import random
import subprocess
import sys
from typing import Optional

LIBRARY_INDEX = '/Users/miyawaki/Documents/Work/reviews/tools/library_index.json'
DEFAULT_OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           'interests.md')


_BUCKETS = [
    ('current',     2024, 2100, 70),  # last ~3 yr
    ('recent',      2018, 2023, 70),  # last ~3-8 yr
    ('established', 2008, 2017, 70),  # 8-17 yr ago
    ('foundational',1860, 2007, 50),  # 17+ yr ago, including classics
]


def sample_library(seed: int = 0,
                   bucket_overrides: Optional[dict] = None
                   ) -> tuple[list[dict], dict]:
    """Sample evenly across era buckets, not just recent papers.

    Long-tracked topics (papers spanning many eras) are stronger evidence of
    a core, durable interest than topics that only appear in recent years.
    Equal sampling across buckets gives the LLM a balanced view rather than
    one biased toward whatever the user happens to be reading right now.
    """
    rng = random.Random(seed)
    overrides = bucket_overrides or {}
    with open(LIBRARY_INDEX) as f:
        entries = json.load(f)['entries']

    buckets: dict[str, list[dict]] = {name: [] for name, *_ in _BUCKETS}
    for e in entries:
        y = (e.get('year') or '').strip()[:4]
        if not y.isdigit():
            continue
        yi = int(y)
        for name, lo, hi, _ in _BUCKETS:
            if lo <= yi <= hi:
                buckets[name].append(e)
                break

    sampled: list[dict] = []
    bucket_summary = {}
    for name, lo, hi, default_n in _BUCKETS:
        n = overrides.get(name, default_n)
        pool = buckets[name]
        chosen = rng.sample(pool, min(n, len(pool)))
        sampled.extend(chosen)
        bucket_summary[name] = {
            'pool': len(pool), 'sampled': len(chosen),
            'years': f'{lo}-{hi}' if hi < 2100 else f'{lo}+',
        }

    journal_freq = collections.Counter(
        (e.get('journal') or '').strip() for e in entries
    )
    summary = {
        'total': len(entries),
        'buckets': bucket_summary,
        'top_journals': journal_freq.most_common(20),
    }
    return sampled, summary


def render_papers(papers: list[dict]) -> str:
    lines = []
    for e in papers:
        title = (e.get('title') or '').strip()
        journal = (e.get('journal') or '').strip()
        year = (e.get('year') or '').strip()[:4]
        authors = e.get('authors') or []
        first = authors[0].split(',')[0] if authors else ''
        line = f"- {title}"
        meta = []
        if first:
            meta.append(first)
        if journal:
            meta.append(journal)
        if year:
            meta.append(year)
        if meta:
            line += f" ({', '.join(meta)})"
        lines.append(line)
    return '\n'.join(lines)


PROMPT = """You are helping characterize a researcher's interests by looking at \
papers they've saved to their reference library over time.

Below is a sample of {sample_total} papers from their library of {total} total \
papers, drawn evenly across four time eras so the picture isn't dominated by \
recent activity:
{bucket_summary}

Important framing — topics that PERSIST across eras are stronger evidence of \
core, durable interests than topics only present in recent papers. A theme \
appearing in both 2010 and 2025 papers is central to this researcher's \
identity. A theme only in recent papers may be exploratory or transient.

Top 20 journals by count in their full library:
{top_journals}

Sample of {sample_total} papers (mixed across eras):
{papers}

Produce a structured `interests.md` file in markdown with these sections, in \
order. Be specific and concrete — name actual phenomena, methods, regions, \
not vague labels like "atmospheric science."

# Research interests

## Core topics
Bullet list of the main scientific topics they actively work on (5-10 bullets).

## Methodology / approach
Bullet list of the techniques, models, datasets, frameworks they use.

## Adjacent / secondary interests
Bullet list of topics that show up but aren't central — papers they save to \
stay informed but don't necessarily build on.

## Likely not core anymore
Bullet list of areas that are well-represented in older papers but rare in \
recent ones — things they may have moved on from.

## Things to skip when filtering
Bullet list of topic areas, paper types, or signals that suggest a paper is \
NOT a fit for this library. Be specific (e.g. "purely chemistry papers \
without atmospheric application").

End the file with a single line:
> Edit this file to refine. The relevance filter reads it on every run.

CRITICAL OUTPUT RULES — these override your default behavior:
- Do NOT use any tools (no Write, no Edit, no Bash, no Read).
- Do NOT add any preamble like "Here is..." or "I'll create..." or "Please approve...".
- Do NOT add any postamble like "Please save this..." or "A few notes...".
- Do NOT wrap your answer in a code fence (no ``` markers).
- Output ONLY the raw markdown content, starting with the literal text "# Research interests" and ending with the blockquote line. Nothing before, nothing after."""


def call_llm(prompt: str, cli: str = 'grok', model: Optional[str] = None,
             timeout: int = 180) -> str:
    """Invoke an LLM CLI for a one-shot call.
    
    Supports:
    - grok: xAI grok CLI (headless single-turn mode)
    - claude: Anthropic claude-code CLI (subscription-billed)
    
    The grok CLI is the default and does not require a subscription.
    """
    if cli == 'grok':
        cmd = ['grok', '-p', prompt,
               '--output-format', 'plain',
               '--verbatim',
               '--no-plan',
               '--no-subagents',
               '--no-memory',
               '--disable-web-search']
        if model:
            cmd += ['-m', model]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f'grok CLI failed: {r.stderr.strip() or r.stdout.strip()}')
        return r.stdout.strip()
    
    elif cli == 'claude':
        # Claude Code subscription mode
        cmd = ['claude', '--print']
        if model:
            cmd += ['--model', model]
        cmd += ['--disallowedTools', 'Write', 'Edit', 'MultiEdit', 'Bash',
                'NotebookEdit', 'Read', 'Glob', 'Grep', 'TodoWrite']
        r = subprocess.run(cmd, input=prompt, capture_output=True, text=True,
                          timeout=timeout)
        if r.returncode != 0:
            raise RuntimeError(f'claude CLI failed: {r.stderr.strip() or r.stdout.strip()}')
        out = r.stdout.strip()
        # Strip outer code fence if present (Claude sometimes wraps answers).
        if out.startswith('```'):
            lines = out.split('\n')
            if lines and lines[0].startswith('```'):
                lines = lines[1:]
            if lines and lines[-1].strip() == '```':
                lines = lines[:-1]
            out = '\n'.join(lines).strip()
        return out
    
    else:
        raise ValueError(f'unknown LLM CLI: {cli!r}. Supported: grok, claude')


SYNTHESIS_PROMPT = """You produced {n} independent characterizations of a \
researcher's interests, each from a different random sample of their library. \
Below are all {n} drafts.

Synthesize them into a SINGLE final `interests.md`. Use these rules:
- Topics appearing in MOST drafts → strongest core interests, keep them.
- Topics in only one or two drafts → weaker signal, demote to "secondary" or \
  drop entirely if vague.
- For each kept topic, prefer the most concrete, specific phrasing across the \
  drafts (e.g. "ITCZ shifts and Hadley cell width" beats "tropical dynamics").
- Reconcile contradictions (e.g. one draft puts X in "core", another in \
  "secondary") by choosing what most drafts agreed on.
- Same section structure as each draft.

The {n} drafts:

{drafts}

CRITICAL OUTPUT RULES — these override your default behavior:
- Do NOT use any tools.
- Do NOT add any preamble, postamble, or commentary.
- Do NOT wrap in a code fence.
- Output ONLY the synthesized markdown, starting with "# Research interests" \
  and ending with the blockquote line."""


def build_one_draft(seed: int, cli: str, model: Optional[str],
                    verbose: bool = True) -> str:
    sample, summary = sample_library(seed=seed)
    bucket_lines = '\n'.join(
        f'- {name} ({info["years"]}): {info["sampled"]} of {info["pool"]} sampled'
        for name, info in summary['buckets'].items()
    )
    top_j = '\n'.join(f'- {j} ({c})' for j, c in summary['top_journals'] if j)
    prompt = PROMPT.format(
        total=summary['total'],
        bucket_summary=bucket_lines,
        top_journals=top_j,
        sample_total=len(sample),
        papers=render_papers(sample),
    )
    if verbose:
        print(f'  draft seed={seed}: prompt {len(prompt):,} chars',
              file=sys.stderr)
    return call_llm(prompt, cli=cli, model=model)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--out', default=DEFAULT_OUT)
    ap.add_argument('--bootstrap', type=int, default=3,
                    help='number of independent drafts to produce, then '
                         'synthesize. 1 = single draft, no synthesis. '
                         'Default 3 for robustness.')
    ap.add_argument('--cli', default='grok',
                    choices=['grok', 'claude'],
                    help='LLM CLI to use (default: grok)')
    ap.add_argument('--model', default=None,
                    help='model name to pass to the CLI (optional)')
    ap.add_argument('--seed-base', type=int, default=0,
                    help='base seed; drafts use seed_base + i')
    ap.add_argument('--keep-drafts', action='store_true',
                    help='write each individual draft to <out>.draft<N>.md')
    args = ap.parse_args()

    cli_display = f'{args.cli}' + (f' --model {args.model}' if args.model else '')
    print(f'Building {args.bootstrap} draft(s) with {cli_display}...',
          file=sys.stderr)
    drafts = []
    for i in range(args.bootstrap):
        d = build_one_draft(seed=args.seed_base + i, cli=args.cli,
                           model=args.model)
        drafts.append(d)
        if args.keep_drafts:
            p = f'{args.out}.draft{i+1}.md'
            with open(p, 'w') as f:
                f.write(d + '\n')
            print(f'  saved {p}', file=sys.stderr)

    if len(drafts) == 1:
        final = drafts[0]
    else:
        print(f'Synthesizing {len(drafts)} drafts...', file=sys.stderr)
        merged_drafts = '\n\n---\nDRAFT {n}:\n---\n\n{body}'.join('') if False else ''
        # Concat with separators
        sep = '\n\n' + ('=' * 60) + '\n'
        merged = sep.join(
            f'DRAFT {i+1}:\n\n{d}' for i, d in enumerate(drafts)
        )
        final = call_llm(
            SYNTHESIS_PROMPT.format(n=len(drafts), drafts=merged),
            cli=args.cli,
            model=args.model,
        )

    with open(args.out, 'w') as f:
        f.write(final + '\n')
    print(f'Wrote {args.out} ({len(final):,} chars)', file=sys.stderr)


if __name__ == '__main__':
    main()
