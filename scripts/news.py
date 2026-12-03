#!/usr/bin/env python3
"""Builds docs/news.json: trader-filtered headlines grouped by macro topic,
cockpit live context, and a structured daily NQ/ES briefing via the free Gemini API.

Never raises: if anything fails, it writes what it has plus a list of errors,
so the workflow keeps working. Standard library only.

Usage:  python scripts/news.py                  (live; summary if GEMINI_API_KEY is set)
        python scripts/news.py --demo           (sample content, no network)
        python scripts/news.py --demo --out x   (write to custom path)
"""
import datetime as dt
import email.utils
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "news.json"
DATA_JSON = ROOT / "docs" / "data.json"
UA = {"User-Agent": "Mozilla/5.0 (macro-cockpit news bot)"}
MODELS = [
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-latest",
    "gemini-flash-lite-latest",
]
PER_SECTION = 14


def _ny_now():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/New_York"))
    except Exception:
        now_utc = dt.datetime.now(dt.timezone.utc)
        yr = now_utc.year
        mar1 = dt.datetime(yr, 3, 1, 7, tzinfo=dt.timezone.utc)
        dst_start = mar1 + dt.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        nov1 = dt.datetime(yr, 11, 1, 6, tzinfo=dt.timezone.utc)
        dst_end = nov1 + dt.timedelta(days=(6 - nov1.weekday()) % 7)
        offset = -4 if dst_start <= now_utc < dst_end else -5
        return now_utc.astimezone(dt.timezone(dt.timedelta(hours=offset)))

GN = "https://news.google.com/rss/search?hl=en-US&gl=US&ceid=US:en&q="
SITES = (
    " (site:reuters.com OR site:cnbc.com OR site:bloomberg.com OR site:wsj.com"
    " OR site:marketwatch.com OR site:barrons.com OR site:ft.com OR site:apnews.com)"
)


def gnews(q):
    return GN + urllib.parse.quote(q + " when:1d")


def gs(q):
    return gnews("(" + q + ")" + SITES)


# Noise headlines that frequently sneak into general business RSS feeds
EXCLUDE_RE = re.compile(
    r"\b("
    r"print edition|crossword|wordle|horoscope|obituar|lottery|recipe|"
    r"mlb|nfl|nba|nhl|ncaa|premier league|champions league|golf|tennis|"
    r"recalls?\s+over|vehicle recall|class[- ]action|former executive.?s lawsuit|"
    r"ultra-processed foods|cracker barrel|best credit cards|podcast:|watch live"
    r")\b",
    re.I,
)

