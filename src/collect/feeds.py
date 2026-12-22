"""Free press and disclosure observations, shared by daily and intraday runs."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

from . import news as N
from ..config import DATA_DIR, env

log = logging.getLogger(__name__)


def with_ciks(universe: pd.DataFrame, mapping: Path = DATA_DIR/"sec_ciks.csv") -> pd.DataFrame:
    if universe.empty or not mapping.exists():
        return universe
    d = universe.copy()
    lookup = pd.read_csv(mapping, dtype={"cik": str}).set_index("ticker").cik
    fallback = d.ticker.map(lookup)
    d["cik"] = d.cik.fillna(fallback) if "cik" in d else fallback
    return d


def fetch_free(cfg, universe, checks):
    feeds = list(cfg.get_path("news.rss_feeds", []))
    if not universe.empty:
        feeds.extend(N.yahoo_feeds(universe.ticker, int(cfg.get_path("news.yahoo_batch_size", 0))))
    rss = N.fetch_rss(feeds, user_agent=cfg.get_path("news.rss_user_agent") or env("SEC_USER_AGENT"),
                      checks=checks)
    if cfg.get_path("news.edgar.enabled", False):
        edgar = N.fetch_edgar(cfg.get_path("news.edgar.forms", ["8-K"]),
                              env("SEC_USER_AGENT") or cfg.get_path("news.edgar.user_agent"),
                              checks=checks)
        if not edgar.empty:
            rss = pd.concat([rss, edgar], ignore_index=True)
    return N.tag_tickers(N.unique_articles(rss), with_ciks(universe))


def health(frame, checks, universe):
    counts = frame.source.value_counts().to_dict() if not frame.empty else {}
    hits = set(frame.tickers.explode().dropna()) if not frame.empty else set()
    common = hits.intersection(universe.ticker) if not universe.empty else set()
    failures = [c for c in checks if c["status"] != "ok"]
    press = sum(v for k, v in counts.items()
                if not k.startswith("SEC ") and k not in ("BLS News", "Federal Reserve Press"))
    warnings = []
    if failures:
        warnings.append(f"{len(failures)} provider requests failed or empty")
    if not press:
        warnings.append("No company press in session window")
    if len(common) < 20:
        warnings.append("Fewer than 20 tagged constituents")
    for warning in warnings:
        log.warning("::warning::%s", warning)
    return dict(checks=checks, by_source=counts, tagged_members=len(common),
                press_rows=press, warnings=warnings, coverage_complete=False)


def observed_in_window(start, end, base=DATA_DIR/"observations"):
    """Only consult actual polls, never backfilled files. Keep first-seen content."""
    batches = []
    today = pd.Timestamp.now(tz="UTC")
    for day in pd.date_range(start.normalize(), min(today, end + pd.Timedelta(days=2)).normalize()):
        for file in sorted((base / str(day.date())).glob("*/news.parquet")):
            part = N.filter_window(pd.read_parquet(file), start, end)
            if not part.empty:
                batches.append(part[part.collected_at_utc <= today])
    if not batches:
        return pd.DataFrame()
    return pd.concat(batches, ignore_index=True).sort_values("collected_at_utc").drop_duplicates("id")


def store_observation(frame, checks, universe, run_type, base=DATA_DIR/"observations"):
    """Write an independent poll, including failure metadata, before price gating."""
    now = pd.Timestamp.now(tz="UTC")
    status = health(frame, checks, universe)
    status["poll_ended_utc"] = now.isoformat()
    status["run_type"] = run_type
    status["provenance"] = "feed_observation"
    target = base/now.strftime("%Y-%m-%d")/now.strftime("%H%M%S%f")
    target.mkdir(parents=True, exist_ok=False)
    if not frame.empty:
        frame.to_parquet(target/"news.parquet", index=False)
    (target/"manifest.json").write_text(json.dumps(status, ensure_ascii=False, indent=1))
    print(target, len(frame), status["by_source"], status["tagged_members"], status["warnings"])
    if status['warnings']:
        print('::warning::' + ' / '.join(status['warnings']))
    return target
