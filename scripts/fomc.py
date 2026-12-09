#!/usr/bin/env python3
"""Builds docs/fomc.json: past FOMC statements, sentence/phrase comparison of each
statement against the one before, clean Fed stance evolution, and dot plot medians.

Sources (all free and official):
  - Fed statements: federalreserve.gov press releases (public domain)
  - Dot plot medians: FRED series FEDTARMD / FEDTARMDLR
  - Dot distribution (the actual dots): the Fed's projection tables page

Never raises. Writes what it has plus a list of errors. Standard library only.

  python scripts/fomc.py            full refresh
  python scripts/fomc.py --watch    only runs on an FOMC decision day (for 2pm checks)
  python scripts/fomc.py --demo     sample content, no network
"""
import datetime as dt
import difflib
import html as htmlmod
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "docs" / "fomc.json"
UA = {"User-Agent": "Mozilla/5.0 (macro-cockpit fomc bot)"}

# Decision days (day 2 of each meeting). The statement is released at 2:00 pm ET that day.
PAST = ["2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
        "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09"]
SEP_MONTHS = (3, 6, 9, 12)
KEEP = 9  # statements kept on the page

HAWK = {
    "inflation remains elevated": 1.2, "somewhat elevated": .6, "inflation has moved up": 1,
    "firming": 1.5, "higher for longer": 1.5, "remains tight": 1, "upside risks": 1,
    "strong": .4, "solid": .4, "robust": .4, "raise the target range": 2,
    "increase the target range": 2, "timelier return": 1.2, "deliver price stability": 1.2,
    "preferred to raise": 1.8, "did not support inclusion of an easing bias": 1.4,
    "accumulation of more information": .4,
}
DOVE = {
    "has eased": 1.5, "roughly in balance": 1, "attentive to risks": .7, "downside risks": 1,
    "reduce the target range": 2, "reduce the policy rate": 1.5, "lower the target range": 2,
    "cooled": 1, "softened": 1, "slowed": .7, "moderated": .7, "weakened": 1,
    "additional adjustments": 1, "may soon be appropriate": 1.5, "preferred to lower": 1.8,
}

# Context-aware regex phrase tracker across statements: (label, kind, regex_patterns)
TRACK = [
    ("Inflation remains elevated", "hawk", [r"inflation\b[^.;]{0,45}(?:remains|somewhat)\s+elevated", r"elevated relative to[^.;]{0,30}2 percent"]),
    ("Hike or hawkish urgency", "hawk", [r"decided to (?:raise|increase)", r"policy firming", r"preferred to raise", r"timel(?:y|ier) return[^.;]{0,40}2 percent"]),
    ("Deliver price stability / supply shocks", "hawk", [r"deliver price stability", r"supply shocks", r"higher for longer"]),
    ("Strong / resilient activity", "hawk", [r"expanding at a (?:strong|solid) pace", r"spending has been resilient", r"remains tight"]),
    ("Inflation has eased", "dove", [r"inflation has eased", r"eased substantially", r"further progress on inflation"]),
    ("Labor downside / balanced risks", "dove", [r"roughly in balance", r"downside risks to employment", r"attentive to the risks to both sides"]),
    ("Cut or easing bias", "dove", [r"decided to (?:lower|reduce)", r"additional adjustments", r"may soon be appropriate", r"preferred to lower"]),
    ("Ample reserves / reserve purchases", "dove", [r"conclude the reduction", r"initiate purchases of shorter-term", r"maintaining ample reserves"]),
]

FOOTER_FRAG = ("media inquiries", "implementation note", "last update", "for release at",
               "board of governors of the federal reserve", "20th street and constitution")


def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def norm_dash(s):
    return re.sub(r"[\u2010-\u2015\u2212]", "-", s or "")


def frac(s):
    s = norm_dash(s).strip().replace(" ", "")
    if "-" in s and "/" in s:
        w, f = s.split("-", 1)
        n, d = f.split("/")
        return float(w) + float(n) / float(d)
    if "/" in s:
        n, d = s.split("/")
        return float(n) / float(d)
    return float(s)


