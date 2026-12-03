"""
Confirmed earnings dates. Replaces the derived estimate where a real scheduled
date exists.

Nasdaq publishes its earnings calendar as public JSON, free and keyless, and it
carries what a projection never can:

  * the actual scheduled date, as the company announced it
  * whether it reports BEFORE the open or AFTER the close -- which decides
    whether the move lands on the event session or the next one, and therefore
    which session the price-reaction filter should be reading
  * consensus EPS and how many analysts are behind it, which is the dispersion
    read: one estimate is not a consensus

Horizon is short by nature. Companies confirm a few weeks out, so anything
further than that still falls back to the derived estimate from
calendar_layer.py -- clearly labelled as such. The two are merged here with
`source` on every row saying which it came from.

Usage:
    from confirmed_calendar import Confirmed
    c = Confirmed()
    rows = c.merge(tickers={"NVDA","LULU",...})

    python confirmed_calendar.py
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path

CACHE = Path("nasdaq_cal")
URL = "https://api.nasdaq.com/api/calendar/earnings?date={d}"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120 Safari/537.36")
HORIZON_DAYS = 45
CACHE_HOURS = 12

TIME_LABEL = {
    "time-pre-market": "before the open",
    "time-after-hours": "after the close",
    "time-not-supplied": "time not given",
}


@dataclass
class Event:
    ticker: str
    date: str
    when: str | None = None          # before the open / after the close
    eps_forecast: str | None = None
    n_estimates: int | None = None
    fiscal_quarter: str | None = None
    last_year_date: str | None = None
    source: str = "confirmed"        # confirmed | derived
    days_away: int | None = None
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        tag = "CONFIRMED" if self.source == "confirmed" else "est      "
        w = f"  {self.when}" if self.when else ""
        eps = (f"  cons {self.eps_forecast} ({self.n_estimates} est)"
               if self.eps_forecast and self.n_estimates else "")
        return f"{self.ticker:6} {tag} {self.date}  {self.days_away:+4}d{w}{eps}"


class Confirmed:
    def __init__(self, horizon_days: int = HORIZON_DAYS):
        self.horizon = horizon_days
        CACHE.mkdir(exist_ok=True)

    def _day(self, d: date) -> list[dict]:
        p = CACHE / f"{d:%Y-%m-%d}.json"
        if p.exists() and (time.time() - p.stat().st_mtime) < CACHE_HOURS * 3600:
            return json.loads(p.read_text()).get("rows") or []
        req = urllib.request.Request(
            URL.format(d=f"{d:%Y-%m-%d}"),
            headers={"User-Agent": UA, "Accept": "application/json"},
        )
        time.sleep(0.25)
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                data = json.loads(r.read()).get("data") or {}
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
            return []
        rows = data.get("rows") or []
        p.write_text(json.dumps({"rows": rows}))
        return rows

    def scan(self, tickers: set[str]) -> dict[str, Event]:
        """One pass over the forward calendar. Weekends are skipped -- nothing
        reports on them -- which cuts the request count by nearly a third."""
        want = {t.upper() for t in tickers}
        found: dict[str, Event] = {}
        d = date.today()
        for _ in range(self.horizon):
            if d.weekday() < 5:
                for row in self._day(d):
                    sym = (row.get("symbol") or "").upper()
                    if sym not in want or sym in found:
                        continue
                    try:
                        n = int(row.get("noOfEsts") or 0) or None
                    except ValueError:
                        n = None
                    found[sym] = Event(
                        ticker=sym,
                        date=d.isoformat(),
                        when=TIME_LABEL.get(row.get("time"), row.get("time")),
                        eps_forecast=row.get("epsForecast") or None,
                        n_estimates=n,
                        fiscal_quarter=row.get("fiscalQuarterEnding") or None,
                        last_year_date=row.get("lastYearRptDt") or None,
                        source="confirmed",
                        days_away=(d - date.today()).days,
                    )
                if len(found) == len(want):
                    break
            d += timedelta(days=1)
        return found

    def merge(self, tickers: set[str], derived_path: str = "calendar.json") -> list[Event]:
        """Confirmed wins. Derived fills the gap beyond the confirmation
        horizon, and says so."""
        confirmed = self.scan(tickers)
        out = list(confirmed.values())

        derived = []
        p = Path(derived_path)
        if p.exists():
            derived = json.loads(p.read_text())
        for row in derived:
            t = row.get("ticker")
            if not t or t in confirmed:
                continue
            if not row.get("next_earnings_est"):
                continue
            out.append(Event(
                ticker=t,
                date=row["next_earnings_est"],
                source="derived",
                days_away=row.get("days_to_earnings"),
                note=row.get("note") or "projected from past item 2.02 cadence",
            ))
        out.sort(key=lambda e: (e.days_away if e.days_away is not None else 9999))
        return out


UNIVERSE = {
    "NVDA", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "AMD", "TSM", "MU", "TSLA",
    "CRWV", "VRT", "SMCI", "ARM", "MRVL", "ANET", "CEG", "NBIS", "ALAB", "CLS",
    "ONON", "DECK", "LULU", "BIRK", "CROX", "ANF", "NKE", "GAP", "AS", "URBN",
    "SPCX", "ANT", "HOOD", "COIN",
}


def main() -> int:
    c = Confirmed()
    rows = c.merge(UNIVERSE)
    nconf = sum(1 for r in rows if r.source == "confirmed")
    print(f"{nconf} confirmed, {len(rows) - nconf} still derived "
          f"(nothing scheduled inside {HORIZON_DAYS} days)\n")
    for r in rows[:22]:
        print(" ", r)
    Path("calendar_confirmed.json").write_text(
        json.dumps([r.as_dict() for r in rows], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
