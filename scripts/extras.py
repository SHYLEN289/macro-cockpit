"""Weekly panels, calendar, positioning, history and the daily regime tag.

Everything here uses only the standard library and the same raw series that
fetch_data.py already loads. fetch_data.py calls build_all() and, in demo mode,
demo_raw() to add synthetic series.
"""
import bisect
import csv
import datetime as dt
import json
import re
import statistics
import urllib.parse
from collections import Counter
from pathlib import Path


# --------------------------------------------------------------------------
# Tiny helpers
# --------------------------------------------------------------------------
def D(s):
    return dt.date.fromisoformat(s)


def val(s, back=0):
    if not s or len(s) <= back:
        return None
    return s[-1 - back][1]


def r(x, nd=2):
    return None if x is None else round(x, nd)


def pct(a, b):
    return None if a is None or not b else (a / b - 1) * 100


def corr(x, y):
    try:
        return statistics.correlation(x, y)
    except (statistics.StatisticsError, ZeroDivisionError):
        return None


def at_or_before(s, day):
    ds = [d for d, _ in s]
    i = bisect.bisect_right(ds, day) - 1
    return s[i][1] if i >= 0 else None


def yoy_series(s):
    return [(s[i][0], (s[i][1] / s[i - 12][1] - 1) * 100) for i in range(12, len(s))]


def pack(s, n):
    s = s[-n:]
    return {"d": [d for d, _ in s], "v": [round(v, 4) for _, v in s]}


# --------------------------------------------------------------------------
# Labor and inflation
# --------------------------------------------------------------------------
def build_labor(raw):
    un, cl, sa, pr = raw.get("unrate"), raw.get("claims"), raw.get("sahm"), raw.get("payems")
    if not (un or cl or sa or pr):
        return None
    tiles, flags = [], []
    if un:
        lo12 = min(v for _, v in un[-12:])
        up = val(un) - lo12
        sub = "At its 12-month low" if abs(up) < 0.05 else f"{up:+.1f} pt above its 12-month low"
        tiles.append({"label": "Unemployment", "value": f"{val(un):.1f}%", "sub": sub,
                      "state": "alert" if up >= 0.5 else "watch" if up >= 0.3 else "ok"})
        if up >= 0.3:
            flags.append("Unemployment is climbing")
    if sa:
        v = val(sa)
        tiles.append({"label": "Sahm rule", "value": f"{v:.2f}", "sub": "Recession signal at 0.50",
                      "state": "alert" if v >= 0.5 else "watch" if v >= 0.3 else "ok"})
        if v >= 0.3:
            flags.append("Sahm rule is rising")
    if cl:
        ma4 = sum(v for _, v in cl[-4:]) / 4
        low = min(v for _, v in cl[-52:])
        ratio = ma4 / low
        tiles.append({"label": "Jobless claims, 4-week", "value": f"{ma4 / 1000:.0f}k", "sub": f"{ratio:.2f}x the 52-week low",
                      "state": "alert" if ratio >= 1.35 else "watch" if ratio >= 1.2 else "ok"})
        if ratio >= 1.2:
            flags.append("Claims are lifting off their lows")
    pay = None
    if pr and len(pr) > 4:
        diffs = [(pr[i][0], pr[i][1] - pr[i - 1][1]) for i in range(1, len(pr))]
        avg3 = sum(v for _, v in diffs[-3:]) / 3
        pay = diffs
        tiles.append({"label": "Payrolls, 3-month avg", "value": f"{avg3:+.0f}k", "sub": "Jobs added per month",
                      "state": "alert" if avg3 < 0 else "watch" if avg3 < 75 else "ok"})
        if avg3 < 75:
            flags.append("Hiring is slowing")
    state = "cracking" if any(t["state"] == "alert" for t in tiles) else "softening" if flags else "healthy"
    read = {"healthy": "Labor market is holding. Bad news is not coming from jobs.",
            "softening": "Labor is softening. If the story turns to growth fear, this data gets promoted to Tier 1.",
            "cracking": "Labor is cracking. Expect weak data to matter more than strong data."}[state]
    dates = [s[-1][0] for s in (un, cl, pr) if s]
    return {"state": state, "read": read, "flags": flags, "tiles": tiles, "as_of": max(dates) if dates else None,
            "unrate": pack(un, 48) if un else None, "claims": pack(cl, 104) if cl else None,
            "payrolls": pack(pay, 24) if pay else None}


def build_inflation(raw):
    out = {"tiles": [], "series": {}, "as_of": None}
    names = [("cpi", "CPI"), ("core_cpi", "Core CPI"), ("core_pce", "Core PCE"), ("pce", "PCE")]
    dates = []
    for k, lab in names:
        s = raw.get(k)
        if not s or len(s) < 14:
            continue
        dates.append(s[-1][0])
        ys = yoy_series(s)
        now = ys[-1][1]
        prev = ys[-4][1] if len(ys) > 4 else now
        ann3 = ((s[-1][1] / s[-4][1]) ** 4 - 1) * 100
        yoy_tr = "rising" if now - prev >= 0.2 else "falling" if now - prev <= -0.2 else "flat"
        trend = "heating" if (ann3 - now >= 0.3 and yoy_tr == "flat") else yoy_tr
        out["tiles"].append({"id": k, "label": lab + " YoY", "value": f"{now:.1f}%",
                             "sub": f"3-month pace {ann3:.1f}%", "trend": trend,
                             "pace": r(ann3, 1), "yoy": r(now, 2)})
        if k in ("cpi", "core_cpi", "core_pce"):
            out["series"][k] = pack(ys, 36)
    if dates:
        out["as_of"] = max(dates)
    core = next((t for t in out["tiles"] if t["id"] == "core_cpi"), None) or next((t for t in out["tiles"] if t["id"] == "core_pce"), None)
    if not core:
        return out if out["tiles"] else None
    hot = core["pace"] - core["yoy"] >= 0.3
    cool = core["yoy"] - core["pace"] >= 0.3
    out["read"] = ("Core inflation is re-accelerating: the recent pace is above the yearly rate." if hot else
                   "Core inflation is cooling: the recent pace is below the yearly rate." if cool else
                   "Core inflation pace matches the yearly rate. No change in the story.")
    out["state"] = "hot" if hot or core["yoy"] >= 3.5 else "cool" if cool else "steady"
    if raw.get("be10"):
        out["breakeven"] = r(val(raw["be10"]), 2)
    if raw.get("real10"):
        out["real_yield"] = r(val(raw["real10"]), 2)
    return out


