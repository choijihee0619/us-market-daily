"""Cache public SEC submission histories and Yahoo daily bars for a fixed research cohort.

Raw upstream responses stay local. No keys, account sign-in or trading endpoints.
Run separately for sec and prices. A second run retries missing files.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote

import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SEC = 'https://data.sec.gov/submissions/'


# No longer in the current SEC symbol file. CIKs verified against original filings.
FORMER = {"PSKY":2041610, "WBD":1437107, "KVUE":1944048, "AES":874761, "TECH":842023}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('kind', choices=['sec', 'prices', 'macro'])
    parser.add_argument('--cache', type=Path, required=True)
    parser.add_argument('--start', default='2021-12-21')
    parser.add_argument('--end', default='2026-12-21')
    args = parser.parse_args()
    start, end = pd.Timestamp(args.start), pd.Timestamp(args.end)
    if args.kind == 'macro':
        args.cache.mkdir(exist_ok=True, parents=True)
        for ticker in yaml.safe_load((ROOT/'config.yaml').read_text())['signals']['fred_series']:
            resp = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv",
                                params={"id": ticker}, timeout=40)
            resp.raise_for_status()
            if ticker.encode() not in resp.content[:80]:
                raise ValueError(ticker)
            (args.cache/(ticker+".csv")).write_bytes(resp.content)
            time.sleep(.5)
        return
    folder = args.cache / args.kind
    folder.mkdir(parents=True, exist_ok=True)
    cfg = yaml.safe_load((ROOT/'config.yaml').read_text())
    client = requests.Session()
    if args.kind == 'sec':
        client.headers.update({'User-Agent': cfg['news']['edgar']['user_agent']})
    else:
        client.headers.update({'User-Agent': 'Mozilla/5.0 (research)'})

    def get(name, url):
        assert Path(name).name == name
        path = folder / name
        if path.exists():
            saved = json.loads(path.read_bytes())
            if saved["url"] != url:
                raise ValueError(f"Use a fresh cache for a different date range: {name}")
            return saved["payload"]
        for tries in range(3):
            time.sleep(.30 if args.kind == 'sec' else .48)
            r = client.get(url, timeout=30)
            if r.status_code not in (429, 503):
                break
            time.sleep(30 * (tries + 1))
        if r.status_code in (403, 429):
            raise SystemExit(f'{r.status_code} from provider, stopped requesting')
        r.raise_for_status()
        result = r.json()
        envelope = dict(payload=result, url=url, fetched_at_utc=pd.Timestamp.now(tz='UTC').isoformat())
        temp = path.with_suffix('.part')
        temp.write_text(json.dumps(envelope, separators=(',',':')))
        temp.replace(path)
        return result

    cohort = pd.read_parquet(ROOT/'data/universe.parquet')
    symbols = sorted(cohort.loc[cohort.date <= end, 'ticker'].unique())
    (folder/'cohort.json').write_text(json.dumps(symbols))
    if args.kind == 'sec':
        mapping = get('tickers.json', 'https://www.sec.gov/files/company_tickers.json')
        ciks = {v['ticker']: v['cik_str'] for v in mapping.values()}
        for name, cik in FORMER.items():
            ciks.setdefault(name, cik)
        print('Unmapped', sorted(set(symbols)-set(ciks)), flush=True)
    else:
        from src.collect.factors import fetch_french_daily
        if not (args.cache/'french.parquet').exists():
            factors = fetch_french_daily()
            if factors.empty:
                raise SystemExit("French factors unavailable")
            factors.to_parquet(args.cache/'french.parquet', index=False)
        symbols += ['SPY','IWM','QUAL','MTUM','VLUE','USMV']
    for i, ticker in enumerate(symbols):
        if not re.fullmatch(r'[A-Z0-9.-]+', ticker):
            raise ValueError(ticker)
        try:
            if args.kind == 'prices':
                first = int((start-pd.Timedelta(days=410)).tz_localize('UTC').timestamp())
                last = int((end+pd.Timedelta(days=1)).tz_localize('UTC').timestamp())
                url = (f'https://query1.finance.yahoo.com/v8/finance/chart/{quote(ticker)}'
                       f'?period1={first}&period2={last}&interval=1d&includeAdjustedClose=true')
                get(ticker+'.json', url)
            elif ticker in ciks:
                filename = f'CIK{ciks[ticker]:010d}.json'
                filings = get(filename, SEC+filename)['filings']
                for item in filings['files']:
                    if item['filingTo'] >= args.start and item['filingFrom'] <= args.end:
                        if not re.fullmatch(r'CIK\d+-submissions-\d+.json',item['name']):
                            raise ValueError(item['name'])
                        get(item['name'], SEC+item['name'])
        except (requests.RequestException, ValueError, KeyError) as exc:
            print('FAILED', ticker, str(exc)[:160], flush=True)
        if i % 25 == 0:
            print(i, len(symbols), ticker, flush=True)


if __name__ == '__main__':
    main()
