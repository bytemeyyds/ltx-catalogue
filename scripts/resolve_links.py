#!/usr/bin/env python3
"""Resolve download links for rows the upstream list API no longer carries.

Since 2026-12-28 the catalogue's list payload no longer includes `link`: each
item exposes only a `linkId`, and the actual ed2k/magnet URL is handed out by
POST /api/resources/claim, which is **quota-limited** (60 items per day for a
tier-0 session).  The rows that were already in the dataset keep their links;
newly ingested rows start empty and are filled here, at most as many as the
remaining daily quota allows.

The resolver
  * reads the claim cache first (already claimed links cost nothing),
  * claims the remaining candidates in one helper call, honouring the server
    quota reported in the response,
  * writes only into an EMPTY `links` cell, never overwrites,
  * records the still-pending codes in a state file so the validator can tell
    a quota-limited gap apart from a mapping bug.

Usage
  python3 resolve_links.py --csv data/ltx_catalogue.csv \
      --site-json raw_items.json --cache cache/link_claim_cache.json \
      --state data/link_state.json --helper link_claim.mjs
"""
import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time

SPLIT = re.compile(r'\s*\|\s*(?=ed2k://|magnet:\?)')


def norm_code(c):
    """Drop a year prefix and zero padding: `261ARA-186` -> `ARA-186`."""
    c = (c or '').strip().upper()
    c = re.sub(r'^\d{2,3}(?=[A-Z])', '', c)
    m = re.match(r'^(.*?)-(\d+)$', c)
    if m:
        c = f'{m.group(1)}-{int(m.group(2))}'
    return c


