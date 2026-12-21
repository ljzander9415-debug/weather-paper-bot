"""One-off research replay (never trades): three ideas on Polymarket.com, Oct 23 - Dec 19.

1. H1 hours: which noon-ish window of hourly 65-80c buys on highs makes the most.
2. L1 price band now that it starts at 8 AM local: does a wider/higher band help?
3. H2, the mirror of L2 for highs: after an afternoon hour, once the temperature has fallen
   a set amount below the day's high so far, buy the range holding that high.
   L2 itself is replayed too, as a check that the replay matches the earlier backtest.

Prices: Polymarket's recorded history (Data API v2, 30-minute buckets, 3-hour for the oldest days),
each bucket used only after it has ended. Temperatures: routine METARs from the Iowa Environmental
Mesonet archive. Every buy is $1 at the recorded price plus a cost allowance for spread and fees.
Writes data/bt2_results.json.
"""
import datetime as dt
import json
import math
import re
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tracker as T
import paper as P
import bt_l1 as B

START, END, SPLIT = B.START, B.END, B.SPLIT
OUT = Path("data/bt2_results.json")
STEP = 600
COST_HIGH, COST_LOW = 0.02, 0.06       # same allowances as the original backtests
COST_H2 = 0.04                         # between the two: a new rule, priced conservatively
IEM = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"

# GitHub's runners have no IPv6 route, and the Mesonet resolves to IPv6 first: force IPv4.
import socket
_gai = socket.getaddrinfo
socket.getaddrinfo = lambda host, port, family=0, *a, **k: _gai(host, port, socket.AF_INET, *a, **k)

# --- the variants -------------------------------------------------------------------------------
H1_WINDOWS = [(s, e) for s in range(9, 16) for e in range(s, 19) if e - s <= 7]      # local hours, inclusive
H1_BANDS = [(0.65, 0.80), (0.60, 0.80), (0.65, 0.85), (0.70, 0.85)]
L1_BANDS = [(lo, hi) for lo in (0.40, 0.50, 0.60) for hi in (0.80, 0.85, 0.90, 0.95)]
L1_FROM = 8
H2_HOURS = [12, 13, 14, 15, 16, 17]
H2_DROPS = {"C": [1, 2, 3], "F": [2, 3, 4, 5]}   # degrees below the high so far (rounded readings)
H2_BANDS = [(0.30, 0.90), (0.50, 0.90), (0.50, 0.95), (0.70, 0.97)]


MS_STATIONS = None


def meteostat_id(icao):
    """Meteostat station id for an ICAO code (from Meteostat's free bulk station list)."""
    global MS_STATIONS
    if MS_STATIONS is None:
        import gzip
        MS_STATIONS = {}
        for name in ("lite", "full"):
            try:
                with urllib.request.urlopen("https://bulk.meteostat.net/v2/stations/%s.json.gz" % name, timeout=120) as r:
                    rows = json.loads(gzip.decompress(r.read()))
                for st in rows:
                    ic = ((st.get("identifiers") or {}).get("icao") or "").upper()
                    if ic and ic not in MS_STATIONS:
                        MS_STATIONS[ic] = st["id"]
                print(f"  Meteostat station list ({name}): {len(MS_STATIONS)} with ICAO codes", flush=True)
                break
            except Exception as ex:  # noqa: BLE001
                print(f"  Meteostat station list {name}: {ex}", flush=True)
    return MS_STATIONS.get(icao)


def readings(station, unit):
    """[(utc datetime, rounded temperature)] hourly, from Meteostat's free bulk archive
    (built from METAR/SYNOP reports). Hourly only, so a little coarser than live METARs."""
    if station == "VHKO":
        return None
    sid = meteostat_id(station)
    if not sid:
        return None
    import gzip
    try:
        with urllib.request.urlopen(f"https://bulk.meteostat.net/v2/hourly/{sid}.csv.gz", timeout=120) as r:
            text = gzip.decompress(r.read()).decode("utf-8", "replace")
    except Exception as ex:  # noqa: BLE001
        print(f"  Meteostat {station}/{sid}: {ex}", flush=True)
        return None
    s0 = dt.datetime.combine(START - dt.timedelta(days=2), dt.time())
    s1 = dt.datetime.combine(END + dt.timedelta(days=2), dt.time())
    out = []
    for line in text.splitlines():
        parts = line.split(",")
        if len(parts) < 3 or not parts[2]:
            continue
        try:
            t = dt.datetime.fromisoformat(parts[0]) + dt.timedelta(hours=int(parts[1]))
            c = float(parts[2])
        except ValueError:
            continue
        if not (s0 <= t <= s1):
            continue
        v = c * 9 / 5 + 32 if unit == "F" else c
        out.append((t, math.floor(v + 0.5 + 1e-9)))
    out.sort()
    return out if len(out) > 100 else None


