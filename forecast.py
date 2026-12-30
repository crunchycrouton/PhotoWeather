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
  python forecast.py --html site/index.html --click https://you.github.io/PhotoWeather/

The full report prints to stdout; ntfy gets only the headline verdicts and watches.
Stdlib only (Python 3.9+; on Windows `pip install tzdata`).
Set NWS_CONTACT to a contact string (NWS asks for one in the User-Agent).
All thresholds are first guesses: tune them against log.csv.
"""
import argparse, csv, json, math, os, re, sys, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LAT, LON = 42.12, -71.33              # Norfolk, MA area (rounded: the NWS grid is ~2.5 km anyway)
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
        self.ceil = {k: v * 3.28084 for k, v in h("ceilingHeight").items() if v is not None and v > 0}   # feet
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


def frost_score(m):
    return round(100 * geomean([lin(m["temp_min"], 30, 36), lin(m["sky"], 30, 70),
                                lin(m["wind"], 3, 8), lin(m["gap"], 3, 7)]))


# ---------- weather descriptions ----------
def layer_total(m):
    if m["low"] is None: return None
    return 100 * (1 - (1 - m["low"] / 100) * (1 - m["mid"] / 100) * (1 - m["high"] / 100))


def precip_info(m):
    """None if no meaningful precip, else dict(kind, intensity, style)."""
    types, pop, rate = m["wx_types"], m["pop"], m["qph"]
    has = any(k in t for t in types for k in ("rain", "drizzle", "snow", "sleet", "ice", "thunder", "freezing"))
    if pop < 20 and not has:
        return None
    if any("freezing" in t for t in types): kind = "freezing rain/drizzle (icy)"
    elif any("snow" in t for t in types) or (m["temp_avg"] <= 33 and pop >= 40 and rate > 0): kind = "snow"
    elif any("sleet" in t or "ice" in t for t in types): kind = "sleet"
    elif any("drizzle" in t for t in types) or (0 < rate < 0.25 and pop >= 40): kind = "drizzle"
    else: kind = "rain"
    ints = m["wx_int"] - {""}
    if "heavy" in ints: inten = "heavy"
    elif "moderate" in ints: inten = "moderate"
    elif ints & {"light", "very_light"}: inten = "light"
    else: inten = "light" if rate < 2.5 else "moderate" if rate < 7.6 else "heavy"
    if kind == "drizzle": inten = "fine"
    style = ("showery, on and off" if any("showers" in t for t in types)
             else "steady" if pop >= 70 else "on and off")
    return {"kind": kind, "intensity": inten, "style": style}


def cloud_words(m):
    lo, mi, hi = m["low"], m["mid"], m["high"]
    parts = []
    if lo is None:
        sky = m["sky"]
        word = ("clear" if sky < 10 else "a few clouds" if sky < 30 else "scattered clouds" if sky < 55
                else "broken cloud" if sky < 85 else "overcast")
        parts.append("%s (%d%% total; no layer data)" % (word, sky))
    else:
        if lo >= 80: parts.append("low gray deck (stratus-like), uniform and heavy")
        elif lo >= 50: parts.append("broken low cloud, big puffy or ragged (cumulus/stratocumulus)")
        elif lo >= 25: parts.append("scattered puffy low clouds (cumulus)")
        elif lo >= 10: parts.append("a few small low puffs")
        if mi >= 70: parts.append("mid-level gray veil (altostratus-like), sun dimmed")
        elif mi >= 30: parts.append("patchy mid-level layers (altocumulus-like), ripple or mackerel texture possible")
        elif mi >= 10: parts.append("scattered mid-level patches")
        if hi >= 70: parts.append("high thin veil (cirrostratus-like): white hazy sheet, sun and moon halos possible")
        elif hi >= 30: parts.append("thin streaky high cloud (cirrus)")
        elif hi >= 10: parts.append("wisps of high cirrus")
        if not parts: parts.append("clear sky")
    line = "; ".join(parts)
    if lo is not None:
        line += ". Low/mid/high %d/%d/%d%%" % (lo, mi, hi)
    if m["ceil"] is not None and m["ceil"] < 12000:
        line += ". Base ~%s ft" % format(int(round(m["ceil"], -2)), ",")
    tot = layer_total(m)
    if tot is not None and abs(tot - m["sky"]) > 35:
        line += ". Models disagree: NWS says %d%% total, layers imply ~%d%%" % (m["sky"], tot)
    return line


def wind_effects(avg, gust):
    eff = max(avg, 0.6 * (gust or 0))
    if eff < 1: leaves = "calm: leaves still, smoke rises straight"
    elif eff < 4: leaves = "leaves barely stir"
    elif eff < 8: leaves = "leaves rustle, light twigs move"
    elif eff < 13: leaves = "leaves and small twigs in constant motion, small branches sway"
    elif eff < 19: leaves = "small branches sway steadily, loose leaves and debris blow"
    elif eff < 25: leaves = "larger branches and small trees sway"
    else: leaves = "whole trees move, loud, branches may break"
    g = gust or 0
    if avg <= 3 and g <= 6: water = "glassy: mirror reflections"
    elif avg <= 6 and g <= 10: water = "light ripples: soft, broken reflections"
    elif avg <= 10: water = "small waves: no reflections"
    else: water = "choppy: no reflections"
    return leaves, water


def wind_words(m):
    lo, hi = m["wind_min"], m["wind_max"]
    rngs = "" if lo is None or abs(hi - lo) < 2 else " (%d-%d)" % (round(lo), round(hi))
    d = "" if m["wdir"] is None else ", from %s" % compass(m["wdir"])
    gust = "" if not m["gust"] or m["gust"] < m["wind"] + 4 else ", gusts to %d" % round(m["gust"])
    leaves, water = wind_effects(m["wind"], m["gust"])
    return "%d mph%s%s%s. Trees: %s. Water: %s" % (round(m["wind"]), rngs, gust, d, leaves, water)


def temp_words(m):
    t, app = m["temp_avg"], m["app_avg"]
    feel = ""
    if abs(app - t) >= 2:
        feel = ", feels like %d (%s)" % (round(app), "wind chill" if app < t else "humidity")
    else:
        feel = ", feels about the same"
    rng_s = ""
    if m["temp_min"] is not None and t - m["temp_min"] >= 3:
        rng_s = " (low %d)" % round(m["temp_min"])
    s = "%dF%s%s. Dewpoint %d, spread %d" % (round(t), rng_s, feel, round(t - m["gap"]), round(m["gap"]))
    if m["gap"] <= 3 and m["temp_avg"] > 32: s += ": dew on grass and gear likely"
    elif m["gap"] <= 3: s += ": frost or ice on surfaces likely"
    return s


def rain_words(g, m, keys, a, b):
    info = precip_info(m)
    th = ""
    if m["thunder"] >= 20: th = " Thunder chance %d%%." % m["thunder"]
    if info is None:
        return "Dry (chance %d%%).%s" % (m["pop"], th)
    if m["pop"] < 40:
        return "Mostly dry: slight chance (%d%%) of %s.%s" % (m["pop"], info["kind"], th)
    wet = [k for k in keys if g.pop.get(k, 0) >= 40]
    timing = ""
    if wet and len(wet) < len(keys):
        s = max(wet[0].astimezone(TZ), a); e = min(wet[-1].astimezone(TZ) + timedelta(hours=1), b)
        timing = ", around %s" % rng(s, e)
    amt = m["qpf"] / 25.4
    amt_s = "trace" if amt < 0.01 else "~%.2f in" % amt
    return "%s %s, %s (%d%% chance%s), %s over the period.%s" % (
        info["intensity"].capitalize(), info["kind"], info["style"], m["pop"], timing, amt_s, th)


def atmosphere_words(m, aq):
    v, rh = m["vis_min"], m["rh"]
    if m["fog"] or (v is not None and v < 1):
        kind = "dense fog" if v is not None and v < 0.25 else "fog"
    elif v is not None and v < 3: kind = "mist, low visibility"
    elif v is not None and v < 6: kind = "hazy"
    else: kind = "clear air"
    feel = "dry and crisp" if rh < 50 else "comfortable" if rh < 75 else "humid" if rh < 90 else "saturated"
    s = "%s, %s (RH %d%%)" % (kind, feel, round(rh))
    if v is not None and v < 10: s += ", visibility %.1f mi" % v
    elif v is not None: s += ", visibility 10+ mi"
    if aq and m["pop"] < 70:
        aod, pm = aq
        if (aod is not None and aod >= 0.5) or (pm is not None and pm >= 35):
            s += ". Smoke or heavy haze likely (muted contrast, red sun)"
        elif (aod is not None and aod >= 0.25) or (pm is not None and pm >= 15):
            s += ". Noticeable haze aloft (warmer, lower contrast)"
        elif aod is not None:
            s += ". Clean air aloft"
    return s


def ground_words(g, m, keys0):
    prior = [keys0 - timedelta(hours=i) for i in range(1, 25)]
    r24 = sum(g.qpf[k] for k in prior if k in g.qpf)
    r12 = sum(g.qpf[k] for k in prior[:12] if k in g.qpf)
    bits = []
    snowy = any("snow" in json.dumps(g.wx[k]).lower() for k in prior if k in g.wx)
    if snowy and m["temp_avg"] <= 36: bits.append("fresh snow possible on the ground and branches")
    if r12 >= 1.0: bits.append("wet from recent rain (%.2f in in 12 h): glossy leaves, dark trunks, saturated color" % (r12 / 25.4))
    elif r24 >= 1.0: bits.append("damp from rain in the last day (%.2f in)" % (r24 / 25.4))
    if m["temp_min"] is not None and m["temp_min"] <= 32 and m["gap"] <= 6 and m["sky"] < 60:
        bits.append("frost likely on grass and rooftops")
    elif m["gap"] <= 3: bits.append("dewy")
    if not bits: bits.append("dry")
    return "; ".join(bits)


# ---------- light ----------
def sun_strength(m, wet, fog):
    """Share of direct sun reaching the ground, 0-1."""
    if m["low"] is not None:
        s = (1 - 0.95 * m["low"] / 100) * (1 - 0.8 * m["mid"] / 100) * (1 - 0.3 * m["high"] / 100)
    else:
        s = 1 - 0.9 * m["sky"] / 100
    if wet: s *= 0.4
    if fog: s *= 0.5
    return clamp(s)


def transmission(m, info, fog):
    if m["low"] is not None:
        t = (1 - 0.7 * m["low"] / 100) * (1 - 0.5 * m["mid"] / 100) * (1 - 0.2 * m["high"] / 100)
    else:
        t = 1 - 0.7 * m["sky"] / 100
    if info and info["intensity"] == "heavy": t *= 0.5
    elif info and m["pop"] >= 40: t *= 0.7
    if fog: t *= 0.8
    return t


def brightness_label(rel):
    if rel >= 0.5: return "bright"
    if rel >= 0.3: return "moderate"
    if rel >= 0.18: return "subdued"
    if rel >= 0.1: return "dim"
    return "dark and gloomy"


def tone_words(elev, s, fog, rh, aq, wet):
    if elev <= -4: return "cool blue"
    if elev <= 0: return "blue and pink twilight"
    if fog: return "pearly, pastel, low contrast"
    if s < 0.25 or wet: return "flat neutral gray-white, slightly cool"
    base = ("deep orange-red" if elev < 3 else "golden orange" if elev < 6 else
            "warm yellow-gold" if elev < 15 else "slightly warm" if elev < 30 else "neutral white")
    if aq and ((aq[0] or 0) >= 0.25 or (aq[1] or 0) >= 15):
        base += ", hazy and reddened"
    elif rh < 55 and s >= 0.6:
        base += ", crisp and saturated"
    elif rh >= 85:
        base += ", muted"
    return base


def light_profile(m, elev, aq=None, clearing=False, ground_wet=False):
    """The light, described: kind, hardness, brightness, tone, specials, woods."""
    info = precip_info(m) if m["pop"] >= 40 else None
    fog = m["fog"] or (m["vis_min"] is not None and m["vis_min"] < 1)
    mist = m["vis_min"] is not None and m["vis_min"] < 3
    wet = bool(info)
    s = sun_strength(m, wet, fog)
    t = transmission(m, info, fog)
    lo, mi, hi = (m["low"], m["mid"], m["high"]) if m["low"] is not None else (None, None, None)
    if elev <= 0:
        rel = 0.18 if elev > -4 else 0.08
    else:
        rel = math.sqrt(clamp(math.sin(math.radians(elev)) / math.sin(math.radians(30)))) * t
    bright = brightness_label(rel)
    cirrus = lo is not None and hi >= 40 and lo < 20 and mi < 20
    patchy = (lo is not None and 25 <= max(lo, mi) <= 85 and s > 0.15) or \
             (lo is None and 30 <= m["sky"] <= 85 and s > 0.15)
    sp = []
    if elev <= -4:
        kind, hard = "Blue-hour twilight", "no direct sun: even, shadowless sky light"
    elif elev <= 0:
        kind, hard = "Twilight glow", "no direct sun: soft, even light with color near the horizon"
    elif info and info["kind"] != "snow" and info["intensity"] in ("moderate", "heavy"):
        kind, hard = "Dull wet light", "shadowless, low contrast"
    elif fog:
        kind, hard = "Fog-diffused glow", "shadowless, luminous, very low contrast"
        if elev < 20: sp.append("backlit fog may glow around the sun")
    elif info and info["kind"] == "snow":
        kind, hard = "Soft snowy light", "shadowless, muted, bright if snow-covered"
    elif info and info["kind"] == "drizzle":
        kind, hard = "Soft misty light", "shadowless, low contrast, damp haze"
    elif info:
        kind, hard = "Dull wet light", "shadowless, low contrast"
    elif s < 0.15:
        kind, hard = "Soft overcast", "no direct sun: shadowless softbox light"
    elif cirrus:
        if s >= 0.8: kind, hard = "Slightly hazy sun", "defined shadows with slightly softened edges"
        elif s >= 0.55: kind, hard = "Hazy filtered sun", "medium shadows, soft edges"
        else: kind, hard = "Veiled sun", "weak, soft-edged shadows"
    elif patchy:
        kind = "Sun and cloud patches"
        hard = ("light and shadow swap as clouds pass: contrast shifts constantly" if s >= 0.4
                else "mostly filtered with brief sun breaks")
        if s >= 0.3 and elev < 15: sp.append("moving patches of low warm light across the land")
    elif s < 0.35:
        kind, hard = "Mostly filtered light", "weak, soft shadows"
    elif s < 0.7:
        kind, hard = "Filtered sun", "medium-soft shadows"
    elif elev < 6:
        kind, hard = "Low golden sun", "long, crisp shadows, strong side light"
    else:
        kind, hard = "Hard direct sun", "crisp, high-contrast shadows"
    if elev > 0 and (kind == "Hard direct sun" or kind == "Low golden sun") and elev >= 6:
        pass
    if patchy and elev < 15 and (m["rh"] > 65 or (aq and (aq[0] or 0) >= 0.2)):
        sp.append("possible light shafts through cloud gaps")
    if cirrus and elev < 8:
        sp.append("high cloud may catch color")
    if ground_wet and s >= 0.5:
        sp.append("wet surfaces glisten")
    if elev < 15 and s >= 0.5 and m["temp_min"] is not None and m["temp_min"] <= 32 and m["gap"] <= 6:
        sp.append("low sun on frost: sparkle")
    if mist and not fog and elev > 0:
        sp.append("soft haze lowers contrast and adds depth")
    if m["thunder"] >= 30:
        sp.append("storm light possible: dark sky with bright breaks")
    if clearing:
        sp.append("clearing-storm light: fast-changing, rich color, hard-edged shafts")
    if s >= 0.6 and elev > 0: woods = "high-contrast dappled light, bright highlights and dark pockets"
    elif s >= 0.3 and elev > 0: woods = "patchy highlights, moderate contrast"
    elif rel < 0.18: woods = "dark understory; pines and hemlocks very dark"
    elif fog: woods = "layered trunks fading into glowing mist"
    else: woods = "even soft glow on the understory, saturated greens and browns"
    return {"kind": kind, "hard": hard, "bright": bright, "rel": rel, "s": s,
            "tone": tone_words(elev, s, fog, m["rh"], aq, wet), "special": sp, "woods": woods,
            "soft": s < 0.3 or rel < 0.3, "hard_sun": s >= 0.6 and elev > 0, "fog": fog}


def light_label(p):
    return "%s, %s, %s" % (p["kind"], p["bright"], p["tone"])


def light_lines(g, name, a, b, aq_at, clearing):
    """Hour-by-hour light for a stretch, merged into plain ranges."""
    runs = []
    for k in keys_between(a, b):
        s = max(k.astimezone(TZ), a); e = min(k.astimezone(TZ) + timedelta(hours=1), b)
        if e <= s: continue
        try:
            m = window_metrics(g, [k])
        except RuntimeError:
            continue
        p = light_profile(m, sun_pos(s + (e - s) / 2)[0], aq_at(k), clearing)
        lab = light_label(p)
        if runs and runs[-1][2] == lab:
            runs[-1][1] = e
        else:
            runs.append([s, e, lab])
    return ["   %s  %s" % (rng(s, e), lab) for s, e, lab in runs]


def place_types(direction, p, color, pl, m, fogwatch, frost):
    out = []
    open_view = color >= 40 and not (pl is not None and pl >= 50)
    calm = m["wind"] <= 3 and (m["gust"] or 0) <= 6
    if open_view:
        out.append("open overlook or hilltop with a clear view toward the %s" % direction)
        if calm:
            out.append("pond, reservoir or river bend with a clear view toward the %s (mirror reflections)" % direction)
        elif m["wind"] <= 6:
            out.append("open water with a clear view toward the %s (soft ripples, broken reflections)" % direction)
    if fogwatch:
        out.append("low meadows, river corridors and pond edges where fog pools; woods for layered trunks")
    if frost:
        out.append("open fields and meadows (frost forms in open ground)")
    if p["soft"] and not p["fog"]:
        out.append("woods interior, hemlock and pine groves, streams (even light)")
    if p["hard_sun"] and not open_view:
        out.append("open ridgelines, fields and stone walls with low side light")
    if not out:
        out.append("woods or open ground: no standout choice")
    return out[:3]


# ---------- pressure ----------
def _p_state(pm, k):
    p = pm.get(k)
    if p is None: return None
    tr = p - pm.get(k - timedelta(hours=6), p)
    level = "high" if p >= 1020 else "low" if p <= 1009 else "middling"
    trend = ("rising fast" if tr >= 3 else "rising" if tr >= 1.5 else "falling fast" if tr <= -3
             else "falling" if tr <= -1.5 else "steady")
    return p, tr, level, trend


def _p_meaning(level, trend):
    """(short label, plain-English photo meaning) from barometer level and trend."""
    if trend.startswith("falling") and level != "low":
        return ("storm approaching",
                "A weather system is moving in. Thin high clouds usually arrive first and can make a vivid "
                "sunrise or sunset. After that the sky turns hazy and gray, then rain arrives, and the wind "
                "turns southerly or easterly.")
    if trend.startswith("falling"):
        return ("storm underway or deepening",
                "Thick low cloud, rain and wind. Dark, gloomy light with little or no direct sun.")
    if trend.startswith("rising") and level != "high":
        return ("clearing after a storm",
                "The sky breaks up from the west with fast-changing light and shafts of sun. The air turns "
                "clean and dry, so colors look crisp. Wind is gusty from the northwest at first, then settles. "
                "Often the best light of the week, though low-cloud scraps may hang around early.")
    if trend.startswith("rising"):
        return ("settling and calming",
                "Calm, stable weather. Cold clear nights can bring frost or valley fog, and haze can sit under the high.")
    if level == "high":
        return ("stable and settled",
                "Little change and light wind. Either clear with cold nights (frost, valley fog) or stuck "
                "under flat gray cloud and haze. Color is usually modest.")
    if level == "low":
        return ("unsettled",
                "Showers and fast-changing light. Dramatic breaks in the clouds are possible.")
    return ("no strong pattern", "Small local effects (fog, frost, patchy cloud) decide the day.")


def pressure_section(extras, events):
    """Plain-English weather pattern from the barometer (sea-level pressure) trend."""
    pm = extras.get("pmsl") if extras else None
    if not pm:
        return []
    k0 = hour_keys(events[0][1], 1)[0]
    k1 = hour_keys(events[-1][1], 1)[0]
    series = [(k, pm[k]) for k in sorted(pm) if k0 - timedelta(hours=12) <= k <= k1 + timedelta(hours=6)]
    st = [(n, _p_state(pm, hour_keys(w, 1)[0])) for n, w in events]
    if len(series) < 6 or any(x is None for _, x in st):
        return []
    states = [(n, x, _p_meaning(x[2], x[3])) for n, x in st]
    labels = [m[0] for _, _, m in states]
    if len(set(labels)) == 1:
        L = ["Overall: %s." % labels[0].capitalize()]
    else:
        L = ["Overall: %s at %s, then %s by %s." % (labels[0], states[0][0], labels[-1], states[-1][0])]
    seen = set()
    for n, x, (lab, text) in states:
        if lab in seen:
            continue
        seen.add(lab)
        who = "At %s" % n if len(set(labels)) > 1 else "What to expect"
        L.append("%s (%s): %s" % (who, lab, text))
    pmin = min(series, key=lambda x: x[1]); pmax = max(series, key=lambda x: x[1])
    edge = series[2][0], series[-3][0]
    fmt = lambda k: k.astimezone(TZ).strftime("%a %I %p").replace(" 0", " ")
    if edge[0] < pmax[0] < edge[1]:
        L.append("The barometer peaks near %s, then drops. The fair, clearing spell is short, with a change moving in after." % fmt(pmax[0]))
    if edge[0] < pmin[0] < edge[1]:
        L.append("The storm bottoms out near %s, then the barometer rises and the sky clears." % fmt(pmin[0]))
    b = states[-1][1]
    if b[3] == "falling fast" and b[0] < 1012:
        L.append("A strong storm (wind and heavy rain) is likely by %s." % states[-1][0])
    d = extras.get("w850", {}).get(k0)
    if d is not None:
        if d >= 285 or d < 20: L.append("Air: cold, dry air from the north or northwest, so clear and crisp.")
        elif d < 170: L.append("Air: coming off the ocean, so damp, with low cloud and mist.")
        else: L.append("Air: mild, humid air from the south or west, so more cloud, and rain if a front is near.")
    return L


def crossed_winds(g, extras, key):
    """Watts' crossed-winds rule: upper wind vs surface wind -> change signal or None."""
    if not extras or key not in g.wd:
        return None
    sfc = g.wd[key] if g.ws.get(key, 0) >= 6 else extras["w850"].get(key)
    up = extras["w300"].get(key)
    if sfc is None or up is None:
        return None
    diff = (up - sfc) % 360
    if 45 <= diff <= 150:
        return ("CHANGE SIGNAL (worsening): upper wind is %d deg clockwise of the surface wind. The "
                "crossed-winds rule says a front or thicker cloud may arrive, maybe earlier than "
                "forecast. Watch for cirrus thickening." % diff)
    if 210 <= diff <= 315:
        return ("CHANGE SIGNAL (improving): upper wind is %d deg counter-clockwise of the surface "
                "wind. The crossed-winds rule says clearing is more likely than worsening." % (360 - diff))
    return None


