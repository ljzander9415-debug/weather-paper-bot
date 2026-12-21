#!/usr/bin/env python3
"""
Paper trading on the US-legal exchanges (Kalshi and Polymarket US). Never places a trade.

Kalshi and Polymarket US settle on the National Weather Service daily climate report
(local standard time). Hourly airport reports alone matched that report only about half
the time; adding the 6-hourly max/min groups that airports put in their reports raised the
match to about 92% (lows) and 96% (highs) during the day. These rules use that.

Rules (tuned Nov 20 - Dec 19, 2026, checked on Oct 23 - Nov 19; real bid/ask + fees):
Rules re-picked Dec 20 on both backtest months together (Oct 23 - Dec 19, 58 days), with the
same weather and price logic as this bot. Hours are each city's local standard time.
  KM  Kalshi highs, morning: 9 AM - 2 PM, buy YES on the range holding the high so far when it
      is 2F+ cooler now and the HRRR forecast (corrected to the current reading) keeps the rest
      of the day 1F+ below that high, priced 70-97c. 86 trades, 3 losses, +8.0%
      (+7.7% Oct 23-Nov 19, +8.2% Nov 20-Dec 19). 10 of 12 neighbouring settings also positive.
  KC  Kalshi highs, near-certain: 9 AM - 5 PM, same range, 1F+ cooler now, HRRR keeps the rest
      of the day 3F+ below, priced 85-97c. 130 trades, 1 loss, +4.7% (+3.8% / +5.7%).
      12 of 12 neighbouring settings also positive.
  KH  dropped: on the recheck the 1-5 PM rule lost 3.5% over 45 trades (the official high often
      crept up 1F in a later report); afternoon settings that worked mostly duplicated KC.
  Kalshi LOWS: tested in both builds and rejected (lost 13-20%).
  PH  Polymarket US highs: from 10 AM, range holding the high so far once 3F cooler, middle
      price 30-95c, ask at most 97c. 67 trades, 3 losses, +23.5% (+14.2% / +29.3%).
  PL  Polymarket US lows, "range can't win": from 4 AM, buy NO on any range sitting entirely
      above the low so far, NO priced 30-97c. 74 trades, 0 losses, +31.9% (+24.7% / +36.3%).
      Polymarket US price history is trade samples, not real asking prices: unproven until
      the live test shows real prices.

Run every 5 minutes (run_paper.bat runs it after paper.py). Stdlib only.
"""
import datetime as dt
import sys
import re

import tracker as T

DATA = T.DATA
ENTRIES_CSV = DATA / "us_entries.csv"
RESULTS_CSV = DATA / "us_results.csv"
ENTRY_FIELDS = ["logged_utc", "exchange", "rule", "market", "event", "station", "date", "kind",
                "lo", "hi", "side", "price", "mid", "size", "fee_rate", "extreme", "latest", "dollars"]
RESULT_FIELDS = ["market", "yes_won", "settled_utc"]
FILLS_CSV = DATA / "us_fills.csv"            # shares added after the first buy, as sellers offer more
FILL_FIELDS = ["logged_utc", "exchange", "rule", "market", "price", "shares", "dollars"]
STATE_JSON = DATA / "us_book_state.json"     # per position: dollars so far, first price, size already seen per price
MARKS_JSON = DATA / "us_marks.json"          # latest bid/ask/fair price per market (in the position's own side)
PNL_HIST_CSV = DATA / "us_pnl_history.csv"   # running realized/unrealized P&L per rule, every check
PNL_FIELDS = ["logged_utc", "rule", "realized", "unrealized", "open"]
DEPTH_CSV = DATA / "us_depth.csv"           # order book at each signal: how much could have been bought
DEPTH_FIELDS = ["logged_utc", "exchange", "rule", "market", "station", "date", "side", "cap", "best_ask",
                "ask_at_best_usd", "ask_to_cap_usd", "ask_to_cap_shares", "levels_to_cap", "best_bid", "bid_at_best_usd"]
TARGET = 100.0        # dollars per position, same as Polymarket.com
FAIR_MAX_SPREAD = 0.10

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
PMUS = "https://gateway.polymarket.us"
AWC_METAR = "https://aviationweather.gov/api/data/metar"

STD_OFFSET = {"KDCA": -5, "KTTN": -5, "KMIA": -5, "KNYC": -5, "KPHL": -5, "KEWR": -5, "KBOS": -5, "KATL": -5,
              "KSDF": -5, "KMSP": -6, "KDFW": -6, "KMSY": -6, "KMDW": -6, "KHOU": -6, "KOKC": -6, "KSAT": -6,
              "KAUS": -6, "KDSM": -6, "KDEN": -7, "KPHX": -7, "KLAS": -8, "KLAX": -8, "KSFO": -8, "KSAN": -8,
              "KSEA": -8}
KALSHI_SERIES = {
    "KNYC": {"H": "KXHIGHNY", "L": "KXLOWTNYC"}, "KLAX": {"H": "KXHIGHLAX", "L": "KXLOWTLAX"},
    "KMSY": {"H": "KXHIGHTNOLA", "L": "KXLOWTNOLA"}, "KDCA": {"H": "KXHIGHTDC", "L": "KXLOWTDC"},
    "KMSP": {"H": "KXHIGHTMIN", "L": "KXLOWTMIN"}, "KOKC": {"H": "KXHIGHTOKC", "L": "KXLOWTOKC"},
    "KAUS": {"H": "KXHIGHAUS", "L": "KXLOWTAUS"}, "KMDW": {"H": "KXHIGHCHI", "L": "KXLOWTCHI"},
    "KSEA": {"H": "KXHIGHTSEA", "L": "KXLOWTSEA"}, "KDFW": {"H": "KXHIGHTDAL", "L": "KXLOWTDAL"},
    "KPHL": {"H": "KXHIGHPHIL", "L": "KXLOWTPHIL"}, "KLAS": {"H": "KXHIGHTLV", "L": "KXLOWTLV"},
    "KEWR": {"H": "KXHIGHTEWR", "L": "KXLOWTEWR"}, "KSDF": {"H": "KXHIGHTSDF", "L": "KXLOWTSDF"},
    "KMIA": {"H": "KXHIGHMIA", "L": "KXLOWTMIA"}, "KSAN": {"H": "KXHIGHTSAN", "L": "KXLOWTSAN"},
    "KHOU": {"H": "KXHIGHTHOU", "L": "KXLOWTHOU"}, "KSFO": {"H": "KXHIGHTSFO", "L": "KXLOWTSFO"},
    "KDEN": {"H": "KXHIGHDEN", "L": "KXLOWTDEN"}, "KTTN": {"H": "KXHIGHTTTN", "L": "KXLOWTTTN"},
    "KATL": {"H": "KXHIGHTATL", "L": "KXLOWTATL"}, "KBOS": {"H": "KXHIGHTBOS", "L": "KXLOWTBOS"},
    "KPHX": {"H": "KXHIGHTPHX", "L": "KXLOWTPHX"}, "KSAT": {"H": "KXHIGHTSATX", "L": "KXLOWTSATX"}}
