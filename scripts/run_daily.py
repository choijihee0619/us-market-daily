#!/usr/bin/env python3
"""일간 파이프라인 오케스트레이터.

사용:
    python scripts/run_daily.py                    # 마감 완료된 최근 거래일
    python scripts/run_daily.py --session 2026-07-24
    python scripts/run_daily.py --backfill 30      # 과거 30일 가격/팩터만 적재
    python scripts/run_daily.py --dry-run          # 수집 없이 저장된 데이터로 리포트만
    python scripts/run_daily.py --session X --force  # 이미 freeze된 세션을 다시 처리

freeze된 세션은 기본적으로 다시 처리하지 않는다. 이유는 src/freeze.py 참조 --
같은 세션 재실행이 그 세션의 news·signals·scorecard를 사후 데이터로 덮어 왔다.
"""
from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import storage  # noqa: E402
from src.storage import as_list  # noqa: E402
from src.calendar_utils import (  # noqa: E402
    is_dst_in_us, kst_publish_stamp, last_completed_session, news_window, previous_session,
)
from src.collect import calendar_events as CAL  # noqa: E402
from src.collect import feeds
from src.collect import factors as F  # noqa: E402
from src.collect import macro as M  # noqa: E402
from src.collect import news as N  # noqa: E402
from src.collect import news_alphavantage as AV  # noqa: E402
from src.collect import prices as P  # noqa: E402
from src.config import OUT_DIR, env, load_config  # noqa: E402
from src import freeze as FRZ  # noqa: E402
from src.llm.base import get_provider  # noqa: E402
from src.process import attribution as A  # noqa: E402
from src.process import residual as R  # noqa: E402
from src.process import sentiment as S  # noqa: E402
from src.report import builder as B  # noqa: E402
from src.report import charts as C  # noqa: E402
from src.publish import github_archive as GH  # noqa: E402
from src.publish import naver_package as NAVER  # noqa: E402
from src.publish import tistory_package as TIST  # noqa: E402
from src.publish import url_registry as REG  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
log = logging.getLogger("run_daily")


def git_rev() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL
        ).decode().strip()
    except Exception:
        return None


def resolve_universe(cfg, session: pd.Timestamp | None = None) -> pd.DataFrame:
    """그 세션의 구성종목. **세션별 스냅샷을 남긴다.**

    이전에는 `data/universe_sp500.csv` 가 있으면 그대로 돌려주고 다시 받지
    않았다. 그래서 구성종목이 2026-07-30자에 얼어 있었고, `prices.py` 의
    `snapshot_date` 기록은 아무도 부르지 않는 죽은 경로였다(40거래일간 스냅샷 0건).
    8장 1번이 "시간이 지나면 스냅샷이 쌓인다"고 적어 둔 것도 사실이 아니었다.

    지금은 세션마다 `universe` 표에 스냅샷을 남긴다. 순서는 이렇다.
      1. 이 세션 스냅샷이 이미 있으면 그걸 쓴다 (재실행에서 다시 긁지 않는다.
         그리고 그게 point-in-time 관점에서도 옳다)
      2. 없으면 위키피디아에서 받아 스냅샷으로 저장하고 csv도 갱신한다
      3. 실패하면 **가장 최근 스냅샷 → csv** 순으로 폴백한다. 수집 실패가
         파이프라인을 죽이면 안 된다(6장 규약)

    위키피디아 목록은 '현재' 구성종목이라 과거를 소급 복원하지는 못한다.
    오늘부터 앞으로 쌓이는 스냅샷이 point-in-time 백테스트의 재료다.
    """
    path = Path(cfg.get_path("universe.constituents_file", "data/universe_sp500.csv"))
    if not path.is_absolute():
        path = Path(__file__).resolve().parents[1] / path

    snaps = storage.read("universe")
    if session is not None and not snaps.empty:
        d = pd.to_datetime(snaps["date"]).dt.normalize()
        today = snaps[d == pd.Timestamp(session).normalize()]
        if not today.empty:
            log.info("구성종목: %s 스냅샷 재사용 (%d종목)", pd.Timestamp(session).date(), len(today))
            return today.drop(columns=["date"], errors="ignore")

    u = P.sp500_constituents()
    if not u.empty:
        if session is not None:
            snap = u.copy()
            snap["date"] = pd.Timestamp(session).normalize()
            n = storage.upsert("universe", snap, ["date", "ticker"])
            log.info("구성종목 스냅샷 저장: %s %d종목 (누적 %d행)",
                     pd.Timestamp(session).date(), len(u), n)
        path.parent.mkdir(parents=True, exist_ok=True)
        u.to_csv(path, index=False)
        return u

    # 수집 실패. 가장 최근 스냅샷 -> csv 순으로 내려간다
    if not snaps.empty:
        recent = P.universe_asof(snaps, session or pd.Timestamp.utcnow().normalize())
        if not recent.empty:
            asof = pd.to_datetime(recent["date"]).dt.normalize().max().date()
            log.warning("구성종목 수집 실패 -> %s 스냅샷으로 폴백 (%d종목)", asof, len(recent))
            return recent.drop(columns=["date"], errors="ignore")
    if path.exists():
        log.warning("구성종목 수집 실패 -> csv 폴백 (%s)", path.name)
        return pd.read_csv(path)
    log.error("구성종목을 확보하지 못했다. 종목 태깅과 회사명·섹터가 비게 된다.")
    return pd.DataFrame()


