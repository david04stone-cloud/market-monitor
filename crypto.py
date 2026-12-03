"""
Crypto layer. Separate pipeline, shared ledger and page -- nothing else.

There are no filings here, so the entire text half of the system has nothing to
read. What replaces it:

  funding rate      what longs pay shorts, hourly. Annualised, this is the
                    crowding read -- the closest crypto equivalent of "what is
                    already priced in". Heavily positive funding means longs are
                    paying through the nose to stay long, which is a crowded
                    trade, not a strong one.
  open interest     size of the open position stack, in notional. Rising OI with
                    rising price is new money; rising OI with falling price is
                    trapped money.
  premium           perp mark against the oracle (spot) price. Persistent
                    premium is leverage demand.
  excess vs BTC     an alt up 5% on a day BTC is up 6% did nothing. Same
                    benchmark logic as the equity side, with BTC as the beta.

Source is Hyperliquid's public info endpoint: free, no key, POST. Binance's
futures API is geo-blocked from most US infrastructure, so it is not an option
here even though it is the usual reference.

Usage:
    from crypto import Crypto
    c = Crypto()
    for row in c.run(["BTC", "ETH", "SOL", "HYPE"]):
        print(row)
"""

from __future__ import annotations

import json
import sys
import urllib.request
from dataclasses import dataclass, asdict
from pathlib import Path

from prices import Prices

HL_INFO = "https://api.hyperliquid.xyz/info"
HOURS_PER_YEAR = 24 * 365

# Yahoo's symbol for each coin, for daily bars. HYPE collides with an equity
# ticker, hence the suffixed form.
YF = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD", "HYPE": "HYPE32196-USD"}

# Annualised funding beyond which the trade is crowded rather than strong.
CROWDED_LONG = 25.0      # % per year
CROWDED_SHORT = -10.0


@dataclass
class CryptoRow:
    asset: str
    mark: float | None = None
    prev_day: float | None = None
    day_pct: float | None = None
    excess_vs_btc_pct: float | None = None
    funding_hourly: float | None = None
    funding_annual_pct: float | None = None
    oi_base: float | None = None
    oi_notional_usd: float | None = None
    premium_bps: float | None = None
    day_volume_usd: float | None = None
    crowding: str = "unknown"
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        if self.mark is None:
            return f"{self.asset:5} no data ({self.note})"
        ex = f"{self.excess_vs_btc_pct:+6.1f}%" if self.excess_vs_btc_pct is not None else "      ."
        return (
            f"{self.asset:5} {self.mark:>11,.2f}  24h {self.day_pct:+6.1f}%  "
            f"vs BTC {ex}  funding {self.funding_annual_pct:+7.1f}%/yr  "
            f"OI ${self.oi_notional_usd/1e6:8,.0f}m  prem {self.premium_bps:+6.1f}bp  "
            f"{self.crowding}"
        )


class Crypto:
    def __init__(self, prices: Prices | None = None):
        self.p = prices or Prices()
        self._snap: dict | None = None

    # ---------- source (swap here) ----------

    def _hyperliquid(self) -> dict[str, dict]:
        if self._snap is not None:
            return self._snap
        body = json.dumps({"type": "metaAndAssetCtxs"}).encode()
        req = urllib.request.Request(
            HL_INFO,
            data=body,
            headers={"Content-Type": "application/json", "User-Agent": "crypto layer"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            meta, ctxs = json.loads(r.read())
        out = {}
        for asset, ctx in zip(meta["universe"], ctxs):
            if asset.get("isDelisted"):
                continue
            out[asset["name"]] = ctx
        self._snap = out
        return out

    # ---------- rows ----------

    def row(self, asset: str) -> CryptoRow:
        r = CryptoRow(asset=asset)
        try:
            snap = self._hyperliquid()
        except Exception as e:
            r.note = f"hyperliquid unreachable ({e})"
            return r
        ctx = snap.get(asset)
        if ctx is None:
            r.note = "not listed on the venue"
            return r

        f = lambda k: float(ctx[k]) if ctx.get(k) not in (None, "") else None
        r.mark = f("markPx")
        r.prev_day = f("prevDayPx")
        if r.mark and r.prev_day:
            r.day_pct = round((r.mark / r.prev_day - 1) * 100, 2)
        r.funding_hourly = f("funding")
        if r.funding_hourly is not None:
            r.funding_annual_pct = round(r.funding_hourly * HOURS_PER_YEAR * 100, 2)
        r.oi_base = f("openInterest")
        if r.oi_base and r.mark:
            r.oi_notional_usd = round(r.oi_base * r.mark, 2)
        prem = f("premium")
        if prem is not None:
            r.premium_bps = round(prem * 10_000, 2)
        r.day_volume_usd = f("dayNtlVlm")

        # Excess against BTC. BTC is its own benchmark, so by definition zero --
        # report it as None rather than a misleading 0.0.
        if asset != "BTC":
            btc = snap.get("BTC")
            if btc and r.day_pct is not None:
                btc_day = (float(btc["markPx"]) / float(btc["prevDayPx"]) - 1) * 100
                r.excess_vs_btc_pct = round(r.day_pct - btc_day, 2)

        if r.funding_annual_pct is not None:
            if r.funding_annual_pct >= CROWDED_LONG:
                r.crowding = "crowded long"
            elif r.funding_annual_pct <= CROWDED_SHORT:
                r.crowding = "crowded short"
            else:
                r.crowding = "neutral"
        return r

    def run(self, assets: list[str]) -> list[CryptoRow]:
        return [self.row(a) for a in assets]

    # ---------- the same reaction math as the equity side ----------

    def reaction(self, asset: str, event_date: str):
        """Excess move against BTC, in units of the asset's own normal. For BTC
        itself the benchmark is QQQ, which is the honest comparison when the
        question is whether a move was crypto-specific or risk-wide."""
        sym = YF.get(asset)
        if not sym:
            return None
        bench = "QQQ" if asset == "BTC" else YF["BTC"]
        p = Prices(benchmark=bench)
        return p.reaction(sym, event_date)


def main() -> int:
    c = Crypto()
    assets = ["BTC", "ETH", "SOL", "HYPE"]
    rows = c.run(assets)
    print("live snapshot — Hyperliquid\n")
    for r in rows:
        print(" ", r)

    print("\nfunding read: positive means longs pay shorts.")
    print("high positive funding in a falling market is crowded longs, not conviction.\n")

    print("daily-bar reaction, today:")
    from datetime import date
    for a in assets:
        rx = c.reaction(a, date.today().isoformat())
        print(f"  {a:5} {rx if rx else 'no bars'}")

    Path("crypto.json").write_text(json.dumps([r.as_dict() for r in rows], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
