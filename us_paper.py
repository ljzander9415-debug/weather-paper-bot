#!/usr/bin/env python3
"""
Paper trading on the US-legal exchanges (Kalshi and Polymarket US). Never places a trade.

Kalshi and Polymarket US settle on the National Weather Service daily climate report
(local standard time). Hourly airport reports alone matched that report only about half
the time; adding the 6-hourly max/min groups that airports put in their reports raised the
match to about 92% (lows) and 96% (highs) during the day. These rules use that.

Rules (tuned Nov 20 - Dec 19, 2026, checked on Oct 23 - Nov 19; real bid/ask + fees):
  KM  Kalshi highs, morning "high already set": 10 AM - 2 PM local standard time, buy YES on
      the range holding the high so far when it is 1F+ cooler now AND the HRRR short-range
      forecast (corrected to the current reading) keeps the rest of the day 2F+ below that high,
      priced 80-95c. Backtest +8.5% / +11.9% (42 trades, all won).
  KC  Kalshi highs, all day (from the separate cbbot build, 120 days, 15 cities): from 10 AM
      local standard time, the range holding the high so far once it is 2F cooler and the
      forecast keeps the rest of the day 4F+ below it, priced 70-97c. 155 trades, 9 losses,
      +4.3% on unseen days, +1.8% on the tuning days (the earlier 13-city run: 141 trades,
      +6.8% / +2.7%). 307 of 378 nearby settings were profitable on the unseen half.
      (cbbot used day-before forecasts; this paper version uses the same-day HRRR.)
  Kalshi LOWS: tested in both builds and rejected. "Low already set" lost 13-20% at 50-95c
      even with climate-report-accurate readings (88% settlement match); 85-97c from 6 AM was
      about +2% on 45 trades, not significant. No Kalshi lows rule is paper-traded.
  KH  Kalshi highs, afternoon: 1 PM - 5 PM local standard time, same range, 2F+ cooler now,
      HRRR rest of day 2F+ below the high, priced 70-90c. Untouched month +15.6% (18 trades,
      all won); with the looser 1F forecast margin it was +16.5% / +5.2% (41 trades).
  PH  Polymarket US highs: from 11 AM, range holding the high so far once 3F cooler, 50-90c.
      Backtest +17.8% / +30.0% (39 trades).
  PL  Polymarket US lows, "range can't win": from 6 AM local standard time, buy NO on any
      range sitting entirely above the low so far, NO priced 30-97c. Won 63 of 63 in the
      backtest (+23.7% / +35.2%), but Polymarket US price history is trade samples, not real
      asking prices, so treat it as unproven until the live test shows real prices.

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
                "lo", "hi", "side", "price", "mid", "size", "fee_rate", "extreme", "latest"]
RESULT_FIELDS = ["market", "yes_won", "settled_utc"]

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

RULES = {
    "KM": {"exchange": "Kalshi", "desc": "Kalshi highs, morning: high set + HRRR agrees (10 AM-2 PM), 80-95c",
           "kind": "H", "side": "yes", "hour": 10, "hour_to": 13, "margin": 1, "fc_margin": 2, "band": (0.80, 0.95), "max_price": 0.96},
    "KH": {"exchange": "Kalshi", "desc": "Kalshi highs, afternoon: high set + HRRR 2F below (1-5 PM, 2F cooler), 70-90c",
           "kind": "H", "side": "yes", "hour": 13, "hour_to": 16, "margin": 2, "fc_margin": 2, "band": (0.70, 0.90), "max_price": 0.92},
    "KC": {"exchange": "Kalshi", "desc": "Kalshi highs, all day (cbbot rule): 10 AM+, 2F below the high, forecast 4F+ cooler, 70-97c",
           "kind": "H", "side": "yes", "hour": 10, "hour_to": 23, "margin": 2, "fc_margin": 4, "band": (0.70, 0.97), "max_price": 0.97},
    "PH": {"exchange": "Polymarket US", "desc": "Polymarket US highs: high already set (11 AM+, 3F below), 50-90c",
           "kind": "H", "side": "yes", "hour": 11, "margin": 3, "band": (0.50, 0.90), "max_price": 0.95},
    "PL": {"exchange": "Polymarket US", "desc": "Polymarket US lows: NO on ranges above the low so far (6 AM+), 30-97c",
           "kind": "L", "side": "no", "hour": 6, "band": (0.30, 0.97), "max_price": 0.97},
}
BACKTEST = {"KC": {"U": [155, 0.043], "T": [155, 0.018]}, "KM": {"U": [18, 0.085], "T": [24, 0.119]}, "KH": {"U": [18, 0.156], "T": [24, 0.052]}, "PH": {"U": [17, 0.178], "T": [22, 0.300]},
            "PL": {"U": [22, 0.237], "T": [41, 0.352]}}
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
                    "extreme": lo_sf if kind == "L" else hi_sf, "latest": last})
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
def us_stats():
    entries = T.read_csv(ENTRIES_CSV)
    res = {r["market"]: int(r["yes_won"]) for r in T.read_csv(RESULTS_CSV)}
    out = {"rules": [], "recent": [], "daily": {}, "backtest": BACKTEST}
    for rule, R in RULES.items():
        rs = [r for r in entries if r["rule"] == rule]
        settled = [r for r in rs if r["market"] in res]
        pnl = wins = 0.0
        daily = {}
        for r in settled:
            p, fr = float(r["price"]), T.fnum(r["fee_rate"]) or 0
            won = res[r["market"]] if r["side"] == "yes" else 1 - res[r["market"]]
            cost = p + fr * p * (1 - p)
            x = won / cost - 1
            pnl += x
            wins += won
            daily[r["date"]] = daily.get(r["date"], 0) + x
        run, ser = 0.0, []
        for d in sorted(daily):
            run += daily[d]
            ser.append([d, round(run, 3)])
        out["daily"][rule] = ser
        out["rules"].append({"rule": rule, "exchange": R["exchange"], "desc": R["desc"], "signals": len(rs),
                             "settled": len(settled), "wins": int(wins), "losses": len(settled) - int(wins),
                             "pending": len(rs) - len(settled), "win_rate": round(wins / len(settled), 3) if settled else None,
                             "pnl": round(pnl, 2), "roi": round(pnl / len(settled), 4) if settled else None})
    # newest 40 per exchange, so a busy exchange can't push the other off the list
    by_ex = {}
    for r in sorted(entries, key=lambda r: r["logged_utc"])[::-1]:
        by_ex.setdefault(r["exchange"], []).append(r)
    newest = [r for ex in by_ex.values() for r in ex[:40]]
    for r in sorted(newest, key=lambda r: r["logged_utc"])[::-1]:
        won = res.get(r["market"])
        if won is not None and r["side"] == "no":
            won = 1 - won
        rng = (f"{r['lo']}-{r['hi']}" if r["lo"] != "-999" and r["hi"] != "999" else
               (f"{r['hi']} or below" if r["lo"] == "-999" else f"{r['lo']} or above"))
        out["recent"].append({"t": r["logged_utc"], "rule": r["rule"], "exchange": r["exchange"],
                              "city": CITY.get(r["station"], r["station"]), "kind": "high" if r["kind"] == "H" else "low",
                              "range": rng + "°F", "side": r["side"].upper(), "price": T.fnum(r["price"]),
                              "so_far": r["extreme"], "result": None if won is None else ("won" if won else "lost")})
    return out


def main():
    try:
        cmd_snapshot()
    except Exception as ex:  # noqa: BLE001
        T.log(f"US exchanges snapshot failed: {ex}")
    try:
        cmd_settle()
    except Exception as ex:  # noqa: BLE001
        T.log(f"US exchanges settle failed: {ex}")


if __name__ == "__main__":
    main()