PMUS_CITY = {"nyc": "KNYC", "mia": "KMIA", "mdw": "KMDW", "lax": "KLAX", "sfo": "KSFO", "phl": "KPHL",
             "aus": "KAUS", "sea": "KSEA", "atl": "KATL", "dsm": "KDSM"}
CITY = {"KDCA": "Washington", "KTTN": "Trenton", "KMIA": "Miami", "KNYC": "New York", "KPHL": "Philadelphia",
        "KEWR": "Newark", "KBOS": "Boston", "KATL": "Atlanta", "KSDF": "Louisville", "KMSP": "Minneapolis",
        "KDFW": "Dallas", "KMSY": "New Orleans", "KMDW": "Chicago", "KHOU": "Houston", "KOKC": "Oklahoma City",
        "KSAT": "San Antonio", "KAUS": "Austin", "KDSM": "Des Moines", "KDEN": "Denver", "KPHX": "Phoenix",
        "KLAS": "Las Vegas", "KLAX": "Los Angeles", "KSFO": "San Francisco", "KSAN": "San Diego", "KSEA": "Seattle"}

# Re-picked Dec 20 on both backtest months together (Oct 23 - Dec 19), using the same weather and
# price logic as this live bot. KH was dropped: on that recheck it lost money (-3.5%, 45 trades).
RULES = {
    "KM": {"exchange": "Kalshi", "desc": "Kalshi highs, morning: 9 AM-2 PM, 2F below the high, HRRR 1F+ below, 70-97c",
           "kind": "H", "side": "yes", "hour": 9, "hour_to": 13, "margin": 2, "fc_margin": 1, "band": (0.70, 0.97), "max_price": 0.97},
    "KC": {"exchange": "Kalshi", "desc": "Kalshi highs, near-certain: 9 AM-5 PM, 1F below the high, HRRR 3F+ below, 85-97c",
           "kind": "H", "side": "yes", "hour": 9, "hour_to": 16, "margin": 1, "fc_margin": 3, "band": (0.85, 0.97), "max_price": 0.97},
    "PH": {"exchange": "Polymarket US", "desc": "Polymarket US highs: high already set (10 AM+, 3F below), 30-95c, cap 97c",
           "kind": "H", "side": "yes", "hour": 10, "margin": 3, "band": (0.30, 0.95), "max_price": 0.97},
    "PL": {"exchange": "Polymarket US", "desc": "Polymarket US lows: NO on ranges above the low so far (4 AM+), 30-97c",
           "kind": "L", "side": "no", "hour": 4, "band": (0.30, 0.97), "max_price": 0.97},
}
# Backtest on Oct 23 - Nov 19 ("U") and Nov 20 - Dec 19 ("T"): [trades, return per $1]
BACKTEST = {"KM": {"U": [46, 0.077], "T": [40, 0.082]}, "KC": {"U": [69, 0.038], "T": [61, 0.057]},
            "PH": {"U": [26, 0.142], "T": [41, 0.293]}, "PL": {"U": [28, 0.247], "T": [46, 0.363]}}
COORDS = {"KNYC": (40.7789, -73.9692), "KLAX": (33.9425, -118.409), "KMSY": (29.9872, -90.2565),
          "KDCA": (38.8523, -77.0372), "KMSP": (44.8822, -93.2083), "KOKC": (35.3931, -97.6009),
          "KAUS": (30.1945, -97.6699), "KMDW": (41.7868, -87.7455), "KSEA": (47.449, -122.3093),
          "KDFW": (32.8959, -97.0372), "KPHL": (39.8783, -75.2402), "KLAS": (36.0852, -115.1507),
          "KEWR": (40.6971, -74.1756), "KSDF": (38.1744, -85.736), "KMIA": (25.7934, -80.29),
          "KSAN": (32.7323, -117.1974), "KHOU": (29.6454, -95.2789), "KSFO": (37.619, -122.3748),
          "KDEN": (39.8617, -104.6731), "KTTN": (40.2767, -74.8135), "KATL": (33.6367, -84.4281),
          "KBOS": (42.3656, -71.0096), "KPHX": (33.4343, -112.0116), "KSAT": (29.5337, -98.4698)}
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
MON = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]


# ------------------------------------------------------------------ weather
def lst_now(st, now):
    return now + dt.timedelta(hours=STD_OFFSET[st])


def _c_to_f(sign, digits):
    return ((-1 if sign == "1" else 1) * int(digits) / 10) * 9 / 5 + 32


def day_extremes(raw_obs, st, day, upto_utc):
    """Low/high so far and latest reading (whole F) for the station's standard-time day."""
    t0 = dt.datetime.combine(day, dt.time()) - dt.timedelta(hours=STD_OFFSET[st])
    lo = hi = last = None
    for t, raw in raw_obs:
        if t < t0 or t > upto_utc or t > t0 + dt.timedelta(days=1):
            continue
        vals = []
        g = re.search(r" T([01])(\d{3})([01])(\d{3})", raw)
        if g:
            v = round(_c_to_f(g.group(1), g.group(2)))
            vals.append(("cur", v))
        rmk = raw.split(" RMK ", 1)[1] if " RMK " in raw else ""
        if rmk and t - dt.timedelta(hours=6) >= t0 - dt.timedelta(minutes=10):
            mx = re.search(r"(?:^| )1([01])(\d{3})(?= |$)", rmk)
            mn = re.search(r"(?:^| )2([01])(\d{3})(?= |$)", rmk)
            if mx:
                vals.append(("max", round(_c_to_f(mx.group(1), mx.group(2)))))
            if mn:
                vals.append(("min", round(_c_to_f(mn.group(1), mn.group(2)))))
        for k, v in vals:
            if k in ("cur", "min") and (lo is None or v < lo):
                lo = v
            if k in ("cur", "max") and (hi is None or v > hi):
                hi = v
            if k == "cur":
                last = v
    return lo, hi, last