# --------------------------------------------------------------------------
# Net liquidity = Fed balance sheet - Treasury cash account - reverse repo
# --------------------------------------------------------------------------
def build_liquidity(raw):
    w, t, rr = raw.get("walcl"), raw.get("tga"), raw.get("rrp_on")
    if not (w and t):
        return None
    pts = []
    for d, v in w:
        tg = at_or_before(t, d)
        rp = at_or_before(rr, d) * 1000 if rr else 0.0  # billions to millions
        if tg is not None and rp is not None:
            pts.append((d, (v - tg - rp) / 1e6))  # trillions
    if len(pts) < 14:
        return None
    now = pts[-1][1]
    c4, c13 = now - pts[-5][1], now - pts[-14][1]
    direction = "improving" if c4 >= 0.05 else "tightening" if c4 <= -0.05 else "flat"
    read = {"improving": "Liquidity is rising. A supportive tailwind for risk assets, especially NQ.",
            "tightening": "Liquidity is draining. A headwind that tends to show up in long-duration stocks first.",
            "flat": "Liquidity is flat. Not the driver right now."}[direction]

    d0, d4, d13 = w[-1][0], w[-5][0], w[-14][0]
    fed_c4 = (w[-1][1] - w[-5][1]) / 1e3
    fed_c13 = (w[-1][1] - w[-14][1]) / 1e3
    fed_stance = "QE" if fed_c4 >= 15 else "QT" if fed_c4 <= -15 else "Flat"

    t0, t4, t13 = at_or_before(t, d0), at_or_before(t, d4), at_or_before(t, d13)
    tga_c4 = None if None in (t0, t4) else (t0 - t4) / 1e3
    tga_c13 = None if None in (t0, t13) else (t0 - t13) / 1e3

    rrp_c4 = rrp_c13 = rrp_cushion = None
    if rr:
        r0, r4, r13 = at_or_before(rr, d0), at_or_before(rr, d4), at_or_before(rr, d13)
        rrp_c4 = None if None in (r0, r4) else r0 - r4
        rrp_c13 = None if None in (r0, r13) else r0 - r13
        if r0 is not None:
            rrp_cushion = "empty" if r0 < 50 else "low" if r0 < 200 else "ample"

    res = raw.get("reserves")
    res_tn = res_bn = res_c4 = res_c13 = res_ser = None
    if res and len(res) >= 14:
        res_tn = r(res[-1][1] / 1e6, 3)
        res_bn = r(res[-1][1] / 1e3, 0)
        res_c4 = r((res[-1][1] - res[-5][1]) / 1e3, 0)
        res_c13 = r((res[-1][1] - res[-14][1]) / 1e3, 0)
        res_ser = pack([(d, v / 1e6) for d, v in res], 104)

    sofr_s, hi_s, lo_s, iorb_s = raw.get("sofr"), raw.get("tar_hi"), raw.get("tar_lo"), raw.get("iorb")
    sofr_now, hi_now, lo_now, iorb_now = val(sofr_s), val(hi_s), val(lo_s), val(iorb_s)
    sofr_d1 = r((sofr_s[-1][1] - sofr_s[-2][1]) * 100, 1) if sofr_s and len(sofr_s) >= 2 else None
    sofr_d5 = r((sofr_s[-1][1] - sofr_s[-6][1]) * 100, 1) if sofr_s and len(sofr_s) >= 6 else None
    sofr_vs_hi = r((sofr_now - hi_now) * 100, 1) if sofr_now is not None and hi_now is not None else None
    sofr_above = bool(sofr_now is not None and hi_now is not None and sofr_now > hi_now + 0.001)
    sofr_jump = bool((sofr_d1 is not None and sofr_d1 >= 10) or (sofr_d5 is not None and sofr_d5 >= 15))
    res_drop = bool((res_c4 is not None and res_c4 <= -150) or (res_c13 is not None and res_c13 <= -300))
    reasons = []
    if sofr_above:
        reasons.append(f"SOFR ({sofr_now:.2f}%) is trading {sofr_vs_hi:+.1f} bp above the Fed funds upper bound ({hi_now:.2f}%).")
    if sofr_jump:
        reasons.append(f"Repo/SOFR jumped recently ({sofr_d1:+.1f} bp 1d, {sofr_d5:+.1f} bp 5d).")
    if res_drop:
        reasons.append(f"Bank reserves fell sharply ({res_c4:+.0f} bn 4w, {res_c13:+.0f} bn 13w).")
    funding = {
        "stress": bool(sofr_above or sofr_jump or res_drop),
        "sofr": r(sofr_now, 2), "tar_lo": r(lo_now, 2), "tar_hi": r(hi_now, 2), "iorb": r(iorb_now, 2),
        "sofr_vs_hi_bp": sofr_vs_hi, "sofr_d1_bp": sofr_d1, "sofr_d5_bp": sofr_d5,
        "sofr_above_hi": sofr_above, "sofr_jump": sofr_jump, "reserves_drop": res_drop,
        "reasons": reasons or ["SOFR is inside the Fed funds range and bank reserves are not draining sharply."],
    }

    if funding["stress"] and direction == "tightening":
        one_line = "Liquidity is tightening with signs of funding stress. Do not force dip buys and expect volatility to stay sticky."
    elif funding["stress"]:
        one_line = "Liquidity flow is mixed, but funding plumbing shows stress. Be careful trusting dip buys and expect wider volatility."
    elif direction == "improving":
        one_line = ("Liquidity is improving strongly." if c4 >= 0.15 else "Liquidity is mildly supportive.") + " Dip buys have a tailwind and volatility tends to fade faster after a scare."
    elif direction == "tightening":
        one_line = "Liquidity is tightening. Dips take longer to get bought, bounces can be weaker, and volatility can creep up."
    else:
        one_line = "Liquidity is flat. It is neither a clear tailwind nor a headwind right now."

    w_tail = [d for d, _ in w[-104:]]
    tga_ser = {"d": w_tail, "v": [round(at_or_before(t, d) / 1e3, 2) for d in w_tail]} if t else None
    rrp_ser = {"d": w_tail, "v": [round(at_or_before(rr, d), 2) for d in w_tail]} if rr else None

    return {
        "as_of": d0,
        "net_tn": r(now, 3), "chg4_bn": r(c4 * 1000, 0), "chg13_bn": r(c13 * 1000, 0),
        "direction": direction, "read": read, "one_line": one_line,
        "fed_tn": r(w[-1][1] / 1e6, 2), "fed_chg4_bn": r(fed_c4, 0), "fed_chg13_bn": r(fed_c13, 0), "fed_stance": fed_stance,
        "tga_bn": r(t[-1][1] / 1e3, 0), "tga_chg4_bn": r(tga_c4, 0), "tga_chg13_bn": r(tga_c13, 0),
        "rrp_bn": r(rr[-1][1], 0) if rr else None, "rrp_chg4_bn": r(rrp_c4, 0), "rrp_chg13_bn": r(rrp_c13, 0), "rrp_cushion": rrp_cushion,
        "reserves_tn": res_tn, "reserves_bn": res_bn, "reserves_chg4_bn": res_c4, "reserves_chg13_bn": res_c13,
        "funding": funding,
        "series": pack(pts, 104), "fed_series": pack([(d, v / 1e6) for d, v in w], 104),
        "tga_series": tga_ser, "rrp_series": rrp_ser, "reserves_series": res_ser,
    }


# --------------------------------------------------------------------------
# Correlations
# --------------------------------------------------------------------------
def returns(s, diff=False):
    out = []
    for i in range(1, len(s)):
        a, b = s[i][1], s[i - 1][1]
        if diff:
            out.append((s[i][0], a - b))
        elif b:
            out.append((s[i][0], a / b - 1))
    return out


def build_correlations(raw, cfg):
    cc = cfg.get("correlation")
    if not cc:
        return None
    W, B, bd = cc["window"], cc["baseline"], cc["break_delta"]
    rows = []
    for p in cc["pairs"]:
        a, b = raw.get(p["a"]), raw.get(p["b"])
        if not a or not b:
            continue
        ra, rb = dict(returns(a)), dict(returns(b, p.get("b_diff")))
        days = sorted(set(ra) & set(rb))
        if len(days) < W + 30:
            continue
        xa, xb = [ra[d] for d in days], [rb[d] for d in days]
        cur, base = corr(xa[-W:], xb[-W:]), corr(xa[-B:], xb[-B:])
        if cur is None or base is None:
            continue
        roll = [corr(xa[i - W:i], xb[i - W:i]) for i in range(max(W, len(days) - 150), len(days) + 1, 5)]
        roll = [round(x, 3) for x in roll if x is not None]
        delta = cur - base
        flip = cur * base < 0 and abs(cur) >= 0.25 and abs(base) >= 0.25
        status = "break" if abs(delta) >= bd or flip else "watch" if abs(delta) >= bd * 0.6 else "normal"
        note = ""
        if p["id"] == "spx_tlt":
            if cur > 0.2:
                note = "Positive: stocks and bonds fall together — inflation and rate fears dominate."
            elif status != "normal":
                note = "Near zero/negative: bonds are returning toward acting as a ballast vs equities."
        elif p["id"] == "nq_y10" and status != "normal":
            note = ("Shifted positive: growth/earnings are absorbing higher yields short-term."
                    if cur > 0.15 else
                    "Shifted negative: rising 10Y yields directly pressure long-duration tech.")
        elif p["id"] == "spx_dxy" and status != "normal":
            note = ("Decoupled near zero: dollar swings aren't driving S&P direction right now."
                    if abs(cur) < 0.15 else
                    "Positive flip: stocks rising alongside dollar strength (US exceptionalism flow).")
        elif p["id"] == "nq_usdjpy" and (status != "normal" or abs(cur) >= 0.35):
            note = ("Positive link: NQ is moving with USD/JPY — sudden yen strength can trigger carry-unwind selling in tech."
                    if cur >= 0.25 else
                    f"Shifted to {cur:+.2f} vs baseline {base:+.2f}: watch FX-to-equity transmission.")
        elif status != "normal":
            note = f"Changed by {delta:+.2f} against its {B}-day baseline — watch for a regime shift."
        rows.append({"id": p["id"], "label": p["label"], "now": r(cur, 2), "base": r(base, 2), "delta": r(delta, 2),
                     "status": status, "note": note, "spark": roll})
    if not rows:
        return None
    breaks = [x for x in rows if x["status"] == "break"]
    read = ("Relationships are breaking. Volatility of volatility tends to rise. Reduce size and do not sell premium."
            if len(breaks) >= 2 else
            "One relationship is changing. Find out why before trusting the other readings." if breaks else
            "Relationships are behaving as usual.")
    return {"rows": rows, "breaks": len(breaks), "read": read, "window": W, "baseline": B}


