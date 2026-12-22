"""Diagnostic LM counts for the first linked exhibit, or the primary 8-K when absent."""
import argparse
import hashlib
import json
from pathlib import Path
import sys
import time

from lxml import html
import pandas as pd
import requests
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from src.process import sentiment


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--release",type=Path,required=True)
    ap.add_argument("--cache",type=Path,required=True)
    args=ap.parse_args()
    dest=args.release
    manifest=json.loads((dest/"manifest.json").read_text())
    if (sentiment.DICT_SOURCE != "lm_master" or
        hashlib.sha256((ROOT/"data/lm_dictionary.csv").read_bytes()).hexdigest()!=manifest["lm_sha256"]):
        raise ValueError("Use the same dictionary as the backfill")
    ev=pd.read_parquet(dest/"sec_filings.parquet")
    gaps=pd.read_parquet(dest/"legacy_gaps.parquet")
    exhibits=pd.read_parquet(dest/"gap_exhibits.parquet")
    first=exhibits.drop_duplicates("accessionNumber").set_index("accessionNumber").exhibit_url
    tmp=args.cache/"disclosures"
    tmp.mkdir(exist_ok=True,parents=True)
    client=requests.Session()
    client.headers.update({"User-Agent":yaml.safe_load((ROOT/"config.yaml").read_text())["news"]["edgar"]["user_agent"]})
    rows=[]
    for r in ev[ev.item_202 & ev.date.isin(gaps.date)].itertuples():
        url=first.get(r.accessionNumber,r.url)
        if not url.startswith("https://www.sec.gov/Archives/edgar/data/"):
            raise ValueError(url)
        path=tmp/(hashlib.sha256(url.encode()).hexdigest()+".json")
        if not path.exists():
            time.sleep(.4)
            try:
                resp=client.get(url,timeout=25)
                if resp.status_code in (403,429):
                    print("Stopping at access limit")
                    break
                resp.raise_for_status()
                doc=html.fromstring(resp.content)
                for x in doc.xpath('//head|//style|//script|//*[@style and contains(@style, "display:none")]'):
                    x.drop_tree()
                text=" ".join(" ".join(doc.itertext()).split())
                path.write_text(json.dumps(dict(fetched_at_utc=pd.Timestamp.now(tz='UTC').isoformat(),
                                                 text=text,sha256=hashlib.sha256(resp.content).hexdigest())))
            except requests.RequestException as exc:
                print(r.accessionNumber,str(exc)[:90],flush=True)
                continue
        data=json.loads(path.read_text())
        values=sentiment.score_text(data.pop("text"))
        if values["n_tokens"] < 100:
            print("insufficient text",r.accessionNumber,flush=True)
            continue
        rows.append(dict(date=r.date,cik=r.cik,accessionNumber=r.accessionNumber,document_url=url,
                         document_kind="first_exhibit" if url!=r.url else "primary_8k",
                         accepted_at_utc=r.accepted_at_utc,provenance="ex_post",**data,**values))
    if not rows:
        raise RuntimeError("No documents available")
    frame=pd.DataFrame(rows)
    frame.to_parquet(dest/"gap_disclosures.parquet",index=False)
    print(frame.groupby("document_kind").size(), frame.date.nunique())
    for name in ("gap_disclosures","gap_exhibits"):
        path=dest/(name+".parquet")
        manifest["files"][name]=dict(rows=len(pd.read_parquet(path)),
                                     sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    (dest/"manifest.json").write_text(json.dumps(manifest,sort_keys=True,indent=2)+"\n")


if __name__=="__main__":
    main()