# ---------- observations + discussion ----------
def obs_lines(obs, now):
    if not obs:
        return []
    age = int((now - obs["time"]).total_seconds() // 60)
    bits = ["%dF" % round(obs["temp"])]
    if obs["dew"] is not None: bits.append("dewpoint %d" % round(obs["dew"]))
    if obs["wind"] is not None:
        w = "wind %d mph" % round(obs["wind"])
        if obs["wdir"] is not None: w += " from %s" % compass(obs["wdir"])
        if obs["gust"]: w += ", gusts %d" % round(obs["gust"])
        bits.append(w)
    if obs["vis"] is not None: bits.append("vis %.1f mi" % obs["vis"])
    if obs["clouds"]: bits.append("clouds " + ", ".join(obs["clouds"]))
    if obs["press"] is not None: bits.append("%d hPa" % round(obs["press"]))
    head = "%s at %s%s" % (obs["station"], clock_p(obs["time"]), "" if age < 90 else " (%d min old)" % age)
    L = [head + ": " + ", ".join(bits)]
    if obs["text"]: L.append(obs["text"])
    return L


AFD_KEYS = re.compile(r"cloud|sky|clear|fog|frost|drizzle|rain|shower|snow|sunshine|sunrise|sunset|stratus|"
                      r"mist|haze|visib|ceiling|overcast|clearing|cirrus", re.I)


def afd_excerpt(afd, limit=1800):
    """Verbatim paragraphs from the discussion that mention sky, fog, rain etc. No rewriting."""
    if not afd or not afd.get("text"):
        return []
    text = afd["text"].replace("\r", "")
    text = re.sub(r"^\s*(&&|\$\$)\s*$", "", text, flags=re.M)
    sec = re.search(r"\.(?:SHORT TERM|NEAR TERM)[^\n]*\n(.*?)(?=\n\.[A-Z][A-Z /]+(?:\.\.\.|/)|\Z)", text, re.S)
    km = re.search(r"KEY MESSAGES[^\n]*\n(.*?)(?=\n\.[A-Z][A-Z /]+(?:\.\.\.|/)|\Z)", text, re.S)
    body = "\n\n".join(x.group(1) for x in (km, sec) if x) or text
    paras = [re.sub(r"\s*\n\s*", " ", p).strip() for p in re.split(r"\n\s*\n", body)]
    keep, used = [], 0
    for p in paras:
        if len(p) < 40 or not AFD_KEYS.search(p):
            continue
        if used + len(p) > limit:
            break
        keep.append(p); used += len(p)
    if not keep:
        return []
    issued = afd.get("issued", "")
    try:
        issued = datetime.fromisoformat(issued).astimezone(TZ).strftime("%a %I:%M %p").replace(" 0", " ")
    except Exception:
        pass
    return ["NWS Boston/Norton forecast discussion (issued %s), verbatim:" % issued] + keep


# ---------- build ----------
def horizon_text(pl, per):
    if pl is None:
        return None
    state = "clear" if pl < 20 else "partly blocked" if pl < 50 else "BLOCKED"
    detail = "/".join("%d" % per[k] for k in sorted(per))
    return "%s (low cloud %s%% at %s km)" % (state, detail, "/".join(str(k) for k in sorted(per)))


def category_rows(g, m, a, b, keys, aq, keys0=None, ground=False):
    rows = [("Clouds", cloud_words(m)), ("Wind", wind_words(m)), ("Temp", temp_words(m)),
            ("Rain", rain_words(g, m, keys, a, b)), ("Atmosphere", atmosphere_words(m, aq))]
    if ground:
        rows.append(("Ground", ground_words(g, m, keys0 or keys[0])))
    return rows


def build(grid_json, layers, now, events, extras=None, path=None, aq=None, obs=None, afd=None, sample=None):
    """Returns (doc, headline, summary, first_color, first_date, fog). doc is structured data that
    render_text / render_short / render_html all draw from."""
    extras, path, aq = extras or {}, path or {}, aq or {}
    g = Grid(grid_json, layers)
    def aq_at(k): return aq.get(k)
    doc = {"sample": sample, "now": now, "verdicts": [], "events": [], "watches": [],
           "pressure": [], "obs": [], "afd": [], "times": [], "data": ""}
    scored, mets, clearing, marks_all = [], [], None, []
    doc["chart"], doc["cards"], doc["page_watches"] = chart_data(g, now), [], []

    for name, when in events:
        az = sun_pos(when)[1]
        d = compass(az)
        ek = hour_keys(when, 1)[0]
        if name == "sunrise":
            ma, mb = when - timedelta(minutes=35), when + timedelta(minutes=20)
            pa, pb = when + timedelta(minutes=20), when + timedelta(hours=3)
            plabel = "AFTER SUNRISE"
        else:
            ma, mb = when - timedelta(minutes=30), when + timedelta(minutes=35)
            pa, pb = when - timedelta(hours=3), when - timedelta(minutes=30)
            plabel = "BEFORE SUNSET"
        mk, pk = keys_between(ma, mb), keys_between(pa, pb)
        mm, pm_ = window_metrics(g, mk), window_metrics(g, pk)
        mets += [mm, pm_]

        pl, per = path_low(path, name, hour_keys(when - timedelta(hours=1), 3))
        eff = None if mm["low"] is None else (mm["low"] if pl is None else 0.35 * mm["low"] + 0.65 * pl)
        pchg = None
        pmsl = extras.get("pmsl") or {}
        if ek in pmsl and ek - timedelta(hours=6) in pmsl:
            pchg = pmsl[ek] - pmsl[ek - timedelta(hours=6)]
        prior12 = [mk[0] - timedelta(hours=i) for i in range(1, 13)]
        rain12 = sum(g.qpf[k] for k in prior12 if k in g.qpf)
        is_clearing = rain12 >= 1.0 and mm["pop"] <= 30 and (pchg is None or pchg >= 1.0)
        if is_clearing and not clearing:
            clearing = (name, when, rain12, pchg)
        air = air_factor(mm, is_clearing or (pchg is not None and pchg >= 2))
        color, drama = color_score(mm, eff, air)
        scored.append((name, color))

        ground_wet = rain12 >= 1.0
        pm_prof = light_profile(pm_, sun_pos(pa + (pb - pa) / 2)[0], aq_at(ek), is_clearing, ground_wet)
        mo_prof = light_profile(mm, 2.0, aq_at(ek), is_clearing, ground_wet)
        pinfo = precip_info(pm_) if pm_["pop"] >= 40 else None

        stretch_txt = "%s, %s; wind %d mph; %s; %dF (feels %d)" % (
            pm_prof["kind"].lower(), pm_prof["bright"], round(pm_["wind"]),
            "dry" if pinfo is None else "%s %s" % (pinfo["intensity"], pinfo["kind"]),
            round(pm_["temp_avg"]), round(pm_["app_avg"]))
        moment_txt = "color %d (%s)" % (color, color_words(color).split(":")[0])
        doc["verdicts"].append({"name": name, "head": "%s %s %s" % (name.upper(), day_word(when, now), clock(when)),
                                "color": color, "moment": moment_txt, "stretch": stretch_txt,
                                "stretch_label": plabel.lower()})

        tone = ("blue to pink glow, then deep orange-red at the horizon" if name == "sunrise"
                else "orange-red, then pink and violet afterglow, then blue")
        if color < 20: tone = "little color: gray to dull pink glow at best"
        mrows = [("Sky color", "%d/100, %s" % (color, color_words(color)))]
        hz = horizon_text(pl, per)
        if hz: mrows.append(("Horizon (%s)" % d, hz))
        mrows.append(("Light", "%s; %s; %s. Tone: %s." % (mo_prof["kind"], mo_prof["hard"], mo_prof["bright"], tone)))
        if mo_prof["special"]: mrows.append(("Also", "; ".join(mo_prof["special"])))
        mrows += category_rows(g, mm, ma, mb, mk, aq_at(ek))

        srows = [("Light", "%s; %s; ambient %s. Tone: %s." % (pm_prof["kind"], pm_prof["hard"],
                                                             pm_prof["bright"], pm_prof["tone"])),
                 ("_hours", light_lines(g, name, pa, pb, aq_at, is_clearing))]
        if pm_prof["special"]: srows.append(("Also", "; ".join(pm_prof["special"])))
        srows.append(("In the woods", pm_prof["woods"]))
        srows += category_rows(g, pm_, pa, pb, pk, aq_at(ek), keys0=pk[0], ground=True)

        fogish = (pm_["fog"] or mm["fog"] or (mm["vis_min"] is not None and mm["vis_min"] < 1)) \
            and pm_["wind"] < 7 and not (pinfo and pinfo["intensity"] in ("moderate", "heavy"))
        places = place_types(d, pm_prof, color, pl, mm, fogish,
                             mm["temp_min"] is not None and mm["temp_min"] <= 32)
        doc["events"].append({
            "name": name, "color": color,
            "head": "%s %s, %s %d" % (name.upper(), day_word(when, now), when.strftime("%a %b"), when.day),
            "moment": {"title": "%s MOMENT" % name.upper(), "span": rng(ma, mb), "rows": mrows},
            "stretch": {"title": plabel, "span": rng(pa, pb), "rows": srows},
            "places": places})
        marks_all.append((name, when, sun_marks(name, when.date()), az))

        verdict = color_words(color).split(":")[0]
        verdict = verdict[0].upper() + verdict[1:]
        if color >= 40 and not (pl is not None and pl >= 50):
            verdict += ". Worth an open view toward the %s" % d
            if mm["wind"] <= 6: verdict += ", ideally over water"
        if fogish: verdict += ". Possible fog: low meadows and water edges"
        moment_card = {"name": name, "when": when, "color": color, "badge": str(color), "small": "color",
                       "cls": "g" if color >= 60 else "o" if color >= 40 else "l",
                       "title": "%s %s %s" % (name.capitalize(), day_word(when, now), clock(when)),
                       "sub": verdict,
                       "rows": [r for r in card_rows(mm, mo_prof, pl) if r[0] != "Light"]}
        strip = []
        badge, lverdict, timeline = stretch_light(g, pa, pb, aq_at, is_clearing, strip)
        by_hour = {h["time"].strftime("%d%H"): h for h in doc["chart"]}
        cells = "".join(
            '<div><svg viewBox="0 0 24 24"><use href="#i-%s"/></svg><b>%s</b>%s</div>'
            % (icon_name(by_hour[t.strftime("%d%H")]), t.strftime("%I%p").lstrip("0").lower(), c.lower())
            for t, c in strip if t.strftime("%d%H") in by_hour)
        rows = timeline + [r for r in card_rows(pm_, pm_prof) if r[0] != "Light"]
        if pm_prof["special"]:
            sp = "; ".join(pm_prof["special"])
            rows.append(("Also", sp[0].upper() + sp[1:]))
        light_card = {"name": name, "when": when, "color": None, "badge": badge, "small": "light",
                      "cls": {"SOFT": "g", "FOG": "g", "MIXED": "o", "HARSH": "h"}[badge],
                      "title": "%s %s, %s" % (plabel.capitalize(), day_word(when, now), rng(pa, pb)),
                      "sub": lverdict, "rows": rows, "art": '<div class="strip">%s</div>' % cells}
        moment_card["art"] = sky_scene(mm, color, pl)
        doc["cards"] += [moment_card, light_card] if name == "sunrise" else [light_card, moment_card]

    # watches
    watches = []
    fog = 0
    sunrise = next(((n, w) for n, w in events if n == "sunrise"), None)
    if sunrise:
        rise = sunrise[1]
        fog_keys = hour_keys(rise - timedelta(hours=2), 4)
        mf = window_metrics(g, fog_keys)
        prior = [fog_keys[0] - timedelta(hours=i) for i in range(1, 25)]
        rain24 = sum(g.qpf[k] for k in prior if k in g.qpf) + mf["qpf"]
        fogs = fog_scores(mf, rain24)
        fog_type, fog = max(fogs.items(), key=lambda kv: kv[1])
        frost = frost_score(mf)
        if fog >= 25:
            level = "high" if fog >= 55 else "moderate" if fog >= 35 else "low"
            kind = "valley/radiation" if fog_type == "radiation" else "rain/woods"
            watches.append("FOG WATCH (%s, %d): %s fog near %s sunrise. Gap %.1fF, wind %.0f mph."
                           % (level, fog, kind, day_word(rise, now), mf["gap"], mf["wind"]))
        if frost >= 25:
            watches.append("FROST WATCH (%d): low %.0fF, clear and calm." % (frost, mf["temp_min"]))
    if clearing:
        n, w, r12, pc = clearing
        watches.append("CLEARING STORM before %s %s: %.2f in of rain just ended%s. Clearing skies and clean "
                       "air often give the best light, with clouds changing fast."
                       % (n, day_word(w, now), r12 / 25.4,
                          "" if pc is None else ", pressure rising %.1f hPa in 6 h" % pc))
    cw = crossed_winds(g, extras, hour_keys(events[0][1], 1)[0])
    if cw: watches.append(cw)
    wind = max(m["wind"] for m in mets)
    gmax = max((m["gust"] or 0) for m in mets)
    if gmax >= 25 or wind >= 15:
        watches.append("WINDY: %.0f mph sustained, gusts to %.0f. Branches and gear will move." % (wind, max(gmax, wind)))
    if [m for m in mets if (precip_info(m) or {}).get("intensity") == "heavy" and m["pop"] >= 50]:
        watches.append("HEAVY RAIN in the window.")
    if any(m["snow"] for m in mets): watches.append("SNOW in the forecast.")
    if any(m["thunder"] >= 30 for m in mets): watches.append("THUNDER chance 30%+ in the window.")
    doc["watches"] = watches
    pw = doc["page_watches"]
    if sunrise and fog >= 35:
        pw.append("Fog %s around %s sunrise." % ("likely" if fog >= 55 else "possible", day_word(sunrise[1], now)))
    if sunrise and frost >= 25 and mf["wind"] < 4 and mf["sky"] < 50:
        pw.append("Frost likely by sunrise, low %dF." % round(mf["temp_min"]))
    if clearing:
        pw.append("Storm clearing around %s: light can be excellent." % clearing[0])
    if gmax >= 25 or wind >= 15:
        pw.append("Windy: gusts to %d mph." % round(max(gmax, wind)))
    snowy = [m["pop"] for m in mets if m["snow"]]
    if snowy:
        pw.append("Snow possible (%d%% chance)." % max(snowy))
    if any(m["thunder"] >= 30 for m in mets):
        pw.append("Thunder possible.")
    doc["pressure"] = []                      # barometer-only text contradicted the cloud forecast
    doc["obs"] = obs_lines(obs, now)
    doc["afd"] = afd_excerpt(afd)

    for name, when, mk_, az in marks_all:
        if name == "sunrise":
            L = []
            if mk_["blue"] and mk_["glow"]: L.append("Blue hour %s-%s (sun below the horizon)" % (clock(mk_["blue"]), clock(mk_["glow"])))
            if mk_["glow"]: L.append("Pre-sunrise glow %s-%s" % (clock(mk_["glow"]), clock(when)))
            if mk_["golden_end"]: L.append("Golden light until %s" % clock(mk_["golden_end"]))
            if mk_["clear"]: L.append("Sun clears trees and hills ~%s" % clock(mk_["clear"]))
            doc["times"].append(("Sunrise %s %s (sun toward %s, %d deg)" % (day_word(when, now), clock(when), compass(az), round(az)), L))
        else:
            L = []
            if mk_["clear"]: L.append("Sun sinks to tree and hill height ~%s" % clock(mk_["clear"]))
            if mk_["golden"]: L.append("Golden light from %s" % clock(mk_["golden"]))
            if mk_["after_end"]: L.append("Afterglow %s-%s (color often peaks 10-20 min after sunset)" % (clock(when), clock(mk_["after_end"])))
            if mk_["after_end"] and mk_["blue_end"]: L.append("Blue hour %s-%s" % (clock(mk_["after_end"]), clock(mk_["blue_end"])))
            doc["times"].append(("Sunset %s %s (sun toward %s, %d deg)" % (day_word(when, now), clock(when), compass(az), round(az)), L))

    have = lambda ok: "ok" if ok else "MISSING"
    doc["data"] = ("Data: NWS ok, cloud layers %s, horizon check %s, pressure/upper wind %s, aerosols %s, "
                   "live obs %s, discussion %s" % (have(layers), have(path), have(extras), have(aq),
                                                   have(obs), have(afd)))
    headline = max([s for _, s in scored] + [fog])
    summary = " ".join("%s%d" % ("sr" if n == "sunrise" else "ss", s) for n, s in scored) + " fog%d" % fog
    return doc, headline, summary, scored[0][1], events[0][1].date(), fog


# ---------- rendering ----------
def verdict_line(v):
    return ("%s | moment: %s | %s: %s" % (v["head"], v["moment"], v["stretch_label"], v["stretch"])
            if v["name"] == "sunrise" else
            "%s | %s: %s | moment: %s" % (v["head"], v["stretch_label"], v["stretch"], v["moment"]))


def _title(doc):
    return "PHOTO CONDITIONS - %s" % doc["now"].strftime("%a %b %d, %I:%M %p").replace(" 0", " ")


def render_text(doc):
    L = []
    if doc["sample"]: L.append("*** SAMPLE DATA (%s): NOT A REAL FORECAST ***" % doc["sample"])
    L += [_title(doc), "", "VERDICTS"] + [" " + verdict_line(v) for v in doc["verdicts"]]
    for ev in doc["events"]:
        L += ["", ev["head"]]
        for part in (ev["moment"], ev["stretch"]):
            L.append(" %s (%s)" % (part["title"], part["span"]))
            for label, text in part["rows"]:
                if label == "_hours": L += text
                else: L.append("  %s: %s" % (label, text))
        L.append(" Places: " + "; ".join(ev["places"]))
    if doc["watches"]: L += ["", "WATCHES"] + [" " + w for w in doc["watches"]]
    if doc["pressure"]: L += ["", "PRESSURE AND PATTERN"] + [" " + x for x in doc["pressure"]]
    if doc["obs"]: L += ["", "RIGHT NOW (observed)"] + [" " + x for x in doc["obs"]]
    if doc["afd"]: L += ["", "FORECAST DISCUSSION"] + [" " + x for x in doc["afd"]]
    L += ["", "TIMES"]
    for head, lines in doc["times"]:
        L.append(" " + head)
        L += ["  " + x for x in lines]
    L += ["", doc["data"]]
    return "\n".join(L)


def render_short(doc, url=None):
    L = []
    if doc["sample"]: L.append("*** SAMPLE DATA (%s): NOT A REAL FORECAST ***" % doc["sample"])
    L += [_title(doc), ""] + [verdict_line(v) for v in doc["verdicts"]]
    if doc["watches"]: L += [""] + doc["watches"]
    L += ["", "Full report: " + (url or "GitHub > Actions > latest run > Summary")]
    return "\n".join(L)


# ---------- web page ----------
def sky_plain(m):
    """One plain sentence for the sky. No percentages or heights."""
    lo, mi, hi = m["low"], m["mid"], m["high"]
    if lo is None:
        k = m["sky"]
        return ("Clear" if k < 10 else "A few clouds" if k < 30 else "Partly cloudy" if k < 55
                else "Mostly cloudy" if k < 85 else "Overcast")
    if lo >= 85: return "Solid low gray overcast"
    if lo >= 50: return "Mostly low cloud with some breaks"
    top = ("a gray veil higher up, sun dimmed" if mi >= 70 else "patchy textured cloud higher up" if mi >= 30
           else "a thin white veil" if hi >= 70 else "thin wispy high cloud" if hi >= 25 else "")
    if lo >= 20: return "Scattered puffy clouds" + (" with " + top if top else "")
    if top: return top[0].upper() + top[1:]
    return "Clear" if max(lo, mi, hi) < 10 else "Nearly clear"


def card_rows(m, prof, pl=None, aq_k=None):
    """(label, text) rows for one window. Rain and air rows only when there is something to say."""
    leaves, water = wind_effects(m["wind"], m["gust"])
    light = "%s, %s" % (prof["kind"], prof["bright"])
    if prof["special"]:
        sp = "; ".join(prof["special"]); light += ". " + sp[0].upper() + sp[1:]
    rows = [("Light", light), ("Sky", sky_plain(m)),
            ("Wind", "%d mph, gusts %d. %s. Water: %s" % (round(m["wind"]), round(m["gust"] or m["wind"]),
                                                          leaves[0].upper() + leaves[1:], water)),
            ("Temp", "%dF, feels like %d" % (round(m["temp_avg"]), round(m["app_avg"])))]
    p = precip_info(m)
    if p and m["pop"] >= 20:
        kind = "snow" if p["kind"] == "rain" and m["temp_avg"] <= 33 else p["kind"]
        rows.append(("Rain/snow", "%d%% chance of %s %s" % (m["pop"], p["intensity"], kind)))
    if m["fog"] or (m["vis_min"] is not None and m["vis_min"] < 5):
        rows.append(("Air", "Fog" if m["vis_min"] is not None and m["vis_min"] < 1 else "Mist or haze"))
    if pl is not None:
        rows.append(("Toward the sun", "Open: light can get in under the clouds" if pl < 20 else
                     "Partly blocked by cloud in the distance" if pl < 50 else
                     "Blocked by cloud in the distance"))
    return rows


def light_class(p):
    return "FOG" if p["fog"] else "HARSH" if p["hard_sun"] else "SOFT" if p["s"] < 0.3 else "MIXED"


LIGHT_TEXT = {"SOFT": "Soft, even light", "MIXED": "Some sun, medium-soft shadows",
              "HARSH": "Harsh, contrasty sun", "FOG": "Fog-softened light"}


def stretch_light(g, a, b, aq_at, clearing, strip=None):
    """(badge, one-line verdict, [(time range, light)]) for the hours after sunrise / before sunset."""
    runs = []
    for k in keys_between(a, b):
        s, e = max(k.astimezone(TZ), a), min(k.astimezone(TZ) + timedelta(hours=1), b)
        if e <= s: continue
        try:
            m = window_metrics(g, [k])
        except RuntimeError:
            continue
        p = light_profile(m, sun_pos(s + (e - s) / 2)[0], aq_at(k), clearing)
        item = (light_class(p), p["bright"])
        if strip is not None: strip.append((s, item[0]))
        if runs and runs[-1][2] == item: runs[-1][1] = e
        else: runs.append([s, e, item])
    if not runs:
        return "MIXED", "No hourly detail", []
    kinds = {r[2][0] for r in runs}
    badge = kinds.pop() if len(kinds) == 1 else "MIXED"
    if len({r[2][0] for r in runs}) > 1:
        soft = [rng(r[0], r[1]) for r in runs if r[2][0] in ("SOFT", "FOG")]
        verdict = "Changing light" + (". Softest " + soft[0] if soft else "")
    else:
        verdict = LIGHT_TEXT[badge]
        if all(r[2][1] == "dark and gloomy" for r in runs): verdict += ", but very dim"
    one = len({r[2][0] for r in runs}) == 1          # same kind all window: only brightness changes
    return badge, verdict, [(rng(x, y), br.capitalize() if one else "%s, %s" % (LIGHT_TEXT[c], br))
                            for x, y, (c, br) in runs]


def _cloud(x, y, k=1.0, fill="#cbd5e1"):
    return ('<path transform="translate(%.1f,%.1f) scale(%.2f)" fill="%s" stroke="#64748b" stroke-width=".8" '
            'd="M5 17a4.5 4.5 0 0 1 .6-9 6 6 0 0 1 11.6-1.3A5.2 5.2 0 0 1 18.5 17Z"/>' % (x, y, k, fill))


def _sun(cx, cy, r):
    rays = "".join('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>' %
                   (cx + math.cos(a) * r * 1.35, cy + math.sin(a) * r * 1.35,
                    cx + math.cos(a) * r * 1.9, cy + math.sin(a) * r * 1.9)
                   for a in [i * math.pi / 4 for i in range(8)])
    return ('<g stroke="#f59e0b" stroke-width="1.5" stroke-linecap="round">%s</g>'
            '<circle cx="%.1f" cy="%.1f" r="%.1f" fill="#fbbf24"/>' % (rays, cx, cy, r))


def _moon(cx, cy):
    return ('<path transform="translate(%.1f,%.1f)" fill="#a5b4fc" d="M2-7a7.5 7.5 0 1 0 6 11A6 6 0 0 1 2-7Z"/>'
            % (cx, cy))


def _flake(x, y):
    return ('<path transform="translate(%.1f,%.1f)" stroke="#38bdf8" stroke-width="1.2" stroke-linecap="round" '
            'd="M-2.5 0h5M-1.25-2.2l2.5 4.4M1.25-2.2l-2.5 4.4"/>' % (x, y))


def _drop(x, y):
    return ('<path stroke="#3b82f6" stroke-width="1.8" stroke-linecap="round" d="M%.1f %.1fl-1.5 4"/>' % (x, y))


def icon_defs():
    """Original weather icons as reusable symbols (24x24), day and night versions."""
    dark = "#94a3b8"
    d = {}
    for suf, orb, big in (("d", _sun(9, 9, 4.2), _sun(12, 12, 5.5)), ("n", _moon(8, 8), _moon(10, 12))):
        d["clear-" + suf] = big
        d["partly-" + suf] = orb + _cloud(3, 5, .9)
        d["mostly-" + suf] = orb + _cloud(1, 3, 1.05)
        d["snowchance-" + suf] = orb + _cloud(3, 2, .9) + _flake(9, 21) + _flake(17, 21)
        d["rainchance-" + suf] = orb + _cloud(3, 2, .9) + _drop(11, 18) + _drop(17, 18)
    d["cloudy"] = _cloud(5, 0, .8, dark) + _cloud(0, 4, 1.05)
    d["snow"] = _cloud(1, 0, 1.0) + _flake(6, 20) + _flake(12, 22) + _flake(18, 20)
    d["rain"] = _cloud(1, 0, 1.0, dark) + _drop(8, 18) + _drop(13, 19) + _drop(18, 18)
    d["storm"] = (_cloud(1, 0, 1.0, "#64748b")
                  + '<path fill="#facc15" stroke="#b45309" stroke-width=".6" d="M13 13l-5 6h3l-2 5 7-7h-3l2-4Z"/>'
                  + _drop(6, 18) + _drop(19, 18))
    d["fog"] = (_cloud(2, -2, .9) + '<path stroke="#94a3b8" stroke-width="1.8" stroke-linecap="round" '
                'd="M3 17h16M6 20.5h15M4 24h13"/>')
    return ('<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>%s</defs></svg>'
            % "".join('<symbol id="i-%s" viewBox="0 0 24 24" overflow="visible">%s</symbol>' % kv for kv in d.items()))


def icon_name(h):
    suf = "d" if sun_pos(h["time"] + timedelta(minutes=30))[0] > 0 else "n"
    if h.get("thunder", 0) >= 30 and h["pop"] >= 40: return "storm"
    if h["snow"] and h["pop"] >= 50: return "snow"
    if h["snow"] and h["pop"] >= 20: return "snowchance-" + suf
    if h["pop"] >= 60: return "rain"
    if h["pop"] >= 35: return "rainchance-" + suf
    if h["fog"]: return "fog"
    if h["sky"] < 25: return "clear-" + suf
    if h["sky"] < 60: return "partly-" + suf
    if h["sky"] < 85: return "mostly-" + suf
    return "cloudy"


def sky_scene(m, color, pl):
    """A small picture of the horizon at sunrise/sunset: sky color, sun, clouds, rain or snow."""
    top, mid, low = (("#312e81", "#db2777", "#f59e0b") if color >= 60 else
                     ("#475569", "#c2788a", "#f0b36b") if color >= 40 else
                     ("#64748b", "#a8a2b3", "#d9c3ad") if color >= 20 else ("#4b5563", "#6b7280", "#9ca3af"))
    lo = m["low"] if m["low"] is not None else m["sky"]
    hi, mi = m["high"] or 0, m["mid"] or 0
    gid = "g%d%d" % (color, int(lo))
    S = ['<svg class="scene" viewBox="0 0 320 70" role="img" aria-label="sky at the event">'
         '<defs><linearGradient id="%s" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="%s"/>'
         '<stop offset=".6" stop-color="%s"/><stop offset="1" stop-color="%s"/></linearGradient></defs>'
         '<rect width="320" height="70" fill="url(#%s)"/>' % (gid, top, mid, low, gid)]
    if max(hi, mi) >= 25 and lo < 85:
        for x, y, w in ((30, 12, 90), (150, 20, 110), (220, 9, 70), (70, 27, 60)):
            S.append('<ellipse cx="%d" cy="%d" rx="%d" ry="2.5" fill="#fff" opacity=".35"/>' % (x + w / 2, y, w / 2))
    if lo < 85 and not (pl is not None and pl >= 50):
        S.append('<circle cx="160" cy="52" r="15" fill="#fde68a"/>')
    if lo >= 85:
        for x in range(-20, 320, 46):
            S.append(_cloud(x, -16, 3.2, "#8b93a1"))
    elif lo >= 10:
        spots = [(30, 8), (215, 4), (120, 14), (268, 20), (70, 24), (165, 0)]
        for x, y in spots[:max(1, min(6, int(lo / 14)))]:
            S.append(_cloud(x, y, 1.9, "#d1d5db"))
    p = precip_info(m)
    if p and m["pop"] >= 20:
        snow = p["kind"] == "snow" or m["temp_avg"] <= 33
        for i in range(3 + int(m["pop"] / 6)):
            x, y = (i * 47) % 312 + 4, (i * 23) % 38 + 20
            S.append(_flake(x, y) if snow else _drop(x, y))
    if m["fog"]:
        S.append('<rect y="44" width="320" height="18" fill="#e5e7eb" opacity=".6"/>')
    tree = "".join(" L%d %d L%d 62" % (x + 4, 62 - 5 - (x * 7) % 9, x + 8) for x in range(0, 320, 8))
    S.append('<path fill="#111827" d="M0 70 L0 62%s L320 70Z"/></svg>' % tree)
    return "".join(S)


def chart_data(g, now, hours=48):
    out = []
    for k in hour_keys(now, hours):
        if k not in g.t or k not in g.ws or k not in g.sky:
            continue
        lay = g.layers.get(k)
        wx = json.dumps(g.wx.get(k)).lower()
        t = g.t[k]
        out.append({"time": k.astimezone(TZ), "t": t, "feel": g.app.get(k, t), "wind": g.ws[k],
                    "gust": g.gust.get(k, g.ws[k]), "wd": g.wd.get(k), "sky": g.sky[k],
                    "pop": g.pop.get(k, 0), "lay": lay,
                    "snow": "snow" in wx or (t <= 33 and g.pop.get(k, 0) >= 30),
                    "fog": "fog" in wx, "thunder": g.thunder.get(k, 0)})
    return out


def meteogram(hrs, events):
    """Inline SVG chart: icons, temperature, clouds by height, rain/snow chance, wind."""
    if len(hrs) < 6:
        return ""
    W, L, R = 360, 30, 6
    t0 = hrs[0]["time"]
    span = (hrs[-1]["time"] - t0).total_seconds() / 3600 + 1
    X = lambda dt: L + (W - L - R) * (dt - t0).total_seconds() / 3600 / span
    bw = (W - L - R) / span
    S, H = [], 430
    def txt(x, y, s, cls="ax", anchor="middle"):
        S.append('<text x="%.1f" y="%.1f" class="%s" text-anchor="%s">%s</text>' % (x, y, cls, anchor, s))
    def line(x1, y1, x2, y2, cls):
        S.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="%s"/>' % (x1, y1, x2, y2, cls))

    # daylight yellow, night dark
    day = t0.date() - timedelta(days=1)
    sun = []
    while day <= hrs[-1]["time"].date():
        r0, s0 = sun_times(day)
        r1, _ = sun_times(day + timedelta(days=1))
        for start, end, cls in ((r0, s0, "daylight"), (s0, r1, "night")):
            a, b = max(X(start), L), min(X(end), W - R)
            if b > a:
                S.append('<rect x="%.1f" y="18" width="%.1f" height="%d" class="%s"/>' % (a, b - a, H - 36, cls))
        day += timedelta(days=1)
        sun += [("sunrise", r0), ("sunset", s0)]

    for name, when in sun:
        if L < X(when) < W - R:
            line(X(when), 40, X(when), 388, "sun")

    # day names, hour ticks, weather icons
    for h in hrs:
        hr, x = h["time"].hour, X(h["time"])
        if hr == 0:
            line(x, 4, x, H - 18, "grid")
        if hr == 12 and L + 12 < x < W - 20:
            txt(x, 12, h["time"].strftime("%A"), "day")
        if hr % 6 == 0 and x < W - R - 6:
            txt(x, H - 5, {0: "12a", 6: "6a", 12: "12p", 18: "6p"}[hr])
        if hr % 4 == 2 and x < W - R - 10:
            S.append('<use href="#i-%s" x="%.1f" y="19" width="19" height="19"/>' % (icon_name(h), x - 6))

    # temperature
    top, bot = 46, 128
    vals = [h["t"] for h in hrs] + [h["feel"] for h in hrs]
    lo, hi = min(vals) - 3, max(vals) + 5
    Y = lambda v: bot - (bot - top) * (v - lo) / (hi - lo)
    step = 5 if hi - lo <= 25 else 10
    v = math.ceil(lo / step) * step
    while v <= hi:
        line(L, Y(v), W - R, Y(v), "grid"); txt(L - 3, Y(v) + 3, "%d\u00b0" % v, "ax", "end")
        v += step
    for key, cls in (("feel", "feel"), ("t", "temp")):
        S.append('<polyline class="%s" points="%s"/>' % (
            cls, " ".join("%.1f,%.1f" % (X(h["time"]), Y(h[key])) for h in hrs)))
    for d in sorted({h["time"].date() for h in hrs}):
        same = [h for h in hrs if h["time"].date() == d]
        if len(same) < 12:
            continue
        for h in (max(same, key=lambda x: x["t"]), min(same, key=lambda x: x["t"])):
            txt(min(max(X(h["time"]), L + 10), W - 14), Y(h["t"]) - 4, "%d\u00b0" % round(h["t"]), "val")
    txt(L, 138, "Temperature (solid), feels like (dashed)", "lbl", "start")

    # clouds by height
    has = all(h["lay"] for h in hrs)
    bands = [("High", 2), ("Mid", 1), ("Low", 0)] if has else [("All", None)]
    y = 146
    bh = 20 if has else 60
    for name, i in bands:
        S.append('<rect x="%d" y="%d" width="%d" height="%d" class="sky"/>' % (L, y, W - L - R, bh - 1))
        for h in hrs:
            pct = h["sky"] if i is None else h["lay"][i]
            if pct >= 8:
                S.append('<rect x="%.2f" y="%d" width="%.2f" height="%d" class="cloud" opacity="%.2f"/>'
                         % (X(h["time"]), y, bw + .3, bh - 1, min(pct, 100) / 100 * .95))
        txt(L - 3, y + bh / 2 + 3, name, "ax", "end")
        y += bh
    txt(L, 216, "Clouds: solid = overcast, empty = open sky", "lbl", "start")

    # rain / snow chance
    top, bot = 224, 270
    for p in (50, 100):
        yy = bot - (bot - top) * p / 100
        line(L, yy, W - R, yy, "grid"); txt(L - 3, yy + 3, "%d%%" % p, "ax", "end")
    line(L, bot, W - R, bot, "grid")
    for h in hrs:
        if h["pop"] >= 5:
            hh = (bot - top) * h["pop"] / 100
            S.append('<rect x="%.2f" y="%.1f" width="%.2f" height="%.1f" class="%s"/>'
                     % (X(h["time"]), bot - hh, max(bw - 1, 1), hh, "snow" if h["snow"] else "rain"))
    txt(L, 281, "Chance of rain (blue) or snow (purple)", "lbl", "start")

    # wind
    top, bot = 306, 370
    wmax = max(20, math.ceil(max(h["gust"] for h in hrs) / 10) * 10)
    Yw = lambda v: bot - (bot - top) * v / wmax
    for v in range(0, wmax + 1, 10 if wmax <= 40 else 20):
        line(L, Yw(v), W - R, Yw(v), "grid"); txt(L - 3, Yw(v) + 3, "%d" % v, "ax", "end")
    for key, cls in (("gust", "gust"), ("wind", "wind")):
        S.append('<polyline class="%s" points="%s"/>' % (
            cls, " ".join("%.1f,%.1f" % (X(h["time"]), Yw(h[key])) for h in hrs)))
    for h in hrs:
        if h["time"].hour % 4 == 2 and h["wd"] is not None:      # arrow points where the wind is going
            S.append('<path class="arrow" transform="translate(%.1f,296) rotate(%d)" '
                     'd="M0,-6 L3.5,0 L1,0 L1,6 L-1,6 L-1,0 L-3.5,0Z"/>' % (X(h["time"]), (h["wd"] + 180) % 360))
    txt(L, 381, "Wind mph (blue), gusts (green). Arrows: blowing toward", "lbl", "start")

    # sunrise / sunset markers, with color score on the two forecast events
    scores = {(e["name"], e["when"].date()): e["color"] for e in events if e["color"] is not None}
    for name, when in sun:
        x = X(when)
        if not (L < x < W - R):
            continue
        c = scores.get((name, when.date()))
        lab = "\u25b2" if name == "sunrise" else "\u25bc"
        txt(x, 398, "%s %s" % (lab, clock(when)), "suntx")
        if c is not None:
            txt(x, 409, "color %d" % c, "suntx")
    return ('<svg viewBox="0 0 %d %d" role="img" aria-label="48 hour forecast chart">%s</svg>'
            % (W, H, "".join(S)))


HTML_CSS = """
:root{--bg:#f4f1ea;--card:#fff;--ink:#1d2430;--mute:#667085;--line:#e3ded2;--accent:#b4531c;
--good:#1f7a4d;--ok:#a8740f;--low:#6b7280;--warn:#b42318;--warnbg:#fdecea;--sky:#f7fbff;--cloud:#4b5563}
@media (prefers-color-scheme:dark){:root{--bg:#12151b;--card:#1b2029;--ink:#e8eaee;--mute:#9aa3b2;
--line:#2b3340;--accent:#f0a36b;--good:#52c28a;--ok:#e0b052;--low:#8b94a3;--warn:#ff8a7a;--warnbg:#3a1f1c;
--sky:#12203a;--cloud:#c3cad6}.night{fill:#000!important;opacity:.45!important}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:720px;margin:0 auto;padding:14px 10px 40px}
h1{font-size:20px;margin:6px 4px 2px}h2{font-size:13px;letter-spacing:.08em;text-transform:uppercase;
color:var(--mute);margin:20px 4px 8px}
.sub{color:var(--mute);font-size:13px;margin:0 4px 10px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:12px 14px;margin:10px 0}
.chart{padding:6px 4px}svg{width:100%;height:auto;display:block}
.watch{background:var(--warnbg);color:var(--warn);border-radius:12px;padding:10px 12px;margin:8px 0;
font-size:14px;font-weight:600}
.head{display:flex;gap:10px;align-items:center;font-weight:700}
.pill{min-width:54px;text-align:center;border-radius:12px;padding:5px 4px;color:#fff;font-weight:700;
line-height:1.1}.pill small{display:block;font-weight:500;font-size:10px}
.head{margin-bottom:8px}.h{background:var(--warn)}.g{background:var(--good)}.o{background:var(--ok)}.l{background:var(--low)}
h3{font-size:12px;letter-spacing:.06em;text-transform:uppercase;color:var(--accent);margin:12px 0 4px}
table{border-collapse:collapse;width:100%;font-size:14px}td{padding:3px 0;vertical-align:top}
td:first-child{color:var(--mute);width:110px;padding-right:8px}
.afd p{margin:6px 0;font-size:15px}.small{font-size:12px;color:var(--mute)}
details summary{cursor:pointer;color:var(--accent);font-size:14px}
svg text{fill:var(--mute);font-size:9px;font-family:inherit}svg .day{font-size:11px;font-weight:700;fill:var(--ink)}
svg .lbl,svg .val{paint-order:stroke;stroke:var(--card);stroke-width:3px}svg .val{font-size:10px;font-weight:700;fill:var(--ink)}svg .icon{font-size:13px}svg .lbl{font-size:9px}
svg .suntx{fill:var(--accent);font-size:8.5px;font-weight:700}
.night{fill:#0f172a;opacity:.13}.daylight{fill:#facc15;opacity:.17}
.scene{border-radius:10px;margin:2px 0 8px}.scene path,.scene ellipse,.scene circle{vector-effect:none}
.strip{display:flex;gap:4px;margin:2px 0 10px}.strip div{flex:1;text-align:center;font-size:11px;color:var(--mute);
background:rgba(250,204,21,.13);border-radius:10px;padding:6px 0 5px}.strip svg{width:34px;height:34px;margin:0 auto;
overflow:visible}.strip b{display:block;color:var(--ink);font-size:12px}.grid{stroke:var(--line);stroke-width:1}
.sun{stroke:var(--accent);stroke-width:1;stroke-dasharray:2 3}
.temp{fill:none;stroke:#e03e2f;stroke-width:2.2}.feel{fill:none;stroke:#e03e2f;stroke-width:1;stroke-dasharray:3 3}
.sky{fill:var(--sky);stroke:var(--line)}.cloud{fill:var(--cloud)}.rain{fill:#2f6fed}svg rect.snow{fill:#9b6bd6}
.wind{fill:none;stroke:#3b82f6;stroke-width:2}.gust{fill:none;stroke:#2f8f83;stroke-width:1.3}
.arrow{fill:var(--ink)}
"""


def render_html(doc, url=None):
    from html import escape as e
    def table(rows):
        return "<table>%s</table>" % "".join("<tr><td>%s</td><td>%s</td></tr>" % (e(a), e(b)) for a, b in rows)
    H = ['<!doctype html><html lang="en"><head><meta charset="utf-8">'
         '<meta name="viewport" content="width=device-width,initial-scale=1">'
         '<meta name="robots" content="noindex"><title>Photo conditions</title>'
         '<style>%s</style></head><body><main>' % HTML_CSS]
    H.append(icon_defs())
    H.append("<h1>Photo conditions</h1><p class='sub' id='up' data-t='%d'>%s</p>"
             % (int(doc["now"].timestamp()),
                e(doc["now"].strftime("Updated %a %b %d, %I:%M %p").replace(" 0", " "))))
    if doc["sample"]:
        H.append('<div class="watch">SAMPLE DATA (%s): not a real forecast</div>' % e(doc["sample"]))
    afd = doc["afd"]
    H.append("<h2>Forecast discussion</h2><div class='card afd'>")
    if afd:
        paras = [x.lstrip("- ") for x in afd[1:]]
        H.append("".join("<p>%s</p>" % e(x) for x in paras[:2]))
        if paras[2:]:
            H.append("<details><summary>More</summary>%s</details>"
                     % "".join("<p>%s</p>" % e(x) for x in paras[2:]))
        H.append("<div class='small'>%s</div>" % e(afd[0].rstrip(":")))
    else:
        H.append("<p>Not available on this run.</p>")
    H.append("</div>")
    for w in doc["page_watches"]:
        H.append('<div class="watch">%s</div>' % e(w))
    svg = meteogram(doc["chart"], doc["cards"])
    if svg:
        H.append("<h2>Next 48 hours</h2><div class='card chart'>%s</div>" % svg)
    for c in doc["cards"]:
        H.append("<div class='card'><div class='head'><div class='pill %s'>%s<small>%s</small></div>"
                 "<div>%s<div class='small'>%s</div></div></div>%s%s</div>"
                 % (c["cls"], e(c["badge"]), c["small"], e(c["title"]), e(c["sub"]), c["art"], table(c["rows"])))
    H.append("<h2>Times</h2><div class='card'>")
    for head, lines in doc["times"]:
        H.append("<h3>%s</h3><div class='small'>%s</div>"
                 % (e(re.sub(r" \(sun toward.*\)", "", head)), "<br>".join(e(x) for x in lines)))
    H.append("</div>")
    if "MISSING" in doc["data"]:
        H.append("<p class='small'>%s</p>" % e(doc["data"]))
    H.append("<script>var u=document.getElementById('up'),h=(Date.now()/1000-u.dataset.t)/3600;"
             "if(h>5){u.className='watch';u.textContent+=' \\u2014 '+Math.round(h)+' hours old';}</script>")
    H.append("</main></body></html>")
    return "".join(H)


# ---------- sample data (offline test only) ----------
SAMPLES = {   # temp C, dew C, wind km/h, total sky %, pop %, rain mm/h evening, vis m, fog text, low/mid/high %
    "clear":    (3.0, -1.0, 8, 5, 0, 0.0, 16000, None, (0, 0, 5)),
    "colorful": (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),
    "blocked":  (6.0, 2.0, 10, 90, 10, 0.0, 16000, None, (90, 30, 20)),
    "wet":      (7.0, 6.5, 8, 100, 60, 1.0, 3000, None, (95, 80, 30)),
    "fog":      (4.5, 4.0, 5, 100, 20, 1.0, 400, "fog", (100, 50, 20)),
    "marginal": (3.0, 1.0, 8, 4, 0, 0.0, 14500, None, (0, 0, 4)),
    "nolayers": (3.0, 1.0, 8, 45, 0, 0.0, 14500, None, None),
    "horizon":  (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),
    "clearing": (4.0, 0.0, 10, 40, 10, 1.0, 16000, None, (10, 30, 50)),
    "crossed":  (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),
    "hazy":     (5.0, 3.0, 8, 70, 5, 0.0, 16000, None, (5, 10, 80)),
    "stormy":   (9.0, 8.0, 32, 100, 90, 4.0, 5000, "rain", (90, 90, 60)),
    "calm":     (-1.0, -3.0, 3, 20, 0, 0.0, 16000, None, (0, 5, 10)),
}
SAMPLE_X = {"horizon": {"path_low": 85}, "clearing": {"pslope": 0.5},
            "crossed": {"wd": 120, "up": 220},
            "stormy": {"pslope": -0.7, "gust": 55}, "hazy": {"pslope": -0.4},
            "calm": {"pslope": 0.1, "p0": 1028}}


def sample_data(now, kind, events):
    tc, dc, wk, sk, pp, rain, vis, fog, lay = SAMPLES[kind]
    x = SAMPLE_X.get(kind, {})
    start = datetime(now.year, now.month, now.day, tzinfo=TZ).astimezone(UTC) - timedelta(hours=30)
    hrs = [start + timedelta(hours=i) for i in range(130)]
    def series(fn):
        return {"values": [{"validTime": h.strftime("%Y-%m-%dT%H:%M:%S+00:00") + "/PT1H",
                            "value": fn(h)} for h in hrs]}
    wxv = ([{"weather": fog, "intensity": "moderate" if kind == "stormy" else None, "coverage": "likely"}]
           if fog else None)
    grid = {"temperature": series(lambda d: tc), "dewpoint": series(lambda d: dc),
            "apparentTemperature": series(lambda d: tc - (3 if wk > 20 else 0)),
            "windSpeed": series(lambda d: wk), "windGust": series(lambda d: x.get("gust", wk * 1.4)),
            "windDirection": series(lambda d: x.get("wd", 270)),
            "skyCover": series(lambda d: sk),
            "probabilityOfPrecipitation": series(lambda d: pp),
            "probabilityOfThunder": series(lambda d: 10),
            "quantitativePrecipitation": series(lambda d: rain if d.astimezone(TZ).hour >= 18 else 0.0),
            "visibility": series(lambda d: vis),
            "ceilingHeight": series(lambda d: 800 if sk >= 90 else None),
            "weather": series(lambda d: wxv)}
    layers = {h: lay for h in hrs} if lay else {}
    p0 = x.get("p0", 1010)
    extras = {"pmsl": {h: p0 + x.get("pslope", 0.0) * i for i, h in enumerate(hrs)},
              "w300": {h: x.get("up", 270) for h in hrs}, "w850": {h: x.get("wd", 270) for h in hrs}}
    pl = x.get("path_low", lay[0] if lay else 0)
    path = {n: {km: {h: pl for h in hrs} for km in PATH_W} for n, _ in events}
    aq = {h: (0.12, 6.0) for h in hrs}
    obs = {"station": "KOWD", "time": now - timedelta(minutes=9), "temp": 38.0, "dew": 33.0, "wind": 4.0,
           "wdir": 270, "gust": None, "vis": 10.0, "press": 1016.0, "clouds": ["FEW 25000 ft"],
           "text": "Mostly Clear"}
    afd = {"issued": now.astimezone(UTC).isoformat(),
           "text": (".SYNOPSIS...\nHigh pressure builds in.\n\n.SHORT TERM /TONIGHT THROUGH MONDAY/...\n"
                    "Clear skies tonight with light winds will allow for radiational cooling. Some patchy "
                    "valley fog is possible toward daybreak near the Connecticut River.\n\n"
                    "Temperatures bottom out in the 20s inland. Nothing else of note here.\n\n"
                    "Increasing high clouds Monday afternoon ahead of the next system, with sunshine early.\n&&\n\n"
                    ".LONG TERM /MONDAY NIGHT THROUGH SATURDAY/...\nRain arrives Tuesday.\n")}
    return grid, layers, extras, path, aq, obs, afd


def append_log(path, row):
    header = ["date", "predicted", "score", "actual", "color_1to5", "fog_yn"]
    rows = []
    if os.path.exists(path):
        with open(path, newline="") as fh:
            rows = list(csv.reader(fh))
    if not rows:
        rows = [header]
    elif len(rows[0]) < len(header):                       # upgrade an older 4-column log
        rows = [header] + [r + [""] * (len(header) - len(r)) for r in rows[1:]]
    if any(r and r[0] == row[0] for r in rows[1:]):        # one row per target date (first run wins)
        return
    rows.append(row)
    with open(path, "w", newline="") as fh:
        csv.writer(fh).writerows(rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample", choices=sorted(SAMPLES), help="offline test scenario")
    ap.add_argument("--now", help='pretend local time, "YYYY-MM-DD HH:MM" (testing)')
    ap.add_argument("--ntfy"); ap.add_argument("--log")
    ap.add_argument("--html", help="also write a mobile-friendly web page to this path")
    ap.add_argument("--click", help="page URL: ntfy notification opens it when tapped")
    ap.add_argument("--min-score", type=int, default=0,
                    help="only push to ntfy if the headline score is at least this")
    ap.add_argument("--date", help="both events on this local date YYYY-MM-DD")
    a = ap.parse_args()

    now = datetime.strptime(a.now, "%Y-%m-%d %H:%M").replace(tzinfo=TZ) if a.now else datetime.now(TZ)
    date = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else None
    events = pick_events(now, date)
    if a.sample:
        grid, layers, extras, path, aq, obs, afd = sample_data(now, a.sample, events)
    else:
        grid, layers = fetch_grid(), fetch_layers()
        extras, path = fetch_extras(), fetch_path(path_points(events))
        aq, obs, afd = fetch_aq(), fetch_obs(), fetch_afd()
    doc, headline, summary, first_score, first_date, fog = build(
        grid, layers, now, events, extras, path, aq, obs, afd, a.sample)
    print(render_text(doc))
    if a.html:
        os.makedirs(os.path.dirname(os.path.abspath(a.html)), exist_ok=True)
        with open(a.html, "w", encoding="utf-8") as fh:
            fh.write(render_html(doc, a.click))
    short = render_short(doc, a.click)

    if a.ntfy and headline >= a.min_score:
        body = short.encode("utf-8")
        if len(body) > 3900:                                # ntfy messages are capped near 4 KB
            body = body[:3900].rsplit(b"\n", 1)[0] + b"\n(trimmed)"
        urllib.request.urlopen(urllib.request.Request(
            "https://ntfy.sh/" + a.ntfy, data=body,
            headers=dict({"Title": "Photo conditions"}, **({"Click": a.click} if a.click else {}))), timeout=30)
    if a.log and not a.sample:
        append_log(a.log, [first_date.isoformat(), summary, first_score, "", "", ""])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("forecast failed: %s" % e, file=sys.stderr)
        sys.exit(1)