def tag_strip(s):
    return re.sub(r"\s+", " ", htmlmod.unescape(re.sub(r"<[^>]+>", " ", s))).strip()


def clean_paras(paras):
    out = []
    for t in paras or []:
        t = re.sub(r"\s+", " ", t).strip()
        low = t.lower()
        if not t or len(t) < 25:
            continue
        if any(k in low for k in FOOTER_FRAG):
            continue
        out.append(t)
    return out


def statement_paras(page):
    i = page.find('id="article"')
    body = page[i:] if i >= 0 else page
    return clean_paras([tag_strip(m.group(1)) for m in re.finditer(r"<p[^>]*>(.*?)</p>", body, re.S | re.I)])


def sentences(paras):
    out = []
    for p in paras:
        # Require a lowercase char, digit, or ')' before '.' so middle initials ("Beth M. Hammack") never split
        for s in re.split(r"(?<=[a-z0-9)][.;])\s+(?=[A-Z])", p):
            s = s.strip()
            if s:
                out.append(s)
    return out


def _found(t, table):
    ks = [k for k in table if k in t]
    return [k for k in ks if not any(k != o and k in o for o in ks)]


def score_text(t):
    t = norm_dash(t).lower()
    h = sum(HAWK[k] for k in _found(t, HAWK))
    d = sum(DOVE[k] for k in _found(t, DOVE))
    return h, d


def hits(t):
    t = norm_dash(t).lower()
    return [("hawk", k) for k in _found(t, HAWK) if HAWK[k] > 0] + [("dove", k) for k in _found(t, DOVE)]


def tone_of_change(prev, curr):
    """Positive = more hawkish. Added hawkish words and removed dovish words push it up."""
    ph, pd = score_text(prev or "")
    ch, cd = score_text(curr or "")
    return round((ch - ph) - (cd - pd), 2)


def word_diff(a, b):
    A, B = a.split(), b.split()
    sm = difflib.SequenceMatcher(None, A, B, autojunk=False)
    toks = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            toks.append(["=", " ".join(A[i1:i2])])
        else:
            if i2 > i1:
                toks.append(["-", " ".join(A[i1:i2])])
            if j2 > j1:
                toks.append(["+", " ".join(B[j1:j2])])
    return toks


def _count_names(seg):
    cleaned = re.sub(r",?\s*(?:Vice\s+)?Chair\b", "", seg)
    parts = [p.strip() for p in re.split(r"\s*;\s*|\s*,\s*(?:and\s+)?|\s+\band\b\s+", cleaned) if len(p.strip()) > 3]
    return len(parts)


def _count_dissents(text):
    ma = re.search(r"Voting against (?:this|the monetary policy) action (?:was|were)\s+(.+)$", text)
    if not ma:
        return 0
    ag_cnt = 0
    segs = re.split(r"\s*;\s*(?:and\s+)?|\s+at this meeting,\s*(?:and\s+)?", ma.group(1))
    for c in segs:
        head = c.split(", who ", 1)[0].strip()
        if head:
            ag_cnt += max(1, _count_names(head))
    return ag_cnt


def parse_vote(text):
    m = re.search(r"by an?\s+(\d+)\s*[–\-]\s*(\d+)\s+vote", norm_dash(text))
    if m:
        return [int(m.group(1)), int(m.group(2))]
    mf = re.search(r"Voting for the monetary policy action (?:was|were)\s+(.+?)(?=\s+Voting against|\s*$)", text)
    if not mf:
        return None
    for_cnt = _count_names(mf.group(1).rstrip("."))
    ag_cnt = _count_dissents(text)
    return [for_cnt, ag_cnt] if for_cnt else None