# section id -> (title, feeds[(label, url)], must-contain keywords or None)
SECTIONS = {
    "fed": ("Fed and rates", [
        ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
        ("Fed Speeches", "https://www.federalreserve.gov/feeds/speeches.xml"),
        ("Google News", gs('"Federal Reserve" OR FOMC OR Powell OR "Fed governor" OR "Treasury yields" OR "Treasury auction" OR "rate cut" OR "rate hike"')),
    ], [
        "fed", "fomc", "powell", "yield", "treasury", "auction", "rate cut", "rate hike",
        "interest rate", "monetary policy", "waller", "williams", "bowman", "bostic",
        "kashkari", "daly", "goolsbee", "barkin", "jefferson", "barr", "kugler", "schmid",
    ]),
    "econ": ("Economy and data", [
        ("CNBC economy", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
        ("Google News", gs('CPI OR PCE OR payrolls OR NFP OR "jobless claims" OR ADP OR GDP OR ISM OR PMI OR JOLTS OR "retail sales" OR PPI OR "US economy"')),
    ], [
        "cpi", "pce", "inflation", "payroll", "nfp", "jobs", "unemployment", "claims",
        "adp", "gdp", "ism", "pmi", "jolts", "retail sales", "ppi", "manufacturing",
        "services", "housing", "consumer", "spending", "recession", "economy",
        "economic", "deficit", "growth", "tariff", "labor", "hirings", "hiring",
    ]),
    "fx": ("Global, FX and credit", [
        ("Google News", gs('"dollar index" OR DXY OR yen OR BOJ OR ECB OR BOE OR PBOC OR yuan OR "high yield" OR "credit spreads" OR sovereign OR gold')),
    ], [
        "dollar", "dxy", "yen", "jpy", "boj", "ecb", "boe", "euro", "sterling",
        "yuan", "pboc", "fx", "currency", "credit", "junk", "high yield", "spread",
        "repo", "liquidity", "bank", "gold", "sovereign", "yield",
    ]),
    "mega": ("Index heavyweights & semis", [
        ("Google News", gs("Nvidia OR NVDA OR Microsoft OR MSFT OR Apple OR AAPL OR Amazon OR AMZN OR Broadcom OR AVGO")),
        ("Google News", gs('Alphabet OR Google OR GOOGL OR Meta OR META OR Tesla OR TSLA OR TSMC OR semiconductor OR "AI chips"')),
    ], [
        "nvidia", "nvda", "microsoft", "msft", "apple", "aapl", "amazon", "amzn",
        "alphabet", "google", "googl", "meta ", "meta's", "tesla", "tsla", "broadcom",
        "avgo", "tsmc", "tsm", "semiconductor", "chip", "nasdaq", "ai ", "guidance", "earnings",
    ]),
    "macro": ("Oil, tariffs and geopolitics", [
        ("Google News", gs('tariffs OR sanctions OR "trade war" OR Ukraine OR "Middle East" OR Iran OR China OR Taiwan')),
        ("Google News", gs('"oil prices" OR OPEC OR WTI OR Brent OR "crude oil" OR "natural gas"')),
    ], [
        "tariff", "sanction", "trade", "ukraine", "russia", "middle east", "iran",
        "israel", "gaza", "china", "taiwan", "oil", "opec", "wti", "brent", "crude",
        "natural gas", "energy", "shipping", "copper",
    ]),
    "mkts": ("Market wrap & breadth", [
        ("CNBC markets", "https://www.cnbc.com/id/15839069/device/rss/rss.html"),
        ("Google News", gs('"Wall Street" OR Nasdaq OR "S&P 500" OR "stock futures" OR VIX OR Russell OR "sector rotation" OR earnings')),
    ], [
        "s&p", "nasdaq", "dow", "russell", "futures", "stocks", "equities", "wall street",
        "vix", "volatility", "rally", "selloff", "sell-off", "slump", "yield", "treasury",
        "earnings", "guidance", "tech", "semiconductor", "rotation", "breadth", "etf", "market",
    ]),
}

MEGA = ["NVDA", "MSFT", "AAPL", "AMZN", "GOOGL", "META", "TSLA", "AVGO", "TSM"]


def get(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    return re.sub(r"\s+", " ", s).strip()


def strip_source_suffix(title, src):
    if src:
        suf = " - " + src
        if title.endswith(suf):
            return title[: -len(suf)].strip()
    return re.sub(
        r"\s+-\s+(?:WSJ|Reuters|Bloomberg\.com|CNBC|MarketWatch|Barron's|Financial Times|AP News)$",
        "",
        title,
    ).strip()


def max_age_hours(now_utc):
    # Monday morning (UTC < 15:00) widens window so weekend + Friday evening aren't lost
    if now_utc.weekday() == 0 and now_utc.hour < 15:
        return 60
    return 28


def parse_feed(raw, label):
    out = []
    root = ET.fromstring(raw)
    for it in root.iter():
        tag = it.tag.split("}")[-1]
        if tag not in ("item", "entry"):
            continue
        title = link = pub = src = ""
        for ch in it:
            t = ch.tag.split("}")[-1]
            if t == "title":
                title = clean(ch.text)
            elif t == "link":
                link = (ch.attrib.get("href") or ch.text or "").strip()
            elif t in ("pubDate", "published", "updated", "date") and not pub:
                pub = (ch.text or "").strip()
            elif t == "source":
                src = clean(ch.text)
        if not title or not link:
            continue
        ts = None
        try:
            ts = email.utils.parsedate_to_datetime(pub)
        except Exception:
            try:
                ts = dt.datetime.fromisoformat(pub.replace("Z", "+00:00"))
            except Exception:
                ts = None
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.timezone.utc)
        source = src or label
        out.append({"title": strip_source_suffix(title, source), "url": link, "source": source, "ts": ts})
    return out


def collect(errors):
    now = dt.datetime.now(dt.timezone.utc)
    max_h = max_age_hours(now)
    secs = {}
    for sid, (_title, feeds, must) in SECTIONS.items():
        seen, items = set(), []
        for label, url in feeds:
            try:
                got = parse_feed(get(url), label)
            except Exception as e:
                errors.append(f"News feed failed ({sid}/{label}): {type(e).__name__} {str(e)[:80]}")
                continue
            for g in got:
                if g["ts"] is not None:
                    age_s = (now - g["ts"]).total_seconds()
                    if age_s > max_h * 3600 or age_s < -3600:
                        continue
                low = g["title"].lower()
                if EXCLUDE_RE.search(low):
                    continue
                if must and not any(k in low for k in must):
                    continue
                key = re.sub(r"\W+", "", low)[:64]
                if key in seen:
                    continue
                seen.add(key)
                items.append(g)
        items.sort(key=lambda g: g["ts"] or dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc), reverse=True)
        secs[sid] = items[:PER_SECTION]
    return secs


