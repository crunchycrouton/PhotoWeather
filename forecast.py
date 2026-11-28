#!/usr/bin/env python3
"""Night-before photo-conditions forecast for Norfolk, MA.

Pulls the NWS hourly grid, scores tomorrow 4-10 a.m. for several condition
types, and prints (and optionally pushes) a short alert.

Usage:
  python forecast.py                 # live NWS data
  python forecast.py --sample        # offline test with synthetic rain-fog data
  python forecast.py --ntfy TOPIC    # also push to ntfy.sh/TOPIC
  python forecast.py --log log.csv   # append date, best type, score

Stdlib only (needs Python 3.9+; on Windows `pip install tzdata`).
Set NWS_CONTACT to a contact string (NWS asks for one in the User-Agent).
"""
import argparse, csv, json, math, os, re, sys, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LAT, LON = 42.119, -71.325            # Norfolk, MA
TZ = ZoneInfo("America/New_York")
WINDOW = range(4, 10)                  # local hours 4:00 .. 9:59

SPOTS = {
    "radiation_fog": ["Rocky Narrows river trail (Sherborn)",
                      "Medfield Charles River Reservation meadows"],
    "rain_fog":      ["Rocky Woods (Medfield)", "Chase Woodlands (Dover)"],
    "frost":         ["Moose Hill fields (Sharon)",
                      "Borderland fields and stone walls (Easton/Sharon)"],
    "overcast_woods": ["Rocky Narrows hemlocks (Sherborn)",
                       "Chase Woodlands (Dover)"],
}
LABELS = {"radiation_fog": "RADIATION FOG (valleys)",
          "rain_fog": "RAIN FOG (woods)",
          "frost": "FROST",
          "overcast_woods": "OVERCAST FOREST LIGHT"}


