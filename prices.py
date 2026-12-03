"""
Price reaction. Step 6 of the pipeline: "only surface things the price hasn't
already reacted to."

This is the strictest filter in the system and the one that kills the largest
category of noise -- events that are over. If a filing lands and the stock has
already moved four standard deviations on it, the information is in the price
and there is nothing left in it for you.

What it measures, and why each part is there:

  raw move        close before the event -> close after it
  benchmark move  the same window for QQQ
  excess          raw minus benchmark. A stock up 32% on a day the index was up
                  7% is a different event from one up 32% on a flat tape, and
                  the un-adjusted number cannot tell them apart.
  sigma           that stock's own daily excess volatility over the 60 sessions
                  BEFORE the event. A 5% day is enormous for one name and
                  ordinary for another, so the threshold has to be per-name.
  z               excess / sigma. This is the number the filter decides on.

The window covers the event session AND the next one, because 8-Ks are
routinely filed after the close -- the reaction then shows up the following day.

A computed z-score with a threshold is a measurement, not a verdict: the record
carries the numbers so you can disagree with the cutoff.

Data source is Yahoo's chart endpoint -- free, no key, and unofficial, so it can
break. It is isolated in _fetch_bars(); swapping sources is one function.

Usage:
    from prices import Prices
    p = Prices()
    p.reaction("NVDA", "2026-11-23")
"""

from __future__ import annotations

import json
import statistics
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

CACHE = Path("prices")
BENCHMARK = "QQQ"
LOOKBACK = 60          # sessions of history used to size "normal" for a name
REACTED_Z = 2.0        # at or above this, treat the event as already priced
UA = "Mozilla/5.0 (price reaction module)"


@dataclass
class Reaction:
    ticker: str
    event_date: str
    session: str | None          # the event session itself
    raw_pct: float | None
    benchmark_pct: float | None
    excess_pct: float | None
    sigma_pct: float | None
    z: float | None              # event session
    next_session: str | None = None
    next_excess_pct: float | None = None
    next_z: float | None = None  # the session after, for after-close filings
    reacted: bool | None = None  # None = couldn't tell, not "no"
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        if self.z is None:
            return f"{self.ticker} {self.event_date}: no read ({self.note})"
        verdict = "REACTED" if self.reacted else "fresh  "
        s = (
            f"{self.ticker:6} {verdict} on {self.session}  "
            f"raw {self.raw_pct:+6.1f}%  bench {self.benchmark_pct:+5.1f}%  "
            f"excess {self.excess_pct:+6.1f}%  sigma {self.sigma_pct:4.1f}%  "
            f"z {self.z:+5.1f}"
        )
        if self.next_z is not None:
            s += f"   | next {self.next_session} excess {self.next_excess_pct:+5.1f}% z {self.next_z:+5.1f}"
        return s


