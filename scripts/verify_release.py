"""Read-only release checks, including missing outcomes and live/backfill isolation."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
import pandas as pd


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("release",type=Path)
    root=ap.parse_args().release
    meta=json.loads((root/"manifest.json").read_text())
    assert hashlib.sha256((root/"coverage.csv").read_bytes()).hexdigest()==meta["coverage_sha256"]
    coverage=pd.read_csv(root/"coverage.csv",parse_dates=["date"])
    assert len(coverage)==meta["sessions"] and coverage.date.is_unique
    assert set(meta["files"])=={path.stem for path in root.glob("*.parquet")}
    for k,v in meta["files"].items():
        p=root/(k+".parquet")
        assert hashlib.sha256(p.read_bytes()).hexdigest()==v["sha256"], k
        df=pd.read_parquet(p)
        assert len(df)==v["rows"] and df.provenance.eq("ex_post").all(), k
        if "ticker" in df:
            assert not df.duplicated(["date","ticker"]).any(), k
        if k=="signals_from_snapshots":
            f=df.merge(coverage,on="date",validate="m:1")
            assert len(f)==len(df) and f.original_provenance.eq(f.snapshot).all()
    filings=pd.read_parquet(root/"sec_filings.parquet")
    assert not filings.duplicated(["cik","accessionNumber"]).any()
    assert filings.item_202.sum()==meta["item_202_rows"]
    ev=pd.read_parquet(root/"event_candidates.parquet")
    assert (ev.large_move | ev.item_202).all() and ev.large_move.sum()==meta["large_moves"]
    res=pd.read_parquet(root/"residuals.parquet")
    daily=res.pivot(index="date",columns="ticker",values="residual").reindex(coverage.date)
    for days in (1,5,20):
        future=daily.rolling(days,min_periods=days).sum().shift(-days)
        a=future.to_numpy()[future.index.get_indexer(ev.date),future.columns.get_indexer(ev.ticker)]
        np.testing.assert_allclose(a,ev[f"car_{days}"],atol=1e-12,equal_nan=True)
        np.testing.assert_allclose(-np.sign(ev.residual)*a,ev[f"reversal_{days}"],atol=1e-12,equal_nan=True)
    print("Verified",len(meta["files"]),"files and",len(ev),"event windows")
    print(ev[ev.large_move].groupby(ev.filing_count.gt(0)).reversal_5.agg(["size","count","mean"]))


if __name__=="__main__":
    main()
