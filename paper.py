#!/usr/bin/env python3
"""
Live paper trading of the three backtested rules. Never places a trade.

Run every 5 minutes:   python paper.py          (records entries + settles finished markets)

Rules (tuned on Nov 20 - Dec 19, 2026 backtests, checked on Oct 23 - Nov 19):
  H1  Highest temperature: buy YES on any range whose price is 65-80c, every hour
      from 12:00 to 16:59 local (one entry per range per hour). Narrowed from 65-97c
      on Dec 20; at exact prices it was -1.1% (untouched month) / +3.2% (tuning month).
  L1  Lowest temperature: buy YES on any range whose price is 50-80c,
      first time it qualifies on the market day (one entry per range per day).
      Only when the market's prices look real (all ranges sum to 90-115c).
      Skips London, Paris and New York (they lost money in both backtest months).
  L2  Lowest temperature, "low looks set": the range holding the day's low so far,
      after 09:00 local, with the latest reading 2C/3F or more above that low,
      priced 50-90c. First entry per range per day. Double stake below 70c.

Updated Dec 20, 2026 after testing improvements: run every 5 minutes so L2 buys
within minutes of a new weather report (prices rise about 4c in the next 10 min).

Every entry records the real best ask, best bid and ask size at that moment.
Results are scored at the real ask (what you would actually pay), and also the
way the backtest scored them (middle price + 2c for highs, + 6c for lows).
"""
import csv
import datetime as dt
import json
import math
import re
import sys
import time
from pathlib import Path

import tracker as T  # shared helpers: get_json, parse_bucket, fnum, read_csv, append_csv, log

DATA = T.DATA
ENTRIES_CSV = DATA / "paper_entries.csv"
RESULTS_CSV = DATA / "paper_results.csv"
TZ_JSON = DATA / "station_tz.json"
CLOB = "https://clob.polymarket.com"
AWC_METAR = "https://aviationweather.gov/api/data/metar"

ENTRY_FIELDS = ["logged_utc", "rule", "kind", "event_slug", "city", "station", "date", "unit",
                "local_time", "bucket", "mid", "bid", "ask", "ask_size", "last", "sum_mid",
                "extreme_so_far", "latest_reading", "taker_fee_bps"]
RESULT_FIELDS = ["event_slug", "bucket", "won", "settled_utc"]

RULES = {
    # Dec 22: 3-5 PM at 60-80c (was noon-4 PM, 65-80c). 48-city replay Nov 22-Dec 19: +14% on 449
    # positions vs +6% on 800, more profit from half the positions, better in both halves.
    "H1": {"kind": "high", "desc": "Highs: any range 60-80c, hourly 15:00-17:59 local",
           "bt_cost": 0.02, "max_ask": 0.82, "mid": (0.60, 0.80)},
    # Dec 21: L1 now waits until 8 AM local. Replaying Oct 23-Dec 19, buys from midnight-5 AM won 64%
    # and lost money; starting at 8 AM raised the return from +23% to +33% with the most total profit.
    "L1": {"kind": "low", "desc": "Lows: any range 50-80c, 8 AM-6:59 PM local, one per market (not London/Paris/NYC)",
           "bt_cost": 0.06, "max_ask": 0.85, "mid": (0.50, 0.80)},
    # Dec 22: top price 80c (was 90c): buys at 80-90c made about +2% in the 48-city replay.
    "L2": {"kind": "low", "desc": "Lows: low looks set (low-so-far range, 9 AM+, reading 2C/3F above), 50-80c",
           "bt_cost": 0.06, "max_ask": 0.86, "mid": (0.50, 0.80)},
    # Dec 22: retuned on the 48-city replay, Nov 22-Dec 19, 30-minute prices only: 1C/2F below at
    # 30-90c returned +18% on 198 trades (the old 2C/3F at 30-95c returned +5% on 96).
    "H2": {"kind": "high", "desc": "Highs: high looks set (high-so-far range, 3 PM+, reading 1C/2F below), 30-90c",
           "bt_cost": 0.04, "max_ask": 0.92, "mid": (0.30, 0.90)},
    # Added Dec 21, counted in the totals at the user's request. Bet-against (NO) rules: each buys the NO
    # side (pays $1 if that range does NOT win); "mid" is the NO price. Replay Oct 23-Dec 19 (Polymarket.com):
    # HN 142 trades 98% won +22%/+21% by month (8 US cities); LN 72 trades 97% +21%/+10%; FN 118 trades 100% +11%/+9%.
    # Dec 22: from 3 PM instead of 1 PM: +13% on 159 trades, 13 full losses (1 PM: +10%, 38 losses).
    "HN": {"kind": "high", "desc": "Highs NO: high looks set (3 PM+, reading 1C/2F below) - NO on the range above, 60-90c",
           "bt_cost": 0.02, "max_ask": 0.92, "mid": (0.60, 0.90)},
    "LN": {"kind": "low", "desc": "Lows NO: low looks set (9 AM+, reading 2C/3F above) - NO on the range below, 60-90c",
           "bt_cost": 0.06, "max_ask": 0.92, "mid": (0.60, 0.90)},
    "FN": {"kind": "low", "desc": "Lows NO: from 9 AM, NO on ranges 3+ steps from the favourite (YES 10-25c), 75-90c",
           "bt_cost": 0.06, "max_ask": 0.92, "mid": (0.75, 0.90)},
    # Paper test, added Dec 21 (not in the totals): a low range whose price jumped 10c+ within the
    # last hour, bought at 50-90c. Replay Oct 23-Dec 19: 1,777 trades, +8.6% / +6.6% by month.
    "LM": {"kind": "low", "desc": "Test: lows momentum (range up 10c+ in the last hour), 50-90c, one per market",
           "bt_cost": 0.06, "max_ask": 0.93, "mid": (0.50, 0.90), "test": True},
}
# Dec 29: switched off after a week of live paper since the Dec 23 fixes (H2 -$140, LN -$104, HN -$69,
# LM -$35). Their signals are still logged, but they take no paper positions and don't count.
OFF_RULES = {"H2", "HN", "LN", "LM", "FN"}  # FN off Dec 29: ~+1% at real prices
for _r in OFF_RULES:
    RULES[_r]["test"] = True
PORTFOLIO = [r for r, m in RULES.items() if not m.get("test")]   # the rules that count toward totals
L1_SKIP_STATIONS = {"EGLC", "LFPB", "KLGA"}
L1_FROM_HOUR = 8   # local hour L1 starts buying
L1_TO_HOUR = 18    # last local hour L1 buys (Dec 22: buys after 7 PM held half its losses)
H1_FROM_HOUR, H1_TO_HOUR = 15, 17  # H1 buys 3:00-5:59 PM local (Dec 22)
H2_FROM_HOUR = 15  # local hour H2 starts looking
HN_FROM_HOUR = 15  # local hour HN starts looking
MAX_OVER_SIGNAL = 0.06  # add to a position only up to 6c above the signal price
FEE_RATE = 0.01  # Polymarket weather taker fee: 0.01 x price x (1 - price) per share

# Scaling in: aim for this many dollars per trade ($2x for L2 under 70c). Each 5-minute
# check buys whatever NEW shares are offered at or below the rule's price cap, until the
# target is reached or the market day ends. Only increases in offered size count as new,
# so a resting order we already "bought" on paper is never counted twice.
SCALE_TARGET = 100.0
SCALE_MAX = 100.0  # no position grows past this, whatever the rule
MIN_SHARES = 5  # Polymarket's minimum order
BUY_WINDOW_MIN = 30   # Dec 22: only buy within this many minutes of the signal (Milan bought 13 h late)
# Dec 22: low-market asks sit ~15-19c above the middle price, so these rules wait instead of paying up:
# a paper buy order at the signal price + 2c, open up to 2 hours, filled only if the ask comes down to it.
MAKER_RULES = {"L1", "L2", "LN", "LM"}
MAKER_OVER_SIGNAL = 0.02
MAKER_WINDOW_MIN = 120
MAKER_WINDOW_RULE = {"H1": 30}  # H1 re-signals hourly, so its order lives 30 min per signal
# Dec 29: a waiting buy order also fills when real sellers trade at or below its price (Polymarket's
# public trade feed). We count only half of that volume, since other buyers sit at the same price.
TRADE_FILL_SHARE = 0.5
# Tested Dec 29 on a week of live signals and left OFF: orders that sellers trade into are the losers
# (H1 11-10, -35%; L1/L2 almost no such trades). Sellers dumping at our price know something.
USE_TRADE_FILLS = False
CITY_DAY_MAX = 150.0
HIGHS_MARKET_MAX = 100.0  # Dec 28: H1, H2 and HN on one highs market are one bet ("the high is set")
HIGHS_RULES = {"H1", "H2", "HN"}
FIXES_FROM_HOME = "2026-12-22 21:15"  # home (Central) time the current rule set took over
FIXES_FROM_UTC = "2026-12-23T03:15:00Z"  # same moment in UTC: the dashboard counts only from here


