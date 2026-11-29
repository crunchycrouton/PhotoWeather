#!/usr/bin/env python3
"""Photo-conditions forecast for Norfolk, MA, in plain language (v5).

For the next two sunrise/sunset events it reports two separate things:
  the MOMENT (about half an hour either side of sunrise/sunset: color odds, horizon)
  the STRETCH (3 hours after sunrise / before sunset: the daytime light)
Each is broken into categories: light, clouds, wind (and what it does to leaves and
water), temperature and feels-like, rain, atmosphere (fog, mist, haze), ground.
Then: pressure pattern and transitions, watches (fog, frost, clearing storm, weather
change), live station observations, the NWS forecast discussion (verbatim excerpt),
and the exact times at the bottom.

Data (all free, no keys): NWS hourly grid, Open-Meteo (cloud layers, cloud along the
sun direction, pressure, upper winds, aerosols), NWS station observations, NWS forecast
discussion. Each piece fails on its own and the Data line says what was missing.

Usage:
  python forecast.py                       # next two sunrise/sunset events from now
  python forecast.py --date 2026-11-29     # both events on that local date
  python forecast.py --sample colorful     # offline test (see SAMPLES)
  python forecast.py --now "2026-11-28 14:12"   # pretend local time (testing)
  python forecast.py --ntfy TOPIC          # push the SHORT version to ntfy.sh/TOPIC
  python forecast.py --ntfy TOPIC --min-score 60   # push only if headline >= 60
  python forecast.py --log log.csv         # append a row

The full report prints to stdout; ntfy gets only the headline verdicts and watches.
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
PATH_W = {25: 0.25, 75: 0.45, 150: 0.30}   # km along the sun direction -> weight for low cloud
OBS_STATIONS = ["KOWD", "KMQE", "KBOS"]    # nearest first (Norwood, Blue Hill, Boston)
AFD_OFFICE = "BOX"                         # NWS Boston/Norton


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


def _gmt(t):
    return datetime.fromisoformat(t).replace(tzinfo=UTC)


def _om(params):
    q = dict(latitude=LAT, longitude=LON, timezone="GMT", forecast_days=5)
    q.update(params)
    return http_json("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q))["hourly"]


def fetch_layers():
    """{utc_hour: (low, mid, high)} cloud cover %, from Open-Meteo. {} on any failure."""
    try:
        h = _om({"hourly": "cloud_cover_low,cloud_cover_mid,cloud_cover_high"})
        out = {}
        for t, lo, mi, hi in zip(h["time"], h["cloud_cover_low"], h["cloud_cover_mid"], h["cloud_cover_high"]):
            if None not in (lo, mi, hi):
                out[_gmt(t)] = (lo, mi, hi)
        return out
    except Exception as e:
        print("(cloud layers unavailable: %s)" % e, file=sys.stderr)
        return {}


def fetch_extras():
    """Pressure and upper-level wind direction from Open-Meteo. {} on any failure."""
    try:
        h = _om({"hourly": "pressure_msl,wind_direction_300hPa,wind_direction_850hPa"})
        def col(name): return {_gmt(t): v for t, v in zip(h["time"], h[name]) if v is not None}
        return {"pmsl": col("pressure_msl"), "w300": col("wind_direction_300hPa"),
                "w850": col("wind_direction_850hPa")}
    except Exception as e:
        print("(pressure/upper-wind unavailable: %s)" % e, file=sys.stderr)
        return {}


def fetch_path(pts):
    """Low cloud at points along the sun direction -> {event_name: {km: {utc_hour: low%}}}."""
    try:
        q = urllib.parse.urlencode({
            "latitude": ",".join("%.3f" % p[2] for p in pts),
            "longitude": ",".join("%.3f" % p[3] for p in pts),
            "timezone": "GMT", "forecast_days": 5, "hourly": "cloud_cover_low"})
        data = http_json("https://api.open-meteo.com/v1/forecast?" + q)
        if isinstance(data, dict): data = [data]
        out = {}
        for p, d in zip(pts, data):
            h = d["hourly"]
            out.setdefault(p[0], {})[p[1]] = {_gmt(t): v for t, v in
                                              zip(h["time"], h["cloud_cover_low"]) if v is not None}
        return out
    except Exception as e:
        print("(horizon check unavailable: %s)" % e, file=sys.stderr)
        return {}


def fetch_aq():
    """{utc_hour: (aerosol optical depth, pm2.5)} from Open-Meteo air quality. {} on failure."""
    try:
        q = urllib.parse.urlencode({"latitude": LAT, "longitude": LON, "timezone": "GMT",
                                    "forecast_days": 4, "hourly": "aerosol_optical_depth,pm2_5"})
        h = http_json("https://air-quality-api.open-meteo.com/v1/air-quality?" + q)["hourly"]
        out = {}
        for t, a, p in zip(h["time"], h["aerosol_optical_depth"], h["pm2_5"]):
            if a is not None or p is not None:
                out[_gmt(t)] = (a, p)
        return out
    except Exception as e:
        print("(aerosols unavailable: %s)" % e, file=sys.stderr)
        return {}


def fetch_obs():
    """Latest observation from the nearest working station, or None."""
    for st in OBS_STATIONS:
        try:
            p = http_json("https://api.weather.gov/stations/%s/observations/latest" % st)["properties"]
            def v(name):
                x = p.get(name) or {}
                return x.get("value")
            if v("temperature") is None:
                continue
            clouds = []
            for c in p.get("cloudLayers") or []:
                base = (c.get("base") or {}).get("value")
                clouds.append("%s%s" % (c.get("amount", "?"),
                                        "" if base is None else " %d ft" % round(base * 3.28084, -2)))
            return {"station": st, "time": datetime.fromisoformat(p["timestamp"]).astimezone(TZ),
                    "temp": c2f(v("temperature")),
                    "dew": None if v("dewpoint") is None else c2f(v("dewpoint")),
                    "wind": None if v("windSpeed") is None else kmh2mph(v("windSpeed")),
                    "wdir": v("windDirection"),
                    "gust": None if v("windGust") is None else kmh2mph(v("windGust")),
                    "vis": None if v("visibility") is None else v("visibility") / 1609.34,
                    "press": None if v("barometricPressure") is None else v("barometricPressure") / 100,
                    "clouds": clouds, "text": p.get("textDescription") or ""}
        except Exception as e:
            print("(obs %s unavailable: %s)" % (st, e), file=sys.stderr)
    return None


def fetch_afd():
    """Latest NWS forecast discussion text (raw) or None."""
    try:
        lst = http_json("https://api.weather.gov/products/types/AFD/locations/%s" % AFD_OFFICE)
        items = lst.get("@graph") or []
        if not items:
            return None
        url = items[0].get("@id") or ("https://api.weather.gov/products/" + items[0]["id"])
        p = http_json(url)
        return {"text": p.get("productText", ""), "issued": p.get("issuanceTime", "")}
    except Exception as e:
        print("(forecast discussion unavailable: %s)" % e, file=sys.stderr)
        return None


def parse_duration(s):
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?", s)
    d, h, mi = (int(x) if x else 0 for x in m.groups())
    return timedelta(days=d, hours=h, minutes=mi)


def hourly(series, per_hour=False):
    """Expand NWS validTime intervals to {utc_hour: value}. per_hour splits interval totals
    (rain amounts) evenly across the hours of the interval."""
    out = {}
    for item in series.get("values", []):
        start_s, dur_s = item["validTime"].split("/")
        start = datetime.fromisoformat(start_s.replace("Z", "+00:00"))
        n = int(parse_duration(dur_s).total_seconds() // 3600)
        val = item["value"]
        if per_hour and val is not None and n > 0:
            val = val / n
        for i in range(n):
            out[(start + timedelta(hours=i)).astimezone(UTC)] = val
    return out


def c2f(c): return c * 9 / 5 + 32
def kmh2mph(k): return k * 0.621371


class Grid:
    def __init__(self, g, layers):
        def h(name, per_hour=False): return hourly(g.get(name, {"values": []}), per_hour)
        def clean(d, f=lambda v: v): return {k: f(v) for k, v in d.items() if v is not None}
        self.t = clean(h("temperature"), c2f)
        self.td = clean(h("dewpoint"), c2f)
        self.app = clean(h("apparentTemperature"), c2f)
        self.ws = clean(h("windSpeed"), kmh2mph)
        self.gust = clean(h("windGust"), kmh2mph)
        self.wd = clean(h("windDirection"))
        self.sky = clean(h("skyCover"))
        self.pop = clean(h("probabilityOfPrecipitation"))
        self.thunder = clean(h("probabilityOfThunder"))
        self.qpf = clean(h("quantitativePrecipitation", True))     # mm per hour
        self.vis = clean(h("visibility"))
        self.ceil = clean(h("ceilingHeight"), lambda v: v * 3.28084)   # feet
        self.wx = h("weather")
        self.layers = layers


# ---------- sun ----------
def _solar(g):
    eq = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                   - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    dec = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
           - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
           - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    return eq, dec


def sun_times(day, lat=LAT, lon=LON):
    """NOAA approximate sunrise/sunset for a local date -> (rise, set) aware datetimes."""
    n = day.timetuple().tm_yday
    eq, dec = _solar(2 * math.pi / 365 * (n - 1))
    la = math.radians(lat)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(la) * math.cos(dec))
                                - math.tan(la) * math.tan(dec)))
    base = datetime(day.year, day.month, day.day, tzinfo=UTC)
    rise = base + timedelta(minutes=720 - 4 * (lon + ha) - eq)
    sset = base + timedelta(minutes=720 - 4 * (lon - ha) - eq)
    return rise.astimezone(TZ), sset.astimezone(TZ)


def sun_pos(dt):
    """(elevation deg, azimuth deg from north) of the sun at Norfolk for an aware datetime."""
    u = dt.astimezone(UTC)
    frac = u.hour + u.minute / 60 + u.second / 3600
    eq, dec = _solar(2 * math.pi / 365 * (u.timetuple().tm_yday - 1 + (frac - 12) / 24))
    ha = math.radians((frac * 60 + eq + 4 * LON) / 4 - 180)
    la = math.radians(LAT)
    el = math.degrees(math.asin(math.sin(la) * math.sin(dec)
                                + math.cos(la) * math.cos(dec) * math.cos(ha)))
    az = (math.degrees(math.atan2(math.sin(ha), math.cos(ha) * math.sin(la)
                                  - math.tan(dec) * math.cos(la))) + 180) % 360
    return el, az


def crossing(day, elev, rising):
    """Local time the sun crosses `elev` degrees on `day` (rising in the morning, else setting)."""
    t0 = datetime(day.year, day.month, day.day, tzinfo=TZ).astimezone(UTC)
    pt = pe = None
    for i in range(0, 24 * 30 + 1):                       # 2-minute steps, done in UTC
        t = t0 + timedelta(minutes=2 * i)
        e = sun_pos(t)[0]
        if pe is not None and ((rising and pe < elev <= e) or (not rising and pe > elev >= e)):
            return (pt + timedelta(minutes=2 * (elev - pe) / (e - pe))).astimezone(TZ)
        pt, pe = t, e
    return None


def sun_marks(name, day):
    if name == "sunrise":
        return {"blue": crossing(day, -8, True), "glow": crossing(day, -4, True),
                "golden_end": crossing(day, 6, True), "clear": crossing(day, 12, True)}
    return {"golden": crossing(day, 6, False), "clear": crossing(day, 12, False),
            "after_end": crossing(day, -4, False), "blue_end": crossing(day, -8, False)}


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


def dest(lat, lon, bearing, km):
    d, b, la, lo = km / 6371.0, math.radians(bearing), math.radians(lat), math.radians(lon)
    la2 = math.asin(math.sin(la) * math.cos(d) + math.cos(la) * math.sin(d) * math.cos(b))
    lo2 = lo + math.atan2(math.sin(b) * math.sin(d) * math.cos(la),
                          math.cos(d) - math.sin(la) * math.sin(la2))
    return math.degrees(la2), (math.degrees(lo2) + 540) % 360 - 180


def path_points(events):
    """[(event_name, km, lat, lon)] along the sun's azimuth, one set per event type."""
    pts, seen = [], set()
    for name, when in events:
        if name in seen: continue
        seen.add(name)
        az = sun_pos(when)[1]
        for km in PATH_W:
            pts.append((name, km) + dest(LAT, LON, az, km))
    return pts


