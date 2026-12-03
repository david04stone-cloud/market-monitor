"""
The diff and the daily page. Steps 7 + 8 of the pipeline.

Three rules from the build plan are enforced here rather than remembered:

  1. No output without a delta. An empty run writes no file and says so. A page
     that arrives every day whether or not anything happened gets skimmed, then
     skipped, and then the whole system is dead.
  2. What the filter threw out is kept. Discards go to their own file, so you
     can audit whether the filter is strict or just broken.
  3. Every source has a heartbeat. Silence looks exactly like "nothing
     happened", so a source that has not delivered inside its expected window
     is reported at the top of the page as a fault, not as quiet.

Each surfaced item renders as a half-filled thesis. Two of its fields --
exposure and what the market already thinks -- stay blank until the impact map
(your universe list) and a price source exist. They are rendered as open slots
on purpose: a blank you can see is better than a field you forgot you wanted.

Usage:
    from brief import Brief
    b = Brief(user_agent="David <you@example.com>", watchlist={...})
    print(b.run())

    python brief.py "David <you@example.com>"
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from edgar_8k import Feed, TIER_RANK

BRIEFS = Path("briefs")
STATE = Path("brief_state.json")

# How long a source may stay silent before silence is treated as a fault.
# 8-K filings stop over weekends and holidays, so the window is generous.
HEARTBEAT_HOURS = {"edgar_8k": 96}


@dataclass
class Result:
    rendered: str
    path: Path | None
    kept: int
    discarded: int
    faults: list[str]

    def __str__(self) -> str:
        return self.rendered


class Brief:
    def __init__(self, user_agent: str, watchlist: set[str], matcher=None,
                 min_tier: str = "medium"):
        self.ua = user_agent
        self.watchlist = watchlist
        self.min_tier = min_tier
        BRIEFS.mkdir(exist_ok=True)
        self.state = json.loads(STATE.read_text()) if STATE.exists() else {}
        if matcher is None:
            try:
                from entity_match import Matcher
                matcher = Matcher(user_agent=user_agent)
            except Exception:
                matcher = None
        self.matcher = matcher
        try:
            from prices import Prices
            self.prices = Prices()
        except Exception:
            self.prices = None      # system still runs, step 6 just goes dark

    # ---------- heartbeat ----------

    def _note_delivery(self, source: str) -> None:
        self.state.setdefault("last_delivery", {})[source] = _now()

    def _faults(self) -> list[str]:
        out = []
        for source, hours in HEARTBEAT_HOURS.items():
            last = self.state.get("last_delivery", {}).get(source)
            if last is None:
                # No baseline yet. A fault means "it used to work and now
                # doesn't", so the first run seeds the clock instead of crying
                # wolf. From the next run on, silence is a real fault.
                self._note_delivery(source)
                continue
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(last)) / timedelta(hours=1)
            if age > hours:
                out.append(
                    f"`{source}` has delivered nothing for {age:.0f}h "
                    f"(expected inside {hours}h). Check the source before trusting a quiet page."
                )
        return out

    # ---------- run ----------

    def run(self, when: str | date | None = None) -> Result:
        d = _as_date(when)
        feed = Feed(
            user_agent=self.ua,
            watchlist=self.watchlist,
            matcher=self.matcher,
            min_tier=self.min_tier,
        )

        kept, discarded = [], []
        floor = TIER_RANK[self.min_tier]
        for rec in feed.day(d, include_routine=True):
            # Step 6: measure whether the price has already reacted. An event
            # that is over goes to the discard list WITH its numbers, not into
            # the bin -- so the filter stays auditable.
            rec.reaction = None
            if self.prices and rec.ticker:
                try:
                    rec.reaction = self.prices.reaction(rec.ticker, rec.filed)
                except Exception as e:                  # never let prices kill a run
                    rec.reaction = None
                    rec.price_error = str(e)
            below_tier = TIER_RANK[rec.tier] < floor
            already_priced = bool(rec.reaction and rec.reaction.reacted)
            (discarded if (below_tier or already_priced) else kept).append(rec)

        if kept or discarded:
            self._note_delivery("edgar_8k")
        faults = self._faults()

        # Rule 1: no delta, no page.
        if not kept and not faults:
            self._save_state(d)
            msg = f"{d}: nothing changed. No page written."
            if discarded:
                dp = self._write_discards(d, discarded)
                msg += f" {len(discarded)} filtered — see {dp}."
            return Result(msg, None, 0, len(discarded), [])

        body = self._render(d, kept, discarded, faults)
        path = BRIEFS / f"{d}.md"
        path.write_text(body)
        if discarded:
            self._write_discards(d, discarded)
        self._save_state(d)
        return Result(body, path, len(kept), len(discarded), faults)

    def _save_state(self, d: date) -> None:
        self.state["last_run"] = _now()
        self.state["last_run_date"] = str(d)
        STATE.write_text(json.dumps(self.state, indent=2))

    def _write_discards(self, d: date, discarded: list) -> Path:
        # Rule 2: the thrown-away list stays reviewable.
        lines = [
            f"# Filtered out — {d}",
            "",
            f"{len(discarded)} filing{'s' if len(discarded) != 1 else ''} dropped — "
            f"either below `{self.min_tier}` or already priced in. "
            "Read this when you suspect the filter is dropping things it shouldn't.",
            "",
            "| Ticker | Items | Why it was dropped | What it was |",
            "| --- | --- | --- | --- |",
        ]
        for r in discarded:
            why = ("price already reacted — " + _priced(r)
                   if getattr(r, "reaction", None) and r.reaction.reacted
                   else f"below `{self.min_tier}` ({r.tier})")
            lines.append(
                f"| {r.ticker or '—'} | {','.join(r.items) or '—'} "
                f"| {why} | {'; '.join(r.item_titles) or '—'} |"
            )
        p = BRIEFS / f"{d}.discarded.md"
        p.write_text("\n".join(lines) + "\n")
        return p

    # ---------- render ----------

    def _render(self, d: date, kept: list, discarded: list, faults: list[str]) -> str:
        L = [f"# Position brief — {d}", ""]

        if faults:
            L += ["## ⚠ Source faults", ""]
            L += [f"- {f}" for f in faults]
            L += [""]

        if not kept:
            L += ["No filings above threshold.", ""]
        else:
            order = {"high": 0, "medium": 1, "routine": 2, "unknown": 3}
            for r in sorted(kept, key=lambda x: order.get(x.tier, 9)):
                name = r.ticker or f"CIK {r.cik}"
                L += [
                    f"## {name} — {r.tier}",
                    "",
                    f"**What happened** — {'; '.join(r.item_titles) or 'items not parsed'}  ",
                    f"Items {', '.join(r.items) or '—'} · {r.form} filed {r.filed} · "
                    f"[filing]({r.url})",
                    "",
                    "**Who's exposed** — _needs the impact map (universe list)_  ",
                    f"**What's already priced in** — {_priced(r)}  ",
                    "**Next on the calendar** — _needs the calendar layer_",
                    "",
                ]

        L += ["---", ""]
        note = f"{len(kept)} above `{self.min_tier}`"
        if discarded:
            note += f" · {len(discarded)} filtered (see `{d}.discarded.md`)"
        L += [note, ""]
        return "\n".join(L)


def _priced(r) -> str:
    """One line on what the market already did with this, or why we can't tell."""
    rx = getattr(r, "reaction", None)
    if rx is None:
        err = getattr(r, "price_error", None)
        return f"_no price read ({err})_" if err else "_no price read_"
    if rx.z is None:
        return f"_no price read ({rx.note})_"
    moved = "already moved" if rx.reacted else "not yet moved"
    return (f"{moved} — {rx.excess_pct:+.1f}% vs {rx.ticker}'s own "
            f"{rx.sigma_pct:.1f}% daily normal (z {rx.z:+.1f}) on {rx.session}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_date(when) -> date:
    if isinstance(when, date):
        return when
    if when:
        return datetime.strptime(when, "%Y-%m-%d").date()
    return date.today() - timedelta(days=1)


def main(ua: str) -> int:
    # Stand-in universe until your list lands. Verified CIKs.
    watch = {
        "0001045810",  # NVDA
        "0001318605",  # TSLA
        "0000002488",  # AMD
        "0000723125",  # MU
        "0000050863",  # INTC
        "0001730168",  # AVGO
        "0000039911",  # GAP
        "0000910521",  # DECK
        "0001858985",  # ONON
        "0001769628",  # CRWV
    }
    b = Brief(user_agent=ua, watchlist=watch)
    d = date.today()
    for _ in range(14):
        d -= timedelta(days=1)
        r = b.run(d)
        if r.kept or r.faults:
            print(r.rendered)
            print(f"wrote {r.path}")
            return 0
        print(r.rendered)          # the one-line "nothing changed" form
    print("\nno filings above threshold for those names in the last 14 days.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "brief test <you@example.com>"))