def fmt_age(ts, now):
    if not ts:
        return "age?"
    mins = max(0, int((now - ts).total_seconds() // 60))
    if mins < 90:
        return f"{mins}m ago"
    hrs = mins / 60
    if hrs < 24:
        return f"{int(round(hrs))}h ago"
    return f"{hrs / 24:.1f}d ago"


def load_cockpit_context():
    if not DATA_JSON.exists():
        return None
    try:
        d = json.loads(DATA_JSON.read_text(encoding="utf-8"))
    except Exception:
        return None
    ny_now = _ny_now()
    ny_today = ny_now.strftime("%Y-%m-%d")
    ny_tomorrow = (ny_now + dt.timedelta(days=1)).strftime("%Y-%m-%d")
    inst = {i.get("id"): i for i in (d.get("instruments") or [])}
    tiles = {t.get("id"): t for t in (d.get("tiles") or [])}
    cal = d.get("calendar") or {}
    cats = []
    rel_match = {
        "claims": ("claims",),
        "nfp": ("jobs report", "nfp", "payroll"),
        "cpi_yoy": ("cpi",),
        "core_pce_mom": ("pce",),
        "ppi_mom": ("ppi",),
        "retail": ("retail",),
    }
    rels = [r for r in (d.get("releases") or []) if r.get("next_expected") is not None]
    for e in cal.get("events") or []:
        ed = e.get("date")
        if ed in (ny_today, ny_tomorrow) and e.get("tier", 3) <= 3:
            tag = "TODAY" if ed == ny_today else "TOMORROW"
            tm = e.get("time") or "all day"
            exp = ""
            en_low = str(e.get("name", "")).lower()
            for r in rels:
                kws = rel_match.get(r.get("id"), ())
                if r.get("next_date") == ed and kws and any(k in en_low for k in kws):
                    val = r["next_expected"]
                    vstr = str(int(val)) if float(val).is_integer() else str(val)
                    exp = f" (est {vstr}{r.get('unit', '')})"
                    break
            cats.append(f"{tag} {tm} ET: {e.get('name')}{exp}")
    nq, es = inst.get("NQ") or {}, inst.get("ES") or {}
    return {
        "as_of": (d.get("meta") or {}).get("as_of"),
        "posture": (d.get("posture") or {}).get("level"),
        "regime": (d.get("regime") or {}).get("label"),
        "nq": {"price": nq.get("price"), "d1": nq.get("d1_pct"), "tilt": nq.get("tilt_label")},
        "es": {"price": es.get("price"), "d1": es.get("d1_pct"), "tilt": es.get("tilt_label")},
        "y10": (tiles.get("y10") or {}).get("value"),
        "dxy": (d.get("dollar") or {}).get("dxy"),
        "wti": (d.get("energy") or {}).get("wti"),
        "vix": (d.get("vol") or {}).get("vix"),
        "vix_state": (d.get("vol") or {}).get("state"),
        "hy_bp": (d.get("credit") or {}).get("bp"),
        "net_liq_tn": (d.get("liquidity") or {}).get("net_tn"),
        "blackout": bool((cal.get("blackout") or {}).get("active")),
        "catalysts": cats[:6],
    }


def load_previous_brief(out_path):
    if not out_path.exists():
        return None
    try:
        old = json.loads(out_path.read_text(encoding="utf-8"))
        s = old.get("summary") or {}
        if not s:
            return None
        titles = []
        for sec in s.get("sections") or []:
            for it in sec.get("items") or []:
                if it.get("title"):
                    titles.append(it["title"])
        return {
            "generated_at": old.get("generated_at"),
            "big_picture": s.get("big_picture", ""),
            "titles": titles[:14],
        }
    except Exception:
        return None


PROMPT = """You are a macro and index-futures desk analyst writing a sharp, high-signal daily news briefing for a trader who executes NQ (Nasdaq-100) and ES (S&P 500) intraday. He wants to rely solely on this briefing every morning/session instead of scrolling news feeds.

Use ONLY the numbered headlines and the live cockpit snapshot below. Do NOT invent numbers, quotes, or events not present in them. If something is missing, say it is unclear. This is context, not trade advice.

LIVE COCKPIT SNAPSHOT:
%s

PREVIOUS BRIEFING (use only to flag what is truly NEW vs continuing):
%s

Return valid JSON ONLY with this exact schema:
{
 "big_picture": "Two crisp sentences: dominant macro narrative today and directional bias for NQ/ES.",
 "session_brief": {
  "headline_driver": "One sentence: single biggest market mover right now with any exact figures from headlines.",
  "overnight_fx": "One sentence: key overnight Asia/Europe, USD/JPY/DXY, global yields, or commodity move from headlines.",
  "what_changed_today": "One sentence: what broke cleanly in the last few hours or changed vs yesterday's brief.",
  "key_risk": "One sentence: main scheduled release or reversal risk for today's session."
 },
 "watch_tickers": ["Up to 7 ticker/macro tags most in play today, e.g. NQ, ES, 10Y, DXY, USD/JPY, NVDA, WTI"],
 "sections": [
  {
   "id": "<one of: fed, econ, fx, mega, macro, mkts>",
   "items": [
    {
     "title": "<6-12 words, punchy>",
     "impact": "high" | "medium" | "low",
     "is_new": true | false,
     "assets": ["1-4 tags like NQ, ES, 10Y, DXY, WTI, NVDA"],
     "what_changed": "<One direct sentence with concrete figures/facts from headlines>",
     "nq_es": "<One sentence: exact NQ vs ES sensitivity and why>",
     "approach": "<One actionable intraday note: what level/data to respect or wait for>",
     "horizon": "short" | "long" | "both",
     "tone": "bullish" | "bearish" | "mixed" | "neutral",
     "refs": [<headline numbers>]
    }
   ]
  }
 ]
}

Rules:
- Rank items within each section with HIGH-impact and freshest headlines ([<6h ago]) first.
- Merge duplicate headlines about the same event into one item.
- Skip administrative filler or non-market fluff (keep 1 to 4 genuinely relevant items per section; skip a section if empty or noise).
- In "fx", cover dollar/yen/BOJ/ECB/China/credit spreads when present in headlines.
- In "mega", name tickers when relevant (watch list: %s).
- Keep language direct, crisp, zero filler prose, no textbook definitions.

HEADLINES (newest first per section, timestamps included):
%s
"""


def format_cockpit_text(ctx):
    if not ctx:
        return "Unavailable"
    nq, es = ctx["nq"], ctx["es"]
    parts = [
        f"Posture: {ctx.get('posture')} | Regime: {ctx.get('regime')} | As-of: {ctx.get('as_of')}",
        f"NQ: {nq.get('price')} ({nq.get('d1')}% 1d, tilt {nq.get('tilt')}) | ES: {es.get('price')} ({es.get('d1')}% 1d, tilt {es.get('tilt')})",
        f"10Y: {ctx.get('y10')} | VIX: {ctx.get('vix')} ({ctx.get('vix_state')}) | DXY: {ctx.get('dxy')} | WTI: ${ctx.get('wti')} | HY: {ctx.get('hy_bp')} bp | Net Liq: ${ctx.get('net_liq_tn')}T",
        f"Fed blackout active: {ctx.get('blackout')}",
        "Upcoming calendar catalysts: " + ("; ".join(ctx.get("catalysts") or []) or "None in next 48h"),
    ]
    return "\n".join(parts)


def build_prompt(secs, ctx, prev_brief):
    now = dt.datetime.now(dt.timezone.utc)
    lines, idx = [], {}
    n = 0
    for sid, items in secs.items():
        if not items:
            continue
        lines.append(f"[{sid}] {SECTIONS[sid][0]}")
        for g in items:
            n += 1
            idx[n] = g
            lines.append(f"{n}. [{fmt_age(g['ts'], now)}] {g['title']} ({g['source']})")
    prev_txt = "None"
    if prev_brief:
        prev_txt = (
            f"Generated {prev_brief['generated_at']}: {prev_brief['big_picture']} | "
            f"Prior items: {'; '.join(prev_brief['titles'])}"
        )
    return PROMPT % (format_cockpit_text(ctx), prev_txt, ", ".join(MEGA), "\n".join(lines)), idx


def call_gemini(prompt, key, errors):
    import time
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.25},
    }).encode()
    retryable = list(MODELS)
    for rnd in (1, 2):
        if rnd == 2:
            if not retryable:
                break
            time.sleep(15)
        next_round = []
        for model in retryable:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            req = urllib.request.Request(url, data=body, headers={
                "Content-Type": "application/json", "x-goog-api-key": key})
            try:
                with urllib.request.urlopen(req, timeout=90) as r:
                    data = json.loads(r.read())
                text = data["candidates"][0]["content"]["parts"][0]["text"]
                text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
                return json.loads(text), model
            except urllib.error.HTTPError as e:
                raw_err = e.read().decode("utf-8", "ignore")
                msg = ""
                try:
                    msg = json.loads(raw_err).get("error", {}).get("message", "")
                except Exception:
                    msg = re.sub(r"\s+", " ", raw_err).strip()
                errors.append(f"Gemini {model} (pass {rnd}): HTTP {e.code} {msg[:70]}".strip())
                if e.code in (429, 500, 502, 503, 504):
                    next_round.append(model)
                    time.sleep(2)
            except Exception as e:
                errors.append(f"Gemini {model} (pass {rnd}): {type(e).__name__} {str(e)[:80]}")
        retryable = next_round
    return None, None