def grid(e, tz):
    """Prices on a 10-minute grid over the market's local day: (times, local hours, [[price per range]])."""
    t0 = int(P.local_midnight_utc(tz, e["date"]).replace(tzinfo=dt.timezone.utc).timestamp())
    t1 = t0 + 24 * 3600
    series = [B.history(b["token"], t0, t1) for b in e["buckets"]]
    if sum(1 for s in series if s) < len(series) * 0.6:
        return None
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    idx, last = [0] * len(series), [None] * len(series)
    ts, hrs, rows = [], [], []
    for t in range(t0, t1, STEP):
        for i, s in enumerate(series):
            while idx[i] < len(s) and s[idx[i]][0] <= t:
                last[i] = s[idx[i]][1]
                idx[i] += 1
        ts.append(t)
        hrs.append(dt.datetime.fromtimestamp(t, z).hour)
        rows.append(list(last))
    return ts, hrs, rows


def clean(row, n):
    known = [p for p in row if p is not None]
    return len(known) >= n * 0.6 and 0.90 <= sum(known) <= 1.15


def trade(p, won, cost):
    return round(won / (p + cost) - 1, 4)


def run_event(e, tz, obs):
    g = grid(e, tz)
    if not g:
        return None
    won = [1.0 if (b["yes_price"] or 0) > 0.5 else 0.0 for b in e["buckets"]]
    if sum(won) != 1:
        return None
    ts, hrs, rows = g
    n = len(rows[0])
    out = {}
    if e["kind"] == "high":
        # H1: once per range per local hour inside the window, first moment the price is in the band
        firsts = {}   # (band, hour, i) -> price
        for k, h in enumerate(hrs):
            for i, p in enumerate(rows[k]):
                if p is None:
                    continue
                for band in H1_BANDS:
                    if band[0] <= p < band[1] and (band, h, i) not in firsts:
                        firsts[(band, h, i)] = p
        for band in H1_BANDS:
            for (s, en) in H1_WINDOWS:
                key = f"H1|{band[0]:.2f}-{band[1]:.2f}|{s}-{en}"
                out[key] = [trade(p, won[i], COST_HIGH) for (b2, h, i), p in firsts.items() if b2 == band and s <= h <= en]
        # H2: needs readings
        if obs:
            t0 = dt.datetime.utcfromtimestamp(ts[0])
            day_obs = [(t, v) for t, v in obs if t0 <= t < t0 + dt.timedelta(days=1)]
            if len(day_obs) >= 8:
                done = set()
                j = 0
                hi_so_far, latest = None, None
                for k, t in enumerate(ts):
                    tt = dt.datetime.utcfromtimestamp(t) - dt.timedelta(minutes=10)   # a report is out ~10 min after
                    while j < len(day_obs) and day_obs[j][0] <= tt:
                        v = day_obs[j][1]
                        hi_so_far = v if hi_so_far is None else max(hi_so_far, v)
                        latest = v
                        j += 1
                    if hi_so_far is None or not clean(rows[k], n):
                        continue
                    for i, b in enumerate(e["buckets"]):
                        p = rows[k][i]
                        if p is None or not (b["lo"] <= hi_so_far <= b["hi"]):
                            continue
                        for h0 in H2_HOURS:
                            if hrs[k] < h0:
                                continue
                            for d in H2_DROPS[e["unit"]]:
                                if latest > hi_so_far - d:
                                    continue
                                for band in H2_BANDS:
                                    key = f"H2|{band[0]:.2f}-{band[1]:.2f}|{h0}|{d}{e['unit']}"
                                    if band[0] <= p < band[1] and (key, i) not in done:
                                        done.add((key, i))
                                        out.setdefault(key, []).append(trade(p, won[i], COST_H2))
    else:
        if e["station"] not in P.L1_SKIP_STATIONS:
            for band in L1_BANDS:
                key = f"L1|{band[0]:.2f}-{band[1]:.2f}|{L1_FROM}"
                seen, res = set(), []
                for k, h in enumerate(hrs):
                    if h < L1_FROM or not clean(rows[k], n):
                        continue
                    for i, p in enumerate(rows[k]):
                        if p is not None and band[0] <= p < band[1] and i not in seen:
                            seen.add(i)
                            res.append(trade(p, won[i], COST_LOW))
                out[key] = res
        # L2 reference: after 9 AM, low so far set (latest >= low + 2C/3F), range holding the low, 50-90c
        if obs:
            t0 = dt.datetime.utcfromtimestamp(ts[0])
            day_obs = [(t, v) for t, v in obs if t0 <= t < t0 + dt.timedelta(days=1)]
            if len(day_obs) >= 8:
                need = 3 if e["unit"] == "F" else 2
                seen, res, j = set(), [], 0
                lo_so_far, latest = None, None
                for k, t in enumerate(ts):
                    tt = dt.datetime.utcfromtimestamp(t) - dt.timedelta(minutes=10)
                    while j < len(day_obs) and day_obs[j][0] <= tt:
                        v = day_obs[j][1]
                        lo_so_far = v if lo_so_far is None else min(lo_so_far, v)
                        latest = v
                        j += 1
                    if lo_so_far is None or hrs[k] < 9 or latest < lo_so_far + need or not clean(rows[k], n):
                        continue
                    for i, b in enumerate(e["buckets"]):
                        p = rows[k][i]
                        if p is not None and b["lo"] <= lo_so_far <= b["hi"] and 0.50 <= p < 0.90 and i not in seen:
                            seen.add(i)
                            res.append(trade(p, won[i], COST_LOW))
                out["L2|ref"] = res
    return out


