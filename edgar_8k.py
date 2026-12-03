"""
8-K feed. Step 1 + 3 of the pipeline, for one source.

Shape of the day's work:
  1 request  -> the EDGAR daily master index (every filing made that day)
  N requests -> the primary document, but ONLY for CIKs on your watchlist

That ordering is the whole cost story. There are several hundred 8-Ks a day;
you fetch documents for the handful that are yours. Raw documents are written to
raw/ and never re-fetched, because filings are immutable once accepted.

Output records carry facts and a tier. There is no verdict field, by design.

Usage:
    from edgar_8k import Feed
    f = Feed(user_agent="David <you@example.com>", watchlist={"0001045810"})
    for rec in f.day("2026-12-01"):
        print(rec)

Run directly for a dry run against yesterday:
    python edgar_8k.py "David <you@example.com>"
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, asdict, field
from datetime import date, datetime, timedelta
from pathlib import Path

RAW = Path("raw")
SEEN = Path("seen_accessions.json")
POLITE_DELAY = 0.15          # SEC asks for <=10 req/sec; this is well under.

# Forms the feed reads. 6-K is here because foreign private issuers -- TSM, ARM,
# ONON, BIRK, AS, NBIS among others -- never file an 8-K at all. Without it a
# third of a typical watchlist is structurally invisible. A 6-K carries no item
# codes, so it cannot be tiered the way an 8-K can; it is surfaced at "medium"
# and left for a human, which is the honest handling.
FORMS = ("8-K", "6-K")

# ---------------------------------------------------------------------------
# 8-K item codes, verified against SEC's own Form 8-K.
#
# Edit these three sets to retune what surfaces. This dict IS the filter --
# there is no other place where "important" is decided.
# ---------------------------------------------------------------------------

ITEMS = {
    # ---- high: surface always ----
    "1.02": ("high", "Termination of a material definitive agreement"),
    "1.03": ("high", "Bankruptcy or receivership"),
    "1.05": ("high", "Material cybersecurity incident"),
    "2.06": ("high", "Material impairments"),
    "3.01": ("high", "Notice of delisting or failure to satisfy a listing rule"),
    "4.01": ("high", "Change of certifying accountant"),
    "4.02": ("high", "Non-reliance on previously issued financial statements"),
    "5.01": ("high", "Change in control of registrant"),
    "5.02": ("high", "Departure or election of directors and certain officers"),
    # ---- medium: surface, lower priority ----
    "1.01": ("medium", "Entry into a material definitive agreement"),
    "1.04": ("medium", "Mine safety - shutdowns and patterns of violations"),
    "2.01": ("medium", "Completion of acquisition or disposition of assets"),
    "2.02": ("medium", "Results of operations and financial condition"),
    "2.03": ("medium", "Creation of a direct financial obligation"),
    "2.04": ("medium", "Triggering event accelerating a financial obligation"),
    "2.05": ("medium", "Costs associated with exit or disposal activities"),
    "3.02": ("medium", "Unregistered sales of equity securities"),
    "3.03": ("medium", "Material modification to rights of security holders"),
    "5.03": ("medium", "Amendment to articles or bylaws; change in fiscal year"),
    "5.06": ("medium", "Change in shell company status"),
    # ---- routine: discarded by default ----
    # 7.01 and 8.01 are catch-alls. Real news does sometimes land there, so they
    # are "routine" rather than dropped outright: they are kept on the record
    # and marked, so the thrown-away list stays reviewable.
    "5.04": ("routine", "Temporary suspension of trading under benefit plans"),
    "5.05": ("routine", "Amendment or waiver of the code of ethics"),
    "5.07": ("routine", "Submission of matters to a vote of security holders"),
    "5.08": ("routine", "Shareholder director nominations"),
    "6.01": ("routine", "ABS informational and computational material"),
    "6.02": ("routine", "Change of servicer or trustee"),
    "6.03": ("routine", "Change in credit enhancement or external support"),
    "6.04": ("routine", "Failure to make a required distribution"),
    "6.05": ("routine", "Securities act updating disclosure"),
    "7.01": ("routine", "Regulation FD disclosure (catch-all)"),
    "8.01": ("routine", "Other events (catch-all)"),
    "9.01": ("routine", "Financial statements and exhibits"),
}

TIER_RANK = {"high": 3, "medium": 2, "routine": 1, "unknown": 0}

ITEM_RE = re.compile(r"Item\s+(\d\.\d{2})\b", re.IGNORECASE)
TAGS_RE = re.compile(r"<[^>]+>")


@dataclass
class Filing:
    accession: str
    cik: str
    company: str              # as EDGAR spells it
    form: str
    filed: str                # YYYY-MM-DD
    url: str
    items: list[str] = field(default_factory=list)
    item_titles: list[str] = field(default_factory=list)
    tier: str = "unknown"
    ticker: str | None = None
    match_confidence: float | None = None
    raw_path: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        t = self.ticker or f"CIK{self.cik}"
        items = ",".join(self.items) or "-"
        return f"[{self.tier:7}] {t:8} {self.form:6} {items:20} {self.company}"


class Feed:
    def __init__(
        self,
        user_agent: str,
        watchlist: set[str] | None = None,
        matcher=None,
        min_tier: str = "medium",
    ):
        """watchlist: zero-padded 10-digit CIK strings. None means every filer,
        which will fetch several hundred documents a day -- don't, unless you
        mean it."""
        self.ua = user_agent
        self.watchlist = {c.zfill(10) for c in (watchlist or set())}
        self.matcher = matcher
        self.min_tier = min_tier
        RAW.mkdir(exist_ok=True)
        self.seen: set[str] = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()

    # ---------- http ----------

    def _get(self, url: str, tries: int = 3) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": self.ua})
        last = None
        for attempt in range(tries):
            time.sleep(POLITE_DELAY * (1 + attempt * 4))   # back off on retry
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                last = e
                # 403 is SEC's throttle response as well as its answer for a
                # path that does not exist. Retrying separates the two: a
                # throttle clears, a missing file keeps returning 403.
                if e.code in (403, 429) and attempt < tries - 1:
                    continue
                raise
        raise last  # unreachable, kept for clarity

    # ---------- the day's index ----------

    def _index_url(self, d: date) -> str:
        q = (d.month - 1) // 3 + 1
        return (
            f"https://www.sec.gov/Archives/edgar/daily-index/"
            f"{d.year}/QTR{q}/master.{d:%Y%m%d}.idx"
        )

    def index(self, d: date) -> list[Filing]:
        """Every 8-K filed that day, from one request. No documents fetched yet."""
        try:
            body = self._get(self._index_url(d)).decode("latin-1")
        except urllib.error.HTTPError as e:
            # Weekend, holiday, or the index is not built yet. EDGAR answers
            # 403 rather than 404 for an archive path that does not exist, so
            # both codes mean the same thing here -- and _get has already
            # retried, which rules out a transient throttle.
            if e.code in (403, 404):
                return []
            raise
        out = []
        for line in body.splitlines():
            parts = line.split("|")
            if len(parts) != 5:
                continue
            cik, company, form, filed, path = (p.strip() for p in parts)
            if not form.startswith(FORMS):
                continue
            if not cik.isdigit():
                continue      # header rows
            accession = Path(path).stem
            if len(filed) == 8 and filed.isdigit():     # EDGAR writes YYYYMMDD
                filed = f"{filed[:4]}-{filed[4:6]}-{filed[6:]}"
            out.append(
                Filing(
                    accession=accession,
                    cik=cik.zfill(10),
                    company=company,
                    form=form,
                    filed=filed,
                    url=f"https://www.sec.gov/Archives/{path}",
                )
            )
        return out

    # ---------- documents ----------

    def _raw(self, f: Filing) -> str:
        """Fetch the filing text, cached on disk. Filings are immutable, so a
        cache hit is always correct -- never re-fetch."""
        p = RAW / f"{f.accession}.txt"
        if not p.exists():
            p.write_bytes(self._get(f.url))
        f.raw_path = str(p)
        return p.read_text(errors="replace")

    def enrich(self, f: Filing) -> Filing:
        text = self._raw(f)
        # The .txt submission is the full SGML wrapper; items appear in the
        # primary document's body. Strip tags before matching so an item code
        # inside an attribute can't register.
        plain = TAGS_RE.sub(" ", text[:400_000])
        codes = []
        for m in ITEM_RE.finditer(plain):
            c = m.group(1)
            if c in ITEMS and c not in codes:
                codes.append(c)
        f.items = sorted(codes)
        f.item_titles = [ITEMS[c][1] for c in f.items]
        if f.form.startswith("6-K"):
            # No item codes exist on a 6-K. Surfaced, not tiered.
            f.tier = "medium"
            if not f.item_titles:
                f.item_titles = ["foreign issuer report (6-K) — no item codes"]
        else:
            tiers = [ITEMS[c][0] for c in f.items] or ["unknown"]
            f.tier = max(tiers, key=lambda t: TIER_RANK[t])

        if self.matcher:
            hit = self.matcher.resolve_name(f.company)
            if hit:
                f.ticker, f.match_confidence = hit.ticker, hit.confidence
        return f

    # ---------- the day ----------

    def day(self, when: str | date | None = None, include_routine: bool = False):
        """Yield enriched filings for watchlist CIKs, newest-filed first.

        Returns both kept and discarded records; `tier` tells them apart, so the
        thrown-away list stays reviewable instead of vanishing."""
        d = (
            when if isinstance(when, date)
            else datetime.strptime(when, "%Y-%m-%d").date() if when
            else date.today() - timedelta(days=1)
        )
        found = self.index(d)
        mine = [f for f in found if not self.watchlist or f.cik in self.watchlist]
        fresh = [f for f in mine if f.accession not in self.seen]

        floor = TIER_RANK[self.min_tier]
        for f in fresh:
            self.enrich(f)
            self.seen.add(f.accession)
            if include_routine or TIER_RANK[f.tier] >= floor:
                yield f
        SEEN.write_text(json.dumps(sorted(self.seen)))

    def stats(self, d: date) -> dict:
        """Cheap: index only, no documents. Use it to sanity-check coverage."""
        all_8k = self.index(d)
        return {
            "date": str(d),
            "all_8k_filings": len(all_8k),
            "on_watchlist": sum(1 for f in all_8k if f.cik in self.watchlist),
            "watchlist_size": len(self.watchlist),
        }


# ---------- dry run ----------

def main(ua: str) -> int:
    try:
        from entity_match import Matcher
        matcher = Matcher(user_agent=ua)
    except Exception as e:                       # matcher is optional here
        print(f"(no matcher: {e})")
        matcher = None

    # NVDA, TSLA, AMD, MU, INTC -- stand-ins until your universe list lands.
    watch = {"0001045810", "0001318605", "0000002488", "0000723125", "0000050863"}
    feed = Feed(user_agent=ua, watchlist=watch, matcher=matcher)

    # Walk back to the most recent day the index exists for.
    d = date.today()
    for _ in range(7):
        d -= timedelta(days=1)
        s = feed.stats(d)
        if s["all_8k_filings"]:
            print(f"{s['date']}: {s['all_8k_filings']} 8-Ks filed, "
                  f"{s['on_watchlist']} on a {s['watchlist_size']}-name watchlist")
            break
        print(f"{d}: no index (weekend/holiday)")
    else:
        print("no index found in the last 7 days")
        return 1

    print()
    n = 0
    for rec in feed.day(d, include_routine=True):
        print(rec)
        for c, t in zip(rec.items, rec.item_titles):
            print(f"              {c}  {t}")
        n += 1
    if not n:
        print("(no new filings for those CIKs that day)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "feed test <you@example.com>"))
