#!/usr/bin/env python3
"""Photo-conditions forecast for Norfolk, MA: the next two sunrise/sunset shoots.

Weather comes from the NWS hourly grid (temperature, dewpoint, wind, rain,
visibility, total sky cover). Cloud by height (low/mid/high) comes from
Open-Meteo, a free no-key model API; if it is unreachable the script falls back
to total sky cover. Fog, frost, wind and snow are called out only when
there is a real chance.

Usage:
  python forecast.py                       # next two sunrise/sunset events from now
  python forecast.py --date 2026-11-29     # both events on that local date
  python forecast.py --sample colorful     # offline test (see SAMPLES)
  python forecast.py --now "2026-11-28 14:12"   # pretend it is this local time (testing)
  python forecast.py --ntfy TOPIC          # also push to ntfy.sh/TOPIC
  python forecast.py --ntfy TOPIC --min-score 60   # push only if headline >= 60
  python forecast.py --log log.csv         # append a row (date, summary, score, actual)

Stdlib only (Python 3.9+; on Windows `pip install tzdata`).
Set NWS_CONTACT to a contact string (NWS asks for one in the User-Agent).
All thresholds are first guesses: tune them against log.csv.
"""
import argparse, csv, json, math, os, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LAT, LON = 42.119, -71.325            # Norfolk, MA
TZ = ZoneInfo("America/New_York")
UTC = timezone.utc
FOG_CAUTION = 0.65   # placeholder: model grids rarely resolve fog, so scale fog scores down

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
def http_json(url, ua_extra=""):
    ua = "photo-conditions-personal (%s)" % os.environ.get("NWS_CONTACT", "no-contact-set")
    req = urllib.request.Request(url, headers={"User-Agent": ua + ua_extra,
                                               "Accept": "application/geo+json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def fetch_grid():
    pt = http_json("https://api.weather.gov/points/%s,%s" % (LAT, LON))
    return http_json(pt["properties"]["forecastGridData"])["properties"]


def fetch_layers():
    """{utc_hour: (low, mid, high)} cloud cover %, from Open-Meteo. {} on any failure."""
    try:
        q = urllib.parse.urlencode({
            "latitude": LAT, "longitude": LON, "timezone": "GMT", "forecast_days": 5,
            "hourly": "cloud_cover_low,cloud_cover_mid,cloud_cover_high"})
        h = http_json("https://api.open-meteo.com/v1/forecast?" + q)["hourly"]
        out = {}
        for t, lo, mi, hi in zip(h["time"], h["cloud_cover_low"], h["cloud_cover_mid"], h["cloud_cover_high"]):
            if None not in (lo, mi, hi):
                out[datetime.fromisoformat(t).replace(tzinfo=UTC)] = (lo, mi, hi)
        return out
    except Exception as e:
        print("(cloud layers unavailable: %s)" % e, file=sys.stderr)
        return {}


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
    def __init__(self, g, layers):
        def h(name): return hourly(g.get(name, {"values": []}))
        self.t = {k: c2f(v) for k, v in h("temperature").items() if v is not None}
        self.td = {k: c2f(v) for k, v in h("dewpoint").items() if v is not None}
        self.ws = {k: kmh2mph(v) for k, v in h("windSpeed").items() if v is not None}
        self.sky = {k: v for k, v in h("skyCover").items() if v is not None}
        self.pop = {k: v for k, v in h("probabilityOfPrecipitation").items() if v is not None}
        self.qpf = {k: v for k, v in h("quantitativePrecipitation").items() if v is not None}
        self.vis = {k: v for k, v in h("visibility").items() if v is not None}
        self.wx = h("weather")
        self.layers = layers


# ---------- sun + events ----------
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


def pick_events(now, date=None, count=2):
    """Next `count` sunrise/sunset events after now, or both events of `date`."""
    days = [date] if date else [now.date() + timedelta(days=i) for i in range(4)]
    ev = []
    for d in days:
        r, s = sun_times(d)
        ev += [("sunrise", r), ("sunset", s)]
    ev.sort(key=lambda e: e[1])
    if date:
        return ev
    return [e for e in ev if e[1] > now - timedelta(minutes=15)][:count]


def day_word(dt, now):
    d = (dt.date() - now.date()).days
    return "today" if d == 0 else "tomorrow" if d == 1 else dt.strftime("%a")


def hour_keys(start_local, count):
    base = start_local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    return [base + timedelta(hours=i) for i in range(count)]


def window_metrics(g, keys):
    def vals(d): return [d[k] for k in keys if k in d]
    def avg(x): return sum(x) / len(x) if x else None
    gaps = [g.t[k] - g.td[k] for k in keys if k in g.t and k in g.td]
    wx = [json.dumps(g.wx[k]).lower() for k in keys if k in g.wx]
    lay = [g.layers[k] for k in keys if k in g.layers]
    m = {"temp_min": min(vals(g.t), default=None), "temp_avg": avg(vals(g.t)),
         "gap": avg(gaps), "wind": avg(vals(g.ws)), "sky": avg(vals(g.sky)),
         "pop": max(vals(g.pop), default=0), "qpf": sum(vals(g.qpf)),
         "vis_min": (min(vals(g.vis)) / 1609.34) if vals(g.vis) else None,
         "low": avg([x[0] for x in lay]), "mid": avg([x[1] for x in lay]),
         "high": avg([x[2] for x in lay]),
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
    """Photo conditions around sunrise/sunset: (overall 0-100, drama 0-1, soft 0-1)."""
    soft = lin(m["sky"], 75, 35) * 0.75                    # overcast = soft forest light
    if m["low"] is not None:
        canvas = max(trap(m["high"], 5, 25, 75, 100), trap(m["mid"], 5, 25, 70, 95))
        block = lin(m["low"], 25, 75)                      # low cloud blocks the horizon
        drama = (0.3 + 0.7 * canvas) * (0.2 + 0.8 * block)
    else:
        drama = 0.25 + 0.75 * trap(m["sky"], 0, 35, 65, 100)
    quality = max(drama, soft)
    calm = lin(m["wind"], 6, 18)
    dry = lin(m["pop"], 30, 80)
    overall = (0.65 * quality + 0.35 * calm) * (0.4 + 0.6 * dry)
    return round(min(overall, 0.95) * 100), drama, soft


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
def sky_words(m):
    if m["low"] is not None:
        lo, mi, hi = m["low"], m["mid"], m["high"]
        if lo >= 70: return "Low cloud %d%%: sun likely blocked at the horizon" % lo
        if lo >= 30: return "Patchy low cloud (%d%%): horizon may be partly blocked" % lo
        if max(hi, mi) >= 25: return "Open horizon with high/mid cloud: good color odds"
        return "Clear sky: clean light, little color"
    sky = m["sky"]
    if sky < 15: return "Clear sky (%d%%): clean light, little color" % sky
    if sky < 30: return "Mostly clear (%d%%): a few clouds may catch color" % sky
    if sky <= 70: return "Broken cloud (%d%%): best odds for color" % sky
    if sky < 90: return "Mostly cloudy (%d%%): soft light, color unlikely" % sky
    return "Overcast (%d%%): flat, soft light, good for woods" % sky


def stars(score):
    n = max(1, min(5, round(score / 20)))
    return "*" * n + "-" * (5 - n)


def clock(dt): return dt.strftime("%I:%M").lstrip("0")


def event_block(name, when, now, m, score, drama, soft):
    precip = ("rain likely (%d%%)" % m["pop"] if m["pop"] >= 40
              else "slight rain chance" if m["pop"] >= 20 else "dry")
    woods = soft > drama       # score reflects forest light, not sky color
    lines = ["%s %s %s  %s %d%s" % (name.upper(), day_word(when, now), clock(when), stars(score), score,
                                   " (woods light)" if woods else ""),
             sky_words(m)]
    if m["low"] is not None:
        lines.append("Cloud low/mid/high: %d/%d/%d%%" % (m["low"], m["mid"], m["high"]))
    line = "%.0f mph wind, %.0fF, %s" % (m["wind"], m["temp_avg"], precip)
    if m["vis_min"] is not None and m["vis_min"] < 5:
        line += ", vis %.1f mi" % m["vis_min"]
    key = "soft" if woods else name
    return lines + [line, "Go: " + SPOTS[key][0], "Alt: " + SPOTS[key][1]]


def build(grid_json, layers, now, date=None, sample=None):
    g = Grid(grid_json, layers)
    events = pick_events(now, date)
    out, scored, mets = [], [], []
    if sample: out.append("*** SAMPLE DATA (%s): NOT A REAL FORECAST ***" % sample)
    out.append("Next shoots - Photo conditions (%s)" % now.strftime("%a %b %d").replace(" 0", " "))
    if not layers:
        out.append("(no cloud-by-height data; using total sky cover)")

    for name, when in events:
        m = window_metrics(g, hour_keys(when - timedelta(hours=1), 3))
        score, drama, soft = event_score(m)
        mets.append(m); scored.append((name, score))
        out += [""] + event_block(name, when, now, m, score, drama, soft)

    watches = []
    fog = 0
    sunrise = next(((n, w) for n, w in events if n == "sunrise"), None)
    if sunrise:
        rise = sunrise[1]
        fog_keys = hour_keys(rise - timedelta(hours=2), 4)       # ~2 h before to 1 h after
        mf = window_metrics(g, fog_keys)
        prior = [fog_keys[0] - timedelta(hours=i) for i in range(1, 25)]
        rain24 = sum(g.qpf[k] for k in prior if k in g.qpf) + mf["qpf"]
        fogs = fog_scores(mf, rain24)
        fog_type, fog = max(fogs.items(), key=lambda kv: kv[1])
        frost = frost_score(mf)
        if fog >= 25:
            level = "high" if fog >= 55 else "moderate" if fog >= 35 else "low"
            kind = "valley/radiation" if fog_type == "radiation" else "rain/woods"
            spots = SPOTS["fog_valley" if fog_type == "radiation" else "fog_woods"]
            watches.append("FOG WATCH (%s, %d): %s fog near %s sunrise. Gap %.1fF, wind %.0f mph. Try %s"
                           % (level, fog, kind, day_word(rise, now), mf["gap"], mf["wind"], spots[0]))
        if frost >= 25:
            watches.append("FROST WATCH (%d): low %.0fF, clear and calm. Try %s"
                           % (frost, mf["temp_min"], SPOTS["frost"][0]))
    wind = max(m["wind"] for m in mets)
    if wind >= 15: watches.append("WINDY: %.0f mph. Tripod shake, no reflections" % wind)
    if any(m["snow"] for m in mets): watches.append("SNOW in the forecast: check for fresh snow on branches")
    if watches:
        out += [""] + watches + ["", "Recheck: 10 p.m. METAR (KBOS/KPVD), 4:30 a.m. gap + wind"]

    headline = max([s for _, s in scored] + [fog])
    summary = " ".join("%s%d" % ("sr" if n == "sunrise" else "ss", s) for n, s in scored) + " fog%d" % fog
    return "\n".join(out), headline, summary, scored[0][1], events[0][1].date()


# ---------- sample data (offline test only) ----------
SAMPLES = {   # temp C, dew C, wind km/h, total sky %, pop %, rain mm/h evening, vis m, fog text, low/mid/high %
    "clear":    (3.0, -1.0, 8, 5, 0, 0.0, 16000, None, (0, 0, 5)),
    "colorful": (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),
    "blocked":  (6.0, 2.0, 10, 90, 10, 0.0, 16000, None, (90, 30, 20)),
    "wet":      (7.0, 6.5, 8, 100, 60, 1.0, 3000, None, (95, 80, 30)),
    "fog":      (4.5, 4.0, 5, 100, 20, 1.0, 400, "fog", (100, 50, 20)),
    "marginal": (3.0, 1.0, 8, 4, 0, 0.0, 14500, None, (0, 0, 4)),
    "nolayers": (3.0, 1.0, 8, 45, 0, 0.0, 14500, None, None),
}


def sample_data(now, kind):
    tc, dc, wk, sk, pp, rain, vis, fog, lay = SAMPLES[kind]
    start = datetime(now.year, now.month, now.day, tzinfo=TZ).astimezone(UTC) - timedelta(hours=30)
    hrs = [start + timedelta(hours=i) for i in range(130)]
    def series(fn):
        return {"values": [{"validTime": h.strftime("%Y-%m-%dT%H:%M:%S+00:00") + "/PT1H",
                            "value": fn(h)} for h in hrs]}
    grid = {"temperature": series(lambda d: tc), "dewpoint": series(lambda d: dc),
            "windSpeed": series(lambda d: wk), "skyCover": series(lambda d: sk),
            "probabilityOfPrecipitation": series(lambda d: pp),
            "quantitativePrecipitation": series(lambda d: rain if d.astimezone(TZ).hour >= 18 else 0.0),
            "visibility": series(lambda d: vis),
            "weather": series(lambda d: [{"weather": fog}] if fog else None)}
    return grid, ({h: lay for h in hrs} if lay else {})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", choices=sorted(SAMPLES), help="offline test scenario")
    ap.add_argument("--now", help='pretend local time, "YYYY-MM-DD HH:MM" (testing)')
    ap.add_argument("--ntfy"); ap.add_argument("--log")
    ap.add_argument("--min-score", type=int, default=0,
                    help="only push to ntfy if the headline score is at least this")
    ap.add_argument("--date", help="both events on this local date YYYY-MM-DD")
    a = ap.parse_args()

    now = datetime.strptime(a.now, "%Y-%m-%d %H:%M").replace(tzinfo=TZ) if a.now else datetime.now(TZ)
    date = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else None
    grid, layers = sample_data(now, a.sample) if a.sample else (fetch_grid(), fetch_layers())
    msg, headline, summary, first_score, first_date = build(grid, layers, now, date, a.sample)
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
            w.writerow([first_date.isoformat(), summary, first_score, ""])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("forecast failed: %s" % e, file=sys.stderr)
        sys.exit(1)
      