IMP_ORDER = {"high": 0, "medium": 1, "low": 2}


def shape_summary(raw, idx):
    secs = []
    for s in raw.get("sections", []):
        sid = s.get("id")
        if sid not in SECTIONS:
            continue
        items = []
        for it in s.get("items", []):
            refs = [r for r in it.get("refs", []) if isinstance(r, int) and r in idx][:4]
            links = [
                {
                    "title": idx[r]["title"],
                    "url": idx[r]["url"],
                    "source": idx[r]["source"],
                    "ts": idx[r]["ts"].isoformat() if idx[r].get("ts") else None,
                }
                for r in refs
            ]
            ts_list = [idx[r]["ts"] for r in refs if idx[r].get("ts") is not None]
            latest_ts = max(ts_list) if ts_list else None
            imp = it.get("impact") if it.get("impact") in ("high", "medium", "low") else "medium"
            assets = [str(a)[:16] for a in (it.get("assets") or []) if a][:4]
            items.append({
                "title": str(it.get("title", ""))[:140],
                "impact": imp,
                "is_new": bool(it.get("is_new", True)),
                "assets": assets,
                "what_changed": str(it.get("what_changed", ""))[:400],
                "nq_es": str(it.get("nq_es", ""))[:400],
                "approach": str(it.get("approach", ""))[:400],
                "horizon": it.get("horizon") if it.get("horizon") in ("short", "long", "both") else "short",
                "tone": it.get("tone") if it.get("tone") in ("bullish", "bearish", "mixed", "neutral") else "neutral",
                "ts": latest_ts.isoformat() if latest_ts else None,
                "links": links,
                "_sort_ts": latest_ts or dt.datetime(2000, 1, 1, tzinfo=dt.timezone.utc),
            })
        items.sort(key=lambda x: (IMP_ORDER.get(x["impact"], 1), -x["_sort_ts"].timestamp()))
        for x in items:
            x.pop("_sort_ts", None)
        if items:
            secs.append({"id": sid, "title": SECTIONS[sid][0], "items": items})
    sb_raw = raw.get("session_brief") or {}
    session_brief = {
        "headline_driver": str(sb_raw.get("headline_driver", ""))[:320],
        "overnight_fx": str(sb_raw.get("overnight_fx", ""))[:320],
        "what_changed_today": str(sb_raw.get("what_changed_today", ""))[:320],
        "key_risk": str(sb_raw.get("key_risk", ""))[:320],
    }
    watch_tickers = [str(w)[:16] for w in (raw.get("watch_tickers") or []) if w][:8]
    return {
        "big_picture": str(raw.get("big_picture", ""))[:500],
        "session_brief": session_brief,
        "watch_tickers": watch_tickers,
        "sections": secs,
    }


