"""
Phase screening. Step 7 of the pipeline, and the one built last on purpose --
it feels like the fun part and it is the least differentiating thing here.

Everything below is computed from price. There is no opinion in it: a name is
"leading" because its relative strength, its moving averages and its distance
from its own 52-week high all agree, not because anything judged it.

The four buckets and what has to be true for each:

  leading        beating the benchmark over 3 months, above the 200-day,
                 and within 15% of its own 52-week high
  breaking down  losing to the benchmark over 3 months, below the 200-day,
                 and within 25% of its own 52-week low
  recovering     still losing over 6 months but winning over 1 month, and back
                 above the 50-day -- the turn, before it shows up in the trend
  lagging        losing to the benchmark, below the 200-day, but at neither
                 extreme
  neutral        none of the above agree

Grouping is by YOUR tier (A/B/C/D), not by GICS sector. Tier A is "already
exposed via NQ", so tier-level relative strength tells you something a sector
breakdown would not: whether the thing you already carry is leading or bleeding.

Usage:
    from screen import Screen
    s = Screen()
    rows = s.run({"NVDA": "A", "GAP": "C", ...})
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, asdict
from pathlib import Path

from prices import Prices

BENCHMARK = "QQQ"
NEAR_HIGH = 0.15        # within 15% of the 52-week high counts as "at highs"
NEAR_LOW = 0.25         # within 25% of the 52-week low counts as "at lows"


@dataclass
class Row:
    ticker: str
    tier: str
    close: float | None = None
    rs_1m: float | None = None       # excess return vs benchmark, %
    rs_3m: float | None = None
    rs_6m: float | None = None
    from_high: float | None = None   # % below the 52-week high (negative)
    from_low: float | None = None    # % above the 52-week low (positive)
    above_50: bool | None = None
    above_200: bool | None = None
    vol_20: float | None = None      # daily stdev %, last 20 sessions
    vol_60: float | None = None
    phase: str = "unknown"
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _ret(bars: list[dict], sessions: int) -> float | None:
    if len(bars) < sessions + 1:
        return None
    return bars[-1]["close"] / bars[-1 - sessions]["close"] - 1


def _stdev(bars: list[dict], sessions: int) -> float | None:
    import statistics
    if len(bars) < sessions + 1:
        return None
    rets = [
        bars[i]["close"] / bars[i - 1]["close"] - 1
        for i in range(len(bars) - sessions, len(bars))
    ]
    return statistics.pstdev(rets) if len(rets) > 1 else None


def _ma(bars: list[dict], sessions: int) -> float | None:
    if len(bars) < sessions:
        return None
    return sum(b["close"] for b in bars[-sessions:]) / sessions


class Screen:
    def __init__(self, prices: Prices | None = None, benchmark: str = BENCHMARK):
        self.p = prices or Prices()
        self.benchmark = benchmark

    def row(self, ticker: str, tier: str) -> Row:
        r = Row(ticker=ticker, tier=tier)
        try:
            bars = self.p.bars(ticker)
            bench = self.p.bars(self.benchmark)
        except Exception as e:
            r.note = f"no price data ({e})"
            return r
        # Record the last price even when there is too little history to
        # classify -- it is a true fact and the row looks broken without it.
        if bars:
            r.close = round(bars[-1]["close"], 2)
        if len(bars) < 60:
            r.note = f"only {len(bars)} sessions"
            return r

        for label, sessions in (("rs_1m", 21), ("rs_3m", 63), ("rs_6m", 126)):
            a, b = _ret(bars, sessions), _ret(bench, sessions)
            if a is not None and b is not None:
                setattr(r, label, round((a - b) * 100, 1))

        window = bars[-252:] if len(bars) >= 252 else bars
        hi = max(b["close"] for b in window)
        lo = min(b["close"] for b in window)
        r.from_high = round((bars[-1]["close"] / hi - 1) * 100, 1)
        r.from_low = round((bars[-1]["close"] / lo - 1) * 100, 1)

        ma50, ma200 = _ma(bars, 50), _ma(bars, 200)
        r.above_50 = None if ma50 is None else bars[-1]["close"] > ma50
        r.above_200 = None if ma200 is None else bars[-1]["close"] > ma200

        v20, v60 = _stdev(bars, 20), _stdev(bars, 60)
        r.vol_20 = None if v20 is None else round(v20 * 100, 2)
        r.vol_60 = None if v60 is None else round(v60 * 100, 2)

        r.phase = self._classify(r)
        return r

    @staticmethod
    def _classify(r: Row) -> str:
        if r.rs_3m is None or r.above_200 is None:
            return "unknown"
        near_high = r.from_high is not None and r.from_high >= -NEAR_HIGH * 100
        near_low = r.from_low is not None and r.from_low <= NEAR_LOW * 100

        if r.rs_3m > 0 and r.above_200 and near_high:
            return "leading"
        if r.rs_3m < 0 and not r.above_200 and near_low:
            return "breaking down"
        if (
            r.rs_6m is not None and r.rs_6m < 0
            and r.rs_1m is not None and r.rs_1m > 0
            and r.above_50
        ):
            return "recovering"
        if r.rs_3m < 0 and not r.above_200:
            return "lagging"
        return "neutral"

    def run(self, universe: dict[str, str]) -> list[Row]:
        rows = [self.row(t, tier) for t, tier in universe.items()]
        order = {"leading": 0, "recovering": 1, "neutral": 2,
                 "lagging": 3, "breaking down": 4, "unknown": 5}
        rows.sort(key=lambda r: (order.get(r.phase, 9), -(r.rs_3m or -999)))
        return rows

    def by_tier(self, rows: list[Row]) -> dict[str, dict]:
        """Tier-level relative strength: is the group you already carry leading
        or bleeding? Median, not mean -- one 30% name shouldn't carry a tier."""
        import statistics
        out: dict[str, dict] = {}
        for tier in sorted({r.tier for r in rows}):
            group = [r for r in rows if r.tier == tier and r.rs_3m is not None]
            if not group:
                continue
            out[tier] = {
                "names": len(group),
                "median_rs_3m": round(statistics.median(r.rs_3m for r in group), 1),
                "median_from_high": round(
                    statistics.median(r.from_high for r in group if r.from_high is not None), 1
                ),
                "leading": sum(1 for r in group if r.phase == "leading"),
                "breaking_down": sum(1 for r in group if r.phase == "breaking down"),
            }
        return out