def compass(deg):
    names = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()
    return names[int((deg + 11.25) // 22.5) % 16]


# ---------- time helpers ----------
def day_word(dt, now):
    d = (dt.date() - now.date()).days
    return "today" if d == 0 else "tomorrow" if d == 1 else dt.strftime("%a")


def hour_keys(start_local, count):
    base = start_local.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    return [base + timedelta(hours=i) for i in range(count)]


def keys_between(a, b):
    """UTC hour keys for every clock hour overlapping [a, b]."""
    k0 = a.replace(minute=0, second=0, microsecond=0).astimezone(UTC)
    n = int((b.astimezone(UTC) - k0).total_seconds() // 3600) + 1
    return [k0 + timedelta(hours=i) for i in range(max(n, 1))]


def clock(dt): return dt.strftime("%I:%M").lstrip("0")
def clock_p(dt): return dt.strftime("%I:%M %p").lstrip("0")


def rng(a, b):
    """'6:51-9:51 AM' or '10:30 AM-1:30 PM'."""
    if a.strftime("%p") == b.strftime("%p"):
        return "%s-%s" % (clock(a), clock_p(b))
    return "%s-%s" % (clock_p(a), clock_p(b))


def clamp(x, lo=0.0, hi=1.0): return max(lo, min(hi, x))


# ---------- metrics ----------
def rel_humidity(t_f, td_f):
    tc, dc = (t_f - 32) * 5 / 9, (td_f - 32) * 5 / 9
    return 100 * math.exp(17.625 * dc / (243.04 + dc) - 17.625 * tc / (243.04 + tc))


def wind_chill(t_f, mph):
    if t_f <= 50 and mph >= 3:
        v = mph ** 0.16
        return 35.74 + 0.6215 * t_f - 35.75 * v + 0.4275 * t_f * mph ** 0.16
    return t_f


def window_metrics(g, keys):
    def vals(d): return [d[k] for k in keys if k in d]
    def avg(x): return sum(x) / len(x) if x else None
    gaps = [g.t[k] - g.td[k] for k in keys if k in g.t and k in g.td]
    wxl = [g.wx[k] for k in keys if k in g.wx and g.wx[k]]
    wx_s = [json.dumps(g.wx[k]).lower() for k in keys if k in g.wx]
    types, inten = set(), set()
    for lst in wxl:
        for e in lst:
            if isinstance(e, dict) and e.get("weather"):
                types.add(e["weather"].lower()); inten.add((e.get("intensity") or "").lower())
    lay = [g.layers[k] for k in keys if k in g.layers]
    ws = vals(g.ws)
    m = {"temp_min": min(vals(g.t), default=None), "temp_avg": avg(vals(g.t)),
         "app_avg": avg(vals(g.app)), "app_min": min(vals(g.app), default=None),
         "gap": avg(gaps), "wind": avg(ws),
         "wind_min": min(ws, default=None), "wind_max": max(ws, default=None),
         "gust": max(vals(g.gust), default=None),
         "wdir": (vals(g.wd) or [None])[len(vals(g.wd)) // 2] if vals(g.wd) else None,
         "sky": avg(vals(g.sky)), "pop": max(vals(g.pop), default=0),
         "thunder": max(vals(g.thunder), default=0),
         "qpf": sum(vals(g.qpf)), "qph": max(vals(g.qpf), default=0.0),
         "vis_min": (min(vals(g.vis)) / 1609.34) if vals(g.vis) else None,
         "ceil": min(vals(g.ceil), default=None),
         "low": avg([x[0] for x in lay]), "mid": avg([x[1] for x in lay]),
         "high": avg([x[2] for x in lay]),
         "wx_types": types, "wx_int": inten,
         "fog": any("fog" in s for s in wx_s), "snow": any("snow" in s for s in wx_s)}
    for need in ("temp_avg", "gap", "wind", "sky"):
        if m[need] is None:
            raise RuntimeError("grid has no %s data for the window starting %s"
                               % (need, keys[0].astimezone(TZ).strftime("%a %H:%M")))
    m["rh"] = rel_humidity(m["temp_avg"], m["temp_avg"] - m["gap"])
    if m["app_avg"] is None:
        m["app_avg"] = wind_chill(m["temp_avg"], m["wind"])
    return m


def path_low(path, name, keys):
    """(weighted low cloud % along the sun direction, {km: %}) or (None, {})."""
    d = path.get(name) or {}
    per, tot, wsum = {}, 0.0, 0.0
    for km, w in PATH_W.items():
        v = [d[km][k] for k in keys if k in d.get(km, {})]
        if v:
            per[km] = sum(v) / len(v)
            tot += w * per[km]; wsum += w
    return (tot / wsum if wsum else None), per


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


def air_factor(m, boost):
    """Clean, dry air gives richer color; humid air mutes it. boost: clearing/rising pressure."""
    f = 0.8 + 0.2 * lin(m["rh"], 90, 55) + (0.05 if boost else 0)
    return min(f, 1.0)


def color_score(m, eff_low, air):
    """Sky color odds at sunrise/sunset: (0-100, drama 0-1)."""
    if m["low"] is not None:
        canvas = max(trap(m["high"], 5, 25, 75, 100), trap(m["mid"], 5, 25, 70, 95))
        block = lin(eff_low, 25, 75)                       # low cloud on the horizon blocks the light
        drama = (0.3 + 0.7 * canvas) * (0.2 + 0.8 * block)
    else:
        drama = 0.25 + 0.75 * trap(m["sky"], 0, 35, 65, 100)
    dry = lin(m["pop"], 30, 80)
    return round(min(drama * air * (0.4 + 0.6 * dry), 0.95) * 100), drama


def color_words(score):
    if score >= 80: return "EPIC odds: strong color likely"
    if score >= 60: return "good color likely"
    if score >= 40: return "some color possible"
    if score >= 20: return "faint color, mostly pale"
    return "little or no color expected"


def fog_scores(m, rain24):
    rad = geomean([lin(m["gap"], 2, 6), lin(m["sky"], 30, 70), lin(m["wind"], 3, 8)])
    rain = geomean([lin(rain24, 2.0, 0.0), lin(m["gap"], 1.5, 5),
                    lin(m["wind"], 6, 14), lin(m["qpf"], 1.0, 4.0)])
    bonus = (0.20 if m["fog"] else 0) + (0.10 if m["vis_min"] is not None and m["vis_min"] < 1 else 0)
    out = {}
    for name, s in (("radiation", rad), ("rain", rain)):
        out[name] = round(min(1.0, s * FOG_CAUTION + (bonus if s > 0 else 0)) * 100)
    return out


d