def fetch_metars(stations):
    out = {s: [] for s in stations}
    j = T.get_json(AWC_METAR, {"ids": ",".join(sorted(stations)), "format": "json", "hours": 36})
    for r in j or []:
        st, raw = r.get("icaoId"), r.get("rawOb") or ""
        if st not in out or not r.get("obsTime"):
            continue
        t = dt.datetime.fromtimestamp(int(r["obsTime"]), dt.timezone.utc).replace(tzinfo=None)
        out[st].append((t, raw))
    for s in out:
        out[s].sort()
    return out


HRRR_CACHE = DATA / "hrrr_cache.json"
HRRR_MAX_AGE_MIN = 30  # HRRR updates hourly; refreshing every 30 min keeps well inside Open-Meteo's free limits


def fetch_hrrr(stations):
    """Cached wrapper: reuse the last HRRR download if it is under 30 minutes old."""
    import json
    now = T.utcnow()
    try:
        c = json.loads(HRRR_CACHE.read_text(encoding="utf-8"))
        if (now - dt.datetime.fromisoformat(c["t"])).total_seconds() < HRRR_MAX_AGE_MIN * 60:
            return {s: [(dt.datetime.fromisoformat(t), v) for t, v in ser] for s, ser in c["data"].items()}
    except Exception:  # noqa: BLE001
        pass
    data = _fetch_hrrr(stations)
    if data:
        HRRR_CACHE.write_text(json.dumps({"t": now.isoformat(), "data": {s: [(t.isoformat(), v) for t, v in ser]
                                                                          for s, ser in data.items()}}), encoding="utf-8")
    return data


def _fetch_hrrr(stations):
    """{station: [(utc datetime, F)]} from the latest HRRR run (Open-Meteo, free)."""
    sts = [s for s in sorted(stations) if s in COORDS]
    j = T.get_json(OPEN_METEO, {"latitude": ",".join(str(COORDS[s][0]) for s in sts),
                                "longitude": ",".join(str(COORDS[s][1]) for s in sts),
                                "hourly": "temperature_2m", "temperature_unit": "fahrenheit",
                                "models": "ncep_hrrr_conus", "forecast_days": 2, "timezone": "GMT"}, retries=2)
    j = j if isinstance(j, list) else [j]
    out = {}
    for s, x in zip(sts, j):
        h = (x or {}).get("hourly") or {}
        out[s] = [(dt.datetime.fromisoformat(t), v) for t, v in zip(h.get("time", []), h.get("temperature_2m", [])) if v is not None]
    return out


def rest_of_day_max(fc, st, day, now, last):
    """HRRR's highest temperature for the rest of the station's standard-time day, shifted so the
    forecast for now matches the latest reading. None if unavailable."""
    if not fc or last is None:
        return None
    end = dt.datetime.combine(day, dt.time()) - dt.timedelta(hours=STD_OFFSET[st]) + dt.timedelta(days=1)
    at_now = min(fc, key=lambda x: abs((x[0] - now).total_seconds()))
    if abs((at_now[0] - now).total_seconds()) > 5400:
        return None
    rest = [v for t, v in fc if now < t <= end]
    return (max(rest) + (last - at_now[1])) if rest else None


# ------------------------------------------------------------------ markets
def kalshi_markets(series, day):
    ev = f"{series}-{day:%y}{MON[day.month - 1]}{day:%d}"
    j = T.get_json(f"{KALSHI}/markets", {"event_ticker": ev, "limit": 100}, retries=2)
    out = []
    for m in (j or {}).get("markets") or []:
        st, f, c = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
        if st == "between":
            lo, hi = f, c
        elif st == "greater":
            lo, hi = int(f) + 1, 999
        elif st == "less":
            lo, hi = -999, int(c) - 1
        else:
            continue
        yb, ya = T.fnum(m.get("yes_bid_dollars")), T.fnum(m.get("yes_ask_dollars"))
        out.append({"market": m["ticker"], "event": ev, "lo": lo, "hi": hi, "yes_bid": yb, "yes_ask": ya,
                    "no_ask": T.fnum(m.get("no_ask_dollars")), "yes_size": T.fnum(m.get("yes_ask_size_fp")),
                    "no_size": T.fnum(m.get("yes_bid_size_fp")), "fee": 0.07,
                    "open": m.get("status") in ("active", "open")})
    return out


def pmus_open_markets():
    out, off = [], 0
    while off < 2000:
        j = T.get_json(f"{PMUS}/v1/markets", {"categories": "climate", "closed": "false", "limit": 200, "offset": off}, retries=2)
        ms = (j or {}).get("markets") or []
        out.extend(ms)
        if len(ms) < 200:
            break
        off += 200
    return out


def pmus_range(slug):
    p = re.match(r"^tc-temp-([a-z]+?)(high|low)-(\d{4}-\d\d-\d\d)-(.+)f$", slug)
    if not p:
        return None
    b, r = p.group(4), None
    if m := re.match(r"^gte(-?\d+)lt(-?\d+)$", b):
        r = (int(m.group(1)), int(m.group(2)))
    elif m := re.match(r"^lt(-?\d+)$", b):
        r = (-999, int(m.group(1)) - 1)
    elif m := re.match(r"^gte(-?\d+)$", b):
        r = (int(m.group(1)), 999)
    if not r:
        return None
    return {"city": p.group(1), "kind": "H" if p.group(2) == "high" else "L", "date": p.group(3), "lo": r[0], "hi": r[1]}


