"""
The orchestrator. Turns eleven scripts into one command.

    python run.py                 full pipeline, then rebuild the page
    python run.py --only screen   one stage
    python run.py --skip policy   everything but one
    python run.py --status        what ran, when, and how stale it is

Design decisions that matter:

  A stage that fails does not kill the run. Each stage is isolated; a failure is
  recorded, the rest continue, and the page still builds from whatever is fresh.
  The alternative -- one bad API taking the whole system down -- is how these
  things quietly stop being used.

  Every stage reports its wall time and row count, written to run_log.json. That
  log is what tells you later whether a source has gone silent or slow, and it
  is the input to any honest answer about what this costs to run.

  Staleness is explicit. The page shows the age of every layer, so a number that
  is three days old never gets read as today's.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path

LOG = Path("run_log.json")
UA = "David <you@example.com>"          # SEC requires a real contact

# Stage order is dependency order. Prices must precede screen; the calendars
# must precede the page.
STAGES: list[tuple[str, str]] = [
    ("edgar", "new 8-K and 6-K filings"),
    ("prices", "daily bars for the universe"),
    ("screen", "phase screening"),
    ("crypto", "funding, open interest, perp marks"),
    ("calendar", "derived earnings cadence"),
    ("confirmed", "confirmed earnings dates"),
    ("policy", "Federal Register"),
    ("brief", "diff and the daily page"),
    ("dashboard", "rebuild the HTML"),
]

OUTPUTS = {
    "screen": "screen.json",
    "crypto": "crypto.json",
    "calendar": "calendar.json",
    "confirmed": "calendar_confirmed.json",
    "policy": "policy.json",
    "dashboard": "dashboard.html",
}


# --------------------------------------------------------------------------
# stages. each returns a short dict for the log; raising is caught by run().
# --------------------------------------------------------------------------

MAX_BACKFILL_DAYS = 10


def missed_weekdays(key: str, log: dict) -> list[date]:
    """Weekdays between the last successful run of `key` and yesterday.

    Without this a skipped day is lost for good: the feed only ever moves
    forward, so a laptop that was asleep on Tuesday means Tuesday's filings are
    never seen. Capped so a long gap doesn't turn into an unbounded first run.
    """
    from datetime import timedelta
    last = log.get("stages", {}).get(key, {}).get("covered_through")
    end = date.today() - timedelta(days=1)
    if last:
        start = datetime.strptime(last, "%Y-%m-%d").date() + timedelta(days=1)
    else:
        start = end
    start = max(start, end - timedelta(days=MAX_BACKFILL_DAYS))
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out or [end]


def _universe() -> dict[str, str]:
    from screen import UNIVERSE
    return UNIVERSE


def _ciks() -> dict[str, str]:
    from calendar_layer import UNIVERSE as CIK_UNIVERSE
    return CIK_UNIVERSE


def stage_edgar(log: dict) -> dict:
    from edgar_8k import Feed
    feed = Feed(user_agent=UA, watchlist=set(_ciks().values()))
    days = missed_weekdays("edgar", log)
    found = []
    for d in days:
        found += list(feed.day(d, include_routine=True))
    return {"days": len(days), "filings": len(found),
            "above_threshold": sum(1 for f in found if f.tier in ("high", "medium")),
            "covered_through": days[-1].isoformat()}


def stage_prices() -> dict:
    from prices import Prices
    p = Prices()
    ok = 0
    for t in list(_universe()) + ["QQQ", "BTC-USD", "ETH-USD", "SOL-USD",
                                  "HYPE32196-USD"]:
        try:
            if p.bars(t):
                ok += 1
        except Exception:
            pass
    return {"tickers_with_bars": ok}


def stage_screen() -> dict:
    import screen
    screen.main()
    return {"rows": len(json.loads(Path("screen.json").read_text()))}


def stage_crypto() -> dict:
    import crypto
    crypto.main()
    rows = json.loads(Path("crypto.json").read_text())
    return {"assets": len(rows),
            "crowded": [r["asset"] for r in rows if r.get("crowding") == "crowded long"]}


def stage_calendar() -> dict:
    import calendar_layer
    calendar_layer.main(UA)
    rows = json.loads(Path("calendar.json").read_text())
    return {"rows": len(rows),
            "projected": sum(1 for r in rows if r.get("next_earnings_est"))}


def stage_confirmed() -> dict:
    import confirmed_calendar
    confirmed_calendar.main()
    rows = json.loads(Path("calendar_confirmed.json").read_text())
    return {"rows": len(rows),
            "confirmed": sum(1 for r in rows if r.get("source") == "confirmed")}


def stage_policy() -> dict:
    import policy
    policy.main()
    rows = json.loads(Path("policy.json").read_text())
    today = date.today().isoformat()
    return {"documents": len(rows),
            "open_comment": sum(1 for r in rows
                                if r.get("comments_close")
                                and r["comments_close"] >= today)}


def stage_brief(log: dict) -> dict:
    from brief import Brief
    b = Brief(user_agent=UA, watchlist=set(_ciks().values()))
    days = missed_weekdays("brief", log)
    kept = disc = 0
    faults: list[str] = []
    for d in days:
        r = b.run(d)
        kept += r.kept
        disc += r.discarded
        faults += r.faults
    return {"days": len(days), "kept": kept, "discarded": disc,
            "faults": faults, "covered_through": days[-1].isoformat()}


def stage_dashboard() -> dict:
    import dashboard
    dashboard.main()
    return {"kb": round(Path("dashboard.html").stat().st_size / 1024)}


FUNCS = {name: globals()[f"stage_{name}"] for name, _ in STAGES}
NEEDS_LOG = {"edgar", "brief"}


# --------------------------------------------------------------------------

def load_log() -> dict:
    return json.loads(LOG.read_text()) if LOG.exists() else {"runs": [], "stages": {}}


def age_of(path: str) -> str:
    p = Path(path)
    if not p.exists():
        return "missing"
    hours = (time.time() - p.stat().st_mtime) / 3600
    if hours < 1:
        return f"{hours * 60:.0f}m"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def status() -> int:
    log = load_log()
    print(f"{'stage':12} {'last run':20} {'took':>7}  {'output':24} age   last result")
    for name, desc in STAGES:
        s = log["stages"].get(name, {})
        when = s.get("at", "—")[:19].replace("T", " ")
        took = f"{s.get('seconds', 0):.1f}s" if s.get("seconds") else "—"
        out = OUTPUTS.get(name)
        info = s.get("result") or s.get("error") or ""
        if isinstance(info, dict):
            info = ", ".join(f"{k}={v}" for k, v in info.items())
        mark = " " if s.get("ok", True) else "!"
        age = age_of(out) if out else "—"
        print(f"{mark}{name:11} {when:20} {took:>7}  {(out or '—'):24} {age:5} "
              f"{str(info)[:60]}")
    if log["runs"]:
        last = log["runs"][-1]
        print(f"\nlast full run {last['at'][:19].replace('T',' ')} — "
              f"{last['ok']}/{last['total']} stages ok, {last['seconds']:.0f}s total")
    return 0


def run(only: list[str] | None, skip: list[str] | None, quiet: bool,
        verbose: bool = False) -> int:
    log = load_log()
    names = [n for n, _ in STAGES]
    if only:
        names = [n for n in names if n in only]
    if skip:
        names = [n for n in names if n not in skip]

    started = time.time()
    ok = 0
    for name in names:
        desc = dict(STAGES)[name]
        t0 = time.time()
        if not quiet:
            print(f"→ {name:11} {desc} ... ", end="", flush=True)
        entry = {"at": datetime.now(timezone.utc).isoformat()}
        try:
            # Each stage module prints its own report when run directly. Here
            # that would bury the one line per stage that makes a pipeline run
            # readable, so swallow it unless asked for.
            buf = io.StringIO()
            fn = FUNCS[name]
            call = (lambda: fn(log)) if name in NEEDS_LOG else fn
            if verbose:
                entry["result"] = call()
            else:
                with contextlib.redirect_stdout(buf):
                    entry["result"] = call()
            # carry the coverage watermark forward so the next run knows where
            # to resume from
            if isinstance(entry["result"], dict) and "covered_through" in entry["result"]:
                entry["covered_through"] = entry["result"]["covered_through"]
            entry["ok"] = True
            ok += 1
            if not quiet:
                print(f"ok  {time.time() - t0:5.1f}s  "
                      f"{', '.join(f'{k}={v}' for k, v in entry['result'].items())}")
        except Exception as e:
            # One failing source never takes the system down.
            entry["ok"] = False
            entry["error"] = f"{type(e).__name__}: {e}"
            entry["trace"] = traceback.format_exc()[-800:]
            if not quiet:
                print(f"FAILED  {type(e).__name__}: {e}")
        entry["seconds"] = round(time.time() - t0, 2)
        log["stages"][name] = entry
        LOG.write_text(json.dumps(log, indent=2))

    total = round(time.time() - started, 1)
    log["runs"].append({
        "at": datetime.now(timezone.utc).isoformat(),
        "stages": names, "ok": ok, "total": len(names), "seconds": total,
    })
    log["runs"] = log["runs"][-60:]          # keep a rolling window, not an archive
    LOG.write_text(json.dumps(log, indent=2))

    if not quiet:
        print(f"\n{ok}/{len(names)} stages ok in {total}s")
        failed = [n for n in names if not log["stages"][n].get("ok", True)]
        if failed:
            print(f"failed: {', '.join(failed)} — the page still rebuilt from "
                  f"whatever stayed fresh; check `python run.py --status`")
    return 0 if ok == len(names) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="Market Monitor pipeline")
    ap.add_argument("--only", nargs="+", metavar="STAGE")
    ap.add_argument("--skip", nargs="+", metavar="STAGE")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--verbose", action="store_true",
                    help="let each stage print its own full report")
    a = ap.parse_args()
    if a.list:
        for n, d in STAGES:
            print(f"  {n:12} {d}")
        return 0
    if a.status:
        return status()
    return run(a.only, a.skip, a.quiet, a.verbose)


if __name__ == "__main__":
    sys.exit(main())
