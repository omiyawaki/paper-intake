"""Reconstruct feed_state.json by fetching current feed contents and
marking all entries as seen. This prevents re-processing after state loss.

New items that appear after this recovery will be processed normally.
"""
import json, time
import feedparser

feeds = json.load(open('feeds.json'))['feeds']
state = {}
now = time.time()

for f in feeds:
    url = f['url']
    print(f"Fetching {url[:70]}...")
    d = feedparser.parse(url)
    entry_ids = []
    for e in d.entries:
        eid = e.get('id', e.get('link', ''))
        if eid:
            entry_ids.append(eid)

    state[url] = {
        'cadence_s': f.get('max_poll_interval_s', 21600),
        'consecutive_errors': 0,
        'etag': d.get('etag'),
        'last_modified': d.get('modified'),
        'last_polled_at': now,
        'last_succeeded_at': now,
        'next_poll_at': now + f.get('max_poll_interval_s', 21600),
        'publication_timestamps': [],
        'seen_entry_ids': entry_ids,
    }
    print(f"  {len(entry_ids)} entries marked as seen")

with open('feed_state.json', 'w') as f:
    json.dump(state, f, indent=2)

print(f"\nRecovered state for {len(state)} feeds. Next polls deferred by max interval.")
