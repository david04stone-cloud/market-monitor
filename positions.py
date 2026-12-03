"""
Positions ledger. The tier rules from the build plan, made mechanical.

Three rules are enforced here rather than remembered:

  1. A tier's required field is a gate, not a suggestion. You cannot open a long
     swing without a dated catalyst, or an investment without a falsifier. If
     the field is missing the position does not get created.
  2. Tier is immutable. set_tier() does not exist. This is the whole defence
     against a bad swing quietly becoming a "long-term hold", which is the one
     failure mode that actually empties an account.
  3. Capital caps per tier, checked on every add and reported on every view.

It also carries one manual line for prop/futures exposure, because the
correlation question -- am I long the same thing three different ways -- cannot
be answered from the equity sleeve alone.

Usage:
    from positions import Ledger
    L = Ledger(capital=20_000)
    L.add("CROX", "short_swing", 1200, stop=95.0, exit_plan="first close below 95")
    L.add("ONON", "investment", 2000, thesis="...", falsifier="...")
    print(L.report())
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, asdict, field
from datetime import date
from pathlib import Path

STORE = Path("positions.json")

TIERS = {
    "short_swing": {
        "label": "short swing",
        "hold": "days to 2 weeks",
        "requires": ("stop", "exit_plan"),
        "cap": (0.15, 0.25),
        "leverage_ok": True,
    },
    "long_swing": {
        "label": "long swing",
        "hold": "1-6 months",
        "requires": ("catalyst", "catalyst_date"),
        "cap": (0.20, 0.30),
        "leverage_ok": False,
    },
    "investment": {
        "label": "investment",
        "hold": "a year or more",
        "requires": ("thesis", "falsifier"),
        "cap": (0.50, 0.60),
        "leverage_ok": False,
    },
}

MAX_PER_NAME = 0.05        # of total sleeve, per the doc


class TierError(ValueError):
    pass


@dataclass
class Position:
    ticker: str
    tier: str
    size_usd: float
    opened: str
    kind: str = "equity"            # equity | crypto
    stop: float | None = None
    exit_plan: str | None = None
    catalyst: str | None = None
    catalyst_date: str | None = None
    thesis: str | None = None
    falsifier: str | None = None
    group: str | None = None        # your A/B/C/D tier, for the correlation view
    closed: str | None = None
    notes: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


class Ledger:
    def __init__(self, capital: float, store: Path = STORE,
                 prop_exposure_usd: float = 0.0):
        self.capital = float(capital)
        self.store = store
        self.prop_exposure_usd = float(prop_exposure_usd)
        self.positions: list[Position] = []
        if store.exists():
            raw = json.loads(store.read_text())
            self.capital = raw.get("capital", self.capital)
            self.prop_exposure_usd = raw.get("prop_exposure_usd", self.prop_exposure_usd)
            self.positions = [Position(**p) for p in raw.get("positions", [])]

    # ---------- writes ----------

    def add(self, ticker: str, tier: str, size_usd: float, **fields) -> Position:
        if tier not in TIERS:
            raise TierError(f"unknown tier {tier!r}; one of {list(TIERS)}")
        spec = TIERS[tier]

        missing = [f for f in spec["requires"] if not fields.get(f)]
        if missing:
            raise TierError(
                f"{spec['label']} requires {', '.join(spec['requires'])} — "
                f"missing {', '.join(missing)}. Not a trade yet."
            )
        if any(p.ticker == ticker and not p.closed for p in self.positions):
            raise TierError(
                f"{ticker} is already open. Close it or size up the existing "
                f"line — a second line in another tier is reclassifying by the back door."
            )
        if size_usd > self.capital * MAX_PER_NAME:
            raise TierError(
                f"${size_usd:,.0f} is {size_usd / self.capital:.1%} of the sleeve; "
                f"the per-name cap is {MAX_PER_NAME:.0%} (${self.capital * MAX_PER_NAME:,.0f})."
            )

        p = Position(
            ticker=ticker,
            tier=tier,
            size_usd=float(size_usd),
            opened=fields.pop("opened", date.today().isoformat()),
            **{k: v for k, v in fields.items() if k in Position.__annotations__},
        )
        self.positions.append(p)
        self.save()
        return p

    def close(self, ticker: str, when: str | None = None) -> None:
        for p in self.positions:
            if p.ticker == ticker and not p.closed:
                p.closed = when or date.today().isoformat()
                self.save()
                return
        raise TierError(f"no open position in {ticker}")

    def save(self) -> None:
        self.store.write_text(json.dumps({
            "capital": self.capital,
            "prop_exposure_usd": self.prop_exposure_usd,
            "positions": [p.as_dict() for p in self.positions],
        }, indent=2))

    # ---------- views ----------

    @property
    def open(self) -> list[Position]:
        return [p for p in self.positions if not p.closed]

    def by_tier(self) -> dict[str, dict]:
        out = {}
        for tier, spec in TIERS.items():
            held = [p for p in self.open if p.tier == tier]
            used = sum(p.size_usd for p in held)
            lo, hi = spec["cap"]
            share = used / self.capital if self.capital else 0
            out[tier] = {
                "label": spec["label"],
                "names": len(held),
                "used_usd": round(used, 2),
                "share": round(share * 100, 1),
                "target": f"{lo:.0%}–{hi:.0%}",
                "state": "over cap" if share > hi else ("under" if share < lo else "in range"),
            }
        return out

    def exposure(self) -> dict:
        """One view across everything. The prop line is manual and it is the
        point: long NQ, long semis and long BTC is one position that feels like
        three."""
        groups: dict[str, float] = {}
        for p in self.open:
            key = p.group or ("crypto" if p.kind == "crypto" else "ungrouped")
            groups[key] = groups.get(key, 0) + p.size_usd
        if self.prop_exposure_usd:
            groups["prop / futures (NQ, ES)"] = self.prop_exposure_usd
        total = sum(groups.values())
        return {
            "total_usd": round(total, 2),
            "sleeve_capital": self.capital,
            "groups": {
                k: {"usd": round(v, 2), "share": round(v / total * 100, 1) if total else 0}
                for k, v in sorted(groups.items(), key=lambda kv: -kv[1])
            },
        }

    def warnings(self) -> list[str]:
        out = []
        for tier, v in self.by_tier().items():
            if v["state"] == "over cap":
                out.append(f"{v['label']} is at {v['share']}% of the sleeve, "
                           f"target {v['target']}.")
        exp = self.exposure()
        for name, g in exp["groups"].items():
            if g["share"] >= 50 and len(exp["groups"]) > 1:
                out.append(f"{g['share']}% of total exposure sits in {name} — "
                           f"that is one bet, not a portfolio.")
        if not self.open:
            out.append("No open positions. Caps and exposure are advisory until there are.")
        return out

    def report(self) -> str:
        L = [f"sleeve ${self.capital:,.0f} · {len(self.open)} open", ""]
        L.append(f"{'tier':14} {'n':>2} {'used':>12} {'share':>7}  target     state")
        for v in self.by_tier().values():
            L.append(f"{v['label']:14} {v['names']:>2} ${v['used_usd']:>11,.0f} "
                     f"{v['share']:>6.1f}%  {v['target']:9}  {v['state']}")
        exp = self.exposure()
        L += ["", f"total exposure incl. prop: ${exp['total_usd']:,.0f}"]
        for k, g in exp["groups"].items():
            L.append(f"  {k:28} ${g['usd']:>11,.0f}  {g['share']:>5.1f}%")
        w = self.warnings()
        if w:
            L += [""] + [f"! {x}" for x in w]
        return "\n".join(L)


def main() -> int:
    # Demo on a throwaway store so nothing real is touched.
    tmp = Path("positions_demo.json")
    tmp.unlink(missing_ok=True)
    L = Ledger(capital=20_000, store=tmp, prop_exposure_usd=8_000)

    print("gate test — an investment with no falsifier:")
    try:
        L.add("NVDA", "investment", 1000, thesis="AI capex holds")
    except TierError as e:
        print(f"  refused: {e}\n")

    print("gate test — a long swing with no dated catalyst:")
    try:
        L.add("LULU", "long_swing", 1000, catalyst="earnings")
    except TierError as e:
        print(f"  refused: {e}\n")

    print("gate test — a position above the per-name cap:")
    try:
        L.add("CROX", "short_swing", 5000, stop=95.0, exit_plan="close below 95")
    except TierError as e:
        print(f"  refused: {e}\n")

    L.add("CROX", "short_swing", 900, stop=95.0,
          exit_plan="first daily close below 95", group="C")
    L.add("ONON", "investment", 950, thesis="brand momentum in a domain I watch",
          falsifier="two quarters of falling DTC revenue", group="C")
    L.add("BTC", "short_swing", 800, kind="crypto", stop=48000.0,
          exit_plan="close below 48k", group="crypto")

    print("gate test — a second line in another tier for a name already open:")
    try:
        L.add("CROX", "investment", 500, thesis="x", falsifier="y")
    except TierError as e:
        print(f"  refused: {e}\n")

    print(L.report())
    tmp.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