def headline_view(secs):
    return [
        {
            "id": sid,
            "title": SECTIONS[sid][0],
            "headlines": [
                {
                    "title": g["title"],
                    "url": g["url"],
                    "source": g["source"],
                    "ts": g["ts"].isoformat() if g["ts"] else None,
                }
                for g in items
            ],
        }
        for sid, items in secs.items()
        if items
    ]


def demo():
    now = dt.datetime.now(dt.timezone.utc)
    t1 = (now - dt.timedelta(hours=1)).isoformat()
    t2 = (now - dt.timedelta(hours=3)).isoformat()
    t3 = (now - dt.timedelta(hours=5)).isoformat()
    return {
        "mode": "demo",
        "model": None,
        "generated_at": now.strftime("%Y-%m-%d %H:%M UTC"),
        "errors": [],
        "cockpit": {
            "as_of": now.strftime("%Y-%m-%d"),
            "posture": "Normal",
            "regime": "risk-on",
            "nq": {"price": 27413.0, "d1": -0.55, "tilt": "Headwind"},
            "es": {"price": 7415.25, "d1": 0.0, "tilt": "Headwind"},
            "y10": "4.93%",
            "dxy": 104.86,
            "wti": 86.73,
            "vix": 18.8,
            "vix_state": "contango",
            "hy_bp": 351,
            "net_liq_tn": 5.83,
            "blackout": True,
            "catalysts": ["TODAY 08:30 am ET: Jobless claims (est 192k)", "TODAY 10:00 am ET: ISM services"],
        },
        "summary": {
            "big_picture": "Sample brief: 10Y yields near 5% and stronger USD/JPY above 160 are pressuring tech multiples ahead of ISM services. Bias leans cautious on NQ relative to ES until yields stabilize.",
            "session_brief": {
                "headline_driver": "Long-end Treasury yields near 5% keep valuation pressure on long-duration growth stocks.",
                "overnight_fx": "USD/JPY pushed past 160 alongside a firmer DXY at 104.86 while crude held near $86.73.",
                "what_changed_today": "Initial claims and ISM services take focus today during the pre-FOMC Fed blackout window.",
                "key_risk": "A hot ISM services prices-paid print could push 10Y yields higher and trigger fast NQ downside breaks.",
            },
            "watch_tickers": ["NQ", "ES", "10Y", "DXY", "USD/JPY", "NVDA", "WTI"],
            "sections": [
                {
                    "id": "fed",
                    "title": "Fed and rates",
                    "items": [{
                        "title": "10Y yield tests 5% handle on hawkish data bets (sample)",
                        "impact": "high",
                        "is_new": True,
                        "assets": ["10Y", "NQ", "ES"],
                        "what_changed": "Repricing toward tighter Fed policy lifted 10Y yields toward 5% ahead of US services data.",
                        "nq_es": "Higher real yields hit NQ first via duration compression while ES finds partial buffer in energy and financials.",
                        "approach": "Wait for the 10:00 ET ISM reaction in 10Y yields before chasing opening NQ strength.",
                        "horizon": "short",
                        "tone": "bearish",
                        "ts": t1,
                        "links": [],
                    }],
                },
                {
                    "id": "fx",
                    "title": "Global, FX and credit",
                    "items": [{
                        "title": "Yen breaks past 160 as dollar index pushes higher (sample)",
                        "impact": "high",
                        "is_new": True,
                        "assets": ["USD/JPY", "DXY", "ES"],
                        "what_changed": "Wide US-Japan yield differentials pushed USD/JPY past 160 and lifted DXY near 105.",
                        "nq_es": "Rapid dollar strength tightens global liquidity conditions and weighs on multinational tech earnings.",
                        "approach": "Watch for BoJ intervention headlines that can whip USD/JPY and trigger sudden cross-asset vol.",
                        "horizon": "short",
                        "tone": "bearish",
                        "ts": t2,
                        "links": [],
                    }],
                },
                {
                    "id": "mega",
                    "title": "Index heavyweights & semis",
                    "items": [{
                        "title": "NVDA: AI demand update vs export scrutiny (sample)",
                        "impact": "medium",
                        "is_new": False,
                        "assets": ["NVDA", "NQ"],
                        "what_changed": "Reports weigh strong data-center chip demand against ongoing export compliance headlines.",
                        "nq_es": "As a top NQ weight, early NVDA relative strength or weakness sets the opening tone for Nasdaq futures.",
                        "approach": "Use NVDA opening range relative to VWAP as an intraday tell for NQ breakouts.",
                        "horizon": "both",
                        "tone": "mixed",
                        "ts": t3,
                        "links": [],
                    }],
                },
            ],
        },
        "headlines": [
            {
                "id": "fed",
                "title": "Fed and rates",
                "headlines": [
                    {"title": "Sample 10Y Treasury yield headline", "url": "https://www.federalreserve.gov", "source": "Reuters", "ts": t1}
                ],
            }
        ],
    }


