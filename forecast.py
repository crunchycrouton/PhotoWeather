#!/usr/bin/env python3
"""Photo-conditions forecast for Norfolk, MA: sunrise + sunset, plus watches.

Pulls the NWS hourly grid and reports, for tomorrow's sunrise and sunset:
sky/light, wind, temperature, precipitation and visibility, with a 0-100 score.
Fog, frost, wind, and snow are only called out when there is a real chance.

Usage:
  python forecast.py                       # live NWS data, tomorrow
  python forecast.py --date 2026-11-29     # a specific local date
  python forecast.py --sample clear        # offline test (clear|broken|wet|fog|marginal)
  python forecast.py --ntfy TOPIC          # also push to ntfy.sh/TOPIC
  python forecast.py --ntfy TOPIC --min-score 60   # push only if headline >= 60
  python forecast.py --log log.csv         # append a row (date, summary, score, actual)

Stdlib only (Python 3.9+; on Windows `pip install tzdata`).
Set NWS_CONTACT to a contact string (NWS asks for one in the User-Agent).
All thresholds are first guesses: tune them against log.csv.
"""
import argparse, csv, json, math, os, re, sys, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LAT, LON = 42.119, -71.325            # Norfolk, MA
TZ = ZoneInfo("America/New_York")
UTC = timezone.utc
FOG_CAUTION = 0.65   # placeholder: the NWS grid rarely resolves fog, so scale fog scores down

SPOTS = {
    "fog_valley": ["Rocky Narrows river trail (Sherborn)",
                   "Medfield Charles River Reservation meadows"],
    "fog_woods":  ["Rocky Woods (Medfield)", "Chase Woodlands (Dover)"],
    "frost":      ["Moose Hill fields (Sharon)",
                   "Borderland fields and stone walls (Easton/Sharon)"],
    "soft":       ["Rocky Narrows hemlocks (Sherborn)", "Chase Woodlands (Dover)"],
    "sunrise":    ["Cedar Hill, Rocky Woods (Medfield)", "King Philip's Overlook (Sherborn)"],
    "sunset":     ["Noon Hill summit (Medfield)", "Moose Hill bluff (Sharon)"],
}


# ---------- data ----------
def http_json(url):
    ua = "photo-conditions-personal (%s)" % os.environ.get("NWS_CONTACT", "no-contact-set")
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
            out[(start + timedelta(hours=i)).astimezone(UTC)] = item["value"]
    return out


def c2f(c): return c * 9 / 5 + 32
def kmh2mph(k): return k * 0.621371


class Grid:
    def __init__(self, g):
        def h(name): return hourly(g.get(name, {"values": []}))
        self.t = {k: c2f(v) for k, v in h("temperature").items() if v is not None}
        self.td = {k: c2f(v) for k, v in h("dewpoint").items() if v is not None}
        self.ws = {k: kmh2mph(v) for k, v in h("windSpeed").items() if v is not None}
        self.sky = {k: v for k, v in h("skyCover").items() if v is not None}
        self.pop = {k: v for k, v in h("probabilityOfPrecipitation").items() if v is not None}
        self.qpf = {k: v for k, v in h("quantitativePrecipitation").items() if v is not None}
        self.vis = {k: v for k, v in h("visibility").items() if v is not None}
        self.wx = h("weather")


# ---------- sun + windows ----------
def sun_times(day, lat=LAT, lon=LON):
    """NOAA approximate sunrise/sunset for a local date -> (rise, set) aware datetimes."""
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
    base = datetime(day.year, day.month, day.day, tzinfo=UTC)
    rise = base + timedelta(minutes=720 - 4 * (lon + ha) - eq)
    sset = base + timedelta(minutes=720 - 4 * (lon - ha) - eq)
    return rise.astimezone(TZ), sset.astimezone(TZ)


def hour_keys(start_local, count):
    base = start_local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    return [base + timedelta(hours=i) for i in range(count)]


def window_metrics(g, keys):
    def vals(d): return [d[k] for k in keys if k in d]
    def avg(x): return sum(x) / len(x) if x else None
    gaps = [g.t[k] - g.td[k] for k in keys if k in g.t and k in g.td]
    wx = [json.dumps(g.wx[k]).lower() for k in keys if k in g.wx]
    m = {"temp_min": min(vals(g.t), default=None), "temp_avg": avg(vals(g.t)),
         "gap": avg(gaps), "wind": avg(vals(g.ws)), "sky": avg(vals(g.sky)),
         "pop": max(vals(g.pop), default=0), "qpf": sum(vals(g.qpf)),
         "vis_min": (min(vals(g.vis)) / 1609.34) if vals(g.vis) else None,
         "fog": any("fog" in s for s in wx), "snow": any("snow" in s for s in wx)}
    for need in ("temp_avg", "gap", "wind", "sky"):
        if m[need] is None:
            raise RuntimeError("grid has no %s data for the window starting %s"
                               % (need, keys[0].astimezone(TZ).strftime("%a %H:%M")))
    return m


