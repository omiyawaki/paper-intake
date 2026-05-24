"""Per-feed polling cadence learning.

Looks at recent publication timestamps for a feed and recommends a polling
interval. Goal: poll often enough that latency is small relative to the
feed's natural release rhythm, but not so often that we waste publisher
bandwidth.

Heuristic:
    cadence = clamp(median_inter_arrival / 2, min, max)

Halving the median means we typically have at least one poll between
consecutive publications. Clamping bounds it so we don't poll a daily
journal every 30 seconds (way under publisher rate limits) or check a
near-dormant journal every week (and miss a flurry).
"""
from __future__ import annotations

import statistics
from typing import Iterable, Optional

DEFAULT_MIN = 15 * 60        # 15 min — never poll faster than this
DEFAULT_MAX = 6 * 60 * 60    # 6 hr — never sleep longer than this
DEFAULT_FALLBACK = 60 * 60   # 1 hr — when we have no data


def cadence_from_intervals(intervals_s: Iterable[float],
                           min_s: float = DEFAULT_MIN,
                           max_s: float = DEFAULT_MAX,
                           fallback_s: float = DEFAULT_FALLBACK) -> float:
    """Compute polling interval in seconds from inter-arrival intervals."""
    intervals = [i for i in intervals_s if i > 0]
    if len(intervals) < 3:
        return fallback_s
    median = statistics.median(intervals)
    suggested = median / 2.0
    return float(max(min_s, min(max_s, suggested)))


def cadence_from_timestamps(timestamps_s: Iterable[float], **kwargs) -> float:
    ts = sorted(t for t in timestamps_s if t and t > 0)
    if len(ts) < 4:
        return kwargs.get('fallback_s', DEFAULT_FALLBACK)
    intervals = [b - a for a, b in zip(ts, ts[1:])]
    return cadence_from_intervals(intervals, **kwargs)




def humanize(seconds: float) -> str:
    if seconds < 60:
        return f'{seconds:.0f}s'
    if seconds < 3600:
        return f'{seconds / 60:.0f}m'
    if seconds < 86400:
        return f'{seconds / 3600:.1f}h'
    return f'{seconds / 86400:.1f}d'


if __name__ == '__main__':
    # Quick CLI demo: cadence.py <feed_url>  (uses timestamps if you have data)
    # For real usage, feed the timestamps you have observed into cadence_from_timestamps().
    import sys
    print("cadence.py is a library. See cadence_from_timestamps() and cadence_from_intervals().")
    if len(sys.argv) > 1:
        print("Example: provide your own list of timestamps to the functions.")