# --------------------------------------------------------------------------
# Sector rotation, factors, and the rotation guide
# --------------------------------------------------------------------------
# For each macro condition: sectors that should outperform / underperform (lesson 22 rotation guide)
GUIDE = {
    "rates_up": {"label": "Rates rising", "out": ["XLF", "XLE", "XLI"], "under": ["XLU", "XLRE", "XLK"]},
    "rates_hi": {"label": "Rates restrictive (10Y >= 4.5%)", "out": ["XLF", "XLE", "XLI"], "under": ["XLK", "XLRE", "XLU"]},
    "rates_dn": {"label": "Rates falling", "out": ["XLU", "XLRE"], "under": ["XLF", "XLE"]},
    "credit_wide": {"label": "Credit widening", "out": ["XLP", "XLU", "XLV"], "under": ["XLY"]},
    "credit_tight": {"label": "Credit tightening", "out": ["XLY"], "under": ["XLU", "XLP"]},
    "oil_up": {"label": "Oil spiking", "out": ["XLE"], "under": ["XLY"]},
    "oil_dn": {"label": "Oil dropping", "out": ["XLY", "XLK"], "under": ["XLE"]},
}


def build_rotation(raw, cfg):
    spy = raw.get("e_SPY")
    secs = cfg.get("sectors", {})
    rows = []
    for tk, name in secs.items():
        s = raw.get("s_" + tk)
        if not s or len(s) < 64:
            continue
        row = {"t": tk, "name": name}
        for lab, n in (("w1", 5), ("m1", 21), ("m3", 63)):
            row[lab] = r(pct(val(s), val(s, n)), 2)
            if spy and len(spy) > n:
                row[lab + "_rel"] = r(pct(val(s), val(s, n)) - pct(val(spy), val(spy, n)), 2)
        rows.append(row)
    if len(rows) < 6:
        return None
    rows.sort(key=lambda x: x.get("m1_rel", x["m1"]), reverse=True)
    rank = {x["t"]: i for i, x in enumerate(rows)}
    half = len(rows) / 2
    # Macro conditions from the last month of data
    conds = []

    def d21(k, pc=False):
        s = raw.get(k)
        if not s or len(s) < 22:
            return None
        return pct(val(s), val(s, 21)) if pc else val(s) - val(s, 21)

    y, hy, wti = d21("dgs10"), d21("hy"), d21("wti", True)
    y_now = val(raw.get("dgs10"))
    if y is not None and y >= 0.15:
        conds.append("rates_up")
    elif y_now is not None and y_now >= 4.5 and (y is None or y > -0.15):
        conds.append("rates_hi")
    if y is not None and y <= -0.15:
        conds.append("rates_dn")
    if hy is not None and hy >= 0.25:
        conds.append("credit_wide")
    if hy is not None and hy <= -0.25:
        conds.append("credit_tight")
    if wti is not None and wti >= 10:
        conds.append("oil_up")
    if wti is not None and wti <= -10:
        conds.append("oil_dn")
    checks = []
    for c in conds:
        g = GUIDE[c]
        okc = [t for t in g["out"] if t in rank and rank[t] < half]
        oku = [t for t in g["under"] if t in rank and rank[t] >= half]
        total = len([t for t in g["out"] if t in rank]) + len([t for t in g["under"] if t in rank])
        hit = len(okc) + len(oku)
        checks.append({"cond": g["label"], "expect_out": g["out"], "expect_under": g["under"],
                       "match": hit / total if total else None, "hit": hit, "total": total})
    scored = [c for c in checks if c["match"] is not None]
    if scored:
        avg = sum(c["match"] for c in scored) / len(scored)
        verdict = "matches" if avg >= 0.6 else "disagrees" if avg <= 0.4 else "mixed"
    else:
        verdict = "quiet"
    read = {"matches": "Rotation agrees with the macro story. The market is voting the same way.",
            "disagrees": "Rotation disagrees with the macro story. The lesson says trust the rotation.",
            "mixed": "Rotation only partly matches the macro story. Wait for a clearer pattern.",
            "quiet": "No strong macro condition this month, so there is no specific rotation to expect."}[verdict]
    ratios = []
    for rc in cfg.get("ratios", []):
        a, b = raw.get("s_" + rc["num"]) or raw.get("e_" + rc["num"]), raw.get("s_" + rc["den"]) or raw.get("e_" + rc["den"])
        if not a or not b:
            continue
        da, db = dict(a), dict(b)
        days = sorted(set(da) & set(db))
        if len(days) < 64:
            continue
        rs = [da[d] / db[d] for d in days]
        ratios.append({"id": rc["id"], "label": rc["label"], "read": rc["read"], "m1": r(pct(rs[-1], rs[-22]), 2),
                       "m3": r(pct(rs[-1], rs[-64]), 2), "spark": [round(x / rs[-64] * 100, 2) for x in rs[-64:]]})
    nq, es = raw.get("inst_NQ"), raw.get("inst_ES")
    nqes = None
    offense = next((x for x in ratios if x["id"] == "offense"), None)
    if nq and es and len(nq) > 22 and len(es) > 22:
        nqes = {"w1": r(pct(val(nq), val(nq, 5)) - pct(val(es), val(es, 5)), 2),
                "m1": r(pct(val(nq), val(nq, 21)) - pct(val(es), val(es, 21)), 2)}
        if nqes["w1"] > 0.3 and offense and offense["m1"] is not None and offense["m1"] <= -3:
            nqes["read"] = "NQ bounced vs ES this week, yet 1-month Offense vs Defense remains deeply defensive — watch whether tech strength fades into resistance."
        else:
            nqes["read"] = ("NQ is leading ES: growth and duration are favoured, risk appetite is on." if nqes["w1"] > 0.3 else
                            "ES is leading NQ: investors are leaning defensive or rates are weighing on growth." if nqes["w1"] < -0.3 else
                            "NQ and ES are moving together. No rotation signal.")
    by_w1 = sorted(rows, key=lambda x: x.get("w1_rel", x["w1"]) if x.get("w1") is not None else -999, reverse=True)
    return {"sectors": rows,
            "leaders": [x["name"] for x in rows[:2]], "laggards": [x["name"] for x in rows[-2:]],
            "leaders_1w": [x["name"] for x in by_w1[:2]], "laggards_1w": [x["name"] for x in by_w1[-2:]],
            "checks": checks, "verdict": verdict, "read": read, "ratios": ratios, "nq_es": nqes}


# --------------------------------------------------------------------------
# CFTC positioning (Commitments of Traders, financial futures report)
# --------------------------------------------------------------------------
def _pick(row, prefix):
    for k in row:
        if k.startswith(prefix):
            try:
                return int(float(row[k]))
            except (TypeError, ValueError):
                return None
    return None


def fetch_cot(cfg, http_get, errors):
    cc = cfg.get("cot") or {}
    if not cc.get("enabled"):
        return None
    base = f"https://publicreporting.cftc.gov/resource/{cc['dataset']}.json"
    out = {}
    for inst, pat in cc["markets"].items():
        try:
            q = urllib.parse.urlencode({"$where": f"market_and_exchange_names like '{pat}'",
                                        "$order": "report_date_as_yyyy_mm_dd DESC", "$limit": str(cc["weeks"] * 3)})
            rows = json.loads(http_get(base + "?" + q))
            if not rows:
                raise RuntimeError("no rows")
            name = Counter(x["market_and_exchange_names"] for x in rows).most_common(1)[0][0]
            rows = sorted([x for x in rows if x["market_and_exchange_names"] == name], key=lambda x: x["report_date_as_yyyy_mm_dd"])
            rows = rows[-cc["weeks"]:]
            lev, am = [], []
            for x in rows:
                day = x["report_date_as_yyyy_mm_dd"][:10]
                ll, ls = _pick(x, "lev_money_positions_long"), _pick(x, "lev_money_positions_short")
                al, as_ = _pick(x, "asset_mgr_positions_long"), _pick(x, "asset_mgr_positions_short")
                if None not in (ll, ls):
                    lev.append((day, ll - ls))
                if None not in (al, as_):
                    am.append((day, al - as_))
            if not lev:
                raise RuntimeError("leveraged-fund columns not found")
            out[inst] = {"market": name, "lev": lev, "am": am}
        except Exception as e:  # noqa: BLE001
            errors.append(f"CFTC {inst}: {e}")
    return out or None


