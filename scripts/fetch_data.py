#!/usr/bin/env python3
"""Macro Cockpit data builder.

Pulls free data (FRED + Yahoo Finance), computes the regime read, and writes
docs/data.json for the dashboard page. Standard library only.

    python scripts/fetch_data.py            # live data (needs internet)
    python scripts/fetch_data.py --demo     # synthetic data, no internet

Environment:
    FRED_API_KEY   optional. Without it the script uses FRED's public CSV
                   endpoint, which works but is less official.
"""
import argparse
import concurrent.futures
import csv
import datetime as dt
import io
import json
import math
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import extras  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config.json"
OUT = ROOT / "docs" / "data.json"
HIST = ROOT / "data" / "history.csv"
UA = "Mozilla/5.0 (compatible; macro-cockpit/1.0)"
TODAY = dt.date.today()


# --------------------------------------------------------------------------
# Fetching
# --------------------------------------------------------------------------
def http_get(url, tries=3, timeout=30):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (400, 403, 404):
                break
            time.sleep(1.5 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"GET failed: {last}")


def fetch_fred(sid, start, api_key):
    if api_key:
        q = urllib.parse.urlencode({"series_id": sid, "api_key": api_key,
                                    "file_type": "json", "observation_start": start})
        data = json.loads(http_get("https://api.stlouisfed.org/fred/series/observations?" + q))
        return [(o["date"], float(o["value"])) for o in data["observations"]
                if o["value"] not in (".", "")]
    q = urllib.parse.urlencode({"id": sid, "cosd": start})
    rows = list(csv.reader(http_get("https://fred.stlouisfed.org/graph/fredgraph.csv?" + q).splitlines()))
    return [(r[0], float(r[1])) for r in rows[1:] if len(r) >= 2 and r[1] not in (".", "")]


def fetch_yahoo(sym, rng):
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym, safe="") + f"?range={rng}&interval=1d")
    res = json.loads(http_get(url))["chart"]["result"][0]
    out = {}
    for t, c in zip(res["timestamp"], res["indicators"]["quote"][0]["close"]):
        if c is not None:
            day = dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d")
            out[day] = float(c)
    return sorted(out.items())


