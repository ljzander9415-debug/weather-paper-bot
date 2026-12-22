"""One-off research replay (never trades): H2 "high already set" on Polymarket.com and Kalshi,
Oct 23 - Dec 19 2026.

H2: from a given local hour, once the latest reading is a set amount below the day's high so far,
buy the range holding that high. Temperatures come from data/temps.csv.gz (past METARs from the
Iowa Environmental Mesonet, downloaded on the user's PC because GitHub's servers are blocked there).

Polymarket.com: day = local calendar day, settles on routine METAR readings; prices from Polymarket's
price history (30-minute / 3-hour buckets, used only after each bucket ends); cost = price + 4c.
Kalshi: day = local standard-time day, settles on the NWS climate report (so 6-hour max groups are
counted too); prices = real hourly yes-ask from Kalshi's candlesticks; cost = ask + Kalshi's fee.
Writes data/bt3_results.json.
"""
import csv
import datetime as dt
import gzip
import io
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tracker as T
import paper as P
import us_paper as U
import bt_l1 as B
import bt2

START, END, SPLIT = B.START, B.END, B.SPLIT
OUT = Path("data/bt3_results.json")
HOURS = [12, 13, 14, 15, 16, 17, 18]
DROPS = {"C": [1, 2, 3], "F": [2, 3, 4, 5]}
PM_BANDS = [(0.30, 0.90), (0.50, 0.90), (0.50, 0.95), (0.70, 0.97)]
K_BANDS = [(0.50, 0.90), (0.50, 0.95), (0.70, 0.97), (0.80, 0.97)]
PM_COST = 0.04


STATIONS = sorted(set(json.loads(P.TZ_JSON.read_text(encoding="utf-8")) if P.TZ_JSON.exists() else []) | set(U.KALSHI_SERIES))
ISD = "https://www.ncei.noaa.gov/data/global-hourly/access/2026/"
ISD_HISTORY = "https://www.ncei.noaa.gov/pub/data/noaa/isd-history.csv"


def _download(url, timeout=300):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "weather-paper-research"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as ex:  # noqa: BLE001
            print(f"  {url.rsplit('/', 1)[-1]}: {ex}", flush=True)
            time.sleep(5 * (attempt + 1))
    return None


def build_isd():
    """Write data/temps.csv.gz from NOAA's Integrated Surface Database (global hourly METAR/SYNOP)."""
    hist = _download(ISD_HISTORY)
    if not hist:
        return False
    ids = {}
    for r in csv.DictReader(io.StringIO(hist.decode("utf-8", "replace"))):
        icao = (r.get("ICAO") or "").strip().upper()
        if icao in STATIONS and r.get("USAF") and r.get("WBAN"):
            ids.setdefault(icao, []).append((r.get("END") or "", r["USAF"] + r["WBAN"]))
    ids = {k: [sid for _, sid in sorted(v, reverse=True)][:4] for k, v in ids.items()}
    print(f"ISD ids for {len(ids)}/{len(STATIONS)} stations; e.g. {list(ids.items())[:3]}", flush=True)
    lo, hi = (START - dt.timedelta(days=3)).isoformat(), (END + dt.timedelta(days=3)).isoformat()
    rows = []
    for st in STATIONS:
        n = 0
        for sid in ids.get(st, []):
            data = _download(ISD + sid + ".csv")
            if not data:
                continue
            for r in csv.DictReader(io.StringIO(data.decode("utf-8", "replace"))):
                d = r.get("DATE") or ""
                if not (lo <= d[:10] <= hi):
                    continue
                if (r.get("REPORT_TYPE") or "").strip() not in ("FM-15", "FM-16", "FM-12", "SY-MT", "SAO"):
                    continue
                tmp = (r.get("TMP") or "").split(",")
                if not tmp or tmp[0] in ("", "+9999"):
                    continue
                mx = ""
                for k in ("KA1", "KA2"):
                    v = (r.get(k) or "").split(",")
                    if len(v) >= 3 and v[0] == "006" and v[1] == "M" and v[2] not in ("+9999", ""):
                        mx = int(v[2])
                rows.append((st, d[:16].replace("T", " "), int(tmp[0]), mx))
                n += 1
            if n > 100:
                break
        print(f"  ISD {st}: {n} reports", flush=True)
    with gzip.open("data/temps.csv.gz", "wt", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["station", "utc", "t10", "max6", "min6"])
        for r in rows:
            w.writerow(list(r) + [""])
    return True