def cot_index(s):
    vals = [v for _, v in s]
    lo, hi = min(vals), max(vals)
    return 50.0 if hi == lo else (vals[-1] - lo) / (hi - lo) * 100


def build_positioning(cot):
    if not cot:
        return None
    res = {}
    for inst, c in cot.items():
        lev, am = c["lev"], c.get("am") or []
        idx = cot_index(lev)
        l_net = lev[-1][1]
        flag = "crowded long" if idx >= 80 else "crowded short" if idx <= 20 else None
        am_idx = r(cot_index(am), 0) if am else None
        am_net = am[-1][1] if am else None
        am_flag = ("crowded long" if am_idx >= 80 else "crowded short" if am_idx <= 20 else None) if am_idx is not None else None
        if flag == "crowded long" and l_net < 0:
            read = f"At 3-year high of positioning ({idx:.0f}/100, least short — net {l_net:,}). Heavy short-covering is already spent, so downside gaps can accelerate if sellers step back in."
        elif flag == "crowded long":
            read = "Leveraged funds are at an extreme long. One more buyer is hard to find, so downside gaps get bigger."
        elif flag == "crowded short":
            read = "Leveraged funds are at an extreme short. A squeeze higher is possible if news turns."
        elif am_flag:
            read = f"Leveraged funds are neutral, but asset managers are {am_flag} ({am_idx:.0f}/100)."
        else:
            read = "Positioning is not at an extreme."
        res[inst] = {"market": c["market"], "as_of": lev[-1][0], "lev_net": l_net, "lev_chg_1w": l_net - lev[-2][1] if len(lev) > 1 else None,
                     "lev_index": r(idx, 0), "am_net": am_net, "am_index": am_idx, "am_flag": am_flag,
                     "flag": flag, "weeks": len(lev), "spark": [v for _, v in lev[-52:]], "read": read}
    return res


# --------------------------------------------------------------------------
# Economic calendar
# --------------------------------------------------------------------------
def second_saturday_before(start):
    s1 = start - dt.timedelta(days=(start.weekday() - 5) % 7 or 7)
    return s1 - dt.timedelta(days=7)


def nth_weekday(y, m, wd, n):
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(wd - d.weekday()) % 7)
    return d + dt.timedelta(days=7 * (n - 1))


def business_day(y, m, n, holidays):
    d, k = dt.date(y, m, 1), 0
    while True:
        if d.weekday() < 5 and d.isoformat() not in holidays:
            k += 1
            if k == n:
                return d
        d += dt.timedelta(days=1)


def build_calendar(path, today, back=3, horizon=45):
    p = Path(path)
    if not p.exists():
        return None
    cal = json.loads(p.read_text())
    hol = {h["date"]: h for h in cal.get("holidays", [])}
    closed = {d for d, h in hol.items() if h.get("close") == "full"}
    ev = []

    def add(day, time, name, tier, kind, approx=False, note="", country="USD"):
        ev.append({"date": day.isoformat(), "time": time, "name": name, "tier": tier, "kind": kind, "approx": approx, "note": note, "country": country})

    lo, hi = today - dt.timedelta(days=back), today + dt.timedelta(days=horizon)
    for m in cal.get("fomc", []):
        s, e = D(m["start"]), D(m["end"])
        dec = m.get("decision", True)
        add(s, "", "FOMC meeting, day 1", 3, "fomc")
        if dec:
            add(e, "2:00 pm", "FOMC decision", 1, "fomc", note="Press conference 2:30 pm" + (", new projections (dots)" if m.get("sep") else ""))
            add(e + dt.timedelta(days=21), "2:00 pm", "FOMC minutes", 2, "fomc")
        else:
            add(e, "", "FOMC strategy meeting, no rate decision", 2, "fomc")
    for m in cal.get("boj", []):
        s, e = D(m["start"]), D(m["end"])
        add(s, "10:30 pm", "BOJ policy decision", 1, "cb_boj", country="JPY",
            note=f"Tokyo midday ({e.isoformat()}) — carry trade risk" + (", Outlook Report" if m.get("outlook") else ""))
    for m in cal.get("ecb", []):
        e = D(m["end"])
        add(e, "8:15 am", "ECB rate decision", 2, "cb_ecb", country="EUR",
            note="Press conference 8:45 am ET; EUR is >50% of DXY" + (", projections" if m.get("proj") else ""))
    for d in cal.get("cpi", []):
        add(D(d), "8:30 am", "CPI", 1, "data", note="Inflation")
    for d in cal.get("nfp", []):
        add(D(d), "8:30 am", "Jobs report (NFP)", 1, "data", note="Labor")
    for d in cal.get("ppi", []):
        add(D(d), "8:30 am", "PPI", 2, "data")
    for d in cal.get("retail_sales_approx", []):
        add(D(d), "8:30 am", "Retail sales", 2, "data", approx=True)
    for d in cal.get("pce_approx", []):
        add(D(d), "8:30 am", "PCE inflation", 2, "data", approx=True, note="The Fed's preferred inflation measure")
    for x in cal.get("extra", []):
        add(D(x["date"]), x.get("time", ""), x["name"], x.get("tier", 3), "extra", note=x.get("note", ""))
    d = lo
    while d <= hi:
        if d.weekday() == 3 and d.isoformat() not in closed:
            add(d, "8:30 am", "Jobless claims", 3, "claims")
        d += dt.timedelta(days=1)
    for y, m in sorted({(lo.year, lo.month), (hi.year, hi.month), (today.year, today.month)}):
        o = nth_weekday(y, m, 4, 3)
        add(o, "", "Monthly options expiry (OPEX)", 2, "opex", note="Dealer hedging unwinds after expiry")
        add(business_day(y, m, 1, closed), "10:00 am", "ISM manufacturing", 2, "data")
        add(business_day(y, m, 3, closed), "10:00 am", "ISM services", 2, "data")
    for dstr, h in hol.items():
        add(D(dstr), "", ("US markets closed: " if h.get("close") == "full" else "Early close 1:00 pm: ") + h["name"], 3, "holiday")
    ev = [e for e in ev if lo.isoformat() <= e["date"] <= hi.isoformat()]
    seen, uniq = set(), []
    for e in sorted(ev, key=lambda e: (e["date"], e["tier"], e["time"], e["name"])):
        k = (e["date"], e["name"])
        if k not in seen:
            seen.add(k)
            uniq.append(e)
    black = None
    for m in cal.get("fomc", []):
        s, e = D(m["start"]), D(m["end"])
        b0, b1 = second_saturday_before(s), e + dt.timedelta(days=1)
        if b1 >= today and b0 <= today + dt.timedelta(days=30):
            black = {"start": b0.isoformat(), "end": b1.isoformat(), "meeting": f"{m['start']} to {m['end']}",
                     "active": b0 <= today <= b1, "days_to_start": (b0 - today).days}
            break
    nxt = next((e for e in uniq if e["tier"] == 1 and e["date"] >= today.isoformat() and e["kind"] in ("data", "fomc")), None)
    if nxt:
        nxt = dict(nxt, days=(D(nxt["date"]) - today).days)
    return {"today": today.isoformat(), "events": uniq, "blackout": black, "next_tier1": nxt,
            "note": "Times are US Eastern. FOMC, CPI and jobs dates come from the Fed and BLS schedules. Dates marked approximate are estimates; check the official release."}


# --------------------------------------------------------------------------
# Release scoreboard: previous, actual, revision, forecast & 18-release history
# --------------------------------------------------------------------------
# id, group, label, series key, kind, unit, decimals, in-line band, scale, word if above, word if below, calendar name
REL = [
    ("nfp", "Jobs", "Payrolls change", "payems", "chg", "k", 0, 25, 1, "Stronger jobs", "Weaker jobs", "Jobs report (NFP)"),
    ("unrate", "Jobs", "Unemployment rate", "unrate", "lvl", "%", 1, 0.05, 1, "Weaker jobs", "Stronger jobs", "Jobs report (NFP)"),
    ("claims", "Jobs", "Initial jobless claims", "claims", "lvl", "k", 0, 8, 0.001, "Weaker jobs", "Stronger jobs", "Jobless claims"),
    ("cpi_yoy", "Inflation", "CPI, year over year", "cpi", "yoy", "%", 1, 0.05, 1, "Hotter, hawkish", "Cooler, dovish", "CPI"),
    ("cpi_mom", "Inflation", "CPI, month over month", "cpi", "mom", "%", 1, 0.05, 1, "Hotter, hawkish", "Cooler, dovish", "CPI"),
    ("core_cpi_yoy", "Inflation", "Core CPI, year over year", "core_cpi", "yoy", "%", 1, 0.05, 1, "Hotter, hawkish", "Cooler, dovish", "CPI"),
    ("core_cpi_mom", "Inflation", "Core CPI, month over month", "core_cpi", "mom", "%", 1, 0.05, 1, "Hotter, hawkish", "Cooler, dovish", "CPI"),
    ("core_pce_mom", "Inflation", "Core PCE, month over month", "core_pce", "mom", "%", 1, 0.05, 1, "Hotter, hawkish", "Cooler, dovish", "PCE inflation"),
    ("ppi_mom", "Inflation", "PPI, month over month", "ppi", "mom", "%", 1, 0.1, 1, "Hotter, hawkish", "Cooler, dovish", "PPI"),
    ("retail_mom", "Spending", "Retail sales, month over month", "retail", "mom", "%", 1, 0.2, 1, "Stronger spending", "Weaker spending", "Retail sales"),
]


