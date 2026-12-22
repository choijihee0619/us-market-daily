"""뉴스 수집: RSS + SEC EDGAR.

원칙:
- 전문(full text)은 저장하지 않는다. 헤드라인·요약·링크까지만. (저작권/ToS)
- published_at은 UTC 초 단위로 저장한다. 뉴스-수익률 연구에서 결과를 망치는
  1순위 원인이 타임스탬프 정렬 실패다.
- id는 URL 해시로 만들어 재실행 시 중복 적재를 막는다.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Iterable

import pandas as pd
import requests

log = logging.getLogger(__name__)

NEWS_COLS = [
    "id", "published_at", "date", "source", "headline", "summary", "url",
    "tickers", "topic", "sentiment", "novelty",
    # 수집 출처(provenance). published_at 과 전혀 다른 것을 담는다 --
    # 기사가 언제 나왔나(published)와 우리가 언제 그걸 알았나(collected)는
    # 다르고, 신호가 실시간이었음을 보이려면 후자가 필요하다.
    "collected_at_utc", "provider", "provider_query",
]


def _mk_id(url: str, headline: str) -> str:
    return hashlib.sha1(f"{url}|{headline}".encode("utf-8")).hexdigest()[:16]


def _clean(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# 정부기관 피드는 일반 UA를 막는다. BLS는 Mozilla/5.0에 403을 주고 연락처가 든
# UA에는 200을 준다(2026-07-30 실측). SEC EDGAR와 같은 요구다.
DEFAULT_RSS_UA = "us-market-daily (research)"


def yahoo_feeds(tickers: Iterable[str], batch_size: int = 8) -> list[dict]:
    """The old Yahoo rssindex returns 404. A roster is a search query, not a tag."""
    names = sorted(set(t for t in tickers if re.fullmatch(r"[A-Z0-9.-]+", str(t))))
    if batch_size <= 0:
        return []
    return [{"name": "Yahoo Finance",
             "url": "https://feeds.finance.yahoo.com/rss/2.0/headline?s="
                    + ",".join(names[i:i+batch_size]) + "&region=US&lang=en-US"}
            for i in range(0, len(names), batch_size)]


def _status(checks, source, query, state, rows=0):
    if checks is not None:
        checks.append(dict(source=source, query=query, status=state, rows=rows))
    if state != "ok":
        log.warning("Feed unavailable: %s (%s)", source, state)


def fetch_rss(feeds: Iterable[dict], limit_per_feed: int = 120,
              user_agent: str | None = None, checks: list | None = None) -> pd.DataFrame:
    """RSS 수집.

    feedparser.parse(url)에 URL을 직접 주면 feedparser가 내부적으로 urllib으로
    받는다. macOS framework Python은 시스템 인증서를 참조하지 않아 전 피드가
    URLError로 죽는다(2026-07-30 실측: 6/6 실패). requests는 certifi를 쓰므로
    받기와 파싱을 분리한다. 덤으로 HTTP 상태코드가 보여서 '피드가 비었다'와
    '차단당했다'를 구분할 수 있게 된다 -- 원래는 둘 다 같은 경고로 뭉쳐졌다.
    """
    import feedparser

    ua = user_agent or DEFAULT_RSS_UA
    rows: list[dict[str, Any]] = []
    failures = {}
    for feed in feeds:
        name, url = feed.get("name", "rss"), feed.get("url")
        if not url:
            continue
        if failures.get(name,0) >= 3:
            _status(checks, name, url, "skipped_after_failures")
            continue
        try:
            r = requests.get(url, headers={"User-Agent": ua}, timeout=12)
            r.raise_for_status()
            parsed = feedparser.parse(r.content)
            collected_at = pd.Timestamp.now(tz="UTC")
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", type(e).__name__)
            failures[name] = 3 if status in (403,429) else failures.get(name,0)+1
            _status(checks, name, url, str(status))
            continue
        failures[name] = 0
        if not parsed.entries:
            _status(checks, name, url, "empty")
            continue

        before = len(rows)
        for e in parsed.entries[:limit_per_feed]:
            ts = e.get("published_parsed") or e.get("updated_parsed")
            if not ts:
                continue
            published = pd.Timestamp(time.strftime("%Y-%m-%dT%H:%M:%S", ts), tz="UTC")
            link = e.get("link", "")
            headline = _clean(e.get("title"))
            if not headline or not link or published > collected_at:
                continue
            # Rolling indicator pages keep the same title and URL across releases.
            key = f"{link}|{published.isoformat()}" if name == "BLS News" else link
            rows.append(
                {
                    "id": _mk_id(key, headline),
                    "published_at": published,
                    "date": published.tz_convert("America/New_York").normalize().tz_localize(None),
                    "source": name,
                    "headline": headline,
                    "summary": _clean(e.get("summary"))[:600],
                    "url": link,
                    "collected_at_utc": collected_at,
                    "provider": "rss",
                    "provider_query": url,
                }
            )
        count = len(rows) - before
        _status(checks, name, url, "ok" if count else "unusable", count)
        time.sleep(0.35)

    if not rows:
        return pd.DataFrame(columns=NEWS_COLS)
    return pd.DataFrame(rows).drop_duplicates(subset=["id"])


def fetch_edgar(forms: Iterable[str], user_agent: str, count: int = 100, checks: list | None = None) -> pd.DataFrame:
    """EDGAR 최근 공시. SEC는 연락처가 담긴 User-Agent를 요구하며 미기재 시 403."""
    rows: list[dict[str, Any]] = []
    for form in forms:
        url = (
            "https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent"
            f"&type={form}&company=&dateb=&owner=include&count={count}&output=atom"
        )
        try:
            r = requests.get(url, headers={"User-Agent": user_agent}, timeout=25)
            r.raise_for_status()
            collected_at = pd.Timestamp.now(tz="UTC")
        except Exception as e:
            _status(checks, "SEC "+form, form, type(e).__name__)
            continue

        import feedparser

        before = len(rows)
        parsed = feedparser.parse(r.text)
        for e in parsed.entries:
            ts = e.get("updated_parsed") or e.get("published_parsed")
            if not ts:
                continue
            published = pd.Timestamp(time.strftime("%Y-%m-%dT%H:%M:%S", ts), tz="UTC")
            title = _clean(e.get("title"))
            if not title or published > collected_at:
                continue
            link = e.get("link", "")
            rows.append(
                {
                    "id": _mk_id(link, title),
                    "published_at": published,
                    "date": published.tz_convert("America/New_York").normalize().tz_localize(None),
                    "source": f"SEC {form}",
                    "headline": title,
                    "summary": _clean(e.get("summary"))[:400],
                    "url": link,
                    "collected_at_utc": collected_at,
                    "provider": "edgar",
                    "provider_query": form,
                }
            )
        n = len(rows) - before
        _status(checks, "SEC "+form, form, "ok" if n else "empty", n)
        time.sleep(0.35)  # SEC 권고 10 req/s 보다 훨씬 보수적으로

    if not rows:
        return pd.DataFrame(columns=NEWS_COLS)
    return pd.DataFrame(rows).drop_duplicates(subset=["id"])


def tag_tickers(df: pd.DataFrame, universe: pd.DataFrame) -> pd.DataFrame:
    """Never infer a company from macro text. Match filings by CIK only."""
    if df.empty:
        return df
    df = df.copy()
    if universe is None or universe.empty:
        df["tickers"] = [[] for _ in range(len(df))]
        return df

    aliases = {}
    by_cik = {}
    names = set(universe.ticker)
    for row in universe.to_dict("records"):
        ticker = row["ticker"]
        if pd.notna(row.get("cik")):
            by_cik.setdefault(str(int(row["cik"])).zfill(10), set()).add(ticker)
        name = str(row.get("name", "")).strip()
        core = re.sub(r"(?i)(?:,?\s+(?:inc|corp|corporation|company|co|ltd|plc|group|holdings)\.?)+$", "", name)
        # Common nouns and index references require a ticker or full legal name.
        if core.casefold() in {"nasdaq", "target", "block", "booking", "best buy", "carrier",
                              "progressive", "realty income", "public storage", "baker", "keys"}:
            core = name if core.casefold() != name.casefold() else ""
        if len(core) >= 4:
            aliases.setdefault(core.casefold(), set()).add(ticker)

    # Boundaries avoid matching Apple inside Pineapple. Plain words such as
    # COST/ON/ALL are never promoted just because the text is capitalized.
    pattern = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, sorted(aliases, key=len, reverse=True)))
                         + r")(?!\w)") if aliases else None
    explicit = re.compile(r"(?:\$|\b(?:NASDAQ|NYSE)\s*:\s*|\()([A-Z][A-Z0-9.-]{0,6})\b")
    tags = []
    for row in df.to_dict("records"):
        src, title = row["source"], row["headline"]
        if src.startswith("SEC "):
            cik = re.search(r"\((\d{10})\)", title)
            found = by_cik.get(cik[1], set()) if cik else set()
        elif src in ("BLS News", "Federal Reserve Press"):
            found = set()
        else:
            text = f"{title} {row.get('summary', '')}"
            found = {t.replace(".", "-") for t in explicit.findall(text)} & names
            if pattern:
                for match in pattern.finditer(text.casefold()):
                    found.update(aliases[match[0]])
        tags.append(sorted(found))
    df["tickers"] = tags
    return df


def new_articles(frame, history, start, end):
    """Keep content, publish time and receipt time of an article version together.

    Rolling titles (notably MarketWatch) can be republished at the same URL.
    Later versions remain in raw polls. They must not be paired with the
    first receipt timestamp or counted as another signal the next day.
    """
    rows = filter_window(frame, start, end)
    if rows.empty or history.empty:
        return rows
    return rows[~rows.id.isin(history.id)].copy()


def unique_articles(df: pd.DataFrame) -> pd.DataFrame:
    """One observation per ID or exact URL in this window. Prefer AV tagging."""
    if df.empty:
        return df
    df = df.drop_duplicates("id").copy()
    if "url" not in df:
        return df
    df["_av"] = df.source.str.startswith("AV/")
    df = df.sort_values("_av", ascending=False, kind="stable")
    urls = df.url.fillna("").str.strip()
    # Different timestamps of a rolling BLS page denote different releases.
    keep = urls.eq("") | ~urls.duplicated() | df.source.eq("BLS News")
    return df[keep].drop(columns="_av").sort_values(["published_at", "id"]).reset_index(drop=True)


def filter_window(df: pd.DataFrame, start_utc: pd.Timestamp, end_utc: pd.Timestamp) -> pd.DataFrame:
    """[start, end) 로 자른다. look-ahead 차단의 핵심 지점."""
    if df.empty:
        return df
    ts = pd.to_datetime(df["published_at"], utc=True)
    return df[(ts >= start_utc) & (ts < end_utc)].copy()