def pmus_bbo(slug):
    j = T.get_json(f"{PMUS}/v1/markets/{slug}/bbo", retries=2)
    md = (j or {}).get("marketData") or {}
    val = lambda k: T.fnum((md.get(k) or {}).get("value"))  # noqa: E731
    return {"yes_bid": val("bestBid"), "yes_ask": val("bestAsk"),
            "yes_size": T.fnum(md.get("askShares")), "no_size": T.fnum(md.get("bidShares"))}


# ------------------------------------------------------------------ record
def check_rule(rule, mk, lo_sf, hi_sf, last, hour, rest_max=None):
    R = RULES[rule]
    if hour < R["hour"] or hour > R.get("hour_to", 23) or lo_sf is None:
        return None
    if "fc_margin" in R and (rest_max is None or rest_max > hi_sf - R["fc_margin"]):
        return None
    yb, ya = mk.get("yes_bid"), mk.get("yes_ask")
    if R["side"] == "yes":
        if ya is None or yb is None:
            return None
        if not (mk["lo"] <= hi_sf <= mk["hi"]) or last is None or last > hi_sf - R["margin"]:
            return None
        mid = (yb + ya) / 2
        if not (R["band"][0] <= mid <= R["band"][1]) or ya > R["max_price"]:
            return None
        return {"side": "yes", "price": ya, "mid": mid, "size": mk.get("yes_size")}
    # NO on a lows range that sits entirely above the low so far
    if mk["lo"] < lo_sf + 1 or yb is None:
        return None
    no_price = mk.get("no_ask") if mk.get("no_ask") is not None else 1 - yb
    if not (R["band"][0] <= no_price <= R["band"][1]):
        return None
    mid = 1 - ((yb + ya) / 2 if ya is not None else yb)
    return {"side": "no", "price": no_price, "mid": mid, "size": mk.get("no_size")}


# ------------------------------------------------------------------ positions (like Polymarket.com)
def first_fill(price, size):
    """Dollars bought at the signal: up to $100 from what is offered at the best ask."""
    if size is None:
        return TARGET
    return round(min(TARGET, max(0.0, float(size)) * price), 2)


