#!/usr/bin/env python3
"""Photo-conditions forecast for Norfolk, MA, in plain language (v4).

For the next two sunrise/sunset shoots it says: what the light will be like for
a few hours after sunrise / before sunset (direct sun, big passing clouds,
filtered, overcast), the blue hour / golden hour / afterglow times, how good the
sky color odds are, whether to include or exclude the sky, and woods vs open.
Fog, frost, wind, snow, clearing-storm and weather-change signals are called out
only when there is a real chance.

Data (all free, no keys):
  NWS hourly grid: temperature, dewpoint, wind, rain, visibility, sky cover.
  Open-Meteo: cloud by height (low/mid/high), cloud along the sun direction
    (horizon check), pressure trend, upper-level wind. Each piece fails on its
    own and the output says which pieces were missing.

Usage:
  python forecast.py                       # next two sunrise/sunset events from now
  python forecast.py --date 2026-11-29     # both events on that local date
  python forecast.py --sample colorful     # offline test (see SAMPLES)
  python forecast.py --now "2026-11-28 14:12"   # pretend local time (testing)
  python forecast.py --ntfy TOPIC          # also push to ntfy.sh/TOPIC
  python forecast.py --ntfy TOPIC --min-score 60   # push only if headline >= 60
  python forecast.py --log log.csv         # append a row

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


def _gmt(t):
    return datetime.fromisoformat(t).replace(tzinfo=UTC)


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
                out[_gmt(t)] = (lo, mi, hi)
        return out
    except Exception as e:
        print("(cloud layers unavailable: %s)" % e, file=sys.stderr)
        return {}


def fetch_extras():
    """Pressure and upper-level wind direction from Open-Meteo. {} on any failure."""
    try:
        q = urllib.parse.urlencode({
            "latitude": LAT, "longitude": LON, "timezone": "GMT", "forecast_days": 5,
            "hourly": "pressure_msl,wind_direction_300hPa,wind_direction_850hPa"})
        h = http_json("https://api.open-meteo.com/v1/forecast?" + q)["hourly"]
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
        self.wd = {k: v for k, v in h("windDirection").items() if v is not None}
        self.sky = {k: v for k, v in h("skyCover").items() if v is not None}
        self.pop = {k: v for k, v in h("probabilityOfPrecipitation").items() if v is not None}
        self.qpf = {k: v for k, v in h("quantitativePrecipitation").items() if v is not None}
        self.vis = {k: v for k, v in h("visibility").items() if v is not None}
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


def clock(dt): return dt.strftime("%I:%M").lstrip("0")
def clock_p(dt): return dt.strftime("%I:%M %p").lstrip("0")


def rng(a, b):
    """'6:51-9:51 AM' or '10:30 AM-1:30 PM'."""
    if a.strftime("%p") == b.strftime("%p"):
        return "%s-%s" % (clock(a), clock_p(b))
    return "%s-%s" % (clock_p(a), clock_p(b))


# ---------- metrics ----------
def rel_humidity(t_f, td_f):
    tc, dc = (t_f - 32) * 5 / 9, (td_f - 32) * 5 / 9
    return 100 * math.exp(17.625 * dc / (243.04 + dc) - 17.625 * tc / (243.04 + tc))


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
    m["rh"] = rel_humidity(m["temp_avg"], m["temp_avg"] - m["gap"])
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


# ---------- plain-language wording ----------
def light_label(m, elev):
    """What the light is like in one hour: (words, where it works best)."""
    warm = ", low and warm" if elev < 15 else ""
    if m["snow"] and m["pop"] >= 40:
        return "Snow falling: muted, soft light", "woods"
    if m["pop"] >= 50 or m["qpf"] >= 0.5:
        return "Rain likely: dull, wet light", "under tree cover"
    if m["fog"] or (m["vis_min"] is not None and m["vis_min"] < 1):
        return "Fog or mist: soft, glowing light", "woods or valleys"
    sky, lo, mi, hi = m["sky"], m["low"], m["mid"], m["high"]
    if sky >= 90:
        return "Solid overcast: flat, shadowless light", "woods"
    if lo is not None and sky >= 25 and lo < 20 and mi < 20 and hi >= 50:
        return "Thin high cloud: hazy filtered sun, soft shadows" + warm, "woods or open"
    if sky >= 70:
        return "Mostly cloudy: filtered light, brief sun breaks", "woods, or open if the sun breaks"
    if sky >= 40:
        return "Sun and big passing clouds: light flicks on and off" + warm, "open ground, wait for light patches"
    if sky >= 15:
        return "Mostly sunny, a few clouds: strong direct light" + warm, "open ground"
    return "Direct sun, clear sky" + warm, "open ground and ridgelines; woods get harsh dapples"


def daylight_lines(g, name, when):
    """A few hours of light after sunrise / before sunset, merged into plain ranges."""
    if name == "sunrise":
        a, b = when, when + timedelta(hours=3)
    else:
        a, b = when - timedelta(hours=3), when
    runs = []
    for k in hour_keys(a, 5):
        s = max(k.astimezone(TZ), a); e = min(k.astimezone(TZ) + timedelta(hours=1), b)
        if e <= s: continue
        try:
            m = window_metrics(g, [k])
        except RuntimeError:
            continue
        words, where = light_label(m, sun_pos(s + (e - s) / 2)[0])
        if runs and runs[-1][2] == words:
            runs[-1][1] = e
        else:
            runs.append([s, e, words, where])
    return [" %s  %s -> %s" % (rng(s, e), w, wh) for s, e, w, wh in runs]


def sky_call(m, color, eff_low, direction, name, pl=None):
    """(state, headline, detail) for include/exclude the sky."""
    after = "pre-dawn glow" if name == "sunrise" else "afterglow"
    clear = m["sky"] < 20 or (m["low"] is not None and max(m["low"], m["mid"], m["high"]) < 15)
    overcast = m["sky"] >= 85 or (eff_low is not None and eff_low >= 70)
    if m["pop"] >= 50 or m["qpf"] >= 0.5:
        return ("wet", "EXCLUDE the sky",
                "Rain likely: gray sky and wet light. Stay under tree cover and protect the gear.")
    if m["fog"] or (m["vis_min"] is not None and m["vis_min"] < 1):
        return ("mist", "EXCLUDE the sky",
                "Mist separates the tree layers. Shoot woods and valleys, not the sky.")
    if overcast:
        return ("overcast", "EXCLUDE the sky",
                "Blank gray sky will blow out. Go into the woods: soft even light suits hemlocks, "
                "streams and leaves. CPL cuts glare on wet leaves and water.")
    if pl is not None and pl >= 50:
        return ("gamble", "SKY IS A GAMBLE",
                "Low cloud on the sun side may block the light. Set up anyway but keep a woods or "
                "hillside fallback, and decide at the afternoon/pre-dawn sky check.")
    if color >= 65:
        return ("epic", "INCLUDE the sky",
                "Give it half the frame or more, from an open spot with a clear view %s. 16-35, "
                "tripod, bracket exposures, and keep shooting through the %s." % (direction, after))
    if color >= 40:
        return ("some", "INCLUDE some sky",
                "Give it a third of the frame and watch whether the clouds light up. If it fizzles, "
                "turn around for warm light on hillsides and tree trunks.")
    if clear:
        return ("clear", "EXCLUDE most of the sky",
                "Plain empty sky. Shoot warm side light on hillsides, trunks and stone walls; "
                "80-400 compression on lit tree edges. Keep only a thin strip of glowing horizon.")
    return ("maybe", "SKY IS OPTIONAL",
            "Some cloud but weak color odds. Frame the sky only if it lights up; otherwise shoot the land.")


def horizon_words(pl, per, direction):
    if pl is None:
        return None
    state = "clear" if pl < 20 else "partly blocked" if pl < 50 else "BLOCKED"
    detail = "/".join("%d" % per[k] for k in sorted(per))
    return "Horizon toward the sun (%s): %s (low cloud %s%% at %s km)" % (
        direction, state, detail, "/".join(str(k) for k in sorted(per)))


def air_words(m):
    rh = m["rh"]
    kind = "crisp and dry" if rh < 60 else "average" if rh < 85 else "humid, colors muted"
    return "Air: %s (RH %d%%)" % (kind, round(rh))


def pattern_words(extras, key):
    """Big-picture tendency from sea-level pressure and 850 hPa wind origin (rough rules of thumb)."""
    if not extras: return None
    bits = []
    p = extras.get("pmsl", {}).get(key)
    if p is not None:
        bits.append("high pressure, stable and slow-changing (clear nights can bring fog)" if p >= 1022
                    else "low pressure, unsettled with faster changes" if p <= 1008
                    else "moderate pressure")
    d = extras.get("w850", {}).get(key)
    if d is not None:
        if d >= 285 or d < 20:
            bits.append("cold dry air from the N/NW: clear and crisp")
        elif d < 170:
            bits.append("air off the ocean: damp, low cloud and mist risk")
        else:
            bits.append("milder moist air from the S/W: more cloud, rain if a front is near")
    return "Pattern: " + "; ".join(bits) if bits else None


def event_lines(g, name, when, now, m, color, drama, pl, per, az, air, marks, spots_state_fn, pattern=None):
    d = compass(az)
    eff = None if m["low"] is None else (m["low"] if pl is None else 0.35 * m["low"] + 0.65 * pl)
    state, head, detail = sky_call(m, color, eff, d, name, pl)
    precip = ("rain likely (%d%%)" % m["pop"] if m["pop"] >= 40
              else "slight rain chance" if m["pop"] >= 20 else "dry")
    wind = ("fine for a tripod" if m["wind"] < 10 else "breezy: weight the tripod" if m["wind"] < 15
            else "windy: expect shake")
    L = ["%s %s, %s %s" % (name.upper(), day_word(when, now), when.strftime("%a %b"), when.day),
         "Sky color: %d/100, %s" % (color, color_words(color)),
         "Sky in shot: %s. %s" % (head, detail)]
    spots = SPOTS[spots_state_fn(state, name)]
    L.append("Go: %s. Alt: %s" % (spots[0], spots[1]))
    L.append("Times:")
    if name == "sunrise":
        if marks["blue"] and marks["glow"]:
            L.append(" Blue hour %s-%s (sun still below the horizon)" % (clock(marks["blue"]), clock(marks["glow"])))
        if marks["glow"]:
            L.append(" Pre-sunrise glow %s-%s" % (clock(marks["glow"]), clock(when)))
        tail = []
        if marks["golden_end"]: tail.append("golden light until %s" % clock(marks["golden_end"]))
        if marks["clear"]: tail.append("sun clears trees/hills ~%s" % clock(marks["clear"]))
        L.append(" SUNRISE %s%s" % (clock(when), (", " + ", ".join(tail)) if tail else ""))
    else:
        tail = []
        if marks["clear"]: tail.append((marks["clear"], "sun sinks to tree/hill height ~%s" % clock(marks["clear"])))
        if marks["golden"]: tail.append((marks["golden"], "golden light from %s" % clock(marks["golden"])))
        if tail: L.append(" " + ", ".join(t for _, t in sorted(tail)).capitalize())
        L.append(" SUNSET %s (sun drops behind the horizon)" % clock(when))
        if marks["after_end"]:
            L.append(" Afterglow %s-%s: color often peaks 10-20 min after sunset" % (clock(when), clock(marks["after_end"])))
        if marks["after_end"] and marks["blue_end"]:
            L.append(" Blue hour %s-%s" % (clock(marks["after_end"]), clock(marks["blue_end"])))
    hz = horizon_words(pl, per, d)
    if hz: L.append(hz)
    if m["low"] is not None:
        L.append("Cloud low/mid/high: %d/%d/%d%%. %s" % (m["low"], m["mid"], m["high"], air_words(m)))
    else:
        L.append("Sky cover %d%%. %s" % (m["sky"], air_words(m)))
    if pattern: L.append(pattern)
    L.append("Light %s:" % ("after sunrise" if name == "sunrise" else "before sunset"))
    L += daylight_lines(g, name, when)
    line = "Wind %.0f mph (%s), %.0fF, %s" % (m["wind"], wind, m["temp_avg"], precip)
    if m["vis_min"] is not None and m["vis_min"] < 5:
        line += ", vis %.1f mi" % m["vis_min"]
    L.append(line)
    if name == "sunset":
        L.append("Afternoon check: look %s about 90 min before sunset. A low cloud bank on the horizon means skip it. Then check live satellite (Windy app, Satellite layer): is the cloud edge clearing toward you? Chase openings up to an hour away." % d)
    return L


def where_spots(state, name):
    if state in ("overcast", "wet"): return "soft"
    if state == "mist": return "fog_woods"
    return name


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


def build(grid_json, layers, now, events, extras=None, path=None, sample=None):
    extras, path = extras or {}, path or {}
    g = Grid(grid_json, layers)
    out, scored = [], []
    if sample: out.append("*** SAMPLE DATA (%s): NOT A REAL FORECAST ***" % sample)
    out.append("PHOTO CONDITIONS - %s" % now.strftime("%a %b %d, %I:%M %p").replace(" 0", " "))
    notes = []
    mets = []
    clearing = None

    for name, when in events:
        keys = hour_keys(when - timedelta(hours=1), 3)
        m = window_metrics(g, keys)
        mets.append(m)
        pl, per = path_low(path, name, keys)
        az = sun_pos(when)[1]
        ek = hour_keys(when, 1)[0]
        pchg = None
        if extras.get("pmsl") and ek in extras["pmsl"] and ek - timedelta(hours=6) in extras["pmsl"]:
            pchg = extras["pmsl"][ek] - extras["pmsl"][ek - timedelta(hours=6)]
        prior = [keys[0] - timedelta(hours=i) for i in range(1, 13)]
        rain12 = sum(g.qpf[k] for k in prior if k in g.qpf)
        is_clearing = rain12 >= 1.0 and m["pop"] <= 30 and (pchg is None or pchg >= 1.0)
        if is_clearing and not clearing:
            clearing = (name, when, rain12, pchg)
        air = air_factor(m, is_clearing or (pchg is not None and pchg >= 2))
        eff = None if m["low"] is None else (m["low"] if pl is None else 0.35 * m["low"] + 0.65 * pl)
        color, drama = color_score(m, eff, air)
        scored.append((name, color))
        marks = sun_marks(name, when.date())
        out += [""] + event_lines(g, name, when, now, m, color, drama, pl, per, az, air, marks, where_spots, pattern_words(extras, ek))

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
    if clearing:
        n, w, r12, pc = clearing
        watches.append("CLEARING STORM before %s %s: %.1f mm of rain just ended%s. Clearing skies and "
                       "clean air often give the best light, with clouds changing fast. Go early and stay late."
                       % (n, day_word(w, now), r12, "" if pc is None else ", pressure rising %.1f hPa in 6 h" % pc))
    cw = crossed_winds(g, extras, hour_keys(events[0][1], 1)[0])
    if cw: watches.append(cw)
    wind = max(m["wind"] for m in mets)
    if wind >= 15: watches.append("WINDY: %.0f mph. Tripod shake, no reflections" % wind)
    if any(m["snow"] for m in mets): watches.append("SNOW in the forecast: check for fresh snow on branches")
    if watches:
        out += [""] + watches + ["", "Recheck: 10 p.m. METAR (KBOS/KPVD), 4:30 a.m. gap + wind"]

    have = lambda ok: "ok" if ok else "MISSING"
    out += ["", "Data: NWS ok, cloud layers %s, horizon check %s, pressure/upper wind %s"
            % (have(layers), have(path), have(extras))]

    headline = max([s for _, s in scored] + [fog])
    summary = " ".join("%s%d" % ("sr" if n == "sunrise" else "ss", s) for n, s in scored) + " fog%d" % fog
    return "\n".join(out), headline, summary, scored[0][1], events[0][1].date(), fog


# ---------- sample data (offline test only) ----------
SAMPLES = {   # temp C, dew C, wind km/h, total sky %, pop %, rain mm/h evening, vis m, fog text, low/mid/high %
    "clear":    (3.0, -1.0, 8, 5, 0, 0.0, 16000, None, (0, 0, 5)),
    "colorful": (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),
    "blocked":  (6.0, 2.0, 10, 90, 10, 0.0, 16000, None, (90, 30, 20)),
    "wet":      (7.0, 6.5, 8, 100, 60, 1.0, 3000, None, (95, 80, 30)),
    "fog":      (4.5, 4.0, 5, 100, 20, 1.0, 400, "fog", (100, 50, 20)),
    "marginal": (3.0, 1.0, 8, 4, 0, 0.0, 14500, None, (0, 0, 4)),
    "nolayers": (3.0, 1.0, 8, 45, 0, 0.0, 14500, None, None),
    "horizon":  (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),    # overhead fine, low bank on the path
    "clearing": (4.0, 0.0, 10, 40, 10, 1.0, 16000, None, (10, 30, 50)),   # rain ended, pressure rising
    "crossed":  (5.0, 1.0, 10, 55, 5, 0.0, 16000, None, (10, 20, 60)),    # upper wind crosses surface wind
    "hazy":     (5.0, 3.0, 8, 70, 5, 0.0, 16000, None, (5, 10, 80)),      # thin high cloud: filtered sun
}
SAMPLE_X = {"horizon": {"path_low": 85}, "clearing": {"pslope": 0.5}, "crossed": {"wd": 120, "up": 220}}


def sample_data(now, kind, events):
    tc, dc, wk, sk, pp, rain, vis, fog, lay = SAMPLES[kind]
    x = SAMPLE_X.get(kind, {})
    start = datetime(now.year, now.month, now.day, tzinfo=TZ).astimezone(UTC) - timedelta(hours=30)
    hrs = [start + timedelta(hours=i) for i in range(130)]
    def series(fn):
        return {"values": [{"validTime": h.strftime("%Y-%m-%dT%H:%M:%S+00:00") + "/PT1H",
                            "value": fn(h)} for h in hrs]}
    grid = {"temperature": series(lambda d: tc), "dewpoint": series(lambda d: dc),
            "windSpeed": series(lambda d: wk), "skyCover": series(lambda d: sk),
            "windDirection": series(lambda d: x.get("wd", 270)),
            "probabilityOfPrecipitation": series(lambda d: pp),
            "quantitativePrecipitation": series(lambda d: rain if d.astimezone(TZ).hour >= 18 else 0.0),
            "visibility": series(lambda d: vis),
            "weather": series(lambda d: [{"weather": fog}] if fog else None)}
    layers = {h: lay for h in hrs} if lay else {}
    extras = {"pmsl": {h: 1010 + x.get("pslope", 0.0) * i for i, h in enumerate(hrs)},
              "w300": {h: x.get("up", 270) for h in hrs}, "w850": {h: x.get("wd", 270) for h in hrs}}
    pl = x.get("path_low", lay[0] if lay else 0)
    path = {n: {km: {h: pl for h in hrs} for km in PATH_W} for n, _ in events}
    return grid, layers, extras, path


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
    rows.append(row)
    with open(path, "w", newline="") as fh:
        csv.writer(fh).writerows(rows)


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
    events = pick_events(now, date)
    if a.sample:
        grid, layers, extras, path = sample_data(now, a.sample, events)
    else:
        grid, layers = fetch_grid(), fetch_layers()
        extras, path = fetch_extras(), fetch_path(path_points(events))
    msg, headline, summary, first_score, first_date, fog = build(
        grid, layers, now, events, extras, path, a.sample)
    print(msg)

    if a.ntfy and headline >= a.min_score:
        body = msg.encode("utf-8")
        if len(body) > 3900:                                # ntfy messages are capped near 4 KB
            body = body[:3900].rsplit(b"\n", 1)[0] + b"\n(trimmed)"
        urllib.request.urlopen(urllib.request.Request(
            "https://ntfy.sh/" + a.ntfy, data=body,
            headers={"Title": "Photo conditions"}), timeout=30)
    if a.log and not a.sample:
        append_log(a.log, [first_date.isoformat(), summary, first_score, "", "", ""])


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("forecast failed: %s" % e, file=sys.stderr)
        sys.exit(1)