def fetch_initial(sid, api_key, http_get, start, end=None):
    """First-reported values from FRED/ALFRED (stays within ALFRED's 2000-vintage cap)."""
    rt_end = end or dt.date.today().isoformat()
    rt_start = (D(rt_end) - dt.timedelta(days=540)).isoformat()
    obs_start = max(start, rt_start)
    base = {"series_id": sid, "api_key": api_key, "file_type": "json",
            "observation_start": obs_start, "realtime_start": rt_start, "realtime_end": rt_end}
    data = None
    for params in (
        {**base, "output_type": 4},
        {**base, "output_type": 2, "limit": 10000},
    ):
        try:
            data = json.loads(http_get("https://api.stlouisfed.org/fred/series/observations?" + urllib.parse.urlencode(params)))
            break
        except Exception:  # noqa: BLE001
            data = None
    if data is None:
        raise RuntimeError("HTTP 400/request failed for initial vintages")
    best = {}
    for o in data.get("observations", []):
        if o["value"] in (".", ""):
            continue
        d = o["date"]
        rs = o.get("realtime_start") or ""
        if d not in best or rs < best[d][0]:
            best[d] = (rs, float(o["value"]))
    return {d: v for d, (rs, v) in best.items()}


def fetch_initials(cfg, today, http_get, errors, api_key):
    out = {}
    if not api_key:
        errors.append("Revisions: FRED API key not set, so first-reported values are skipped.")
        return out
    start = (today - dt.timedelta(days=3 * 366)).isoformat()
    end = today.isoformat()
    for key in sorted({r[3] for r in REL}):
        sid = (cfg.get("fred") or {}).get(key)
        if not sid:
            continue
        try:
            out[key] = fetch_initial(sid, api_key, http_get, start, end)
        except Exception as e:  # noqa: BLE001
            errors.append(f"Revisions ({sid}): {str(e)[:90]}")
    return out


# Expected (consensus) numbers: the free public Forex Factory weekly JSON feed (unofficial).
FF_URLS = ["https://nfs.faireconomy.media/ff_calendar_thisweek.json", "https://nfs.faireconomy.media/ff_calendar_nextweek.json"]
FF_TITLES = {
    "nfp": ("non-farm employment change", "nonfarm payrolls"),
    "unrate": ("unemployment rate",),
    "claims": ("unemployment claims", "initial jobless claims"),
    "cpi_yoy": ("cpi y/y",),
    "cpi_mom": ("cpi m/m",),
    "core_cpi_yoy": ("core cpi y/y",),
    "core_cpi_mom": ("core cpi m/m",),
    "core_pce_mom": ("core pce price index m/m", "core pce m/m"),
    "ppi_mom": ("ppi m/m",),
    "retail_mom": ("retail sales m/m",),
}


def _ff_match(title):
    tl = str(title or "").strip().lower()
    for rid, names in FF_TITLES.items():
        if tl in names:
            return rid
    return None


def _num(x):
    if x is None:
        return None
    t = str(x).strip().replace(",", "").replace("%", "")
    if not t:
        return None
    mult = 1.0
    if t[-1] in "kK":
        t = t[:-1]
    elif t[-1] in "mM":
        t, mult = t[:-1], 1000.0
    try:
        return float(t) * mult
    except ValueError:
        return None


def ref_period(rid, event_date):
    """Which data period a release on this date covers (matches the FRED series dates)."""
    e = D(event_date)
    if rid == "claims":
        # FRED ICSA uses Saturday week-ending; snap back to prior Saturday (even on Wed/Fri holiday releases)
        back = (e.weekday() + 2) % 7 or 7
        return (e - dt.timedelta(days=back)).isoformat()
    last = e.replace(day=1) - dt.timedelta(days=1)
    return last.replace(day=1).isoformat()


def _to_ny_dt(iso_str):
    try:
        dto = dt.datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dto.tzinfo is None:
        return dto
    utc = dto.astimezone(dt.timezone.utc)
    yr = utc.year
    mar1 = dt.datetime(yr, 3, 1, 7, tzinfo=dt.timezone.utc)
    dst_start = mar1 + dt.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
    nov1 = dt.datetime(yr, 11, 1, 6, tzinfo=dt.timezone.utc)
    dst_end = nov1 + dt.timedelta(days=(6 - nov1.weekday()) % 7)
    off = -4 if dst_start <= utc < dst_end else -5
    return utc.astimezone(dt.timezone(dt.timedelta(hours=off)))


def _fmt_et(dto):
    if not dto:
        return ""
    h, m = dto.hour, dto.minute
    ampm = "am" if h < 12 else "pm"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {ampm}"


CB_FF_RE = re.compile(
    r"\b(boj|ecb|pboc|boe|boc|snb|monetary policy|policy rate|interest rate|refinancing|deposit facility|loan prime|press conference)\b",
    re.I,
)


def fetch_consensus(http_get, errors):
    items, seen = [], set()
    for u in FF_URLS:
        try:
            for it in json.loads(http_get(u)):
                cty = str(it.get("country", "")).upper()
                title = str(it.get("title", "")).strip()
                imp = str(it.get("impact", "")).strip().capitalize()
                if cty != "USD":
                    if cty not in ("JPY", "EUR", "CNY", "GBP", "CAD", "CHF") or imp != "High" or not CB_FF_RE.search(title):
                        continue
                k = (cty, str(it.get("date", ""))[:19], title.lower())
                if k in seen:
                    continue
                seen.add(k)
                items.append(it)
        except Exception as e:  # noqa: BLE001
            if "404" in str(e) and "nextweek" in u:
                continue  # next week's file is only published late in the week
            errors.append(f"Expected numbers ({u.rsplit('/', 1)[-1]}): {str(e)[:80]}")
    return items


def build_ff_events(items, fomc_path=None):
    fomc_rates = {}
    if fomc_path and Path(fomc_path).exists():
        try:
            fm = json.loads(Path(fomc_path).read_text(encoding="utf-8"))
            for st in fm.get("statements") or []:
                rt = st.get("rate")
                if st.get("date") and isinstance(rt, list) and len(rt) == 2 and rt[1] is not None:
                    fomc_rates[st["date"]] = f"{float(rt[1]):.2f}%"
        except Exception:  # noqa: BLE001
            pass
    out = []
    for it in items:
        imp = str(it.get("impact", "Low")).strip().capitalize()
        if imp == "Holiday" or imp not in ("High", "Medium", "Low"):
            continue
        dto = _to_ny_dt(it.get("date", ""))
        d_str = dto.strftime("%Y-%m-%d") if dto else str(it.get("date", ""))[:10]
        if len(d_str) != 10:
            continue
        cty = str(it.get("country", "USD")).upper() or "USD"
        title = str(it.get("title", "")).strip()
        fc = str(it.get("forecast", "") or "").strip()
        pv = str(it.get("previous", "") or "").strip()
        ac = str(it.get("actual", "") or "").strip()
        if not ac and cty == "USD" and "federal funds rate" in title.lower() and d_str in fomc_rates:
            ac = fomc_rates[d_str]
        if not title:
            continue
        rid = _ff_match(title) if cty == "USD" else None
        out.append({
            "date": d_str,
            "time": _fmt_et(dto),
            "country": cty,
            "title": title,
            "impact": imp,
            "forecast": fc or None,
            "previous": pv or None,
            "ff_actual": ac or None,
            "rid": rid,
            "period": ref_period(rid, d_str) if rid else None,
        })
    out.sort(key=lambda x: (x["date"], x["time"] or "99:99"))
    return out


