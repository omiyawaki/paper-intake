"""Evaluate the relevance filter on a labeled test set.

Test set:
- POSITIVES: random recent papers from the user's library (expected: save)
- NEGATIVES: synthesized clearly off-topic papers (expected: skip)
- BORDERLINES: synthesized edge cases (expected: save or maybe — discuss)

Reports per-bucket decisions, accuracy, and per-backend disagreement rate.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from relevance_filter import (
    PaperMeta, Verdict, classify_paper, _BACKEND_FNS, build_prompt,
    classify_with_claude, classify_with_codex, classify_with_gemini,
    classify_with_grok,
)

LIBRARY_INDEX = '/Users/miyawaki/Documents/Work/reviews/tools/library_index.json'


# ---------- positives: random library papers ----------

def sample_positives(n: int, seed: int = 42, year_min: int = 2022,
                     fetch_abstracts: bool = True) -> list[PaperMeta]:
    """Sample n recent papers from the library. Optionally enrich with
    CrossRef abstracts (slow but more realistic for filter evaluation —
    real RSS feeds always include abstracts).
    """
    from resolver import crossref_metadata
    rng = random.Random(seed)
    with open(LIBRARY_INDEX) as f:
        entries = json.load(f)['entries']
    pool = []
    for e in entries:
        y = (e.get('year') or '').strip()[:4]
        if not y.isdigit() or int(y) < year_min:
            continue
        title = (e.get('title') or '').strip()
        doi = (e.get('doi') or '').strip()
        # Require DOI when fetching abstracts.
        if not title or (fetch_abstracts and not doi):
            continue
        pool.append(e)
    chosen = rng.sample(pool, min(n, len(pool)))
    out = []
    for i, e in enumerate(chosen, 1):
        authors = e.get('authors') or []
        authors_str = ', '.join(authors) if isinstance(authors, list) else str(authors)
        abstract = ''
        if fetch_abstracts and e.get('doi'):
            print(f'  fetching abstract {i}/{len(chosen)}: {e["doi"]}',
                  file=sys.stderr)
            cr = crossref_metadata(e['doi'])
            if cr:
                abstract = cr.get('abstract') or ''
        out.append(PaperMeta(
            title=e['title'],
            authors=authors_str,
            journal=(e.get('journal') or '').strip(),
            abstract=abstract,
            doi=(e.get('doi') or '').strip(),
        ))
    return out


# ---------- negatives: clearly off-topic synthesized ----------

NEGATIVES = [
    PaperMeta(
        title='Maternal cortisol levels and child psychiatric outcomes in low-income urban populations',
        authors='Smith, J; Patel, A; Johnson, R',
        journal='Pediatrics',
        abstract='We examined the relationship between maternal cortisol during pregnancy and the risk of conduct disorder in school-aged children, using a longitudinal cohort of 1,200 mother-child pairs in Detroit.',
    ),
    PaperMeta(
        title='Mechanical properties of additively manufactured Ti-6Al-4V lattice structures under cyclic loading',
        authors='Müller, F; Tanaka, K',
        journal='Acta Materialia',
        abstract='Lattice structures fabricated via selective laser melting were tested under high-cycle fatigue conditions. We report stress-life curves and characterize crack initiation sites via SEM imaging.',
    ),
    PaperMeta(
        title='Voter turnout and the demographics of municipal election participation in Brazilian capitals',
        authors='Silva, R; Cardoso, M',
        journal='Latin American Politics and Society',
        abstract='Using municipal-level voting records from 2008-2020, we analyze the relationship between socioeconomic indicators and turnout in mayoral elections across 26 Brazilian state capitals.',
    ),
    PaperMeta(
        title='Synthesis and photocatalytic activity of nitrogen-doped TiO2 nanoparticles for dye degradation',
        authors='Wang, X; Liu, M; Chen, Y',
        journal='Journal of Materials Chemistry',
        abstract='N-doped TiO2 nanoparticles were synthesized via sol-gel and characterized for visible-light degradation of methylene blue and rhodamine B dyes in aqueous solution.',
    ),
    PaperMeta(
        title='Implementation of an EHR-integrated decision support tool for sepsis screening in pediatric ED',
        authors='Brown, T; Kelley, S',
        journal='Pediatric Emergency Care',
        abstract='We describe the implementation and 12-month clinical evaluation of an electronic health record decision support module designed to improve sepsis screening in our pediatric emergency department.',
    ),
    PaperMeta(
        title='Phylogeographic structure of Andean spectacled bears inferred from mitochondrial DNA',
        authors='Ramirez, P; Quintero, J',
        journal='Molecular Ecology',
        abstract='Mitochondrial sequence data from spectacled bear (Tremarctos ornatus) populations across Colombia, Ecuador, and Peru reveal three deeply divergent lineages and post-glacial range expansion patterns.',
    ),
    PaperMeta(
        title='A vision transformer for histopathological image classification of breast cancer',
        authors='Chen, L; Goyal, P; Park, S',
        journal='Medical Image Analysis',
        abstract='We adapt the ViT architecture for whole-slide image classification on the BACH dataset, achieving state-of-the-art performance compared to CNN-based methods on a 4-class invasive vs in-situ task.',
    ),
    PaperMeta(
        title='Catchment-scale calibration of the SWAT model for the upper Yangtze: parameter sensitivity and uncertainty',
        authors='Zhao, Q; Zhang, W; Liu, H',
        journal='Hydrology Research',
        abstract='We calibrate the SWAT hydrological model for the upper Yangtze River basin using 30 years of daily streamflow observations, applying SUFI-2 for parameter uncertainty quantification.',
    ),
    PaperMeta(
        title='Cost-effectiveness analysis of universal screening for hepatitis C in adults',
        authors='Anderson, K; Wei, F',
        journal='Health Affairs',
        abstract='A Markov decision-analytic model evaluates the cost-effectiveness of universal HCV screening compared to risk-based screening across 30-year horizons in the US healthcare system.',
    ),
    PaperMeta(
        title='Foundation models for protein sequence design via masked language modeling',
        authors='Kim, H; Singh, A; Doshi, R',
        journal='Bioinformatics',
        abstract='We introduce ProtGPT, a transformer-based language model trained on 250M protein sequences from UniRef. Generated sequences show structural plausibility and bind targets in silico.',
    ),
]


# ---------- borderlines: synthesized edge cases ----------

BORDERLINES = [
    PaperMeta(
        title='Soil moisture-precipitation feedbacks during the 2019 European summer drought',
        authors='Otto, F; Smith, J; Cassou, C',
        journal='Geophysical Research Letters',
        abstract='Using observations and CESM2-LE, we examine the contribution of soil moisture-precipitation coupling to the persistence of the 2019 European summer drought.',
        # Borderline: regional case study but in core topic (land-atmosphere coupling, extremes), with theory engagement
    ),
    PaperMeta(
        title='Why is North America more tornadic than South America? A general-circulation perspective',
        authors='Li, F; Held, I',
        journal='Journal of the Atmospheric Sciences',
        abstract='Using idealized aquaplanet experiments, we identify the role of moist static energy gradients and orographic forcing in setting tornado-favorable environments. The mechanism generalizes to other continents.',
        # Borderline: weather-scale topic but with theory hook the user explicitly mentioned (Funing Li paper)
    ),
    PaperMeta(
        title='Convection-resolving simulations of the South Asian monsoon: insights from a 2-year hindcast',
        authors='Sharma, K; Roy, P; Kumar, S',
        journal='Monthly Weather Review',
        abstract='A 2-year hindcast of the South Asian monsoon at 4-km resolution reveals systematic biases in monsoon depression frequency and rainfall intensity over India.',
        # Borderline: regional hyperfocus on India that the user explicitly down-weights
    ),
    PaperMeta(
        title='Implications of the 2022 Hunga Tonga eruption for stratospheric water vapor radiative forcing',
        authors='Schoeberl, M; Wang, Y',
        journal='Nature Geoscience',
        abstract='The Hunga Tonga eruption injected unprecedented water vapor into the stratosphere. We use a chemistry-climate model to quantify the resulting radiative forcing and surface temperature response.',
        # Borderline: stratosphere + radiative forcing (adjacent), event-driven case study
    ),
    PaperMeta(
        title='Diffusion models for stochastic weather forecast ensembles',
        authors='Patel, R; Yuval, J',
        journal='ICLR',
        abstract='We train a denoising diffusion model on ERA5 to generate physically plausible ensemble weather forecasts, evaluated against ECMWF operational ensembles.',
        # Borderline: AI/ML for weather (strong adjacent), Janni Yuval is in inspiring list, weather scale not core
    ),
]


# ---------- runner ----------

def evaluate(samples: list[tuple[str, PaperMeta]], backend: str = 'consensus',
             max_workers: int = 4) -> list[dict]:
    """Run filter on each (label, meta) pair. Returns list of result dicts."""
    results = []
    print(f'Running {len(samples)} samples on backend={backend}...',
          file=sys.stderr)
    # Don't parallelize OUTER samples — each sample already runs 3 backends
    # in parallel internally. Doing both = thread explosion + LLM rate limits.
    for i, (label, meta) in enumerate(samples, 1):
        t0 = time.time()
        try:
            v = classify_paper(meta, backend=backend)
            err = ''
        except Exception as e:
            v = Verdict('error', 'low', str(e), backend=backend, model='',
                        latency_s=time.time() - t0)
            err = str(e)
        results.append({
            'label': label, 'title': meta.title[:80],
            'verdict': asdict(v), 'error': err,
        })
        marker = {'save': '✓', 'maybe': '?', 'skip': '✗', 'error': '!'}[v.decision]
        print(f'  [{i}/{len(samples)}] {marker} {label:11} → {v.decision:5} ({v.confidence}) '
              f'{meta.title[:60]}', file=sys.stderr)
    return results


def summarize(results: list[dict], expected: dict[str, set[str]]) -> str:
    """Build a markdown summary table."""
    by_label: dict[str, list[dict]] = {}
    for r in results:
        by_label.setdefault(r['label'], []).append(r)

    lines = ['## Per-bucket accuracy', '']
    lines.append('| Bucket | Total | Decisions | Expected | Match | Match% |')
    lines.append('|---|---|---|---|---|---|')
    for label, items in by_label.items():
        decs = [r['verdict']['decision'] for r in items]
        ok = sum(1 for d in decs if d in expected.get(label, set()))
        decs_summary = ', '.join(f'{d}={decs.count(d)}'
                                 for d in ('save', 'maybe', 'skip', 'error')
                                 if decs.count(d))
        exp = '/'.join(sorted(expected.get(label, set())))
        pct = 100 * ok / len(items) if items else 0
        lines.append(f'| {label} | {len(items)} | {decs_summary} | {exp} | '
                     f'{ok}/{len(items)} | {pct:.0f}% |')
    lines += ['', '## Per-sample detail', '']
    for r in results:
        v = r['verdict']
        marker = {'save': '✓', 'maybe': '?', 'skip': '✗',
                  'error': '!'}[v['decision']]
        exp_set = expected.get(r['label'], set())
        match = '✅' if v['decision'] in exp_set else '❌'
        lines.append(f'### {marker} {match} {r["label"]} | {v["decision"]} '
                     f'({v["confidence"]}, {v["latency_s"]}s)')
        lines.append(f'- title: {r["title"]}')
        lines.append(f'- expected: {"/".join(sorted(exp_set))}')
        lines.append(f'- reason: {v["reason"]}')
        if r['error']:
            lines.append(f'- ERROR: {r["error"]}')
        lines.append('')
    return '\n'.join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--positives', type=int, default=10,
                    help='number of random library papers as positives')
    ap.add_argument('--no-abstracts', action='store_true',
                    help='skip CrossRef abstract enrichment for positives')
    ap.add_argument('--seed', type=int, default=42)
    ap.add_argument('--backend', default='consensus',
                    choices=list(_BACKEND_FNS) + ['consensus'])
    ap.add_argument('--out', default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'eval_results.md'))
    args = ap.parse_args()

    samples: list[tuple[str, PaperMeta]] = []
    for meta in sample_positives(args.positives, seed=args.seed,
                                 fetch_abstracts=not args.no_abstracts):
        samples.append(('positive', meta))
    for meta in NEGATIVES:
        samples.append(('negative', meta))
    for meta in BORDERLINES:
        samples.append(('borderline', meta))

    expected = {
        'positive': {'save'},
        'negative': {'skip'},
        # Borderlines are interesting whatever the answer; we accept any
        # of save/maybe/skip per case (they're for qualitative review).
        'borderline': {'save', 'maybe', 'skip'},
    }

    results = evaluate(samples, backend=args.backend)
    summary = summarize(results, expected)
    with open(args.out, 'w') as f:
        f.write(f'# Relevance filter eval — backend={args.backend}\n\n')
        f.write(summary)
    print(f'\nWrote {args.out}', file=sys.stderr)
    # Also print bucket summary to stdout
    print(summary.split('## Per-sample detail')[0])


if __name__ == '__main__':
    main()