def _load_json(p):
    import json
    try:
        return json.loads(p.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _save_json(p, obj):
    import json
    p.write_text(json.dumps(obj))


def quote_side(r):
    """Current bid/ask/ask size for the side the position holds."""
    if r["exchange"] == "Kalshi":
        m = (T.get_json(f"{KALSHI}/markets/{r['market']}", retries=2) or {}).get("market") or {}
        yb, ya = T.fnum(m.get("yes_bid_dollars")), T.fnum(m.get("yes_ask_dollars"))
        ys, ns = T.fnum(m.get("yes_ask_size_fp")), T.fnum(m.get("yes_bid_size_fp"))
        if m.get("status") not in (None, "active", "open"):
            return None
    else:
        q = pmus_bbo(r["market"])
        yb, ya, ys, ns = q["yes_bid"], q["yes_ask"], q["yes_size"], q["no_size"]
    if r["side"] == "yes":
        return {"bid": yb, "ask": ya, "ask_size": ys}
    return {"bid": None if ya is None else round(1 - ya, 4), "ask": None if yb is None else round(1 - yb, 4), "ask_size": ns}


def book_side(exchange, market, side):
    """Full order book for the side we buy: (asks, bids) as [(price, shares)], cheapest ask first."""
    if exchange == "Kalshi":
        j = (T.get_json(f"{KALSHI}/markets/{market}/orderbook", retries=2) or {})
        ob = j.get("orderbook_fp") or {}
        yb = [(float(p), float(q)) for p, q in ob.get("yes_dollars") or []]
        nb = [(float(p), float(q)) for p, q in ob.get("no_dollars") or []]
        if not ob:  # older format, cents
            o = j.get("orderbook") or {}
            yb = [(p / 100, float(q)) for p, q in o.get("yes") or []]
            nb = [(p / 100, float(q)) for p, q in o.get("no") or []]
        mine, other = (yb, nb) if side == "yes" else (nb, yb)
        asks = [(round(1 - p, 4), q) for p, q in other]
        bids = mine
    else:
        md = ((T.get_json(f"{PMUS}/v1/markets/{market}/book", retries=2) or {}).get("marketData") or {})
        px = lambda x: float((x.get("px") or {}).get("value"))  # noqa: E731
        offers = [(px(x), float(x["qty"])) for x in md.get("offers") or []]
        bids_y = [(px(x), float(x["qty"])) for x in md.get("bids") or []]
        if side == "yes":
            asks, bids = offers, bids_y
        else:
            asks, bids = [(round(1 - p, 4), q) for p, q in bids_y], [(round(1 - p, 4), q) for p, q in offers]
    return sorted(asks), sorted(bids, reverse=True)


def depth_row(r, ts):
    """How many dollars were on offer at the signal, up to the rule's price cap."""
    asks, bids = book_side(r["exchange"], r["market"], r["side"])
    cap = RULES[r["rule"]]["max_price"]
    upto = [(p, q) for p, q in asks if p <= cap + 1e-9]
    best = asks[0] if asks else (None, 0)
    bb = bids[0] if bids else (None, 0)
    return {"logged_utc": ts, "exchange": r["exchange"], "rule": r["rule"], "market": r["market"], "station": r["station"],
            "date": r["date"], "side": r["side"], "cap": cap, "best_ask": best[0],
            "ask_at_best_usd": round(best[0] * best[1], 2) if best[0] is not None else 0,
            "ask_to_cap_usd": round(sum(p * q for p, q in upto), 2), "ask_to_cap_shares": round(sum(q for _, q in upto), 2),
            "levels_to_cap": len(upto), "best_bid": bb[0], "bid_at_best_usd": round(bb[0] * bb[1], 2) if bb[0] is not None else 0}


def cmd_marks():
    """Every check: price each open position, and add to it while sellers offer more at or below the
    rule's cap (never averaging down), up to $100. Same method as Polymarket.com."""
    now = T.utcnow()
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    entries = [r for r in T.read_csv(ENTRIES_CSV) if not ONLY or r["exchange"] == ONLY]
    done = {r["market"] for r in T.read_csv(RESULTS_CSV)}
    marks, state = _load_json(MARKS_JSON), _load_json(STATE_JSON)
    adds = []
    for r in entries:
        if r["market"] in done or r["rule"] not in RULES:
            continue
        if lst_now(r["station"], now).date() > dt.date.fromisoformat(r["date"]) + dt.timedelta(days=1):
            continue  # long past its day: waiting for settlement only
        try:
            q = quote_side(r)
        except Exception:  # noqa: BLE001
            q = None
        if not q:
            continue
        m = marks.get(r["market"], {})
        bid, ask = q["bid"], q["ask"]
        if bid is not None and ask is not None and ask - bid <= FAIR_MAX_SPREAD:
            fair, ft = round((bid + ask) / 2, 4), ts
        else:
            fair, ft = m.get("fair", float(r["price"])), m.get("fair_t", r["logged_utc"])
        marks[r["market"]] = {"bid": bid, "ask": ask, "fair": fair, "fair_t": ft, "t": ts}
        # scale in
        key = f"{r['rule']}|{r['market']}"
        R = RULES[r["rule"]]
        st = state.setdefault(key, {"dollars": T.fnum(r.get("dollars")) if r.get("dollars") else first_fill(float(r["price"]), T.fnum(r["size"])),
                                    "first_price": float(r["price"]), "seen": {f"{float(r['price']):.2f}": T.fnum(r["size"]) or 0}})
        ln = lst_now(r["station"], now)
        in_window = ln.date().isoformat() == r["date"] and R["hour"] <= ln.hour <= R.get("hour_to", 23)
        if not in_window or st["dollars"] >= TARGET - 0.5 or ask is None or q["ask_size"] is None:
            continue
        mid = (bid + ask) / 2 if bid is not None else ask
        if ask > R["max_price"] or mid < st["first_price"] - 0.005:
            continue
        k = f"{ask:.2f}"
        fresh = q["ask_size"] - st["seen"].get(k, 0)
        st["seen"][k] = max(st["seen"].get(k, 0), q["ask_size"])
        if fresh < 5:
            continue
        add = round(min(TARGET - st["dollars"], fresh * ask), 2)
        if add < 1:
            continue
        st["dollars"] = round(st["dollars"] + add, 2)
        adds.append({"logged_utc": ts, "exchange": r["exchange"], "rule": r["rule"], "market": r["market"],
                     "price": ask, "shares": round(add / ask, 4), "dollars": add})
    _save_json(MARKS_JSON, marks)
    _save_json(STATE_JSON, state)
    T.append_csv(FILLS_CSV, FILL_FIELDS, adds)
    if adds:
        T.log(f"US exchanges: added to {len(adds)} positions")


def positions(now=None):
    """One row per position: entries + later adds, valued at the latest fair price."""
    entries = T.read_csv(ENTRIES_CSV)
    res = {r["market"]: int(r["yes_won"]) for r in T.read_csv(RESULTS_CSV)}
    marks = _load_json(MARKS_JSON)
    fills = {}
    for f in T.read_csv(FILLS_CSV):
        fills.setdefault((f["rule"], f["market"]), []).append(f)
    out = []
    for r in entries:
        p0, fee = float(r["price"]), T.fnum(r["fee_rate"]) or 0
        d0 = T.fnum(r.get("dollars")) if r.get("dollars") else first_fill(p0, T.fnum(r["size"]))
        buys = [(r["logged_utc"], p0, d0)] + [(f["logged_utc"], float(f["price"]), float(f["dollars"])) for f in fills.get((r["rule"], r["market"]), [])]
        buys = [b for b in buys if b[2] > 0]
        shares = sum(d / p for _, p, d in buys)
        cost = sum(d + (d / p) * fee * p * (1 - p) for _, p, d in buys)
        dollars = sum(d for _, _, d in buys)
        won = res.get(r["market"])
        if won is not None and r["side"] == "no":
            won = 1 - won
        m = marks.get(r["market"], {})
        row = {"rule": r["rule"], "exchange": r["exchange"], "station": r["station"], "market": r["market"],
               "date": r["date"], "kind": r["kind"], "side": r["side"], "lo": r["lo"], "hi": r["hi"],
               "dollars": round(dollars, 2), "shares": shares, "cost": cost,
               "avg_price": round(dollars / shares, 4) if shares else None, "fills": len(buys),
               "first": r["logged_utc"], "last": buys[-1][0] if buys else r["logged_utc"],
               "won": won, "bid": m.get("bid"), "fair": m.get("fair"), "marked": m.get("t")}
        if won is not None:
            row["status"] = "won" if won else "lost"
            row["pnl"] = round(shares * won - cost, 2)
        else:
            row["status"] = "open"
            fair = m.get("fair", p0)
            row["value_now"] = round(shares * fair, 2)
            row["open_pnl_mid"] = round(shares * fair - cost, 2)
            row["open_pnl"] = None if m.get("bid") is None else round(shares * m["bid"] - cost, 2)
        out.append(row)
    return out


def migrate_entries():
    """Older logs have no 'dollars' column: rewrite them with the current header once."""
    if not ENTRIES_CSV.exists():
        return
    with open(ENTRIES_CSV, encoding="utf-8") as f:
        head = f.readline().strip().split(",")
    if head == ENTRY_FIELDS:
        return
    import csv
    rows = T.read_csv(ENTRIES_CSV)
    with open(ENTRIES_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=ENTRY_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            r.setdefault("dollars", "")
            w.writerow(r)


def record_pnl():
    ts = T.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    pos = positions()
    rows = []
    for rule, R in RULES.items():
        if ONLY and R["exchange"] != ONLY:
            continue
        ps = [p for p in pos if p["rule"] == rule]
        rows.append({"logged_utc": ts, "rule": rule,
                     "realized": round(sum(p.get("pnl") or 0 for p in ps if p["status"] != "open"), 2),
                     "unrealized": round(sum(p.get("open_pnl_mid") or 0 for p in ps if p["status"] == "open"), 2),
                     "open": sum(1 for p in ps if p["status"] == "open")})
    T.append_csv(PNL_HIST_CSV, PNL_FIELDS, rows)


ONLY = {"kalshi": "Kalshi", "pmus": "Polymarket US"}.get((sys.argv[1:] or [""])[0].lower(), "")


def cmd_snapshot():
    now = T.utcnow()
    entries = T.read_csv(ENTRIES_CSV)
    have = {(r["rule"], r["market"]) for r in entries}
    have_event = {(r["rule"], r["event"]) for r in entries}
    stations = set(KALSHI_SERIES) | set(PMUS_CITY.values())
    try:
        wx = fetch_metars(stations)
    except Exception as ex:  # noqa: BLE001
        T.log(f"  US airport readings failed: {ex}")
        wx = {}
    new = []

    def add(rule, st, day, kind, mk, sig, lo_sf, hi_sf, last, event):
        new.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "exchange": RULES[rule]["exchange"], "rule": rule,
                    "market": mk["market"], "event": event, "station": st, "date": day.isoformat(), "kind": kind,
                    "lo": mk["lo"], "hi": mk["hi"], "side": sig["side"], "price": round(sig["price"], 4),
                    "mid": round(sig["mid"], 4), "size": sig.get("size"), "fee_rate": mk.get("fee"),
                    "extreme": lo_sf if kind == "L" else hi_sf, "latest": last,
                    "dollars": first_fill(sig["price"], sig.get("size"))})
        have.add((rule, mk["market"]))
        have_event.add((rule, event))

    def do_kalshi():
        k_rules = [r for r, R in RULES.items() if R["exchange"] == "Kalshi"]
        k_from = min(RULES[r]["hour"] for r in k_rules)
        k_to = max(RULES[r].get("hour_to", 23) for r in k_rules)
        hrrr = {}
        if any(k_from <= lst_now(s, now).hour <= k_to for s in KALSHI_SERIES):
            try:
                hrrr = fetch_hrrr(set(KALSHI_SERIES))
            except Exception as ex:  # noqa: BLE001
                T.log(f"  HRRR forecast failed: {ex}")
        for st, ser in KALSHI_SERIES.items():
            ln = lst_now(st, now)
            day, hour = ln.date(), ln.hour
            if not (k_from <= hour <= k_to):
                continue
            lo_sf, hi_sf, last = day_extremes(wx.get(st, []), st, day, now - dt.timedelta(minutes=5))
            if hi_sf is None or last is None:
                continue
            rest = rest_of_day_max(hrrr.get(st), st, day, now, last)
            mks = None
            for rule in k_rules:
                R = RULES[rule]
                if not (R["hour"] <= hour <= R["hour_to"]):
                    continue
                if mks is None:
                    try:
                        mks = kalshi_markets(ser["H"], day)
                    except Exception as ex:  # noqa: BLE001
                        T.log(f"  Kalshi {ser['H']} failed: {ex}")
                        mks = []
                for mk in mks:
                    if not mk["open"] or (rule, mk["event"]) in have_event:
                        continue
                    sig = check_rule(rule, mk, lo_sf, hi_sf, last, hour, rest)
                    if sig:
                        add(rule, st, day, "H", mk, sig, lo_sf, hi_sf, last, mk["event"])
                        break

    def do_pmus():
        try:
            pm = pmus_open_markets()
        except Exception as ex:  # noqa: BLE001
            T.log(f"  Polymarket US list failed: {ex}")
            pm = []
        for m in pm:
            info = pmus_range(m.get("slug", ""))
            if not info or info["city"] not in PMUS_CITY:
                continue
            st = PMUS_CITY[info["city"]]
            ln = lst_now(st, now)
            if info["date"] != ln.date().isoformat():
                continue
            rule = "PH" if info["kind"] == "H" else "PL"
            if ln.hour < RULES[rule]["hour"] or (rule, m["slug"]) in have:
                continue
            event = m["slug"].rsplit("-", 1)[0]
            if rule == "PH" and (rule, event) in have_event:
                continue
            lo_sf, hi_sf, last = day_extremes(wx.get(st, []), st, ln.date(), now - dt.timedelta(minutes=5))
            if lo_sf is None:
                continue
            # cheap pre-check before asking for the order book
            if rule == "PH" and not (info["lo"] <= hi_sf <= info["hi"]):
                continue
            if rule == "PL" and info["lo"] < lo_sf + 1:
                continue
            try:
                q = pmus_bbo(m["slug"])
            except Exception:  # noqa: BLE001
                continue
            mk = {"market": m["slug"], "lo": info["lo"], "hi": info["hi"], "fee": T.fnum(m.get("feeCoefficient")) or 0.095, **q}
            sig = check_rule(rule, mk, lo_sf, hi_sf, last, ln.hour)
            if sig:
                add(rule, st, ln.date(), info["kind"], mk, sig, lo_sf, hi_sf, last, event)
    # Each exchange runs on its own: a failure on one never stops the other (or Polymarket.com,
    # which runs from paper.py with its own files).
    for name, fn in (("Kalshi", do_kalshi), ("Polymarket US", do_pmus)):
        if ONLY and ONLY != name:
            continue
        try:
            fn()
        except Exception as ex:  # noqa: BLE001
            T.log(f"  {name} check failed: {ex}")
    T.append_csv(ENTRIES_CSV, ENTRY_FIELDS, new)
    T.log(f"US exchanges: logged {len(new)} entries {[r['rule'] for r in new]}")
    depth = []
    for r in new:
        try:
            depth.append(depth_row(r, r["logged_utc"]))
        except Exception as ex:  # noqa: BLE001
            T.log(f"  order book for {r['market']} failed: {ex}")
    T.append_csv(DEPTH_CSV, DEPTH_FIELDS, depth)


