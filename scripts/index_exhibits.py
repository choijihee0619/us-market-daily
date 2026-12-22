"""Find primary-source 99-series exhibit links in earnings filings. Cache locally."""
import argparse
import json
from pathlib import Path
import re
import time
from urllib.parse import urljoin, urlsplit

from lxml import html
import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]


def links(content, base):
    rows = {}
    for a in html.fromstring(content).xpath("//a[@href]"):
        href = a.get("href").strip()
        target = urljoin(base,href).partition("#")[0]
        if not target.startswith(base.rsplit("/",1)[0]+"/") or target==base:
            continue
        label = " ".join(a.text_content().split())
        tr = a.xpath("ancestor::tr[1]")
        context = " ".join(tr[0].text_content().split()) if tr else label
        name = urlsplit(target).path.rsplit("/",1)[-1]
        if not re.search(r"(?i)(?:\b99\b|ex(?:hibit)?[-_. ]?99|press releas|earnings releas)",context+" "+name):
            continue
        rows[target] = dict(exhibit_url=target,description=context[:250],
            mentions_release=bool(re.search(r"(?i)(?:press|news|earnings)\s*release",context+" "+name)))
    return list(rows.values())


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--release",type=Path,required=True)
    p.add_argument("--cache",type=Path,required=True)
    p.add_argument("--all",action="store_true",help="Include dates outside legacy gaps")
    p.add_argument("--limit",type=int,default=100)
    opt=p.parse_args()
    events=pd.read_parquet(opt.release/"sec_filings.parquet")
    selected=events[events.item_202]
    if not opt.all:
        gaps=pd.read_parquet(opt.release/"legacy_gaps.parquet")
        selected=selected[selected.date.isin(gaps.date)]
    folder=opt.cache/"exhibits"
    folder.mkdir(exist_ok=True,parents=True)
    client=requests.Session()
    client.headers.update({"User-Agent":yaml.safe_load((ROOT/"config.yaml").read_text())["news"]["edgar"]["user_agent"]})
    n=0
    out=[]
    for row in selected.itertuples():
        if not row.url.startswith("https://www.sec.gov/Archives/edgar/data/") or not re.fullmatch("[0-9-]+",row.accessionNumber):
            raise ValueError(row.accessionNumber)
        dest=folder/(row.accessionNumber+".json")
        if not dest.exists():
            if n>=opt.limit:
                continue
            time.sleep(.45)
            n+=1
            try:
                r=client.get(row.url,timeout=20)
                if r.status_code in (403,429):
                    print("Rate or access limit, stopping")
                    break
                r.raise_for_status()
                observed=pd.Timestamp.now(tz="UTC").isoformat()
                dest.write_text(json.dumps(dict(fetched_at_utc=observed,entries=links(r.content,row.url))))
            except requests.RequestException as exc:
                print(row.accessionNumber,str(exc)[:120],flush=True)
                continue
        payload=json.loads(dest.read_text())
        for item in payload["entries"]:
            out.append(dict(date=row.date,cik=row.cik,accessionNumber=row.accessionNumber,
                            accepted_at_utc=row.accepted_at_utc,fetched_at_utc=payload["fetched_at_utc"],
                            provenance="ex_post",**item))
    if out:
        frame=pd.DataFrame(out).drop_duplicates(["accessionNumber","exhibit_url"])
        frame.to_parquet(opt.release/("exhibits_all.parquet" if opt.all else "gap_exhibits.parquet"),index=False)
        print(len(selected),frame.accessionNumber.nunique(),len(frame),frame.mentions_release.sum())


if __name__=="__main__":
    main()
