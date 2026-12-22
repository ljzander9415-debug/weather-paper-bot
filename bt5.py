"""One-off research replay (never trades): low-risk "bet against" ideas on Polymarket.com, Oct 23 - Dec 19.

1. FARNO  buy NO on ranges at least D steps away from the current favourite, YES priced in a cheap band.
2. H2NO   (8 US cities with temperatures) once the high looks set (after an hour, reading X below the high
          so far), buy NO on the range just ABOVE the high-so-far range.
3. L2NO   once the low looks set (9 AM+, reading 3F above the low so far), buy NO on the range just BELOW.

NO price = 1 - recorded YES price (30-minute / 3-hour buckets, used only after each bucket ended), plus
the same cost allowance as before (2c highs, 6c lows). Writes data/bt5_results.json.
"""
import datetime as dt
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tracker as T
import paper as P
import bt_l1 as B
import bt2
import bt3

START, END, SPLIT = B.START, B.END, B.SPLIT
OUT = Path("data/bt5_results.json")
COST = {"high": 0.02, "low": 0.06}
FAR_D = [2, 3]
FAR_BANDS = [(0.03, 0.10), (0.05, 0.15), (0.10, 0.25)]
FAR_FROM = [0, 9, 12, 15]          # earliest local hour
H2_HOURS = [13, 15, 17]
H2_DROPS = [2, 3]
NO_BANDS = [(0.03, 0.15), (0.05, 0.30), (0.10, 0.40)]   # YES price band of the neighbour range
TEMPS = {}


def run_event(e, tz):
    g = bt2.grid(e, tz)
    if not g:
        return None
    won = [1.0 if (b["yes_price"] or 0) > 0.5 else 0.0 for b in e["buckets"]]
    if sum(won) != 1:
        return None
    ts, hrs, rows = g
    n, c, kind = len(rows[0]), COST[e["kind"]], e["kind"]
    order = sorted(range(n), key=lambda i: e["buckets"][i]["lo"])
    pos = {i: k for k, i in enumerate(order)}
    out, done = {}, set()

    def buy_no(key, i, p):
        if (key, i) in done:
            return
        done.add((key, i))
        no = 1 - p
        out.setdefault(key, []).append(round((1 - won[i]) / (no + c) - 1, 4))

    # weather (US cities with temperatures only)
    obs = TEMPS.get(e["station"])
    day = []
    if obs:
        t0 = dt.datetime.utcfromtimestamp(ts[0])
        day = [(t, bt3.to_unit(cc, e["unit"])) for t, cc, _ in obs if t0 <= t < t0 + dt.timedelta(days=1)]
        if len(day) < 8:
            day = []
    j, ext_hi, ext_lo, latest = 0, None, None, None
    for k, h in enumerate(hrs):
        row = rows[k]
        known = [p for p in row if p is not None]
        clean = len(known) >= n * 0.6 and 0.90 <= sum(known) <= 1.15
        if not clean:
            continue
        fav = max((p, i) for i, p in enumerate(row) if p is not None)[1]
        # 1. far longshots
        for i, p in enumerate(row):
            if p is None:
                continue
            dist = abs(pos[i] - pos[fav])
            for d in FAR_D:
                if dist < d:
                    continue
                for lo, hi in FAR_BANDS:
                    if lo <= p < hi:
                        for h0 in FAR_FROM:
                            if h >= h0:
                                buy_no(f"FARNO|{kind}|d{d}|{lo:.2f}-{hi:.2f}|{h0}", i, p)
        # 2/3. weather-based neighbours
        if day:
            tt = dt.datetime.utcfromtimestamp(ts[k]) - dt.timedelta(minutes=10)
            while j < len(day) and day[j][0] <= tt:
                v = day[j][1]
                ext_hi = v if ext_hi is None else max(ext_hi, v)
                ext_lo = v if ext_lo is None else min(ext_lo, v)
                latest = v
                j += 1
            if latest is None:
                continue
            cur = next((i for i, b in enumerate(e["buckets"]) if b["lo"] <= (ext_hi if kind == "high" else ext_lo) <= b["hi"]), None)
            if cur is None:
                continue
            step = 1 if kind == "high" else -1
            nk = pos[cur] + step
            if not (0 <= nk < n):
                continue
            nb = order[nk]
            p = row[nb]
            if p is None:
                continue
            if kind == "high":
                for h0 in H2_HOURS:
                    if h < h0:
                        continue
                    for dd in H2_DROPS:
                        if latest <= ext_hi - dd:
                            for lo, hi in NO_BANDS:
                                if lo <= p < hi:
                                    buy_no(f"H2NO|{h0}|{dd}F|{lo:.2f}-{hi:.2f}", nb, p)
            else:
                if h >= 9 and latest >= ext_lo + 3:
                    for lo, hi in NO_BANDS:
                        if lo <= p < hi:
                            buy_no(f"L2NO|9|3F|{lo:.2f}-{hi:.2f}", nb, p)
    return out


def safe_run(e):
    try:
        return run_event(e, B.TZC[e["station"]])
    except Exception as ex:  # noqa: BLE001
        print(f"  {e['slug']}: {ex}", flush=True)
        return None


def summarize(res):
    agg = {}
    for e, r in res:
        m = "m1" if e["date"] < SPLIT else "m2"
        for key, trades in r.items():
            a = agg.setdefault(key, {"m1": [], "m2": []})
            a[m].extend(trades)
    out = {}
    for key, a in agg.items():
        row = {}
        for m in ("m1", "m2", "all"):
            xs = a["m1"] + a["m2"] if m == "all" else a[m]
            n = len(xs)
            losses = [x for x in xs if x < -0.5]
            row[m] = {"trades": n, "win": round(sum(1 for x in xs if x > 0) / n, 4) if n else None,
                      "pnl": round(sum(xs), 2), "roi": round(sum(xs) / n, 4) if n else None,
                      "full_losses": len(losses)}
        out[key] = row
    return out


def main():
    try:
        TEMPS.update(bt3.load_temps())
    except Exception as ex:  # noqa: BLE001
        print(f"no temperatures: {ex}", flush=True)
    print(f"temperatures for {len(TEMPS)} stations", flush=True)
    evs = [x for x in (P.parse_market_event(e) for e in B.closed_events()) if x]
    evs = [x for x in evs if x["station"] and START <= x["date"] <= END and all(b["token"] for b in x["buckets"])]
    try:
        B.TZC.update(json.loads(P.TZ_JSON.read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        pass
    for e in evs:
        P.station_tz(e["station"], B.TZC)
    jobs = [e for e in evs if B.TZC.get(e["station"])]
    print(f"{len(jobs)} events", flush=True)
    res, done, t0 = [], 0, time.time()
    with ThreadPoolExecutor(10) as ex:
        for e, r in zip(jobs, ex.map(safe_run, jobs)):
            done += 1
            if r is not None:
                res.append((e, r))
            if done % 200 == 0:
                print(f"  {done}/{len(jobs)} events, {time.time() - t0:.0f}s, {len(res)} usable", flush=True)
    out = {"generated": T.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "events": len(res), "results": summarize(res)}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    R = out["results"]
    for k in sorted(R, key=lambda k: -R[k]["all"]["pnl"])[:25]:
        print(k, R[k]["all"], "m1", R[k]["m1"]["roi"], "m2", R[k]["m2"]["roi"])


if __name__ == "__main__":
    sys.exit(main())
