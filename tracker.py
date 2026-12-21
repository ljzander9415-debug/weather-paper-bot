#!/usr/bin/env python3
"""
Weather market paper-trading tracker.

Compares two forecast sources against Polymarket's daily "Highest temperature in
<city>" markets, logs everything, and scores the results once markets settle.

  * FREE  - Open-Meteo ensemble forecasts (ECMWF, GFS, ICON members), free, no key.
  * WETHR - Wethr.net: Wethr-D daily high + WETHR-H 80% range (needs a Wethr
            Professional API key in wethr_key.txt; skipped if missing).

It NEVER places trades. It only reads public data and writes CSV files.

Commands:
  python tracker.py snapshot   record forecasts + market prices for upcoming days
  python tracker.py settle     record outcomes of markets that have resolved
  python tracker.py report     score both sources vs the market, write report.txt
  python tracker.py all        snapshot + settle + report
  python tracker.py backtest [days]   replay past resolved markets (default 30 days)

Only Python's standard library is used.
"""
import csv
import datetime as dt
import json
import math
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE / "data"
SNAP_CSV = DATA / "snapshots.csv"
RESULTS_CSV = DATA / "results.csv"
TRADES_CSV = DATA / "paper_trades.csv"
REPORT_TXT = DATA / "report.txt"
STATIONS_JSON = DATA / "stations.json"
COVERAGE_JSON = DATA / "coverage.json"
BT_SNAP_CSV = DATA / "backtest_snapshots.csv"
BT_RESULTS_CSV = DATA / "backtest_results.csv"
CACHE_DIR = DATA / "cache"
DASHBOARD_HTML = HERE / "dashboard.html"
CONFIG_JSON = HERE / "config.json"
KEY_FILE = HERE / "wethr_key.txt"

GAMMA = "https://gamma-api.polymarket.com"
ENSEMBLE = "https://ensemble-api.open-meteo.com/v1/ensemble"
AWC_STATION = "https://aviationweather.gov/api/data/stationinfo"
WETHR = "https://wethr.net/api/v2"

DEFAULT_CONFIG = {
    # A paper trade is taken when model probability beats the price by this much.
    "edge_thresholds": [0.03, 0.05, 0.10],
    # Ignore prices outside this range (too thin to mean anything).
    "min_price": 0.02,
    "max_price": 0.97,
    # Extra cost per $1 contract to model fees/slippage (0.01 = 1 cent).
    "cost_per_contract": 0.01,
    # Days ahead to record (1 = tomorrow only, 2 = tomorrow and the day after).
    # Same-day markets are always skipped: the market can see today's
    # observations, the forecasts can't, so "edges" there are fake.
    "days_ahead": 2,
    # Extra spread added to each ensemble member's high (deg C; x1.8 for deg F).
    # Ensembles are usually too confident; the report shows if this needs changing.
    "free_member_sigma_c": 1.0,
    # Floor on Wethr's spread (deg C; x1.8 for deg F).
    "wethr_min_sigma_c": 0.8,
    "ensemble_models": "ecmwf_ifs025,gfs025,icon_seamless",
    # Seconds between Wethr calls (Professional plan: 60 requests/minute).
    "wethr_pause_s": 1.1,
    # Backtest settings.
    "backtest_days": 30,
    "backtest_local_hour": 20,          # decide at 8 PM local the evening before
    "backtest_half_spread": 0.01,       # assumed half bid/ask spread around the price
    "backtest_models": "ecmwf_ifs025,ecmwf_aifs025_single,gfs_seamless,icon_seamless,gem_seamless,"
                       "jma_seamless,meteofrance_seamless,ukmo_seamless,cma_grapes_global,ncep_nbm_conus",
    "backtest_free_sigma_c": 1.5,       # models are votes, not an ensemble, so a wider spread
}

# Stations that Polymarket names without an ICAO code in the rules.
SPECIAL_STATIONS = {
    "VHKO": {"lat": 22.3022, "lon": 114.1742, "name": "Hong Kong Observatory"},
}

SNAP_FIELDS = [
    "snapshot_utc", "event_slug", "city", "station", "date", "unit", "bucket",
    "lo", "hi", "bid", "ask", "last", "lead_hours",
    "p_free", "free_members", "p_wethr", "wethr_center", "wethr_sigma",
]
RESULT_FIELDS = ["event_slug", "bucket", "won", "settled_utc"]