def load_rows(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    return rows, list(rows[0].keys()) if rows else []


def write_rows(path, rows, header):
    out = sorted(rows, key=lambda r: r.get('code', ''))
    buf = io.StringIO(newline='')
    w = csv.writer(buf, lineterminator='\r\n')
    w.writerow(header)
    for r in out:
        w.writerow([r.get(c, '') for c in header])
    tmp = path + '.tmp'
    with open(tmp, 'wb') as f:
        f.write(b'\xef\xbb\xbf')
        f.write(buf.getvalue().encode('utf-8'))
    os.replace(tmp, path)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--csv', required=True)
    ap.add_argument('--out', default=None, help='defaults to --csv (in place)')
    ap.add_argument('--site-json', required=True,
                    help='the harvest dump, for each item\'s linkId')
    ap.add_argument('--cache', required=True,
                    help='claimed link cache (code -> {resourceId, link})')
    ap.add_argument('--state', default=None,
                    help='write the quota/pending state for the validator')
    ap.add_argument('--helper', required=True, help='path to link_claim.mjs')
    ap.add_argument('--node', default='node')
    ap.add_argument('--batch', type=int, default=20)
    ap.add_argument('--max-claims', type=int, default=0,
                    help='hard cap on claims this run (0 = the server quota only)')
    args = ap.parse_args()
    out_path = args.out or args.csv

    rows, header = load_rows(args.csv)
    site = json.load(open(args.site_json, encoding='utf-8'))
    items = site['items'] if isinstance(site, dict) else site
    by_code = {i.get('code'): i for i in items if i.get('code')}
    by_norm = {}
    for i in items:
        if i.get('code'):
            by_norm.setdefault(norm_code(i['code']), i['code'])

    cache = {}
    if os.path.exists(args.cache):
        try:
            cache = json.load(open(args.cache, encoding='utf-8'))
        except Exception:
            cache = {}
    cache_norm = {}
    for k in cache:
        cache_norm.setdefault(norm_code(k), k)

    blank = [r for r in rows if not (r.get('links') or '').strip()]
    print(f'rows             : {len(rows)}')
    print(f'blank links      : {len(blank)}')
    print(f'claim cache      : {len(cache)} entries')

    # ---- 1. free fills from the cache ------------------------------------
    free = 0
    for r in blank:
        ent = cache.get(r['code']) or cache.get(cache_norm.get(norm_code(r['code']), ''))
        if ent and ent.get('link'):
            r['links'] = ent['link']
            free += 1
    print(f'filled from cache: {free}')

    # ---- 2. candidates that still need a claim ---------------------------
    pending = []
    no_id = 0
    for r in rows:
        if (r.get('links') or '').strip():
            continue
        item = by_code.get(r['code']) or by_code.get(by_norm.get(norm_code(r['code']), ''))
        lid = (item or {}).get('linkId') or ''
        if not lid:
            no_id += 1
            continue
        pending.append({'code': r['code'], 'resourceId': lid,
                        '_sort': str((item or {}).get('added_at') or '')})
    pending.sort(key=lambda x: (x['_sort'], x['code']))
    print(f'candidates       : {len(pending)} (blank with no linkId: {no_id})')

    quota = None
    claimed = 0
    stopped = 'none'
    # A previous run in this same quota window may already have used the whole
    # allowance: re-issuing the claim would answer 429 and log a false error.
    prev_state = {}
    if args.state and os.path.exists(args.state):
        try:
            prev_state = json.load(open(args.state, encoding='utf-8'))
        except Exception:
            prev_state = {}
    pq = prev_state.get('quota') or {}
    window_open = float(pq.get('resetAt') or 0) / 1000 > time.time()
    if pq and pq.get('remaining') == 0 and window_open:
        quota = pq
        stopped = 'quota (already exhausted this window)'
        print(f'quota exhausted this window ({pq.get("day")}), '
              f'resets {pq.get("resetAt")} — skipping the claim call')
        pending = []
    if pending:
        todo = pending if not args.max_claims else pending[:args.max_claims]
        payload = [{'code': p['code'], 'resourceId': p['resourceId']} for p in todo]
        with tempfile.TemporaryDirectory() as td:
            ip = os.path.join(td, 'items.json')
            op = os.path.join(td, 'results.json')
            json.dump(payload, open(ip, 'w', encoding='utf-8'))
            proc = subprocess.run(
                [args.node, args.helper, '--items', ip, '--out', op,
                 '--batch', str(args.batch)],
                capture_output=True, text=True, timeout=600)
            if proc.stderr.strip():
                print(proc.stderr.strip()[-600:], file=sys.stderr)
            if os.path.exists(op):
                res = json.load(open(op, encoding='utf-8'))
                quota = res.get('quota')
                stopped = res.get('stopped', 'done')
                for x in res.get('results', []):
                    cache[x['code']] = {'resourceId': x.get('resourceId', ''),
                                        'link': x['link']}
                    claimed += 1
            else:
                print('helper produced no result file', file=sys.stderr)
                stopped = 'error'
        for r in rows:
            if (r.get('links') or '').strip():
                continue
            ent = cache.get(r['code'])
            if ent and ent.get('link'):
                r['links'] = ent['link']

    tmp = args.cache + '.tmp'
    os.makedirs(os.path.dirname(os.path.abspath(tmp)) or '.', exist_ok=True)
    json.dump(cache, open(tmp, 'w', encoding='utf-8'), ensure_ascii=False)
    os.replace(tmp, args.cache)

    rows = write_rows(out_path, rows, header)

    still_blank = [r['code'] for r in rows if not (r.get('links') or '').strip()]
    print(f'claimed now      : {claimed} (stopped={stopped})')
    if quota:
        print(f'quota            : used={quota.get("used")}/{quota.get("limit")} '
              f'remaining={quota.get("remaining")} day={quota.get("day")}')
    print(f'still blank      : {len(still_blank)}')
    print(f'wrote {out_path}')

    if args.state:
        st = {'blank_total': len(still_blank),
              'pending_codes': sorted(still_blank),
              'quota': quota, 'stopped': stopped,
              'claimed_now': claimed, 'filled_from_cache': free}
        json.dump(st, open(args.state, 'w', encoding='utf-8'),
                  ensure_ascii=False, indent=1)
        print(f'wrote {args.state}')


if __name__ == '__main__':
    main()