UNIVERSE = {
    **{t: "A" for t in ["NVDA", "MSFT", "AMZN", "GOOGL", "META", "AVGO", "AMD",
                        "TSM", "MU", "TSLA"]},
    **{t: "B" for t in ["CRWV", "VRT", "SMCI", "ARM", "MRVL", "ANET", "CEG",
                        "NBIS", "ALAB", "CLS"]},
    **{t: "C" for t in ["ONON", "DECK", "LULU", "BIRK", "CROX", "ANF", "NKE",
                        "GAP", "AS", "URBN"]},
    **{t: "D" for t in ["SPCX", "ANT", "HOOD", "COIN"]},
}


def main() -> int:
    s = Screen()
    rows = s.run(UNIVERSE)
    print(f"{'tkr':6} {'tier':4} {'phase':13} {'1m':>7} {'3m':>7} {'6m':>7} "
          f"{'fr hi':>7} {'fr lo':>7}  ma50 ma200")
    for r in rows:
        if r.note:
            print(f"{r.ticker:6} {r.tier:4} {r.note}")
            continue
        f = lambda v: f"{v:+7.1f}" if v is not None else "      ."
        print(f"{r.ticker:6} {r.tier:4} {r.phase:13} {f(r.rs_1m)} {f(r.rs_3m)} "
              f"{f(r.rs_6m)} {f(r.from_high)} {f(r.from_low)}  "
              f"{'Y' if r.above_50 else 'n':4} {'Y' if r.above_200 else 'n'}")
    print("\nby tier (median 3m relative strength):")
    for tier, v in s.by_tier(rows).items():
        print(f"  {tier}  n={v['names']:2}  rs_3m {v['median_rs_3m']:+6.1f}%  "
              f"from high {v['median_from_high']:+6.1f}%  "
              f"leading {v['leading']}  breaking down {v['breaking_down']}")
    Path("screen.json").write_text(json.dumps([r.as_dict() for r in rows], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