# ---------- data ----------
def http_json(url):
    ua = "fog-forecast-personal (%s)" % os.environ.get("NWS_CONTACT", "no-contact-set")
    req = urllib.request.Request(url, headers={"User-Agent": ua,
                                               "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_grid():
    pt = http_json("https://api.weather.gov/points/%s,%s" % (LAT, LON))
    return http_json(pt["properties"]["forecastGridData"])["properties"]


def parse_duration(s):
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", s)
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=d, hours=h, minutes=mi)


def hourly(series):
    """Expand NWS validTime intervals to {utc_hour_datetime: value}."""
    out = {}
    for item in series.get("values", []):
        start_s, dur_s = item["validTime"].split("/")
        start = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
        for i in range(int(parse_duration(dur_s).total_seconds() // 3600)):
            out[(start + timedelta(hours=i)).astimezone(timezone.utc)] = item["value"]
    return out


# ---------- helpers ----------
def c2f(c): return c * 9 / 5 + 32
def kmh2mph(k): return k * 0.621371


def lin(x, good, bad):
    """1.0 at `good`, 0.0 at `bad`, linear between (works either direction)."""
    return max(0.0, min(1.0, (bad - x) / (bad - good)))


def geomean(parts):
    return 0.0 if any(p <= 0 for p in parts) else math.prod(parts) ** (1 / len(parts))


def sunrise_local(day, lat=LAT, lon=LON):
    """NOAA approximate sunrise for a local date -> aware datetime."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                   - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
           - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
           - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(dec))
                                - math.tan(la) * math.tan(dec)))
    mins = 720 - 4 * (lon + ha) - eq
    utc = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=mins)
    return utc.astimezone(TZ)


# ---------- features + scoring ----------
def features(grid, target):
    t = {k: c2f(v) for k, v in hourly(grid["temperature"]).items() if v is not None}
    td = {k: c2f(v) for k, v in hourly(grid["dewpoint"]).items() if v is not None}
    ws = {k: kmh2mph(v) for k, v in hourly(grid["windSpeed"]).items() if v is not None}
    sky = {k: v for k, v in hourly(grid["skyCover"]).items() if v is not None}
    pop = {k: v for k, v in hourly(grid["probabilityOfPrecipitation"]).items() if v is not None}
    qpf = {k: v for k, v in hourly(grid["quantitativePrecipitation"]).items() if v is not None}
    vis = {k: v for k, v in hourly(grid.get("visibility", {"values": []})).items() if v is not None}
    wx = hourly(grid.get("weather", {"values": []}))

    start = datetime(target.year, target.month, target.day, WINDOW[0], tzinfo=TZ).astimezone(timezone.utc)
    hrs = [start + timedelta(hours=i) for i in range(len(WINDOW))]
    prior = [start - timedelta(hours=i) for i in range(1, 25)]

    def vals(d, keys): return [d[k] for k in keys if k in d]
    def avg(x): return sum(x) / len(x) if x else None

    gaps = [t[k] - td[k] for k in hrs if k in t and k in td]
    f = {
        "temp_min_f": min(vals(t, hrs), default=None),
        "gap_f": avg(gaps),
        "wind_mph": avg(vals(ws, hrs)),
        "sky_pct": avg(vals(sky, hrs)),
        "pop_max": max(vals(pop, hrs), default=0),
        "qpf_window_mm": sum(vals(qpf, hrs)),
        "qpf_prior24_mm": sum(vals(qpf, prior)),
        "vis_min_mi": (min(vals(vis, hrs)) / 1609.34) if vals(vis, hrs) else None,
        "fog_in_fcst": any("fog" in json.dumps(wx[k]).lower() for k in hrs if k in wx),
    }
    missing = [k for k in ("gap_f", "wind_mph", "sky_pct") if f[k] is None]
    if missing:
        raise RuntimeError("grid has no data for target window: " + ", ".join(missing))
    return f


def score_all(f):
    gap, wind, sky = f["gap_f"], f["wind_mph"], f["sky_pct"]
    rain24 = f["qpf_prior24_mm"] + f["qpf_window_mm"]
    s = {
        "radiation_fog": geomean([lin(gap, 2, 6), lin(sky, 30, 70), lin(wind, 3, 8)]),
        "rain_fog": geomean([lin(rain24, 2.0, 0.0), lin(gap, 1.5, 5), lin(wind, 6, 14),
                             lin(f["qpf_window_mm"], 1.0, 4.0)]),
        "frost": geomean([lin(f["temp_min_f"], 30, 36), lin(sky, 30, 70),
                          lin(wind, 3, 8), lin(gap, 3, 7)]),
        "overcast_woods": geomean([lin(sky, 75, 35), lin(wind, 5, 12),
                                   lin(f["pop_max"], 20, 60),
                                   max(lin(gap, 4, 9), lin(rain24, 1.0, 0.0))]),
    }
    s = {k: v * 100 for k, v in s.items()}
    bonus = 0
    if f["fog_in_fcst"]: bonus += 20
    if f["vis_min_mi"] is not None and f["vis_min_mi"] < 1: bonus += 10
    for k in ("radiation_fog", "rain_fog"):
        if s[k] > 0: s[k] = min(100, s[k] + bonus)
    return {k: round(v) for k, v in s.items()}


def message(target, f, scores, sample):
    best = max(scores, key=scores.get)
    stars = "★" * round(scores[best] / 20) + "☆" * (5 - round(scores[best] / 20))
    sr = sunrise_local(target)
    others = " · ".join("%s %d" % (LABELS[k].split(" (")[0].title(), v)
                        for k, v in scores.items() if k != best)
    lines = []
    if sample: lines.append("*** SAMPLE DATA - NOT A REAL FORECAST ***")
    lines += ["%s %s - Sunrise %s" % (target.strftime("%a %b"), target.day, sr.strftime("%-I:%M")),
              ("Best bet: %s  %s %d/100" % (LABELS[best], stars, scores[best]))
              if scores[best] >= 35 else
              "Nothing strong (best: %s %d/100)" % (LABELS[best], scores[best]),
              "", "Why (4-10 a.m. avg)",
              "- Temp-dewpoint gap: %.1fF" % f["gap_f"],
              "- Wind: %.0f mph" % f["wind_mph"],
              "- Sky cover: %.0f%%" % f["sky_pct"],
              "- Rain prior 24h + window: %.1f mm" % (f["qpf_prior24_mm"] + f["qpf_window_mm"]),
              "- Low temp: %.0fF" % f["temp_min_f"]]
    if f["vis_min_mi"] is not None: lines.append("- Min forecast visibility: %.2f mi" % f["vis_min_mi"])
    if f["fog_in_fcst"]: lines.append("- NWS grid mentions fog")
    if scores[best] >= 35:
        lines += ["", "Go: " + SPOTS[best][0], "Backup: " + SPOTS[best][1]]
    lines += ["", "Other: " + others,
              "Recheck: 10 p.m. METAR (KBOS/KPVD), 4:30 a.m. gap + wind"]
    return "\n".join(lines)


# ---------- sample data (offline test only) ----------
def sample_grid(target):
    start = datetime(target.year, target.month, target.day, 0, tzinfo=TZ).astimezone(timezone.utc) - timedelta(hours=30)
    def series(fn, hours=72):
        return {"values": [{"validTime": (start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S+00:00") + "/PT1H",
                            "value": fn(start + timedelta(hours=i))} for i in range(hours)]}
    def lh(d): return d.astimezone(TZ)
    return {
        "temperature": series(lambda d: 4.5),
        "dewpoint": series(lambda d: 4.0),
        "windSpeed": series(lambda d: 5.0),
        "skyCover": series(lambda d: 100),
        "probabilityOfPrecipitation": series(lambda d: 20),
        "quantitativePrecipitation": series(lambda d: 1.0 if lh(d).day == target.day - 1 and lh(d).hour >= 18 else 0.0),
        "visibility": series(lambda d: 400),
        "weather": series(lambda d: [{"weather": "fog", "coverage": "areas"}]),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", action="store_true")
    ap.add_argument("--ntfy"); ap.add_argument("--log")
    ap.add_argument("--min-score", type=int, default=0,
                    help="only push to ntfy if the best score is at least this")
    ap.add_argument("--date", help="target date YYYY-MM-DD (default: tomorrow, local)")
    a = ap.parse_args()

    now = datetime.now(TZ)
    target = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else (now + timedelta(days=1)).date()
    grid = sample_grid(target) if a.sample else fetch_grid()
    f = features(grid, target)
    scores = score_all(f)
    msg = message(target, f, scores, a.sample)
    print(msg)

    if a.ntfy and max(scores.values()) >= a.min_score:
        urllib.request.urlopen(urllib.request.Request(
            "https://ntfy.sh/" + a.ntfy, data=msg.encode(), headers={"Title": "Photo conditions"}), timeout=30)
    if a.log and not a.sample:
        best = max(scores, key=scores.get)
        new = not os.path.exists(a.log)
        with open(a.log, "a", newline="") as fh:
            w = csv.writer(fh)
            if new: w.writerow(["date", "predicted", "score", "actual"])
            w.writerow([target.isoformat(), best, scores[best], ""])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("forecast failed: %s" % e, file=sys.stderr)
        sys.exit(1)
