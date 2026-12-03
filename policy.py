"""
Policy and regulatory tracker. The piece with the most genuine lead time in the
whole system.

Why this one is worth more than a news feed: the Federal Register publishes
every proposed rule, final rule and agency notice the day it is filed, free and
keyless -- and almost nobody reads it. A *proposed* rule with an open comment
period is the earliest machine-readable signal that a regulatory change is
coming, often weeks or months before it is priced. A *final* rule is already
news. The document type is therefore ranked, not just reported.

Topics map to the names they touch. The map is yours to extend -- it is the
same hand-maintained asset as the universe notes, and a model should not write
it for you.

Output carries facts only: what was published, by whom, what type, when comments
close, and which of your names sit in its path. No verdict field.

Usage:
    from policy import Policy
    p = Policy()
    for d in p.run(days=30):
        print(d)

    python policy.py
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta
from pathlib import Path

API = "https://www.federalregister.gov/api/v1/documents.json"
CACHE = Path("policy_cache")
CACHE_HOURS = 6

# Lead time, not importance. A proposed rule is early; a final rule is late.
TYPE_RANK = {"Proposed Rule": 3, "Notice": 2, "Presidential Document": 2, "Rule": 1}
TYPE_NOTE = {
    "Proposed Rule": "proposed — comment period, earliest signal",
    "Notice": "notice",
    "Rule": "final — already in force or dated",
    "Presidential Document": "executive action",
}

# A full-text query against the Federal Register matches any document that
# mentions a term ANYWHERE -- which drags in a horse-protection rule because it
# mentions electricity. So each topic carries three things:
#
#   terms     what to ask the API for
#   must      at least one of these must appear in the TITLE or ABSTRACT, which
#             is what makes the document actually about the subject
#   agencies  substrings of the issuing agency; empty means any
#
# The `must` gate is what turns this from a noise generator into a feed.
TOPICS: dict[str, dict] = {
    "export controls / semis": {
        "terms": ["entity list", "export administration regulations semiconductor",
                  "outbound investment"],
        "must": ["export", "entity list", "semiconductor", "outbound investment",
                 "advanced computing", "chip"],
        "agencies": ["Commerce", "Industry and Security", "Treasury", "Trade Representative"],
        "exposed": ["NVDA", "AMD", "AVGO", "MU", "TSM", "ARM", "MRVL", "ALAB", "SMCI"],
    },
    "AI regulation": {
        "terms": ["artificial intelligence"],
        "must": ["artificial intelligence", "machine learning", "frontier model",
                 "automated decision"],
        "agencies": [],
        "exposed": ["NVDA", "MSFT", "GOOGL", "META", "AMZN", "ANT", "CRWV", "NBIS"],
    },
    "data centres / power": {
        "terms": ["data center interconnection", "large load interconnection"],
        "must": ["data center", "data centre", "large load", "interconnection"],
        "agencies": ["Energy", "Federal Energy Regulatory"],
        "exposed": ["CEG", "VRT", "CRWV", "NBIS", "MSFT", "AMZN"],
    },
    "digital assets": {
        "terms": ["digital asset", "stablecoin"],
        "must": ["digital asset", "stablecoin", "crypto", "virtual currency"],
        "agencies": ["Securities and Exchange", "Commodity Futures", "Treasury",
                     "Financial Crimes"],
        "exposed": ["COIN", "HOOD", "BTC", "ETH", "SOL", "HYPE"],
    },
    "market structure": {
        "terms": ["equity market structure", "payment for order flow"],
        "must": ["market structure", "order flow", "best execution", "broker-dealer",
                 "national market system"],
        "agencies": ["Securities and Exchange"],
        "exposed": ["HOOD", "COIN"],
    },
    "tariffs / imports": {
        "terms": ["footwear apparel tariff", "section 301 textiles",
                  "import duty footwear"],
        "must": ["tariff", "duty", "section 301", "footwear", "apparel", "textile",
                 "import"],
        "agencies": ["Trade Representative", "Commerce", "Customs", "International Trade"],
        "exposed": ["NKE", "DECK", "CROX", "ONON", "BIRK", "AS", "LULU", "GAP",
                    "ANF", "URBN"],
    },
}


@dataclass
class Doc:
    title: str
    agency: str
    type: str
    published: str
    url: str
    topic: str
    exposed: list[str]
    comments_close: str | None = None
    effective: str | None = None
    rank: int = 0
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)

    def __str__(self) -> str:
        cc = f"  comments close {self.comments_close}" if self.comments_close else ""
        t = self.title if len(self.title) <= 92 else self.title[:89] + "..."
        return (f"[{self.type:16}] {self.published}  {self.topic:24} "
                f"{', '.join(self.exposed[:5])}{'…' if len(self.exposed) > 5 else ''}"
                f"{cc}\n    {t}\n    {self.agency}  {self.url}")


class Policy:
    def __init__(self, topics: dict | None = None):
        self.topics = topics or TOPICS
        CACHE.mkdir(exist_ok=True)

    def _query(self, term: str, since: str, per_page: int = 20) -> list[dict]:
        params = [
            ("conditions[term]", term),
            ("conditions[publication_date][gte]", since),
            ("order", "newest"),
            ("per_page", str(per_page)),
        ]
        for f in ("title", "publication_date", "type", "agencies", "html_url",
                  "comments_close_on", "effective_on", "abstract"):
            params.append(("fields[]", f))
        url = API + "?" + urllib.parse.urlencode(params)

        key = CACHE / (str(abs(hash((term, since)))) + ".json")
        if key.exists() and (time.time() - key.stat().st_mtime) < CACHE_HOURS * 3600:
            return json.loads(key.read_text())
        req = urllib.request.Request(url, headers={"User-Agent": "policy tracker"})
        time.sleep(0.2)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                res = json.loads(r.read()).get("results") or []
        except (urllib.error.HTTPError, urllib.error.URLError, json.JSONDecodeError):
            return []
        key.write_text(json.dumps(res))
        return res

    def run(self, days: int = 30, min_rank: int = 1) -> list[Doc]:
        since = (date.today() - timedelta(days=days)).isoformat()
        seen: dict[str, Doc] = {}
        for topic, spec in self.topics.items():
            terms = spec["terms"]; exposed = spec["exposed"]
            must = [m.lower() for m in spec.get("must", [])]
            ag_ok = spec.get("agencies") or []
            for term in terms:
                for r in self._query(term, since):
                    url = r.get("html_url") or ""
                    if not url:
                        continue
                    typ = r.get("type") or "Notice"
                    if url in seen:
                        # same document matched by two topics -- merge exposure
                        for t in exposed:
                            if t not in seen[url].exposed:
                                seen[url].exposed.append(t)
                        continue
                    title = r.get("title") or "(untitled)"
                    abstract = r.get("abstract") or ""
                    hay = (title + " " + abstract).lower()
                    # Gate 1: the subject must be in the title or abstract, not
                    # merely somewhere in the body.
                    if must and not any(m in hay for m in must):
                        continue
                    ags = r.get("agencies") or []
                    agency = ", ".join(
                        a.get("name", "") for a in ags if isinstance(a, dict)) or "—"
                    # Gate 2: the right agency, where the topic has one.
                    if ag_ok and not any(a.lower() in agency.lower() for a in ag_ok):
                        continue
                    rank = TYPE_RANK.get(typ, 1)
                    if rank < min_rank:
                        continue
                    seen[url] = Doc(
                        title=title,
                        agency=agency,
                        type=typ,
                        published=r.get("publication_date") or "",
                        url=url,
                        topic=topic,
                        exposed=list(exposed),
                        comments_close=r.get("comments_close_on"),
                        effective=r.get("effective_on"),
                        rank=rank,
                        note=TYPE_NOTE.get(typ, ""),
                    )
        # Lead time first, then newest.
        return sorted(seen.values(), key=lambda d: (-d.rank, d.published), reverse=False)

    def open_comment_periods(self, docs: list[Doc]) -> list[Doc]:
        """The ones with real lead time left: comments still open."""
        today = date.today().isoformat()
        return [d for d in docs if d.comments_close and d.comments_close >= today]


def main() -> int:
    p = Policy()
    docs = p.run(days=45)
    print(f"{len(docs)} documents touching the universe, last 45 days\n")

    by_type: dict[str, int] = {}
    for d in docs:
        by_type[d.type] = by_type.get(d.type, 0) + 1
    for t, n in sorted(by_type.items(), key=lambda kv: -TYPE_RANK.get(kv[0], 0)):
        print(f"  {n:3}  {t}  — {TYPE_NOTE.get(t,'')}")

    openc = p.open_comment_periods(docs)
    print(f"\n{len(openc)} with comment periods still open — the ones with lead time:\n")
    for d in openc[:8]:
        print(d, "\n")

    Path("policy.json").write_text(json.dumps([d.as_dict() for d in docs], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