def parse_stance(text, rate, dh, dd, dc=0):
    low = norm_dash(text).lower()
    if "decided to raise" in low or "decided to increase" in low:
        action = "Hike +25bp"
    elif "decided to lower" in low or "decided to reduce" in low:
        action = "Cut -25bp"
    elif "decided to maintain" in low:
        action = "Hold"
    else:
        action = "Unclear"

    if "strong pace" in low:
        growth = "Strong pace"
    elif "solid pace" in low:
        growth = "Solid pace"
    elif "moderate pace" in low:
        growth = "Moderate pace"
    elif "downside risks to employment rose" in low:
        growth = "Job downside risk"
    else:
        growth = "Steady"

    if "supply shocks" in low:
        infl = "Elevated · supply shocks"
    elif "deliver price stability" in low or "timelier return" in low:
        infl = "Elevated · firm on 2%"
    elif re.search(r"inflation\b[^.;]{0,45}elevated", low):
        infl = "Elevated"
    elif "has eased" in low:
        infl = "Easing"
    else:
        infl = "Elevated uncertainty" if "uncertainty" in low else "2% target"

    if "accumulation of more information" in low:
        guid = "Data-dependent hold"
    elif "extent and timing of additional adjustments" in low:
        guid = "Evaluating cut pace"
    elif "additional adjustments" in low:
        guid = "Easing bias"
    elif "timely return" in low or "timelier return" in low:
        guid = "Restrictive urgency"
    elif "deliver price stability" in low:
        guid = "Price-stability commitment"
    else:
        guid = "Watch incoming data"

    if "conclude the reduction" in low:
        bs = "Ending QT Dec 1"
    elif "initiate purchases of shorter-term" in low:
        bs = "T-bill buys (ample reserves)"
    elif "ample reserves" in low:
        bs = "Ample reserves policy"
    else:
        bs = "—"

    ag = []
    if dh or "preferred to raise" in low or "did not support inclusion of an easing bias" in low:
        ag.append("hawk dissents")
    if dd or "preferred to lower" in low:
        ag.append("dove dissents")
    if ag:
        diss = f"{dc} " + ", ".join(ag) if dc else ", ".join(ag)
    else:
        diss = "None" if "voting for" in low else "Unanimous / omitted"

    tone = "hawk" if (action.startswith("Hike") or dh or "deliver price stability" in low or "timelier return" in low) else ("dove" if (action.startswith("Cut") or dd) else "neutral")
    return {"action": action, "growth": growth, "inflation": infl, "guidance": guid, "bs": bs, "dissents": diss, "tone": tone}


def build_stmt_obj(date, paras, url):
    paras = clean_paras(paras)
    text = " ".join(paras)
    norm_txt = norm_dash(text)
    rate = None
    m = re.search(
        r"target range for the federal funds rate(?:\s+by\s+[\d\-/ ]+\s+(?:percentage|basis)\s+points?)?\s+(?:at|to)\s+([\d\-/ ]+?)\s+to\s+([\d\-/ ]+?)\s+percent",
        norm_txt,
        re.I,
    )
    if m:
        try:
            rate = [frac(m.group(1)), frac(m.group(2))]
        except Exception:
            rate = None
    vote = parse_vote(text)
    dc = vote[1] if vote else _count_dissents(text)
    low = norm_txt.lower()
    dh = "preferred to raise" in low or "preferred to increase" in low or "did not support inclusion of an easing bias" in low
    dd = "preferred to lower" in low or "preferred to reduce" in low or ("preferred a" in low and "cut" in low)
    phr = [any(re.search(pat, low) for pat in pats) for _, _, pats in TRACK]
    return {
        "date": date, "url": url, "paras": paras, "rate": rate, "vote": vote,
        "dissent_hawk": dh, "dissent_dove": dd, "phr": phr,
        "stance": parse_stance(text, rate, dh, dd, dc),
    }


def parse_statement(date, page, url):
    return build_stmt_obj(date, statement_paras(page), url)


