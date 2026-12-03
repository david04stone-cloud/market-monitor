"""
Name matching: free text -> (ticker, CIK).

Step 4 of the pipeline. Everything downstream joins on this, so it is built to
return CANDIDATES with a reason and a confidence, never a silent single guess.

Main failure mode this guards against: tickers that are also ordinary English
words. A naive regex for capitalised tokens matches ON, ALL, IT, KEY, LOW, SO,
CAR, GOOD, NOW, TWO, etc. on almost every news story. So a bare ticker token is
only accepted when it is NOT a common word, or when it sits in an unambiguous
context -- $NVDA, (NASDAQ: NVDA), "NVDA shares".

Usage:
    from entity_match import Matcher
    m = Matcher(user_agent="David <you@example.com>")   # SEC requires this
    m.match("Nvidia Corp said Monday that Jensen Huang returns as CEO")
    # [Hit(ticker='NVDA', cik='0001045810', name='NVIDIA CORP',
    #      matched_on='name', confidence=0.95)]

Run directly to self-test:
    python entity_match.py
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from dataclasses import dataclass, asdict
from difflib import SequenceMatcher
from pathlib import Path

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
CACHE = Path("sec_company_tickers.json")
ALIASES = Path("aliases.json")
CACHE_MAX_AGE_DAYS = 7

# Legal suffixes stripped before comparing names. Order matters: longest first.
SUFFIXES = [
    "incorporated", "corporation", "company", "holdings", "holding",
    "group", "limited", "plc", "nv", "sa", "ag", "ab", "co", "inc",
    "corp", "ltd", "lp", "llc", "class a", "class b", "the",
]

# Tickers that are also common English words. A bare occurrence of one of these
# is ignored unless it appears in explicit ticker context. Extend freely --
# a false positive here is far more expensive than a miss.
WORD_TICKERS = {
    "A", "ALL", "ANY", "ARE", "AT", "BE", "BIG", "BY", "CAR", "CAT", "CC",
    "CEO", "DO", "DAY", "EAT", "EDIT", "END", "EYE", "FAST", "FIX", "FOR",
    "FUN", "GO", "GOOD", "HAS", "HE", "HOPE", "IT", "JOB", "KEY", "LAB",
    "LAND", "LIFE", "LOW", "MAN", "MAY", "NEW", "NOW", "ON", "ONE", "OPEN",
    "OR", "OUT", "PAY", "PLAY", "RUN", "SAFE", "SO", "TEAM", "TECH", "TELL",
    "THE", "TRUE", "TWO", "UP", "US", "WELL", "WE", "YOU",
}

# Trading and tech jargon that happens to be a real ticker. These collide
# constantly in market text -- "ES", "SMC", "HBM demand", "BTC funding" -- and
# every one of them is a listed symbol. Same treatment as WORD_TICKERS: ignored
# unless in explicit ticker context.
WORD_TICKERS |= {
    "AI", "API", "BTC", "ES", "ETH", "FCF", "HBM", "OI", "RSI", "SMC", "SSD",
}

# Common name -> ticker, where the legal name won't match. You will keep adding
# to aliases.json; these are the seed cases.
SEED_ALIASES = {
    "google": "GOOGL",
    "alphabet": "GOOGL",
    "facebook": "META",
    "instagram": "META",
    "whatsapp": "META",
    "aws": "AMZN",
    "amazon web services": "AMZN",
    "azure": "MSFT",
    "openai": None,          # private -- recorded so it is never mismatched
    "spacex": "SPCX",
    "starlink": "SPCX",
    "anthropic": "ANT",
    "claude": "ANT",
    "tesla": "TSLA",
    "nvidia": "NVDA",
    "tsmc": "TSM",
    "taiwan semiconductor": "TSM",
    "uniqlo": "9983.T",      # Fast Retailing, Tokyo -- not in the SEC file
    "fast retailing": "9983.T",
    "arc'teryx": "AS",
    "arcteryx": "AS",
    "salomon": "AS",
    "amer sports": "AS",
    "hoka": "DECK",
    "ugg": "DECK",
    "deckers": "DECK",
}

TICKER_CONTEXT = re.compile(
    r"""(?:
          \$(?P<cashtag>[A-Z]{1,5})\b
        | \((?:NASDAQ|NYSE|NYSEARCA|AMEX|OTC)\s*:\s*(?P<paren>[A-Z.\-]{1,6})\)
        | \b(?P<pre>[A-Z]{1,5})\s+(?:shares|stock|stocks|ticker)\b
        | \bticker\s+(?:symbol\s+)?"?(?P<post>[A-Z]{1,5})"?
    )""",
    re.VERBOSE,
)

BARE_TICKER = re.compile(r"\b([A-Z]{1,5})\b")


@dataclass(frozen=True)
class Hit:
    ticker: str
    cik: str | None
    name: str | None
    matched_on: str          # "cashtag" | "exchange" | "context" | "ticker" | "name" | "alias"
    confidence: float

    def __str__(self) -> str:
        return f"{self.ticker} ({self.matched_on}, {self.confidence:.2f})"


def normalise(s: str) -> str:
    """Lowercase, drop punctuation, strip legal suffixes. 'NVIDIA Corp.' -> 'nvidia'."""
    s = s.lower()
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    changed = True
    while changed:
        changed = False
        for suf in SUFFIXES:
            if s.endswith(" " + suf):
                s = s[: -(len(suf) + 1)].strip()
                changed = True
            if s.startswith(suf + " "):
                s = s[len(suf) + 1 :].strip()
                changed = True
    return s


class Matcher:
    def __init__(self, user_agent: str, cache: Path | None = None, refresh: bool = False):
        # SEC rejects requests without a real User-Agent naming a contact.
        self.user_agent = user_agent
        self.by_ticker: dict[str, dict] = {}
        self.by_name: dict[str, str] = {}      # normalised name -> ticker
        self.aliases: dict[str, str | None] = {}
        self._load_sec(cache or CACHE, refresh)
        self._load_aliases()

    # ---------- loading ----------

    def _load_sec(self, cache: Path, refresh: bool) -> None:
        stale = (
            refresh
            or not cache.exists()
            or (time.time() - cache.stat().st_mtime) > CACHE_MAX_AGE_DAYS * 86400
        )
        if stale:
            req = urllib.request.Request(
                SEC_TICKERS_URL, headers={"User-Agent": self.user_agent}
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                cache.write_bytes(r.read())

        raw = json.loads(cache.read_text())
        rows = raw.values() if isinstance(raw, dict) else raw
        for row in rows:
            ticker = str(row["ticker"]).upper()
            rec = {
                "ticker": ticker,
                "cik": str(row["cik_str"]).zfill(10),
                "name": row["title"],
            }
            self.by_ticker[ticker] = rec
            key = normalise(row["title"])
            # First writer wins: the SEC file is ordered by size, so the bigger
            # company keeps an ambiguous name.
            self.by_name.setdefault(key, ticker)

    def _load_aliases(self) -> None:
        if ALIASES.exists():
            self.aliases = json.loads(ALIASES.read_text())
        else:
            self.aliases = dict(SEED_ALIASES)
            ALIASES.write_text(json.dumps(self.aliases, indent=2, sort_keys=True))

    # ---------- matching ----------

    def match(self, text: str, fuzzy_floor: float = 0.90) -> list[Hit]:
        hits: dict[str, Hit] = {}

        def put(hit: Hit) -> None:
            prev = hits.get(hit.ticker)
            if prev is None or hit.confidence > prev.confidence:
                hits[hit.ticker] = hit

        # 1. Explicit ticker context -- highest confidence, no word-list check.
        consumed: list[tuple[int, int]] = []
        for m in TICKER_CONTEXT.finditer(text):
            consumed.append(m.span())
            for group, conf in (
                ("cashtag", 0.99),
                ("paren", 0.99),
                ("pre", 0.90),
                ("post", 0.95),
            ):
                tok = m.group(group)
                if tok and tok.upper() in self.by_ticker:
                    rec = self.by_ticker[tok.upper()]
                    put(Hit(rec["ticker"], rec["cik"], rec["name"], group_label(group), conf))

        # Blank out the spans step 1 already consumed, so an exchange name inside
        # a ticker parenthetical -- "(NASDAQ: NVDA)" -- is not then matched as the
        # company Nasdaq Inc.
        residual = list(text)
        for start, end in consumed:
            residual[start:end] = " " * (end - start)
        residual_text = "".join(residual)

        # 2. Aliases -- longest alias first, so "amer sports" beats "sports".
        low = residual_text.lower()
        for alias in sorted(self.aliases, key=len, reverse=True):
            if re.search(r"\b" + re.escape(alias) + r"\b", low):
                tkr = self.aliases[alias]
                if tkr is None:
                    continue          # known private company; deliberately no hit
                rec = self.by_ticker.get(tkr.upper())
                put(Hit(tkr.upper(), rec["cik"] if rec else None,
                        rec["name"] if rec else None, "alias", 0.95))

        # 3. Company names, exact on the normalised form.
        norm = normalise(residual_text)
        for name_key, tkr in self.by_name.items():
            if len(name_key) < 2:
                continue
            if not re.search(r"\b" + re.escape(name_key) + r"\b", norm):
                continue
            conf = 0.95
            # A one-word company name that is also an ordinary word -- Gap,
            # Target, Visa, Block, Match, Open -- only counts if the original
            # text capitalised it. "a gap higher" is not The Gap Inc.
            #
            # Known residual: a sentence that STARTS with such a word is
            # capitalised for grammar, not because it names the company. Hence
            # the lower confidence on single-word name hits -- threshold
            # downstream rather than trusting these.
            if " " not in name_key:
                forms = {
                    m.group(0)
                    for m in re.finditer(
                        r"\b" + re.escape(name_key) + r"\b",
                        residual_text,
                        re.IGNORECASE,
                    )
                }
                # Title case only ("Gap", "On"). ALL CAPS is a ticker, not a
                # name, and the ticker path below already guards those against
                # the word and jargon lists.
                if not any(f[:1].isupper() and not f.isupper() for f in forms):
                    if not any(f.istitle() for f in forms):
                        continue
                conf = 0.80
            rec = self.by_ticker[tkr]
            put(Hit(tkr, rec["cik"], rec["name"], "name", conf))

        # 4. Bare tickers -- only when not an English word.
        for m in BARE_TICKER.finditer(residual_text):
            tok = m.group(1)
            if tok in WORD_TICKERS or tok not in self.by_ticker:
                continue
            rec = self.by_ticker[tok]
            put(Hit(rec["ticker"], rec["cik"], rec["name"], "ticker", 0.75))

        return sorted(hits.values(), key=lambda h: -h.confidence)

    def resolve_name(self, name: str, floor: float = 0.90) -> Hit | None:
        """Fuzzy-match a single company name you already isolated (e.g. from a
        filing header). Deliberately separate from match(): fuzzy matching on
        free text produces garbage."""
        target = normalise(name)
        if not target:
            return None
        if target in self.by_name:
            tkr = self.by_name[target]
            rec = self.by_ticker[tkr]
            return Hit(tkr, rec["cik"], rec["name"], "name", 1.0)
        best, best_score = None, 0.0
        for key, tkr in self.by_name.items():
            score = SequenceMatcher(None, target, key).ratio()
            if score > best_score:
                best, best_score = tkr, score
        if best and best_score >= floor:
            rec = self.by_ticker[best]
            return Hit(best, rec["cik"], rec["name"], "fuzzy", round(best_score, 3))
        return None


def group_label(group: str) -> str:
    return {"cashtag": "cashtag", "paren": "exchange",
            "pre": "context", "post": "context"}[group]


# ---------- self-test ----------

CASES = [
    # (text, tickers that must appear, tickers that must NOT appear)
    ("Nvidia Corp reinstated Jensen Huang as CEO", {"NVDA"}, set()),
    ("$NVDA ripped 32% on the open", {"NVDA"}, set()),
    ("NVIDIA (NASDAQ: NVDA) closed higher", {"NVDA"}, {"NDAQ"}),
    ("Google parent said ad revenue grew", {"GOOGL"}, set()),
    ("All of the ON ramp was open and IT was fine", set(), {"ALL", "ON", "IT", "ONON"}),
    # Trading jargon that collides with real tickers.
    ("ES held the level and my SMC read was right", set(), {"ES", "SMC"}),
    ("HBM demand and BTC funding both rose", set(), {"HBM", "BTC"}),
    ("On Holding beat estimates", {"ONON"}, set()),
    ("Tesla and Amer Sports both reported", {"TSLA", "AS"}, set()),
    ("OpenAI is still private", set(), set()),
    ("TSMC capacity remains the constraint", {"TSM"}, set()),
    # Lower-case ordinary words that are also company names.
    ("it left a gap higher and never filled the gap", set(), {"GAP"}),
    ("price action was a match for the open", set(), {"MTCH", "OPEN"}),
    ("every block of the move was clean", set(), {"XYZ", "SQ"}),
    # Capitalised, so these should hit.
    ("Gap reported weak holiday sales", {"GAP"}, set()),
    ("NVDA shares gapped up", {"NVDA"}, set()),
]


def selftest(user_agent: str) -> int:
    m = Matcher(user_agent=user_agent)
    print(f"loaded {len(m.by_ticker)} tickers, {len(m.aliases)} aliases\n")
    failures = 0
    for text, must, must_not in CASES:
        got = {h.ticker for h in m.match(text)}
        missing, wrong = must - got, got & must_not
        ok = not missing and not wrong
        print(f"{'ok  ' if ok else 'FAIL'}  {text}")
        print(f"        -> {sorted(got) or '[]'}")
        if missing:
            print(f"        missing: {sorted(missing)}")
        if wrong:
            print(f"        false positives: {sorted(wrong)}")
        failures += 0 if ok else 1
    print(f"\n{len(CASES) - failures}/{len(CASES)} passed")
    return failures


if __name__ == "__main__":
    ua = sys.argv[1] if len(sys.argv) > 1 else "name-matcher self-test <you@example.com>"
    sys.exit(1 if selftest(ua) else 0)