def stats_fills():
    """Paper fills the dashboard counts: from the Dec 23 fixes on."""
    return [x for x in T.read_csv(FILLS_CSV) if x["logged_utc"] >= FIXES_FROM_UTC]
  # Dec 22: total paper dollars per city per day across all rules
FILLS_CSV = DATA / "paper_fills.csv"
BOOK_STATE_JSON = DATA / "paper_book_state.json"
DEPTH_CSV = DATA / "paper_depth.csv"   # order book at each new position's first look: how much was on offer
DEPTH_FIELDS = ["logged_utc", "exchange", "rule", "market", "station", "date", "side", "cap", "best_ask",
                "ask_at_best_usd", "ask_to_cap_usd", "ask_to_cap_shares", "levels_to_cap", "best_bid", "bid_at_best_usd"]
MID_HIST_JSON = DATA / "paper_mid_hist.json"  # each range's fair price over the last ~2 hours (for LM)
SETS_CSV = DATA / "paper_sets.csv"             # mispriced-set watch: every range's asking price adds up under $1
SET_FIELDS = ["logged_utc", "event_slug", "city", "kind", "date", "local_time", "ranges", "sum_ask", "cost", "profit_pct"]
MARKS_JSON = DATA / "paper_marks.json"  # latest bid/ask for every range we hold
FAIR_MAX_SPREAD = 0.10  # value positions at the middle price only when bid and ask are this close
PNL_HISTORY_CSV = DATA / "paper_pnl_history.csv"  # one row per rule per 5-minute check
PNL_FIELDS = ["logged_utc", "rule", "realized", "unrealized", "open"]
FILL_FIELDS = ["logged_utc", "rule", "event_slug", "bucket", "date", "price", "shares", "dollars", "first"]


def stake_of(r):
    """Dollars put on an entry: L2 doubles below 70c (the cheapest L2 prices won most in backtests)."""
    m = T.fnum(r.get("mid"))
    return 2.0 if r.get("rule") == "L2" and m is not None and m < 0.70 else 1.0


def counts(r):
    """Whether an entry fits the current rule (older entries were logged under wider ranges)."""
    meta = RULES.get(r["rule"])
    if meta is None:
        return False
    m = T.fnum(r.get("mid"))
    if m is None or not (meta["mid"][0] <= m < meta["mid"][1]):
        return False
    return not (r["rule"] == "L1" and r.get("station") in L1_SKIP_STATIONS)

TITLE_RE = re.compile(r"^(Highest|Lowest) temperature in (.+?) on ([A-Za-z]+) (\d{1,2})\??$")


# ------------------------------------------------------------------ time zones
def load_tz_cache():
    return json.loads(TZ_JSON.read_text(encoding="utf-8")) if TZ_JSON.exists() else {}


def station_tz(code, cache):
    if code in cache:
        return cache[code]
    if code == "VHKO":
        cache[code] = "Asia/Hong_Kong"
        return cache[code]
    try:
        j = T.get_json("https://geocoding-api.open-meteo.com/v1/search", {"name": code, "count": 5})
        for r in j.get("results") or []:
            if r.get("feature_code") == "AIRP" and r.get("timezone"):
                cache[code] = r["timezone"]
                return cache[code]
    except Exception as e:  # noqa: BLE001
        T.log(f"  no time zone for {code}: {e}")
    cache[code] = None
    return None


def local_now(tzname, now_utc):
    """Station-local datetime (naive). Uses zoneinfo (needs the tzdata package on Windows)."""
    try:
        from zoneinfo import ZoneInfo
        return now_utc.replace(tzinfo=dt.timezone.utc).astimezone(ZoneInfo(tzname)).replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        return None


def local_midnight_utc(tzname, day):
    from zoneinfo import ZoneInfo
    z = ZoneInfo(tzname)
    return dt.datetime(day.year, day.month, day.day, tzinfo=z).astimezone(dt.timezone.utc).replace(tzinfo=None)


# -------------------------------------------------------------------- markets
def parse_market_event(e):
    m = TITLE_RE.match((e.get("title") or "").strip())
    if not m:
        return None
    kind = "high" if m.group(1) == "Highest" else "low"
    month = T.MONTHS.get(m.group(3).lower())
    if not month:
        return None
    end = (e.get("endDate") or "")[:10]
    year = int(end[:4]) if end else T.utcnow().year
    try:
        date = dt.date(year, month, int(m.group(4)))
    except ValueError:
        return None
    station = T.find_station(e)
    buckets = []
    for mk in e.get("markets") or []:
        label = (mk.get("groupItemTitle") or "").strip()
        rng = T.parse_bucket(label)
        if not rng:
            return None
        bid, ask = T.fnum(mk.get("bestBid")), T.fnum(mk.get("bestAsk"))
        outcomes = mk.get("outcomePrices")
        if isinstance(outcomes, str):
            try:
                outcomes = json.loads(outcomes)
            except ValueError:
                outcomes = None
        buckets.append({"label": label, "lo": rng[0], "hi": rng[1], "bid": bid, "ask": ask,
                        "last": T.fnum(mk.get("lastTradePrice")), "closed": bool(mk.get("closed")),
                        "token": T.first_token(mk.get("clobTokenIds")), "cond": mk.get("conditionId"),
                        "fee": mk.get("takerBaseFee"),
                        "yes_price": T.fnum(outcomes[0]) if outcomes else None})
    unit = "F" if any(re.search(r"\d\s*°?\s*F\b", b["label"]) for b in buckets) else "C"
    nos = []
    for mk, b in zip(e.get("markets") or [], buckets):
        nos.append(no_side(b, second_token(mk.get("clobTokenIds"))))
    return {"slug": e.get("slug"), "kind": kind, "city": m.group(2), "date": date,
            "station": station, "unit": unit, "buckets": buckets, "no_buckets": nos}


NO_PREFIX = "NO: "


