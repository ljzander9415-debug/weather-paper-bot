"""One-off backtest: does L1 do better if it waits until a later local hour before buying?

Replays Polymarket.com "lowest temperature" markets for Oct 23 - Dec 19 from Polymarket's
recorded price history (10-minute points) and runs L1 with different earliest-entry hours.
Same rule as live L1: range priced 50-80c, all ranges adding up to 90-115c, first time per range,
skips London / Paris / New York, cost = price + 6c (the backtest's spread + fee allowance).
Writes data/l1_hour_backtest.json. Research only: never trades.
"""
import datetime as dt
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tracker as T
import paper as P

START, END = dt.date(2026, 10, 23), dt.date(2026, 12, 19)
SPLIT = dt.date(2026, 11, 20)       # month 1 = Oct 23 - Nov 19, month 2 = Nov 20 - Dec 19
HOURS = list(range(0, 13))          # earliest local entry hour to test
COST = 0.06
OUT = Path("data/l1_hour_backtest.json")
STATS = {"ok": 0, "fail": 0}


def closed_events():
    """Closed temperature events, fetched one end-date day at a time (Gamma rejects deep offsets)."""
    out, seen = [], set()
    day = START - dt.timedelta(days=1)
    while day <= END + dt.timedelta(days=2):
        lo, hi = day.isoformat() + "T00:00:00Z", (day + dt.timedelta(days=1)).isoformat() + "T00:00:00Z"
        offset = 0
        while offset <= 500:
            try:
                batch = T.get_json(f"{T.GAMMA}/events", {
                    "tag_slug": "daily-temperature", "closed": "true", "limit": 100, "offset": offset,
                    "end_date_min": lo, "end_date_max": hi})
            except Exception as ex:  # noqa: BLE001
                print(f"  events {day}: {ex}", flush=True)
                break
            for e in batch or []:
                if e.get("id") not in seen:
                    seen.add(e.get("id"))
                    out.append(e)
            if not batch or len(batch) < 100:
                break
            offset += len(batch)
        day += dt.timedelta(days=1)
    print(f"{len(out)} closed temperature events", flush=True)
    return out


def history(token, t0, t1):
    """[(unix t, price)] from Polymarket's price history (Data API v2), 30-minute buckets
    (5-minute data only goes back about 60 days; 30-minute about 90)."""
    for bucket in (1800, 10800):
        t_req = time.time()
        try:
            j = T.get_json(f"{T.DATA_API}/v2/prices-history",
                           {"token_id": token, "interval": "max", "bucket_seconds": bucket}, retries=3, timeout=30)
        except Exception as ex:  # noqa: BLE001
            STATS["fail"] += 1
            if STATS["fail"] <= 10:
                print(f"  history failed ({time.time() - t_req:.1f}s) {bucket}s: {ex}", flush=True)
            continue
        # a bucket's price is only known once the bucket has ended: use it from then on (no look-ahead)
        pts = [(int(h["timestamp"]) + int(h.get("resolution_seconds") or 0), float(h["price"]))
               for h in j.get("data") or []]
        STATS["ok"] += 1
        if STATS["ok"] <= 5:
            print(f"  history ok ({time.time() - t_req:.1f}s) {bucket}s: {len(pts)} points", flush=True)
        pts = sorted(x for x in pts if x[0] < t1)
        if any(x[0] >= t0 - 6 * 3600 for x in pts):
            return pts
    return []