def cmd_settle():
    entries = T.read_csv(ENTRIES_CSV)
    done = {r["market"] for r in T.read_csv(RESULTS_CSV)}
    today = T.utcnow().date()
    pending = {r["market"]: r for r in entries if r["market"] not in done and dt.date.fromisoformat(r["date"]) < today
               and (not ONLY or r["exchange"] == ONLY)}
    if not pending:
        return
    rows, ts = [], T.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    pm_closed = None
    for mkt, r in pending.items():
        try:
            if r["exchange"] == "Kalshi":
                m = (T.get_json(f"{KALSHI}/markets/{mkt}", retries=2) or {}).get("market") or {}
                if m.get("result") in ("yes", "no"):
                    rows.append({"market": mkt, "yes_won": 1 if m["result"] == "yes" else 0, "settled_utc": ts})
            else:
                if pm_closed is None:
                    pm_closed = {}
                    d = dt.date.fromisoformat(min(x["date"] for x in pending.values()))
                    off = 0
                    while off < 4000:
                        j = T.get_json(f"{PMUS}/v1/markets", {"categories": "climate", "closed": "true", "limit": 200, "offset": off,
                                                             "endDateMin": f"{d}T00:00:00Z"}, retries=2)
                        ms = (j or {}).get("markets") or []
                        for x in ms:
                            pm_closed[x.get("slug")] = x
                        if len(ms) < 200:
                            break
                        off += 200
                x = pm_closed.get(mkt)
                if x:
                    import json
                    oc, op = x.get("outcomes"), x.get("outcomePrices")
                    oc = json.loads(oc) if isinstance(oc, str) else oc
                    op = json.loads(op) if isinstance(op, str) else op
                    if oc and op and "Yes" in oc:
                        p = float(op[oc.index("Yes")])
                        if p >= 0.99 or p <= 0.01:
                            rows.append({"market": mkt, "yes_won": 1 if p >= 0.99 else 0, "settled_utc": ts})
        except Exception:  # noqa: BLE001
            continue
    T.append_csv(RESULTS_CSV, RESULT_FIELDS, rows)
    if rows:
        T.log(f"US exchanges: settled {len(rows)} markets")