# ---------- scoring ----------
def lin(x, good, bad):
    """1.0 at `good`, 0.0 at `bad`, linear between (works either direction)."""
    return max(0.0, min(1.0, (bad - x) / (bad - good)))


def geomean(parts):
    return 0.0 if any(p <= 0 for p in parts) else math.prod(parts) ** (1 / len(parts))


def trap(x, a, b, c, d):
    """0 at <=a, 1 between b and c, 0 at >=d."""
    if x <= a or x >= d: return 0.0
    if b <= x <= c: return 1.0
    return (x - a) / (b - a) if x < b else (d - x) / (d - c)


def event_score(m):
    """General photo conditions around sunrise/sunset: returns (overall, drama, soft)."""
    drama = 0.25 + 0.75 * trap(m["sky"], 0, 35, 65, 100)   # broken cloud = best color
    soft = lin(m["sky"], 75, 35) * 0.85                    # overcast = soft forest light
    quality = max(drama, soft)
    calm = lin(m["wind"], 6, 18)
    dry = lin(m["pop"], 30, 80)
    overall = (0.65 * quality + 0.35 * calm) * (0.4 + 0.6 * dry)
    return round(overall * 100), drama, soft


def fog_scores(m, rain24):
    rad = geomean([lin(m["gap"], 2, 6), lin(m["sky"], 30, 70), lin(m["wind"], 3, 8)])
    rain = geomean([lin(rain24, 2.0, 0.0), lin(m["gap"], 1.5, 5),
                    lin(m["wind"], 6, 14), lin(m["qpf"], 1.0, 4.0)])
    bonus = (0.20 if m["fog"] else 0) + (0.10 if m["vis_min"] is not None and m["vis_min"] < 1 else 0)
    out = {}
    for name, s in (("radiation", rad), ("rain", rain)):
        out[name] = round(min(1.0, s * FOG_CAUTION + (bonus if s > 0 else 0)) * 100)
    return out


def frost_score(m):
    return round(100 * geomean([lin(m["temp_min"], 30, 36), lin(m["sky"], 30, 70),
                                lin(m["wind"], 3, 8), lin(m["gap"], 3, 7)]))


# ---------- wording ----------
def sky_words(sky):
    if sky < 15: return "Clear sky (%d%%): clean light, little color" % sky
    if sky < 30: return "Mostly clear (%d%%): a few clouds may catch color" % sky
    if sky <= 70: return "Broken cloud (%d%%): best odds for color" % sky
    if sky < 90: return "Mostly cloudy (%d%%): soft light, color unlikely" % sky
    return "Overcast (%d%%): flat, soft light, good for woods" % sky


def stars(score):
    n = max(1, min(5, round(score / 20)))
    return "*" * n + "-" * (5 - n)


def clock(dt): return dt.strftime("%I:%M").lstrip("0")


def event_block(name, when, m, score, drama, soft):
    precip = ("rain likely (%d%%)" % m["pop"] if m["pop"] >= 40
              else "slight rain chance" if m["pop"] >= 20 else "dry")
    line2 = "%.0f mph wind, %.0fF, %s" % (m["wind"], m["temp_avg"], precip)
    if m["vis_min"] is not None and m["vis_min"] < 5:
        line2 += ", vis %.1f mi" % m["vis_min"]
    key = "soft" if soft > drama else name.lower()
    return ["%s %s  %s %d" % (name.upper(), clock(when), stars(score), score),
            sky_words(m["sky"]), line2, "Go: " + SPOTS[key][0], "Alt: " + SPOTS[key][1]]


