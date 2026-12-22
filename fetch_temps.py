"""Downloads past airport weather reports (METARs) for every city the paper bot tracks,
Oct 20 - Dec 21 2026, from the Iowa Environmental Mesonet archive (free, public).
Saves data/temps.csv.gz: station, UTC time, temperature (tenths C), 6-hour max/min if reported.
Used only for research backtests. Reads public data; never trades."""
import csv, gzip, io, re, sys, time, urllib.parse, urllib.request
from pathlib import Path

STATIONS = """CYYZ EDDM EFHK EGLC EHAM EPWA FACT KATL KAUS KDAL KDEN KHOU KLAX KLGA KMIA KORD KSEA KSFO
LEMD LFPB LIMC LLBG LTAC LTFM MMMX MPMG NZWN OEJN OPKC RCSS RJTT RKPK RKSI RPLL SAEZ SBGR UUWW VILK
WMKK WSSS ZBAA ZGGG ZGSZ ZHHH ZSPD ZSQD ZUCK ZUUU KBOS KDCA KDFW KEWR KLAS KMDW KMSP KMSY KNYC KOKC
KPHL KPHX KSAN KSAT KSDF KTTN""".split()
URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
OUT = Path.home() / "Downloads" / "temps.csv.gz"   # saved to your Downloads folder


def tenths(sign, digits):
    return (-1 if sign == "1" else 1) * int(digits)


def get(sid):
    p = [("station", sid), ("data", "tmpf"), ("data", "metar"), ("year1", 2026), ("month1", 10), ("day1", 20),
         ("year2", 2026), ("month2", 12), ("day2", 22), ("tz", "Etc/UTC"), ("format", "onlycomma"),
         ("latlon", "no"), ("missing", "M"), ("trace", "T"), ("direct", "no"), ("report_type", 3), ("report_type", 4)]
    url = URL + "?" + urllib.parse.urlencode(p)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "weather-paper-research"})
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001  (e.g. Python missing SSL certificates on a Mac: fall back to curl)
        import subprocess
        out = subprocess.run(["curl", "-sS", "--max-time", "180", "-A", "weather-paper-research", url],
                             capture_output=True, check=True)
        return out.stdout.decode("utf-8", "replace")


def main():
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["station", "utc", "t10", "max6", "min6"])
    total = 0
    for n, st in enumerate(STATIONS, 1):
        ids = [st[1:], st] if (st.startswith("K") and len(st) == 4) else [st]
        rows = 0
        for sid in ids:
            for attempt in range(3):
                try:
                    text = get(sid)
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"  {st}: retry ({e})")
                    text = ""
                    time.sleep(5 * (attempt + 1))
            for line in text.splitlines()[1:]:
                parts = line.split(",", 3)
                if len(parts) < 4:
                    continue
                _, valid, tmpf, metar = parts
                tg = re.search(r"\bT([01])(\d{3})[01]\d{3}\b", metar)
                if tg:
                    t10 = tenths(tg.group(1), tg.group(2))
                elif tmpf not in ("M", ""):
                    t10 = round((float(tmpf) - 32) * 50 / 9)
                else:
                    continue
                rmk = metar.split(" RMK ", 1)[1] if " RMK " in metar else ""
                mx = re.search(r"(?:^|\s)1([01])(\d{3})(?=\s|$)", rmk)
                mn = re.search(r"(?:^|\s)2([01])(\d{3})(?=\s|$)", rmk)
                w.writerow([st, valid, t10, tenths(*mx.groups()) if mx else "", tenths(*mn.groups()) if mn else ""])
                rows += 1
            if rows > 100:
                break
        total += rows
        print(f"[{n}/{len(STATIONS)}] {st}: {rows} reports")
        time.sleep(1)
    with gzip.open(OUT, "wt", encoding="utf-8") as f:
        f.write(buf.getvalue())
    print(f"\nSaved {total} reports to {OUT} ({OUT.stat().st_size // 1024} KB). Done.")


if __name__ == "__main__":
    sys.exit(main())