def fetch_yahoo_intraday(sym, rng="60d", interval="5m"):
    """Fetch 5m intraday yield bars for ^TNX/^FVX/^TYX (auto-scaled /10 from tenths of pct)."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(sym, safe="") + f"?range={rng}&interval={interval}")
    res = json.loads(http_get(url))["chart"]["result"][0]
    out = []
    for t, c in zip(res.get("timestamp") or [], (res.get("indicators") or {}).get("quote", [{}])[0].get("close") or []):
        if c is not None:
            v = float(c)
            if v > 15.0:
                v /= 10.0
            out.append((int(t), v))
    return out


def fetch_mof_jgb10y():
    """Fetch official daily Japan 10Y JGB yield CSV from Ministry of Finance Japan."""
    url = "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv"
    txt = http_get(url, tries=2, timeout=20)
    rows = list(csv.reader(txt.splitlines()))
    idx10 = None
    out = {}
    for row in rows:
        if not row:
            continue
        if idx10 is None:
            hdr = [c.strip().upper() for c in row]
            if "10Y" in hdr:
                idx10 = hdr.index("10Y")
            continue
        if len(row) <= idx10:
            continue
        ds, vs = row[0].strip().replace("/", "-"), row[idx10].strip()
        if not vs or vs in ("-", "—", "."):
            continue
        parts = ds.split("-")
        if len(parts) == 3 and parts[0].isdigit() and len(parts[0]) == 4:
            iso = f"{int(parts[0]):04d}-{int(parts[1]):02d}-{int(parts[2]):02d}"
            try:
                out[iso] = float(vs)
            except ValueError:
                pass
    return sorted(out.items())


def _parse_boj_xlsx(xlsx_bytes):
    """Extract the weighted-average overnight call rate from a BOJ mutan .xlsx file."""
    with zipfile.ZipFile(io.BytesIO(xlsx_bytes)) as zf:
        ss = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root.findall(".//{*}si"):
                ss.append("".join(t.text or "" for t in si.findall(".//{*}t")))
        sheet_names = sorted(n for n in zf.namelist() if n.startswith("xl/worksheets/sheet") and n.endswith(".xml"))
        if not sheet_names:
            return None
        sroot = ET.fromstring(zf.read(sheet_names[0]))
        rows = []
        for row in sroot.findall(".//{*}row"):
            vals = []
            for c in row.findall("{*}c"):
                t = c.attrib.get("t", "")
                v_el = c.find("{*}v")
                if v_el is None or v_el.text is None:
                    is_el = c.find(".//{*}t")
                    vals.append(is_el.text.strip() if is_el is not None and is_el.text else "")
                elif t == "s":
                    idx = int(v_el.text)
                    vals.append(ss[idx].strip() if 0 <= idx < len(ss) else "")
                else:
                    vals.append(v_el.text.strip())
            if any(vals):
                rows.append(vals)
    # Prefer a row mentioning "Average" (Weighted Average rate); fallback to small numeric rate
    for r_cells in rows:
        joined = " ".join(r_cells).lower()
        if "average" in joined:
            for c in r_cells:
                try:
                    fv = float(c)
                    if -0.5 <= fv <= 5.0:
                        return fv
                except ValueError:
                    pass
    return None


def fetch_boj_mutan():
    """Fetch latest daily BOJ uncollateralized overnight call rate from boj.or.jp XLSX releases."""
    import re
    base = "https://www.boj.or.jp"
    page = http_get(base + "/en/statistics/market/short/mutan/index.htm", tries=2, timeout=20)
    links = re.findall(r'href="(/en/statistics/market/short/mutan/d_release/(?:mp/mp|md/\d{4}/md)(20\d{6})\.xlsx)"', page, re.I)
    out = {}
    seen = set()
    for rel, ymd in links:
        if ymd in seen or len(seen) >= 3:
            continue
        seen.add(ymd)
        iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}"
        try:
            req = urllib.request.Request(base + rel, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as resp:
                val_r = _parse_boj_xlsx(resp.read())
            if val_r is not None:
                out[iso] = val_r
        except Exception:  # noqa: BLE001
            pass
    return sorted(out.items())


def _merge_series(base, extra):
    m = dict(base or [])
    for d, v in extra or []:
        m[d] = v
    return sorted(m.items())


def load_live(cfg):
    key = os.environ.get("FRED_API_KEY", "").strip()
    raw, errors = {}, []
    hy = cfg.get("history_years", {})

    def _one_fred(item):
        k, sid = item
        years = hy.get(k, hy.get("default", 3))
        start = (TODAY - dt.timedelta(days=int(365.25 * years))).isoformat()
        s = fetch_fred(sid, start, key)
        if not s:
            raise RuntimeError("empty series")
        return k, s

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_one_fred, item): item[1] for item in cfg["fred"].items()}
        for fut in concurrent.futures.as_completed(futs):
            sid = futs[fut]
            try:
                k, s = fut.result()
                raw[k] = s
            except Exception as e:  # noqa: BLE001
                errors.append(f"FRED {sid}: {e}")

    yr = cfg.get("yahoo_range", {})
    symbols = dict(cfg["yahoo"])
    for inst in cfg["instruments"]:
        symbols["inst_" + inst["id"]] = inst["yahoo"]

    def _one_yahoo(item):
        k, sym = item
        s = fetch_yahoo(sym, yr.get(k, yr.get("default", "2y")))
        if not s:
            raise RuntimeError("empty series")
        return k, s

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(_one_yahoo, item): item[1] for item in symbols.items()}
        for fut in concurrent.futures.as_completed(futs):
            sym = futs[fut]
            try:
                k, s = fut.result()
                raw[k] = s
            except Exception as e:  # noqa: BLE001
                errors.append(f"Yahoo {sym}: {e}")
    # Daily Japan updates so BOJ / JGB 10Y do not lag 1-2 months behind OECD monthly FRED series
    try:
        jgb = fetch_mof_jgb10y()
        if jgb:
            raw["jp_10y"] = _merge_series(raw.get("jp_10y"), jgb)
            raw["_jp10_src"] = "MOF Daily"
    except Exception as e:  # noqa: BLE001
        errors.append(f"MOF JGB 10Y: {e}")
    try:
        mutan = fetch_boj_mutan()
        if mutan:
            raw["jp_call"] = _merge_series(raw.get("jp_call"), mutan)
            raw["_jpcall_src"] = "BOJ Daily"
    except Exception as e:  # noqa: BLE001
        errors.append(f"BOJ Mutan: {e}")
    iy = {}
    for term, sym in (("5Y", "^FVX"), ("10Y", "^TNX"), ("30Y", "^TYX")):
        try:
            bars = fetch_yahoo_intraday(sym)
            if bars:
                iy[term] = bars
        except Exception:  # noqa: BLE001
            pass
    if iy:
        raw["_intraday_y"] = iy
    return raw, errors


# --------------------------------------------------------------------------
# Demo data (synthetic, clearly flagged in the output)
# --------------------------------------------------------------------------
def bdays(n):
    d, out = TODAY, []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= dt.timedelta(days=1)
    return out[::-1]


def weekly(n):
    d, out = TODAY, []
    while len(out) < n:
        out.append(d.isoformat())
        d -= dt.timedelta(days=7)
    return out[::-1]


def monthly(n):
    y, m, out = TODAY.year, TODAY.month, []
    while len(out) < n:
        out.append(dt.date(y, m, 1).isoformat())
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out[::-1]


def path(n, anchors, vol, rnd):
    """Smooth anchor path plus noise bridged so start and end stay exact."""
    base = []
    for i in range(n):
        f = i / (n - 1)
        for (f0, v0), (f1, v1) in zip(anchors, anchors[1:]):
            if f0 <= f <= f1:
                base.append(v0 + (v1 - v0) * (f - f0) / ((f1 - f0) or 1))
                break
    w, acc = [], 0.0
    for _ in range(n):
        acc += rnd.gauss(0, vol)
        w.append(acc)
    return [base[i] + (w[i] - w[0]) - (w[-1] - w[0]) * i / (n - 1) for i in range(n)]


def load_demo(cfg, scenario="calm"):
    rnd = random.Random(7)
    raw = {}
    S = scenario == "stress"

    def E(calm, stress):
        return stress if S else calm

    def put(k, dates, vals):
        raw[k] = [(d, float(v)) for d, v in zip(dates, vals)]

    D, N = bdays(780), 780
    for k, a, b, v in [("dgs3mo", 4.6, 4.28, .01), ("dgs2", 4.1, E(3.85, 4.30), .02), ("dgs5", 4.0, 3.92, .02),
                       ("dgs7", 4.1, 4.05, .02), ("dgs10", 4.3, E(4.21, 4.63), .02), ("dgs20", 4.6, 4.48, .02),
                       ("dgs30", 4.6, 4.55, .02),
                       ("real5", 1.75, E(1.58, 2.02), .015), ("real7", 1.82, E(1.69, 2.14), .015),
                       ("real10", 1.9, E(1.82, 2.25), .015), ("real20", 2.05, E(1.98, 2.38), .015),
                       ("real30", 2.12, E(2.08, 2.45), .015), ("be5", 2.30, E(2.34, 2.28), .01),
                       ("be10", 2.4, 2.37, .01),
                       ("hy", 3.1, E(3.42, 5.35), .03), ("ig", .85, E(.94, 1.35), .008), ("bbb", 1.05, E(1.18, 1.75), .01),
                       ("bb", 1.9, E(2.21, 3.4), .02), ("b", 3.1, E(3.56, 5.6), .03), ("ccc", 8.0, E(9.12, 13.8), .08),
                       ("vix_f", 15, E(16.2, 27.4), .5), ("vix3m_f", 17, E(17.9, 25.1), .4), ("wti_f", 74, E(78.4, 112.3), .8),
                       ("brent_f", 78, E(82.1, 116.0), .8)]:
        put(k, D, path(N, [(0, a), (1, b)], v, rnd))
    if S:
        for k, delta in [("dgs10", -0.06), ("real10", -0.05), ("dgs2", 0.04)]:
            raw[k][-2] = (raw[k][-2][0], raw[k][-2][1] + delta)
    # 2s10s: inverted for a long stretch, un-inverted since (keeps the re-inversion logic honest)
    D4 = bdays(1040)
    put("t10y2y", D4, path(1040, [(0, -.3), (.35, -.45), (.62, -.05), (.75, .15), (1, E(.36, -.12))], .002, rnd))
    put("t10y3m", D, [dgs10 - dgs3 for (_, dgs10), (_, dgs3) in zip(raw["dgs10"], raw["dgs3mo"])])
    # policy rate: a few cuts, last one roughly five months ago
    hi = [5.5 if i < .45 * N else 5.25 if i < .6 * N else 5.0 if i < .75 * N else 4.75 if i < .85 * N else 4.5
          for i in range(N)]
    put("tar_hi", D, hi)
    put("tar_lo", D, [h - .25 for h in hi])
    put("effr", D, [h - .17 for h in hi])
    put("sofr", D, [h - .19 + rnd.gauss(0, .01) for h in hi])
    put("iorb", D, [h - .10 for h in hi])
    put("rrp_rate", D, [h - .25 for h in hi])
    # Yahoo-style
    D5 = bdays(1300)
    put("vix", D5, path(1300, [(0, 17), (.5, 19), (1, E(16.2, 27.4))], .6, rnd))
    put("vix9d", D5, path(1300, [(0, 16), (.5, 18), (1, E(14.9, 31.0))], .7, rnd))
    put("vix3m", D5, path(1300, [(0, 19), (.5, 20.5), (1, E(17.9, 25.1))], .45, rnd))
    put("vix6m", D5, path(1300, [(0, 20), (.5, 21), (1, E(19.0, 23.5))], .3, rnd))
    put("vvix", D, path(N, [(0, 90), (1, E(88.4, 118.0))], 1.2, rnd))
    put("move", D, path(N, [(0, 92), (.75, E(94.0, 108.0)), (1, E(96.5, 134.0))], 1.8, rnd))
    spx = path(1300, [(0, 4300), (1, 6600)], E(28, 80), rnd)
    put("spx", D5, spx)
    put("dxy", D, path(N, [(0, 104), (.5, 106), (1, E(101.5, 108.9))], .25, rnd))
    put("usdjpy", D, path(N, [(0, 148.0), (.85, 152.0), (.99, E(151.8, 151.5)), (1, E(152.4, 143.5))], .45, rnd))
    put("eurusd", D, path(N, [(0, 1.09), (.5, 1.07), (1, E(1.084, 1.102))], .003, rnd))
    put("n225", D, path(N, [(0, 34000), (.94, 39800), (1, E(39600, 34100))], 220, rnd))
    put("stoxx", D, path(N, [(0, 4400), (.8, 4950), (1, E(5040, 4710))], 28, rnd))
    put("copper", D, path(N, [(0, 3.85), (.7, 4.35), (1, E(4.48, 3.82))], .04, rnd))
    put("fxi", D, path(N, [(0, 26.0), (.7, 30.0), (1, E(31.4, 26.5))], .35, rnd))
    put("wti", D, path(N, [(0, 74), (1, E(78.4, 112.3))], .8, rnd))
    put("brent", D, path(N, [(0, 78), (1, E(82.1, 116.0))], .8, rnd))
    for inst in cfg["instruments"]:
        end = 25100 if inst["id"] == "NQ" else 6600 if inst["id"] == "ES" else 1000
        put("inst_" + inst["id"], D, path(N, [(0, end * .78), (1, end)], end * .004, rnd))
    # weekly / monthly
    W = weekly(156)
    put("claims", W, path(156, [(0, 215000), (1, E(228000, 262000))], 3000, rnd))
    put("nfci", W, path(156, [(0, -.45), (1, E(-.42, .18))], .01, rnd))
    put("gdpnow", W, path(156, [(0, 1.5), (1, E(2.4, .4))], .15, rnd))
    M = monthly(48)
    for k, g in [("cpi", .0025), ("core_cpi", .0026), ("core_pce", .0022), ("pce", .002)]:
        v, out = 300.0, []
        for _ in range(48):
            v *= 1 + g + rnd.gauss(0, .0004)
            out.append(v)
        put(k, M, out)
    put("unrate", M, path(48, [(0, 3.9), (1, 4.2)], .03, rnd))
    put("sahm", M, path(48, [(0, .05), (1, E(.2, .43))], .02, rnd))
    # Global central bank rates, 10Y yields, & CPI (for demo BOJ / ECB tabs)
    put("ecb_dep", M, path(48, [(0, 3.5), (.35, 4.0), (.75, 3.0), (1, 2.65)], .02, rnd))
    put("ecb_refi", M, path(48, [(0, 4.0), (.35, 4.5), (.75, 3.15), (1, 2.90)], .02, rnd))
    put("eu_10y", M, path(48, [(0, 2.7), (.5, 2.55), (1, 2.45)], .04, rnd))
    put("jp_call", M, path(48, [(0, -0.05), (.55, 0.10), (.8, 0.25), (1, E(0.50, 0.75))], .01, rnd))
    put("jp_10y", M, path(48, [(0, 0.55), (.6, 0.95), (1, E(1.05, 1.38))], .03, rnd))
    for k, g in [("jp_cpi", .0023), ("eu_cpi", .0022)]:
        v, out = 100.0, []
        for _ in range(48):
            v *= 1 + g + rnd.gauss(0, .0004)
            out.append(v)
        put(k, M, out)
    extras.demo_raw(raw, cfg, S, path, bdays, weekly, monthly, rnd)
    # Synthetic 12:55 ET & 13:20 ET intraday bars for automatic auction Tail/Acceptance demo
    iy_demo = {}
    for term, key, d_off, tail_d, post_d in (
        ("30Y", "dgs30", 3, 0.031 if S else -0.008, 0.044 if S else -0.015),
        ("10Y", "dgs10", 4, 0.025 if S else -0.014, 0.058 if S else 0.003),
        ("5Y", "dgs5", 12, -0.009, -0.004),
    ):
        base_y = val(raw.get(key)) or 4.2
        ad = TODAY - dt.timedelta(days=d_off)
        t_pre = dt.datetime(ad.year, ad.month, ad.day, 17, 55, tzinfo=dt.timezone.utc)
        t_post = dt.datetime(ad.year, ad.month, ad.day, 18, 20, tzinfo=dt.timezone.utc)
        iy_demo[term] = [(int(t_pre.timestamp()), round(base_y, 3)), (int(t_post.timestamp()), round(base_y + post_d, 3))]
    raw["_intraday_y"] = iy_demo
    return raw, [f"Demo mode ({scenario}): all numbers are synthetic."]


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def D(s):
    return dt.date.fromisoformat(s)


def val(s, back=0):
    if not s or len(s) <= back:
        return None
    return s[-1 - back][1]


def chg(s, n=1):
    a, b = val(s), val(s, n)
    return None if a is None or b is None else a - b


def pchg(s, n=1):
    a, b = val(s), val(s, n)
    return None if a is None or not b else (a / b - 1) * 100


def spark(s, n=60):
    return [round(v, 4) for _, v in (s or [])[-n:]]


def interp(points, x):
    pts = sorted(points)
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            return y0 + (y1 - y0) * (x - x0) / ((x1 - x0) or 1)


def month_shift(s):
    """How many observations back is roughly one month for this series."""
    if len(s) < 3:
        return 1
    gaps = [(D(s[i][0]) - D(s[i - 1][0])).days for i in range(max(1, len(s) - 20), len(s))]
    med = statistics.median(gaps)
    return 1 if med >= 25 else 4 if med >= 5 else 21


def trunc(s, month_ago):
    return s[:len(s) - month_shift(s)] if month_ago else s


def yoy(s):
    if not s or len(s) < 13:
        return None
    return (s[-1][1] / s[-13][1] - 1) * 100


def r(x, nd=2):
    return None if x is None else round(x, nd)


def sgn(x, nd=0):
    return None if x is None else f"{x:+.{nd}f}"


# --------------------------------------------------------------------------
# Regime score: five dimensions, 0-100, higher is friendlier to risk
# --------------------------------------------------------------------------
def regime_dims(raw, A, month_ago):
    out = {}

    def pick(*keys):
        for k in keys:
            if raw.get(k):
                return trunc(raw[k], month_ago)
        return None

    def blend(parts):
        parts = [(w, v) for w, v in parts if v is not None]
        tw = sum(w for w, _ in parts)
        return None if not tw else sum(w * v for w, v in parts) / tw

    # Inflation: average core YoY
    ys = [y for y in (yoy(pick("core_pce")), yoy(pick("core_cpi"))) if y is not None]
    if ys:
        x = sum(ys) / len(ys)
        out["inflation"] = (interp(A["inflation"], x), f"Core inflation {x:.2f}% YoY")
    # Employment: Sahm rule + claims trend
    sahm, claims = pick("sahm"), pick("claims")
    sc = interp(A["sahm"], val(sahm)) if sahm else None
    cs, cdet = None, ""
    if claims and len(claims) >= 56:
        vals = [v for _, v in claims]
        ma = [sum(vals[i - 3:i + 1]) / 4 for i in range(3, len(vals))]
        ratio = ma[-1] / min(ma[-52:])
        cs, cdet = interp(A["claims_ratio"], ratio), f"claims {ratio:.2f}x 52w low"
    e = blend([(.6, sc), (.4, cs)])
    if e is not None:
        det = ", ".join(x for x in [f"Sahm {val(sahm):.2f}" if sahm else "", cdet] if x)
        out["employment"] = (e, det)
    # Growth: GDPNow + 3m10y slope
    g = pick("gdpnow")
    cv = pick("t10y3m")
    gs = interp(A["gdpnow"], val(g)) if g else None
    cus = interp(A["curve_3m10y"], val(cv)) if cv else None
    gr = blend([(.7, gs), (.3, cus)])
    if gr is not None:
        det = ", ".join(x for x in [f"GDPNow {val(g):.1f}%" if g else "", f"10Y-3M {val(cv):+.2f}" if cv else ""] if x)
        out["growth"] = (gr, det)
    # Credit
    hy = pick("hy")
    if hy:
        bp = val(hy) * 100
        out["credit"] = (interp(A["hy_bp"], bp), f"HY spread {bp:.0f} bp")
    # Financial conditions: NFCI + VIX
    nf, vx = pick("nfci"), pick("vix", "vix_f")
    ns = interp(A["nfci"], val(nf)) if nf else None
    vs = interp(A["vix"], val(vx)) if vx else None
    fc = blend([(.6, ns), (.4, vs)])
    if fc is not None:
        det = ", ".join(x for x in [f"NFCI {val(nf):+.2f}" if nf else "", f"VIX {val(vx):.1f}" if vx else ""] if x)
        out["financial"] = (fc, det)
    return out


def build_regime(raw, cfg):
    R = cfg["regime"]
    now, prev = regime_dims(raw, R["anchors"], False), regime_dims(raw, R["anchors"], True)
    labels = {"inflation": "Inflation", "employment": "Jobs", "growth": "Growth",
              "credit": "Credit", "financial": "Financial conditions"}
    dims = {}
    for k, name in labels.items():
        if k in now:
            dims[k] = {"name": name, "now": round(now[k][0]), "prev": round(prev[k][0]) if k in prev else None,
                       "detail": now[k][1]}
    if not dims:
        return None
    avg = sum(d["now"] for d in dims.values()) / len(dims)
    pv = [d["prev"] for d in dims.values() if d["prev"] is not None]
    avg_prev = sum(pv) / len(pv) if pv else None
    label = "risk-on" if avg >= R["risk_on_at"] else "risk-off" if avg <= R["risk_off_at"] else "mixed"
    direction = "stable"
    if avg_prev is not None:
        dlt = avg - avg_prev
        direction = "improving" if dlt > R["direction_band"] else "deteriorating" if dlt < -R["direction_band"] else "stable"
    weakest = sorted(dims.values(), key=lambda d: d["now"])[:2]
    return {"avg": round(avg), "avg_prev": None if avg_prev is None else round(avg_prev), "label": label,
            "direction": direction, "dims": dims, "weakest": [w["name"] for w in weakest],
            "spread": max(d["now"] for d in dims.values()) - min(d["now"] for d in dims.values())}


# --------------------------------------------------------------------------
# Triggers
# --------------------------------------------------------------------------
def special_cpi(raw):
    s = raw.get("cpi")
    if not s or len(s) < 15:
        return None
    ys = [(s[i][1] / s[i - 12][1] - 1) * 100 for i in (len(s) - 3, len(s) - 2, len(s) - 1)]
    return {"hit": all(y > 3.5 for y in ys), "near": ys[-1] > 3.2, "text": f"{ys[-1]:.1f}% YoY"}


def _t10y2y_runs(s):
    """Return (seen_inv, confirmed_uninv, uninv_date, last_val) from >=20d runs of 2s10s."""
    runs = []
    for d, v in s:
        neg = v < 0
        if runs and runs[-1][0] == neg:
            runs[-1][1] += 1
        else:
            runs.append([neg, 1, d])
    seen_inv, confirmed, uninv_date = False, False, None
    for neg, n, start_d in runs:
        if neg and n >= 20:
            seen_inv = True
            uninv_date = None
        elif (not neg) and n >= 20 and seen_inv:
            confirmed = True
            if uninv_date is None:
                uninv_date = start_d
        elif (not neg) and seen_inv and uninv_date is None:
            uninv_date = start_d
    return seen_inv, confirmed, uninv_date, s[-1][1]


def special_reinversion(raw):
    """True when 2s10s is below zero after a confirmed un-inversion.

    Confirmed = a run of 20+ negative days followed later by a run of 20+
    non-negative days. Runs are used so noise around zero does not reset it.
    """
    s = raw.get("t10y2y")
    if not s:
        return None
    _, confirmed, _, last = _t10y2y_runs(s)
    return {"hit": confirmed and last < 0, "near": confirmed and 0 <= last < 0.15,
            "text": f"{last * 100:+.0f} bp"}


def build_triggers(raw, vals, cfg):
    out = []
    for t in cfg["triggers"]:
        item = {"id": t["id"], "label": t["label"], "why": t["why"], "level": t["status"]}
        if t.get("special") == "cpi_sustained":
            sp = special_cpi(raw)
        elif t.get("special") == "reinversion":
            sp = special_reinversion(raw)
        else:
            sp = None
            v = vals.get(t["val"])
            if v is not None:
                hit = v > t["level"] if t["op"] == ">" else v < t["level"]
                sp = {"hit": hit, "near": (not hit) and abs(v - t["level"]) <= t["near"],
                      "text": t["fmt"].format(v)}
        if sp is None:
            item.update(status="na", near=False, value="n/a")
        else:
            item.update(status=t["status"] if sp["hit"] else "ok", near=bool(sp["near"]), value=sp["text"])
        out.append(item)
    return out


# --------------------------------------------------------------------------
# Rates
# --------------------------------------------------------------------------
def rate_cycle(raw):
    s = raw.get("tar_hi")
    if not s:
        return None
    last_change = None
    for i in range(1, len(s)):
        d = s[i][1] - s[i - 1][1]
        if abs(d) >= 0.2:
            last_change = (s[i][0], 1 if d > 0 else -1, d)
    upper = s[-1][1]
    months = None if not last_change else (TODAY - D(last_change[0])).days / 30.44
    if upper < 0.5:
        phase = "ZERO"
    elif last_change and last_change[1] > 0:
        phase = "HIKING" if months <= 6 else "PEAK"
    elif last_change and last_change[1] < 0:
        phase = "CUTTING" if months <= 12 else "HOLD"
    else:
        phase = "PEAK" if upper >= 3 else "HOLD"
    notes = {
        "HIKING": "Every inflation print is a policy print. Data days own the session.",
        "PEAK": "The argument shifts to timing the first cut.",
        "CUTTING": "Why the Fed is cutting matters more than how much. Check credit and jobs.",
        "HOLD": "Rates are on hold after cuts. Watch for the next change in direction.",
        "ZERO": "Rates are pinned near zero, usually after a crisis.",
    }
    return {"phase": phase, "note": notes[phase], "months_since": r(months, 1),
            "last_change": None if not last_change else {"date": last_change[0], "bp": round(last_change[2] * 100)}}


def _rate_status(d1_bp, zone_flag=False):
    """Classify 1-day yield move using the ~5 bp session threshold."""
    if d1_bp is not None:
        if d1_bp >= 5.0:
            return "RISING"
        if d1_bp <= -5.0:
            return "FALLING"
        if abs(d1_bp) >= 3.0:
            return "WATCH"
    return "WATCH" if zone_flag else "STABLE"


def _nominal_zone(lab, now, effr_now):
    """Return critical zone label, status flag, and note for each Treasury maturity."""
    if now is None:
        return None, False, None
    if lab == "10Y":
        if now > 4.50:
            return "4.00% – 4.50%", True, "Above 4.50% equity headwind"
        if now < 4.00:
            return "4.00% – 4.50%", True, "Below 4.00% slower-growth pricing"
        if now >= 4.35:
            return "4.00% – 4.50%", True, "Approaching 4.50% resistance"
        if now <= 4.15:
            return "4.00% – 4.50%", True, "Approaching 4.00% support"
        return "4.00% – 4.50%", False, "Mid-range (watch +/-5 bp)"
    if lab == "2Y" and effr_now is not None:
        gap = round((now - effr_now) * 100)
        if gap >= 25:
            return "vs EFFR", True, f"{gap:+d} bp above EFFR (hikes priced)"
        if gap <= -50:
            return "vs EFFR", True, f"{gap:+d} bp below EFFR (cuts priced)"
        return "vs EFFR", False, f"{gap:+d} bp vs EFFR"
    zones = {
        "3M": ("Policy anchor", 4.75, 3.00),
        "5Y": ("4.25% pivot", 4.35, 3.40),
        "7Y": ("4.35% pivot", 4.45, 3.50),
        "20Y": ("4.75% wall", 4.75, 3.75),
        "30Y": ("4.75% – 5.00%", 4.75, 3.80),
    }
    if lab in zones:
        lbl, hi, lo = zones[lab]
        if now >= hi:
            return lbl, True, f"Above {hi:.2f}% watch level"
        if now <= lo:
            return lbl, True, f"Below {lo:.2f}% watch level"
        return lbl, False, "Inside normal range"
    return None, False, None


def _rate_decomp(nom_s, real_s, be_s, back):
    """Decompose 10Y nominal yield change into real yield vs breakeven inflation."""
    if not (nom_s and real_s):
        return None
    dn, dr = chg(nom_s, back), chg(real_s, back)
    if dn is None or dr is None:
        return None
    db = chg(be_s, back) if be_s else None
    if db is None:
        db = dn - dr
    nbp, rbp, bbp = round(dn * 100, 1), round(dr * 100, 1), round(db * 100, 1)
    thresh = 2.0 if back == 1 else 5.0
    if abs(nbp) < thresh and abs(rbp) < thresh and abs(bbp) < thresh:
        return {"nom_bp": nbp, "real_bp": rbp, "be_bp": bbp,
                "driver": "Quiet", "note": "Small move — ignore intraday noise."}
    same_real = nbp == 0 or (rbp * nbp > 0)
    same_be = nbp == 0 or (bbp * nbp > 0)
    if same_real and (not same_be or abs(rbp) >= abs(bbp)):
        up = (rbp if abs(nbp) < thresh else nbp) > 0
        return {"nom_bp": nbp, "real_bp": rbp, "be_bp": bbp,
                "driver": "Real-yield driven" if abs(nbp) >= thresh else "Real yields shifting",
                "note": "True cost of money rising — NQ feels valuation pressure first." if up
                else "Real discount rate falling — supportive tailwind for growth and NQ."}
    if same_be and abs(bbp) > abs(rbp):
        up = (bbp if abs(nbp) < thresh else nbp) > 0
        return {"nom_bp": nbp, "real_bp": rbp, "be_bp": bbp,
                "driver": "Inflation-expectation driven",
                "note": "Breakevens rising rather than real rates — less equity damage unless the Fed responds." if up
                else "Inflation expectations cooling."}
    return {"nom_bp": nbp, "real_bp": rbp, "be_bp": bbp,
            "driver": "Mixed (real + breakeven)",
            "note": "Both real yields and inflation expectations are moving."}


def build_rates(raw, cfg):
    g = lambda k: raw.get(k)  # noqa: E731
    effr_now = val(g("effr"))
    mats = [("3M", "dgs3mo"), ("2Y", "dgs2"), ("5Y", "dgs5"), ("7Y", "dgs7"),
            ("10Y", "dgs10"), ("20Y", "dgs20"), ("30Y", "dgs30")]
    curve = []
    for lab, k in mats:
        s = g(k)
        if s:
            now_v = r(val(s), 3)
            d1_bp = r(None if chg(s) is None else chg(s) * 100, 1)
            zone_lbl, zone_flag, zone_note = _nominal_zone(lab, now_v, effr_now)
            curve.append({"m": lab, "now": now_v, "wk": r(val(s, 5), 3), "mo": r(val(s, 21), 3),
                          "d1": d1_bp, "status": _rate_status(d1_bp, zone_flag),
                          "zone": zone_lbl, "zone_note": zone_note})
    sp = {}
    for key, lab, s in [("s2s10s", "2s10s", g("t10y2y")), ("s3m10y", "10Y minus 3M", g("t10y3m"))]:
        if s:
            sp[key] = {"label": lab, "bp": r(val(s) * 100, 0), "mo_bp": r(None if chg(s, 21) is None else chg(s, 21) * 100, 0),
                       "spark": spark(s, 130)}
    if g("dgs30") and g("dgs10"):
        n = min(len(g("dgs30")), len(g("dgs10")))
        diff = [(a[0], a[1] - b[1]) for a, b in zip(g("dgs30")[-n:], g("dgs10")[-n:])]
        sp["s10s30s"] = {"label": "30Y minus 10Y", "bp": r(diff[-1][1] * 100, 0),
                         "mo_bp": r((diff[-1][1] - diff[-22][1]) * 100, 0) if len(diff) > 22 else None,
                         "spark": spark(diff, 130)}
    # curve movement type over the last month
    move, move_detail = None, None
    d2, d10 = chg(g("dgs2"), 21), chg(g("dgs10"), 21)
    if d2 is not None and d10 is not None:
        ds = d10 - d2
        if ds > 0.02:
            move = "Bull steepener" if d2 < 0 else "Bear steepener"
        elif ds < -0.02:
            move = "Bull flattener" if d10 < 0 else "Bear flattener"
        else:
            move = "Little change in slope"
        move_detail = {"label": move, "d2_mo_bp": r(d2 * 100, 1), "d10_mo_bp": r(d10 * 100, 1), "slope_mo_bp": r(ds * 100, 1)}
    curve_diag = None
    if g("t10y2y"):
        seen_inv, confirmed, uninv_date, last_s = _t10y2y_runs(g("t10y2y"))
        last_bp = round(last_s * 100)
        days_uninv = None if not uninv_date else (TODAY - D(uninv_date)).days
        reinv = bool(confirmed and last_s < 0)
        recent_uninv = bool((not reinv) and last_s >= 0 and days_uninv is not None and days_uninv <= 120)
        shape = "Re-inverted" if reinv else ("Inverted" if last_s < 0 else ("Recently un-inverted" if recent_uninv else ("Flat" if last_bp < 15 else "Normal")))
        curve_diag = {
            "shape": shape, "bp_2s10s": last_bp, "uninv_date": uninv_date, "days_since_uninv": days_uninv,
            "recently_uninverted": recent_uninv, "reinverted": reinv,
            "fragile": bool(reinv or (recent_uninv and move == "Bull steepener")),
        }
    real = None
    if g("real10"):
        real = {"real": r(val(g("real10")), 2), "real_mo_bp": r(None if chg(g("real10"), 21) is None else chg(g("real10"), 21) * 100, 0),
                "be": r(val(g("be10")), 2) if g("be10") else None, "spark": spark(g("real10"), 130)}
    real_curve = []
    for lab, rk, nk, bk in [("5Y", "real5", "dgs5", "be5"), ("7Y", "real7", "dgs7", None),
                             ("10Y", "real10", "dgs10", "be10"), ("20Y", "real20", "dgs20", None),
                             ("30Y", "real30", "dgs30", None)]:
        rs = g(rk)
        if rs:
            rv = val(rs)
            d1_bp = r(None if chg(rs) is None else chg(rs) * 100, 1)
            be_v = val(g(bk)) if (bk and g(bk)) else None
            if be_v is None and g(nk) and rv is not None:
                nv = val(g(nk))
                if nv is not None:
                    be_v = nv - rv
            real_curve.append({"m": lab, "now": r(rv, 2), "wk": r(val(rs, 5), 2), "mo": r(val(rs, 21), 2),
                               "d1": d1_bp, "be": r(be_v, 2),
                               "status": _rate_status(d1_bp, rv is not None and rv >= 2.25)})
    decomp = {k: v for k, v in [
        ("d1", _rate_decomp(g("dgs10"), g("real10"), g("be10"), 1)),
        ("w1", _rate_decomp(g("dgs10"), g("real10"), g("be10"), 5)),
        ("m1", _rate_decomp(g("dgs10"), g("real10"), g("be10"), 21)),
    ] if v is not None}
    fed = None
    if g("effr"):
        sofr, up = val(g("sofr")), val(g("tar_hi"))
        fed = {"effr": r(val(g("effr")), 2), "lo": r(val(g("tar_lo")), 2), "hi": r(up, 2),
               "sofr": r(sofr, 2), "iorb": r(val(g("iorb")), 2), "rrp": r(val(g("rrp_rate")), 2),
               "stress": bool(sofr is not None and up is not None and sofr > up + 0.001)}
    cuts = cfg["manual"].get("priced_cuts_12m")
    proxy = False
    if cuts is None and g("effr") and g("dgs2"):
        # Positive = cuts priced (2Y below EFFR); negative = hikes priced (2Y above EFFR)
        cuts, proxy = (val(g("effr")) - val(g("dgs2"))) / 0.25, True
    return {"cycle": rate_cycle(raw), "curve": curve, "real_curve": real_curve,
            "decomp": decomp or None, "spreads": sp, "move": move, "move_detail": move_detail,
            "curve_diag": curve_diag, "real": real, "fed": fed,
            "priced_cuts": None if cuts is None else {"value": r(cuts, 1), "proxy": proxy}}


# --------------------------------------------------------------------------
# Credit
# --------------------------------------------------------------------------
HY_BANDS = [
    (300, "Euphoria", "Neutral to cautious", "Complacency. Protection is cheap. Not a sell signal alone."),
    (450, "Normal", "Neutral or better", "Standard positioning. Credit is not the constraint."),
    (600, "Concern", "Vulnerable", "Treat rallies with suspicion and tighten risk."),
    (800, "Recession", "Often down 20% or more", "Defensive. Yesterday's map may not describe today's market."),
    (10 ** 9, "Crisis", "Bear market", "Fully defensive."),
]


def build_credit(raw, vix_now, vix_chg5):
    hy = raw.get("hy")
    if not hy:
        return None
    bp = val(hy) * 100
    idx = next(i for i, b in enumerate(HY_BANDS) if bp < b[0])
    b = HY_BANDS[idx]
    mo = chg(hy, 21)
    tiers = []
    for lab, k in [("IG", "ig"), ("BBB", "bbb"), ("BB", "bb"), ("B", "b"), ("CCC", "ccc"), ("HY", "hy")]:
        s = raw.get(k)
        if s:
            tiers.append({"tier": lab, "bp": r(val(s) * 100, 0),
                          "mo_bp": r(None if chg(s, 21) is None else chg(s, 21) * 100, 0), "spark": spark(s, 126)})
    note = None
    t = {x["tier"]: x for x in tiers}
    if "CCC" in t and "IG" in t and t["CCC"]["mo_bp"] is not None and t["IG"]["mo_bp"] is not None:
        if t["CCC"]["mo_bp"] >= 60 and t["IG"]["mo_bp"] <= 10:
            note = "CCC is widening while investment grade holds: stress at the weakest borrowers first."
        elif all((x["mo_bp"] or 0) >= 25 for x in tiers):
            note = "Every tier is widening together: broad credit stress."
    vs_vix = None
    if mo is not None and vix_now is not None:
        if mo * 100 >= 50 and vix_now < 18:
            vs_vix = "Credit is widening while VIX is calm. Trust credit."
        elif vix_chg5 is not None and vix_chg5 >= 5 and mo * 100 < 10:
            vs_vix = "VIX spiked but credit barely moved. The fear is probably short-term."
    return {"bp": round(bp), "band": b[1], "band_idx": idx, "equity": b[2], "action": b[3],
            "mo_bp": r(None if mo is None else mo * 100, 0), "d5_bp": r(None if chg(hy, 5) is None else chg(hy, 5) * 100, 0),
            "tiers": tiers, "note": note, "vs_vix": vs_vix, "spark": spark(hy, 252),
            "dates": [d for d, _ in hy[-252:]],
            "bands": [{"max": x[0] if x[0] < 10 ** 8 else None, "name": x[1]} for x in HY_BANDS]}


# --------------------------------------------------------------------------
# Volatility
# --------------------------------------------------------------------------
def rv_map(closes, win):
    rets = [math.log(closes[i][1] / closes[i - 1][1]) for i in range(1, len(closes))]
    out = {}
    for i in range(win - 1, len(rets)):
        out[closes[i + 1][0]] = statistics.stdev(rets[i - win + 1:i + 1]) * math.sqrt(252) * 100
    return out


def pctile(xs, v):
    return 100.0 * sum(1 for x in xs if x <= v) / len(xs)


def quant(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * (len(xs) - 1) + .5))]


def build_vol(raw, cfg):
    vix = raw.get("vix") or raw.get("vix_f")
    if not vix:
        return None
    v30 = val(vix)
    v9 = val(raw.get("vix9d"))
    v3m = val(raw.get("vix3m") or raw.get("vix3m_f"))
    v6 = val(raw.get("vix6m"))
    pts = [(lab, v) for lab, v in [("9D", v9), ("30D", v30), ("3M", v3m), ("6M", v6)] if v is not None]
    front = v9 if v9 is not None else v30
    state, slope = "unknown", None
    if v3m is not None:
        slope = v3m - v30
        if front > v3m:
            state = "backwardation"
        elif slope < cfg["vix_curve"]["contango_min_slope"]:
            state = "flat"
        else:
            state = "contango"
    level = ("calm" if v30 < 15 else "normal" if v30 < 20 else "elevated" if v30 < 30 else "stress")
    d5 = chg(vix, 5)
    # VRP at three tenors
    vrp, cone = {}, {}
    spx = raw.get("spx")
    if spx and len(spx) > 80:
        for tkey, ivkey, win in [("w1", "vix9d", 5), ("m1", "vix", 21), ("m3", "vix3m", 63)]:
            iv = raw.get(ivkey)
            if not iv:
                continue
            rvm = rv_map(spx, win)
            ivm = dict(iv)
            series = [(d, ivm[d] - rv) for d, rv in sorted(rvm.items()) if d in ivm]
            if len(series) > 60:
                cur = series[-1][1]
                xs = [x for _, x in series]
                vrp[tkey] = {"vrp": r(cur, 2), "iv": r(ivm[series[-1][0]], 2), "rv": r(rvm[series[-1][0]], 2)}
                if tkey == "m1":
                    cone = {"pct": round(pctile(xs, cur)), "p10": r(quant(xs, .1), 2), "p25": r(quant(xs, .25), 2),
                            "p50": r(quant(xs, .5), 2), "p75": r(quant(xs, .75), 2), "p90": r(quant(xs, .9), 2),
                            "n": len(xs), "spark": spark(series, 90)}
    regime = None
    if "m1" in vrp:
        m1, w1 = vrp["m1"]["vrp"], (vrp.get("w1") or {}).get("vrp")
        if m1 < 0 and w1 is not None and w1 >= 2:
            regime = "1M realized is above VIX (past swings), though 1W options calmed."
        elif m1 < 0:
            regime = "Stress: the market is moving more than options priced."
        elif m1 > 5:
            regime = "Options are rich against realized movement."
        else:
            regime = "Ordinary premium."
    event = bool("w1" in vrp and "m1" in vrp and vrp["w1"]["vrp"] - vrp["m1"]["vrp"] >= 4)
    return {"vix": r(v30, 2), "d1": r(chg(vix), 2), "d5": r(d5, 2), "level": level, "state": state,
            "slope": r(slope, 2), "curve": [{"t": a, "v": r(b, 2)} for a, b in pts],
            "vvix": r(val(raw.get("vvix")), 1), "spark": spark(vix, 120), "vrp": vrp, "cone": cone,
            "vrp_read": regime, "event_priced": event}


def build_bond_vol(raw, vol):
    """Build MOVE bond-volatility read (^MOVE primary, 20D 10Y realized yield vol fallback)."""
    mv = raw.get("move")
    is_proxy = False
    if not mv:
        y10 = raw.get("dgs10")
        if not y10 or len(y10) < 25:
            return None
        diffs = [(y10[i][0], (y10[i][1] - y10[i - 1][1]) * 100.0) for i in range(1, len(y10))]
        mv = []
        for i in range(19, len(diffs)):
            win = [x[1] for x in diffs[i - 19:i + 1]]
            mv.append((diffs[i][0], statistics.stdev(win) * math.sqrt(252)))
        is_proxy = True
    now_v = val(mv)
    d1, d5, w2, mo = chg(mv, 1), chg(mv, 5), chg(mv, 10), chg(mv, 21)
    if is_proxy:
        state = "spiking" if now_v >= 115 or (w2 or 0) >= 15 else "elevated" if now_v >= 90 or (w2 or 0) >= 8 else "calm"
    else:
        state = "spiking" if now_v >= 120 or (w2 or 0) >= 12 or (d5 or 0) >= 8 else "elevated" if now_v >= 95 or (w2 or 0) >= 6 else "calm"
    vix_now = vol.get("vix") if vol else None
    div = None
    if vix_now is not None and vix_now < 16 and (w2 or 0) >= 6:
        div = f"MOVE rose {w2:+.1f} over 2 weeks while VIX stays low ({vix_now:.1f}) — rate stress is building beneath equities."
    elif state == "spiking":
        div = "Bond volatility is elevated/spiking — Treasury moves can swing NQ sharply."
    return {
        "now": r(now_v, 1), "d1": r(d1, 1), "d5": r(d5, 1), "w2": r(w2, 1), "mo": r(mo, 1),
        "state": state, "is_proxy": is_proxy, "divergence": div,
        "spark": spark(mv, 120), "dates": [d for d, _ in mv[-120:]],
    }


# --------------------------------------------------------------------------
# Oil and dollar
# --------------------------------------------------------------------------
def build_energy(raw, wti_s):
    if not wti_s:
        return None
    w = val(wti_s)
    scenario = "supply_shock" if w > 110 else "demand_collapse" if w < 70 else "none"
    return {"wti": r(w, 2), "d1_pct": r(pchg(wti_s), 2), "d5_pct": r(pchg(wti_s, 5), 2),
            "brent": r(val(raw.get("brent") or raw.get("brent_f")), 2), "scenario": scenario,
            "to_110": r(110 - w, 1), "to_70": r(w - 70, 1), "spark": spark(wti_s, 120),
            "playbooks": {
                "supply_shock": {"sell": ["Airlines", "Consumer discretionary", "Transports"], "hold": ["Energy (XLE)", "Defensives"]},
                "demand_collapse": {"sell": ["Energy (XLE)", "Oil services"], "buy": ["Airlines", "Consumer discretionary", "Transports"]}}}


def build_dollar(dxy_s):
    if not dxy_s:
        return None
    v = val(dxy_s)
    return {"dxy": r(v, 2), "d1_pct": r(pchg(dxy_s), 2), "d5_pct": r(pchg(dxy_s, 5), 2),
            "above_108": v > 108, "to_108": r(108 - v, 2), "spark": spark(dxy_s, 120)}


def build_fx(raw, rates):
    uy, eu = raw.get("usdjpy"), raw.get("eurusd")
    out = {}
    if uy:
        u1, u5 = r(pchg(uy), 2), r(pchg(uy, 5), 2)
        u20 = r(pchg(uy, 20), 2)
        stress = bool((u1 is not None and u1 <= -1.5) or (u5 is not None and u5 <= -2.5))
        watch = bool(not stress and ((u1 is not None and u1 <= -0.9) or (u5 is not None and u5 <= -1.5)))
        status = "Unwinding" if stress else "Watch" if watch else "Calm"
        phase = (rates or {}).get("cycle", {}).get("phase")
        gap_note = (" Fed is cutting/pausing while BOJ tightens — rate-gap carry pressure can build."
                    if phase in ("CUTTING", "HOLD") else "")
        note = ("Yen strengthening sharply (USD/JPY falling fast) — carry unwind risk! Forced cross-asset selling hits overnight and ignores US chart support on Day 1."
                if stress else
                "Yen firming quickly against USD — keep an eye on overnight Tokyo session and NQ dip sensitivity."
                if watch else
                f"USD/JPY steady ({u5:+.2f}% 5d). No forced yen carry unwind signal.{gap_note}")
        out["usdjpy"] = {"now": r(val(uy), 2), "d1_pct": u1, "d5_pct": u5, "m1_pct": u20, "spark": spark(uy, 120)}
        out["carry_stress"] = stress
        out["carry_watch"] = watch
        out["carry_status"] = status
        out["carry_note"] = note
    if eu:
        out["eurusd"] = {"now": r(val(eu), 4), "d1_pct": r(pchg(eu), 2), "d5_pct": r(pchg(eu, 5), 2), "spark": spark(eu, 120)}

    # Live Global Central Bank Rates, 10Y Spreads & Inflation (FRED)
    us10_s = raw.get("dgs10")
    us10_now = val(us10_s)
    jp_call, jp10, jpcpi = raw.get("jp_call"), raw.get("jp_10y"), raw.get("jp_cpi")
    ecb_dep, ecb_refi, eu10, eucpi = raw.get("ecb_dep"), raw.get("ecb_refi"), raw.get("eu_10y"), raw.get("eu_cpi")
    effr = raw.get("effr")

    if jp_call or jp10 or jpcpi:
        jc_now = val(jp_call)
        jc_6m = extras.at_or_before(jp_call, (D(jp_call[-1][0]) - dt.timedelta(days=182)).isoformat()) if jp_call else None
        j10_now = val(jp10)
        d3m_jp = (D(jp10[-1][0]) - dt.timedelta(days=91)).isoformat() if jp10 else None
        j10_prev = extras.at_or_before(jp10, d3m_jp) if (jp10 and d3m_jp) else None
        us_jp_bp = r((us10_now - j10_now) * 100, 0) if None not in (us10_now, j10_now) else None
        us10_3m = extras.at_or_before(us10_s, d3m_jp) if (us10_s and d3m_jp) else None
        us_jp_prev = r((us10_3m - j10_prev) * 100, 0) if None not in (us10_3m, j10_prev) else None
        jyoy = extras.yoy_series(jpcpi) if jpcpi and len(jpcpi) > 13 else []
        out["boj"] = {
            "call_rate": r(jc_now, 2), "call_date": jp_call[-1][0] if jp_call else None,
            "call_chg_6m_bp": r((jc_now - jc_6m) * 100, 0) if None not in (jc_now, jc_6m) else None,
            "jgb_10y": r(j10_now, 2), "jgb_date": jp10[-1][0] if jp10 else None,
            "us_jp_10y_bp": us_jp_bp, "us_jp_3m_bp": r(us_jp_bp - us_jp_prev, 0) if None not in (us_jp_bp, us_jp_prev) else None,
            "cpi_yoy": r(jyoy[-1][1], 2) if jyoy else None, "cpi_date": jyoy[-1][0] if jyoy else None,
            "cpi_prev_yoy": r(jyoy[-4][1], 2) if len(jyoy) > 3 else None,
            "source": " · ".join(x for x in [raw.get("_jpcall_src"), raw.get("_jp10_src")] if x) or "FRED Monthly",
        }

    if ecb_dep or ecb_refi or eu10 or eucpi:
        ed_now = val(ecb_dep)
        ed_6m = extras.at_or_before(ecb_dep, (D(ecb_dep[-1][0]) - dt.timedelta(days=182)).isoformat()) if ecb_dep else None
        e10_now = val(eu10)
        e10_prev = val(eu10, 3) if eu10 and len(eu10) > 3 else None
        us_eu_bp = r((us10_now - e10_now) * 100, 0) if None not in (us10_now, e10_now) else None
        us10_e3m = extras.at_or_before(us10_s, (D(eu10[-4][0])).isoformat()) if (us10_s and eu10 and len(eu10) > 3) else None
        us_eu_prev = r((us10_e3m - e10_prev) * 100, 0) if None not in (us10_e3m, e10_prev) else None
        eyoy = extras.yoy_series(eucpi) if eucpi and len(eucpi) > 13 else []
        out["ecb"] = {
            "dep_rate": r(ed_now, 2), "refi_rate": r(val(ecb_refi), 2),
            "dep_date": ecb_dep[-1][0] if ecb_dep else None,
            "dep_chg_6m_bp": r((ed_now - ed_6m) * 100, 0) if None not in (ed_now, ed_6m) else None,
            "eu_10y": r(e10_now, 2), "eu10_date": eu10[-1][0] if eu10 else None,
            "us_eu_10y_bp": us_eu_bp, "us_eu_3m_bp": r(us_eu_bp - us_eu_prev, 0) if None not in (us_eu_bp, us_eu_prev) else None,
            "cpi_yoy": r(eyoy[-1][1], 2) if eyoy else None, "cpi_date": eyoy[-1][0] if eyoy else None,
            "cpi_prev_yoy": r(eyoy[-4][1], 2) if len(eyoy) > 3 else None,
            "staff_proj": [
                {"yr": "2026", "gdp": 0.9, "hicp": 3.0},
                {"yr": "2027", "gdp": 1.4, "hicp": 2.5},
                {"yr": "2028", "gdp": 1.5, "hicp": 2.1},
            ],
        }

    # 3-Bank Policy Rate Comparison Series (monthly last 36m)
    if effr and (ecb_dep or jp_call):
        end_m = D(effr[-1][0]).replace(day=1)
        m_dates = []
        y, m = end_m.year, end_m.month
        for _ in range(36):
            m_dates.append(dt.date(y, m, 28).isoformat())
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        m_dates.reverse()
        m_dates[-1] = effr[-1][0]
        def samp(s):
            return [r(extras.at_or_before(s, dd), 2) if s else None for dd in m_dates]
        out["rate_cmp"] = {
            "d": [d[:7] for d in m_dates],
            "fed": samp(effr),
            "ecb": samp(ecb_dep),
            "boj": samp(jp_call),
        }

    # Market proxies for Asia / Europe / PBOC China Commodities
    px = {}
    for pk, label in [("n225", "Nikkei 225"), ("stoxx", "Euro Stoxx 50"), ("copper", "Copper (HG=F)"), ("fxi", "China Large-Cap (FXI)")]:
        ps = raw.get(pk)
        if ps:
            px[pk] = {"label": label, "now": r(val(ps), 2), "d1_pct": r(pchg(ps), 2), "d5_pct": r(pchg(ps, 5), 2),
                      "m1_pct": r(pchg(ps, 21), 2), "spark": spark(ps, 60)}
    if px:
        out["proxies"] = px

    return out or None


# --------------------------------------------------------------------------
# Four-market check and instruments
# --------------------------------------------------------------------------
def four_market(raw, vals, vol, credit, cfg):
    T = cfg["four_market"]
    rows = []
    y = chg(raw.get("dgs10"))
    if y is not None:
        bp = y * 100
        st = "stress" if bp >= T["yield_jump_bp"] or bp <= T["yield_collapse_bp"] else "support" if bp < 3 else "neutral"
        why = {"support": "Yields steady or falling.",
               "neutral": f"Yields drifting up — watch the +{T['yield_jump_bp']} bp session line.",
               "stress": f"Yields jumping (>= +{T['yield_jump_bp']} bp): rate pressure on NQ." if bp > 0
               else "Yields collapsing: a growth scare."}[st]
        rows.append({"id": "yields", "label": "Bonds (10Y)", "text": f"{bp:+.1f} bp", "state": st, "why": why})
    dx = pchg(raw.get("dxy"))
    if dx is not None:
        st = "stress" if dx >= T["dollar_stress_pct"] else "support" if dx <= T["dollar_flat_pct"] else "neutral"
        why = {"support": "Dollar flat or weaker.", "neutral": "Dollar firming.", "stress": "Dollar rising: money seeking safety."}[st]
        rows.append({"id": "dollar", "label": "Dollar (DXY)", "text": f"{dx:+.2f}%", "state": st, "why": why})
    if vol:
        up = vol["d1"] is not None and vol["d1"] >= T["vix_up_pts"]
        if vol["state"] == "backwardation" or up:
            st, why = "stress", "VIX rising or the curve is inverted."
        elif (vol["d1"] or 0) <= 0 and vol["state"] in ("contango", "unknown"):
            st, why = "support", "VIX drifting lower, curve in contango."
        else:
            st, why = "neutral", "VIX steady, curve flattening." if vol["state"] == "flat" else "VIX steady."
        rows.append({"id": "vol", "label": "Volatility (VIX)", "text": f"{vol['vix']:.1f} ({vol['d1'] or 0:+.1f})", "state": st, "why": why})
    if credit and credit.get("d5_bp") is not None:
        d = credit["d5_bp"]
        st = "stress" if d >= T["credit_stress_bp"] else "support" if d <= T["credit_ok_bp"] else "neutral"
        why = {"support": "Spreads tight or tightening.", "neutral": "Spreads edging wider.", "stress": "Spreads widening."}[st]
        rows.append({"id": "credit", "label": "Credit (HY)", "text": f"{credit['bp']} bp ({d:+.0f} 5d)", "state": st, "why": why})
    stress = sum(1 for x in rows if x["state"] == "stress")
    support = sum(1 for x in rows if x["state"] == "support")
    if len(rows) < 3:
        verdict, vtxt = "unknown", "Not enough markets available."
    elif support == len(rows):
        verdict, vtxt = "confirms", "All four markets are calm — no cross-market stress blocking trades."
    elif stress >= 3:
        verdict, vtxt = "stress", "Stress confirmed across markets. Do not fight a four-market move."
    elif stress >= 2:
        verdict, vtxt = "diverging", "Two or more markets flag stress. Somebody is wrong, often the stock market."
    elif stress == 0 and support >= 2:
        verdict, vtxt = "mostly_confirms", "Mostly supportive. No stress flags."
    else:
        verdict, vtxt = "mixed", "Mixed signals. Wait for the picture to resolve."
    return {"rows": rows, "verdict": verdict, "text": vtxt, "stress": stress, "support": support}


def build_instruments(raw, cfg, fm, vol, credit, rates, dollar):
    out = []
    rate_state = "neutral"
    d10 = chg(raw.get("dgs10"), 5)
    d10_1d = chg(raw.get("dgs10"))
    rl = rates["real"]["real_mo_bp"] if rates.get("real") else None
    y10 = val(raw.get("dgs10"))
    if (rl is not None and rl >= 15) or (d10 is not None and d10 * 100 >= 10) or (d10_1d is not None and d10_1d * 100 >= 5) or (y10 is not None and y10 > 4.5):
        rate_state = "headwind"
    elif (d10 is not None and d10 * 100 <= -10) or (d10_1d is not None and d10_1d * 100 <= -5):
        rate_state = "tailwind"
    dol_state = "neutral"
    if dollar:
        dol_state = "headwind" if (dollar["d5_pct"] or 0) >= 1 else "tailwind" if (dollar["d5_pct"] or 0) <= -1 else "neutral"
    cr_state = "neutral"
    if credit:
        mo = credit["mo_bp"] or 0
        cr_state = "headwind" if mo >= 40 or credit["band_idx"] >= 2 else "tailwind" if mo <= -20 else "neutral"
    vol_state = "neutral"
    if vol:
        if vol["state"] == "backwardation" or vol["vix"] >= 25 or (vol["d5"] or 0) >= 3:
            vol_state = "headwind"
        elif vol["state"] == "contango" and vol["vix"] < 16:
            vol_state = "tailwind"
    states = {"rates": rate_state, "dollar": dol_state, "credit": cr_state, "vol": vol_state}
    names = {"rates": "Rates", "dollar": "Dollar", "credit": "Credit", "vol": "Volatility"}
    for inst in cfg["instruments"]:
        s = raw.get("inst_" + inst["id"])
        if not s:
            out.append({"id": inst["id"], "name": inst["name"], "price": None, "note": inst.get("note", "")})
            continue
        tilt, lens = 0.0, []
        for f, st in states.items():
            w = inst["sens"].get(f, 0.5)
            tilt += w * (-1 if st == "headwind" else 1 if st == "tailwind" else 0)
            lens.append({"factor": names[f], "state": st, "weight": w})
        c1 = pchg(s)
        warn = None
        if fm["verdict"] != "unknown" and c1 is not None:
            if c1 >= 0.5 and fm["stress"] >= 2:
                warn = "Rallying while other markets flag stress. Do not chase it."
            elif c1 <= -0.5 and fm["stress"] == 0 and tilt > -1.0:
                warn = "Selling off without macro headwinds or cross-market stress. Dips often get bought."
            elif c1 <= -0.5 and tilt <= -1.0:
                warn = "Selling into active macro headwinds (rates/dollar). Respect resistance on bounces."
        out.append({"id": inst["id"], "name": inst["name"], "note": inst.get("note", ""), "price": r(val(s), 2),
                    "d1_pct": r(c1, 2), "d5_pct": r(pchg(s, 5), 2), "spark": spark(s, 60), "lens": lens,
                    "tilt": r(tilt, 2),
                    "tilt_label": "Headwind" if tilt <= -1 else "Tailwind" if tilt >= 1 else "Neutral", "warn": warn})
    pairs = []
    byid = {i["id"]: i for i in out}
    y10_1d = r(None if d10_1d is None else d10_1d * 100, 1)
    y10_5d = r(None if d10 is None else d10 * 100, 1)
    for a, b in cfg.get("pairs", []):
        if a in byid and b in byid and byid[a].get("d1_pct") is not None and byid[b].get("d1_pct") is not None:
            d1 = r(byid[a]["d1_pct"] - byid[b]["d1_pct"], 2)
            d5 = r((byid[a]["d5_pct"] or 0) - (byid[b]["d5_pct"] or 0), 2)
            item = {"a": a, "b": b, "d1": d1, "d5": d5}
            if a == "NQ" and b == "ES" and y10_1d is not None:
                item["y10_d1_bp"] = y10_1d
                item["y10_d5_bp"] = y10_5d
                if y10_1d >= 5 and d1 <= -0.15:
                    item["rate_read"] = f"10Y jumped {y10_1d:+.1f} bp and NQ is lagging ES ({d1:+.2f}%) — rates are actively driving tech lower."
                elif y10_1d >= 5 and d1 >= 0.15:
                    item["rate_read"] = f"10Y jumped {y10_1d:+.1f} bp while NQ is beating ES ({d1:+.2f}%) — fighting rising yields (watch resistance/fade risk)."
                elif y10_1d <= -5 and d1 >= 0.15:
                    item["rate_read"] = f"10Y fell {y10_1d:+.1f} bp and NQ is leading ES ({d1:+.2f}%) — falling yields are fueling tech."
                elif y10_5d is not None and abs(y10_5d) >= 10 and ((y10_5d > 0 and d5 <= -0.3) or (y10_5d < 0 and d5 >= 0.3)):
                    item["rate_read"] = f"5D NQ vs ES spread ({d5:+.2f}%) aligns with 10Y ({y10_5d:+.1f} bp 5D) — rates are the macro driver."
                elif abs(y10_1d) < 3 and abs(d1) >= 0.3:
                    item["rate_read"] = f"10Y is quiet today ({y10_1d:+.1f} bp) while NQ vs ES moved {d1:+.2f}% — something other than rates is driving."
                else:
                    item["rate_read"] = f"10Y {y10_1d:+.1f} bp today; watch for a +/-5 bp bond move to separate NQ from ES."
            pairs.append(item)
    return out, pairs


# --------------------------------------------------------------------------
# Posture
# --------------------------------------------------------------------------
GUIDE = {
    "Normal": "Full size on A setups. Trust the walls and fade the edges in positive gamma.",
    "Elevated": "Reduce size. Only take setups where structure, options and order flow all line up, and respect breakdowns more.",
    "Critical": "Much smaller size. Do not fade moves. Trade only the confirmed direction, and sitting out is fine.",
}


def posture(regime, triggers, vol):
    alerts = [t for t in triggers if t["status"] == "alert"]
    crises = [t for t in triggers if t["status"] == "crisis"]
    watches = [t for t in triggers if t["status"] == "watch"]
    crit, elev = [], []
    if regime:
        if regime["label"] == "risk-off" and regime["direction"] == "deteriorating":
            crit.append("Regime is risk-off and deteriorating")
        if regime["label"] == "risk-off":
            elev.append("Regime is risk-off")
        elif regime["direction"] == "deteriorating":
            elev.append("Regime is deteriorating")
    if len(alerts) >= 2:
        crit.append(f"{len(alerts)} alert triggers are firing")
    elif len(alerts) == 1:
        elev.append(f"Alert: {alerts[0]['label']}")
    for c in crises:
        crit.append(f"Crisis: {c['label']}")
    if len(watches) >= 3:
        elev.append(f"{len(watches)} watch triggers are firing")
    if vol:
        if vol["state"] == "backwardation":
            crit.append("VIX curve is in backwardation")
        elif vol["state"] == "flat" or (vol["d5"] is not None and vol["d5"] >= 2):
            elev.append("VIX is rising or the curve is flattening")
    level = "Critical" if crit else "Elevated" if elev else "Normal"
    reasons = crit + elev if level != "Normal" else ["Regime stable or improving, no alert triggers, VIX curve in contango"]
    if level == "Normal" and vol and ((vol.get("vrp") or {}).get("m1") or {}).get("vrp", 0) <= -5:
        reasons.append(f"Caution: 1M realized vol is still running above VIX (VRP {vol['vrp']['m1']['vrp']:+.1f}) — watch sudden swings.")
    return {"level": level, "reasons": reasons, "guidance": GUIDE[level],
            "counts": {"alert": len(alerts), "watch": len(watches), "crisis": len(crises)}}


# --------------------------------------------------------------------------
# Tiles and history
# --------------------------------------------------------------------------
def build_tiles(raw, vals, rates, wti_s, dxy_s):
    t = []
    fed = rates.get("fed")
    if fed:
        t.append({"id": "ffr", "label": "Fed funds", "value": f"{fed['lo']:.2f} to {fed['hi']:.2f}%", "sub": f"Effective {fed['effr']:.2f}%"})
    if raw.get("dgs2"):
        c2 = chg(raw["dgs2"])
        t.append({"id": "y2", "label": "2Y yield", "value": f"{val(raw['dgs2']):.2f}%", "chg": r(None if c2 is None else c2 * 100, 1), "unit": "bp",
                  "sub": "Leads Fed policy"})
    if raw.get("dgs10"):
        c = chg(raw["dgs10"])
        t.append({"id": "y10", "label": "10Y yield", "value": f"{val(raw['dgs10']):.2f}%", "chg": r(None if c is None else c * 100, 1), "unit": "bp",
                  "sub": "Watch 4.50% and 4.00%"})
    for k, lab in [("cpi", "CPI YoY"), ("pce", "PCE YoY")]:
        y = yoy(raw.get(k))
        if y is not None:
            t.append({"id": k, "label": lab, "value": f"{y:.1f}%", "sub": "Fed target is 2%"})
    if raw.get("unrate"):
        t.append({"id": "u3", "label": "Unemployment", "value": f"{val(raw['unrate']):.1f}%", "sub": "U-3"})
    if raw.get("hy"):
        c = chg(raw["hy"])
        t.append({"id": "hy", "label": "HY spread", "value": f"{val(raw['hy']) * 100:.0f} bp", "chg": r(None if c is None else c * 100, 0), "unit": "bp", "sub": "Alert above 500"})
    if wti_s:
        t.append({"id": "wti", "label": "WTI crude", "value": f"${val(wti_s):.2f}", "chg": r(pchg(wti_s), 2), "unit": "%", "sub": "Levels: $70 and $110"})
    if dxy_s:
        t.append({"id": "dxy", "label": "Dollar index", "value": f"{val(dxy_s):.2f}", "chg": r(pchg(dxy_s), 2), "unit": "%", "sub": "Watch 108"})
    return t


def append_history(row):
    HIST.parent.mkdir(parents=True, exist_ok=True)
    rows, header = [], list(row.keys())
    if HIST.exists():
        with HIST.open() as f:
            rd = csv.DictReader(f)
            rows = [x for x in rd if x.get("date") and x["date"] != row["date"]]
    rows.append({k: ("" if v is None else v) for k, v in row.items()})
    rows.sort(key=lambda x: x["date"])
    with HIST.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header)
        w.writeheader()
        for x in rows:
            w.writerow({k: x.get(k, "") for k in header})


def _ny_offset_for_day(d):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:  # noqa: BLE001
        mar1 = dt.date(d.year, 3, 1)
        dst_s = mar1 + dt.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
        nov1 = dt.date(d.year, 11, 1)
        dst_e = nov1 + dt.timedelta(days=(6 - nov1.weekday()) % 7)
        return dt.timezone(dt.timedelta(hours=-4 if dst_s <= d < dst_e else -5))


def _parse_ny_time(date_str, time_str):
    import re
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*(am|pm)\s*$", str(time_str or ""), re.I)
    if not m:
        return None
    h, mi, ap = int(m.group(1)) % 12, int(m.group(2)), m.group(3).lower()
    if ap == "pm":
        h += 12
    d = dt.date.fromisoformat(date_str)
    return dt.datetime(d.year, d.month, d.day, h, mi, tzinfo=_ny_offset_for_day(d))


def release_due():
    """True when a High/Med calendar release just passed (<=2h ago) and data.json hasn't synced after it."""
    now_utc = dt.datetime.now(dt.timezone.utc)
    ny_tz = _ny_offset_for_day(now_utc.date())
    ny_now = now_utc.astimezone(ny_tz)
    today_ny = ny_now.date().isoformat()
    old = None
    if OUT.exists():
        try:
            old = json.loads(OUT.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            old = None
    if not old or (old.get("meta") or {}).get("mode") != "live":
        return True
    try:
        built_utc = dt.datetime.strptime(old["meta"]["generated_at"], "%Y-%m-%d %H:%M UTC").replace(tzinfo=dt.timezone.utc)
    except Exception:  # noqa: BLE001
        return True
    if (now_utc - built_utc).total_seconds() < 8 * 60:
        return False

    cands = []
    for e in (old.get("calendar") or {}).get("ff_events") or []:
        if e.get("date") != today_ny or e.get("impact") not in ("High", "Medium"):
            continue
        ev_ny = _parse_ny_time(today_ny, e.get("time"))
        if ev_ny:
            has_num = bool(e.get("forecast") or e.get("previous"))
            cands.append((ev_ny.astimezone(dt.timezone.utc), has_num and not e.get("ff_actual")))

    for a in (old.get("auctions") or {}).get("upcoming") or []:
        if a.get("date") == today_ny:
            ev_ny = _parse_ny_time(today_ny, a.get("time") or "1:00 pm")
            if ev_ny:
                cands.append((ev_ny.astimezone(dt.timezone.utc), True))

    try:
        cal = json.loads((ROOT / "calendar.json").read_text(encoding="utf-8"))
        for k, t_et in [("cpi", "8:30 am"), ("nfp", "8:30 am"), ("ppi", "8:30 am"), ("retail_sales_approx", "8:30 am"), ("pce_approx", "8:30 am")]:
            if today_ny in (cal.get(k) or []):
                ev_ny = _parse_ny_time(today_ny, t_et)
                if ev_ny:
                    cands.append((ev_ny.astimezone(dt.timezone.utc), False))
        for m in cal.get("fomc") or []:
            if m.get("end") == today_ny and m.get("decision", True):
                ev_ny = _parse_ny_time(today_ny, "2:00 pm")
                if ev_ny:
                    cands.append((ev_ny.astimezone(dt.timezone.utc), False))
        for m in cal.get("ecb") or []:
            if m.get("end") == today_ny:
                ev_ny = _parse_ny_time(today_ny, "8:15 am")
                if ev_ny:
                    cands.append((ev_ny.astimezone(dt.timezone.utc), False))
        for m in cal.get("boj") or []:
            if m.get("end") == today_ny:
                cands.append((dt.datetime(ny_now.year, ny_now.month, ny_now.day, 3, 30, tzinfo=dt.timezone.utc), False))
    except Exception:  # noqa: BLE001
        pass

    for ev_utc, missing_actual in cands:
        age_s = (now_utc - ev_utc).total_seconds()
        if 0 <= age_s <= 7200:
            if built_utc < ev_utc or (missing_actual and age_s >= 120):
                return True
    return False


# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", nargs="?", const="calm", choices=["calm", "stress"],
                    help="synthetic data, no internet (calm or stress)")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--no-history", action="store_true")
    ap.add_argument("--check-release", action="store_true",
                    help="exit after printing due=true/false without fetching")
    a = ap.parse_args()
    if a.check_release:
        due = release_due()
        print("due=true" if due else "due=false")
        return
    cfg = json.loads(CONFIG.read_text())
    raw, errors = load_demo(cfg, a.demo) if a.demo else load_live(cfg)
    if not a.demo and not any(k in raw for k in ("dgs10", "hy")):
        print("No usable FRED data. Leaving the previous data.json untouched.", file=sys.stderr)
        for e in errors[:10]:
            print(" ", e, file=sys.stderr)
        sys.exit(1)

    vix_s = raw.get("vix") or raw.get("vix_f")
    wti_s = raw.get("wti") or raw.get("wti_f")
    dxy_s = raw.get("dxy")
    vals = {"dgs10": val(raw.get("dgs10")), "hy_bp": None if not raw.get("hy") else val(raw["hy"]) * 100,
            "wti": val(wti_s), "vix": val(vix_s), "dxy": val(dxy_s)}

    regime = build_regime(raw, cfg)
    triggers = build_triggers(raw, vals, cfg)
    vol = build_vol(raw, cfg)
    bond_vol = build_bond_vol(raw, vol)
    credit = build_credit(raw, val(vix_s), chg(vix_s, 5))
    rates = build_rates(raw, cfg)
    energy = build_energy(raw, wti_s)
    dollar = build_dollar(dxy_s)
    fx = build_fx(raw, rates)
    fm = four_market(raw, vals, vol, credit, cfg)
    instruments, pairs = build_instruments(raw, cfg, fm, vol, credit, rates, dollar)
    post = posture(regime, triggers, vol)
    tiles = build_tiles(raw, vals, rates, wti_s, dxy_s)

    S = a.demo == "stress"
    old_store = {}
    try:
        _old = json.loads((ROOT / "docs" / "data.json").read_text())
        if _old.get("meta", {}).get("mode") == "live":
            old_store = _old.get("consensus_store", {}) or {}
    except Exception:  # noqa: BLE001
        pass
    ex = extras.build_all(raw, cfg, TODAY, http_get, errors, bool(a.demo), S, cal_path=str(ROOT / "calendar.json"),
                          cot_demo_rnd=random.Random(11), api_key=os.environ.get("FRED_API_KEY"), store=old_store)
    # Apply newer BOJ policy rate from calendar Actual, persisted CB store, or config manual override
    if fx and fx.get("boj"):
        man_cpi = (cfg.get("manual") or {}).get("jp_cpi_yoy")
        man_cpi_d = (cfg.get("manual") or {}).get("jp_cpi_date") or ""
        if man_cpi is not None and (fx["boj"].get("cpi_yoy") is None or man_cpi_d >= (fx["boj"].get("cpi_date") or "")):
            fx["boj"]["cpi_yoy"] = r(float(man_cpi), 2)
            fx["boj"]["cpi_date"] = man_cpi_d or None
        cur_d = fx["boj"].get("call_date") or ""
        best_r, best_d, best_src = None, cur_d, None
        cb_jpy = (ex.get("consensus_store") or {}).get("cb|JPY")
        if isinstance(cb_jpy, dict) and cb_jpy.get("actual") is not None and (cb_jpy.get("event_date") or "") >= best_d:
            best_r, best_d, best_src = float(cb_jpy["actual"]), cb_jpy["event_date"], "BOJ / Calendar"
        for fe in ((ex.get("calendar") or {}).get("ff_events") or []):
            if fe.get("country") == "JPY" and fe.get("ff_actual") and any(k in fe.get("title", "").lower() for k in ("policy rate", "overnight call", "interest rate")):
                ac = extras._num(fe["ff_actual"])
                if ac is not None and (fe.get("date") or "") >= best_d:
                    best_r, best_d, best_src = ac, fe["date"], "BOJ / Calendar"
                    break
        man_r = (cfg.get("manual") or {}).get("boj_policy_rate")
        man_d = (cfg.get("manual") or {}).get("boj_policy_date") or TODAY.isoformat()
        if man_r is not None and man_d >= best_d:
            best_r, best_d, best_src = float(man_r), man_d, "BOJ Decision"
        if best_r is not None:
            fx["boj"]["call_rate"] = r(best_r, 2)
            fx["boj"]["call_date"] = best_d
            j10_s = fx["boj"].get("source") or ""
            fx["boj"]["source"] = f"{best_src} · MOF Daily" if "MOF Daily" in j10_s else best_src
            if fx.get("rate_cmp") and fx["rate_cmp"].get("boj"):
                fx["rate_cmp"]["boj"][-1] = r(best_r, 2)
            jc_6m = extras.at_or_before(raw["jp_call"], (D(best_d) - dt.timedelta(days=182)).isoformat()) if raw.get("jp_call") else None
            if jc_6m is not None:
                fx["boj"]["call_chg_6m_bp"] = r((best_r - jc_6m) * 100, 0)
    latest = max((s[-1][0] for k, s in raw.items() if k in ("dgs10", "hy", "vix", "dxy") and s), default=TODAY.isoformat())
    out = {
        "meta": {"mode": "demo" if a.demo else "live", "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                 "as_of": latest, "errors": errors, "series_loaded": len(raw)},
        "posture": post, "regime": regime, "triggers": triggers, "tiles": tiles, "four_market": fm,
        "instruments": instruments, "pairs": pairs, "rates": rates, "credit": credit, "vol": vol,
        "bond_vol": bond_vol, "energy": energy, "dollar": dollar, "fx": fx, **ex,
    }
    out["tag"] = extras.daily_tag(latest, post, regime, vol, rates, fm=fm, credit=credit)
    if not a.demo and not a.no_history:
        append_history({"date": latest, "posture": post["level"], "regime_avg": regime and regime["avg"],
                        "regime": regime and regime["label"],
                        "vix": r(vals["vix"], 2), "hy_bp": r(vals["hy_bp"], 1),
                        "us10y": r(vals["dgs10"], 2), "wti": r(vals["wti"], 2), "dxy": r(vals["dxy"], 2),
                        "alerts": post["counts"]["alert"], "watches": post["counts"]["watch"],
                        "vix_state": vol and vol["state"], "rate_phase": rates["cycle"]["phase"] if rates.get("cycle") else None,
                        "four_market": fm and fm["verdict"], "tag": out["tag"]})
        pub = ROOT / "docs" / "history.csv"
        pub.write_text(HIST.read_text())
    out["history"] = (extras.demo_history(raw, post["level"], regime, S) if a.demo else extras.load_history(HIST))
    out["version"] = 2
    outp = Path(a.out)
    outp.parent.mkdir(parents=True, exist_ok=True)
    outp.write_text(json.dumps(out, separators=(",", ":"), allow_nan=False))
    print(f"Wrote {outp} ({outp.stat().st_size // 1024} KB), mode={out['meta']['mode']}, posture={post['level']}, "
          f"errors={len(errors)}")


if __name__ == "__main__":
    main()