def update_store(store, items, today):
    # Migrate any older Wednesday/holiday claims keys onto exact Saturday ICSA period
    fixed = {}
    for k, v in (store or {}).items():
        if k.startswith("claims|") and isinstance(v, dict) and v.get("event_date"):
            nk = f"claims|{ref_period('claims', v['event_date'])}"
            fixed.setdefault(nk, v)
        else:
            fixed[k] = v
    store = fixed
    for it in items:
        cty = str(it.get("country", "USD")).upper()
        title_s = str(it.get("title", "")).strip()
        ed = str(it.get("date", ""))[:10]
        if cty in ("JPY", "EUR") and len(ed) == 10 and any(k in title_s.lower() for k in ("policy rate", "overnight call", "main refinancing", "deposit facility")):
            ac_v = _num(it.get("actual"))
            if ac_v is not None:
                store[f"cb|{cty}"] = {"actual": ac_v, "event_date": ed}
        rid = _ff_match(title_s) if cty == "USD" else None
        if not rid:
            continue
        f = _num(it.get("forecast"))
        if f is None or len(ed) != 10:
            continue
        key = f"{rid}|{ref_period(rid, ed)}"
        old = store.get(key)
        if old and old["event_date"] < today.isoformat():
            continue  # frozen once the release day has passed
        store[key] = {"forecast": f, "event_date": ed}
    cutoff = (today - dt.timedelta(days=550)).isoformat()
    return {k: v for k, v in store.items() if v["event_date"] >= cutoff}


def _next_period(d, weekly):
    x = D(d)
    if weekly:
        return (x + dt.timedelta(days=7)).isoformat()
    y, m = (x.year + 1, 1) if x.month == 12 else (x.year, x.month + 1)
    return dt.date(y, m, 1).isoformat()


def build_releases(raw, init, cal, store=None):
    store = store or {}
    rows = []
    evs = (cal or {}).get("events", [])
    today = (cal or {}).get("today", "")
    for rid, grp, label, key, kind, unit, dec, inline, scale, up, dn, evname in REL:
        s = raw.get(key)
        need = {"yoy": 14, "mom": 3, "chg": 3, "lvl": 3}[kind]
        if not s or len(s) < need:
            continue
        i0 = len(s) - 1
        first_map = init.get(key, {})

        def metric(i, first=False):
            v = first_map.get(s[i][0]) if first else s[i][1]
            if v is None:
                return None
            if kind == "yoy":
                return (v / s[i - 12][1] - 1) * 100
            if kind == "mom":
                return (v / s[i - 1][1] - 1) * 100
            if kind == "chg":
                return v - s[i - 1][1]
            return v * scale

        act, prev = metric(i0), metric(i0 - 1)
        pf = metric(i0 - 1, True)
        rev = None if pf is None or prev is None else prev - pf
        weekly = key == "claims"
        n_hist = 24 if weekly else 18
        lo_i = max({"yoy": 12, "mom": 1, "chg": 1, "lvl": 0}[kind], i0 - n_hist + 1)
        series = []
        for idx in range(lo_i, i0 + 1):
            a_v = metric(idx)
            if a_v is None:
                continue
            p_d = s[idx][0]
            e_v = (store.get(f"{rid}|{p_d}") or {}).get("forecast")
            series.append({"p": p_d, "a": round(a_v, 3), "e": e_v})
        nxt = next((e["date"] for e in evs if e["name"] == evname and e["date"] >= today), None)
        rows.append({"id": rid, "group": grp, "label": label, "unit": unit, "dec": dec, "inline": inline, "up": up, "dn": dn,
                     "period": s[i0][0], "weekly": weekly, "next_period": _next_period(s[i0][0], weekly),
                     "actual": None if act is None else round(act, 3), "prev": None if prev is None else round(prev, 3),
                     "prev_first": None if pf is None else round(pf, 3), "revision": None if rev is None else round(rev, 3),
                     "next_date": nxt,
                     "expected": (store.get(f"{rid}|{s[i0][0]}") or {}).get("forecast"),
                     "next_expected": (store.get(f"{rid}|{_next_period(s[i0][0], weekly)}") or {}).get("forecast"),
                     "series": series})
    return rows



# --------------------------------------------------------------------------
# Daily regime tag and history
# --------------------------------------------------------------------------
def daily_tag(day, post, regime, vol, rates, credit, fm):
    p = [day, post["level"]]
    if regime:
        p.append(f"{regime['label']} {regime['avg']} {regime['direction']}")
    if credit:
        p.append(f"HY {credit['bp']}bp {credit['band']}")
    if vol:
        p.append(f"VIX {vol['vix']:.1f} {vol['state']}")
    if rates and rates.get("cycle"):
        p.append(f"Fed {rates['cycle']['phase']}")
    if fm:
        p.append(f"4mkt {fm['verdict']}")
    return " | ".join(p)


def load_history(path, limit=500):
    p = Path(path)
    if not p.exists():
        return []
    out = []
    with p.open() as f:
        for x in csv.DictReader(f):
            row = {}
            for k, v in x.items():
                try:
                    row[k] = float(v) if v not in ("", None) and k not in ("date", "posture", "regime", "tag", "four_market", "vix_state", "rate_phase") else v
                except ValueError:
                    row[k] = v
            out.append(row)
    return out[-limit:]


def demo_history(raw, post_level, regime, S):
    days = [d for d, _ in raw["vix"][-70:]]
    n = len(days)
    avg0, avg1 = regime["avg_prev"], regime["avg"]
    out = []
    for i, d in enumerate(days):
        f = i / (n - 1)
        a = round(avg0 + 6 * (1 - f) * (1 if S else 0) + (avg1 - avg0) * f)
        lvl = "Normal"
        if S and i > n - 14:
            lvl = "Elevated"
        if S and i > n - 5:
            lvl = "Critical"
        reg_sc = a if not S else round(70 - 35 * f * f)
        vx = round(raw["vix"][-70 + i][1], 1)
        hy = round(at_or_before(raw["hy"], d) * 100)
        y10 = round(at_or_before(raw["dgs10"], d), 2)
        wt = round(at_or_before(raw["wti"], d), 2) if raw.get("wti") else None
        dx = round(at_or_before(raw["dxy"], d), 2) if raw.get("dxy") else None
        vs = "backwardation" if (S and i > n - 7) else "contango"
        fmv = "diverging" if lvl == "Critical" else "mixed" if lvl == "Elevated" else "mostly_confirms"
        rp = "HIKING" if S else "HOLD"
        reg_lab = "risk-off" if reg_sc <= 35 else "risk-on" if reg_sc >= 65 else "mixed"
        out.append({"date": d, "posture": lvl, "regime_avg": reg_sc, "regime": reg_lab, "vix": vx,
                    "hy_bp": hy, "us10y": y10, "wti": wt, "dxy": dx, "vix_state": vs,
                    "rate_phase": rp, "four_market": fmv,
                    "tag": f"{d} | {lvl} | {reg_lab} {reg_sc} | HY {hy}bp | VIX {vx} {vs} | Fed {rp} | 4mkt {fmv}"})
    return out