def compare(prev, cur):
    A, B = sentences(prev["paras"]), sentences(cur["paras"])
    sm = difflib.SequenceMatcher(None, A, B, autojunk=False)
    items, same = [], 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            same += i2 - i1
            continue
        old, new = A[i1:i2], B[j1:j2]
        used = set()
        for o in old:
            best, bj = 0.0, None
            for j, n in enumerate(new):
                if j in used:
                    continue
                r = difflib.SequenceMatcher(None, o.lower().split(), n.lower().split(), autojunk=False).ratio()
                if r > best:
                    best, bj = r, j
            if bj is not None and best >= 0.45:
                used.add(bj)
                items.append({"type": "chg", "tokens": word_diff(o, new[bj]), "tone": tone_of_change(o, new[bj])})
            else:
                items.append({"type": "del", "text": o, "tone": tone_of_change(o, "")})
        for j, n in enumerate(new):
            if j not in used:
                items.append({"type": "add", "text": n, "tone": tone_of_change("", n)})
    for it in items:
        txt = " ".join(t[1] for t in it["tokens"]) if it["type"] == "chg" else it["text"]
        it["hits"] = [h[1] for h in hits(txt)][:4]
    net = sum(i["tone"] for i in items)
    rc = None
    if prev.get("rate") and cur.get("rate"):
        d = (cur["rate"][1] - prev["rate"][1]) * 100
        rc = round(d)
        net += 3 if d > 0 else -3 if d < 0 else 0
    if cur.get("dissent_hawk") and not prev.get("dissent_hawk"):
        net += 1
    if cur.get("dissent_dove") and not prev.get("dissent_dove"):
        net -= 1
    net = round(net, 2)
    label = "More hawkish" if net >= 1 else "More dovish" if net <= -1 else "Little changed"
    return {"prev_date": prev["date"], "date": cur["date"], "same": same, "items": items, "rate_change_bp": rc, "score": net, "label": label,
            "n_changed": len(items)}


# ---- dot plot ----------------------------------------------------------------------------
def fred_vintages(sid, key, start):
    q = urllib.parse.urlencode({"series_id": sid, "api_key": key, "file_type": "json", "observation_start": start,
                                "realtime_start": "2024-01-01", "realtime_end": "9999-12-31", "limit": 100000})
    data = json.loads(get("https://api.stlouisfed.org/fred/series/observations?" + q))
    return [o for o in data["observations"] if o["value"] not in (".", "")]


def medians_on(rows, day):
    out = {}
    for o in rows:
        if o["realtime_start"] <= day <= o["realtime_end"]:
            out[o["date"]] = float(o["value"])
    return out


