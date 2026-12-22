"""Classify pre-close eligibility without changing frozen observations."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release',type=Path)
    dest=parser.parse_args().release
    coverage=pd.read_csv(dest/'coverage.csv')
    records=[]
    for d in coverage.loc[coverage.snapshot.eq('live'),'date']:
        folder=dest.parent.parent/'live'/d
        man=json.loads((folder/'manifest.json').read_text())
        assert man['provenance']=='live'
        if not (folder/'news.parquet').exists():
            assert not man['rows']['news']
            continue
        frame=pd.read_parquet(folder/'news.parquet')
        end=pd.Timestamp(man['news_window_utc'][1])
        first=pd.to_datetime(frame.get('collected_at_utc',pd.Series(pd.NaT,index=frame.index)),utc=True)
        pub=pd.to_datetime(frame.published_at,utc=True)
        status=np.select([first.isna()|pub.isna(),first<pub,first>=end],
                         ["missing_time","before_publication","at_or_after_close"],default="before_close")
        records.append(pd.DataFrame(dict(date=pd.Timestamp(d),id=frame.id,source=frame.source,
                    published_at=pub,collected_at_utc=first,close_utc=end,receipt_status=status,
                    provenance="ex_post",original_provenance="live")))
    audit=pd.concat(records,ignore_index=True)
    assert not audit.duplicated(['date','id']).any()
    path=dest/'receipt_audit.parquet'
    audit.to_parquet(path,index=False,compression='zstd')
    manifest=json.loads((dest/'manifest.json').read_text())
    manifest['files']['receipt_audit']=dict(rows=len(audit),sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    manifest['receipt_counts']=audit.receipt_status.value_counts().to_dict()
    (dest/'manifest.json').write_text(json.dumps(manifest,sort_keys=True,indent=2)+"\n")
    print(manifest["receipt_counts"])


if __name__=="__main__":
    main()