# ------------------------------------------------------------------ scoring
def depth_stats(rows, rules, fmt_time):
    """Summary of how much was on offer at each signal, per rule, plus the latest rows."""
    def pct(xs, q):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(q * (len(xs) - 1) + 0.5))], 0) if xs else None
    per = {}
    for rule in rules + ["ALL"]:
        xs = [float(d["ask_to_cap_usd"]) for d in rows if rule == "ALL" or d["rule"] == rule]
        per[rule] = {"n": len(xs), "p25": pct(xs, 0.25), "median": pct(xs, 0.5), "p75": pct(xs, 0.75),
                     "max": round(max(xs), 0) if xs else None,
                     "ge100": round(sum(x >= 100 for x in xs) / len(xs), 3) if xs else None,
                     "ge500": round(sum(x >= 500 for x in xs) / len(xs), 3) if xs else None,
                     "ge1000": round(sum(x >= 1000 for x in xs) / len(xs), 3) if xs else None}
    recent = []
    for d in sorted(rows, key=lambda d: d["logged_utc"], reverse=True)[:120]:
        recent.append({"t": fmt_time(d["logged_utc"]), "rule": d["rule"], "city": CITY.get(d["station"], d["station"]),
                       "side": d["side"].upper(), "market": d["market"], "cap": T.fnum(d["cap"]),
                       "best_ask": T.fnum(d["best_ask"]), "ask_at_best": T.fnum(d["ask_at_best_usd"]),
                       "to_cap": T.fnum(d["ask_to_cap_usd"]), "levels": int(d["levels_to_cap"] or 0),
                       "best_bid": T.fnum(d["best_bid"]), "bid_at_best": T.fnum(d["bid_at_best_usd"])})
    return {"per": per, "recent": recent}


def calendar(ps):
    """{market day: {rule: {pnl, won, lost, open, settled}}}: settled P&L plus open positions at a fair price."""
    cal = {}
    for p in ps:
        d = cal.setdefault(p["date"], {}).setdefault(p["rule"], {"pnl": 0.0, "won": 0, "lost": 0, "open": 0})
        if p["status"] == "open":
            d["open"] += 1
            d["pnl"] += p.get("open_pnl_mid") or 0
        else:
            d["won" if p["status"] == "won" else "lost"] += 1
            d["pnl"] += p.get("pnl") or 0
    for day in cal.values():
        for v in day.values():
            v["pnl"] = round(v["pnl"], 2)
    return cal