def load_temps():
    """{station: [(utc datetime, temp C, max6 C or None)]}"""
    out = {}
    if not Path("data/temps.csv.gz").exists():
        build_isd()
    with gzip.open("data/temps.csv.gz", "rt", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                t = dt.datetime.strptime(r["utc"], "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            mx = int(r["max6"]) / 10 if r.get("max6") else None
            out.setdefault(r["station"], []).append((t, int(r["t10"]) / 10, mx))
    for v in out.values():
        v.sort()
    return out


def to_unit(c, unit):
    v = c * 9 / 5 + 32 if unit == "F" else c
    return math.floor(v + 0.5 + 1e-9)


# ------------------------------------------------------------------------------- Polymarket.com
def pm_event(e, tz, obs):
    g = bt2.grid(e, tz)
    if not g:
        return None
    won = [1.0 if (b["yes_price"] or 0) > 0.5 else 0.0 for b in e["buckets"]]
    if sum(won) != 1:
        return None
    ts, hrs, rows = g
    n = len(rows[0])
    t0 = dt.datetime.utcfromtimestamp(ts[0])
    day = [(t, to_unit(c, e["unit"])) for t, c, _ in obs if t0 <= t < t0 + dt.timedelta(days=1)]
    if len(day) < 8:
        return None
    out, done, j, hi, latest = {}, set(), 0, None, None
    for k, t in enumerate(ts):
        tt = dt.datetime.utcfromtimestamp(t) - dt.timedelta(minutes=10)   # a report is out ~10 min later
        while j < len(day) and day[j][0] <= tt:
            v = day[j][1]
            hi = v if hi is None else max(hi, v)
            latest = v
            j += 1
        if hi is None or not bt2.clean(rows[k], n):
            continue
        for i, b in enumerate(e["buckets"]):
            p = rows[k][i]
            if p is None or not (b["lo"] <= hi <= b["hi"]):
                continue
            for h0 in HOURS:
                if hrs[k] < h0:
                    continue
                for d in DROPS[e["unit"]]:
                    if latest > hi - d:
                        continue
                    for band in PM_BANDS:
                        key = f"PM|{band[0]:.2f}-{band[1]:.2f}|{h0}|{d}{e['unit']}"
                        if band[0] <= p < band[1] and (key, i) not in done:
                            done.add((key, i))
                            out.setdefault(key, []).append(round(won[i] / (p + PM_COST) - 1, 4))
    return out


# ------------------------------------------------------------------------------------- Kalshi
def k_get(path, params):
    for base in (U.KALSHI, U.KALSHI + "/historical"):
        try:
            j = T.get_json(base + path, params, retries=3, timeout=30)
        except Exception:  # noqa: BLE001
            continue
        if j and (j.get("markets") or j.get("candlesticks")):
            return j
    return {}


def k_markets(series, day):
    ev = f"{series}-{day:%y}{U.MON[day.month - 1]}{day:%d}"
    out = []
    for m in k_get("/markets", {"event_ticker": ev, "limit": 100}).get("markets") or []:
        st, f, c = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
        if st == "between":
            lo, hi = f, c
        elif st == "greater":
            lo, hi = int(f) + 1, 999
        elif st == "less":
            lo, hi = -999, int(c) - 1
        else:
            continue
        res = (m.get("result") or "").lower()
        if res not in ("yes", "no"):
            continue
        out.append({"ticker": m["ticker"], "lo": lo, "hi": hi, "won": 1.0 if res == "yes" else 0.0})
    return out


def k_asks(series, ticker, t0, t1):
    """{hour-end unix ts: yes ask in dollars}"""
    j = k_get(f"/series/{series}/markets/{ticker}/candlesticks", {"start_ts": t0, "end_ts": t1, "period_interval": 60})
    if not j.get("candlesticks"):
        j = k_get(f"/markets/{ticker}/candlesticks", {"start_ts": t0, "end_ts": t1, "period_interval": 60})
    out = {}
    for c in j.get("candlesticks") or []:
        ya = c.get("yes_ask") or {}
        v = T.fnum(ya.get("close_dollars"))
        if v is None and ya.get("close") is not None:
            v = T.fnum(ya.get("close")) / 100
        if v is not None and 0 < v < 1:
            out[int(c["end_period_ts"])] = v
    return out


def k_day(job):
    st, day, obs = job
    series = U.KALSHI_SERIES[st]["H"]
    mk = k_markets(series, day)
    if not mk or sum(m["won"] for m in mk) != 1:
        return None
    off = U.STD_OFFSET[st]
    t0 = dt.datetime.combine(day, dt.time()) - dt.timedelta(hours=off)       # local standard midnight, UTC
    t1 = t0 + dt.timedelta(days=1)
    u0, u1 = int(t0.replace(tzinfo=dt.timezone.utc).timestamp()), int(t1.replace(tzinfo=dt.timezone.utc).timestamp())
    asks = {m["ticker"]: k_asks(series, m["ticker"], u0, u1) for m in mk}
    if sum(1 for a in asks.values() if a) < len(mk) * 0.5:
        return None
    day_obs = [(t, c, mx) for t, c, mx in obs if t0 <= t < t1]
    if len(day_obs) < 8:
        return None
    out, done, j, hi, latest = {}, set(), 0, None, None
    for h in range(1, 24):
        t = t0 + dt.timedelta(hours=h)
        tt = t - dt.timedelta(minutes=10)
        while j < len(day_obs) and day_obs[j][0] <= tt:
            _, c, mx = day_obs[j]
            v = to_unit(c, "F")
            cand = [v] + ([to_unit(mx, "F")] if mx is not None else [])
            hi = max([hi] + cand) if hi is not None else max(cand)
            latest = v
            j += 1
        if hi is None:
            continue
        ut = int(t.replace(tzinfo=dt.timezone.utc).timestamp())
        for m in mk:
            if not (m["lo"] <= hi <= m["hi"]):
                continue
            p = asks[m["ticker"]].get(ut)
            if p is None:
                continue
            fee = math.ceil(0.07 * p * (1 - p) * 100) / 100
            for h0 in HOURS:
                if h < h0:
                    continue
                for d in DROPS["F"]:
                    if latest > hi - d:
                        continue
                    for band in K_BANDS:
                        key = f"K|{band[0]:.2f}-{band[1]:.2f}|{h0}|{d}F"
                        if band[0] <= p < band[1] and (key, m["ticker"]) not in done:
                            done.add((key, m["ticker"]))
                            out.setdefault(key, []).append(round(m["won"] / (p + fee) - 1, 4))
    return out


def safe_k(job):
    try:
        return k_day(job)
    except Exception as ex:  # noqa: BLE001
        print(f"  Kalshi {job[0]} {job[1]}: {ex}", flush=True)
        return None


def summarize(res):
    agg = {}
    for date, r in res:
        m = "m1" if date < SPLIT else "m2"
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
        n, p = a["m1"][0] + a["m2"][0], a["m1"][2] + a["m2"][2]
        row["all"] = {"trades": n, "win": round((a["m1"][1] + a["m2"][1]) / n, 3) if n else None,
                      "pnl": round(p, 2), "roi": round(p / n, 4) if n else None}
        out[key] = row
    return out


def main():
    temps = load_temps()
    print(f"temperatures for {len(temps)} stations, {sum(len(v) for v in temps.values())} reports", flush=True)
    out = {"generated": T.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "pm_cost": PM_COST}
    # Kalshi first (fewer requests)
    jobs = [(st, START + dt.timedelta(days=i), temps.get(st) or [])
            for st in U.KALSHI_SERIES for i in range((END - START).days + 1)]
    jobs = [j for j in jobs if j[2]]
    print(f"Kalshi: {len(jobs)} station-days", flush=True)
    kres, done, t_s = [], 0, time.time()
    with ThreadPoolExecutor(4) as ex:
        for jb, r in zip(jobs, ex.map(safe_k, jobs)):
            done += 1
            if r is not None:
                kres.append((jb[1], r))
            if done % 100 == 0:
                print(f"  Kalshi {done}/{len(jobs)}, {time.time() - t_s:.0f}s, {len(kres)} usable", flush=True)
    out["kalshi_days"] = len(kres)
    out["kalshi"] = summarize(kres)
    # Polymarket.com highs
    evs = [x for x in (P.parse_market_event(e) for e in B.closed_events()) if x]
    evs = [x for x in evs if x["kind"] == "high" and x["station"] and START <= x["date"] <= END
           and all(b["token"] for b in x["buckets"]) and temps.get(x["station"])]
    try:
        B.TZC.update(json.loads(P.TZ_JSON.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        pass
    evs = [x for x in evs if B.TZC.get(x["station"])]
    print(f"Polymarket.com: {len(evs)} high-temperature events", flush=True)

    def run(e):
        try:
            return pm_event(e, B.TZC[e["station"]], temps[e["station"]])
        except Exception as ex:  # noqa: BLE001
            print(f"  {e['slug']}: {ex}", flush=True)
            return None
    pres, done, t_s = [], 0, time.time()
    with ThreadPoolExecutor(8) as ex:
        for e, r in zip(evs, ex.map(run, evs)):
            done += 1
            if r is not None:
                pres.append((e["date"], r))
            if done % 200 == 0:
                print(f"  PM {done}/{len(evs)}, {time.time() - t_s:.0f}s, {len(pres)} usable", flush=True)
    out["pm_events"] = len(pres)
    out["pm"] = summarize(pres)
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    for name in ("kalshi", "pm"):
        R = out[name]
        for k in sorted(R, key=lambda k: -R[k]["all"]["pnl"])[:8]:
            print(name, k, R[k]["all"], "m1", R[k]["m1"]["roi"], "m2", R[k]["m2"]["roi"])


if __name__ == "__main__":
    sys.exit(main())
