"""LLM-based relevance filter for incoming papers.

Decides whether a paper should be saved to glean, queued for human review,
or skipped. Reads two profile files:
    - interests.md         (auto-generated topic profile from library)
    - interests_context.md (hand-curated philosophical preferences)

The default 'consensus' mode now uses only Grok (xAI grok CLI, headless -p +
sandboxed). Legacy backends (claude, codex, gemini) are still available for
backward compatibility via explicit --backend flags, but are no longer required.

To use multiple backends, pass a comma-separated list to --backend-allowlist:
    --backend-allowlist grok,claude

For 'consensus' with no allowlist, Grok is the only backend. If Grok is missing,
the filter fails with a clear error naming Grok specifically.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, asdict
from typing import Optional

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
INTERESTS_PATH = os.path.join(TOOL_DIR, 'interests.md')
CONTEXT_PATH = os.path.join(TOOL_DIR, 'interests_context.md')


VERDICT_SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["save", "maybe", "skip"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string", "maxLength": 500},
    },
    "required": ["decision", "confidence", "reason"],
    "additionalProperties": False,
}


@dataclass
class PaperMeta:
    title: str
    authors: str  # comma- or newline-separated
    journal: str = ''
    abstract: str = ''
    doi: str = ''
    work_type: str = ''


@dataclass
class Verdict:
    decision: str  # 'save' | 'maybe' | 'skip'
    confidence: str  # 'high' | 'medium' | 'low'
    reason: str
    backend: str = ''
    model: str = ''
    latency_s: float = 0.0


class BackendUnavailable(RuntimeError):
    """Expected backend unavailability that should not be treated as a fault."""


def _is_claude_usage_credit_error(text: str) -> bool:
    t = (text or '').lower()
    return (
        'usage credits are required' in t
        or 'request rejected (429)' in t
    )


def _claude_state_path() -> str:
    return (
        os.environ.get('PAPER_INTAKE_CLAUDE_STATE')
        or os.environ.get('LLM_HEARTBEAT_CLAUDE_STATE')
        or os.path.join(
            os.path.expanduser('~'),
            'Library',
            'Application Support',
            'llm-auth-mm',
            'claude-pmode.state',
        )
    )


def _claude_state_max_age_s() -> int:
    try:
        return int(os.environ.get('PAPER_INTAKE_CLAUDE_STATE_MAX_AGE_S',
                                  '129600'))
    except ValueError:
        return 129600


def _claude_state_says_pmode_unavailable() -> bool:
    path = _claude_state_path()
    try:
        if time.time() - os.path.getmtime(path) > _claude_state_max_age_s():
            return False
        data: dict[str, str] = {}
        with open(path) as f:
            for line in f:
                if '=' not in line:
                    continue
                key, value = line.rstrip('\n').split('=', 1)
                data[key] = value
    except OSError:
        return False
    return data.get('status') == 'unavailable'


def _claude_model_allowed_when_pmode_unavailable(model: str) -> bool:
    raw = os.environ.get(
        'PAPER_INTAKE_CLAUDE_MODELS_ALLOWED_WHEN_PMODE_UNAVAILABLE',
        'haiku',
    )
    model_key = (model or '').strip().lower()
    allowed = [m.strip().lower() for m in raw.split(',') if m.strip()]
    return any(m == model_key or m in model_key for m in allowed)


def _codex_requires_newer_cli(text: str) -> bool:
    return 'requires a newer version of Codex' in (text or '')


def _subprocess_output(r: subprocess.CompletedProcess) -> str:
    return '\n'.join(part for part in (r.stderr, r.stdout) if part).strip()


def _codex_error_preview(text: str) -> str:
    lines = [
        line for line in (text or '').splitlines()
        if 'ERROR' in line or 'requires a newer version of Codex' in line
    ]
    if lines:
        return '\n'.join(lines[-4:])[:500]
    return (text or '').strip()[:500]


def _grok_cwd() -> str:
    return os.environ.get('PAPER_INTAKE_GROK_CWD') or tempfile.gettempdir()


def _is_antigravity_unavailable(text: str) -> bool:
    t = (text or '').lower()
    return (
        'authentication required' in t
        or 'authentication timed out' in t
        or 'waiting for authentication' in t
        or 'not authenticated' in t
        or 'not logged in' in t
        or 'sign in' in t
        or 'login required' in t
        or 'no credentials' in t
        or 'unauthorized' in t
    )


# ---------- prompt construction ----------

PROMPT_TEMPLATE = """You are a relevance filter for the academic paper library \
of Osamu Miyawaki, a climate dynamics researcher. Your job is to decide whether \
an incoming paper should be saved to his glean library.

