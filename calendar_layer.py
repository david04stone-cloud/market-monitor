"""
Calendar layer. Fills the third blank slot in the brief: what's next for a name.

Every date here is DERIVED, never confirmed. There is no free, keyless source of
confirmed forward earnings dates, so rather than pretend, each entry carries
`confirmed: False` and the method used. An estimated date you know is estimated
is useful; one you think is confirmed is a trap.

What it derives, and how:

  next earnings   from the filing dates of past 8-Ks carrying item 2.02
                  (results of operations). The median gap between the last few
                  gives the cadence; the last date plus that gap is the
                  estimate. Typically lands inside a few days.
  lockup expiry   first filing date in the company's EDGAR history plus 180
                  days. Only meaningful for a genuinely new registrant, so it
                  is reported only when that first filing is recent.
  last results    the most recent 2.02 date, which is what the estimate rests
                  on -- shown so you can see the basis.

One request per name against data.sec.gov/submissions, and that one payload
carries the 8-K items, so no filing documents are fetched at all.

Usage:
    from calendar_layer import Calendar
    c = Calendar(user_agent="David <you@example.com>")
    c.for_cik("0001045810", ticker="NVDA")
"""

from __future__ import annotations

import json
import statistics
import sys
import time
import urllib.request
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path

CACHE = Path("submissions")
LOCKUP_DAYS = 180
NEW_LISTING_DAYS = 400      # beyond this, a lockup date is ancient history
STALE_RESULTS_DAYS = 400    # a 2.02 older than this gives no usable cadence
SOON_DAYS = 14


@dataclass
class CalendarEntry:
    ticker: str | None
    cik: str
    last_results: str | None = None
    next_earnings_est: str | None = None
    earnings_cadence_days: int | None = None
    days_to_earnings: int | None = None
    first_filing: str | None = None
    lockup_expiry_est: str | None = None
    days_to_lockup: int | None = None
    confirmed: bool = False          # always False; nothing here is confirmed
    method: str = ""
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    @property
    def soon(self) -> list[str]:
        out = []
        if self.days_to_earnings is not None and 0 <= self.days_to_earnings <= SOON_DAYS:
            out.append(f"earnings ~{self.days_to_earnings}d")
        if self.days_to_lockup is not None and 0 <= self.days_to_lockup <= SOON_DAYS:
            out.append(f"lockup ~{self.days_to_lockup}d")
        return out

    def __str__(self) -> str:
        t = self.ticker or f"CIK{self.cik}"
        if self.note and self.next_earnings_est is None:
            return f"{t:6} {self.note}"
        e = self.next_earnings_est or "?"
        d = f"{self.days_to_earnings:+4}d" if self.days_to_earnings is not None else "   ?"
        lk = f"  lockup ~{self.lockup_expiry_est}" if self.lockup_expiry_est else ""
        flag = "  <<< " + ", ".join(self.soon) if self.soon else ""
        return (f"{t:6} last results {self.last_results or '?':10}  "
                f"next ~{e} ({d}, est){lk}{flag}")