# --------------------------------------------------------------------------
# Synthetic series for demo mode
# --------------------------------------------------------------------------
def demo_raw(raw, cfg, S, path, bdays, weekly, monthly, rnd):
    def put(k, dates, vals):
        raw[k] = [(d, float(v)) for d, v in zip(dates, vals)]

    # 1M and the earlier move for each ETF (percent over the last ~21 days), calm and stress
    calm = {"XLK": 4, "XLC": 2, "XLY": 3, "XLF": 2, "XLI": 1.5, "XLE": -2, "XLB": 0, "XLV": -1, "XLP": -1.5, "XLU": -2.5, "XLRE": -1.5,
            "SPY": 1.5, "IWM": 2.5, "QQQ": 2.5, "RSP": 1.0, "MTUM": 3.0, "USMV": -1.0, "VLUE": 0.5, "GLD": -0.5, "TLT": 0.5}
    strs = {"XLK": -6, "XLC": -5, "XLY": -7, "XLF": -4, "XLI": -4, "XLE": 8, "XLB": -2, "XLV": 1.5, "XLP": 2.5, "XLU": 3, "XLRE": -1,
            "SPY": -4.5, "IWM": -8, "QQQ": -6.5, "RSP": -5, "MTUM": -6, "USMV": 1, "VLUE": -2.5, "GLD": 4, "TLT": -3}
    moves = strs if S else calm
    D5, n5 = bdays(780), 780
    for k in list(cfg.get("sectors", {})) + ["SPY", "IWM", "QQQ", "RSP", "MTUM", "USMV", "VLUE", "GLD"]:
        key = ("s_" if k.startswith("XL") else "e_") + k
        base = 100 + rnd.uniform(-5, 5)
        put(key, D5, path(n5, [(0, 100), (.97, base * 1.25), (1, base * 1.25 * (1 + moves[k] / 100))], .5, rnd))
    # Stocks and bonds: negative link normally, positive in the stress demo's last 60 days
    D6, n6 = bdays(1300), 1300
    spx = raw["spx"]
    tlt, p, rets = [], 90.0, []
    for i in range(n6):
        sr = 0 if i == 0 else spx[i][1] / spx[i - 1][1] - 1
        rho = (.9 if (S and i > n6 - 60) else -.5)
        p *= 1 + rho * sr + rnd.gauss(0, .004)
        tlt.append(p)
    put("e_TLT", D6, tlt)
    # Labor and liquidity
    M = monthly(48)
    lvl, out = 155000.0, []
    for i in range(48):
        lvl += (170 if not S else (170 if i < 40 else 20 - (i - 40) * 15)) + rnd.gauss(0, 15)
        out.append(lvl)
    put("payems", M, out)
    for k, base, step in (("ppi", 140.0, .25), ("retail", 600000.0, .4)):
        v, ser = base, []
        for i in range(48):
            v *= 1 + (step + rnd.gauss(0, .3)) / 100
            ser.append(v)
        put(k, M, ser)
    W = weekly(156)
    put("walcl", W, path(156, [(0, 7.2e6), (.5, 6.6e6), (1, 6.65e6 if not S else 6.3e6)], 8000, rnd))
    put("tga", W, path(156, [(0, 6.5e5), (1, 8.2e5 if not S else 9.5e5)], 15000, rnd))
    put("rrp_on", bdays(780), path(780, [(0, 800), (.5, 200), (1, 40 if not S else 8)], 10, rnd))
    put("reserves", W, path(156, [(0, 3.4e6), (.7, 3.25e6), (1, 3.30e6 if not S else 2.85e6)], 20000, rnd))
    if S and raw.get("sofr") and raw.get("tar_hi"):
        hi_v = raw["tar_hi"][-1][1]
        for idx in (-3, -2, -1):
            raw["sofr"][idx] = (raw["sofr"][idx][0], hi_v + 0.04)
    return raw


def build_all(raw, cfg, today, http_get, errors, demo, S, post_level=None, regime=None, cal_path=None, cot_demo_rnd=None, api_key=None, store=None):
    out = {"labor": build_labor(raw), "inflation": build_inflation(raw), "liquidity": build_liquidity(raw),
           "correlations": build_correlations(raw, cfg), "rotation": build_rotation(raw, cfg)}
    if demo:
        rnd = cot_demo_rnd
        cot = {}
        for inst in (cfg.get("cot") or {}).get("markets", {}):
            weeks = cfg["cot"]["weeks"]
            base, ser = 20000.0, []
            for i in range(weeks):
                base += rnd.gauss(0, 2500)
                ser.append(base)
            lo, hi = min(ser), max(ser)
            if inst == "NQ":
                ser[-1] = lo + (hi - lo) * (0.95 if S else 0.55)
            days = [(today - dt.timedelta(days=7 * (weeks - 1 - i))).isoformat() for i in range(weeks)]
            lev = list(zip(days, [int(v) for v in ser]))
            cot[inst] = {"market": f"{inst} (demo)", "lev": lev, "am": [(d, int(v * .6)) for d, v in lev]}
    else:
        cot = fetch_cot(cfg, http_get, errors)
    out["positioning"] = build_positioning(cot)
    out["calendar"] = build_calendar(cal_path, today) if cal_path else None
    if demo:
        rnd = cot_demo_rnd
        init = {}
        for rid, grp, label, key, kind, unit, dec, inline, scale, up, dn, ev in REL:
            ser = raw.get(key)
            if not ser or len(ser) < 3:
                continue
            m = {}
            for d, v in ser[-3:-1]:
                m[d] = v + (rnd.gauss(0, 20000 if key == "payems" else 0) if key == "payems" else v * rnd.gauss(0, .0004))
            if key == "payems":
                m[ser[-2][0]] = ser[-2][1] - 14
            init[key] = m
    else:
        init = fetch_initials(cfg, today, http_get, errors, api_key)
    store = dict(store or {})
    if demo:
        store = {}
        for rid, grp, label, key, kind, unit, dec, inline, scale, up, dn, ev in REL:
            ser = raw.get(key)
            if not ser or len(ser) < 14:
                continue
            row = next((r for r in build_releases(raw, init, out["calendar"]) if r["id"] == rid), None)
            if row and row["actual"] is not None:
                for pt in row.get("series") or []:
                    off = (cot_demo_rnd.choice([-1, 0, 0, 1, 2])) * row["inline"] * 1.5
                    store[f"{rid}|{pt['p']}"] = {"forecast": round(pt["a"] - off, row["dec"]), "event_date": today.isoformat()}
                store[f"{rid}|{row['next_period']}"] = {"forecast": round(row["actual"], row["dec"]), "event_date": (today + dt.timedelta(days=7)).isoformat()}
        if out["calendar"] is not None:
            out["calendar"]["ff_events"] = [
                {"date": today.isoformat(), "time": "8:30 am", "title": "Unemployment Claims", "impact": "Medium", "forecast": "195K", "previous": "201K", "ff_actual": None, "rid": "claims", "period": ref_period("claims", today.isoformat())},
                {"date": today.isoformat(), "time": "10:00 am", "title": "ISM Services PMI", "impact": "High", "forecast": "54.6", "previous": "54.5", "ff_actual": None, "rid": None, "period": None},
                {"date": (today + dt.timedelta(days=1)).isoformat(), "time": "8:30 am", "title": "Non-Farm Employment Change", "impact": "High", "forecast": "165K", "previous": "152K", "ff_actual": None, "rid": "nfp", "period": ref_period("nfp", (today + dt.timedelta(days=1)).isoformat())},
                {"date": (today + dt.timedelta(days=1)).isoformat(), "time": "8:30 am", "title": "Unemployment Rate", "impact": "High", "forecast": "4.1%", "previous": "4.2%", "ff_actual": None, "rid": "unrate", "period": ref_period("unrate", (today + dt.timedelta(days=1)).isoformat())},
                {"date": (today + dt.timedelta(days=1)).isoformat(), "time": "10:00 am", "title": "Prelim UoM Consumer Sentiment", "impact": "Medium", "forecast": "53.4", "previous": "51.5", "ff_actual": None, "rid": None, "period": None},
            ]
    elif not demo:
        ff_items = fetch_consensus(http_get, errors)
        store = update_store(store, ff_items, today)
        if out["calendar"] is not None:
            fomc_p = Path(cal_path).parent / "docs" / "fomc.json" if cal_path else None
            out["calendar"]["ff_events"] = build_ff_events(ff_items, fomc_p)
    out["consensus_store"] = store
    out["releases"] = build_releases(raw, init, out["calendar"], store) if out["calendar"] else []
    out["auctions"] = build_auctions(raw, today, demo, S, http_get, errors)
    return out


# --------------------------------------------------------------------------
# US Treasury auctions (official Fiscal Data API)
# --------------------------------------------------------------------------
AUC_URL = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/od/auctions_query"
AUC_TERMS = {"2-Year": ("2Y", "dgs2", "policy"), "5-Year": ("5Y", "dgs5", "policy"),
             "7-Year": ("7Y", "dgs7", "policy"), "10-Year": ("10Y", "dgs10", "high"),
             "30-Year": ("30Y", "dgs30", "high")}


def _norm_term(s):
    t = str(s or "").strip()
    for k, v in AUC_TERMS.items():
        if t.lower().startswith(k.lower()):
            return v
    return None, None, None


def _prior_yield(raw, key, day_str):
    ser = raw.get(key)
    if not ser or not day_str:
        return None
    prev_d = (D(day_str) - dt.timedelta(days=1)).isoformat()
    return at_or_before(ser, prev_d)


def _ny_utc_offset_hrs(d):
    mar1 = dt.date(d.year, 3, 1)
    dst_s = mar1 + dt.timedelta(days=(6 - mar1.weekday()) % 7 + 7)
    nov1 = dt.date(d.year, 11, 1)
    dst_e = nov1 + dt.timedelta(days=(6 - nov1.weekday()) % 7)
    return -4 if dst_s <= d < dst_e else -5


