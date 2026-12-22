"""One-off research replay (never trades): four price-only ideas on Polymarket.com, Oct 23 - Dec 19.

1. LATE   late favourite: from a late local hour, buy any range priced in a high band (once per range).
2. MOM    momentum: a range's price rose by X or more within the last hour; buy it (once per range).
3. SET    mispriced set: all ranges' prices add up to under a threshold; buy one of every range.
4. RUN    cheap runner-up: the second-highest-priced range, priced 20-45c, inside an hour window.

Prices: Polymarket's recorded history (30-minute / 3-hour buckets, each used only after it ended).
Cost per buy: price + 2c on highs, + 6c on lows (same allowances as the original backtests;
lows have much wider spreads). Writes data/bt4_results.json.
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

START, END = B.START, B.END
OUT = Path("data/bt4_results.json")
COST = {"high": 0.02, "low": 0.06}
LATE_HOURS = [16, 18, 20, 21, 22]
LATE_BANDS = [(0.85, 0.97), (0.90, 0.97), (0.93, 0.98)]
MOM_JUMPS = [0.10, 0.15, 0.20]
MOM_BANDS = [(0.30, 0.85), (0.50, 0.90)]
SET_LIMITS = [0.90, 0.93, 0.95]
RUN_WINDOWS = [(0, 5), (6, 8), (9, 11), (12, 14), (15, 17), (18, 23)]


def run_event(e, tz):
    g = bt2.grid(e, tz)
    if not g:
        return None
    won = [1.0 if (b["yes_price"] or 0) > 0.5 else 0.0 for b in e["buckets"]]
    if sum(won) != 1:
        return None
    ts, hrs, rows = g
    n, c, kind = len(rows[0]), COST[e["kind"]], e["kind"]
    out, done = {}, set()

    def buy(key, i, p):
        if (key, i) in done:
            return
        done.add((key, i))
        out.setdefault(key, []).append(round(won[i] / (p + c) - 1, 4))

    for k, h in enumerate(hrs):
        row = rows[k]
        known = [p for p in row if p is not None]
        clean = len(known) >= n * 0.6 and 0.90 <= sum(known) <= 1.15
        # 1. late favourite
        if clean:
            for i, p in enumerate(row):
                if p is None:
                    continue
                for h0 in LATE_HOURS:
                    if h >= h0:
                        for lo, hi in LATE_BANDS:
                            if lo <= p < hi:
                                buy(f"LATE|{kind}|{lo:.2f}-{hi:.2f}|{h0}", i, p)
        # 2. momentum (vs. one hour earlier)
        if k >= 6:
            prev = rows[k - 6]
            for i, p in enumerate(row):
                if p is None or prev[i] is None:
                    continue
                for jump in MOM_JUMPS:
                    if p - prev[i] >= jump:
                        for lo, hi in MOM_BANDS:
                            if lo <= p < hi:
                                buy(f"MOM|{kind}|+{jump:.2f}|{lo:.2f}-{hi:.2f}", i, p)
        # 3. mispriced set: every range priced, total under the limit -> buy one of each
        if all(p is not None for p in row):
            s = sum(row)
            for lim in SET_LIMITS:
                key = f"SET|{kind}|<{lim:.2f}"
                if s < lim and (key, -1) not in done:
                    done.add((key, -1))
                    out.setdefault(key, []).append(round(1.0 / (s + 0.01 * n) - 1, 4))  # ~1c fee/spread per range
        # 4. cheap runner-up
        if clean:
            order = sorted((p, i) for i, p in enumerate(row) if p is not None)
            if len(order) >= 2:
                p2, i2 = order[-2]
                if 0.20 <= p2 < 0.45:
                    for a, b in RUN_WINDOWS:
                        if a <= h <= b:
                            buy(f"RUN|{kind}|{a}-{b}", i2, p2)
    return out


def safe_run(e):
    try:
        return run_event(e, B.TZC[e["station"]])
    except Exception as ex:  # noqa: BLE001
        print(f"  {e['slug']}: {ex}", flush=True)
        return None


def main():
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
    out = {"generated": T.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "events": len(res), "costs": COST,
           "results": bt2.summarize(res)}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    R = out["results"]
    for k in sorted(R, key=lambda k: -R[k]["all"]["pnl"])[:25]:
        print(k, R[k]["all"], "m1", R[k]["m1"]["roi"], "m2", R[k]["m2"]["roi"])


if __name__ == "__main__":
    sys.exit(main())