def collect(cfg, session: pd.Timestamp, lookback_days: int, skip_news: bool = False) -> list:
    """수집. skip_news=True 면 뉴스 단계를 건너뛴다.

    가격 재적재(월요일 수익률 버그 복구 등) 때 뉴스까지 부르면 AV 무료 한도
    25요청/일을 헛되이 쓴다. 그 경우 --backfill --prices-only 로 부른다.
    """
    universe = resolve_universe(cfg, session)
    names = list(universe["ticker"]) if not universe.empty else []
    limit = cfg.get_path("universe.max_names")
    if limit:
        names = names[:int(limit)]

    etfs = (list(cfg.get_path("universe.benchmarks", []))
            + list(cfg.get_path("universe.sectors", {}).keys())
            + list(cfg.get_path("universe.style_proxies", {}).keys())
            + list(cfg.get_path("signals.yahoo_signals", {}).keys()))

    start = (session - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    end = session.strftime("%Y-%m-%d")

    log.info("가격 수집: %d 종목, %s ~ %s", len(set(names + etfs)), start, end)
    # Include a price before the write window so the first return is not erased.
    warmup = (pd.Timestamp(start) - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
    px = P.fetch_prices(names + etfs, warmup, end)
    if not px.empty:
        px = px[px.date >= pd.Timestamp(start)]
    if not px.empty:
        storage.upsert("prices", px, ["date", "ticker"])
        log.info("prices 저장 %d행", len(px))

    fred_key = env("FRED_API_KEY")
    mac = M.fetch_fred(list(cfg.get_path("signals.fred_series", {}).keys()), fred_key, start, end)
    if not mac.empty:
        storage.upsert("macro", mac, ["date", "series"])
        log.info("macro 저장 %d행", len(mac))

    french = F.fetch_french_daily()
    proxy = F.proxy_factors(storage.read("prices"))
    fac = F.merge_factors(french, proxy)
    if not fac.empty:
        fac = fac[pd.to_datetime(fac["date"]) >= pd.Timestamp(start)]
        storage.upsert("factors", fac, ["date"])
        log.info("factors 저장 %d행 (french=%d)", len(fac), len(french))

    if skip_news:
        log.info("뉴스 수집 건너뜀 (--prices-only)")
        return []

    checks = []
    providers = list(cfg.get_path("news.providers", ["rss"]))
    win_start, win_end = news_window(session)

    # Alpha Vantage: ticker_sentiment에 relevance_score가 있어 태깅이 정확하다.
    av = pd.DataFrame()
    if "alphavantage" in providers and cfg.get_path("news.alphavantage.enabled", False):
        # time_to를 넘기지 않으면 AV가 sort=LATEST 로 **지금까지의 최신 기사**를
        # 돌려준다. 그러면 창보다 나중에 나온 기사가 limit을 채워 정작 창 안
        # 기사가 밀린다. 실측(2026-09-08): 2026-08-10 세션을 그 세션 당일 밤에
        # 돌렸을 때 AV 1,638건을 받았는데 **창 안은 0건**이었다. 같은 창을 한 달 뒤
        # time_to와 함께 1회 호출하니 1,000건 중 998건이 창 안이었다.
        av = AV.fetch_news(
            env("ALPHAVANTAGE_API_KEY"),
            time_from=win_start,
            checks=checks,
            time_to=win_end,
            topic_batches=cfg.get_path("news.alphavantage.topic_batches"),
            limit=int(cfg.get_path("news.alphavantage.limit", 1000)),
            relevance_min=float(cfg.get_path("news.alphavantage.relevance_min", 0.25)),
            max_calls=int(cfg.get_path("news.alphavantage.max_calls_per_day", 4)),
            max_continuation=int(cfg.get_path(
                "news.alphavantage.max_continuation_calls", 0)),
        )

    rss = feeds.fetch_free(cfg, universe, checks) if "rss" in providers else pd.DataFrame()
    if "rss" in providers:
        feeds.store_observation(rss, checks, universe, "daily")
        polled = feeds.observed_in_window(win_start, win_end)
        if not polled.empty:
            polled = N.tag_tickers(polled, feeds.with_ciks(universe))
            rss = pd.concat([polled, rss], ignore_index=True).drop_duplicates("id")
    # Filter before URL deduplication. A later revision outside this window
    # must not displace a version that was actually available in the window.
    av = N.filter_window(av, win_start, win_end)
    rss = N.filter_window(rss, win_start, win_end)
    nw = N.unique_articles(AV.merge_with_rss(av, rss))
    if not nw.empty:
        hist = storage.read("news")
        nw = N.new_articles(nw, hist, win_start, win_end)
        if nw.empty:
            return checks
        if not hist.empty:
            hist = hist[hist.published_at < win_start]
        nw = S.score_dataframe(nw, hist, cfg.get_path("sentiment.novelty_threshold", 0.85))
        nw = AV.seed_topics(nw)                  # AV 토픽을 초기값으로 -> LLM 호출 절감
        # collected_at_utc 는 **처음 본 시각**이어야 한다. 기본 upsert는
        # keep="last" 라 같은 기사를 다시 받으면 재수집 시각으로 덮이고,
        # 그러면 "그 기사가 신호 생성 시점에 있었다"는 증거가 사라진다.
        storage.upsert("news", nw, ["id"], keep_first=["collected_at_utc"])
        log.info("news 저장 %d행 (AV %d / RSS %d)", len(nw), len(av), len(rss))

    return checks


def classify(cfg, session: pd.Timestamp) -> pd.DataFrame:
    """세션 창의 뉴스에 토픽 라벨을 붙인다."""
    news = storage.read("news")
    if news.empty:
        return news
    start, end = news_window(session)
    win = N.unique_articles(N.filter_window(news, start, end))
    if win.empty:
        log.warning("세션 창 %s ~ %s 에 뉴스 0건", start, end)
        return win

    topics = list(cfg.get_path("llm.topics", []))
    maxn = int(cfg.get_path("llm.max_articles_to_classify", 120))

    # Alpha Vantage가 이미 토픽을 붙인 기사는 LLM에 다시 보내지 않는다.
    # storage.as_list를 거치는 이유: news를 parquet에서 되읽으면 topic이 numpy
    # 배열로 돌아와 isinstance(v, list) 검사가 전부 False가 된다. 그러면 AV가
    # 붙여준 토픽 1000여 건이 '미분류'로 잡혀 LLM 호출을 낭비하고, 아래 tail에서
    # 빈 리스트로 덮어써 실제로 삭제된다(2026-07-30 실측: 사전분류 0건으로 표시).
    def _has_topic(v) -> bool:
        return len(as_list(v)) > 0

    if "topic" not in win.columns:
        win = win.copy()
        win["topic"] = [[] for _ in range(len(win))]
    pre = win[win["topic"].apply(_has_topic)]
    todo = win[~win["topic"].apply(_has_topic)]

    # novelty 높은 순으로 잘라 분류 비용을 통제한다 (재탕 기사는 분류 가치가 낮다)
    todo = todo.sort_values("novelty", ascending=False)
    head, tail = todo.head(maxn), todo.tail(max(0, len(todo) - maxn))

    provider = get_provider(cfg)
    log.info("토픽 분류: provider=%s · LLM %d건 · AV 사전분류 %d건 · 미분류 %d건",
             provider.name, len(head), len(pre), len(tail))

    if not head.empty:
        head = head.copy()
        head["topic"] = provider.classify_topics(head["headline"].fillna("").tolist(), topics)
    if not tail.empty:
        # 분류 예산을 넘긴 기사는 LLM에 보내지 않을 뿐, 기존 토픽을 지우지 않는다.
        # 빈 리스트로 덮어쓰면 AV가 붙여준 토픽까지 날아간다.
        tail = tail.copy()
        tail["topic"] = tail["topic"].apply(as_list)

    out = pd.concat([pre, head, tail], ignore_index=True)
    storage.upsert("news", out, ["id"])
    return out


def build_context(cfg, session: pd.Timestamp, news_win: pd.DataFrame,
                  universe: pd.DataFrame | None = None, persist: bool = True) -> dict:
    """리포트 컨텍스트를 만든다.

    persist=False 면 저장소에 쓰지 않는다. --dry-run 이 그 경우다.
    **이전에는 --dry-run 도 residuals·signals·scorecard를 upsert했다.** 이름과 달리
    읽기 전용이 아니어서, 리포트를 다시 뽑아보는 것만으로 그 세션의 기록이 그날
    데이터로 덮였다. freeze가 지키려는 것과 정면으로 충돌해서 같이 고친다.
    """
    prices = storage.read("prices")
    fac = storage.read("factors")
    mac_long = storage.read("macro")
    sectors_map = dict(cfg.get_path("universe.sectors", {}))

    ctx: dict = {
        "session": session,
        "published_kst": kst_publish_stamp(session),
        "spec": cfg.get_path("model.risk_model", "ff5_umd"),
        "beta_window": cfg.get_path("model.beta_window", 250),
        "git_rev": git_rev(),
        "sources": ["Yahoo Finance", "FRED (St. Louis Fed)",
                    "Kenneth R. French Data Library", "SEC EDGAR"],
        "dst": is_dst_in_us(session),
    }

    day = prices[pd.to_datetime(prices["date"]).dt.normalize() == session] if not prices.empty else pd.DataFrame()
    ctx["benchmarks"] = {
        t: float(day.loc[day["ticker"] == t, "ret"].iloc[0])
        for t in cfg.get_path("universe.benchmarks", [])
        if not day.empty and (day["ticker"] == t).any()
        and pd.notna(day.loc[day["ticker"] == t, "ret"].iloc[0])
    }

    sect_df = A.sector_breakdown(prices, session, sectors_map)
    ctx["sectors_df"] = sect_df
    ctx["sectors"] = sect_df.to_dict("records")

    ctx["factors"] = A.factor_breakdown(fac, session)

    mac_wide = M.to_wide(mac_long)
    ctx["macro_wide"] = mac_wide
    ctx["macro"] = M.daily_changes(mac_wide, session)

    resid = R.estimate_residuals(
        prices, fac, session,
        spec=cfg.get_path("model.risk_model", "ff5_umd"),
        window=int(cfg.get_path("model.beta_window", 250)),
        min_obs=int(cfg.get_path("model.beta_min_obs", 120)),
        shrinkage=cfg.get_path("model.beta_shrinkage", "vasicek"),
    )
    if not resid.empty and persist:
        storage.upsert("residuals", resid, ["date", "ticker"])
    ctx["resid_df"] = resid
    ctx["cross_section"] = R.cross_section_stats(
        resid, float(cfg.get_path("model.outlier_sigma", 2.0)), universe
    )

    topics = list(cfg.get_path("llm.topics", []))
    tmat = A.build_topic_matrix(news_win, topics) if not news_win.empty else pd.DataFrame()
    ctx["topic_regression"] = A.topic_regression(resid, tmat) if not tmat.empty else {"r2": None, "coef": {}, "n": 0}

    # 이례치 종목별 매칭 헤드라인. URL도 같이 넘긴다 -- 독자가 원문을 확인할 수 있어야
    # "이 수치가 이 뉴스와 같은 날 발생했다"는 서술이 검증 가능해진다.
    news_map: dict[str, str] = {}
    news_url: dict[str, str] = {}
    news_src: dict[str, str] = {}
    if not news_win.empty and "tickers" in news_win.columns:
        ex = news_win.explode("tickers").rename(columns={"tickers": "ticker"})
        cand = {r["ticker"] for r in (ctx["cross_section"].get("top", [])
                                      + ctx["cross_section"].get("bottom", []))}
        for t in cand:
            sub = ex[ex["ticker"] == t]
            if not sub.empty:
                row = sub.sort_values("novelty", ascending=False).iloc[0]
                news_map[t] = str(row["headline"])
                news_url[t] = str(row.get("url") or "")
                # 'AV/Benzinga' 형태에서 매체명만 남긴다
                news_src[t] = str(row.get("source") or "").split("/")[-1]
    ctx["outlier_news"] = news_map
    ctx["outlier_news_url"] = news_url
    ctx["outlier_news_source"] = news_src

    # 신호 저장 + 어제 신호 채점
    sig = S.aggregate_by_ticker(news_win, session=session) if not news_win.empty else pd.DataFrame()
    if persist:
        storage.replace_session("signals", session, sig)
    ctx["signals_df"] = sig          # freeze가 이 세션의 신호 원본을 그대로 받는다

    all_sig = storage.read("signals")
    prev_sig = pd.DataFrame()
    if not all_sig.empty:
        try:
            prev = previous_session(session)
            prev_sig = all_sig[pd.to_datetime(all_sig["date"]).dt.normalize() == prev]
        except ValueError:
            pass
    if not prev_sig.empty:
        # Reconstruct from the prior frozen article set, including legacy weekend windows.
        frozen_news = FRZ.read_frozen(prev, "news")
        if not frozen_news.empty:
            prev_sig = S.aggregate_by_ticker(N.unique_articles(frozen_news), session=prev)
    sc = A.scorecard(prev_sig, resid)
    ctx["scorecard"] = sc
    if persist:
        row = pd.DataFrame([{**sc, "date": session}]) if sc.get("available") else pd.DataFrame()
        storage.replace_session("scorecard", session, row)
    ctx["scorecard_cum"] = _cum_scorecard()

    # 5번 블록. 전망이 아니라 '다음 거래일이 매크로 이벤트 데이인가'의 예고다.
    # 그런 날은 횡단면 상관이 커져 3번 블록의 개별종목 해석이 오염된다.
    ctx["upcoming"] = CAL.fetch_upcoming(env("FRED_API_KEY"), session)
    return ctx


def _news_provenance(news_win: pd.DataFrame) -> dict:
    """이 세션 신호를 만든 기사들의 수집 출처 요약. freeze manifest에 함께 남긴다.

    나중에 "이 신호가 실시간이었나"를 물었을 때 답할 근거다. 창은 대상 거래일
    16:00 ET에 닫히므로 collected_at 이 그보다 늦은 건 정상이다(마감 직후에
    수집하므로). 반대로 **창보다 한참 뒤에 수집된 기사가 많으면 소급 실행이다.**
    """
    if news_win is None or news_win.empty:
        return {"n": 0}
    out: dict = {"n": int(len(news_win))}
    if "provider" in news_win.columns:
        out["by_provider"] = {str(k): int(v) for k, v in
                              news_win["provider"].fillna("(미기록)").value_counts().items()}
    if "collected_at_utc" in news_win.columns:
        ts = pd.to_datetime(news_win["collected_at_utc"], utc=True, errors="coerce")
        out["collected_at_min"] = str(ts.min()) if ts.notna().any() else None
        out["collected_at_max"] = str(ts.max()) if ts.notna().any() else None
        out["missing_collected_at"] = int(ts.isna().sum())
    else:
        out["missing_collected_at"] = int(len(news_win))
    return out


def _cum_scorecard() -> dict:
    df = storage.read("scorecard")
    if df.empty or "spread_bp" not in df.columns:
        return {"n_days": 0}
    s = pd.to_numeric(df["spread_bp"], errors="coerce").dropna()
    if len(s) < 2:
        return {"n_days": int(len(s))}
    t = float(s.mean() / (s.std(ddof=1) / np.sqrt(len(s)))) if s.std(ddof=1) > 0 else float("nan")
    return {
        "n_days": int(len(s)),
        "mean_bp": float(s.mean()),
        "hit_rate": float((s > 0).mean()),
        "t_stat": t,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", help="YYYY-MM-DD (ET 기준 거래일)")
    ap.add_argument("--lookback", type=int, default=420, help="가격 수집 소급 일수")
    ap.add_argument("--backfill", type=int, default=0, help="수집만 하고 리포트는 건너뜀")
    ap.add_argument("--prices-only", action="store_true",
                    help="--backfill 과 함께. 가격·매크로·팩터만 받고 뉴스는 건너뛴다 "
                         "(AV 무료 한도를 쓰지 않는다)")
    ap.add_argument("--dry-run", action="store_true", help="외부 수집 없이 저장 데이터로만 생성")
    ap.add_argument("--force", action="store_true",
                    help="이미 freeze된 세션을 다시 처리한다. live 스냅샷은 그대로 둔다")
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    cfg = load_config(args.config)

    if args.session:
        session = pd.Timestamp(args.session).normalize()
    else:
        session = last_completed_session()
        if session is None:
            log.info("아직 마감 완료된 거래일이 없다. 종료.")
            return 0
    log.info("대상 거래일: %s (%s)", session.date(), "EDT" if is_dst_in_us(session) else "EST")

    if args.backfill:
        collect(cfg, session, args.backfill, skip_news=args.prices_only)
        print(storage.summary().to_string(index=False))
        return 0

    # 재실행 가드. cron이 월~금이라 주말·공휴일에는 last_completed_session()이
    # 같은 날을 계속 돌려준다. 실측으로 고유 세션 24개에 daily 커밋 51건이었고,
    # 그 재실행이 매번 그 세션의 뉴스·신호·채점을 사후 데이터로 덮었다.
    # 여기서 멈추면 수집·LLM 호출·커밋이 전부 일어나지 않는다(AV 무료 한도도 아낀다).
    man = FRZ.read_manifest(session)
    if man and not args.force:
        log.info("%s 세션은 이미 freeze되어 있다 (frozen_at=%s, provenance=%s). "
                 "재처리하지 않는다.", session.date(),
                 man.get("frozen_at_utc"), man.get("provenance"))
        log.info("  기록을 다시 만들어야 한다면: "
                 "python scripts/run_daily.py --session %s --force", session.date())
        log.info("  --force 를 줘도 data/live/%s 스냅샷은 덮이지 않는다.", session.date())
        return 0

    checks = []
    if not args.dry_run:
        checks = collect(cfg, session, args.lookback)
    else:
        news = storage.read("news")
        start, end = news_window(session)
        news_win = N.unique_articles(N.filter_window(news, start, end)) if not news.empty else pd.DataFrame()

    # **데이터 가용성 게이트.** 달력상 마감했다고 가격이 확정된 건 아니다.
    # 2026-08-04 실측: 08-03(월) 마감 11시간 뒤인데도 yfinance가 Open/High/Low/Volume만
    # 주고 Close를 NaN으로 돌려줬다. 그대로 진행하면 제목이 "2026-08-03 | " 인 빈
    # 리포트가 만들어져 아카이브에 커밋된다. 채점 기록에 껍데기가 섞이면 안 된다.
    # LLM 호출 앞에 두어 낭비도 막는다.
    _px = storage.read("prices")
    if not _px.empty:
        _day = _px[pd.to_datetime(_px["date"]).dt.normalize() == session]
        _bench = str(cfg.get_path("universe.index_proxy", "SPY"))
        _ok = (not _day.empty) and (_day["ticker"] == _bench).any() \
            and pd.notna(_day.loc[_day["ticker"] == _bench, "ret"]).any()
    else:
        _day, _ok = pd.DataFrame(), False
    if not _ok:
        log.error(
            "%s 세션의 가격 데이터가 확정되지 않았다 (해당일 %d행, 기준지수 확보 실패).\n"
            "  거래소 마감과 데이터 제공사의 종가 확정 사이에는 시차가 있다.\n"
            "  빈 리포트를 만들지 않고 종료한다. 잠시 뒤 다시 실행할 것:\n"
            "    python scripts/run_daily.py --session %s",
            session.date(), len(_day), session.date())
        return 2

    if not args.dry_run:
        news_win = classify(cfg, session)

    # --dry-run에서도 회사명·섹터가 필요하다. 파일이 있으면 읽고, 없으면 None으로 둔다.
    universe_df = resolve_universe(cfg, session)
    health = feeds.health(news_win, checks, universe_df)
    if health["warnings"]:
        print("::warning::" + " / ".join(health["warnings"]))
    ctx = build_context(cfg, session, news_win, universe_df, persist=not args.dry_run)
    ready_at = pd.Timestamp.now(tz="UTC").isoformat()

    outdir = OUT_DIR / session.strftime("%Y-%m-%d")
    charts = C.build_all(ctx, outdir / "images", int(cfg.get_path("report.charts.dpi", 144)))
    log.info("차트 %d장 생성", len(charts))

    provider = get_provider(cfg)
    narrative_ctx = {
        k: ctx[k] for k in ("factors", "sectors", "macro", "topic_regression",
                            "cross_section", "benchmarks", "scorecard") if k in ctx
    }
    narrative_ctx["session"] = str(session.date())
    narrative = provider.write_narrative(narrative_ctx)

    banned = B.check_banned(narrative)
    ctx["banned"] = banned
    if banned:
        log.warning("금지 표현 발견: %s -- 원고를 확인할 것", banned)

    md = B.build_markdown(ctx, narrative, [f"images/{Path(p).name}" for p in charts], cfg)
    if health["warnings"]:
        md = (f"> 수집 점검 · 연결 종목 {health['tagged_members']}개, 기업 뉴스 "
              f"{health['press_rows']}건. 미관측 종목을 무보도로 해석하지 마세요.\n\n" + md)
    title = B.make_title(ctx)

    # canonical은 수익이 나는 쪽(티스토리)을 가리킨다.
    # 숫자형 주소는 발행 시점에 URL이 정해지므로 여기서는 만들 수 없다.
    # 이미 기록된 게 있으면(재실행) 그걸 쓰고, 없으면 None으로 두고
    # 발행 후 scripts/link_post.py 가 소급 채운다.
    # 붙여넣기 채널이 하나라도 켜져 있을 때만 발행 관련 안내를 낸다.
    # 2026-09-08 발행 중단 이후 canonical은 영구히 None이므로, 안내를 그대로
    # 두면 "발행 후 link_post.py 를 실행하라"는 지시가 매일 로그에 쌓인다.
    channels = list(cfg.get_path("report.channels", ["github", "tistory", "naver"]))
    publishing = bool({"tistory", "naver"} & set(channels))

    site = str(cfg.get_path("report.site_url", "") or "").rstrip("/")
    site = site if site and "example.com" not in site else ""
    mode = str(cfg.get_path("report.post_url_mode", "numeric")).lower()

    repo_root = Path(__file__).resolve().parents[1]
    canonical = None
    if site:
        rec = REG.get(repo_root, session, "daily")
        if rec:
            canonical = rec["url"]
        elif mode == "date":
            path = str(cfg.get_path("report.post_path", "/{date}")).format(
                date=session.strftime("%Y-%m-%d")
            )
            canonical = f"{site}{path}"
        elif publishing:
            log.info("숫자형 주소 모드 -- 발행 후 다음을 실행할 것: "
                     "python scripts/link_post.py https://도메인/글번호")
    repo_url = str(cfg.get_path("report.repo_url", "") or "") or None
    if repo_url and "USER/" in repo_url:
        repo_url = None

    # 지금 찍을 스냅샷이 '실시간 기록'인가. 두 조건을 다 만족해야 live 다.
    #   (1) 이 세션의 아카이브 글이 아직 없다 = 처음 처리한다
    #       (github 채널이 곧 posts/ 를 덮어쓰므로 그 전에 봐 둬야 한다)
    #   (2) 이 세션이 지금 시점의 최근 완료 거래일이다
    # (2)가 없으면 몇 주 지난 세션을 복구 실행할 때 live로 찍힌다. 2026-08-03
    # 미복구 건이 정확히 그 경우다 -- 아카이브가 없으니 (1)만으로는 통과한다.
    # 표시가 틀리면 나중에 live만 걸러 쓰는 분석이 조용히 오염된다.
    prior_archive = (repo_root / "posts" / f"{session.strftime('%Y-%m-%d')}.md").exists()
    _latest = last_completed_session()
    is_latest = _latest is not None and pd.Timestamp(_latest).normalize() == session
    provenance = "live" if (not prior_archive and is_latest) else "late"

    made: list[str] = []

    if "github" in channels:
        p = GH.write_post(session, title, md, ctx, charts, repo_root, canonical)
        GH.append_scorecard_json(ctx, repo_root)
        made.append(f"github   {p.relative_to(repo_root)}")

    if "tistory" in channels:
        p = TIST.write_package(session, title, md, ctx, charts, OUT_DIR, repo_url)
        made.append(f"tistory  {p}")

    if "naver" in channels:
        # 네이버는 티스토리 요약본이 아니라 **뉴스 중심 리포트**다. 서술 축이 달라야
        # 중복 콘텐츠가 되지 않는다. 인사이트도 별도 프롬프트로 생성한다.
        topics = list(cfg.get_path("llm.topics", []))
        uni_set = set(universe_df["ticker"]) if universe_df is not None and not universe_df.empty else set()
        digest = NAVER._news_digest(news_win, topics, limit=2, universe=uni_set)
        news_map = ctx.get("outlier_news", {})
        allout = ctx["cross_section"].get("top", []) + ctx["cross_section"].get("bottom", [])
        # URL은 LLM 프롬프트에서 뺀다. 인사이트(4번 '오늘의 정리')는 서술문이라
        # 링크가 들어갈 자리가 없고, 넣으면 모델이 본문에 URL을 흘리거나 없는
        # 주소를 만들어낼 여지가 생긴다. 링크는 build_report가 데이터에서 직접 찍는다.
        digest_for_llm = [{k: v for k, v in d.items() if k != "urls"} for d in digest]
        insight_ctx = {
            "session": str(session.date()),
            "topic_digest": digest_for_llm,
            "matched": [{"ticker": r["ticker"], "name": r.get("name"),
                         "sector": r.get("sector"), "ret": r["ret"],
                         "headline": news_map.get(r["ticker"])}
                        for r in allout if r["ticker"] in news_map][:8],
            "unmatched": [{"ticker": r["ticker"], "name": r.get("name"), "ret": r["ret"]}
                          for r in allout if r["ticker"] not in news_map][:8],
            "benchmarks": ctx.get("benchmarks", {}),
            "sectors": ctx.get("sectors", [])[:3],
        }
        insight = provider.write_news_insight(insight_ctx)
        p = NAVER.write_package(session, title, ctx, charts, OUT_DIR, canonical,
                                news_win=news_win, topics=topics, insight=insight,
                                universe=uni_set,
                                article_links=bool(cfg.get_path(
                                    "report.naver_article_links", True)))
        made.append(f"naver    {p}")

    # --- 세션 freeze. 이 아래로는 이 세션의 기록이 바뀌지 않는다 ---
    # 채널 출력 뒤에 두는 이유: 앞 단계(LLM 호출 등)가 죽으면 아무것도 남기지 않고
    # 재시도가 깨끗하게 된다. freeze를 먼저 찍으면 실패한 실행이 세션을 잠근다.
    if not args.dry_run:
        resid_df = ctx.get("resid_df")
        if resid_df is None or resid_df.empty:
            log.warning("잔차가 비어 있어 freeze하지 않는다. 다음 실행에서 다시 시도한다.")
        else:
            try:
                snap = FRZ.freeze_session(
                    session,
                    news=news_win,
                    signals=ctx.get("signals_df"),
                    residuals=resid_df,
                    scorecard=ctx.get("scorecard"),
                    news_window=news_window(session),
                    provenance=provenance,
                    meta={
                        "news_provenance": _news_provenance(news_win),
                        "feed_health": health,
                        "signal_ready_at_utc": ready_at,
                        "aggregation": "session_ticker_v2",
                        "tail_rule": "midrank_v2",
                        "sentiment_dictionary": S.dictionary_info(),
                        "risk_model": cfg.get_path("model.risk_model"),
                        "beta_window": cfg.get_path("model.beta_window"),
                        "novelty_threshold": cfg.get_path("sentiment.novelty_threshold"),
                        "av_relevance_min": cfg.get_path("news.alphavantage.relevance_min"),
                        "llm_provider": cfg.get_path("llm.provider"),
                        "llm_write_model": cfg.get_path("llm.openai_write_model"),
                        "llm_classify_model": cfg.get_path("llm.openai_classify_model"),
                        "channels": channels,
                        "dry_run": False,
                    },
                    repo=repo_root,
                )
                made.append(f"freeze   {snap.relative_to(repo_root)}")
            except FRZ.AlreadyFrozenError as e:
                # --force 로 다시 돌린 경우가 여기다. latest 층과 아카이브는 갱신했지만
                # live 스냅샷은 최초 실행 값 그대로 둔다. 그게 이 층의 존재 이유다.
                log.info("%s -- live 스냅샷은 보존한다", e)

    print()
    print("=" * 72)
    print(title)
    print("=" * 72)
    for m in made:
        print("  " + m)
    # canonical이 None인 이유는 두 가지다. site_url이 비었거나(설정 문제),
    # 숫자형 주소라 발행 전에는 URL을 알 수 없거나(정상). 원래 이 둘을 구분하지
    # 않고 항상 "예시값이다"라고 찍어서, 도메인을 제대로 넣은 뒤에도 매일 틀린
    # 진단이 나왔다. 원인별로 갈라 적고, 발행을 안 하면 아예 말하지 않는다.
    if canonical is None and publishing:
        print()
        if not site:
            print("  [주의] config.yaml 의 report.site_url 이 비어 있거나 예시값이다.")
            print("         본인 도메인으로 교체해야 canonical 링크가 들어간다.")
        else:
            print("  [안내] 숫자형 주소라 발행 전에는 canonical을 만들 수 없다.")
            print("         발행 후: python scripts/link_post.py https://도메인/글번호")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