class Prices:
    def __init__(self, benchmark: str = BENCHMARK, reacted_z: float = REACTED_Z):
        self.benchmark = benchmark
        self.reacted_z = reacted_z
        CACHE.mkdir(exist_ok=True)
        self._mem: dict[str, list[dict]] = {}

    # ---------- data source (swap here) ----------

    def _fetch_bars(self, ticker: str, range_: str = "2y") -> list[dict]:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
            f"?range={range_}&interval=1d"
        )
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = json.loads(r.read())
        res = raw["chart"]["result"]
        if not res:
            return []
        node = res[0]
        stamps = node.get("timestamp") or []
        quote = node["indicators"]["quote"][0]
        out = []
        for i, ts in enumerate(stamps):
            close = quote["close"][i]
            if close is None:
                continue          # holiday stub or missing print
            out.append(
                {
                    "date": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d"),
                    "close": float(close),
                    "volume": quote["volume"][i] or 0,
                }
            )
        return out

    # ---------- caching ----------

    def bars(self, ticker: str) -> list[dict]:
        if ticker in self._mem:
            return self._mem[ticker]
        p = CACHE / f"{ticker}.json"
        fresh_to = (date.today() - timedelta(days=4)).isoformat()   # weekends
        if p.exists():
            cached = json.loads(p.read_text())
            if cached and cached[-1]["date"] >= fresh_to:
                self._mem[ticker] = cached
                return cached
        try:
            bars = self._fetch_bars(ticker)
        except (urllib.error.HTTPError, urllib.error.URLError, KeyError) as e:
            if p.exists():                      # stale beats nothing
                bars = json.loads(p.read_text())
            else:
                raise RuntimeError(f"no price data for {ticker}: {e}") from e
        if bars:
            p.write_text(json.dumps(bars))
        self._mem[ticker] = bars
        time.sleep(0.2)
        return bars

    # ---------- the measurement ----------

    @staticmethod
    def _index_on_or_after(bars: list[dict], when: str) -> int | None:
        for i, b in enumerate(bars):
            if b["date"] >= when:
                return i
        return None

    def reaction(self, ticker: str, event_date: str) -> Reaction:
        empty = Reaction(ticker, event_date, None, None, None, None, None, None, False)
        try:
            bars = self.bars(ticker)
            bench = self.bars(self.benchmark)
        except RuntimeError as e:
            empty.reacted = None
            empty.note = str(e)
            return empty
        if not bars or not bench:
            empty.reacted = None
            empty.note = "no bars"
            return empty

        i = self._index_on_or_after(bars, event_date)
        if i is None or i == 0:
            empty.reacted = None
            empty.note = "event outside the price history"
            return empty

        bench_by_date = {b["date"]: b["close"] for b in bench}

        # Daily excess returns before the event, to size what is normal here.
        hist = []
        for k in range(max(1, i - LOOKBACK), i):
            d0, d1 = bars[k - 1], bars[k]
            if d1["date"] not in bench_by_date or d0["date"] not in bench_by_date:
                continue
            r = d1["close"] / d0["close"] - 1
            rb = bench_by_date[d1["date"]] / bench_by_date[d0["date"]] - 1
            hist.append(r - rb)
        if len(hist) < 20:
            empty.reacted = None
            empty.note = f"only {len(hist)} sessions of history (needs 20)"
            return empty
        sigma = statistics.pstdev(hist) or 1e-9

        # Measure the event session and, separately, the one after it. Both are
        # reported rather than collapsed into one number: an 8-K filed after the
        # close moves the following day, so a quiet event session with a loud
        # next session is still a reaction -- but you need to see which was
        # which, or the numbers mislead.
        def one(j: int):
            if j <= 0 or j >= len(bars):
                return None
            prev, cur = bars[j - 1], bars[j]
            if cur["date"] not in bench_by_date or prev["date"] not in bench_by_date:
                return None
            raw = cur["close"] / prev["close"] - 1
            rb = bench_by_date[cur["date"]] / bench_by_date[prev["date"]] - 1
            excess = raw - rb
            return cur["date"], raw, rb, excess, excess / sigma

        ev, nx = one(i), one(i + 1)
        if ev is None:
            empty.reacted = None
            empty.note = "no session priced on the event yet"
            return empty

        session, raw, rb, excess, z = ev
        zs = [abs(z)] + ([abs(nx[4])] if nx else [])
        return Reaction(
            ticker=ticker,
            event_date=event_date,
            session=session,
            raw_pct=round(raw * 100, 2),
            benchmark_pct=round(rb * 100, 2),
            excess_pct=round(excess * 100, 2),
            sigma_pct=round(sigma * 100, 2),
            z=round(z, 2),
            next_session=nx[0] if nx else None,
            next_excess_pct=round(nx[3] * 100, 2) if nx else None,
            next_z=round(nx[4], 2) if nx else None,
            reacted=max(zs) >= self.reacted_z,
            note=f"{len(hist)} sessions of history",
        )


def main() -> int:
    p = Prices()
    print("known-answer check: NVDA on the Huang reinstatement\n")
    for t, d in [("NVDA", "2026-11-23"), ("TSLA", "2026-11-23"), ("AMD", "2026-11-23")]:
        print(" ", p.reaction(t, d))

    print("\nsame names on an ordinary session\n")
    for t, d in [("NVDA", "2026-10-15"), ("GAP", "2026-10-15"), ("LULU", "2026-10-15")]:
        print(" ", p.reaction(t, d))
    return 0


if __name__ == "__main__":
    sys.exit(main())