def parse_dots(page):
    """Try to read the distribution table (Figure 3.E). Returns {year: {rate: count}} or None."""
    best = None
    for tm in re.finditer(r"<table.*?</table>", page, re.S | re.I):
        rows = []
        for rm in re.finditer(r"<tr.*?</tr>", tm.group(0), re.S | re.I):
            cells = [tag_strip(c) for c in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", rm.group(0), re.S | re.I)]
            if cells:
                rows.append(cells)
        if len(rows) < 8:
            continue
        data, head = [], None
        for r in rows:
            m = re.match(r"^(\d\.\d{1,3})", r[0])
            if m and 1.0 <= float(m.group(1)) <= 7.0 and len(r) >= 5:
                cleaned = [norm_dash(c).strip() for c in r[1:]]
                if all(re.fullmatch(r"(?:\d+|-+)?", c) for c in cleaned):
                    nums = [int(c) if c.isdigit() else 0 for c in cleaned]
                    data.append([float(m.group(1))] + nums[:5])
            elif not data and any(re.search(r"20\d\d", c) for c in r):
                head = r
        if len(data) >= 6 and sum(sum(d[1:]) for d in data) >= 30:
            best = (head, data)
            break
    if not best:
        return None
    head, data = best
    ncols = min(len(data[0]) - 1, 5)
    years = re.findall(r"20\d\d", " ".join(head or []))
    ny = max(3, ncols - 1)
    cols = (years[:ny] if len(years) >= ny else []) + ["LR"]
    if len(cols) < 4:
        return None
    ncols = min(ncols, len(cols))
    return {cols[i]: {f"{d[0]:.3f}".rstrip("0").rstrip("."): d[i + 1] for d in data if d[i + 1]} for i in range(ncols)}


def _median_from_dots(dist):
    """Compute midpoint median from a {rate_str: count} dot distribution."""
    vals = []
    for k, n in (dist or {}).items():
        vals.extend([float(k)] * int(n))
    if not vals:
        return None
    vals.sort()
    m = len(vals)
    med = vals[m // 2] if m % 2 else (vals[m // 2 - 1] + vals[m // 2]) / 2.0
    return round(med, 1)


def build_sep(key, dates, errors):
    sep = []
    sep_dates = [d for d in dates if int(d[5:7]) in SEP_MONTHS]
    rows, lr = [], []
    if key:
        try:
            rows = fred_vintages("FEDTARMD", key, "2024-01-01")
            lr = fred_vintages("FEDTARMDLR", key, "2024-01-01")
        except Exception as e:
            errors.append(f"Dot plot medians (FRED): {type(e).__name__} {str(e)[:90]}")
    for d in sep_dates[-6:]:
        med = medians_on(rows, d) if rows else {}
        yrs = {k[:4]: v for k, v in med.items() if int(k[:4]) >= int(d[:4])}
        lrv = medians_on(lr, d) if lr else {}
        sep.append({"date": d, "med": dict(sorted(yrs.items())), "lr": (list(lrv.values()) or [None])[-1], "dots": None})
    return sep


def add_dots(sep, old, errors):
    old_by = {s["date"]: s for s in (old or {}).get("sep", [])}
    for s in sep:
        prev_s = old_by.get(s["date"]) or {}
        if prev_s.get("dots"):
            s["dots"] = prev_s["dots"]
        else:
            try:
                page = get("https://www.federalreserve.gov/monetarypolicy/fomcprojtabl%s.htm" % s["date"].replace("-", ""))
                s["dots"] = parse_dots(page)
            except Exception as e:
                errors.append(f"Dot distribution {s['date']}: {type(e).__name__} {str(e)[:60]}")
            time.sleep(1)
        if not s["med"] and s.get("dots"):
            s["med"] = {y: _median_from_dots(dist) for y, dist in sorted(s["dots"].items()) if y != "LR" and _median_from_dots(dist) is not None}
            if s["lr"] is None and s["dots"].get("LR"):
                s["lr"] = _median_from_dots(s["dots"]["LR"])
        if not s["med"] and prev_s.get("med"):
            s["med"] = prev_s["med"]
        if s["lr"] is None and prev_s.get("lr") is not None:
            s["lr"] = prev_s["lr"]


# ---- main --------------------------------------------------------------------------------
def decision_dates():
    ds = set(PAST)
    try:
        cal = json.loads((ROOT / "calendar.json").read_text())
        for m in cal.get("fomc", []):
            ds.add(m["end"])
    except Exception:
        pass
    return sorted(ds)


def et_today():
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        now_utc = dt.datetime.now(dt.timezone.utc)
        return (now_utc - dt.timedelta(hours=5)).date().isoformat()


def resolve_out():
    if "--out" in sys.argv:
        i = sys.argv.index("--out")
        if i + 1 < len(sys.argv):
            return Path(sys.argv[i + 1])
    return OUT


def main():
    out_path = resolve_out()
    if "--demo" in sys.argv:
        demo(out_path)
        return
    today = et_today()
    dates = decision_dates()
    if "--watch" in sys.argv and today not in dates:
        print("not a decision day, nothing to do")
        return
    errors = []
    old = None
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:
            old = None
    have = {s["date"]: s for s in (old or {}).get("statements", [])}
    wanted = [d for d in dates if d <= today][-KEEP:]
    stm = []
    for d in wanted:
        if d in have and have[d].get("paras"):
            # Re-parse cached paragraphs cleanly so parser upgrades apply immediately without extra Fed requests
            stm.append(build_stmt_obj(d, have[d]["paras"], have[d].get("url", "")))
            continue
        url = "https://www.federalreserve.gov/newsevents/pressreleases/monetary%sa.htm" % d.replace("-", "")
        try:
            s = parse_statement(d, get(url), url)
            if not s["paras"]:
                raise ValueError("no text found on the page")
            stm.append(s)
        except Exception as e:
            if not (d == today and "404" in str(e)):
                errors.append(f"Statement {d}: {type(e).__name__} {str(e)[:70]}")
        time.sleep(1)
    diffs = {}
    for a, b in zip(stm, stm[1:]):
        diffs[b["date"]] = compare(a, b)
    key = os.environ.get("FRED_API_KEY", "").strip()
    sep = build_sep(key, [d for d in dates if d <= today], errors)
    add_dots(sep, old, errors)
    sep = [s for s in sep if s.get("med") or s.get("dots")]
    if not sep and old and old.get("sep"):
        sep = old["sep"]
    if not key:
        errors.append("FRED_API_KEY not set — dot medians taken from Fed table where available.")
    nxt = next((d for d in dates if d >= today), None)
    out = {"mode": "live", "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "next_decision": nxt,
           "statements": stm, "diffs": diffs, "sep": sep, "track": [[l, k] for l, k, _ in TRACK], "errors": errors}
    if not stm and old:
        out["statements"], out["diffs"] = old.get("statements", []), old.get("diffs", {})
        errors.append("No statements could be loaded, so the previous ones were kept.")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"fomc.json: {len(stm)} statements, {len(sep)} projections, {len(errors)} errors")


def demo(out_path=None):
    out_path = out_path or OUT
    base = ["The Committee decided to maintain the target range for the federal funds rate at 4 to 4-1/4 percent.",
            "Economic activity has been expanding at a solid pace.", "Inflation remains elevated.",
            "The Committee judges that the risks to achieving its employment and inflation goals are roughly in balance."]
    news = ["The Committee decided to maintain the target range for the federal funds rate at 4 to 4-1/4 percent.",
            "Economic activity has been expanding at a moderate pace.", "Inflation has eased substantially but remains somewhat above target.",
            "The Committee is attentive to the risks to both sides of its dual mandate. It may soon be appropriate to reduce the policy rate."]
    a = build_stmt_obj("2026-09-16", base, "#")
    b = build_stmt_obj("2026-10-28", news, "#")
    out = {"mode": "demo", "generated_at": "DEMO", "next_decision": "2026-12-09", "statements": [a, b], "diffs": {b["date"]: compare(a, b)},
           "sep": [{"date": "2026-06-17", "med": {"2026": 3.6, "2027": 3.4, "2028": 3.1}, "lr": 3.0, "dots": {"2026": {"3.375": 4, "3.625": 9, "3.875": 5, "4.125": 1}, "2027": {"3.125": 3, "3.375": 6, "3.625": 5, "3.875": 3, "4.125": 2}, "2028": {"2.875": 4, "3.125": 6, "3.375": 5, "3.625": 3, "3.875": 1}, "LR": {"2.875": 3, "3.0": 9, "3.125": 3, "3.375": 2, "3.625": 2}}},
                   {"date": "2026-09-16", "med": {"2026": 3.9, "2027": 3.6, "2028": 3.1}, "lr": 3.0, "dots": {"2026": {"3.625": 3, "3.875": 10, "4.125": 5, "4.375": 1}, "2027": {"3.125": 2, "3.375": 3, "3.625": 7, "3.875": 5, "4.125": 2}, "2028": {"2.875": 3, "3.125": 6, "3.375": 6, "3.625": 3, "3.875": 1}, "LR": {"2.875": 3, "3.0": 8, "3.125": 4, "3.375": 2, "3.625": 2}}}],
           "track": [[l, k] for l, k, _ in TRACK], "errors": []}
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"wrote demo fomc.json -> {out_path}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the workflow
        print("fomc step crashed:", e)
