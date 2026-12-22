"""Offline checks for session grouping, strict matching, provenance and rolling OLS."""
import sys
import tempfile
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src import storage
from src.collect import news, feeds
from src.process import sentiment, attribution
from scripts.build_history import rolling, sessions, FACTORS, event_candidates


def test_weekend():
    w = pd.DataFrame(dict(date=pd.to_datetime(['2026-09-04','2026-09-06','2026-09-08']),
                          id=['a','b','c'], tickers=[['X','X'],['X','Y'],['X']],
                          sentiment=[-1.,.1,.3],sentiment_w=[-.5,.2,.1],novelty=[1.,.5,1.]))
    d = pd.Timestamp('2026-09-08')
    b = sentiment.aggregate_by_ticker(pd.concat([w,w]), session=d)
    assert b.date.eq(d).all() and len(b)==2 and b.ticker.is_unique
    assert b.n_articles.sum()==4 and np.isclose(b.iloc[0].sent_w, -.2/3)
    assert list(w.date.dt.day)==[4,6,8]


def test_tags():
    roster = pd.DataFrame({'ticker':['AAPL','TGT','NDAQ','COST'],
                           'name':['Apple Inc.','Target Corporation','Nasdaq, Inc.','Costco'],
                           'cik':[320193,2,3,4]})
    rows = pd.DataFrame({'source':['SEC 8-K','SEC 8-K','BLS News','Yahoo Finance','Yahoo Finance'],
        'headline':['8-K - Pineapple Financial Inc. (0001938109) (Filer)',
                    '8-K - APPLE (0000320193) (Filer)','Employment Cost Index (COST)',
                    'Pineapple Financial misses the price target on Nasdaq',
                    'Apple (NASDAQ: AAPL) raised its target on $COST']})
    assert news.tag_tickers(rows, roster).tickers.tolist()==[[],['AAPL'],[],[],['AAPL','COST']]
    assert len(news.yahoo_feeds(['B','A','A','C'],2))==2


def test_ties_and_replacement():
    tickers = [f'T{i:02}' for i in range(25)]
    x = pd.DataFrame(dict(ticker=tickers,n_articles=1,sent_w=0.,date=pd.Timestamp('2026-10-01')))
    y = pd.DataFrame(dict(ticker=tickers,residual=np.arange(25)/1e4,ret=0.))
    assert not attribution.scorecard(x,y)['available']
    x['sent_w'] = np.arange(25)
    assert np.isclose(attribution.scorecard(x,y)['spread_bp'],20.)
    try:
        attribution.scorecard(pd.concat([x,x]),y)
        raise AssertionError('duplicate accepted')
    except ValueError:
        pass
    with tempfile.TemporaryDirectory() as temp:
        original = storage.DATA_DIR
        try:
            storage.DATA_DIR = Path(temp)
            storage.replace_session('signals',x.date.iloc[0],x)
            storage.replace_session('signals',x.date.iloc[0],x.head(4))
            assert len(storage.read('signals'))==4
            storage.replace_session('signals',x.date.iloc[0],pd.DataFrame())
            assert storage.read('signals').empty
        finally:
            storage.DATA_DIR = original


def test_timestamps_and_polling():
    days = pd.to_datetime(['2026-11-27','2026-11-30'])
    stamps = pd.to_datetime(['2026-11-27T17:59:59Z','2026-11-27T18:00:00Z','2026-11-30T21:00:00Z'])
    assert sessions(stamps,days)[:2].equals(days) and pd.isna(sessions(stamps,days)[2])
    first = pd.DataFrame(dict(id=["x"],published_at=[stamps[0]]))
    current = pd.DataFrame(dict(id=["x","y","z"],published_at=[stamps[1],stamps[1],stamps[2]]))
    assert news.new_articles(current,first,stamps[1],stamps[2]).id.tolist()==["y"]
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for hour in (18,19):
            dest = base/'2025-09-01'/str(hour)
            dest.mkdir(parents=True)
            pd.DataFrame([dict(id="a", published_at=pd.Timestamp("2025-09-01T17:00Z"),
                         collected_at_utc=pd.Timestamp(f"2025-09-01T{hour}:00Z"))]).to_parquet(dest/'news.parquet')
        a = feeds.observed_in_window(pd.Timestamp("2025-09-01T16:00Z"),pd.Timestamp("2025-09-01T21:00Z"),base)
        assert len(a)==1 and a.collected_at_utc.iloc[0].hour==18


def test_rolling():
    rng = np.random.default_rng(72)
    days = pd.bdate_range('2024-01-01',periods=330)
    x = rng.normal(0,.01,(len(days),6))
    f = pd.DataFrame(x,columns=FACTORS).assign(date=days,rf=.0001,source='french')
    px = pd.DataFrame(dict(date=days,ticker='A',ret=rng.normal(0,.02,len(days))))
    px.loc[302,'ret'] = np.nan
    a = rolling(px,f,days,days[-10:],['A']).iloc[-1]
    sample = px.iloc[-251:-1].dropna()
    design = np.c_[np.ones(len(sample)),x[sample.index]]
    coef = np.linalg.lstsq(design,sample.ret-.0001,rcond=None)[0]
    expected = px.iloc[-1].ret-.0001-np.r_[1,x[-1]]@coef
    assert np.isclose(a.residual,expected,atol=1e-12) and a.n_obs==249


def test_candidates():
    days = pd.bdate_range("2024-01-02",periods=8)
    res = pd.DataFrame(dict(date=days,ticker="A",residual=[.05,-.02,.01,.01,-.02,.01,.03,.03],
                            z=[3,1,1,1,1,1,1,-3]))
    ev = pd.DataFrame(dict(date=[days[1]],cik="00001",accessionNumber=["x"],item_202=True))
    mapping = pd.DataFrame(dict(ticker=["A"],cik=["00001"]))
    out = event_candidates(res,ev,mapping,days)
    assert len(out)==3 and out.item_202.sum()==1 and out.large_move.sum()==2
    assert np.isclose(out.iloc[0].reversal_5,.01) and pd.isna(out.iloc[-1].car_1)
    res = res[res.date != days[2]]
    assert pd.isna(event_candidates(res,ev,mapping,days).iloc[0].car_5)


def test_sources():
    from unittest.mock import patch
    from src.config import load_config
    from src.collect import news_alphavantage as av
    topics=load_config().get_path("news.alphavantage.topic_batches")
    assert len(set(topics)) == 15 and all("," not in t for t in topics)
    with patch.object(av.requests,"get") as get, patch.object(av.time,"sleep"):
        get.return_value.json.return_value={"feed":[dict(title="x",url="https://example.com/x",
                                                       time_published="20240601T120000")]}
        result=av.fetch_news("DUMMY",pd.Timestamp("2024-06-01T00:00Z"),topic_batches=topics,max_calls=15)
        assert len(result)==1 and set(result.av_queries.iloc[0])==set(topics)
    checks=[]
    with patch.object(news.requests,"get",side_effect=TimeoutError) as get:
        news.fetch_rss(news.yahoo_feeds(list("ABCDEFGH"),1),checks=checks)
        assert get.call_count==3 and len(checks)==8 and checks[-1]["status"]=="skipped_after_failures"


if __name__ == "__main__":
    test_weekend()
    test_tags()
    test_ties_and_replacement()
    test_timestamps_and_polling()
    test_rolling()
    test_candidates()
    test_sources()
    print('research checks passed')
