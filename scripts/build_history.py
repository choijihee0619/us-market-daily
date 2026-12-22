"""Build a separate, dated ex-post research release. Does not write into live or latest."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.calendar_utils import market_close_hour, trading_days
from src.collect import factors as F, news as N
from src.collect.feeds import with_ciks
from src.process import residual as R, sentiment as S, attribution as A

DATA = ROOT/"data"
KEY = ["date", "ticker"]
FACTORS = ["mkt_rf", "smb", "hml", "rmw", "cma", "umd"]


def load(p):
    return json.loads(p.read_bytes())


def cutoffs(days):
    return pd.DatetimeIndex([d.tz_localize("America/New_York") +
                             pd.Timedelta(hours=market_close_hour(d)) for d in days]).tz_convert("UTC")


def sessions(stamps, days):
    # [previous close, close); out-of-calendar timestamps are never clipped.
    ix = cutoffs(days).searchsorted(stamps, side="right")
    return days.append(pd.DatetimeIndex([pd.NaT])).take(ix)


def filings(cache, days, start, end):
    frames = []
    for path in sorted((cache/"sec").glob("CIK*.json")):
        d = load(path)
        raw = d["payload"]
        entries = raw["filings"]["recent"] if "filings" in raw else raw
        df = pd.DataFrame({k:entries[k] for k in
            ("form","items","filingDate","acceptanceDateTime","accessionNumber","primaryDocument","reportDate")})
        df = df[df.form.isin(["8-K","10-K","10-Q","8-K/A","10-K/A","10-Q/A"])].copy()
        if df.empty:
            continue
        df["cik"] = path.name[3:13]
        df["fetched_at_utc"] = d["fetched_at_utc"]
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    out["accepted_at_utc"] = pd.to_datetime(out.pop("acceptanceDateTime"), utc=True, format="mixed")
    out["date"] = sessions(out.accepted_at_utc, days)
    out = out[out.date.between(start,end)].drop_duplicates(["cik","accessionNumber"]).copy()
    out["item_202"] = out.form.eq("8-K") & out["items"].str.contains(r"(?:^|,)\s*2\.02\s*(?:,|$)")
    out["url"] = ("https://www.sec.gov/Archives/edgar/data/" + out.cik.str.lstrip("0") + "/" +
                  out.accessionNumber.str.replace("-","",regex=False) + "/" + out.primaryDocument)
    return out.sort_values(["date","cik","accepted_at_utc"])


def bars(cache, days):
    frames = []
    for path in sorted((cache/"prices").glob("*.json")):
        if path.stem == "cohort":
            continue
        wrapper = load(path)
        item = wrapper["payload"]["chart"]["result"][0]
        if not item.get("timestamp"):
            continue
        idx = pd.to_datetime(item["timestamp"],unit="s",utc=True).tz_convert(
            "America/New_York").tz_localize(None).normalize()
        q = item["indicators"]["quote"][0]
        adj = item["indicators"]["adjclose"][0]["adjclose"]
        x = pd.DataFrame(dict(date=idx,ticker=path.stem,open=q["open"],close=q["close"],
                              volume=q["volume"],adj_close=adj,source="yahoo_refetch"))
        frames.append(x.dropna(subset=["adj_close"]))
    px = pd.concat(frames, ignore_index=True)
    old = pd.read_parquet(DATA/"prices.parquet")
    # Some delisted symbols return a single, unusable bar with HTTP 200.
    # Keep the longer series as a unit instead of splicing price vintages.
    px = px[px.groupby("ticker").date.transform("count") >= 2]
    old = old[old.ticker.isin(set(load(cache/'prices/cohort.json'))-set(px.ticker))].copy()
    old["source"] = "repo_fallback"
    px = pd.concat([px,old.drop(columns="ret")],ignore_index=True)
    px = px[px.date.isin(days)].sort_values(["ticker","date"]).drop_duplicates(KEY)
    px["session_number"] = days.get_indexer(px.date)
    groups = px.groupby("ticker")
    px["ret"] = groups.adj_close.pct_change(fill_method=None).where(groups.session_number.diff().eq(1))
    px["extreme"] = px.ret.abs().gt(.5)
    return px.drop(columns="session_number")


def rolling(px, fac, days, targets, tickers):
    """Batched OLS on the previous 250 exchange sessions with an intercept.

    Form X'X, X'Y and y'y by rolling updates. No future prices or current-session
    returns enter the parameter fit. Drop extreme returns from the fit, flag them separately.
    """
    fac = fac.set_index("date").reindex(days)
    X = np.c_[np.ones(len(days)),fac[FACTORS].to_numpy(float)]
    ret = px.pivot(index="date", columns="ticker", values="ret").reindex(index=days,columns=tickers)
    y = ret.where(ret.abs()<=.5).sub(fac.rf,axis=0).to_numpy(float)
    z = np.c_[X, np.zeros(len(days))]
    z[~np.isfinite(z).all(axis=1)] = 0
    stats = np.zeros((len(tickers),8,8))
    output = []

    def add(i, weight):
        rows = np.broadcast_to(z[i],(len(tickers),8)).copy()
        rows[:,-1] = np.where(np.isfinite(y[i]) & (z[i,0]==1),y[i],0)
        rows[~np.isfinite(y[i])] = 0
        stats[:] += weight*rows[:,:,None]*rows[:,None,:]

    for i,d in enumerate(days):
        if i:
            add(i-1,1)
        if i>250:
            add(i-251,-1)
        if d not in targets or z[i,0]==0:
            continue
        valid = (stats[:,0,0]>=120) & np.isfinite(y[i])
        if not valid.any():
            continue
        xx = stats[valid,:7,:7]
        xy = stats[valid,:7,7]
        beta = (np.linalg.pinv(xx, hermitian=True) @ xy[:,:,None])[:,:,0]
        resid = y[i,valid] - beta@X[i]
        n = stats[valid,0,0].astype(int)
        sse = stats[valid,7,7] - np.sum(beta*xy,axis=1)
        sigma = np.sqrt(np.maximum(sse,0)/(n-7))
        out = pd.DataFrame(dict(date=d,ticker=np.asarray(tickers)[valid],n_obs=n,
                              residual=resid,z=resid/np.where(sigma>1e-10,sigma,np.nan),
                              factor_source=fac.at[d,"source"]))
        output.append(out)
    return pd.concat(output,ignore_index=True)


def event_candidates(res, events, mapping, targets):
    """A filing is evidence of a disclosure, never a label for all news or its cause."""
    if mapping.ticker.duplicated().any() or mapping.cik.isna().any():
        raise ValueError("Issuer mapping is incomplete or ambiguous")
    group = events.groupby(["date","cik"]).agg(
        filing_count=("accessionNumber","size"),item_202=("item_202","any")).reset_index()
    base = res.merge(mapping[["ticker","cik"]],on="ticker",how="left",validate="m:1")
    if base.cik.isna().any():
        raise ValueError("Missing CIK")
    base = base.merge(group,how="left",on=["date","cik"],validate="m:1")
    base["large_move"] = base.z.abs().gt(2)
    base["item_202"] = base.item_202.eq(True)
    base["filing_count"] = base.filing_count.fillna(0).astype(int)
    out = base[base.large_move | base.item_202].copy()
    # Outcome columns require all consecutive future trading sessions.
    pivot = res.pivot(index="date",columns="ticker",values="residual").reindex(targets)
    x = pivot.index.get_indexer(out.date)
    y = pivot.columns.get_indexer(out.ticker)
    cumulative = np.zeros(len(out))
    for lag in range(1,21):
        cumulative += pivot.shift(-lag).to_numpy()[x,y]
        if lag in (1,5,20):
            out[f"car_{lag}"] = cumulative.copy()
            out[f"reversal_{lag}"] = -np.sign(out.residual)*cumulative
    return out.sort_values(KEY)


def search_candidates(cache, start, end, universe):
    rows = []
    for p in sorted((cache/"search").glob("*.json")):
        result = load(p)
        for a in result["articles"]:
            # The RSS time often encodes midnight in the indexer's zone.
            # A date is useful for discovery but cannot define an event time.
            day = pd.Timestamp(a["published_at"]).tz_convert("America/New_York").date()
            if start.date() <= day <= end.date():
                rows.append(dict(index_date=day,headline=a["headline"],url=a["url"],
                                 source=a["publisher"],fetched_at_utc=result["fetched_at_utc"],
                                 query=result["query"]))
    if not rows:
        return pd.DataFrame()
    raw = pd.DataFrame(rows).drop_duplicates("url").drop_duplicates(["source","headline","index_date"])
    raw = N.tag_tickers(raw, universe)
    raw.to_parquet(cache/"discovery_local.parquet",index=False)
    raw["title_hash"] = raw.headline.map(lambda v:hashlib.sha256(v.encode()).hexdigest())
    raw["time_precision"] = "unverified_date_only"
    return raw.drop(columns=["headline"])


def rebuild_signals(news, days, universe):
    start, end = min(days), max(days)
    news = news.copy()
    news["session"] = sessions(news.published_at, days)
    news = news[news.session.between(start,end)].copy()
    rss = ~news.source.str.startswith("AV/")
    tags = N.tag_tickers(news[rss],universe)
    news.loc[rss,"tickers"] = tags.tickers
    # Recompute dictionary scores consistently. Retain original novelty only as
    # an explicitly marked diagnostic; backfilled searches must not change it.
    text = news.headline.fillna("")+". "+news.summary.fillna("")
    news["sentiment"] = text.map(lambda t:S.score_text(t)["tone"])
    weight = news.novelty.where(news.novelty>=1-.85, news.novelty*.3)
    news["sentiment_w"] = news.sentiment*weight
    frames = []
    for day, win in news.groupby("session"):
        win = N.unique_articles(win)
        if win.empty:
            continue
        frame = S.aggregate_by_ticker(win,session=day)
        if not frame.empty:
            frames.append(frame)
    return pd.concat(frames,ignore_index=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--cache',type=Path,required=True)
    ap.add_argument('--start',default='2021-12-21')
    ap.add_argument('--end',default='2026-12-21')
    opt = ap.parse_args()
    cache = opt.cache
    start,end = pd.Timestamp(opt.start),pd.Timestamp(opt.end)
    dest = DATA/"backfill"/str(end.date())
    dest.mkdir(parents=True,exist_ok=True)
    if S.DICT_SOURCE != "lm_master":
        raise SystemExit("Install and verify the official LM dictionary before rebuilding")
    sha = hashlib.sha256((DATA/"lm_dictionary.csv").read_bytes()).hexdigest()
    if sha != load(DATA/"lm_dictionary.meta.json")["sha256"]:
        raise SystemExit("LM dictionary does not match repository manifest")
    days = trading_days((start-pd.Timedelta(days=410)).date(),end.date())
    targets = days[days>=start]
    symbols = load(cache/"prices/cohort.json")
    assert symbols == load(cache/"sec/cohort.json")
    uni = pd.read_parquet(DATA/"universe.parquet")
    names = with_ciks(uni[uni.date<=end].drop_duplicates("ticker",keep="last"))
    audit = dict(provenance="ex_post", start=opt.start, end=opt.end,
                 built_at_utc=pd.Timestamp.now(tz="UTC").isoformat(),
                 sessions=len(targets), historical_membership=False, cohort_tickers=len(symbols),
                 press_complete=False, lm_sha256=sha, novelty="stored_legacy", files={})

    def save(name, df, key):
        if df.empty or df.duplicated(key).any() or df[key].isna().any().any():
            raise ValueError(f"Invalid keys or no rows: {name}")
        df = df.copy()
        df["provenance"] = "ex_post"
        target = dest/(name+".parquet")
        df.to_parquet(target,index=False,compression="zstd")
        audit["files"][name] = dict(rows=len(df),sha256=hashlib.sha256(target.read_bytes()).hexdigest())
        print(name,len(df),flush=True)

    events = filings(cache,days,start,end)
    audit["item_202_rows"] = int(events.item_202.sum())
    audit["unique_ciks"] = events.cik.nunique()
    save("sec_filings",events,["cik","accessionNumber"])
    px = bars(cache,days)
    px.to_parquet(cache/"daily_bars.parquet",index=False)
    # Keep vendor price levels and raw FRED files local. Expose availability,
    # derived returns and source labels separately from the production tables.
    sample = px[px.ticker.isin(symbols) & px.date.isin(targets)].copy()
    sample["open_to_close"] = (sample.close/sample.open.where(sample.open>0))-1
    sample["overnight"] = (1+sample.ret)/(1+sample.open_to_close)-1
    save("returns",sample[KEY+["ret","open_to_close","overnight","extreme","source"]],KEY)
    macro = []
    for path in sorted(cache.glob("*.csv")):
        part = pd.read_csv(path,parse_dates=["observation_date"]).rename(
            columns={"observation_date":"date",path.stem:"value"})
        part["series"] = path.stem
        macro.append(part[part.date.between(start,end)].dropna())
    if macro:
        macro = pd.concat(macro,ignore_index=True)
        macro.to_parquet(cache/"macro.parquet",index=False)
        audit["macro"] = {key:dict(rows=len(m),start=str(m.date.min().date()),end=str(m.date.max().date()))
                          for key,m in macro.groupby("series")}
        save("macro_changes",macro.assign(change=macro.groupby("series").value.diff())[
            ["date","series","change"]],["date","series"])
    fac = F.merge_factors(pd.read_parquet(cache/"french.parquet"), F.proxy_factors(px))
    fac = fac[fac.date.isin(days)]
    fac.to_parquet(cache/"factors.parquet",index=False)
    res = rolling(px,fac,days,targets,symbols)
    save("residuals",res,KEY)
    mapping = pd.read_csv(DATA/"sec_ciks.csv",dtype={"cik":str})
    if not set(mapping.cik).issubset(set(events.cik)):
        raise ValueError("SEC history missing for one or more cohort issuers")
    selected = event_candidates(res,events,mapping,targets)
    save("event_candidates",selected,KEY)
    audit["large_moves"] = int(selected.large_move.sum())
    audit["large_moves_with_filing"] = int((selected.large_move & selected.filing_count.gt(0)).sum())
    audit["item_202_ticker_sessions_with_residual"] = int(selected.item_202.sum())
    audit["tickers_with_residual"] = res.ticker.nunique()
    audit["price_only_fallback"] = sorted(px.loc[px.source=='repo_fallback','ticker'].unique())
    audit["price_rows"] = len(px[px.date.isin(targets) & px.ticker.isin(symbols)])
    audit["missing_factor_sessions"] = len(targets.difference(fac.dropna().date))
    # Distinct diagnostic calculated under the actual historical code and versions in the base repo.
    prior = pd.read_parquet(DATA/"residuals.parquet")
    old_px = pd.read_parquet(DATA/"prices.parquet")
    old_fac = pd.read_parquet(DATA/"factors.parquet")
    study = targets[targets>=prior.date.min()]
    missing = study[study<=prior.date.max()].difference(prior.date)
    if len(missing):
        exact = pd.concat([R.estimate_residuals(old_px,old_fac,d) for d in missing],ignore_index=True)
        save("legacy_gaps",exact,KEY)
    news = pd.read_parquet(DATA/"news.parquet")
    archive = set(news.id)
    polls = [pd.read_parquet(p) for p in sorted((DATA/"observations").glob("*/*/news.parquet"))]
    if polls:
        # First observed after the cutoff is retrospective even on the same calendar day.
        obs = pd.concat(polls,ignore_index=True).sort_values("collected_at_utc").drop_duplicates("id")
        obs = obs[(~obs.id.isin(archive)) & (obs.published_at < cutoffs(days)[-1])]
        obs = obs[obs.published_at >= cutoffs(days)[days.get_loc(study[0])-1]]
        if not obs.empty:
            obs = obs.sort_values(["published_at","id"])
            obs = S.score_dataframe(obs, news[news.published_at<obs.published_at.min()])
            news = pd.concat([news,obs],ignore_index=True)
            audit["additional_poll_rows_before_dedup"] = len(obs)
    news = news[news.published_at>=cutoffs(days)[days.get_loc(study[0])-1]]
    sig = rebuild_signals(news,study,names)
    save("signals",sig,KEY)
    shots = []
    for d in study:
        live = DATA/"live"/str(d.date())/"news.parquet"
        if live.exists():
            snap = N.unique_articles(pd.read_parquet(live))
            if not snap.empty:
                x = S.aggregate_by_ticker(snap,session=d)
                x["original_provenance"] = load(live.with_name("manifest.json"))["provenance"]
                shots.append(x)
    save("signals_from_snapshots",pd.concat(shots,ignore_index=True),KEY)
    candidates = search_candidates(cache,max(start,study[0]),end,names)
    if not candidates.empty:
        save("discovery",candidates,["url"])
    session_rows = []
    for prev,d in zip(study,study[1:]):
        group = sig[sig.date==prev]
        dr = res[res.date==d].copy()
        dr["ret"] = np.nan
        score = A.scorecard(group,dr)
        session_rows.append(dict(date=d,signal_date=prev,**score))
    save("diagnostic_scorecard",pd.DataFrame(session_rows),["date"])
    idx = pd.DataFrame(index=targets)
    idx.index.name="date"
    idx["residuals"] = res.groupby("date").size()
    idx["price_returns"] = sample.groupby("date").ret.count()
    idx["sec"] = events.groupby("date").size().reindex(targets,fill_value=0)
    idx["item_202"] = events.groupby("date").item_202.sum().reindex(targets,fill_value=0)
    idx["archived_av"] = news[news.source.str.startswith("AV/")].groupby(
        sessions(news.loc[news.source.str.startswith("AV/"),"published_at"],study)).size()
    idx["signals"] = sig.groupby("date").size()
    idx["snapshot"] = [load(p)["provenance"] if (p:=DATA/"live"/str(d.date())/"manifest.json").exists()
                       else "absent" for d in targets]
    idx["news_coverage"] = np.where(idx.archived_av.notna(),"partial_with_av",
        np.where(idx.signals.notna(),"partial_no_av","unknown"))
    idx.to_csv(dest/"coverage.csv")
    audit["coverage_sha256"] = hashlib.sha256((dest/"coverage.csv").read_bytes()).hexdigest()
    (dest/"manifest.json").write_text(json.dumps(audit,indent=2,sort_keys=True)+"\n")


if __name__ == '__main__':
    main()
