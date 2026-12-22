"""Gap discovery only. A search index can return stale records and approximate dates."""
import argparse
from pathlib import Path
import json
import time

import feedparser
import pandas as pd
import requests

QUERIES = {
    "companies": '("shares" OR "stock") (site:finance.yahoo.com OR site:cnbc.com OR site:marketwatch.com)',
    "corporate": '("announces" OR "reports" OR "launches") (site:prnewswire.com OR site:globenewswire.com)',
    "market": '("stock" OR "shares") (site:nasdaq.com OR site:investing.com OR site:reuters.com)',
}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cache', type=Path, required=True)
    ap.add_argument('--start', default='2026-09-28')
    ap.add_argument('--end', default='2026-12-21')
    ap.add_argument('--weekly', action='store_true', help='Lower request volume, more selection bias')
    opt = ap.parse_args()
    dest = opt.cache/'search'
    dest.mkdir(exist_ok=True, parents=True)
    client = requests.Session()
    stride = 7 if opt.weekly else 1
    terms_by_label = {'weekly': '("shares" OR "stock") (site:reuters.com OR site:cnbc.com OR site:finance.yahoo.com OR site:nasdaq.com)'} if opt.weekly else QUERIES
    for day in pd.date_range(opt.start, opt.end, freq=f'{stride}D'):
        for label, terms in terms_by_label.items():
            path = dest/f"{day.date()}-{label}.json"
            if path.exists():
                continue
            # Adjacent queries overlap. Filter the returned dates and deduplicate later.
            q = f"{terms} after:{day.date()} before:{(day+pd.Timedelta(days=stride)).date()}"
            time.sleep(12)
            try:
                r = client.get("https://news.google.com/rss/search", timeout=20, params={
                    "q":q,"hl":"en-US","gl":"US","ceid":"US:en"})
                if r.status_code in (429,403):
                    raise SystemExit(f"{r.status_code} from provider; stop and retain prior results")
                r.raise_for_status()
                f = feedparser.parse(r.content)
                if not f.version:
                    raise ValueError("Non-feed response")
                articles = [dict(headline=e.title, url=e.link, published_at=e.published,
                                 publisher=e.get('source',{}).get('title','')) for e in f.entries
                            if e.get('published_parsed') and e.get('title') and e.get('link')]
                path.write_text(json.dumps(dict(query=q, articles=articles,
                    fetched_at_utc=pd.Timestamp.now(tz="UTC").isoformat())))
                if day.day % 10 == 0:
                    print(path.name,len(articles),flush=True)
            except (ValueError,requests.RequestException) as exc:
                print('FAILED',path.name,str(exc)[:100],flush=True)


if __name__ == '__main__':
    main()