class Calendar:
    def __init__(self, user_agent: str, cache_hours: int = 24):
        self.ua = user_agent
        self.cache_hours = cache_hours
        CACHE.mkdir(exist_ok=True)

    def _submissions(self, cik: str) -> dict:
        cik = cik.zfill(10)
        p = CACHE / f"CIK{cik}.json"
        if p.exists() and (time.time() - p.stat().st_mtime) < self.cache_hours * 3600:
            return json.loads(p.read_text())
        url = f"https://data.sec.gov/submissions/CIK{cik}.json"
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        time.sleep(0.15)
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
        p.write_text(json.dumps(data))
        return data

    def for_cik(self, cik: str, ticker: str | None = None) -> CalendarEntry:
        e = CalendarEntry(ticker=ticker, cik=cik.zfill(10))
        try:
            sub = self._submissions(cik)
        except Exception as exc:
            e.note = f"submissions unavailable ({exc})"
            return e

        recent = sub.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        items = recent.get("items", [""] * len(forms))
        if not forms:
            e.note = "no filings on record"
            return e

        # Earnings: 8-Ks carrying item 2.02, newest first in EDGAR's ordering.
        results = [
            d for f, d, it in zip(forms, dates, items)
            if f == "8-K" and "2.02" in (it or "")
        ]
        e.first_filing = min(dates)

        # Foreign private issuers report on 6-K / 20-F and never file an item
        # 2.02, so say that rather than "not found" -- the absence is structural,
        # not a data gap, and no cadence will ever appear.
        foreign = any(f in ("6-K", "20-F", "40-F") for f in forms)

        if len(results) >= 2:
            ds = sorted({datetime.strptime(d, "%Y-%m-%d").date() for d in results},
                        reverse=True)[:6]
            # A cadence built on a decade-old filing projects forward into a
            # date that looks right and means nothing. Require recency.
            if (date.today() - ds[0]).days > STALE_RESULTS_DAYS:
                e.last_results = ds[0].isoformat()
                e.note = (f"last item 2.02 was {e.last_results} — too old to project "
                          f"from; this filer likely reports results another way")
                return e
            gaps = [(ds[i] - ds[i + 1]).days for i in range(len(ds) - 1)]
            gaps = [g for g in gaps if 60 <= g <= 200]        # drop reissues/odd gaps
            if gaps:
                cadence = int(statistics.median(gaps))
                e.earnings_cadence_days = cadence
                e.last_results = ds[0].isoformat()
                nxt = ds[0] + timedelta(days=cadence)
                # If the estimate is already in the past, roll it forward.
                while nxt < date.today():
                    nxt += timedelta(days=cadence)
                e.next_earnings_est = nxt.isoformat()
                e.days_to_earnings = (nxt - date.today()).days
                e.method = f"median of {len(gaps)} gaps between item 2.02 filings"
            else:
                e.last_results = ds[0].isoformat()
                e.note = "2.02 history too irregular to project"
        elif results:
            e.last_results = results[0]
            e.note = "only one 2.02 filing on record — no cadence yet"
        elif foreign:
            e.note = "foreign private issuer — reports on 6-K/20-F, no item 2.02"
        else:
            e.note = "no item 2.02 filings found"

        # Lockup: only meaningful for a genuinely new registrant.
        first = datetime.strptime(e.first_filing, "%Y-%m-%d").date()
        if (date.today() - first).days <= NEW_LISTING_DAYS:
            lk = first + timedelta(days=LOCKUP_DAYS)
            e.lockup_expiry_est = lk.isoformat()
            e.days_to_lockup = (lk - date.today()).days
            e.method = (e.method + "; " if e.method else "") + \
                       f"lockup = first filing {e.first_filing} + {LOCKUP_DAYS}d"
        return e

    def run(self, universe: dict[str, str]) -> list[CalendarEntry]:
        """universe: {ticker: cik}"""
        rows = [self.for_cik(cik, ticker=t) for t, cik in universe.items()]
        rows.sort(key=lambda r: (r.days_to_earnings if r.days_to_earnings is not None else 9999))
        return rows


UNIVERSE = {
    "NVDA": "0001045810", "MSFT": "0000789019", "AMZN": "0001018724",
    "GOOGL": "0001652044", "META": "0001326801", "AVGO": "0001730168",
    "AMD": "0000002488", "TSM": "0001046179", "MU": "0000723125",
    "TSLA": "0001318605", "CRWV": "0001769628", "VRT": "0001674101",
    "SMCI": "0001375365", "ARM": "0001973239", "MRVL": "0001835632",
    "ANET": "0001596532", "CEG": "0001868275", "NBIS": "0001513845",
    "ALAB": "0001736297", "CLS": "0001030894", "ONON": "0001858985",
    "DECK": "0000910521", "LULU": "0001397187", "BIRK": "0001977102",
    "CROX": "0001334036", "ANF": "0001018840", "NKE": "0000320187",
    "GAP": "0000039911", "AS": "0001988894", "URBN": "0000912615",
    "SPCX": "0001181412", "ANT": "0002130357", "HOOD": "0001783879",
    "COIN": "0001679788",
}


def main(ua: str) -> int:
    c = Calendar(user_agent=ua)
    rows = c.run(UNIVERSE)
    print("derived calendar — every date is an estimate, nothing is confirmed\n")
    for r in rows:
        print(" ", r)
    soon = [r for r in rows if r.soon]
    print(f"\ninside {SOON_DAYS} days: {len(soon)}")
    for r in soon:
        print(f"  {r.ticker}: {', '.join(r.soon)}")
    Path("calendar.json").write_text(json.dumps([r.as_dict() for r in rows], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "calendar test <you@example.com>"))