def second_token(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return str(v[1]) if v and len(v) > 1 else None


def no_side(b, token):
    """The NO side of a range as a pseudo-range: pays $1 if the range does NOT win.
    Its ask is 1 - the YES bid and its bid is 1 - the YES ask (Polymarket's two sides mirror each other)."""
    inv = lambda x: None if x is None else round(1 - x, 4)  # noqa: E731
    return {"label": NO_PREFIX + b["label"], "lo": b["lo"], "hi": b["hi"], "no_of": b["label"],
            "bid": inv(b["ask"]), "ask": inv(b["bid"]) if b["bid"] else None, "last": inv(b["last"]),
            "closed": b["closed"], "token": token, "fee": b["fee"], "yes_price": inv(b["yes_price"]), "cond": b.get("cond")}


def all_buckets(e):
    return e["buckets"] + e.get("no_buckets", [])


def neighbour(e, value, step):
    """NO side of the range next to the one holding `value` (+1 = the range above, -1 = below), if open."""
    order = sorted(e["buckets"], key=lambda b: b["lo"])
    k = next((i for i, b in enumerate(order) if b["lo"] <= value <= b["hi"]), None)
    if k is None or not 0 <= k + step < len(order):
        return None
    lab = order[k + step]["label"]
    nb = next((x for x in e.get("no_buckets", []) if x["no_of"] == lab), None)
    return nb if nb and not nb["closed"] else None


def fetch_open_events():
    since = (T.utcnow() - dt.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    out, offset = [], 0
    while offset < 3000:
        batch = T.get_json(f"{T.GAMMA}/events", {"tag_slug": "daily-temperature", "closed": "false",
                                                 "limit": 100, "offset": offset, "end_date_min": since})
        if not batch:
            break
        out.extend(batch)
        offset += len(batch)
        if len(batch) < 100:
            break
    return out


def mid_of(b):
    if b["bid"] is None or b["ask"] is None or b["ask"] <= 0:
        return None
    return (b["bid"] + b["ask"]) / 2


def ask_size(token):
    """Shares offered at the best ask (from the order book)."""
    if not token:
        return None
    try:
        book = T.get_json(f"{CLOB}/book", {"token_id": token}, retries=2)
        asks = sorted(((float(a["price"]), float(a["size"])) for a in book.get("asks") or []))
        return round(asks[0][1], 2) if asks else None
    except Exception:  # noqa: BLE001
        return None


def sold_at_or_below(cond, token, start, end, price):
    """Shares of `token` that sellers traded at or below `price` between start and end (epoch seconds).
    Uses Polymarket's Data API v2 trade feed (newest first; it filters by condition_id and side only)."""
    if end <= start or not cond:
        return 0.0
    tot, cur = 0.0, None
    for _ in range(5):
        params = {"condition_id": cond, "side": "SELL", "limit": 500}
        if cur:
            params["cursor"] = cur
        try:
            k = T.get_json("https://data-api.polymarket.com/v2/trades", params, retries=2)
        except Exception:  # noqa: BLE001
            return tot
        rows = (k or {}).get("data") or []
        oldest = None
        for x in rows:
            try:
                ts = int(x["timestamp"])
                oldest = ts if oldest is None else min(oldest, ts)
                if (str(x.get("token_id")) == str(token) and start <= ts <= end
                        and float(x["price"]) <= price + 1e-9):
                    tot += float(x["size"])
            except (KeyError, TypeError, ValueError):
                continue
        pg = (k or {}).get("pagination") or {}
        if not rows or not pg.get("has_more") or (oldest is not None and oldest < start):
            break
        cur = pg.get("next_cursor")
    return tot


def ask_levels(token):
    """{price: shares} offered on the ask side, or None if the book could not be read."""
    if not token:
        return None
    try:
        book = T.get_json(f"{CLOB}/book", {"token_id": token}, retries=2)
    except Exception:  # noqa: BLE001
        return None
    lv = {}
    for a in book.get("asks") or []:
        try:
            pr, sz = round(float(a["price"]), 3), float(a["size"])
        except (KeyError, TypeError, ValueError):
            continue
        lv[pr] = lv.get(pr, 0.0) + sz
    return lv


def save_marks(events, now):
    """Record the current bid/ask of every range we hold a paper position in."""
    held = {(x["event_slug"], x["bucket"]) for x in T.read_csv(FILLS_CSV)}
    try:
        marks = json.loads(MARKS_JSON.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        marks = {}
    for e in events:
        for b in all_buckets(e):
            if (e["slug"], b["label"]) in held:
                k = f'{e["slug"]}|{b["label"]}'
                prev = marks.get(k) or {}
                bid, ask, last = T.fnum(b["bid"]), T.fnum(b["ask"]), T.fnum(b["last"])
                fair, fair_t = prev.get("fair"), prev.get("fair_t")
                if bid is not None and ask is not None and ask - bid <= FAIR_MAX_SPREAD:
                    fair, fair_t = round((bid + ask) / 2, 4), now.strftime("%Y-%m-%dT%H:%M:%SZ")
                elif fair is None:
                    # first look and the quotes are wide: last trade if it sits inside them, else the middle
                    if last is not None and (bid is None or last >= bid) and (ask is None or last <= ask):
                        fair = last
                    elif bid is not None and ask is not None:
                        fair = round((bid + ask) / 2, 4)
                    fair_t = now.strftime("%Y-%m-%dT%H:%M:%SZ")
                marks[k] = {"bid": b["bid"], "ask": b["ask"], "last": b["last"], "fair": fair, "fair_t": fair_t,
                            "t": now.strftime("%Y-%m-%dT%H:%M:%SZ")}
    live_keys = {f"{s}|{l}" for s, l in held}
    marks = {k: v for k, v in marks.items() if k in live_keys}
    MARKS_JSON.write_text(json.dumps(marks), encoding="utf-8")


def drop_phantom_fills(entries):
    """Remove paper fills priced more than 10c under their signal price (phantom asks, see scale_in)."""
    sig = {}
    for r in entries:
        k = (r["rule"], r["event_slug"], r["bucket"])
        if k not in sig:
            sig[k] = T.fnum(r.get("mid"))
    rows = T.read_csv(FILLS_CSV)
    keep = [x for x in rows if not (sig.get((x["rule"], x["event_slug"], x["bucket"])) is not None
                                    and float(x["price"]) < sig[(x["rule"], x["event_slug"], x["bucket"])] - 0.10)]
    if len(keep) < len(rows):
        with open(FILLS_CSV, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=FILL_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(keep)
        T.log(f"Paper: removed {len(rows) - len(keep)} phantom fills")


def scale_in(events, entries, now):
    """Paper-add to today's open positions as new liquidity appears at acceptable prices."""
    try:
        state = json.loads(BOOK_STATE_JSON.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        state = {}
    live = {}
    for e in events:
        if e.get("_today"):
            for b in all_buckets(e):
                if not b["closed"]:
                    live[(e["slug"], b["label"])] = b
    fills, done_keys, depth = [], set(), []

    def city_day(slug):  # "lowest-temperature-in-milan-on-december-22-2026" -> "milan-on-december-22-2026"
        return slug.split("-in-", 1)[-1]
    latest_sig = {}  # H1 re-signals every hour: measure its window from the newest signal
    for r in entries:
        k = f'{r["rule"]}|{r["event_slug"]}|{r["bucket"]}'
        latest_sig[k] = max(latest_sig.get(k, ""), r.get("logged_utc") or "")
    city_spent, highs_spent = {}, {}
    for k, v in state.items():
        if k.split("|")[0] in HIGHS_RULES and k.count("|") >= 2:
            highs_spent[k.split("|")[1]] = highs_spent.get(k.split("|")[1], 0.0) + v.get("dollars", 0.0)
        cd = city_day(k.split("|")[1]) if k.count("|") >= 2 else None
        if cd:
            city_spent[cd] = city_spent.get(cd, 0.0) + v.get("dollars", 0.0)
    for r in entries:
        if r["rule"] not in RULES or not counts(r) or r["rule"] in OFF_RULES:
            continue
        key = f'{r["rule"]}|{r["event_slug"]}|{r["bucket"]}'
        if key in done_keys:
            continue  # H1 logs one entry per hour; it is still one position
        done_keys.add(key)
        st = state.setdefault(key, {"seen": {}, "dollars": 0.0, "date": r["date"]})
        b = live.get((r["event_slug"], r["bucket"]))
        target = min(SCALE_TARGET * stake_of(r), SCALE_MAX)
        if b is None or st["dollars"] >= target - 1:
            continue
        m = mid_of(b)
        if m is None or m >= RULES[r["rule"]]["mid"][1] or m < RULES[r["rule"]]["mid"][0]:
            continue  # price has left the rule's range (either way): stop adding
        try:
            age = (now - dt.datetime.strptime(latest_sig.get(key) or r["logged_utc"], "%Y-%m-%dT%H:%M:%SZ")).total_seconds() / 60
        except (ValueError, TypeError):
            age = 0
        maker = r["rule"] in MAKER_RULES
        if age > (MAKER_WINDOW_RULE.get(r["rule"], MAKER_WINDOW_MIN) if maker else BUY_WINDOW_MIN):
            continue  # too long after the signal: the market may have moved on
        cd = city_day(r["event_slug"])
        if city_spent.get(cd, 0.0) >= CITY_DAY_MAX - 1:
            continue  # this city already has its full day's exposure across all rules
        if st.get("first_price") is not None and m < st["first_price"] - 0.005:
            continue  # never average down: only add while the price is at or above the first buy
        lv = ask_levels(b["token"])
        if lv is None:
            continue
        cap = RULES[r["rule"]]["max_ask"]
        # Dec 22: never pay more than 6c above the price when the signal fired - the backtests
        # assumed mid + 2-6c, and buying up the book to max_ask was losing money live.
        sig = T.fnum(r.get("mid"))
        if sig is not None:
            cap = min(cap, round(sig + (MAKER_OVER_SIGNAL if maker else MAX_OVER_SIGNAL), 4))
        seen = {float(k): v for k, v in st["seen"].items()}
        first = not seen and st["dollars"] == 0
        if first:
            upto = [(pr, q) for pr, q in sorted(lv.items()) if pr <= cap + 1e-9]
            best = min(lv) if lv else None
            depth.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "exchange": "Polymarket.com", "rule": r["rule"],
                          "market": f'{r["event_slug"]}|{r["bucket"]}', "station": r.get("city") or r["station"], "date": r["date"],
                          "side": "no" if r["bucket"].startswith(NO_PREFIX) else "yes", "cap": cap, "best_ask": best,
                          "ask_at_best_usd": round(best * lv[best], 2) if best is not None else 0,
                          "ask_to_cap_usd": round(sum(pr * q for pr, q in upto), 2), "ask_to_cap_shares": round(sum(q for _, q in upto), 2),
                          "levels_to_cap": len(upto), "best_bid": b["bid"], "bid_at_best_usd": ""})
        left = min(target - st["dollars"], CITY_DAY_MAX - city_spent.get(cd, 0.0))
        hi_rule = r["rule"] in HIGHS_RULES
        if hi_rule:
            left = min(left, HIGHS_MARKET_MAX - highs_spent.get(r["event_slug"], 0.0))
        # Dec 28: the book feed sometimes lists phantom asks at 1-20c on ranges trading near 70c
        # (they could never really fill). Ignore anything more than 10c under the signal price or the bid.
        floor = max(b["bid"] or 0.0, (sig - 0.10) if sig is not None else 0.0)
        for pr in sorted(lv):
            if pr < floor - 1e-9:
                continue
            if pr > cap or left < 1:
                break
            new = lv[pr] - seen.get(pr, 0.0)
            if new < MIN_SHARES:
                continue
            sh = min(new, left / pr)
            if sh < MIN_SHARES:
                break
            d = round(sh * pr, 2)
            fills.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "rule": r["rule"],
                          "event_slug": r["event_slug"], "bucket": r["bucket"], "date": r["date"],
                          "price": pr, "shares": round(sh, 2), "dollars": d, "first": 1 if first else 0})
            st["dollars"] = round(st["dollars"] + d, 2)
            city_spent[cd] = city_spent.get(cd, 0.0) + d
            if hi_rule:
                highs_spent[r["event_slug"]] = highs_spent.get(r["event_slug"], 0.0) + d
            if st.get("first_price") is None:
                st["first_price"] = pr
            left -= d
        # waiting orders: sellers who traded at or below our price since the last check
        if USE_TRADE_FILLS and maker and left >= 1 and b.get("cond") and b.get("token"):
            since = st.get("trade_ts") or int(dt.datetime.strptime(latest_sig.get(key) or r["logged_utc"],
                                                                  "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc).timestamp())
            nowts = int(now.replace(tzinfo=dt.timezone.utc).timestamp())
            vol = sold_at_or_below(b["cond"], b["token"], since, nowts, cap)
            st["trade_ts"] = nowts
            sh = min(vol * TRADE_FILL_SHARE, left / cap) if vol else 0
            if sh >= MIN_SHARES:
                d = round(sh * cap, 2)
                fills.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "rule": r["rule"],
                              "event_slug": r["event_slug"], "bucket": r["bucket"], "date": r["date"],
                              "price": cap, "shares": round(sh, 2), "dollars": d, "first": 1 if st["dollars"] == 0 else 0})
                st["dollars"] = round(st["dollars"] + d, 2)
                city_spent[cd] = city_spent.get(cd, 0.0) + d
                if hi_rule:
                    highs_spent[r["event_slug"]] = highs_spent.get(r["event_slug"], 0.0) + d
                if st.get("first_price") is None:
                    st["first_price"] = cap
        st["seen"] = {str(k): v for k, v in lv.items()}
    # forget positions from older market days
    cutoff = (now.date() - dt.timedelta(days=3)).isoformat()
    state = {k: v for k, v in state.items() if v.get("date", "9999") >= cutoff}
    BOOK_STATE_JSON.write_text(json.dumps(state), encoding="utf-8")
    T.append_csv(FILLS_CSV, FILL_FIELDS, fills)
    T.append_csv(DEPTH_CSV, DEPTH_FIELDS, depth)
    if fills:
        T.log(f"Paper: scaled in {len(fills)} fills, ${sum(x['dollars'] for x in fills):.0f}")


HOME_TZ = "America/Chicago"  # times on the Live tab are shown in this zone
CITY_NAMES = {
    "EGLC": "London", "LFPB": "Paris", "RKSI": "Seoul", "LTAC": "Ankara", "NZWN": "Wellington", "EDDM": "Munich",
    "LLBG": "Tel Aviv", "RJTT": "Tokyo", "ZSPD": "Shanghai", "LIMC": "Milan", "LEMD": "Madrid", "EPWA": "Warsaw",
    "RCSS": "Taipei", "ZUCK": "Chongqing", "ZBAA": "Beijing", "ZHHH": "Wuhan", "ZUUU": "Chengdu", "ZGSZ": "Shenzhen",
    "UUWW": "Moscow", "LTFM": "Istanbul", "RKPK": "Busan", "EHAM": "Amsterdam", "EFHK": "Helsinki", "OEJN": "Jeddah",
    "ZGGG": "Guangzhou", "ZSQD": "Qingdao", "VILK": "Lucknow", "WSSS": "Singapore", "WMKK": "Kuala Lumpur",
    "FACT": "Cape Town", "OPKC": "Karachi", "RPLL": "Manila", "KLGA": "New York", "KDAL": "Dallas", "KATL": "Atlanta",
    "KMIA": "Miami", "KORD": "Chicago", "KAUS": "Austin", "KDEN": "Denver", "KHOU": "Houston", "KSEA": "Seattle",
    "KLAX": "Los Angeles", "KSFO": "San Francisco", "SBGR": "Sao Paulo", "SAEZ": "Buenos Aires", "CYYZ": "Toronto",
    "MMMX": "Mexico City", "MPMG": "Panama City", "VHKO": "Hong Kong"}


def ampm(s, with_day=True):
    """'2026-12-20 19:48' -> 'Dec 20, 7:48 PM' (or '7:48 PM')."""
    try:
        t = dt.datetime.strptime(s, "%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return s
    hm = f"{t.hour % 12 or 12}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'}"
    return f"{t:%b} {t.day}, {hm}" if with_day else hm


def utc_to_home(iso):
    """'2026-12-21T01:48:00Z' -> 'Dec 20, 7:48 PM' in HOME_TZ."""
    try:
        from zoneinfo import ZoneInfo
        t = dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        return ampm(t.astimezone(ZoneInfo(HOME_TZ)).strftime("%Y-%m-%d %H:%M"))
    except Exception:  # noqa: BLE001
        return iso


def live_stats(entries, res):
    """What the bot is doing right now, for the Live tab (times in HOME_TZ)."""
    try:
        from zoneinfo import ZoneInfo
        home = ZoneInfo(HOME_TZ)
    except Exception:  # noqa: BLE001
        return None
    now = T.utcnow().replace(tzinfo=dt.timezone.utc)
    tzc = load_tz_cache()
    zones = {}
    for st, z in tzc.items():
        try:
            zones[st] = ZoneInfo(z)
        except Exception:  # noqa: BLE001
            pass
    city_of = dict(CITY_NAMES)
    city_of.update({r["station"]: r["city"] for r in entries if r.get("station")})

    def name(st):
        return city_of.get(st, st)

    # how many cities are inside each rule's busiest local hours, for every hour of the home day
    base = now.astimezone(home).replace(hour=0, minute=0, second=0, microsecond=0)
    windows = []
    for h in range(24):
        t = base + dt.timedelta(hours=h)
        loc = [t.astimezone(z).hour for z in zones.values()]
        windows.append({"h": h, "H1": sum(15 <= x <= 17 for x in loc), "L2": sum(9 <= x <= 13 for x in loc),
                        "L1": sum(8 <= x <= 18 for x in loc), "H2": sum(15 <= x <= 20 for x in loc),
                        "HN": sum(15 <= x <= 20 for x in loc), "LN": sum(9 <= x <= 13 for x in loc),
                        "FN": sum(9 <= x <= 15 for x in loc)})
    act = {"H1": [], "L2": []}
    for st, z in zones.items():
        hr = now.astimezone(z).hour
        if 12 <= hr <= 16:
            act["H1"].append(name(st))
        if 9 <= hr <= 23:
            act["L2"].append(name(st))

    def home_time(iso):
        try:
            t = dt.datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            return t.astimezone(home)
        except Exception:  # noqa: BLE001
            return None

    by_hour = {k: [0] * 24 for k in RULES}
    feed = []
    for r in entries:
        if r["rule"] not in RULES or not counts(r):
            continue
        t = home_time(r["logged_utc"])
        if t is None:
            continue
        by_hour[r["rule"]][t.hour] += 1
        a = T.fnum(r["ask"])
        bought = a is not None and a <= RULES[r["rule"]]["max_ask"]
        feed.append({"t": t.strftime("%Y-%m-%d %H:%M"), "kind": "Signal" if bought else "Skipped",
                     "rule": r["rule"], "city": r["city"], "bucket": r["bucket"],
                     "price": a, "dollars": stake_of(r) if bought else None, "date": r["date"],
                     "won": res.get((r["event_slug"], r["bucket"]))})
    pos, grouped = {}, {}
    for x in stats_fills():
        t = home_time(x["logged_utc"])
        k = (x["rule"], x["event_slug"], x["bucket"])
        d, sh = float(x["dollars"]), float(x["shares"])
        q = pos.setdefault(k, {"date": x["date"], "dollars": 0.0, "shares": 0.0, "fills": 0, "first": None, "last": None})
        ts = t.strftime("%Y-%m-%d %H:%M") if t else ""
        q["dollars"] += d
        q["shares"] += sh
        q["first"] = q["first"] or ts
        q["last"] = ts
        g = grouped.get((x["logged_utc"],) + k)
        if g is None:
            q["fills"] += 1
            g = grouped[(x["logged_utc"],) + k] = {
                "t": ts, "kind": "Added", "rule": x["rule"], "city": None, "bucket": x["bucket"], "price": 0.0,
                "dollars": 0.0, "shares": 0.0, "date": x["date"], "won": res.get((x["event_slug"], x["bucket"])),
                "slug": x["event_slug"]}
            feed.append(g)
        g["dollars"] = round(g["dollars"] + d, 2)
        g["shares"] += sh
        g["price"] = round(g["dollars"] / g["shares"], 3)
    city_by_slug = {r["event_slug"]: r["city"] for r in entries}
    station_by_slug = {r["event_slug"]: r["station"] for r in entries}

    def decides(slug, day):
        """When the market's day ends in the city (local midnight): after that the weather can't change it."""
        z = zones.get(station_by_slug.get(slug, ""))
        if not z:
            return None, None
        try:
            d = dt.date.fromisoformat(day) + dt.timedelta(days=1)
            end = dt.datetime(d.year, d.month, d.day, tzinfo=z).astimezone(dt.timezone.utc)
            return end.strftime("%Y-%m-%dT%H:%M:%SZ"), now.astimezone(z).strftime("%H:%M")
        except Exception:  # noqa: BLE001
            return None, None
    for x in feed:
        if x["city"] is None:
            x["city"] = city_by_slug.get(x.pop("slug", ""), "")
        x.pop("slug", None)
        x.pop("shares", None)
    feed.sort(key=lambda x: x["t"], reverse=True)
    try:
        marks = json.loads(MARKS_JSON.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        marks = {}
    positions = []
    for (rule, slug, bucket), q in pos.items():
        won = res.get((slug, bucket))
        mk = marks.get(f"{slug}|{bucket}") or {}
        bid, ask = T.fnum(mk.get("bid")), T.fnum(mk.get("ask"))
        mid = T.fnum(mk.get("fair"))
        if mid is None and bid is not None and ask is not None:
            mid = (bid + ask) / 2
        sell_value = q["shares"] * bid if bid is not None else None
        mt = home_time(mk["t"]) if mk.get("t") else None
        dec, local_now = decides(slug, q["date"])
        positions.append({"decides": dec, "local_now": local_now,"value_now": round(q["shares"] * mid, 2) if (won is None and mid is not None) else None, "bid": bid, "mid": round(mid, 4) if mid is not None else None, "shares": round(q["shares"], 2),
                          "open_pnl": round(sell_value - q["dollars"], 2) if (won is None and sell_value is not None) else None,
                          "open_pnl_mid": round(q["shares"] * mid - q["dollars"], 2) if (won is None and mid is not None) else None,
                          "marked": ampm(mt.strftime("%Y-%m-%d %H:%M"), False) if mt else None,"rule": rule, "city": city_by_slug.get(slug, ""), "bucket": bucket, "date": q["date"],
                          "dollars": round(q["dollars"], 2), "avg_price": round(q["dollars"] / q["shares"], 3) if q["shares"] else None,
                          "fills": q["fills"], "first": q["first"], "last": q["last"],
                          "status": "open" if won is None else ("won" if won else "lost"),
                          "pnl": None if won is None else round(q["shares"] * won - q["dollars"], 2)})
    positions.sort(key=lambda x: (x["status"] != "open", x["last"] or ""), reverse=False)
    record = {r: {"won": sum(1 for x in positions if x["rule"] == r and x["status"] == "won"),
                  "lost": sum(1 for x in positions if x["rule"] == r and x["status"] == "lost"),
                  "realized": round(sum(x["pnl"] or 0 for x in positions if x["rule"] == r and x["status"] != "open"), 2)}
              for r in RULES}
    # Dec 28: the same record for positions opened after the Dec 22 fixes (first fill from 9:15 PM CT Dec 22)
    since = [x for x in positions if (x["first"] or "") >= FIXES_FROM_HOME]
    record_since = {r: {"won": sum(1 for x in since if x["rule"] == r and x["status"] == "won"),
                        "lost": sum(1 for x in since if x["rule"] == r and x["status"] == "lost"),
                        "realized": round(sum(x["pnl"] or 0 for x in since if x["rule"] == r and x["status"] != "open"), 2)}
                    for r in RULES}
    import us_paper as U
    cal = U.calendar(positions)
    positions = [x for x in positions if x["status"] == "open"] + \
        sorted([x for x in positions if x["status"] != "open"], key=lambda x: x["last"] or "", reverse=True)[:500]
    # open positions per rule over time: opened at the first bought entry, closed when the market settles
    settled_at = {}
    for x in T.read_csv(RESULTS_CSV):
        try:
            settled_at[(x["event_slug"], x["bucket"])] = dt.datetime.strptime(x["settled_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except Exception:  # noqa: BLE001
            pass
    opened = {}
    for r in entries:
        if r["rule"] not in RULES or not counts(r):
            continue
        a = T.fnum(r["ask"])
        if a is None or a > RULES[r["rule"]]["max_ask"]:
            continue
        try:
            t = dt.datetime.strptime(r["logged_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except Exception:  # noqa: BLE001
            continue
        k = (r["rule"], r["event_slug"], r["bucket"])
        if k not in opened or t < opened[k]:
            opened[k] = t
    series = {"t": [], **{k: [] for k in RULES}}
    if opened:
        step = dt.timedelta(minutes=15)
        t = min(opened.values()).replace(minute=(min(opened.values()).minute // 15) * 15, second=0)
        start = max(t, now - dt.timedelta(days=7))
        t = start
        while t <= now + step:
            tt = min(t, now)
            series["t"].append(ampm(tt.astimezone(home).strftime("%Y-%m-%d %H:%M")).replace(",", ""))
            for rule in RULES:
                series[rule].append(sum(1 for (ru, s, b), o in opened.items() if ru == rule and o <= tt
                                        and not (settled_at.get((s, b)) and settled_at[(s, b)] <= tt)))
            t += step
    open_now = {rule: (series[rule][-1] if series["t"] else 0) for rule in RULES}
    op = [x for x in positions if x["status"] == "open" and x["rule"] in PORTFOLIO]
    open_pnl = {"bid": round(sum(x["open_pnl"] or 0 for x in op), 2), "mid": round(sum(x["open_pnl_mid"] or 0 for x in op), 2),
                "cost": round(sum(x["dollars"] for x in op), 2),
                "by_rule": {r: round(sum(x["open_pnl_mid"] or 0 for x in positions if x["status"] == "open" and x["rule"] == r), 2)
                            for r in RULES},   # every rule, test ones too, so their chart lines show
                "settled": round(sum(x["pnl"] or 0 for x in positions if x["status"] != "open" and x["rule"] in PORTFOLIO), 2)}
    for x in feed:
        x["t"] = ampm(x["t"])
    for x in positions:
        x["first"], x["last"] = ampm(x["first"] or ""), ampm(x["last"] or "")
    return {"tz": HOME_TZ, "now": ampm(now.astimezone(home).strftime("%Y-%m-%d %H:%M")), "windows": windows,
            "open_series": series, "open_now": open_now, "calendar": cal, "open_pnl": open_pnl, "record": record, "record_since": record_since,
            "active_now": {k: sorted(v) for k, v in act.items()}, "by_hour": by_hour,
            "feed": feed[:60], "positions": positions}


def scaled_stats(res):
    """Results if every trade aimed for SCALE_TARGET dollars and only took offered liquidity."""
    rows = stats_fills()
    out = {"target": SCALE_TARGET, "rules": []}
    for rule in RULES:
        pos = {}
        for x in rows:
            if x["rule"] != rule:
                continue
            k = (x["event_slug"], x["bucket"])
            q = pos.setdefault(k, {"dollars": 0.0, "first": 0.0, "shares": 0.0, "fee": 0.0})
            d, sh, pr = float(x["dollars"]), float(x["shares"]), float(x["price"])
            q["dollars"] += d
            q["shares"] += sh
            q["fee"] += FEE_RATE * sh * pr * (1 - pr)
            if x.get("first") == "1":
                q["first"] += d
        n = len(pos)
        settled = [(k, q) for k, q in pos.items() if k in res]
        spent = sum(q["dollars"] + q["fee"] for _, q in settled)
        pnl = sum(q["shares"] * res[k] - q["dollars"] - q["fee"] for k, q in settled)
        tot = sum(q["dollars"] for q in pos.values())
        first = sum(q["first"] for q in pos.values())
        out["rules"].append({"rule": rule, "positions": n,
                             "avg_dollars": round(tot / n, 2) if n else None,
                             "avg_first": round(first / n, 2) if n else None,
                             "avg_added": round((tot - first) / n, 2) if n else None,
                             "settled": len(settled), "pnl": round(pnl, 2),
                             "roi": round(pnl / spent, 4) if spent else None})
    return out


# -------------------------------------------------------------- observations
def routine_readings(code, unit, since_utc):
    """[(utc datetime, rounded value)] from routine METARs on aviationweather.gov."""
    if code == "VHKO":
        return None  # settles on the Hong Kong Observatory, not a METAR
    j = T.get_json(AWC_METAR, {"ids": code, "format": "json", "hours": 36})
    out = []
    for r in j or []:
        raw = r.get("rawOb") or ""
        if (r.get("metarType") or "").upper() == "SPECI" or raw.startswith("SPECI"):
            continue
        tg = re.search(r"\bT([01])(\d{3})([01])(\d{3})\b", raw)
        if tg:
            c = (-1 if tg.group(1) == "1" else 1) * int(tg.group(2)) / 10
        elif r.get("temp") is not None:
            c = float(r["temp"])
        else:
            continue
        if r.get("obsTime"):
            t = dt.datetime.fromtimestamp(int(r["obsTime"]), dt.timezone.utc).replace(tzinfo=None)
        else:
            t = dt.datetime.fromisoformat(str(r.get("reportTime", "")).replace("Z", "")[:19])
        if t < since_utc:
            continue
        v = c * 9 / 5 + 32 if unit == "F" else c
        out.append((t, math.floor(v + 0.5 + 1e-9)))  # half-up, as the market rounds
    out.sort()
    return out


# --------------------------------------------------------------------- record
def already(entries, rule, slug, bucket, local_hour=None):
    for r in entries:
        if r["rule"] == rule and r["event_slug"] == slug and r["bucket"] == bucket:
            if local_hour is None or r["local_time"][:13] == local_hour:
                return True
    return False


def cmd_paper_snapshot():
    DATA.mkdir(exist_ok=True)
    tzc = load_tz_cache()
    entries = T.read_csv(ENTRIES_CSV)
    now = T.utcnow()
    events = [x for x in (parse_market_event(e) for e in fetch_open_events()) if x and x["station"]]
    T.log(f"Paper: {len(events)} open temperature markets")
    new, readings_cache = [], {}
    try:
        mid_hist = json.loads(MID_HIST_JSON.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        mid_hist = {}
    now_s = int(now.replace(tzinfo=dt.timezone.utc).timestamp())
    sets = []
    set_seen = {(r["event_slug"], r["local_time"][:13]) for r in T.read_csv(SETS_CSV)}
    for e in events:
        tzname = station_tz(e["station"], tzc)
        if not tzname:
            continue
        ln = local_now(tzname, now)
        if ln is None or ln.date() != e["date"]:
            continue  # only trade the market for the station's current local day
        e["_today"] = True
        live = [b for b in e["buckets"] if not b["closed"]]
        if not live:
            continue
        mids = [mid_of(b) for b in e["buckets"]]
        sum_mid = sum(m for m in mids if m is not None)
        lt = ln.strftime("%Y-%m-%d %H:%M")
        # price an hour ago for every range (LM), then remember this check's price
        hour_ago = {}
        for b in live:
            hist = [x for x in mid_hist.get(b["token"] or "", []) if now_s - x[0] <= 7200]
            old = [x for x in hist if 50 * 60 <= now_s - x[0] <= 75 * 60]
            if old:
                hour_ago[b["label"]] = min(old, key=lambda x: abs(now_s - x[0] - 3600))[1]
            m0 = mid_of(b)
            if b["token"] and m0 is not None:
                mid_hist[b["token"]] = hist + [[now_s, round(m0, 4)]]
        # mispriced-set watch: buying one of every range costs under $1 at the real asking prices
        asks = [b["ask"] for b in e["buckets"] if not b["closed"]]
        if live and len(asks) == len(e["buckets"]) and all(a is not None and 0 < a < 1 for a in asks):
            cost = sum(a + FEE_RATE * a * (1 - a) for a in asks)
            if cost < 0.99 and (e["slug"], lt[:13]) not in set_seen:
                set_seen.add((e["slug"], lt[:13]))
                sets.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "event_slug": e["slug"], "city": e["city"],
                             "kind": e["kind"], "date": e["date"].isoformat(), "local_time": lt, "ranges": len(asks),
                             "sum_ask": round(sum(asks), 4), "cost": round(cost, 4), "profit_pct": round(100 * (1 / cost - 1), 2)})

        def add(rule, b, extreme=None, latest=None):
            new.append({"logged_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "rule": rule,
                        "kind": e["kind"], "event_slug": e["slug"], "city": e["city"],
                        "station": e["station"], "date": e["date"].isoformat(), "unit": e["unit"],
                        "local_time": lt, "bucket": b["label"], "mid": round(mid_of(b), 4),
                        "bid": b["bid"], "ask": b["ask"], "ask_size": ask_size(b["token"]),
                        "last": b["last"], "sum_mid": round(sum_mid, 3),
                        "extreme_so_far": extreme, "latest_reading": latest,
                        "taker_fee_bps": b["fee"]})

        if e["kind"] == "high":
            if H1_FROM_HOUR <= ln.hour <= H1_TO_HOUR:
                for b in live:
                    m = mid_of(b)
                    if m is not None and 0.60 <= m < 0.80 and not already(
                            entries + new, "H1", e["slug"], b["label"], lt[:13]):
                        add("H1", b)
            # H2: the high looks set. From 3 PM local, once the latest reading is 1C / 2F below the day's
            # high so far, buy the range holding that high.  HN: from 3 PM, once it is 1C / 2F below, bet
            # against (buy NO on) the range just above it.
            if ln.hour >= 13 and 0.90 <= sum_mid <= 1.15:
                key = (e["station"], e["unit"])
                if key not in readings_cache:
                    try:
                        readings_cache[key] = routine_readings(e["station"], e["unit"], local_midnight_utc(tzname, e["date"]))
                    except Exception as ex:  # noqa: BLE001
                        T.log(f"  readings failed for {e['station']}: {ex}")
                        readings_cache[key] = None
                obs = readings_cache[key]
                if obs:
                    high = max(v for _, v in obs)
                    latest = obs[-1][1]
                    if ln.hour >= H2_FROM_HOUR and latest <= high - (2 if e["unit"] == "F" else 1):
                        for b in live:
                            m = mid_of(b)
                            if (b["lo"] <= high <= b["hi"] and m is not None and 0.30 <= m < 0.90
                                    and not already(entries + new, "H2", e["slug"], b["label"])):
                                add("H2", b, extreme=high, latest=latest)
                    if ln.hour >= HN_FROM_HOUR and latest <= high - (2 if e["unit"] == "F" else 1):
                        nb = neighbour(e, high, +1)
                        if nb is not None:
                            m = mid_of(nb)
                            if (m is not None and 0.60 <= m < 0.90
                                    and not already(entries + new, "HN", e["slug"], nb["label"])):
                                add("HN", nb, extreme=high, latest=latest)
            continue

        # lows
        clean = 0.90 <= sum_mid <= 1.15
        if clean:
            for b in live:
                m = mid_of(b)
                if (L1_FROM_HOUR <= ln.hour <= L1_TO_HOUR and m is not None and 0.50 <= m < 0.80
                        and e["station"] not in L1_SKIP_STATIONS
                        and not any(r["rule"] == "L1" and r["event_slug"] == e["slug"] for r in entries + new)):
                    add("L1", b)   # one range per market (Dec 22): it used to buy neighbours that could not both win
        # FN: from 9 AM, bet against (buy NO on) ranges 3+ steps from the favourite priced 10-25c
        if clean and ln.hour >= 9:
            order = sorted(e["buckets"], key=lambda b: b["lo"])
            pm = [(mid_of(b), k) for k, b in enumerate(order) if mid_of(b) is not None]
            if pm:
                fav = max(pm)[1]
                nos = {x["no_of"]: x for x in e.get("no_buckets", [])}
                for k, b in enumerate(order):
                    ym = mid_of(b)
                    nb = nos.get(b["label"])
                    if (abs(k - fav) >= 3 and ym is not None and 0.10 <= ym < 0.25 and nb and not nb["closed"]
                            and mid_of(nb) is not None and not already(entries + new, "FN", e["slug"], nb["label"])):
                        add("FN", nb)
        # LM (paper test): the range's price jumped 10c+ within the last hour. One position per market
        # (Dec 22): it used to also buy the neighbouring range when the market flipped, so one had to lose.
        lm_taken = any(r["rule"] == "LM" and r["event_slug"] == e["slug"] for r in entries + new)
        for b in ([] if lm_taken else live):
            m = mid_of(b)
            old = hour_ago.get(b["label"])
            if (m is not None and old is not None and m - old >= 0.10 and 0.50 <= m < 0.90
                    and not already(entries + new, "LM", e["slug"], b["label"])):
                add("LM", b)
                break
        if ln.hour >= 9 and clean:
            key = (e["station"], e["unit"])
            if key not in readings_cache:
                try:
                    midnight = local_midnight_utc(tzname, e["date"])
                    readings_cache[key] = routine_readings(e["station"], e["unit"], midnight)
                except Exception as ex:  # noqa: BLE001
                    T.log(f"  readings failed for {e['station']}: {ex}")
                    readings_cache[key] = None
            obs = readings_cache[key]
            if obs:
                low = min(v for _, v in obs)
                latest = obs[-1][1]
                if latest >= low + (3 if e["unit"] == "F" else 2):
                    for b in live:
                        m = mid_of(b)
                        if (b["lo"] <= low <= b["hi"] and m is not None and 0.50 <= m < 0.80
                                and not already(entries + new, "L2", e["slug"], b["label"])):
                            add("L2", b, extreme=low, latest=latest)
                    # LN: bet against (buy NO on) the range just below the day's low so far
                    nb = neighbour(e, low, -1)
                    if nb is not None:
                        m = mid_of(nb)
                        if (m is not None and 0.60 <= m < 0.90
                                and not already(entries + new, "LN", e["slug"], nb["label"])):
                            add("LN", nb, extreme=low, latest=latest)
    MID_HIST_JSON.write_text(json.dumps({k: v for k, v in mid_hist.items() if v and now_s - v[-1][0] <= 7200}), encoding="utf-8")
    T.append_csv(SETS_CSV, SET_FIELDS, sets)
    if sets:
        T.log(f"  mispriced sets seen: {len(sets)}")
    TZ_JSON.write_text(json.dumps(tzc, indent=1), encoding="utf-8")
    T.append_csv(ENTRIES_CSV, ENTRY_FIELDS, new)
    try:
        drop_phantom_fills(entries + new)
        scale_in(events, entries + new, now)
        save_marks(events, now)
    except Exception as ex:  # noqa: BLE001
        T.log(f"  scale-in failed: {ex}")
    by = {}
    for r in new:
        by[r["rule"]] = by.get(r["rule"], 0) + 1
    T.log(f"Paper: logged {len(new)} entries {by}")


def cmd_paper_settle():
    entries = T.read_csv(ENTRIES_CSV)
    done = {r["event_slug"] for r in T.read_csv(RESULTS_CSV)}
    today = T.utcnow().date()
    pending = sorted({r["event_slug"] for r in entries if r["event_slug"] not in done
                      and dt.date.fromisoformat(r["date"]) < today})
    rows = []
    for slug in pending:
        try:
            evs = T.get_json(f"{T.GAMMA}/events", {"slug": slug})
        except Exception:  # noqa: BLE001
            continue
        e = parse_market_event(evs[0]) if evs else None
        if not e or not all(b["closed"] and b["yes_price"] is not None for b in e["buckets"]):
            continue
        winners = [b for b in e["buckets"] if b["yes_price"] >= 0.99]
        if len(winners) != 1:
            continue
        ts = T.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        for b in e["buckets"]:
            rows.append({"event_slug": slug, "bucket": b["label"],
                         "won": 1 if b is winners[0] else 0, "settled_utc": ts})
            rows.append({"event_slug": slug, "bucket": NO_PREFIX + b["label"],
                         "won": 0 if b is winners[0] else 1, "settled_utc": ts})
    T.append_csv(RESULTS_CSV, RESULT_FIELDS, rows)
    if rows:
        T.log(f"Paper: settled {len({r['event_slug'] for r in rows})} markets")


# --------------------------------------------------------------------- scoring
def paper_stats():
    entries = [r for r in T.read_csv(ENTRIES_CSV) if r["logged_utc"] >= FIXES_FROM_UTC]
    res = {(r["event_slug"], r["bucket"]): int(r["won"]) for r in T.read_csv(RESULTS_CSV)}
    out = {"rules": [], "daily": {}, "recent": [], "first": None, "updated": T.utcnow().strftime("%Y-%m-%d %H:%M UTC")}
    if entries:
        out["first"] = min(r["date"] for r in entries)
    for rule, meta in RULES.items():
        rs_all = [r for r in entries if r["rule"] == rule and counts(r)]
        # Only count an entry as bought if the real ask was still inside the rule's price range.
        rs = [r for r in rs_all if T.fnum(r["ask"]) is not None and T.fnum(r["ask"]) <= meta["max_ask"]]
        skipped = len(rs_all) - len(rs)
        settled = [r for r in rs if (r["event_slug"], r["bucket"]) in res]
        pnl_ask = cost_ask = pnl_bt = cost_bt = wins = 0.0
        daily = {}
        for r in settled:
            won = res[(r["event_slug"], r["bucket"])]
            ask, mid = T.fnum(r["ask"]), T.fnum(r["mid"])
            stake = stake_of(r)
            wins += won
            if ask is not None:
                cost = ask + FEE_RATE * ask * (1 - ask)
                p = stake * (won / cost - 1)  # dollars won or lost on `stake` dollars
                pnl_ask += p
                cost_ask += stake
                daily[r["date"]] = daily.get(r["date"], 0) + p
            if mid is not None:
                cost = mid + meta["bt_cost"]
                pnl_bt += stake * (won / cost - 1)
                cost_bt += stake
        gaps = [T.fnum(r["ask"]) - T.fnum(r["mid"]) for r in rs_all
                if T.fnum(r["ask"]) is not None and T.fnum(r["mid"]) is not None]
        sizes = sorted(T.fnum(r["ask_size"]) * T.fnum(r["ask"]) for r in rs
                       if T.fnum(r["ask_size"]) is not None and T.fnum(r["ask"]) is not None)
        out["rules"].append({
            "rule": rule, "desc": meta["desc"], "signals": len(rs_all), "skipped_ask_too_high": skipped,
            "max_ask": meta["max_ask"], "entries": len(rs), "settled": len(settled),
            "win_rate": round(wins / len(settled), 3) if settled else None,
            "pnl_at_ask": round(pnl_ask, 2), "roi_at_ask": round(pnl_ask / cost_ask, 4) if cost_ask else None,
            "pnl_backtest_way": round(pnl_bt, 2), "roi_backtest_way": round(pnl_bt / cost_bt, 4) if cost_bt else None,
            "avg_ask_above_mid": round(sum(gaps) / len(gaps), 4) if gaps else None,
            "median_dollars_at_best_ask": round(sizes[len(sizes) // 2], 2) if sizes else None})
        run, series = 0.0, []
        for d in sorted(daily):
            run += daily[d]
            series.append([d, round(run, 3)])
        out["daily"][rule] = series
    out["scaled"] = scaled_stats(res)
    sr = T.read_csv(SETS_CSV)
    out["sets"] = {"count": len(sr), "events": len({r["event_slug"] for r in sr}),
                   "recent": [dict(r, t=utc_to_home(r["logged_utc"])) for r in sorted(sr, key=lambda r: r["logged_utc"], reverse=True)[:40]]}
    try:
        import us_paper
        out["depth"] = us_paper.depth_stats(T.read_csv(DEPTH_CSV), list(RULES), utc_to_home)
        for x in out["depth"]["recent"]:
            x["market"] = x["market"].split("|")[-1]
    except Exception as ex:  # noqa: BLE001
        T.log(f"Paper: depth stats failed: {ex}")
    try:
        import us_paper
        out["us"] = us_paper.us_stats()
    except Exception as ex:  # noqa: BLE001
        T.log(f"  US stats failed: {ex}")
        out["us"] = None
    try:
        out["pnl_history"] = pnl_history()
    except Exception:  # noqa: BLE001
        out["pnl_history"] = None
    try:
        out["live"] = live_stats(entries, res)
    except Exception as ex:  # noqa: BLE001
        T.log(f"  live stats failed: {ex}")
        out["live"] = None
    size = {}
    for x in stats_fills():
        k = (x["rule"], x["event_slug"], x["bucket"])
        size[k] = size.get(k, 0.0) + float(x["dollars"])
    out["recent"] = [dict({k: r[k] for k in ("local_time", "rule", "city", "bucket", "mid", "ask", "ask_size")}, ct=utc_to_home(r["logged_utc"]),
                          size=round(size.get((r["rule"], r["event_slug"], r["bucket"]), 0.0), 2),
                          bought=(T.fnum(r["ask"]) is not None and T.fnum(r["ask"]) <= RULES[r["rule"]]["max_ask"]))
                     for r in sorted((r for r in entries if counts(r)), key=lambda r: r["logged_utc"])[-40:]][::-1]
    return out


def text_lines(st):
    L = ["", "===== LIVE PAPER RULES (real order-book prices) =====",
         f"Since {st['first'] or '-'}; P&L in dollars per $1 stake ($2 for L2 below 70c), at the real ask plus fee."]
    for r in st["rules"]:
        L.append(f"  {r['rule']}  {r['desc']}")
        L.append(f"      signals {r['signals']}, bought {r['entries']}, skipped {r['skipped_ask_too_high']} "
                 f"(real ask above {round(100*r['max_ask'])}c)")
        if not r["settled"]:
            L.append("      none settled yet")
            continue
        L.append(f"      entries {r['entries']}, settled {r['settled']}, won {100*r['win_rate']:.0f}%, "
                 f"P&L at ask {r['pnl_at_ask']:+.2f} (ROI {100*r['roi_at_ask']:+.1f}%), "
                 f"backtest-way {r['pnl_backtest_way']:+.2f} (ROI {100*r['roi_backtest_way']:+.1f}%)")
        if r["avg_ask_above_mid"] is not None:
            L.append(f"      real ask was {100*r['avg_ask_above_mid']:.1f}c above the middle price on average; "
                     f"median ${r['median_dollars_at_best_ask']} offered at the best ask")
    sc = st.get("scaled")
    if sc:
        L.append(f"  Bigger trades (aim ${sc['target']:.0f} per trade, take only what is offered, add as more appears):")
        for r in sc["rules"]:
            if not r["positions"]:
                continue
            L.append(f"      {r['rule']}: {r['positions']} positions, avg ${r['avg_dollars']:.0f} filled "
                     f"(${r['avg_first']:.0f} at first look, ${r['avg_added']:.0f} added later)"
                     + (f", settled {r['settled']}, P&L {r['pnl']:+.2f} (ROI {100*r['roi']:+.1f}%)" if r["settled"] else ""))
    return L


def record_pnl(st):
    """Append this check's realized and unrealized P&L per rule, for the live P&L chart."""
    L = st.get("live")
    if not L:
        return
    ts = T.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for rule in RULES:
        rec = (L.get("record") or {}).get(rule, {})
        rows.append({"logged_utc": ts, "rule": rule, "realized": rec.get("realized", 0),
                     "unrealized": (L.get("open_pnl") or {}).get("by_rule", {}).get(rule, 0),
                     "open": (L.get("open_now") or {}).get(rule, 0)})
    T.append_csv(PNL_HISTORY_CSV, PNL_FIELDS, rows)


def pnl_history():
    """{t: [...], H1: [...], ...}: P&L per rule at each check since the Dec 23 fixes.
    Realized = positions opened since the fixes that had settled by then; unrealized = as logged."""
    rows = T.read_csv(PNL_HISTORY_CSV)
    if not rows:
        return None
    settled_at = {(r["event_slug"], r["bucket"]): (int(r["won"]), r.get("settled_utc") or "")
                  for r in T.read_csv(RESULTS_CSV)}
    pos = {}
    for x in stats_fills():
        q = pos.setdefault((x["rule"], x["event_slug"], x["bucket"]), [0.0, 0.0])
        q[0] += float(x["dollars"])
        q[1] += float(x["shares"])
    done = []  # (settled_utc, rule, pnl)
    for (rule, slug, bucket), (d, sh) in pos.items():
        s = settled_at.get((slug, bucket))
        if s is not None and s[1]:
            done.append((s[1], rule, sh * s[0] - d))
    done.sort()
    # Older positions still open at the cutoff carry unrealized P&L into the log, so the chart starts
    # once the last of them (counted rules) has settled.
    start = FIXES_FROM_UTC
    old = {}
    for x in T.read_csv(FILLS_CSV):
        if x["logged_utc"] < FIXES_FROM_UTC and x["rule"] in PORTFOLIO:
            old[(x["event_slug"], x["bucket"])] = 1
    for k in old:
        s = settled_at.get(k)
        if s is not None and s[1] > start:
            start = s[1]
    by_t = {}
    for r in rows:
        if r["logged_utc"] < start or r["rule"] not in RULES:
            continue
        by_t.setdefault(r["logged_utc"], {})[r["rule"]] = T.fnum(r["unrealized"]) or 0
    ts = sorted(by_t)
    out = {"t": [utc_to_home(t).replace(",", "") for t in ts]}
    for rule in RULES:
        ser, k, real, unr = [], 0, 0.0, 0.0
        mine = [x for x in done if x[1] == rule]
        for t in ts:
            while k < len(mine) and mine[k][0] <= t:
                real += mine[k][2]
                k += 1
            unr = by_t[t].get(rule, unr)
            ser.append(round(real + unr, 2))
        out[rule] = ser
    out["ALL"] = [round(sum(out[r][i] for r in PORTFOLIO), 2) for i in range(len(ts))]
    return out


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    cmd_paper_snapshot()
    cmd_paper_settle()
    st = paper_stats()
    try:
        record_pnl(st)
    except Exception as ex:  # noqa: BLE001
        T.log(f"  P&L history failed: {ex}")
    print("\n".join(text_lines(st)))


if __name__ == "__main__":
    main()