OBS = {}


def safe_run(e):
    try:
        return run_event(e, B.TZC[e["station"]], OBS.get(e["station"]))
    except Exception as ex:  # noqa: BLE001
        print(f"  {e['slug']}: {ex}", flush=True)
        return None


def summarize(res):
    agg = {}
    for e, r in res:
        m = "m1" if e["date"] < SPLIT else "m2"
        for key, trades in r.items():
            a = agg.setdefault(key, {"m1": [0, 0, 0.0], "m2": [0, 0, 0.0]})
            a[m][0] += len(trades)
            a[m][1] += sum(1 for x in trades if x > 0)
            a[m][2] += sum(trades)
    out = {}
    for key, a in agg.items():
        row = {}
        for m in ("m1", "m2"):
            n, w, p = a[m]
            row[m] = {"trades": n, "win": round(w / n, 3) if n else None, "pnl": round(p, 2), "roi": round(p / n, 4) if n else None}
        n = a["m1"][0] + a["m2"][0]
        p = a["m1"][2] + a["m2"][2]
        row["all"] = {"trades": n, "win": round((a["m1"][1] + a["m2"][1]) / n, 3) if n else None,
                      "pnl": round(p, 2), "roi": round(p / n, 4) if n else None}
        out[key] = row
    return out


def main():
    evs = [x for x in (P.parse_market_event(e) for e in B.closed_events()) if x]
    evs = [x for x in evs if x["station"] and START <= x["date"] <= END and all(b["token"] for b in x["buckets"])]
    print(f"{len(evs)} events ({sum(1 for x in evs if x['kind'] == 'high')} highs)", flush=True)
    try:
        B.TZC.update(json.loads(P.TZ_JSON.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        pass
    for e in evs:
        P.station_tz(e["station"], B.TZC)
    units = {}
    for e in evs:
        units.setdefault(e["station"], e["unit"])
    t_obs = time.time()
    for st, u in sorted(units.items()):
        try:
            r = readings(st, u)
        except Exception as ex:  # noqa: BLE001
            print(f"  readings {st} failed: {ex}", flush=True)
            r = None
        OBS[st] = r
        print(f"  readings {st}: {len(r) if r else 0}", flush=True)
    print(f"readings for {sum(1 for v in OBS.values() if v)}/{len(OBS)} stations in {time.time() - t_obs:.0f}s", flush=True)
    jobs = [e for e in evs if B.TZC.get(e["station"])]
    res, done, t_start = [], 0, time.time()
    with ThreadPoolExecutor(8) as ex:
        for e, r in zip(jobs, ex.map(safe_run, jobs)):
            done += 1
            if r:
                res.append((e, r))
            if done % 100 == 0:
                print(f"  {done}/{len(jobs)} events, {time.time() - t_start:.0f}s, {len(res)} usable", flush=True)
    out = {"generated": T.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "events": len(res),
           "costs": {"high": COST_HIGH, "low": COST_LOW, "h2": COST_H2}, "results": summarize(res)}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    R = out["results"]
    for prefix in ("H1|0.65-0.80|12-16", "L1|0.50-0.80|8", "L2|ref"):
        if prefix in R:
            print(prefix, R[prefix])
    best = sorted((k for k in R if k.startswith("H2")), key=lambda k: -R[k]["all"]["pnl"])[:10]
    for k in best:
        print(k, R[k]["all"], "m1", R[k]["m1"]["roi"], "m2", R[k]["m2"]["roi"])


if __name__ == "__main__":
    sys.exit(main())