Read his research profile and durable preferences carefully, then decide.

================================================================================
RESEARCH PROFILE (auto-derived from his existing library):
================================================================================
{interests_md}

================================================================================
DURABLE PREFERENCES (hand-curated value judgments that always hold):
================================================================================
{context_md}

================================================================================
INCOMING PAPER:
================================================================================
Title:    {title}
Authors:  {authors}
Journal:  {journal}
Abstract: {abstract}

================================================================================
DECISION RULES:
================================================================================
- FIRST, regardless of topic, journal, or author: skip non-research content — \
news articles, explainers, opinion/editorial pieces, press releases, popular- \
science or magazine writeups, interviews, and blog posts. This library is for \
primary research and scholarly work only; a climate explainer in an outlet \
like The Conversation, even by an admired author, is a skip.
- An arXiv preprint is judged on the work. Do not skip it for having no \
journal version. In machine learning and computer science the arXiv \
posting is often the version that is read and cited, the same way an IEEE, \
ACM, or other allowed conference article is. EGUsphere, ESS Open Archive, \
and Research Square are not this exception.
- save: Clear fit. Core topic; OR strong adjacent topic + theory hook; OR by \
one of the inspiring authors in a relevant area; OR papers that advance \
understanding/theory in any of his core or strong-adjacent areas.
- maybe: Plausible fit but ambiguous. Borderline topic, weak theory hook, \
weakly-relevant adjacent area, or unclear from the metadata alone.
- skip: Clear poor fit. Off-topic, hyper-regional without broader dynamics, \
pure phenomenology in non-core area, weakly-relevant adjacent without theory \
hook, falls into "things to skip" lists.

The `reason` field should be one or two short sentences naming the specific \
signal that drove the decision (e.g. "Tropical convection theory by Romps; \
core topic + admired author" or "Regional China hydrology study, no broader \
mechanism").

Output ONLY a JSON object matching this schema:
  {{"decision": "save"|"maybe"|"skip", "confidence": "high"|"medium"|"low", \
"reason": "..."}}