# --------------------------------------------------------------------- utils
def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def log(msg):
    print(f"[{dt.datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_JSON.exists():
        try:
            cfg.update(json.loads(CONFIG_JSON.read_text(encoding="utf-8")))
        except Exception as e:  # noqa: BLE001
            log(f"config.json unreadable ({e}); using defaults")
    else:
        CONFIG_JSON.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")
    return cfg


def load_wethr_key():
    import os
    key = os.environ.get("WETHR_API_KEY", "").strip()
    if not key and KEY_FILE.exists():
        text = KEY_FILE.read_text(encoding="utf-8-sig").strip()
        key = text.splitlines()[0].strip() if text else ""
    if key and "PASTE" in key.upper():
        key = ""
    return key or None


def get_json(url, params=None, headers=None, retries=3, timeout=30):
    import gzip
    import zlib
    if params:
        url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    h = {"User-Agent": "weather-paper-tracker/1.1 (personal research)",
         "Accept": "application/json, */*;q=0.8",
         # Python's default is "identity", which some APIs answer with 406 Not Acceptable.
         "Accept-Encoding": "gzip, deflate"}
    if headers:
        h.update(headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read()
                enc = (r.headers.get("Content-Encoding") or "").lower()
                if enc == "gzip" or body[:2] == b"\x1f\x8b":
                    body = gzip.decompress(body)
                elif enc == "deflate":
                    try:
                        body = zlib.decompress(body)
                    except zlib.error:
                        body = zlib.decompress(body, -zlib.MAX_WBITS)
                return json.loads(body.decode("utf-8"))
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 406 and "Accept" in h:
                h = {k: v for k, v in h.items() if k != "Accept"}  # retry without content negotiation
                continue
            if e.code in (400, 401, 403, 404):
                break
            wait = int(e.headers.get("Retry-After", "0") or 0) or 2 * (attempt + 1)
            time.sleep(min(wait, 30))
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"GET failed: {url.split('?')[0]} ({last_err})")


def cmd_check():
    """Quick connection check of every data source the tracker uses."""
    tests = [
        ("Polymarket markets", f"{GAMMA}/events", {"tag_slug": "daily-temperature", "closed": "false", "limit": 1}),
        ("Polymarket prices", "https://data-api.polymarket.com/v2/prices-history", {"token_id": "1", "as_of": 1797000000}),
        ("Polymarket order book", "https://clob.polymarket.com/time", None),
        ("Open-Meteo forecasts", ENSEMBLE, {"latitude": 41.98, "longitude": -87.9, "hourly": "temperature_2m",
                                           "models": "gfs025", "forecast_days": 1}),
        ("Open-Meteo places", "https://geocoding-api.open-meteo.com/v1/search", {"name": "KORD", "count": 1}),
        ("Airport readings (aviationweather.gov)", "https://aviationweather.gov/api/data/metar",
         {"ids": "KORD", "format": "json", "hours": 2}),
    ]
    ok = True
    for name, url, params in tests:
        try:
            get_json(url, params, retries=1)
            print(f"  OK    {name}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"  FAIL  {name}: {e}")
    print("All connections OK." if ok else "Some connections failed - see above.")


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bucket_prob(lo, hi, center, sigma):
    """P(lo <= X < hi) for X ~ Normal(center, sigma)."""
    a = 0.0 if lo == -math.inf else norm_cdf((lo - center) / sigma)
    b = 1.0 if hi == math.inf else norm_cdf((hi - center) / sigma)
    return max(0.0, b - a)


def fnum(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def append_csv(path, fields, rows):
    if not rows:
        return
    DATA.mkdir(exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        if new:
            w.writeheader()
        w.writerows(rows)


# ------------------------------------------------------------ market parsing
MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july", "august",
     "september", "october", "november", "december"], 1)}

TITLE_RE = re.compile(r"^Highest temperature in (.+?) on ([A-Za-z]+) (\d{1,2})\??$")


def parse_bucket(label):
    """Market label -> (lo, hi) in the continuous temperature the market rounds.

    The market rounds the reading to a whole degree (halves round up), so
    "16C" covers [15.5, 16.5), "46F to 47F" covers [45.5, 47.5)."""
    s = label.replace("\u00b0", "").replace("º", "").strip()
    m = re.fullmatch(r"(-?\d+)\s*[CF] or (below|lower|less)", s, re.I)
    if m:
        return -math.inf, int(m.group(1)) + 0.5
    m = re.fullmatch(r"(-?\d+)\s*[CF] or (higher|above|more)", s, re.I)
    if m:
        return int(m.group(1)) - 0.5, math.inf
    m = re.fullmatch(r"(-?\d+)\s*[CF]?\s*(?:to|-)\s*(-?\d+)\s*[CF]", s, re.I)
    if m:
        return int(m.group(1)) - 0.5, int(m.group(2)) + 0.5
    m = re.fullmatch(r"(-?\d+)\s*[CF]", s, re.I)
    if m:
        n = int(m.group(1))
        return n - 0.5, n + 0.5
    return None


def first_token(v):
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return None
    return str(v[0]) if v else None


def find_station(event):
    texts = [event.get("resolutionSource") or "", event.get("description") or ""]
    for mk in event.get("markets") or []:
        texts.append(mk.get("resolutionSource") or "")
    blob = " ".join(texts)
    m = re.search(r"ids=([A-Z0-9]{4})\b", blob)
    if m:
        return m.group(1)
    m = re.search(r"\(([A-Z]{4})\)", blob)
    if m:
        return m.group(1)
    if "Hong Kong Observatory" in blob:
        return "VHKO"
    return None


def parse_event(event):
    """Return a dict describing a highest-temperature event, or None."""
    m = TITLE_RE.match((event.get("title") or "").strip())
    if not m:
        return None
    city, month, day = m.group(1), m.group(2).lower(), int(m.group(3))
    if month not in MONTHS:
        return None
    end = (event.get("endDate") or "")[:10]
    try:
        year = int(end[:4]) if end else dt.date.today().year
        date = dt.date(year, MONTHS[month], day)
        if end:  # guard against a year rollover between title and endDate
            e = dt.date.fromisoformat(end)
            if (date - e).days > 180:
                date = date.replace(year=year - 1)
            elif (e - date).days > 180:
                date = date.replace(year=year + 1)
    except ValueError:
        return None
    station = find_station(event)
    buckets = []
    unit = None
    for mk in event.get("markets") or []:
        label = (mk.get("groupItemTitle") or "").strip()
        rng = parse_bucket(label)
        if not rng:
            continue
        if unit is None:
            unit = "F" if re.search(r"\d\s*°?\s*F\b", label) else "C"
        outcomes = mk.get("outcomePrices")
        if isinstance(outcomes, str):
            try:
                outcomes = json.loads(outcomes)
            except ValueError:
                outcomes = None
        buckets.append({
            "label": label, "lo": rng[0], "hi": rng[1],
            "bid": fnum(mk.get("bestBid")), "ask": fnum(mk.get("bestAsk")),
            "last": fnum(mk.get("lastTradePrice")),
            "closed": bool(mk.get("closed")),
            "yes_price": fnum(outcomes[0]) if outcomes else None,
            "token_yes": first_token(mk.get("clobTokenIds")),
        })
    if not buckets:
        return None
    return {"slug": event.get("slug"), "city": city, "date": date,
            "station": station, "unit": unit or "C", "buckets": buckets,
            "closed": bool(event.get("closed"))}


def fetch_open_events():
    since = (utcnow() - dt.timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
    out, offset = [], 0
    while offset < 5000:
        params = {"tag_slug": "daily-temperature", "closed": "false",
                  "limit": 100, "offset": offset, "end_date_min": since}
        try:
            batch = get_json(f"{GAMMA}/events", params)
        except RuntimeError:
            params.pop("end_date_min")
            batch = get_json(f"{GAMMA}/events", params)
        if not batch:
            break
        out.extend(batch)
        offset += len(batch)
        if len(batch) < 100:
            break
    return out


# ----------------------------------------------------------------- forecasts
def station_coords(code, cache):
    if code in cache:
        return cache[code]
    if code in SPECIAL_STATIONS:
        cache[code] = SPECIAL_STATIONS[code]
        return cache[code]
    try:
        info = get_json(AWC_STATION, {"ids": code, "format": "json"})
        if info:
            cache[code] = {"lat": float(info[0]["lat"]), "lon": float(info[0]["lon"]),
                           "name": info[0].get("site", code)}
            return cache[code]
    except Exception:  # noqa: BLE001
        pass
    try:  # fallback: Open-Meteo's place search knows airports by ICAO code
        j = get_json("https://geocoding-api.open-meteo.com/v1/search", {"name": code, "count": 5})
        for r in j.get("results") or []:
            if r.get("feature_code") == "AIRP":
                cache[code] = {"lat": r["latitude"], "lon": r["longitude"], "name": r.get("name", code)}
                return cache[code]
    except Exception as e:  # noqa: BLE001
        log(f"  no coordinates for {code}: {e}")
    return None


def free_forecast(lat, lon, unit, cfg):
    """Fetch ensemble members once per station. Returns (by_date, utc_offset_s).

    by_date maps 'YYYY-MM-DD' (station local) -> list of member daily highs,
    using hourly values, which is how routine hourly METARs see the day."""
    j = get_json(ENSEMBLE, {
        "latitude": lat, "longitude": lon, "hourly": "temperature_2m",
        "models": cfg["ensemble_models"], "timezone": "auto", "forecast_days": 5,
        "temperature_unit": "fahrenheit" if unit == "F" else "celsius",
    })
    hourly = j.get("hourly", {})
    times = hourly.get("time", [])
    days = sorted({t[:10] for t in times})
    by_date = {}
    for d in days:
        idx = [i for i, t in enumerate(times) if t.startswith(d)]
        highs = []
        for k, series in hourly.items():
            if not k.startswith("temperature_2m"):
                continue
            vals = [series[i] for i in idx if i < len(series) and series[i] is not None]
            if len(vals) >= 20:  # need (nearly) the whole day
                highs.append(max(vals))
        if highs:
            by_date[d] = highs
    return by_date, int(j.get("utc_offset_seconds", 0))


def free_probs(buckets, highs, unit, sigma_c):
    s = sigma_c * (1.8 if unit == "F" else 1.0)
    out = []
    for b in buckets:
        p = sum(bucket_prob(b["lo"], b["hi"], h, s) for h in highs) / len(highs)
        out.append(p)
    return normalise(out)


def normalise(ps):
    tot = sum(ps)
    return [p / tot for p in ps] if tot > 0 else ps


class Wethr:
    def __init__(self, key, cfg):
        self.key, self.cfg, self.calls = key, cfg, 0

    def _get(self, path, params, cache=False):
        self.calls += 1
        url = f"{WETHR}/{path}"
        headers = {"X-API-Key": self.key}
        if cache:
            import hashlib
            k = hashlib.sha1((url + json.dumps(params, sort_keys=True)).encode()).hexdigest()
            if (CACHE_DIR / f"{k}.json").exists():
                self.calls -= 1
                return cached_get(url, params, headers)
            time.sleep(self.cfg["wethr_pause_s"])
            return cached_get(url, params, headers)
        time.sleep(self.cfg["wethr_pause_s"])
        return get_json(url, params, headers=headers)

    @staticmethod
    def _spread(rows, u, utc_offset_s):
        """Per local day: the highest p10 / p90 / median of WETHR-H hourly rows."""
        if isinstance(rows, dict):
            rows = rows.get("data") or rows.get("forecasts") or []
        per_day = {}
        for r in rows or []:
            p10, p90, med = (r.get(f"temperature_p10_{u}"), r.get(f"temperature_p90_{u}"),
                             r.get(f"temperature_{u}"))
            if p10 is None or p90 is None or med is None:
                continue
            vt = dt.datetime.fromisoformat(str(r["valid_time"]).replace("Z", "").replace(" ", "T"))
            local = (vt + dt.timedelta(seconds=utc_offset_s)).date().isoformat()
            agg = per_day.setdefault(local, {"p10": -1e9, "p90": -1e9, "med": -1e9, "n": 0})
            agg["p10"] = max(agg["p10"], float(p10))
            agg["p90"] = max(agg["p90"], float(p90))
            agg["med"] = max(agg["med"], float(med))
            agg["n"] += 1
        return {d: a for d, a in per_day.items() if a["n"] >= 20}

    def _combine(self, center, a, unit):
        floor = self.cfg["wethr_min_sigma_c"] * (1.8 if unit == "F" else 1.0)
        sigma = max(floor, (a["p90"] - a["p10"]) / 2.5631) if a else floor * 1.5
        if center is None and a:
            center = a["med"]
        return None if center is None else (center, sigma)

    def station(self, code, unit, utc_offset_s):
        """Latest forecasts. Returns {date: (center, sigma)}."""
        u = "f" if unit == "F" else "c"
        centers, spread = {}, {}
        try:
            d = self._get("wethr_d.php", {"station_code": code})
            for day in d.get("days", []):
                t = (day.get("high") or {}).get(f"temperature_{u}")
                if t is not None:
                    centers[day["date"]] = float(t)
        except Exception as e:  # noqa: BLE001
            log(f"  Wethr-D unavailable for {code}: {e}")
        try:
            spread = self._spread(self._get("forecasts.php", {
                "location_name": code, "model": "WETHR-H", "run": "latest"}), u, utc_offset_s)
        except Exception as e:  # noqa: BLE001
            log(f"  WETHR-H unavailable for {code}: {e}")
        out = {}
        for day in set(centers) | set(spread):
            r = self._combine(centers.get(day), spread.get(day), unit)
            if r:
                out[day] = r
        return out

    def as_of(self, code, unit, date, t_utc, utc_offset_s):
        """Forecast for `date` as it stood at t_utc (for backtests)."""
        u = "f" if unit == "F" else "c"
        cutoff = t_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        center = None
        d = self._get("wethr_d.php", {"station_code": code, "date": date, "issues": "all"}, cache=True)
        for it in d.get("issues") or []:
            iss = (it.get("issued_utc") or "").replace(" ", "T")
            t = (it.get("high") or {}).get(f"temperature_{u}")
            if iss and iss[:19] <= cutoff[:19] and t is not None:
                center = float(t)  # issues come oldest first; keep the last one before cutoff
        a = None
        if self.cfg.get("backtest_wethr_spread", True):
            # The run issued for the hour before the decision time (runs land ~10 min after).
            run = (t_utc.replace(minute=0, second=0) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:00:00Z")
            try:
                a = self._spread(self._get("forecasts.php", {
                    "location_name": code, "model": "WETHR-H", "run": run}, cache=True),
                    u, utc_offset_s).get(date)
            except Exception:  # noqa: BLE001
                a = None
        return self._combine(center, a, unit)


# ------------------------------------------------------------------ commands
def cmd_snapshot(cfg):
    DATA.mkdir(exist_ok=True)
    key = load_wethr_key()
    wethr = Wethr(key, cfg) if key else None
    if not wethr:
        log("No Wethr key found (wethr_key.txt) - recording the free source only.")
    cache = json.loads(STATIONS_JSON.read_text(encoding="utf-8")) if STATIONS_JSON.exists() else {}

    log("Fetching open Polymarket temperature markets...")
    events = [e for e in (parse_event(x) for x in fetch_open_events()) if e]
    now = utcnow()
    snap_ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    by_station = {}
    coverage = []  # one entry per open event: what happened to it this run

    def cov(e, status, code=None):
        coverage.append({"city": e["city"], "station": code or e["station"] or "",
                         "date": e["date"].isoformat(), "unit": e["unit"], "status": status})

    for e in events:
        if e["closed"]:
            continue
        if not e["station"]:
            cov(e, "skipped: station not found in market rules")
            continue
        by_station.setdefault((e["station"], e["unit"]), []).append(e)
    log(f"{len(events)} highest-temperature events, {len(by_station)} stations")

    rows, skipped = [], 0
    for (code, unit), evs in sorted(by_station.items()):
        coords = station_coords(code, cache)
        free, offset = {}, None
        if coords:
            try:
                free, offset = free_forecast(coords["lat"], coords["lon"], unit, cfg)
            except Exception as e:  # noqa: BLE001
                log(f"  free forecast failed for {code}: {e}")
        if offset is None:
            # Rough offset from longitude if the free source failed.
            offset = int(round((coords["lon"] if coords else 0) / 15.0)) * 3600
        local_today = (now + dt.timedelta(seconds=offset)).date()
        wanted = []
        for e in evs:
            ahead = (e["date"] - local_today).days
            if ahead < 1:
                cov(e, "skipped: same day or past (by design)")
            elif ahead > cfg["days_ahead"]:
                cov(e, f"skipped: more than {cfg['days_ahead']} days ahead")
            else:
                wanted.append(e)
        if not wanted:
            continue
        wf = {}
        if wethr:
            try:
                wf = wethr.station(code, unit, offset)
            except Exception as e:  # noqa: BLE001
                log(f"  Wethr failed for {code}: {e}")
        for e in wanted:
            d = e["date"].isoformat()
            buckets = [b for b in e["buckets"] if not b["closed"]]
            if not buckets:
                continue
            highs = free.get(d)
            pf = free_probs(buckets, highs, unit, cfg["free_member_sigma_c"]) if highs else [None] * len(buckets)
            pw = [None] * len(buckets)
            wc = ws = None
            if d in wf:
                wc, ws = wf[d]
                pw = normalise([bucket_prob(b["lo"], b["hi"], wc, ws) for b in buckets])
            if not highs and wc is None:
                skipped += 1
                cov(e, "skipped: no forecast available", code)
                continue
            cov(e, "recorded: " + ("free" if highs else "")
                + (" + " if highs and wc is not None else "")
                + ("wethr" if wc is not None else ""), code)
            noon_utc = dt.datetime.combine(e["date"], dt.time(12)) - dt.timedelta(seconds=offset)
            lead = round((noon_utc - now).total_seconds() / 3600, 1)
            for b, p1, p2 in zip(buckets, pf, pw):
                rows.append({
                    "snapshot_utc": snap_ts, "event_slug": e["slug"], "city": e["city"],
                    "station": code, "date": d, "unit": unit, "bucket": b["label"],
                    "lo": b["lo"], "hi": b["hi"], "bid": b["bid"], "ask": b["ask"],
                    "last": b["last"], "lead_hours": lead,
                    "p_free": None if p1 is None else round(p1, 4),
                    "free_members": len(highs) if highs else 0,
                    "p_wethr": None if p2 is None else round(p2, 4),
                    "wethr_center": wc, "wethr_sigma": None if ws is None else round(ws, 2),
                })
        log(f"  {code}: {len(wanted)} day(s) recorded")

    STATIONS_JSON.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    COVERAGE_JSON.write_text(json.dumps({"snapshot_utc": snap_ts, "wethr_key": bool(wethr),
                                         "events": coverage}, indent=1), encoding="utf-8")
    append_csv(SNAP_CSV, SNAP_FIELDS, rows)
    log(f"Saved {len(rows)} bucket rows ({skipped} events had no forecast)"
        + (f"; {wethr.calls} Wethr calls" if wethr else ""))


def cmd_settle(cfg):
    snaps = read_csv(SNAP_CSV)
    done = {r["event_slug"] for r in read_csv(RESULTS_CSV)}
    today = utcnow().date()
    pending = sorted({r["event_slug"] for r in snaps
                      if r["event_slug"] not in done
                      and dt.date.fromisoformat(r["date"]) < today})
    log(f"{len(pending)} past events awaiting results")
    rows = []
    for slug in pending:
        try:
            evs = get_json(f"{GAMMA}/events", {"slug": slug})
        except Exception as e:  # noqa: BLE001
            log(f"  {slug}: {e}")
            continue
        if not evs:
            continue
        e = parse_event(evs[0])
        if not e:
            continue
        prices = [b["yes_price"] for b in e["buckets"]]
        if any(p is None for p in prices) or not all(b["closed"] for b in e["buckets"]):
            continue  # not resolved yet
        winners = [b for b in e["buckets"] if b["yes_price"] >= 0.99]
        if len(winners) != 1:
            continue  # disputed / not final
        ts = utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        for b in e["buckets"]:
            rows.append({"event_slug": slug, "bucket": b["label"],
                         "won": 1 if b is winners[0] else 0, "settled_utc": ts})
        log(f"  {slug}: {winners[0]['label']}")
    append_csv(RESULTS_CSV, RESULT_FIELDS, rows)




# ------------------------------------------------------------------ backtest
DATA_API = "https://data-api.polymarket.com"
PREV_RUNS = "https://previous-runs-api.open-meteo.com/v1/forecast"


def cached_get(url, params=None, headers=None):
    """GET with an on-disk cache, so a backtest can be re-run cheaply."""
    import hashlib
    key = hashlib.sha1((url + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest()
    path = CACHE_DIR / f"{key}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    j = get_json(url, params, headers)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(j), encoding="utf-8")
    return j


def fetch_closed_events(days):
    since_dt = utcnow() - dt.timedelta(days=days + 2)
    since = since_dt.strftime("%Y-%m-%dT00:00:00Z")
    out, offset = [], 0
    while offset < 20000:
        batch = get_json(f"{GAMMA}/events", {
            "tag_slug": "daily-temperature", "closed": "true", "limit": 100,
            "offset": offset, "end_date_min": since, "order": "endDate", "ascending": "false"})
        if not batch:
            break
        out.extend(batch)
        offset += len(batch)
        ends = [b.get("endDate") or "" for b in batch]
        if len(batch) < 100 or (ends and max(ends) < since):
            break
    return out


def free_history(lat, lon, unit, start, end, cfg):
    """Past forecasts as they stood ~1 day ahead (Open-Meteo Previous Runs).
    Returns ({date: [model highs]}, utc_offset_s)."""
    params = {"latitude": lat, "longitude": lon, "hourly": "temperature_2m_previous_day1",
              "models": cfg["backtest_models"], "start_date": start, "end_date": end,
              "timezone": "auto",
              "temperature_unit": "fahrenheit" if unit == "F" else "celsius"}
    try:
        j = cached_get(PREV_RUNS, params)
    except RuntimeError:
        params.pop("models")
        j = cached_get(PREV_RUNS, params)
    hourly = j.get("hourly", {})
    times = hourly.get("time", [])
    by_date = {}
    for d in sorted({t[:10] for t in times}):
        idx = [i for i, t in enumerate(times) if t.startswith(d)]
        highs = []
        for k, series in hourly.items():
            if k.startswith("temperature_2m_previous_day1"):
                vals = [series[i] for i in idx if i < len(series) and series[i] is not None]
                if len(vals) >= 20:
                    highs.append(max(vals))
        if highs:
            by_date[d] = highs
    return by_date, int(j.get("utc_offset_seconds", 0))


def price_at(token, ts):
    """Polymarket's recorded price of a token at unix time ts (point-in-time read)."""
    if not token:
        return None
    j = cached_get(f"{DATA_API}/v2/prices-history", {"token_id": token, "as_of": ts})
    time.sleep(0.05)  # be polite to Polymarket's price API
    pts = j.get("data") or []
    return float(pts[-1]["price"]) if pts else None


def cmd_backtest(cfg, days):
    key = load_wethr_key()
    wethr = Wethr(key, cfg) if key else None
    cache = json.loads(STATIONS_JSON.read_text(encoding="utf-8")) if STATIONS_JSON.exists() else {}
    today = utcnow().date()
    log(f"Backtest over the last {days} days. Fetching resolved markets...")
    events = [e for e in (parse_event(x) for x in fetch_closed_events(days)) if e]
    events = [e for e in events if e["station"]
              and today - dt.timedelta(days=days) <= e["date"] < today - dt.timedelta(days=1)]
    by_station = {}
    for e in events:
        by_station.setdefault((e["station"], e["unit"]), []).append(e)
    log(f"{len(events)} resolved events at {len(by_station)} stations"
        + ("" if wethr else " (no Wethr key: free source only)"))
    prepared, wethr_p = [], {}
    for n, ((code, unit), evs) in enumerate(sorted(by_station.items()), 1):
        coords = station_coords(code, cache)
        if not coords:
            continue
        start = (min(e["date"] for e in evs) - dt.timedelta(days=1)).isoformat()
        end = max(e["date"] for e in evs).isoformat()
        try:
            free, offset = free_history_models(coords["lat"], coords["lon"], unit, start, end, cfg)
        except Exception as ex:  # noqa: BLE001
            log(f"  {code}: free history failed ({ex})")
            continue
        done = 0
        for e in sorted(evs, key=lambda x: x["date"]):
            d = e["date"].isoformat()
            if not free.get(d):
                continue
            t_local = dt.datetime.combine(e["date"] - dt.timedelta(days=1),
                                          dt.time(int(cfg["backtest_local_hour"])))
            t_utc = t_local - dt.timedelta(seconds=offset)
            ts = int(t_utc.replace(tzinfo=dt.timezone.utc).timestamp())
            buckets = []
            for b in e["buckets"]:
                try:
                    p = price_at(b["token_yes"], ts)
                except Exception:  # noqa: BLE001
                    p = None
                buckets.append({**b, "price": p, "won": (b["yes_price"] or 0) >= 0.99})
            prepared.append({"slug": e["slug"], "city": e["city"], "date": d, "station": code,
                             "unit": unit, "asof": ts, "buckets": buckets, "highs": free[d]})
            if wethr:
                try:
                    r = wethr.as_of(code, unit, d, t_utc, offset)
                    if r:
                        wethr_p[e["slug"]] = r
                except Exception as ex:  # noqa: BLE001
                    log(f"  {code} {d}: Wethr history failed ({ex})")
            done += 1
        log(f"  [{n}/{len(by_station)}] {code}: {done} days")
    snaps, results = build_backtest_rows(prepared, cfg)
    # add Wethr's probabilities where we have them
    by_slug = {}
    for r in snaps:
        by_slug.setdefault(r["event_slug"], []).append(r)
    for slug, (wc, ws) in wethr_p.items():
        rows = by_slug.get(slug, [])
        ps = normalise([bucket_prob(float(r["lo"]), float(r["hi"]), wc, ws) for r in rows])
        for r, p in zip(rows, ps):
            r["p_wethr"], r["wethr_center"], r["wethr_sigma"] = round(p, 4), wc, round(ws, 2)
    STATIONS_JSON.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    for path in (BT_SNAP_CSV, BT_RESULTS_CSV):
        if path.exists():
            path.unlink()
    append_csv(BT_SNAP_CSV, BT_FIELDS, snaps)
    append_csv(BT_RESULTS_CSV, RESULT_FIELDS, results)
    log(f"Backtest saved: {len({s['event_slug'] for s in snaps})} events, {len(snaps)} bucket rows"
        + (f"; {wethr.calls} Wethr calls" if wethr else ""))


def free_history_models(lat, lon, unit, start, end, cfg):
    """Like free_history, but returns {date: {model: high}}."""
    params = {"latitude": lat, "longitude": lon, "hourly": "temperature_2m_previous_day1",
              "models": cfg["backtest_models"], "start_date": start, "end_date": end,
              "timezone": "auto",
              "temperature_unit": "fahrenheit" if unit == "F" else "celsius"}
    j = cached_get(PREV_RUNS, params)
    hourly = j.get("hourly", {})
    times = hourly.get("time", [])
    out = {}
    for k, series in hourly.items():
        if not k.startswith("temperature_2m_previous_day1"):
            continue
        model = k.replace("temperature_2m_previous_day1", "").lstrip("_") or "default"
        byd = {}
        for t, v in zip(times, series):
            if v is not None:
                byd.setdefault(t[:10], []).append(v)
        for d, vals in byd.items():
            if len(vals) >= 20:
                out.setdefault(d, {})[model] = max(vals)
    return out, int(j.get("utc_offset_seconds", 0))


# --------------------------------------------- multi-model + bias correction
BT_FIELDS = SNAP_FIELDS + ["p_free_bc", "models", "model_mean", "bc_bias", "bc_sigma"]


def bucket_center(b):
    """Approximate observed high from the winning bucket (edge for open-ended ones)."""
    if b["lo"] == -math.inf:
        return b["hi"] - 0.5
    if b["hi"] == math.inf:
        return b["lo"] + 0.5
    return (b["lo"] + b["hi"]) / 2


def build_backtest_rows(events, cfg):
    """events: list of dicts with city, station, date, unit, slug, asof (unix), and
    buckets [{label, lo, hi, price, won}], highs {model: high}. Returns (snaps, results).

    Sources:
      free    - all free models as equal members, each widened by a fixed spread
      free_bc - the model mean, shifted by this station's average past error and
                with a spread equal to its past error spread. Uses ONLY days
                before the one being predicted (walk-forward, no peeking)."""
    hs = cfg["backtest_half_spread"]
    snaps, results = [], []
    history = {}  # station -> list of residuals (observed - model mean), in date order
    for e in sorted(events, key=lambda x: (x["date"], x["station"])):
        unit_k = 1.8 if e["unit"] == "F" else 1.0
        highs = list(e["highs"].values())
        if len(highs) < 3:
            continue
        winners = [b for b in e["buckets"] if b["won"]]
        if len(winners) != 1:
            continue
        priced = [b for b in e["buckets"] if b["price"] is not None]
        if len(priced) < len(e["buckets"]) / 2:
            continue
        mean = sum(highs) / len(highs)
        # free: models as members
        pf = free_probs(e["buckets"], highs, e["unit"], cfg["backtest_free_sigma_c"])
        # free_bc: walk-forward station bias + spread
        res = history.get(e["station"], [])
        n = len(res)
        prior_sigma = cfg["backtest_free_sigma_c"] * unit_k
        if n:
            bias = (sum(res) / n) * n / (n + 3)            # shrink toward 0 with few days
            var = sum((r - sum(res) / n) ** 2 for r in res) / n
            sigma = math.sqrt((n * var + 4 * prior_sigma ** 2) / (n + 4))
        else:
            bias, sigma = 0.0, prior_sigma
        sigma = max(sigma, cfg["wethr_min_sigma_c"] * unit_k)
        pbc = normalise([bucket_prob(b["lo"], b["hi"], mean + bias, sigma) for b in e["buckets"]])
        snap_ts = dt.datetime.fromtimestamp(e["asof"], dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        for b, p1, p2 in zip(e["buckets"], pf, pbc):
            p = b["price"]
            snaps.append({
                "snapshot_utc": snap_ts, "event_slug": e["slug"], "city": e["city"],
                "station": e["station"], "date": e["date"], "unit": e["unit"], "bucket": b["label"],
                "lo": b["lo"], "hi": b["hi"],
                "bid": None if p is None else round(max(0.0, p - hs), 4),
                "ask": None if p is None else round(min(1.0, p + hs), 4),
                "last": p, "lead_hours": round(36 - cfg["backtest_local_hour"], 1),
                "p_free": round(p1, 4), "free_members": len(highs), "p_wethr": None,
                "wethr_center": None, "wethr_sigma": None, "p_free_bc": round(p2, 4),
                "models": len(highs), "model_mean": round(mean, 2),
                "bc_bias": round(bias, 2), "bc_sigma": round(sigma, 2)})
            results.append({"event_slug": e["slug"], "bucket": b["label"],
                            "won": 1 if b["won"] else 0, "settled_utc": ""})
        # learn from this day only AFTER predicting it
        history.setdefault(e["station"], []).append(bucket_center(winners[0]) - mean)
    return snaps, results


def cmd_import_backtest(cfg, path):
    """Import a backtest data set gathered in the browser (JSON) and score it."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    events = []
    for e in raw["events"]:
        st = raw["stations"].get(e.get("station") or "", {})
        highs = (st.get("highs") or {}).get(e["date"], {})
        if not e.get("asof") or not highs:
            continue
        buckets = []
        for b in e["buckets"]:
            rng = parse_bucket(b["label"])
            if not rng:
                buckets = []
                break
            buckets.append({"label": b["label"], "lo": rng[0], "hi": rng[1],
                            "price": fnum(b.get("price")), "won": (fnum(b.get("yes")) or 0) >= 0.99})
        if buckets:
            events.append({**e, "buckets": buckets, "highs": highs})
    snaps, results = build_backtest_rows(events, cfg)
    for p in (BT_SNAP_CSV, BT_RESULTS_CSV):
        if p.exists():
            p.unlink()
    append_csv(BT_SNAP_CSV, BT_FIELDS, snaps)
    append_csv(BT_RESULTS_CSV, RESULT_FIELDS, results)
    log(f"Imported {len({s['event_slug'] for s in snaps})} events "
        f"({len(raw['events'])} in file), {len(snaps)} bucket rows")


# -------------------------------------------------------------------- scoring
def paper_trades(rows, src, threshold, cfg):
    """First qualifying entry per (event, bucket, side)."""
    trades, seen = [], set()
    cost = cfg["cost_per_contract"]
    for r in sorted(rows, key=lambda r: r["snapshot_utc"]):
        p = fnum(r.get(f"p_{src}"))
        bid, ask = fnum(r["bid"]), fnum(r["ask"])
        if p is None:
            continue
        won = int(r["won"])
        k = (r["event_slug"], r["bucket"])
        base = {"date": r["date"], "city": r["city"], "bucket": r["bucket"],
                "event_slug": r["event_slug"], "snapshot_utc": r["snapshot_utc"],
                "source": src, "threshold": threshold, "won": won}
        if (ask is not None and cfg["min_price"] <= ask <= cfg["max_price"]
                and p - ask >= threshold and (k, "YES") not in seen):
            seen.add((k, "YES"))
            trades.append({**base, "side": "YES", "price": ask, "model_p": round(p, 4),
                           "pnl": round(won - ask - cost, 4)})
        if (bid is not None and cfg["min_price"] <= 1 - bid <= cfg["max_price"]
                and bid - p >= threshold and (k, "NO") not in seen):
            seen.add((k, "NO"))
            trades.append({**base, "side": "NO", "price": round(1 - bid, 4),
                           "model_p": round(1 - p, 4),
                           "pnl": round((1 - won) - (1 - bid) - cost, 4)})
    return trades


def market_mid(r):
    bid, ask = fnum(r["bid"]), fnum(r["ask"])
    if bid is None or ask is None or ask - bid > 0.2:
        return fnum(r["last"])
    return (bid + ask) / 2


def brier(rows, getter):
    vals = [(getter(r) - int(r["won"])) ** 2 for r in rows if getter(r) is not None]
    return [round(sum(vals) / len(vals), 4), len(vals)] if vals else [None, 0]


ALL_SOURCES = ("free", "free_bc", "wethr")


def source_getter(src):
    return market_mid if src == "market" else (lambda r: fnum(r.get(f"p_{src}")))


def present_sources(snaps):
    return [s for s in ALL_SOURCES if any(fnum(r.get(f"p_{s}")) is not None for r in snaps)]


def compute_stats(snaps, results, cfg, coverage=None):
    res = {(r["event_slug"], r["bucket"]): r["won"] for r in results}
    rows = [{**r, "won": res[(r["event_slug"], r["bucket"])]}
            for r in snaps if (r["event_slug"], r["bucket"]) in res]
    sources = present_sources(snaps) or ["free"]
    GETTERS = {k: source_getter(k) for k in ["market"] + sources}
    common = [r for r in rows if all(g(r) is not None for g in GETTERS.values())]
    st = {"snapshot_rows": len(snaps), "settled_rows": len(rows),
          "settled_events": len({r["event_slug"] for r in rows}),
          "events_tracked": len({r["event_slug"] for r in snaps}),
          "cities": sorted({r["city"] for r in snaps}),
          "first_date": min((r["date"] for r in snaps), default=None),
          "last_date": max((r["date"] for r in snaps), default=None),
          "thresholds": cfg["edge_thresholds"], "cost": cfg["cost_per_contract"],
          "sources": sources}
    st["brier_all"] = {k: brier(rows, g) for k, g in GETTERS.items()}
    st["brier_common"] = {k: brier(common, g) for k, g in GETTERS.items()}

    st["summary"], st["cumulative"], st["by_city"], all_trades = [], {}, {}, []
    for src in sources:
        for t in cfg["edge_thresholds"]:
            tr = paper_trades(rows, src, t, cfg)
            all_trades += tr
            cost = sum(x["price"] + cfg["cost_per_contract"] for x in tr)
            pnl = sum(x["pnl"] for x in tr)
            st["summary"].append({
                "source": src, "threshold": t, "trades": len(tr),
                "win_rate": round(sum(x["pnl"] > 0 for x in tr) / len(tr), 4) if tr else None,
                "cost": round(cost, 2), "pnl": round(pnl, 2),
                "roi": round(pnl / cost, 4) if cost else None})
            daily = {}
            for x in tr:
                daily[x["date"]] = daily.get(x["date"], 0) + x["pnl"]
            run, series = 0.0, []
            for d in sorted(daily):
                run += daily[d]
                series.append([d, round(run, 2)])
            st["cumulative"][f"{src}|{t}"] = series
            for x in tr:
                p = x["price"]
                band = ("under 10c" if p < .10 else "10-30c" if p < .30 else
                        "30-60c" if p < .60 else "60c+")
                g = st.setdefault("by_band", {}).setdefault(f"{src}|{t}", {}).setdefault(
                    f"{x['side']} {band}", [0, 0.0, 0.0])
                g[0] += 1
                g[1] = round(g[1] + x["pnl"], 4)
                g[2] = round(g[2] + x["price"] + cfg["cost_per_contract"], 4)
            for x in tr:
                c = st["by_city"].setdefault(x["city"], {})
                v = c.setdefault(f"{src}|{t}", [0, 0.0])
                v[0] += 1
                v[1] = round(v[1] + x["pnl"], 4)

    edges = [0, .05, .15, .3, .5, .7, .9, 1.01]
    st["calibration"] = {}
    for src in ["market"] + sources:
        g, out = GETTERS[src], []
        for lo, hi in zip(edges, edges[1:]):
            grp = [r for r in rows if g(r) is not None and lo <= g(r) < hi]
            if grp:
                out.append({"lo": lo, "hi": min(hi, 1),
                            "avg": round(sum(g(r) for r in grp) / len(grp), 4),
                            "actual": round(sum(int(r["won"]) for r in grp) / len(grp), 4),
                            "n": len(grp)})
        st["calibration"][src] = out

    cov = {}
    for r in snaps:
        c = cov.setdefault(r["city"], {"city": r["city"], "station": r["station"],
                                        "unit": r["unit"], "events": set(), "free": 0,
                                        "wethr": 0, "rows": 0, "last": ""})
        c["events"].add(r["event_slug"])
        c["rows"] += 1
        c["free"] += fnum(r.get("p_free")) is not None
        c["wethr"] += fnum(r.get("p_wethr")) is not None
        c["last"] = max(c["last"], r["date"])
    st["coverage"] = sorted(({"city": c["city"], "station": c["station"], "unit": c["unit"],
                              "events": len(c["events"]), "last_date": c["last"],
                              "free_pct": round(c["free"] / c["rows"], 3),
                              "wethr_pct": round(c["wethr"] / c["rows"], 3)}
                             for c in cov.values()), key=lambda x: x["city"])
    if coverage:
        st["coverage_run"] = coverage

    # Current paper signals: the most recent snapshot's unsettled buckets.
    st["signals"] = []
    if snaps:
        latest = max(r["snapshot_utc"] for r in snaps)
        tmin = min(cfg["edge_thresholds"])
        for r in snaps:
            if r["snapshot_utc"] != latest or (r["event_slug"], r["bucket"]) in res:
                continue
            bid, ask = fnum(r["bid"]), fnum(r["ask"])
            for src in sources:
                p = fnum(r.get(f"p_{src}"))
                if p is None:
                    continue
                if ask is not None and cfg["min_price"] <= ask <= cfg["max_price"] and p - ask >= tmin:
                    st["signals"].append({"city": r["city"], "date": r["date"], "bucket": r["bucket"],
                                          "source": src, "side": "YES", "price": ask,
                                          "model_p": round(p, 3), "edge": round(p - ask, 3)})
                if bid is not None and cfg["min_price"] <= 1 - bid <= cfg["max_price"] and bid - p >= tmin:
                    st["signals"].append({"city": r["city"], "date": r["date"], "bucket": r["bucket"],
                                          "source": src, "side": "NO", "price": round(1 - bid, 3),
                                          "model_p": round(1 - p, 3), "edge": round(bid - p, 3)})
        st["signals"].sort(key=lambda s: -s["edge"])
        st["latest_snapshot"] = latest
    return st, all_trades


def text_report(name, st):
    L = [f"===== {name} =====",
         f"Events tracked: {st['events_tracked']}   settled: {st['settled_events']}   "
         f"cities: {len(st['cities'])}   dates: {st['first_date']} to {st['last_date']}"]
    if not st["settled_rows"]:
        L.append("No settled markets yet - results appear the day after each market's date.")
        return L
    L.append("\nAccuracy (Brier score, lower is better; beat the market's own prices):")
    for k in ["market"] + st["sources"]:
        b, n = st["brier_common"][k]
        b2, n2 = st["brier_all"][k]
        L.append(f"  {k:<8} same rows: {b if b is not None else 'n/a':<7} (n={n})   "
                 f"all its rows: {b2 if b2 is not None else 'n/a'} (n={n2})")
    L.append(f"\nPaper trading (1 contract per signal, {st['cost']:.2f} cost per contract):")
    L.append(f"  {'source':<6} {'edge>=':>6} {'trades':>7} {'win%':>6} {'cost':>9} {'P&L':>9} {'ROI':>7}")
    for s in st["summary"]:
        if not s["trades"]:
            L.append(f"  {s['source']:<6} {s['threshold']:>6.2f} {0:>7}")
            continue
        L.append(f"  {s['source']:<6} {s['threshold']:>6.2f} {s['trades']:>7} "
                 f"{100*s['win_rate']:>5.0f}% {s['cost']:>9.2f} {s['pnl']:>+9.2f} "
                 f"{100*s['roi']:>+6.1f}%")
    L.append("\nCalibration (forecast vs how often it happened):")
    for src in ["market"] + st["sources"]:
        for c in st["calibration"][src]:
            L.append(f"  {src:<7} {c['lo']:>4.0%}-{c['hi']:<4.0%} avg {c['avg']:5.1%}  "
                     f"actual {c['actual']:5.1%}  (n={c['n']})")
    return L


def cmd_report(cfg):
    coverage = (json.loads(COVERAGE_JSON.read_text(encoding="utf-8"))
                if COVERAGE_JSON.exists() else None)
    live, live_trades = compute_stats(read_csv(SNAP_CSV), read_csv(RESULTS_CSV), cfg, coverage)
    bt = bt_trades = None
    if BT_SNAP_CSV.exists():
        bt, bt_trades = compute_stats(read_csv(BT_SNAP_CSV), read_csv(BT_RESULTS_CSV), cfg)
    lines = [f"Weather tracker report - {dt.datetime.now():%Y-%m-%d %H:%M}", ""]
    lines += text_report("LIVE (forward paper trading)", live)
    if bt:
        lines += [""] + text_report("BACKTEST (past markets)", bt)
    lines += ["", "Read this with care: weeks of data across many cities before trusting any edge.",
              f"Dashboard: {DASHBOARD_HTML}"]
    DATA.mkdir(exist_ok=True)
    REPORT_TXT.write_text("\n".join(lines), encoding="utf-8")
    trades = [dict(x, mode="live") for x in live_trades] + [dict(x, mode="backtest") for x in (bt_trades or [])]
    with open(TRADES_CSV, "w", newline="", encoding="utf-8") as f:
        if trades:
            w = csv.DictWriter(f, fieldnames=list(trades[0].keys()))
            w.writeheader()
            w.writerows(trades)
    paper_st = None
    try:
        import paper  # live paper rules (optional)
        if paper.ENTRIES_CSV.exists():
            paper_st = paper.paper_stats()
            lines += paper.text_lines(paper_st)
            REPORT_TXT.write_text("\n".join(lines), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log(f"paper stats unavailable: {e}")
    write_dashboard({"generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
                     "live": live, "backtest": bt, "config": cfg, "paper": paper_st})
    print("\n".join(lines))


def write_dashboard(payload):
    tpl = (HERE / "dashboard_template.html").read_text(encoding="utf-8")
    data = json.dumps(payload).replace("</", "<\\/")
    DASHBOARD_HTML.write_text(tpl.replace("/*__DATA__*/null", data), encoding="utf-8")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    args = sys.argv[1:] or ["all"]
    cmd = args[0]
    cfg = load_config()
    if cmd in ("snapshot", "all"):
        cmd_snapshot(cfg)
    if cmd in ("settle", "all"):
        cmd_settle(cfg)
    if cmd == "backtest":
        days = int(args[1]) if len(args) > 1 else int(cfg["backtest_days"])
        cmd_backtest(cfg, days)
    if cmd == "check":
        cmd_check()
    if cmd == "import-backtest":
        cmd_import_backtest(cfg, args[1])
    if cmd in ("report", "all", "backtest", "import-backtest"):
        cmd_report(cfg)
    if cmd not in ("snapshot", "settle", "report", "all", "backtest", "import-backtest", "check"):
        print(__doc__)


if __name__ == "__main__":
    main()