def build(grid_json, target, sample=None):
    g = Grid(grid_json)
    rise, sset = sun_times(target)
    mr = window_metrics(g, hour_keys(rise - timedelta(hours=1), 3))
    ms = window_metrics(g, hour_keys(sset - timedelta(hours=1), 3))
    fog_keys = hour_keys(rise - timedelta(hours=2), 4)        # ~2 h before to 1 h after sunrise
    mf = window_metrics(g, fog_keys)
    prior = [fog_keys[0] - timedelta(hours=i) for i in range(1, 25)]
    rain24 = sum(g.qpf[k] for k in prior if k in g.qpf) + mf["qpf"]

    sr, sr_d, sr_s = event_score(mr)
    ss, ss_d, ss_s = event_score(ms)
    fogs = fog_scores(mf, rain24)
    fog_type, fog = max(fogs.items(), key=lambda kv: kv[1])
    frost = frost_score(mf)

    out = []
    if sample: out.append("*** SAMPLE DATA (%s): NOT A REAL FORECAST ***" % sample)
    out.append("%s %d - Photo conditions" % (target.strftime("%a %b"), target.day))
    out.append("Sunrise %s | Sunset %s" % (clock(rise), clock(sset)))
    out.append("")
    out += event_block("Sunrise", rise, mr, sr, sr_d, sr_s)
    out.append("")
    out += event_block("Sunset", sset, ms, ss, ss_d, ss_s)

    watches = []
    if fog >= 25:
        level = "high" if fog >= 55 else "moderate" if fog >= 35 else "low"
        kind = "valley/radiation" if fog_type == "radiation" else "rain/woods"
        spots = SPOTS["fog_valley" if fog_type == "radiation" else "fog_woods"]
        watches.append("FOG WATCH (%s, %d): %s fog near sunrise. Gap %.1fF, wind %.0f mph. Try %s"
                       % (level, fog, kind, mf["gap"], mf["wind"], spots[0]))
    if frost >= 25:
        watches.append("FROST WATCH (%d): low %.0fF, clear and calm. Try %s"
                       % (frost, mf["temp_min"], SPOTS["frost"][0]))
    if max(mr["wind"], ms["wind"]) >= 15:
        watches.append("WINDY: %.0f mph. Tripod shake, no reflections" % max(mr["wind"], ms["wind"]))
    if mr["snow"] or ms["snow"]:
        watches.append("SNOW in the forecast: check for fresh snow on branches")
    if watches:
        out += [""] + watches
        out += ["", "Recheck: 10 p.m. METAR (KBOS/KPVD), 4:30 a.m. gap + wind"]

    headline = max(sr, fog)
    summary = "sr%d ss%d fog%d" % (sr, ss, fog)
    return "\n".join(out), headline, summary, sr


# ---------- sample data (offline test only) ----------
SAMPLES = {   # temp C, dewpoint C, wind km/h, sky %, pop %, prior-evening rain mm, vis m, fog text
    "clear":    (3.0, -1.0, 8, 5, 0, 0.0, 16000, None),
    "broken":   (5.0, 1.0, 10, 50, 5, 0.0, 16000, None),
    "wet":      (7.0, 6.5, 8, 100, 60, 1.0, 3000, None),
    "fog":      (4.5, 4.0, 5, 100, 20, 1.0, 400, "fog"),
    "marginal": (3.0, 1.0, 8, 4, 0, 0.0, 14500, None),
}


def sample_grid(target, kind):
    tc, dc, wk, sk, pp, rain, vis, fog = SAMPLES[kind]
    start = datetime(target.year, target.month, target.day, tzinfo=TZ).astimezone(UTC) - timedelta(hours=30)
    def series(fn):
        return {"values": [{"validTime": (start + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%S+00:00") + "/PT1H",
                            "value": fn(start + timedelta(hours=i))} for i in range(72)]}
    return {"temperature": series(lambda d: tc), "dewpoint": series(lambda d: dc),
            "windSpeed": series(lambda d: wk), "skyCover": series(lambda d: sk),
            "probabilityOfPrecipitation": series(lambda d: pp),
            "quantitativePrecipitation": series(
                lambda d: rain if d.astimezone(TZ).day == target.day - 1 and d.astimezone(TZ).hour >= 18 else 0.0),
            "visibility": series(lambda d: vis),
            "weather": series(lambda d: [{"weather": fog}] if fog else None)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", choices=sorted(SAMPLES), help="offline test scenario")
    ap.add_argument("--ntfy"); ap.add_argument("--log")
    ap.add_argument("--min-score", type=int, default=0,
                    help="only push to ntfy if the headline score is at least this")
    ap.add_argument("--date", help="target date YYYY-MM-DD (default: tomorrow, local)")
    a = ap.parse_args()

    now = datetime.now(TZ)
    target = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else (now + timedelta(days=1)).date()
    grid = sample_grid(target, a.sample) if a.sample else fetch_grid()
    msg, headline, summary, sr = build(grid, target, a.sample)
    print(msg)

    if a.ntfy and headline >= a.min_score:
        urllib.request.urlopen(urllib.request.Request(
            "https://ntfy.sh/" + a.ntfy, data=msg.encode("utf-8"),
            headers={"Title": "Photo conditions"}), timeout=30)
    if a.log and not a.sample:
        new = not os.path.exists(a.log)
        with open(a.log, "a", newline="") as fh:       # same 4 columns as before
            w = csv.writer(fh)
            if new: w.writerow(["date", "predicted", "score", "actual"])
            w.writerow([target.isoformat(), summary, sr, ""])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("forecast failed: %s" % e, file=sys.stderr)
        sys.exit(1)
rid()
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