No preamble. No commentary. No code fence."""


_INTERESTS_CACHE: Optional[str] = None
_CONTEXT_CACHE: Optional[str] = None


def _load_profile() -> tuple[str, str]:
    global _INTERESTS_CACHE, _CONTEXT_CACHE
    if _INTERESTS_CACHE is None:
        with open(INTERESTS_PATH) as f:
            _INTERESTS_CACHE = f.read()
    if _CONTEXT_CACHE is None:
        with open(CONTEXT_PATH) as f:
            _CONTEXT_CACHE = f.read()
    return _INTERESTS_CACHE, _CONTEXT_CACHE


def _recent_decisions_block(n: int = 12) -> str:
    """Return a markdown block of recent user decisions (accept/reject) on
    items the filter previously classified. Used as few-shot calibration so
    the filter shifts toward the user's actual judgments over time.
    """
    try:
        from decisions import load_recent_decisions
    except Exception:
        return ''
    decs = load_recent_decisions(n)
    if not decs:
        return ''
    lines = [
        '',
        '=' * 80,
        'RECENT USER OVERRIDES (most recent first) — these are decisions the',
        "user made on past filter verdicts. Use them to calibrate this call.",
        '=' * 80,
    ]
    for d in decs:
        lines.append(
            f'- {d["doi"]}: filter said "{d.get("filter") or "(none)"}", '
            f'user said "{d["user"]}". '
            f'Title: {(d.get("title") or "")[:90]}'
        )
    return '\n'.join(lines)


def build_prompt(meta: PaperMeta) -> str:
    interests, context = _load_profile()
    overrides = _recent_decisions_block()
    return PROMPT_TEMPLATE.format(
        interests_md=interests,
        context_md=context + overrides,
        title=meta.title or '(no title)',
        authors=meta.authors or '(no authors)',
        journal=meta.journal or '(unknown)',
        abstract=meta.abstract or '(no abstract available)',
    )


# ---------- backends ----------

def _parse_verdict_json(s: str) -> dict:
    """Extract a JSON object from possibly-noisy LLM output."""
    s = s.strip()
    # Strip code fence if present.
    if s.startswith('```'):
        lines = s.split('\n')
        if lines[0].startswith('```'):
            lines = lines[1:]
        if lines and lines[-1].strip() == '```':
            lines = lines[:-1]
        s = '\n'.join(lines).strip()
    # Find first {...} block.
    m = re.search(r'\{.*\}', s, re.DOTALL)
    if not m:
        raise ValueError(f'No JSON object in output: {s[:200]!r}')
    return json.loads(m.group(0))


def classify_with_claude(prompt: str, model: str = 'haiku',
                         timeout: int = 90) -> Verdict:
    if (
        _claude_state_says_pmode_unavailable()
        and not _claude_model_allowed_when_pmode_unavailable(model)
    ):
        raise BackendUnavailable(
            'p-mode unavailable on current subscription '
            f'for model {model!r} (cached heartbeat state)'
        )
    t0 = time.time()
    schema_json = json.dumps(VERDICT_SCHEMA)
    r = subprocess.run(
        ['claude', '--print', '--model', model,
         '--output-format', 'json',
         '--json-schema', schema_json,
         '--disallowedTools', 'Write', 'Edit', 'MultiEdit', 'Bash',
         'Read', 'Glob', 'Grep'],
        input=prompt, capture_output=True, text=True, timeout=timeout,
    )
    latency = time.time() - t0
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        if _is_claude_usage_credit_error(err):
            raise BackendUnavailable(
                'p-mode unavailable on current subscription '
                '(usage credits required)'
            )
        raise RuntimeError(f'claude failed: {err[:300]}')
    # With --output-format json + --json-schema, claude returns a wrapper
    # object whose `structured_output` field holds the schema-validated
    # response. The `result` field is empty in that mode.
    try:
        wrapper = json.loads(r.stdout)
        if isinstance(wrapper, dict) and 'structured_output' in wrapper:
            data = wrapper['structured_output']
        else:
            text = wrapper.get('result', r.stdout) if isinstance(wrapper, dict) else r.stdout
            data = _parse_verdict_json(text) if isinstance(text, str) else text
    except json.JSONDecodeError:
        data = _parse_verdict_json(r.stdout)
    return Verdict(
        decision=data['decision'], confidence=data['confidence'],
        reason=data['reason'], backend='claude', model=model,
        latency_s=round(latency, 2),
    )


def classify_with_gemini(prompt: str, model: Optional[str] = None,
                         timeout: int = 240) -> Verdict:
    t0 = time.time()
    cmd = ['agy', '--print', prompt,
           '--print-timeout', f'{timeout}s',
           '--sandbox']
    if model:
        cmd += ['--model', model]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise BackendUnavailable(
            'Antigravity CLI agy is not installed on this host'
        ) from e
    except subprocess.TimeoutExpired as e:
        out = e.output.decode() if isinstance(e.output, bytes) else e.output
        err = e.stderr.decode() if isinstance(e.stderr, bytes) else e.stderr
        timeout_text = '\n'.join(part for part in (out, err) if part)
        if _is_antigravity_unavailable(timeout_text):
            raise BackendUnavailable(
                'Antigravity CLI auth unavailable for Gemini backend'
            ) from e
        raise RuntimeError(f'gemini timed out after {timeout}s') from e
    latency = time.time() - t0
    if r.returncode != 0:
        err = (r.stderr or r.stdout).strip()
        if _is_antigravity_unavailable(err):
            raise BackendUnavailable(
                'Antigravity CLI auth unavailable for Gemini backend'
            )
        raise RuntimeError(f'gemini failed: {err[:300]}')
    # Antigravity print mode normally returns plain assistant text. Preserve
    # wrapper parsing in case future versions add a JSON envelope.
    raw = r.stdout
    if _is_antigravity_unavailable(raw) and not re.search(r'\{.*\}', raw, re.DOTALL):
        raise BackendUnavailable(
            'Antigravity CLI auth unavailable for Gemini backend'
        )
    text = raw
    try:
        wrapper = json.loads(raw)
        if isinstance(wrapper, dict):
            for k in ('response', 'result', 'text', 'content', 'output'):
                v = wrapper.get(k)
                if isinstance(v, str):
                    text = v
                    break
                if isinstance(v, dict):
                    text = json.dumps(v)
                    break
    except json.JSONDecodeError:
        pass
    data = _parse_verdict_json(text)
    return Verdict(
        decision=data['decision'], confidence=data['confidence'],
        reason=data['reason'], backend='gemini',
        model=model or 'default', latency_s=round(latency, 2),
    )


def classify_with_codex(prompt: str, model: Optional[str] = None,
                        timeout: int = 120) -> Verdict:
    t0 = time.time()
    base_cmd = ['codex', 'exec', '--skip-git-repo-check',
                '--sandbox', 'read-only',
                '--dangerously-bypass-approvals-and-sandbox']
    fallback_model = os.environ.get('PAPER_INTAKE_CODEX_FALLBACK_MODEL',
                                    'gpt-5.4').strip()
    # Schema file
    with tempfile.NamedTemporaryFile('w', suffix='.json', delete=False) as f:
        json.dump(VERDICT_SCHEMA, f)
        schema_path = f.name
    # Output last-message file
    out_path = schema_path.replace('.json', '.out')
    used_model = model

    def _cmd_for(model_name: Optional[str]) -> list[str]:
        cmd = list(base_cmd)
        if model_name:
            cmd += ['-m', model_name]
        return cmd + ['--output-schema', schema_path,
                      '--output-last-message', out_path]

    try:
        cmd = _cmd_for(model)
        r = subprocess.run(cmd, input=prompt, capture_output=True,
                           text=True, timeout=timeout)
        if (
            r.returncode != 0
            and model is None
            and fallback_model
            and _codex_requires_newer_cli(_subprocess_output(r))
        ):
            used_model = fallback_model
            r = subprocess.run(_cmd_for(fallback_model), input=prompt,
                               capture_output=True, text=True,
                               timeout=timeout)

        latency = time.time() - t0
        if r.returncode != 0:
            raise RuntimeError(
                f'codex failed: {_codex_error_preview(_subprocess_output(r))}'
            )
        try:
            with open(out_path) as f:
                text = f.read()
        except Exception:
            text = r.stdout
    finally:
        for path in (schema_path, out_path):
            try:
                os.unlink(path)
            except Exception:
                pass
    data = _parse_verdict_json(text)
    return Verdict(
        decision=data['decision'], confidence=data['confidence'],
        reason=data['reason'], backend='codex',
        model=used_model or 'default',
        latency_s=round(latency, 2),
    )


def classify_with_grok(prompt: str, model: Optional[str] = None,
                       timeout: int = 120) -> Verdict:
    """Invoke grok (xAI) via the local grok CLI in headless single-turn mode.

    Uses --sandbox read-only and a broad --disallowed-tools denylist so the
    classification call cannot modify state, run commands, or spawn agents.
    Output is captured via --output-format json; the verdict JSON is parsed
    from the wrapper's `text` field (prompt already instructs pure JSON).
    """
    t0 = time.time()
    disallowed = (
        'Agent,run_terminal_cmd,web_search,web_fetch,search_replace,'
        'read_file,list_dir,grep,write_file,edit_file'
    )

    def _run(output_format: str) -> subprocess.CompletedProcess:
        cmd = [
            'grok', '-p', prompt,
            '--output-format', output_format,
            '--verbatim',
            '--no-plan',
            '--cwd', _grok_cwd(),
            '--sandbox', 'read-only',
            '--disallowed-tools', disallowed,
            '--no-subagents',
            '--no-memory',
            '--disable-web-search',
        ]
        if model:
            cmd += ['-m', model]
        return subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout)

    r = _run('json')
    if r.returncode != 0:
        raise RuntimeError(f'grok failed: {r.stderr.strip()[:300]}')

    try:
        wrapper = json.loads(r.stdout)
        if isinstance(wrapper, dict):
            text = wrapper.get('text') or ''
        else:
            text = r.stdout
    except json.JSONDecodeError:
        text = r.stdout

    try:
        data = _parse_verdict_json(text)
    except ValueError:
        r = _run('plain')
        if r.returncode != 0:
            raise RuntimeError(f'grok failed: {r.stderr.strip()[:300]}')
        text = r.stdout
        data = _parse_verdict_json(text)

    latency = time.time() - t0
    return Verdict(
        decision=data['decision'], confidence=data['confidence'],
        reason=data['reason'], backend='grok', model=model or 'default',
        latency_s=round(latency, 2),
    )


# ---------- consensus reconciliation ----------

_CONF_RANK = {'high': 3, 'medium': 2, 'low': 1}
_DEC_RANK = {'save': 2, 'maybe': 1, 'skip': 0}


def reconcile(*verdicts: Verdict) -> Verdict:
    """Combine N backends' verdicts into a consensus decision.

    Strategy:
    - All agree: keep, confidence = best of inputs (independent agreement
      strengthens).
    - Majority (e.g. 2 of 3) agrees: take majority, confidence = medium
      (one dissenting voice = mild caveat).
    - No majority: take 'maybe' with confidence low (truly ambiguous).
    - Special-case 2-input ties (save vs skip): demote to 'maybe' since there's
      no tiebreaker.
    """
    if not verdicts:
        raise ValueError('reconcile requires at least one verdict')
    if len(verdicts) == 1:
        return verdicts[0]

    decisions = [v.decision for v in verdicts]
    backend_tag = '+'.join(v.backend for v in verdicts)
    model_tag = '+'.join(v.model for v in verdicts)
    max_latency = round(max(v.latency_s for v in verdicts), 2)

    # Tally votes.
    counts: dict[str, int] = {}
    for d in decisions:
        counts[d] = counts.get(d, 0) + 1
    top_count = max(counts.values())
    winners = [d for d, c in counts.items() if c == top_count]

    def _detail(prefix: str, conf: str, decision: str) -> str:
        votes = ', '.join(
            f'{v.backend}={v.decision}/{v.confidence}' for v in verdicts
        )
        parts = [f'{v.backend}({v.decision},{v.confidence}): {v.reason}'
                 for v in verdicts]
        return f'{prefix}; votes: {votes} | ' + ' || '.join(parts)

    if top_count == len(verdicts):
        # Unanimous.
        conf = max((v.confidence for v in verdicts),
                   key=lambda c: _CONF_RANK[c])
        return Verdict(decision=decisions[0], confidence=conf,
                       reason=_detail('UNANIMOUS', conf, decisions[0]),
                       backend=backend_tag, model=model_tag,
                       latency_s=max_latency)

    if len(winners) == 1:
        # Majority.
        winner = winners[0]
        return Verdict(decision=winner, confidence='medium',
                       reason=_detail(f'MAJORITY ({top_count}/{len(verdicts)})',
                                      'medium', winner),
                       backend=backend_tag, model=model_tag,
                       latency_s=max_latency)

    # Tie or full dispersion → defer to human via 'maybe'.
    return Verdict(decision='maybe', confidence='low',
                   reason=_detail(f'TIE/DISPUTED ({"-".join(sorted(winners))})',
                                  'low', 'maybe'),
                   backend=backend_tag, model=model_tag,
                   latency_s=max_latency)


# ---------- public API ----------

_BACKEND_FNS = {
    'claude': lambda p, m: classify_with_claude(p, model=m or 'haiku'),
    'codex':  lambda p, m: classify_with_codex(p, model=m),
    'gemini': lambda p, m: classify_with_gemini(p, model=m),
    'grok':   lambda p, m: classify_with_grok(p, model=m),
}


def _get_consensus_backends(allowlist: Optional[list[str]] = None) -> dict:
    """Return the backends to use for consensus mode.
    
    If allowlist is None, default to grok only.
    If allowlist is provided, validate and return those backends.
    """
    if allowlist is None:
        # Default: Grok only
        if 'grok' not in _BACKEND_FNS:
            raise RuntimeError(
                'Grok backend is not available. '
                'The grok CLI is required for the default relevance filter. '
                'Install it or pass --backend-allowlist with available backends.'
            )
        return {'grok': _BACKEND_FNS['grok']}
    
    # Validate allowlist
    backends = {}
    for name in allowlist:
        if name not in _BACKEND_FNS:
            raise ValueError(f'unknown backend {name!r}')
        backends[name] = _BACKEND_FNS[name]
    
    if not backends:
        raise ValueError('backend allowlist is empty; at least one backend is required')
    
    return backends


def classify_paper(meta: PaperMeta, backend: str = 'consensus',
                   model: Optional[str] = None,
                   parallel: bool = True,
                   backend_allowlist: Optional[list[str]] = None) -> Verdict:
    """Classify a paper using one or more LLM backends.
    
    Args:
        meta: Paper metadata to classify
        backend: 'consensus' (default), or a specific backend name
        model: Optional model name to pass to the backend
        parallel: If True, run consensus backends in parallel
        backend_allowlist: For consensus mode, list of backend names to use.
                          If None, defaults to ['grok'] only.
    """
    prompt = build_prompt(meta)
    if backend in _BACKEND_FNS:
        return _BACKEND_FNS[backend](prompt, model)
    if backend == 'consensus':
        # Run allowed backends (default: grok only), then reconcile.
        backends = _get_consensus_backends(backend_allowlist)
        
        if parallel and len(backends) > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(backends)) as ex:
                futs = {b: ex.submit(fn, prompt, model)
                        for b, fn in backends.items()}
                verdicts = []
                for b, fut in futs.items():
                    try:
                        verdicts.append(fut.result())
                    except BackendUnavailable as e:
                        sys.stderr.write(f'INFO: {b} backend skipped: {e}\n')
                    except Exception as e:
                        sys.stderr.write(f'WARN: {b} backend failed: {e}\n')
        else:
            verdicts = []
            for b, fn in backends.items():
                try:
                    verdicts.append(fn(prompt, model))
                except BackendUnavailable as e:
                    sys.stderr.write(f'INFO: {b} backend skipped: {e}\n')
                except Exception as e:
                    sys.stderr.write(f'WARN: {b} backend failed: {e}\n')
        
        if not verdicts:
            # Provide a clear error message
            tried = ', '.join(backends.keys())
            if backend_allowlist is None:
                raise RuntimeError(
                    f'Grok backend failed. The grok CLI is required for the '
                    f'default relevance filter. Ensure it is installed and working.'
                )
            raise RuntimeError(
                f'All backends failed: {tried}. At least one working backend '
                f'is required.'
            )
        return reconcile(*verdicts)
    raise ValueError(f'unknown backend {backend!r}')


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--title', required=True)
    ap.add_argument('--authors', default='')
    ap.add_argument('--journal', default='')
    ap.add_argument('--abstract', default='')
    ap.add_argument('--doi', default='')
    ap.add_argument('--backend',
                    choices=['claude', 'codex', 'gemini', 'grok', 'consensus', 'all'],
                    default='consensus',
                    help='consensus = run allowed backends (default: grok only), '
                         'reconcile via majority vote. all = run all available '
                         'backends and print each verdict separately. '
                         'Or specify a single backend name.')
    ap.add_argument('--backend-allowlist',
                    help='Comma-separated list of backends to use in consensus mode. '
                         'Default: grok. Example: --backend-allowlist grok,claude')
    ap.add_argument('--model', default=None)
    args = ap.parse_args()
    
    # Parse allowlist if provided
    allowlist = None
    if args.backend_allowlist:
        allowlist = [b.strip() for b in args.backend_allowlist.split(',') if b.strip()]
    
    meta = PaperMeta(title=args.title, authors=args.authors,
                     journal=args.journal, abstract=args.abstract,
                     doi=args.doi)
    if args.backend == 'all':
        for b in list(_BACKEND_FNS.keys()):
            try:
                v = classify_paper(meta, backend=b, model=args.model)
            except Exception as e:
                print(f'{b}: ERROR {e}', file=sys.stderr)
                continue
            print(json.dumps(asdict(v), indent=2))
    else:
        try:
            v = classify_paper(meta, backend=args.backend, model=args.model,
                             backend_allowlist=allowlist)
        except Exception as e:
            print(f'{args.backend}: ERROR {e}', file=sys.stderr)
            sys.exit(1)
        print(json.dumps(asdict(v), indent=2))


if __name__ == '__main__':
    main()
