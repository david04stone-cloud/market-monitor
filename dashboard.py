"""
The page. Reads every layer's output and writes ONE self-contained HTML file
with the data inlined.

Inlined rather than fetched on purpose: a browser opening a file:// page refuses
to fetch a sibling JSON (CORS), so a two-file dashboard silently shows nothing
when you double-click it. One file always works, offline, with no server.

    python dashboard.py            -> dashboard.html

Colour and mark decisions follow the data-viz reference palette on its dark
surface. Two rules it imposes that shape what you see here:

  * status is never colour alone -- every phase badge carries its name, every
    delta carries its sign
  * the only real chart is tier relative strength, because signed changes belong
    in bars about zero; everything else is a handful of values per row, which is
    a table's job, not a chart's
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

OUT = Path("dashboard.html")

PHASE_STATUS = {
    "leading": ("good", "▲"),
    "recovering": ("good-soft", "◥"),
    "neutral": ("neutral", "—"),
    "lagging": ("warning", "▽"),
    "breaking down": ("critical", "▼"),
    "unknown": ("neutral", "·"),
}

TIER_NAMES = {
    "A": "Already exposed (via NQ)",
    "B": "Second order to A",
    "C": "Your own domain",
    "D": "Newly public / crypto-listed",
}


def load(path: str, default):
    p = Path(path)
    if not p.exists():
        return default
    try:
        return json.loads(p.read_text())
    except Exception:
        return default


def sparkline_points(ticker: str, n: int = 60) -> list[float]:
    bars = load(f"prices/{ticker}.json", [])
    closes = [b["close"] for b in bars][-n:]
    return closes


def collect() -> dict:
    screen = load("screen.json", [])
    crypto = load("crypto.json", [])
    cal = {c["ticker"]: c for c in load("calendar.json", []) if c.get("ticker")}

    for r in screen:
        r["spark"] = sparkline_points(r["ticker"])
        c = cal.get(r["ticker"], {})
        r["next_earnings_est"] = c.get("next_earnings_est")
        r["days_to_earnings"] = c.get("days_to_earnings")
        r["cal_note"] = c.get("note", "")
        r["lockup"] = c.get("lockup_expiry_est")
    for c in crypto:
        c["spark"] = sparkline_points({"BTC": "BTC-USD", "ETH": "ETH-USD",
                                       "SOL": "SOL-USD",
                                       "HYPE": "HYPE32196-USD"}.get(c["asset"], ""))

    # Briefs: newest first, parsed loosely into cards.
    briefs = []
    for p in sorted(Path("briefs").glob("*.md"), reverse=True) if Path("briefs").exists() else []:
        if p.name.endswith(".discarded.md"):
            continue
        briefs.append({"date": p.stem, "body": p.read_text()})
    discards = []
    for p in sorted(Path("briefs").glob("*.discarded.md"), reverse=True) if Path("briefs").exists() else []:
        rows = []
        for line in p.read_text().splitlines():
            if line.startswith("|") and "---" not in line and "Ticker" not in line:
                cells = [c.strip() for c in line.strip("|").split("|")]
                if len(cells) >= 4:
                    rows.append(cells)
        discards.append({"date": p.stem.replace(".discarded", ""), "rows": rows})

    positions = load("positions.json", {"capital": 0, "prop_exposure_usd": 0,
                                        "positions": []})

    # Tier aggregates, median not mean.
    import statistics
    tiers = {}
    for t in sorted({r["tier"] for r in screen}):
        g = [r for r in screen if r["tier"] == t and r.get("rs_3m") is not None]
        if not g:
            continue
        tiers[t] = {
            "names": len(g),
            "median_rs_3m": round(statistics.median(r["rs_3m"] for r in g), 1),
            "median_from_high": round(statistics.median(
                r["from_high"] for r in g if r.get("from_high") is not None), 1),
            "leading": sum(1 for r in g if r["phase"] == "leading"),
            "breaking_down": sum(1 for r in g if r["phase"] == "breaking down"),
        }

    merged = load("calendar_confirmed.json", [])
    conf_by_ticker = {c["ticker"]: c for c in merged}
    for r in screen:
        c = conf_by_ticker.get(r["ticker"])
        if c:
            r["next_earnings_est"] = c.get("date")
            r["days_to_earnings"] = c.get("days_away")
            r["earnings_source"] = c.get("source")
            r["earnings_when"] = c.get("when")

    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "policy": load("policy.json", []),
        "merged_calendar": merged,
        "screen": screen,
        "crypto": crypto,
        "tiers": tiers,
        "tier_names": TIER_NAMES,
        "briefs": briefs,
        "discards": discards,
        "positions": positions,
        "calendar": merged[:16] or sorted(
            [c for c in load("calendar.json", []) if c.get("next_earnings_est")],
            key=lambda c: c["next_earnings_est"])[:12],
    }


HTML = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
  :root{
    --plane:#0b0b0b; --surface:#191919; --surface-2:#1f1f1f;
    --ink:#efefef; --ink-2:#9c9c9c; --ink-3:#6c6c6c;
    --grid:#303030; --rule:rgba(255,255,255,.10); --rule-2:rgba(255,255,255,.055);
    --blue:#338ced; --red:#eb6263;
    --good:#0aac23; --good-text:#53c556; --warning:#fbb315; --critical:#dc3c3d;
    --brass:#c9a874;
    --mono:ui-monospace,"SF Mono",Menlo,Consolas,monospace;
    --sans:-apple-system,BlinkMacSystemFont,"Inter","Segoe UI",Helvetica,Arial,sans-serif;
    --serif:"Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif;
  }
  *{box-sizing:border-box}
  html,body{margin:0;background:var(--plane);color:var(--ink);
    font-family:var(--sans);font-size:14px;line-height:1.5;
    -webkit-font-smoothing:antialiased}
  .num{font-variant-numeric:tabular-nums;font-feature-settings:"tnum"}
  a{color:var(--blue);text-decoration:none}
  a:hover{text-decoration:underline}

  .wrap{max-width:1280px;margin:0 auto;padding:0 28px 96px}

  header{padding:40px 0 28px;border-bottom:1px solid var(--rule);margin-bottom:34px}
  .mark{font-family:var(--serif);font-size:27px;letter-spacing:.005em}
  .mark em{font-style:normal;color:var(--brass)}
  .sub{color:var(--ink-2);font-size:12.5px;margin-top:7px;
    display:flex;gap:16px;flex-wrap:wrap;align-items:center}
  .dot{width:5px;height:5px;border-radius:50%;background:var(--good);
    display:inline-block;margin-right:6px;vertical-align:1px}

  .eyebrow{font-size:10.5px;letter-spacing:.13em;text-transform:uppercase;
    color:var(--brass);font-weight:600}
  section{margin:46px 0 0}
  section > h2{font-family:var(--serif);font-size:19px;font-weight:500;
    margin:9px 0 3px}
  section > .lede{color:var(--ink-2);font-size:13px;margin:0 0 18px;max-width:72ch}

  /* stat tiles */
  .kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(196px,1fr));
    gap:1px;background:var(--rule-2);border:1px solid var(--rule);border-radius:10px;
    overflow:hidden;margin-top:8px}
  .kpi{background:var(--surface);padding:18px 20px 16px}
  .kpi .k{font-size:10.5px;letter-spacing:.09em;text-transform:uppercase;
    color:var(--ink-3);font-weight:600}
  .kpi .v{font-size:26px;margin-top:9px;letter-spacing:-.015em}
  .kpi .m{font-size:12px;color:var(--ink-2);margin-top:4px}

  /* tables */
  .tbl-wrap{border:1px solid var(--rule);border-radius:10px;overflow:hidden;
    background:var(--surface)}
  table{width:100%;border-collapse:collapse}
  thead th{position:sticky;top:0;background:var(--surface-2);
    font-size:10.5px;letter-spacing:.07em;text-transform:uppercase;
    color:var(--ink-3);font-weight:600;text-align:right;
    padding:11px 14px;border-bottom:1px solid var(--rule);white-space:nowrap;
    cursor:pointer;user-select:none}
  thead th:first-child,tbody td:first-child{text-align:left}
  thead th.l,tbody td.l{text-align:left}
  thead th:hover{color:var(--ink)}
  thead th .ar{opacity:.4;font-size:9px;margin-left:3px}
  tbody td{padding:10px 14px;text-align:right;border-bottom:1px solid var(--rule-2);
    white-space:nowrap}
  tbody tr:last-child td{border-bottom:0}
  tbody tr:hover{background:#1d1d1d}
  .tkr{font-weight:600;letter-spacing:.01em}
  .muted{color:var(--ink-2)}
  .dim{color:var(--ink-3)}
  .up{color:var(--good-text)}
  .down{color:var(--critical)}

  .badge{display:inline-flex;align-items:center;gap:5px;font-size:11.5px;
    padding:2px 8px 2px 7px;border-radius:999px;border:1px solid var(--rule);
    color:var(--ink-2);white-space:nowrap}
  .badge i{font-style:normal;font-size:9px;line-height:1}
  .b-good{color:#8fe098;border-color:rgba(10,172,35,.42);background:rgba(10,172,35,.10)}
  .b-good-soft{color:#8fe098;border-color:rgba(10,172,35,.22)}
  .b-warning{color:#f8ca63;border-color:rgba(251,179,21,.38);background:rgba(251,179,21,.08)}
  .b-critical{color:#f09294;border-color:rgba(220,60,61,.42);background:rgba(220,60,61,.10)}
  .b-neutral{color:var(--ink-2)}

  .tierchip{font-family:var(--mono);font-size:10.5px;color:var(--ink-3);
    border:1px solid var(--rule);border-radius:4px;padding:1px 5px}

  /* chart */
  .chart{border:1px solid var(--rule);border-radius:10px;background:var(--surface);
    padding:22px 24px 14px}
  .bar-row{display:grid;grid-template-columns:168px 1fr 76px;gap:14px;
    align-items:center;padding:9px 0}
  .bar-row + .bar-row{border-top:1px solid var(--rule-2)}
  .bar-label{font-size:12.5px;color:var(--ink-2)}
  .bar-label b{color:var(--ink);font-weight:600;font-family:var(--mono);
    margin-right:7px}
  .track{position:relative;height:22px}
  .track:before{content:"";position:absolute;left:50%;top:-4px;bottom:-4px;
    width:1px;background:var(--grid)}
  .bar{position:absolute;top:3px;height:16px;border-radius:3px}
  .bar.pos{left:50%;background:var(--blue);border-radius:0 4px 4px 0}
  .bar.neg{right:50%;background:var(--red);border-radius:4px 0 0 4px}
  .bar-val{font-size:12.5px;text-align:right}

  /* cards */
  .card{border:1px solid var(--rule);border-radius:10px;background:var(--surface);
    padding:20px 22px;margin-bottom:12px}
  .card h3{margin:0;font-size:15px;display:flex;align-items:center;gap:10px;
    flex-wrap:wrap}
  .card .meta{color:var(--ink-3);font-size:12px;margin-top:6px}
  .slots{margin-top:14px;display:grid;gap:9px}
  .slot{display:grid;grid-template-columns:168px 1fr;gap:12px;font-size:13px;
    align-items:baseline}
  .slot .sk{font-size:10.5px;letter-spacing:.07em;text-transform:uppercase;
    color:var(--ink-3);font-weight:600;padding-top:2px}
  .pending{color:var(--ink-3);font-style:italic}

  details{border:1px solid var(--rule);border-radius:10px;background:var(--surface);
    padding:0 22px}
  details summary{cursor:pointer;padding:16px 0;font-size:13.5px;color:var(--ink-2);
    list-style:none}
  details summary::-webkit-details-marker{display:none}
  details summary:before{content:"+ ";color:var(--brass);font-weight:700}
  details[open] summary:before{content:"– "}
  details .inner{padding-bottom:18px}

  footer{margin-top:64px;padding-top:22px;border-top:1px solid var(--rule);
    color:var(--ink-3);font-size:12px;line-height:1.75}
  footer b{color:var(--ink-2);font-weight:600}

  .tip{position:fixed;pointer-events:none;opacity:0;transition:opacity .09s;
    background:#000;border:1px solid var(--rule);border-radius:7px;
    padding:8px 11px;font-size:12px;z-index:99;max-width:260px;
    box-shadow:0 10px 32px rgba(0,0,0,.6)}
  .tip .t{color:var(--ink-3);font-size:10.5px;letter-spacing:.07em;
    text-transform:uppercase;font-weight:600;margin-bottom:3px}

  @media (max-width:760px){
    .wrap{padding:0 16px 72px}
    .slot{grid-template-columns:1fr;gap:2px}
    .bar-row{grid-template-columns:110px 1fr 64px}
    .scroll{overflow-x:auto}
  }
</style>
</head>
<body>
<div class="wrap">

<header>
  <div class="mark">Market <em>Monitor</em></div>
  <div class="sub">
    <span><span class="dot"></span>__GENERATED__</span>
    <span>__NSCREEN__ equities · __NCRYPTO__ perps</span>
    <span class="dim">every figure below links to or derives from a primary source</span>
  </div>
</header>

<div id="kpis" class="kpis"></div>

<section>
  <div class="eyebrow">Surfaced</div>
  <h2>Position brief</h2>
  <p class="lede">Filings that cleared the tier gate <em>and</em> whose price
     hasn't already reacted. An empty section is the normal state.</p>
  <div id="briefs"></div>
</section>

<section>
  <div class="eyebrow">Group strength</div>
  <h2>Relative strength by tier</h2>
  <p class="lede">Median three-month return against QQQ, per tier. Median rather
     than mean so one outlier can't carry a group.</p>
  <div class="chart" id="tierchart"></div>
</section>

<section>
  <div class="eyebrow">Phase screen</div>
  <h2>Equities</h2>
  <p class="lede">Computed from price only. Click any column to sort.
     Relative strength is excess return against QQQ.</p>
  <div class="tbl-wrap scroll"><table id="screen"></table></div>
</section>

<section>
  <div class="eyebrow">Perpetuals</div>
  <h2>Crypto</h2>
  <p class="lede">Funding is annualised from the hourly rate. Heavily positive
     funding means longs are paying to stay long — crowded, not strong.</p>
  <div class="tbl-wrap scroll"><table id="crypto"></table></div>
</section>

<section>
  <div class="eyebrow">Ahead</div>
  <h2>Calendar</h2>
  <p class="lede">Every date here is <strong>derived</strong>, never confirmed —
     projected from the cadence of past item&nbsp;2.02 filings.</p>
  <div class="tbl-wrap scroll"><table id="calendar"></table></div>
</section>

<section>
  <div class="eyebrow">Lead time</div>
  <h2>Policy &amp; regulation</h2>
  <p class="lede">Federal Register filings touching names you hold or watch.
     A <strong>proposed</strong> rule with an open comment period is the earliest
     machine-readable signal there is; a final rule is already news.</p>
  <div id="policy"></div>
</section>

<section>
  <div class="eyebrow">Book</div>
  <h2>Exposure</h2>
  <div id="exposure"></div>
</section>

<section>
  <div class="eyebrow">Filter audit</div>
  <h2>What was thrown away</h2>
  <p class="lede">Kept deliberately. Without it you can't tell a strict filter
     from a broken one.</p>
  <div id="discards"></div>
</section>

<footer id="foot"></footer>
</div>

<div class="tip" id="tip"></div>
<script>
const DATA = __DATA__;
const $ = (s)=>document.querySelector(s);
const el = (t,c,h)=>{const n=document.createElement(t); if(c)n.className=c;
  if(h!==undefined)n.innerHTML=h; return n;};
const PH = Object.assign(__PHASE__, {
  high:['critical','!'], medium:['warning','•'], routine:['neutral','·']});
const fmtPct=(v,d=1)=>v===null||v===undefined?'<span class="dim">·</span>'
  :`<span class="num ${v>0?'up':v<0?'down':'muted'}">${v>0?'+':''}${v.toFixed(d)}%</span>`;
const fmtNum=(v,d=2)=>v===null||v===undefined?'<span class="dim">·</span>'
  :`<span class="num">${v.toLocaleString(undefined,{minimumFractionDigits:d,maximumFractionDigits:d})}</span>`;
const usd=(v)=>'$'+Math.round(v).toLocaleString();

/* ---------- tooltip ---------- */
const tip=$('#tip');
function showTip(e,title,body){
  tip.innerHTML=`<div class="t">${title}</div>${body}`;
  tip.style.opacity=1;
  const r=tip.getBoundingClientRect();
  let x=e.clientX+14, y=e.clientY+14;
  if(x+r.width>innerWidth-8) x=e.clientX-r.width-14;
  if(y+r.height>innerHeight-8) y=e.clientY-r.height-14;
  tip.style.left=x+'px'; tip.style.top=y+'px';
}
const hideTip=()=>tip.style.opacity=0;

/* ---------- sparkline ---------- */
function spark(points,w=76,h=20){
  if(!points||points.length<3) return '';
  const lo=Math.min(...points), hi=Math.max(...points), span=(hi-lo)||1;
  const d=points.map((p,i)=>{
    const x=(i/(points.length-1))*w, y=h-((p-lo)/span)*h;
    return `${i?'L':'M'}${x.toFixed(1)},${y.toFixed(1)}`;}).join('');
  const rising=points[points.length-1]>=points[0];
  const col=rising?'var(--good-text)':'var(--critical)';
  const lx=w, ly=h-((points[points.length-1]-lo)/span)*h;
  return `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" aria-hidden="true"
    style="display:block;overflow:visible">
    <path d="${d}" fill="none" stroke="${col}" stroke-width="2"
      stroke-linejoin="round" stroke-linecap="round" opacity=".85"/>
    <circle cx="${lx}" cy="${ly.toFixed(1)}" r="2.1" fill="${col}"/></svg>`;
}

/* ---------- KPIs ---------- */
(function(){
  const t=DATA.tiers, s=DATA.screen, c=DATA.crypto;
  const worst=Object.entries(t).sort((a,b)=>a[1].median_rs_3m-b[1].median_rs_3m)[0];
  const best=Object.entries(t).sort((a,b)=>b[1].median_rs_3m-a[1].median_rs_3m)[0];
  const nbreak=s.filter(r=>r.phase==='breaking down').length;
  const nlead=s.filter(r=>r.phase==='leading').length;
  const btc=c.find(x=>x.asset==='BTC');
  const crowded=c.filter(x=>x.crowding==='crowded long').map(x=>x.asset);
  const surfaced=DATA.briefs.length;
  const exp=DATA.positions;
  const tiles=[
    ['Strongest tier',
      `${best[0]} ${best[1].median_rs_3m>0?'+':''}${best[1].median_rs_3m}%`,
      DATA.tier_names[best[0]]||''],
    ['Weakest tier',
      `${worst[0]} ${worst[1].median_rs_3m>0?'+':''}${worst[1].median_rs_3m}%`,
      `${worst[1].median_from_high}% from its highs`],
    ['Phase split', `${nlead} / ${nbreak}`, 'leading vs breaking down'],
    ['BTC 24h', btc?`${btc.day_pct>0?'+':''}${btc.day_pct}%`:'·',
      btc?`$${Math.round(btc.mark).toLocaleString()} · ${crowded.length?crowded.join(', ')+' crowded long':'funding neutral'}`:''],
    ['Briefs on file', String(surfaced), 'days with something above threshold'],
  ];
  $('#kpis').innerHTML=tiles.map(([k,v,m])=>{
    const cls=v.includes('-')?'down':v.includes('+')?'up':'';
    return `<div class="kpi"><div class="k">${k}</div>
      <div class="v num ${cls}">${v}</div><div class="m">${m}</div></div>`;
  }).join('');
})();

/* ---------- briefs ---------- */
(function(){
  const box=$('#briefs');
  if(!DATA.briefs.length){
    box.innerHTML=`<div class="card"><div class="muted">Nothing above threshold.
      That is the normal state — a page every day would be a page you stop reading.</div></div>`;
    return;
  }
  box.innerHTML=DATA.briefs.map(b=>{
    const lines=b.body.split('\n');
    const head=lines.find(l=>l.startsWith('## '))||'';
    const m=head.replace('## ','').split(' — ');
    const tkr=m[0]||'', tier=m[1]||'';
    const st=PH[tier]?PH[tier]:['neutral','·'];
    const get=(label)=>{
      const l=lines.find(x=>x.startsWith(`**${label}**`));
      if(!l) return null;
      return l.replace(/\*\*.*?\*\*\s*—\s*/,'').replace(/\s{2}$/,'');
    };
    const itemline=lines.find(l=>l.startsWith('Items '))||'';
    const url=(itemline.match(/\((https?:\/\/[^)]+)\)/)||[])[1];
    const md=(s)=>s?s.replace(/_(.+?)_/g,'<span class="pending">$1</span>'):'';
    return `<div class="card">
      <h3><span class="tkr">${tkr}</span>
        <span class="badge b-${st[0]}"><i>${st[1]}</i>${tier}</span>
        <span class="dim" style="font-weight:400;font-size:12.5px">${b.date}</span></h3>
      <div class="meta">${itemline.replace(/\[filing\]\([^)]+\)/,
        url?`<a href="${url}" target="_blank" rel="noopener">filing ↗</a>`:'')}</div>
      <div class="slots">
        <div class="slot"><div class="sk">What happened</div><div>${md(get('What happened'))||'·'}</div></div>
        <div class="slot"><div class="sk">Who's exposed</div><div>${md(get("Who's exposed"))||'·'}</div></div>
        <div class="slot"><div class="sk">Already priced in</div><div>${md(get("What's already priced in"))||'·'}</div></div>
        <div class="slot"><div class="sk">Next on the calendar</div><div>${md(get('Next on the calendar'))||'·'}</div></div>
      </div></div>`;
  }).join('');
})();

/* ---------- tier chart (signed changes -> bars about zero) ---------- */
(function(){
  const t=DATA.tiers;
  const max=Math.max(...Object.values(t).map(v=>Math.abs(v.median_rs_3m)),5);
  $('#tierchart').innerHTML=Object.entries(t).map(([k,v])=>{
    const w=(Math.abs(v.median_rs_3m)/max)*50;
    const pos=v.median_rs_3m>=0;
    return `<div class="bar-row" data-tier="${k}">
      <div class="bar-label"><b>${k}</b>${DATA.tier_names[k]||''}</div>
      <div class="track"><div class="bar ${pos?'pos':'neg'}" style="width:${w}%"></div></div>
      <div class="bar-val">${fmtPct(v.median_rs_3m)}</div></div>`;
  }).join('');
  document.querySelectorAll('.bar-row').forEach(row=>{
    const k=row.dataset.tier, v=t[k];
    row.addEventListener('mousemove',e=>showTip(e,`Tier ${k}`,
      `${DATA.tier_names[k]||''}<br>${v.names} names<br>
       median 3m vs QQQ <b>${v.median_rs_3m>0?'+':''}${v.median_rs_3m}%</b><br>
       median ${v.median_from_high}% from 52w high<br>
       ${v.leading} leading · ${v.breaking_down} breaking down`));
    row.addEventListener('mouseleave',hideTip);
  });
})();

/* ---------- sortable tables ---------- */
function sortable(tableEl, cols, rows, defaultKey, defaultDir){
  let key=defaultKey, dir=defaultDir||-1;
  function draw(){
    const sorted=[...rows].sort((a,b)=>{
      const x=a[key], y=b[key];
      if(x===null||x===undefined) return 1;
      if(y===null||y===undefined) return -1;
      if(typeof x==='string') return dir*x.localeCompare(y);
      return dir*(x-y);
    });
    tableEl.innerHTML=
      `<thead><tr>${cols.map(c=>
        `<th class="${c.l?'l':''}" data-k="${c.k}">${c.t}${
          c.k===key?`<span class="ar">${dir<0?'▼':'▲'}</span>`:''}</th>`).join('')}</tr></thead>`+
      `<tbody>${sorted.map(r=>`<tr>${cols.map(c=>
        `<td class="${c.l?'l':''}">${c.f(r)}</td>`).join('')}</tr>`).join('')}</tbody>`;
    tableEl.querySelectorAll('th').forEach(th=>th.addEventListener('click',()=>{
      const k=th.dataset.k;
      if(k===key) dir=-dir; else {key=k; dir=-1;}
      draw();
    }));
  }
  draw();
}

/* equities */
sortable($('#screen'), [
  {k:'ticker',t:'Ticker',l:1,f:r=>`<span class="tkr">${r.ticker}</span>`},
  {k:'tier',t:'Tier',l:1,f:r=>`<span class="tierchip">${r.tier}</span>`},
  {k:'phase',t:'Phase',l:1,f:r=>{const s=PH[r.phase]||['neutral','·'];
    return `<span class="badge b-${s[0]}"><i>${s[1]}</i>${r.phase}</span>`;}},
  {k:'close',t:'Last',f:r=>fmtNum(r.close)},
  {k:'spark',t:'60d',f:r=>spark(r.spark)},
  {k:'rs_1m',t:'1m vs QQQ',f:r=>fmtPct(r.rs_1m)},
  {k:'rs_3m',t:'3m vs QQQ',f:r=>fmtPct(r.rs_3m)},
  {k:'rs_6m',t:'6m vs QQQ',f:r=>fmtPct(r.rs_6m)},
  {k:'from_high',t:'From high',f:r=>fmtPct(r.from_high)},
  {k:'vol_20',t:'20d vol',f:r=>r.vol_20==null?'<span class="dim">·</span>'
    :`<span class="num muted">${r.vol_20.toFixed(1)}%</span>`},
  {k:'days_to_earnings',t:'Earnings',f:r=>r.days_to_earnings==null
    ?`<span class="dim" title="${r.cal_note||''}">·</span>`
    :`<span class="num ${r.days_to_earnings<=14?'up':'muted'}">${r.days_to_earnings}d</span>`},
], DATA.screen, 'rs_3m', -1);

/* crypto */
sortable($('#crypto'), [
  {k:'asset',t:'Asset',l:1,f:r=>`<span class="tkr">${r.asset}</span>`},
  {k:'crowding',t:'Crowding',l:1,f:r=>{
    const s=r.crowding==='crowded long'?'warning':r.crowding==='crowded short'?'warning':'neutral';
    const i=r.crowding==='neutral'?'—':'!';
    return `<span class="badge b-${s}"><i>${i}</i>${r.crowding}</span>`;}},
  {k:'mark',t:'Mark',f:r=>fmtNum(r.mark, r.mark>1000?0:2)},
  {k:'spark',t:'60d',f:r=>spark(r.spark)},
  {k:'day_pct',t:'24h',f:r=>fmtPct(r.day_pct)},
  {k:'excess_vs_btc_pct',t:'vs BTC',f:r=>fmtPct(r.excess_vs_btc_pct)},
  {k:'funding_annual_pct',t:'Funding /yr',f:r=>fmtPct(r.funding_annual_pct)},
  {k:'oi_notional_usd',t:'Open interest',f:r=>r.oi_notional_usd==null?'·'
    :`<span class="num">$${(r.oi_notional_usd/1e6).toFixed(0)}m</span>`},
  {k:'premium_bps',t:'Premium',f:r=>r.premium_bps==null?'·'
    :`<span class="num muted">${r.premium_bps>0?'+':''}${r.premium_bps.toFixed(1)}bp</span>`},
], DATA.crypto, 'oi_notional_usd', -1);

/* calendar — confirmed where it exists, derived where it doesn't */
sortable($('#calendar'), [
  {k:'ticker',t:'Ticker',l:1,f:r=>`<span class="tkr">${r.ticker}</span>`},
  {k:'source',t:'Basis',l:1,f:r=>r.source==='confirmed'
    ?`<span class="badge b-good"><i>✓</i>confirmed</span>`
    :`<span class="badge b-neutral"><i>~</i>derived</span>`},
  {k:'date',t:'Date',l:1,f:r=>`<span class="num">${r.date||'·'}</span>`},
  {k:'days_away',t:'In',f:r=>r.days_away==null?'·'
    :`<span class="num ${r.days_away<=14?'up':''}">${r.days_away}d</span>`},
  {k:'when',t:'When',l:1,f:r=>r.when?`<span class="muted">${r.when}</span>`
    :'<span class="dim">·</span>'},
  {k:'eps_forecast',t:'Consensus',f:r=>r.eps_forecast
    ?`<span class="num">${r.eps_forecast}</span>`:'<span class="dim">·</span>'},
  {k:'n_estimates',t:'Estimates',f:r=>r.n_estimates==null?'<span class="dim">·</span>'
    :`<span class="num ${r.n_estimates<=3?'down':'muted'}">${r.n_estimates}</span>`},
], DATA.calendar, 'days_away', 1);

/* policy */
(function(){
  const d=DATA.policy||[];
  if(!d.length){$('#policy').innerHTML=
    `<div class="card"><span class="muted">Nothing on file.</span></div>`;return;}
  const today=new Date().toISOString().slice(0,10);
  const open=d.filter(x=>x.comments_close&&x.comments_close>=today);
  const rank={'Proposed Rule':'b-good','Presidential Document':'b-warning',
              'Notice':'b-neutral','Rule':'b-warning'};
  const card=(x)=>`<div class="card">
    <h3><span class="badge ${rank[x.type]||'b-neutral'}"><i>§</i>${x.type}</span>
      <span class="dim" style="font-weight:400;font-size:12.5px">${x.published}</span>
      ${x.comments_close?`<span class="badge b-good"><i>⏳</i>comments close ${x.comments_close}</span>`:''}
    </h3>
    <div style="margin-top:9px;font-size:14px">
      <a href="${x.url}" target="_blank" rel="noopener">${x.title}</a></div>
    <div class="meta">${x.agency}</div>
    <div class="slots"><div class="slot"><div class="sk">Names in its path</div>
      <div>${x.exposed.map(t=>`<span class="tierchip" style="margin-right:4px">${t}</span>`).join('')}</div>
    </div></div></div>`;
  $('#policy').innerHTML=
    `<div class="meta" style="margin:-6px 0 14px;color:var(--ink-2)">
       ${d.length} documents in the last 45 days · <b>${open.length}</b> still open
       for comment</div>`+
    (open.length?open.slice(0,6).map(card).join(''):'')+
    `<details><summary>${d.length-open.length} more — closed or no comment period</summary>
     <div class="inner scroll"><table><thead><tr><th class="l">Type</th>
     <th class="l">Published</th><th class="l">Title</th><th class="l">Agency</th>
     </tr></thead><tbody>${d.filter(x=>!open.includes(x)).map(x=>
       `<tr><td class="l muted">${x.type}</td><td class="l num muted">${x.published}</td>
        <td class="l"><a href="${x.url}" target="_blank" rel="noopener">${x.title}</a></td>
        <td class="l muted">${x.agency}</td></tr>`).join('')}</tbody></table></div></details>`;
})();

/* ---------- exposure ---------- */
(function(){
  const p=DATA.positions, open=(p.positions||[]).filter(x=>!x.closed);
  if(!open.length && !p.prop_exposure_usd){
    $('#exposure').innerHTML=`<div class="card"><div class="muted">No positions on
      file yet. The tier caps and the total-exposure view turn on once there are.</div>
      <div class="meta">Caps: short swing 15–25% · long swing 20–30% · investment 50–60% ·
      5% maximum per name.</div></div>`;
    return;
  }
  const groups={};
  open.forEach(x=>{const k=x.group||(x.kind==='crypto'?'crypto':'ungrouped');
    groups[k]=(groups[k]||0)+x.size_usd;});
  if(p.prop_exposure_usd) groups['prop / futures']=p.prop_exposure_usd;
  const total=Object.values(groups).reduce((a,b)=>a+b,0);
  const rows=Object.entries(groups).sort((a,b)=>b[1]-a[1]);
  $('#exposure').innerHTML=`<div class="chart">${rows.map(([k,v])=>{
    const share=v/total*100;
    return `<div class="bar-row"><div class="bar-label"><b>${share.toFixed(0)}%</b>${k}</div>
      <div class="track" style="--x:0"><div class="bar pos" style="left:0;width:${share}%"></div></div>
      <div class="bar-val"><span class="num">${usd(v)}</span></div></div>`;}).join('')}
    <div style="padding-top:12px;color:var(--ink-2);font-size:12.5px">
      Total ${usd(total)} across ${rows.length} groups.
      ${rows[0][1]/total>=0.5?`<span class="down">${(rows[0][1]/total*100).toFixed(0)}%
      sits in ${rows[0][0]} — that is one bet, not a portfolio.</span>`:''}
    </div></div>`;
})();

/* ---------- discards ---------- */
(function(){
  const d=DATA.discards;
  if(!d.length){$('#discards').innerHTML=
    `<div class="card"><span class="muted">Nothing filtered yet.</span></div>`;return;}
  $('#discards').innerHTML=d.map(day=>`<details><summary>${day.date} — ${day.rows.length}
    dropped</summary><div class="inner scroll"><table><thead><tr>
    <th class="l">Ticker</th><th class="l">Items</th><th class="l">Why it was dropped</th>
    <th class="l">What it was</th></tr></thead><tbody>${
    day.rows.map(r=>`<tr>${r.slice(0,4).map((c,i)=>
      `<td class="l ${i>1?'muted':''}">${c}</td>`).join('')}</tr>`).join('')}
    </tbody></table></div></details>`).join('');
})();

/* ---------- footer ---------- */
$('#foot').innerHTML=`
  <b>Where every number comes from.</b><br>
  Filings and items — SEC EDGAR daily index and the submissions API, forms 8-K and
  6-K. Item codes verified against SEC's own Form 8-K.<br>
  Prices and relative strength — daily closes, excess return measured against QQQ,
  volatility sized per name on its own prior 60 sessions.<br>
  Perpetual funding, open interest and premium — Hyperliquid's public info endpoint.<br>
  Calendar — <b>confirmed</b> dates from Nasdaq's public earnings calendar,
  carrying the scheduled session and consensus EPS. Beyond the confirmation
  horizon rows fall back to a date <b>derived</b> from past item&nbsp;2.02
  cadence, and every row says which it is.<br>
  Policy — the Federal Register API, gated on title and abstract and on the
  issuing agency. Full-text matching alone returns roughly five times the volume
  and most of it is noise.<br><br>
  <b>What this page does not do.</b> It does not rank, recommend, or score anything
  as a buy. There is no verdict field anywhere in the data model — only facts,
  measurements and what changed.<br>
  Generated ${DATA.generated}.`;
</script>
</body>
</html>
"""


def render(data: dict) -> str:
    html = HTML
    html = html.replace("__TITLE__", "Market Monitor")
    html = html.replace("__GENERATED__", data["generated"])
    html = html.replace("__NSCREEN__", str(len(data["screen"])))
    html = html.replace("__NCRYPTO__", str(len(data["crypto"])))
    html = html.replace("__PHASE__", json.dumps(
        {k: list(v) for k, v in PHASE_STATUS.items()}))
    html = html.replace("__DATA__", json.dumps(data, separators=(",", ":")))
    return html


def main() -> int:
    data = collect()
    OUT.write_text(render(data))
    kb = OUT.stat().st_size / 1024
    print(f"wrote {OUT} ({kb:.0f} KB, self-contained)")
    print(f"  {len(data['screen'])} equities, {len(data['crypto'])} perps, "
          f"{len(data['calendar'])} calendar rows, {len(data['briefs'])} briefs, "
          f"{sum(len(d['rows']) for d in data['discards'])} discards")
    return 0


if __name__ == "__main__":
    sys.exit(main())