def _ny_auction_window(day_str, bars):
    """Return (pre_1pm_yield, post_120pm_yield) from 5m UTC bars on day_str."""
    if not bars or not day_str:
        return None, None
    d = D(day_str)
    tz = dt.timezone(dt.timedelta(hours=_ny_utc_offset_hrs(d)))
    ts_open = int(dt.datetime(d.year, d.month, d.day, 9, 0, tzinfo=tz).timestamp())
    ts_1pm = int(dt.datetime(d.year, d.month, d.day, 12, 59, 59, tzinfo=tz).timestamp())
    ts_115 = int(dt.datetime(d.year, d.month, d.day, 13, 15, 0, tzinfo=tz).timestamp())
    ts_120 = int(dt.datetime(d.year, d.month, d.day, 13, 20, 0, tzinfo=tz).timestamp())
    ts_140 = int(dt.datetime(d.year, d.month, d.day, 13, 40, 0, tzinfo=tz).timestamp())
    pre_cands = [b for b in bars if ts_open <= b[0] <= ts_1pm]
    post_cands = [b for b in bars if ts_115 <= b[0] <= ts_140]
    pre_y = pre_cands[-1][1] if pre_cands else None
    post_y = min(post_cands, key=lambda b: abs(b[0] - ts_120))[1] if post_cands else None
    return pre_y, post_y


def _classify_auction(hy, pre_y, pre_src, post_y, btc):
    tail_bp = None if (hy is None or pre_y is None) else round((hy - pre_y) * 100, 1)
    if tail_bp is None:
        tail_lbl = None
    elif tail_bp >= 1.5:
        tail_lbl = "TAIL"
    elif tail_bp > 0.2:
        tail_lbl = "Small Tail"
    elif tail_bp <= -1.5:
        tail_lbl = "STOP-THROUGH"
    elif tail_bp < -0.2:
        tail_lbl = "Mild Stop"
    else:
        tail_lbl = "On Screws"
    post_bp = None if (pre_y is None or post_y is None) else round((post_y - pre_y) * 100, 1)
    acc = None
    if post_bp is not None and tail_bp is not None:
        if tail_bp >= 0.5:
            acc = "HELD (Bearish NQ)" if post_bp >= 2.0 else ("FADED (Reversed)" if post_bp <= 0.5 else "Mixed")
        elif tail_bp <= -0.5:
            acc = "HELD (Supportive)" if post_bp <= -2.0 else ("FADED" if post_bp >= -0.5 else "Mixed")
        else:
            acc = "Moved Higher" if post_bp >= 2.0 else ("Moved Lower" if post_bp <= -2.0 else "Quiet")
    grade = "Strong" if (btc is not None and btc >= 2.55 and (tail_bp is None or tail_bp <= 0)) else (
        "Weak" if (btc is not None and btc < 2.35) or (tail_bp is not None and tail_bp >= 1.5) else "Solid")
    return {
        "pre_yield": None if pre_y is None else round(pre_y, 3),
        "pre_src": pre_src,
        "tail_bp": tail_bp,
        "tail_label": tail_lbl,
        "post_chg_bp": post_bp,
        "acceptance": acc,
        "grade": grade,
    }


def build_auctions(raw, today, demo, S, http_get, errors):
    iy = raw.get("_intraday_y") or {}
    if demo:
        y10 = raw["dgs10"][-1][1] if raw.get("dgs10") else 4.21
        y30 = raw["dgs30"][-1][1] if raw.get("dgs30") else 4.55
        y5 = raw["dgs5"][-1][1] if raw.get("dgs5") else 3.92
        y2 = raw["dgs2"][-1][1] if raw.get("dgs2") else 3.85
        d10 = round(y10 + (0.025 if S else -0.014), 3)
        d30 = round(y30 + (0.031 if S else -0.008), 3)
        upcoming = [
            {"date": (today + dt.timedelta(days=4)).isoformat(), "time": "1:00 pm", "term": "10Y", "priority": "high", "size_bn": 39.0, "reopening": True},
            {"date": (today + dt.timedelta(days=5)).isoformat(), "time": "1:00 pm", "term": "30Y", "priority": "high", "size_bn": 22.0, "reopening": True},
        ]
        specs = [
            ((today - dt.timedelta(days=3)).isoformat(), "30Y", "high", d30, y30, 2.28 if S else 2.49, 61.2 if S else 69.8, 19.5, 19.3 if S else 10.7, 22.0),
            ((today - dt.timedelta(days=4)).isoformat(), "10Y", "high", d10, y10, 2.34 if S else 2.62, 62.5 if S else 71.4, 18.8, 18.7 if S else 9.8, 39.0),
            ((today - dt.timedelta(days=11)).isoformat(), "7Y", "policy", round(y5 + 0.13, 3), round(y5 + 0.13, 3), 2.51, 67.4, 19.1, 13.5, 44.0),
            ((today - dt.timedelta(days=12)).isoformat(), "5Y", "policy", round(y5 - 0.009, 3), y5, 2.44, 66.0, 20.2, 13.8, 70.0),
            ((today - dt.timedelta(days=13)).isoformat(), "2Y", "policy", round(y2 + 0.006, 3), y2, 2.58, 64.1, 22.0, 13.9, 69.0),
        ]
        recent = []
        for ds, term, pri, hy, pv, btc, ind_p, dir_p, dlr_p, sz in specs:
            pre_i, post_i = _ny_auction_window(ds, iy.get(term))
            pre_y = pre_i if pre_i is not None else pv
            src = "12:55 ET" if pre_i is not None else "Prior close"
            cl = _classify_auction(hy, pre_y, src, post_i, btc)
            recent.append({"date": ds, "term": term, "priority": pri, "high_yield": round(hy, 3),
                           "btc": btc, "indirect_pct": ind_p, "direct_pct": dir_p, "dealer_pct": dlr_p, "size_bn": sz, **cl})
        return {"upcoming": upcoming, "recent": recent, "source": "demo"}

    upcoming, recent = [], []
    try:
        since = (today - dt.timedelta(days=110)).isoformat()
        q = urllib.parse.urlencode({
            "filter": f"record_date:gte:{since},security_type:in:(Note,Bond)",
            "sort": "-record_date",
            "page[size]": 80,
        })
        rows = json.loads(http_get(AUC_URL + "?" + q)).get("data") or []
        for row in rows:
            term, ykey, pri = _norm_term(row.get("original_security_term") or row.get("security_term"))
            if not term:
                continue
            d_str = str(row.get("record_date") or row.get("issue_date") or "")[:10]
            if len(d_str) != 10:
                continue
            hy = _num(row.get("high_yield") or row.get("high_rate"))
            btc = _num(row.get("bid_to_cover_ratio"))
            tot = _num(row.get("total_accepted"))
            ind_raw = _num(row.get("indirect_bidder_accepted"))
            dir_raw = _num(row.get("direct_bidder_accepted"))
            dlr_raw = _num(row.get("primary_dealer_accepted"))
            ind_p = round(ind_raw / tot * 100, 1) if (ind_raw is not None and tot) else None
            dir_p = round(dir_raw / tot * 100, 1) if (dir_raw is not None and tot) else None
            dlr_p = round(dlr_raw / tot * 100, 1) if (dlr_raw is not None and tot) else None
            amt = _num(row.get("offering_amt")) or tot
            sz_bn = round(amt / 1e9, 1) if amt else None
            if hy is None:
                if d_str >= today.isoformat():
                    upcoming.append({
                        "date": d_str, "time": "1:00 pm", "term": term, "priority": pri, "size_bn": sz_bn,
                        "reopening": str(row.get("reopening", "")).lower() in ("yes", "true", "y"),
                    })
                continue
            pre_i, post_i = _ny_auction_window(d_str, iy.get(term))
            pv = _prior_yield(raw, ykey, d_str)
            pre_y = pre_i if pre_i is not None else pv
            src = "12:55 ET" if pre_i is not None else "Prior close"
            cl = _classify_auction(hy, pre_y, src, post_i, btc)
            recent.append({
                "date": d_str, "term": term, "priority": pri, "high_yield": round(hy, 3),
                "btc": None if btc is None else round(btc, 2),
                "indirect_pct": ind_p, "direct_pct": dir_p, "dealer_pct": dlr_p,
                "size_bn": sz_bn, **cl,
            })
        upcoming.sort(key=lambda x: x["date"])
        recent.sort(key=lambda x: x["date"], reverse=True)
    except Exception as e:  # noqa: BLE001
        errors.append(f"Treasury auctions: {str(e)[:90]}")
    return {"upcoming": upcoming[:8], "recent": recent[:15], "source": "fiscaldata.treasury.gov"}