def us_stats():
    from zoneinfo import ZoneInfo
    from paper import ampm, utc_to_home, HOME_TZ
    home = ZoneInfo(HOME_TZ)
    now = T.utcnow()
    pos = positions()
    entries = T.read_csv(ENTRIES_CSV)
    stations_of = {"Kalshi": list(KALSHI_SERIES), "Polymarket US": sorted(set(PMUS_CITY.values()))}
    rng = lambda p: (f"{p['lo']}-{p['hi']}" if p["lo"] != "-999" and p["hi"] != "999" else  # noqa: E731
                     (f"{p['hi']} or below" if p["lo"] == "-999" else f"{p['lo']} or above")) + "°F"
    out = {"rules": [], "backtest": BACKTEST, "live": {}, "daily": {}}
    for rule, R in RULES.items():
        ps = [p for p in pos if p["rule"] == rule]
        st = [p for p in ps if p["status"] != "open"]
        wins = sum(1 for p in st if p["status"] == "won")
        pnl = sum(p["pnl"] for p in st)
        cost = sum(p["cost"] for p in st)
        out["rules"].append({"rule": rule, "exchange": R["exchange"], "signals": len(ps), "settled": len(st),
                             "wins": wins, "losses": len(st) - wins, "pending": len(ps) - len(st),
                             "win_rate": round(wins / len(st), 3) if st else None, "pnl": round(pnl, 2),
                             "invested": round(sum(p["dollars"] for p in ps), 2),
                             "roi": round(pnl / cost, 4) if cost else None})
        daily, run = {}, 0.0
        for p in st:
            daily[p["date"]] = daily.get(p["date"], 0) + p["pnl"]
        out["daily"][rule] = [[d, round(run := run + daily[d], 2)] for d in sorted(daily)]
    hist = T.read_csv(PNL_HIST_CSV)
    for ex, key in (("Kalshi", "kalshi"), ("Polymarket US", "pmus")):
        rules = [r for r, R in RULES.items() if R["exchange"] == ex]
        ps = [p for p in pos if p["exchange"] == ex]
        L = {"now": ampm(now.astimezone(home).strftime("%Y-%m-%d %H:%M")), "rules": rules}
        L["record"] = {r: {"won": sum(1 for p in ps if p["rule"] == r and p["status"] == "won"),
                           "lost": sum(1 for p in ps if p["rule"] == r and p["status"] == "lost"),
                           "realized": round(sum(p.get("pnl") or 0 for p in ps if p["rule"] == r and p["status"] != "open"), 2)} for r in rules}
        op = [p for p in ps if p["status"] == "open"]
        L["open_now"] = {r: sum(1 for p in op if p["rule"] == r) for r in rules}
        L["calendar"] = calendar(ps)
        L["open_pnl"] = {"mid": round(sum(p["open_pnl_mid"] for p in op), 2),
                         "bid": round(sum(p["open_pnl"] if p["open_pnl"] is not None else p["open_pnl_mid"] for p in op), 2),
                         "cost": round(sum(p["cost"] for p in op), 2),
                         "settled": round(sum(p.get("pnl") or 0 for p in ps if p["status"] != "open"), 2)}
        ordered = sorted(op, key=lambda p: p["first"], reverse=True) + sorted([p for p in ps if p["status"] != "open"], key=lambda p: p["first"], reverse=True)[:60]
        L["positions"] = [{"rule": p["rule"], "city": CITY.get(p["station"], p["station"]), "market": "high" if p["kind"] == "H" else "low",
                           "bucket": rng(p) + (" · NO" if p["side"] == "no" else ""), "date": p["date"], "dollars": p["dollars"],
                           "avg_price": p["avg_price"], "mid": p.get("fair"), "bid": p.get("bid"),
                           "marked": utc_to_home(p["marked"]).split(", ")[-1] if p.get("marked") else "",
                           "value_now": p.get("value_now"), "open_pnl_mid": p.get("open_pnl_mid"), "open_pnl": p.get("open_pnl"),
                           "fills": p["fills"], "last": utc_to_home(p["last"]), "status": p["status"], "pnl": p.get("pnl"),
                           # the climate day ends at local-standard-time midnight: after that the weather can't change it
                           "decides": (dt.datetime.combine(dt.date.fromisoformat(p["date"]) + dt.timedelta(days=1), dt.time())
                                       - dt.timedelta(hours=STD_OFFSET[p["station"]])).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           "local_now": lst_now(p["station"], now).strftime("%H:%M")} for p in ordered]
        feed = []
        res = {p["market"]: p["won"] for p in ps}
        for r in entries:
            if r["exchange"] != ex:
                continue
            p0 = float(r["price"])
            d0 = T.fnum(r.get("dollars")) if r.get("dollars") else first_fill(p0, T.fnum(r["size"]))
            feed.append({"utc": r["logged_utc"], "kind": "Signal", "rule": r["rule"], "city": CITY.get(r["station"], r["station"]),
                         "market": "high" if r["kind"] == "H" else "low", "date": r["date"],
                         "bucket": rng(r) + (" · NO" if r["side"] == "no" else ""), "price": p0, "dollars": d0, "won": res.get(r["market"])})
        bykey = {(r["rule"], r["market"]): r for r in entries}
        for f in T.read_csv(FILLS_CSV):
            r = bykey.get((f["rule"], f["market"]))
            if not r or r["exchange"] != ex:
                continue
            feed.append({"utc": f["logged_utc"], "kind": "Added", "rule": f["rule"], "city": CITY.get(r["station"], r["station"]),
                         "market": "high" if r["kind"] == "H" else "low", "date": r["date"],
                         "bucket": rng(r) + (" · NO" if r["side"] == "no" else ""), "price": float(f["price"]),
                         "dollars": float(f["dollars"]), "won": res.get(f["market"])})
        feed.sort(key=lambda x: x["utc"], reverse=True)
        for x in feed:
            x["t"] = utc_to_home(x.pop("utc"))
        L["feed"] = feed[:80]
        # cities inside each rule's hours, by hour of the Central day; and right now
        today = now.astimezone(home).date()
        L["windows"], L["active_now"] = [], {}
        for h in range(24):
            t_utc = dt.datetime(today.year, today.month, today.day, h, tzinfo=home).astimezone(dt.timezone.utc).replace(tzinfo=None)
            L["windows"].append({r: sum(1 for s in stations_of[ex] if RULES[r]["hour"] <= lst_now(s, t_utc).hour <= RULES[r].get("hour_to", 23)) for r in rules})
        for r in rules:
            L["active_now"][r] = sorted(CITY.get(s, s) for s in stations_of[ex]
                                        if RULES[r]["hour"] <= lst_now(s, now).hour <= RULES[r].get("hour_to", 23))
        L["by_hour"] = {r: [0] * 24 for r in rules}
        for r in entries:
            if r["exchange"] == ex and r["rule"] in L["by_hour"]:
                t = dt.datetime.strptime(r["logged_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).astimezone(home)
                L["by_hour"][r["rule"]][t.hour] += 1
        # P&L line over time (realized + unrealized per rule, and the exchange total)
        series, ts = {}, []
        for h in hist:
            if h["rule"] not in rules:
                continue
            if not ts or ts[-1] != h["logged_utc"]:
                ts.append(h["logged_utc"])
            series.setdefault(h["logged_utc"], {})[h["rule"]] = float(h["realized"]) + float(h["unrealized"])
        ts = ts[-2000:]
        PH = {"t": [utc_to_home(t) for t in ts], "ALL": []}
        last = {r: 0.0 for r in rules}
        for r in rules:
            PH[r] = []
        for t in ts:
            for r in rules:
                last[r] = series[t].get(r, last[r])
                PH[r].append(round(last[r], 2))
            PH["ALL"].append(round(sum(last.values()), 2))
        L["pnl_history"] = PH
        L["depth"] = depth_stats([d for d in T.read_csv(DEPTH_CSV) if d["exchange"] == ex], rules, utc_to_home)
        out["live"][key] = L
    return out


def main():
    migrate_entries()
    try:
        cmd_snapshot()
    except Exception as ex:  # noqa: BLE001
        T.log(f"US exchanges snapshot failed: {ex}")
    for name, fn in (("marks", cmd_marks), ("settle", cmd_settle), ("P&L history", record_pnl)):
        try:
            fn()
        except Exception as ex:  # noqa: BLE001
            T.log(f"US exchanges {name} failed: {ex}")


if __name__ == "__main__":
    main()
