# market-monitor

Reads SEC filings, prices, crypto funding and the Federal Register once a day,
and reports only what changed that the market hasn't already priced.

It does not rank, recommend or score anything as a buy. There is no verdict
field anywhere in the data model.

## Run it

    python3 run.py             # full pipeline, then rebuild the page
    python3 run.py --status    # what ran, when, how stale each layer is
    python3 run.py --only screen
    python3 run.py --list

Standard library only. No dependencies, no API keys.

Set `UA` in `run.py` to a real contact address — SEC rejects requests without one.

## Stages

| Stage | What it does | Source |
|---|---|---|
| `edgar` | new 8-K and 6-K filings for the watchlist | EDGAR daily index |
| `prices` | daily bars | Yahoo chart endpoint |
| `screen` | phase screening, relative strength vs QQQ | computed |
| `crypto` | funding, open interest, perp marks | Hyperliquid |
| `calendar` | earnings cadence, derived | EDGAR submissions |
| `confirmed` | confirmed earnings dates | Nasdaq calendar |
| `policy` | proposed and final rules touching the universe | Federal Register |
| `brief` | the diff — only what changed | computed |
| `dashboard` | one self-contained HTML page | computed |

## The rules it enforces in code, not in good intentions

- **No verdict field.** Facts, measurements and deltas only.
- **No output without a delta.** An empty day writes no page.
- **What the filter threw away is kept**, in `briefs/*.discarded.md`.
- **Only surface what the price hasn't already reacted to** — excess move
  against QQQ, sized against each name's own prior volatility.
- **Every source has a heartbeat.** Silence is reported as a fault, because
  silence looks exactly like "nothing happened".
- **Missed days self-heal.** The watermark in `run_log.json` drives backfill,
  so a machine that was asleep loses nothing.
- **Tier is immutable** in the positions ledger, and each tier's required field
  is a gate at entry.

## Files you maintain by hand

- `aliases.json` — short name to ticker, where the legal name won't match.
- the `TOPICS` map in `policy.py` — which regulatory subjects touch which names.
- the universe in `screen.py` and `calendar_layer.py`.

These are the only parts a model shouldn't write for you.

## Schedule

    30 18 * * 1-5  cd /path/to/market-monitor && /usr/bin/python3 run.py --quiet >> run.out 2>&1

After the close, so the price-reaction filter has a completed session to measure
against. A morning run is blind to exactly the thing it exists to check.