def resolve_out_path():
    if "--out" in sys.argv:
        i = sys.argv.index("--out")
        if i + 1 < len(sys.argv):
            return Path(sys.argv[i + 1])
    return OUT


def main():
    out_path = resolve_out_path()
    if "--demo" in sys.argv:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(demo(), indent=1), encoding="utf-8")
        print(f"wrote demo news.json -> {out_path}")
        return
    errors = []
    ctx = load_cockpit_context()
    old_doc = None
    if out_path.exists():
        try:
            old_doc = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            old_doc = None
    prev_brief = load_previous_brief(out_path)
    out = {
        "mode": "headlines",
        "model": None,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "errors": errors,
        "cockpit": ctx,
        "summary": None,
        "summary_stale": False,
        "summary_at": None,
        "headlines": [],
    }
    try:
        secs = collect(errors)
        out["headlines"] = headline_view(secs)
        total = sum(len(v) for v in secs.values())
        if total == 0:
            errors.append("No headlines were collected, so the previous news was kept.")
            if old_doc:
                old_doc["errors"] = errors
                out = old_doc
        else:
            key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not key:
                errors.append("No GEMINI_API_KEY secret found, so this shows grouped headlines only.")
            else:
                prompt, idx = build_prompt(secs, ctx, prev_brief)
                raw, model = call_gemini(prompt, key, errors)
                if raw:
                    summ = shape_summary(raw, idx)
                    if summ["sections"]:
                        out["summary"] = summ
                        out["model"] = model
                        out["mode"] = "summary"
                        out["summary_at"] = out["generated_at"]
                    else:
                        errors.append("Gemini replied but the summary had no usable sections.")
            if out["summary"] is None and old_doc and old_doc.get("summary"):
                out["summary"] = old_doc["summary"]
                out["model"] = old_doc.get("model")
                out["summary_stale"] = True
                out["summary_at"] = old_doc.get("summary_at") or old_doc.get("generated_at")
    except Exception as e:
        errors.append(f"News step failed: {type(e).__name__} {str(e)[:100]}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"news.json: mode={out['mode']} headlines={sum(len(s['headlines']) for s in out['headlines'])} errors={len(errors)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the workflow
        print("news step crashed:", e)