def run_event(e, tz):
    t0 = int(P.local_midnight_utc(tz, e["date"]).replace(tzinfo=dt.timezone.utc).timestamp())
    t1 = t0 + 24 * 3600
    series = [history(b["token"], t0, t1) for b in e["buckets"]]
    if sum(1 for s in series if s) < len(series) * 0.6:
        return None
    won = [1.0 if (b["yes_price"] or 0) > 0.5 else 0.0 for b in e["buckets"]]
    if sum(won) != 1:
        return None
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tz)
    # first qualifying moment per range, for each earliest-hour setting
    first = {h: {} for h in HOURS}
    idx = [0] * len(series)
    last = [None] * len(series)
    for t in range(t0, t1, 600):
        for i, s in enumerate(series):
            while idx[i] < len(s) and s[idx[i]][0] <= t:
                last[i] = s[idx[i]][1]
                idx[i] += 1
        known = [p for p in last if p is not None]
        if len(known) < len(series) * 0.6:
            continue
        total = sum(known)
        if not (0.90 <= total <= 1.15):
            continue
        hr = dt.datetime.fromtimestamp(t, z).hour
        for i, p in enumerate(last):
            if p is None or not (0.50 <= p < 0.80):
                continue
            for h in HOURS:
                if hr >= h and i not in first[h]:
                    first[h][i] = (hr, p)
    trades = {}
    for h in HOURS:
        trades[h] = [{"hour": hr, "price": round(p, 3), "won": won[i],
                      "pnl": round(won[i] / (p + COST) - 1, 4)} for i, (hr, p) in first[h].items()]
    return trades


def safe_run(e):
    try:
        return run_event(e, TZC[e["station"]])
    except Exception as ex:  # noqa: BLE001
        print(f"  {e['slug']}: {ex}", flush=True)
        return None


TZC = {}


def main():
    evs = [x for x in (P.parse_market_event(e) for e in closed_events()) if x]
    evs = [x for x in evs if x["kind"] == "low" and x["station"] and START <= x["date"] <= END
           and x["station"] not in P.L1_SKIP_STATIONS and all(b["token"] for b in x["buckets"])]
    print(f"{len(evs)} low-temperature events to replay", flush=True)
    tzc = TZC
    try:
        tzc.update(json.loads(P.TZ_JSON.read_text(encoding="utf-8")))  # the live bot's saved time zones
    except Exception as ex:  # noqa: BLE001
        print(f"  no saved time zones: {ex}", flush=True)
    t_tz = time.time()
    for e in evs:
        P.station_tz(e["station"], tzc)
    print(f"time zones for {len(tzc)} stations ({sum(1 for v in tzc.values() if v)} found) in {time.time() - t_tz:.0f}s", flush=True)
    jobs = [e for e in evs if tzc.get(e["station"])]
    res, done = [], 0
    t_start = time.time()
    with ThreadPoolExecutor(6) as ex:
        for e, r in zip(jobs, ex.map(safe_run, jobs)):
            done += 1
            if r:
                res.append((e, r))
            if done % 25 == 0:
                print(f"  {done}/{len(jobs)} events, {time.time() - t_start:.0f}s, {len(res)} usable, requests ok {STATS['ok']} failed {STATS['fail']}", flush=True)
    out = {"events": len(res), "cost": COST, "by_start_hour": {}, "by_entry_hour_L1": {}}
    for h in HOURS:
        row = {}
        for name, lo, hi in (("m1", START, SPLIT - dt.timedelta(days=1)), ("m2", SPLIT, END), ("all", START, END)):
            ts = [t for e, r in res if lo <= e["date"] <= hi for t in r[h]]
            n, pnl = len(ts), sum(t["pnl"] for t in ts)
            row[name] = {"trades": n, "won": sum(t["won"] for t in ts), "pnl": round(pnl, 2),
                         "roi": round(pnl / n, 4) if n else None}
        out["by_start_hour"][h] = row
    for t in (t for e, r in res for t in r[0]):
        b = out["by_entry_hour_L1"].setdefault(t["hour"], {"trades": 0, "won": 0, "pnl": 0.0})
        b["trades"] += 1
        b["won"] += t["won"]
        b["pnl"] = round(b["pnl"] + t["pnl"], 4)
    out["generated"] = T.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(out, indent=1), encoding="utf-8")
    print("start hour | trades | win% | profit per $1 | return  (all, m1, m2)")
    for h, r in out["by_start_hour"].items():
        a = r["all"]
        print(h, a["trades"], round(100 * a["won"] / max(a["trades"], 1), 1), a["pnl"], a["roi"],
              r["m1"]["roi"], r["m2"]["roi"])
    print("L1 by entry hour:", json.dumps(out["by_entry_hour_L1"]))


if __name__ == "__main__":
    sys.exit(main())
