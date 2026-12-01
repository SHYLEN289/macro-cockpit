#!/usr/bin/env python3
"""Builds docs/fomc.json: past FOMC statements, a sentence/phrase comparison of each
statement against the one before, and the Fed's rate projections (the dot plot medians).

Sources (all free and official):
  - Fed statements: federalreserve.gov press releases (public domain)
  - Dot plot medians: FRED series FEDTARMD / FEDTARMDLR, read as they stood on each meeting day
  - Dot distribution (the actual dots): the Fed's projection tables page, parsed if the layout allows

Never raises. Writes what it has plus a list of errors. Standard library only.

  python scripts/fomc.py            full refresh
  python scripts/fomc.py --watch    only runs on an FOMC decision day (for the 2pm checks)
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
        "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28"]
SEP_MONTHS = (3, 6, 9, 12)
KEEP = 9  # statements kept on the page

HAWK = {"remains elevated": 1, "somewhat elevated": .6, "inflation has moved up": 1, "firming": 1.5, "higher for longer": 1.5,
        "remains tight": 1, "upside risks": 1, "strong": .4, "solid": .4, "robust": .4, "raise the target range": 2,
        "increase the target range": 2, "accumulation of more information": .0}
DOVE = {"has eased": 1.5, "roughly in balance": 1, "attentive to risks": 1, "downside risks": 1,
        "reduce the target range": 2, "reduce the policy rate": 1.5, "lower the target range": 2, "cooled": 1, "softened": 1,
        "slowed": .7, "moderated": .7, "weakened": 1, "additional adjustments": 1, "may soon be appropriate": 1.5,
       }
# The lesson's own phrases, tracked across statements. (label, kind, substrings to look for)
TRACK = [
    ("Inflation remains elevated", "hawk", ["remains elevated"]),
    ("Further policy firming may be appropriate", "hawk", ["policy firming"]),
    ("Keep rates higher for longer", "hawk", ["higher for longer"]),
    ("Labor market remains tight", "hawk", ["remains tight", "labor market is tight"]),
    ("Inflation has eased", "dove", ["has eased", "eased substantially"]),
    ("Risks roughly in balance", "dove", ["roughly in balance"]),
    ("Attentive to risks to the labor market", "dove", ["attentive to risks to the labor", "risks to the labor market"]),
    ("May soon be appropriate to reduce the rate", "dove", ["may soon be appropriate", "additional adjustments", "reduce the target range"]),
]


def get(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def frac(s):
    s = s.strip().replace(" ", "")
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


def statement_paras(page):
    i = page.find('id="article"')
    body = page[i:] if i >= 0 else page
    paras = []
    for m in re.finditer(r"<p[^>]*>(.*?)</p>", body, re.S | re.I):
        t = tag_strip(m.group(1))
        low = t.lower()
        if not t or len(t) < 25:
            continue
        if any(k in low for k in ("media inquiries", "implementation note", "last update", "for release at", "board of governors of the federal reserve system, 20th")):
            continue
        paras.append(t)
    return paras


def sentences(paras):
    out = []
    for p in paras:
        for s in re.split(r"(?<=[.;])\s+(?=[A-Z])", p):
            s = s.strip()
            if s:
                out.append(s)
    return out


def _found(t, table):
    ks = [k for k in table if k in t]
    # drop a phrase if a longer matched phrase already contains it, or it overlaps in meaning
    return [k for k in ks if not any(k != o and k in o for o in ks)]


def score_text(t):
    t = t.lower()
    h = sum(HAWK[k] for k in _found(t, HAWK))
    d = sum(DOVE[k] for k in _found(t, DOVE))
    return h, d


def hits(t):
    t = t.lower()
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


def parse_statement(date, page, url):
    paras = statement_paras(page)
    text = " ".join(paras)
    rate = None
    m = re.search(r"target range for the federal funds rate (?:at|to) ([\d\-/ ]+?) to ([\d\-/ ]+?) percent", text)
    if m:
        try:
            rate = [frac(m.group(1)), frac(m.group(2))]
        except Exception:
            rate = None
    vote = None
    m = re.search(r"by an? (\d+)\s*[–\-]\s*(\d+) vote", text)
    if m:
        vote = [int(m.group(1)), int(m.group(2))]
    low = text.lower()
    return {"date": date, "url": url, "paras": paras, "rate": rate, "vote": vote,
            "dissent_hawk": "preferred to raise" in low or "preferred to increase" in low,
            "dissent_dove": "preferred to lower" in low or "preferred to reduce" in low or "preferred a" in low and "cut" in low,
            "phr": [any(s in low for s in subs) for _, _, subs in TRACK]}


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
        for o in old:  # pair each old sentence with its most similar new one, if they are alike enough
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
            if m and 1.0 <= float(m.group(1)) <= 7.0 and all(re.fullmatch(r"\d*", c.replace("–", "")) for c in r[1:5]) and len(r) >= 4:
                data.append([float(m.group(1))] + [int(c) if c.isdigit() else 0 for c in r[1:5]])
            elif not data and any(re.search(r"20\d\d", c) for c in r):
                head = r
        if len(data) >= 6 and sum(sum(d[1:]) for d in data) >= 30:
            best = (head, data)
            break
    if not best:
        return None
    head, data = best
    years = re.findall(r"20\d\d", " ".join(head or []))
    cols = (years[:3] if len(years) >= 3 else []) + ["LR"]
    if len(cols) < 4:
        return None
    return {cols[i]: {f"{d[0]:.3f}".rstrip("0").rstrip("."): d[i + 1] for d in data if d[i + 1]} for i in range(4)}


def build_sep(key, dates, errors):
    sep = []
    sep_dates = [d for d in dates if int(d[5:7]) in SEP_MONTHS]
    try:
        rows = fred_vintages("FEDTARMD", key, "2024-01-01")
        lr = fred_vintages("FEDTARMDLR", key, "2024-01-01")
    except Exception as e:
        errors.append(f"Dot plot medians (FRED): {type(e).__name__} {str(e)[:90]}")
        return sep
    for d in sep_dates:
        med = medians_on(rows, d)
        yrs = {k[:4]: v for k, v in med.items() if int(k[:4]) >= int(d[:4])}
        if not yrs:
            continue
        lrv = medians_on(lr, d)
        e = {"date": d, "med": dict(sorted(yrs.items())), "lr": (list(lrv.values()) or [None])[-1], "dots": None}
        sep.append(e)
    return sep[-6:]


def add_dots(sep, old, errors):
    oldd = {s["date"]: s.get("dots") for s in (old or {}).get("sep", [])}
    for s in sep:
        if oldd.get(s["date"]):
            s["dots"] = oldd[s["date"]]
            continue
        try:
            page = get("https://www.federalreserve.gov/monetarypolicy/fomcprojtabl%s.htm" % s["date"].replace("-", ""))
            s["dots"] = parse_dots(page)
        except Exception as e:
            errors.append(f"Dot distribution {s['date']}: {type(e).__name__} {str(e)[:60]}")
        time.sleep(1)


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
        return (dt.datetime.utcnow() - dt.timedelta(hours=5)).date().isoformat()


def main():
    if "--demo" in sys.argv:
        demo()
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
            old = json.loads(OUT.read_text())
        except Exception:
            old = None
    have = {s["date"]: s for s in (old or {}).get("statements", [])}
    wanted = [d for d in dates if d <= today][-KEEP:]
    stm = []
    for d in wanted:
        if d in have and have[d].get("paras"):
            stm.append(have[d])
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
    sep = []
    key = os.environ.get("FRED_API_KEY", "").strip()
    if key:
        sep = build_sep(key, [d for d in dates if d <= today] , errors)
        add_dots(sep, old, errors)
    else:
        errors.append("FRED_API_KEY not set, so the dot plot medians are skipped.")
        sep = (old or {}).get("sep", [])
    nxt = next((d for d in dates if d >= today), None)
    out = {"mode": "live", "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"), "next_decision": nxt,
           "statements": stm, "diffs": diffs, "sep": sep, "track": [[l, k] for l, k, _ in TRACK], "errors": errors}
    if not stm and old:  # keep what we had if the Fed site could not be reached
        out["statements"], out["diffs"] = old.get("statements", []), old.get("diffs", {})
        errors.append("No statements could be loaded, so the previous ones were kept.")
    OUT.write_text(json.dumps(out, indent=1))
    print(f"fomc.json: {len(stm)} statements, {len(sep)} projections, {len(errors)} errors")


def demo():
    base = ["The Committee decided to maintain the target range for the federal funds rate at 4 to 4-1/4 percent.",
            "Economic activity has been expanding at a solid pace.", "Inflation remains elevated.",
            "The Committee judges that the risks to achieving its employment and inflation goals are roughly in balance."]
    news = ["The Committee decided to maintain the target range for the federal funds rate at 4 to 4-1/4 percent.",
            "Economic activity has been expanding at a moderate pace.", "Inflation has eased substantially but remains somewhat above target.",
            "The Committee is attentive to risks to the labor market. It may soon be appropriate to reduce the policy rate."]
    mk = lambda d, s: {"date": d, "url": "#", "paras": s, "rate": [4.0, 4.25], "vote": [12, 0], "dissent_hawk": False, "dissent_dove": False,
                       "phr": [any(x in " ".join(s).lower() for x in subs) for _, _, subs in TRACK]}
    a, b = mk("2026-09-16", base), mk("2026-10-28", news)
    out = {"mode": "demo", "generated_at": "DEMO", "next_decision": "2026-12-09", "statements": [a, b], "diffs": {b["date"]: compare(a, b)},
           "sep": [{"date": "2026-06-17", "med": {"2026": 3.6, "2027": 3.4, "2028": 3.1}, "lr": 3.0, "dots": {"2026": {"3.375": 4, "3.625": 9, "3.875": 5, "4.125": 1}, "2027": {"3.125": 3, "3.375": 6, "3.625": 5, "3.875": 3, "4.125": 2}, "2028": {"2.875": 4, "3.125": 6, "3.375": 5, "3.625": 3, "3.875": 1}, "LR": {"2.875": 3, "3.0": 9, "3.125": 3, "3.375": 2, "3.625": 2}}},
                   {"date": "2026-09-16", "med": {"2026": 3.9, "2027": 3.6, "2028": 3.1}, "lr": 3.0, "dots": {"2026": {"3.625": 3, "3.875": 10, "4.125": 5, "4.375": 1}, "2027": {"3.125": 2, "3.375": 3, "3.625": 7, "3.875": 5, "4.125": 2}, "2028": {"2.875": 3, "3.125": 6, "3.375": 6, "3.625": 3, "3.875": 1}, "LR": {"2.875": 3, "3.0": 8, "3.125": 4, "3.375": 2, "3.625": 2}}}],
           "track": [[l, k] for l, k, _ in TRACK], "errors": []}
    OUT.write_text(json.dumps(out, indent=1))
    print("wrote demo fomc.json")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:  # never break the workflow
        print("fomc step crashed:", e)
