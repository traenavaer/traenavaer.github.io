#!/usr/bin/env python3
"""Henter vær, vannstand, bølger og nordlysvarsel for Træna og skriver data.json.

Kilder (åpne data, CC BY 4.0 / offentlig):
  - Kartverket: vannstand (varsel med vær, tidevann, målt)
  - MET Norway: værvarsel (locationforecast) og bølger (oceanforecast)
  - NOAA SWPC: Kp-indeks (nordlysaktivitet)
  - MET Norway: farevarsler (MetAlerts)
  - Reis Nordland: trafikkmeldinger for hurtigbåt og ferge (Træna og NEX 1)

Kjøres av GitHub Actions hver time. Bruker bare Pythons standardbibliotek.
Kontaktinfo til MET settes i miljøvariabelen CONTACT (f.eks. lenken til repoet).
"""
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

OSLO = ZoneInfo("Europe/Oslo")
LAT, LON = 66.50, 12.10          # Træna
WAVE_LAT, WAVE_LON = 66.48, 11.95  # åpent hav like vest for Træna
OUT = os.environ.get("OUT", "site/data.json")
CONTACT = os.environ.get("CONTACT", "https://github.com")
UA = f"vaervarsel-traena/1.0 {CONTACT}"
MOCK_DIR = os.environ.get("MOCK_DIR")  # brukes bare til testing

LEVELS = {"HAT": 303.8, "MHW": 232.9, "MSL": 154.3, "Y1": 328.1, "Y5": 345.4,
          "Y10": 353.1, "Y20": 360.0, "Y100": 374.3, "Y200": 380.0}


def get(url, mock_name):
    if MOCK_DIR:
        with open(os.path.join(MOCK_DIR, mock_name), "rb") as f:
            return f.read()
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read()
            if body[:2] == b"\x1f\x8b":   # noen tjenere sender gzip uansett
                body = gzip.decompress(body)
            return body
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"Klarte ikke å hente {url}: {last}")


def z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def parse_time(s):
    s = s.strip().replace(" ", "T")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------- Kartverket ----------
def fetch_water(now):
    start = now.astimezone(OSLO).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=4)
    f = "%Y-%m-%dT%H:%M"
    url = ("https://vannstand.kartverket.no/tideapi.php?tide_request=locationdata&lang=nb"
           f"&lat={LAT:.2f}&lon={LON:.2f}&refcode=cd&datatype=all&interval=60&dst=1&tzone=1"
           f"&fromtime={start.strftime(f)}&totime={end.strftime(f)}")
    root = ET.fromstring(get(url, "kartverket.xml"))
    series = {}
    for data in root.iter("data"):
        typ = data.get("type")
        vals = {}
        for wl in data:
            if wl.get("value") is None or wl.get("time") is None:
                continue
            vals[parse_time(wl.get("time"))] = float(wl.get("value"))
        if typ:
            series[typ] = vals
    fc, pre, obs = series.get("forecast", {}), series.get("prediction", {}), series.get("observation", {})
    if not fc or not pre:
        raise RuntimeError("Kartverket-svaret manglet forecast eller prediction")
    water = []
    for t in sorted(set(fc) | set(pre)):
        if t not in fc or t not in pre:
            continue
        r = {"t": z(t), "fc": fc[t], "pre": pre[t]}
        if t in obs:
            r["obs"] = obs[t]
        water.append(r)
    return water


# ---------- MET bølger ----------
def fetch_waves(now):
    url = f"https://api.met.no/weatherapi/oceanforecast/2.0/complete?lat={WAVE_LAT}&lon={WAVE_LON}"
    js = json.loads(get(url, "ocean.json"))
    out = []
    for step in js["properties"]["timeseries"]:
        t = parse_time(step["time"])
        det = step["data"]["instant"]["details"]
        if "sea_surface_wave_height" not in det:
            continue
        if t < now - timedelta(hours=3) or t > now + timedelta(hours=92):
            continue
        out.append({"t": z(t), "hs": det["sea_surface_wave_height"],
                    "dir": det.get("sea_surface_wave_from_direction", 0.0)})
    return out


# ---------- MET vær ----------
def fetch_weather(now):
    url = f"https://api.met.no/weatherapi/locationforecast/2.0/complete?lat={LAT:.2f}&lon={LON:.2f}"
    js = json.loads(get(url, "locationforecast.json"))
    ts = js["properties"]["timeseries"]
    times = [parse_time(s["time"]) for s in ts]
    hourly, six = [], []
    for i, step in enumerate(ts):
        t = times[i]
        if t < now - timedelta(hours=4):   # litt historikk så trykkendring siste 3 t kan vises
            continue
        d = step["data"]
        inst = d["instant"]["details"]
        prev_gap = (t - times[i - 1]) if i > 0 else None
        next_gap = (times[i + 1] - t) if i + 1 < len(ts) else None
        is_hourly = "next_1_hours" in d or prev_gap == timedelta(hours=1) or next_gap == timedelta(hours=1)
        r = {"t": z(t)}
        for src, key in (("wind_speed", "ws"), ("wind_speed_of_gust", "wg"), ("wind_from_direction", "wd"),
                         ("air_pressure_at_sea_level", "p"), ("air_temperature", "ta"),
                         ("cloud_area_fraction", "cl")):
            if src in inst:
                r[key] = inst[src]
        if is_hourly:
            n1 = d.get("next_1_hours")
            if n1:
                if "precipitation_amount" in n1.get("details", {}):
                    r["pr"] = n1["details"]["precipitation_amount"]
                if n1.get("summary", {}).get("symbol_code"):
                    r["sym"] = n1["summary"]["symbol_code"]
            hourly.append(r)
        else:
            n6 = d.get("next_6_hours")
            if not n6:
                continue
            det6 = n6.get("details", {})
            r.pop("wg", None)
            if "precipitation_amount" in det6:
                r["pr"] = det6["precipitation_amount"]
            if "air_temperature_max" in det6:
                r["tmax"] = det6["air_temperature_max"]
            if "air_temperature_min" in det6:
                r["tmin"] = det6["air_temperature_min"]
            if n6.get("summary", {}).get("symbol_code"):
                r["sym"] = n6["summary"]["symbol_code"]
            six.append(r)
    return hourly, six


# ---------- NOAA Kp ----------
def fetch_kp(now):
    url = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
    js = json.loads(get(url, "kp.json"))
    rows = []
    if js and isinstance(js[0], list):          # gammelt format: første rad er overskrifter
        head = js[0]
        for row in js[1:]:
            rows.append(dict(zip(head, row)))
    else:
        rows = js
    out = []
    for r in rows:
        t = parse_time(str(r.get("time_tag")))
        if t < now - timedelta(days=1, hours=3):
            continue
        try:
            kp = float(r.get("kp"))
        except (TypeError, ValueError):
            continue
        out.append({"t": z(t), "kp": kp, "k": str(r.get("observed") or "predicted")})
    return out


# ---------- Netatmo: målinger fra egen værstasjon ----------
# Nøklene ligger som hemmeligheter i GitHub (NETATMO_CLIENT_ID, NETATMO_CLIENT_SECRET, NETATMO_REFRESH_TOKEN).
# Netatmo gir en ny refresh-nøkkel ved hver innlogging. Den nyeste lagres kryptert i .netatmo/rt.enc,
# som arbeidsflyten tar vare på i GitHub sitt mellomlager (actions/cache) til neste kjøring.
NETATMO_FILE = os.path.join(".netatmo", "rt.enc")


def _nt_crypt(data, decrypt):
    args = ["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-a", "-A", "-pass", "env:NETATMO_CLIENT_SECRET"]
    if decrypt:
        args.append("-d")
    r = subprocess.run(args, input=data, capture_output=True, check=True)
    return r.stdout


def _nt_post(url, fields):
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(url, data=body, headers={"User-Agent": UA,
                                 "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        why = ""
        try:
            err = json.loads(e.read())
            why = str(err.get("error") or "")[:40]          # f.eks. invalid_grant / invalid_client, aldri nøkler
        except Exception:  # noqa: BLE001
            pass
        raise RuntimeError(f"Netatmo svarte {e.code} {why}".strip()) from None


def _nt_token():
    cid = (os.environ.get("NETATMO_CLIENT_ID") or "").strip()
    sec = (os.environ.get("NETATMO_CLIENT_SECRET") or "").strip()
    os.environ["NETATMO_CLIENT_SECRET"] = sec
    candidates = []
    if os.path.exists(NETATMO_FILE):
        try:
            candidates.append(_nt_crypt(open(NETATMO_FILE, "rb").read(), True).decode().strip())
        except Exception:  # noqa: BLE001
            pass
    if os.environ.get("NETATMO_REFRESH_TOKEN"):
        candidates.append(re.sub(r"\s+", "", os.environ["NETATMO_REFRESH_TOKEN"]))
    last = None
    for rt in dict.fromkeys(c for c in candidates if c):
        try:
            js = _nt_post("https://api.netatmo.com/oauth2/token", {
                "grant_type": "refresh_token", "refresh_token": rt, "client_id": cid, "client_secret": sec})
        except Exception as e:  # noqa: BLE001
            last = e
            continue
        new_rt = js.get("refresh_token") or rt
        os.makedirs(os.path.dirname(NETATMO_FILE), exist_ok=True)
        with open(NETATMO_FILE, "wb") as f:
            f.write(_nt_crypt(new_rt.encode(), False))
        return js["access_token"]
    raise RuntimeError(f"Fikk ikke logget inn hos Netatmo ({last}). Lag en ny refresh token og legg den i GitHub.")


def fetch_netatmo(now):
    if MOCK_DIR and os.path.exists(os.path.join(MOCK_DIR, "netatmo.json")):
        js = json.loads(get("", "netatmo.json"))
    else:
        if not (os.environ.get("NETATMO_CLIENT_ID") and os.environ.get("NETATMO_CLIENT_SECRET")):
            return None                     # ikke satt opp: hopp stille over
        token = _nt_token()
        req = urllib.request.Request("https://api.netatmo.com/api/getstationsdata",
                                     headers={"User-Agent": UA, "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                js = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"Netatmo svarte {e.code}") from None
    devs = (js.get("body") or {}).get("devices") or []
    if not devs:
        raise RuntimeError("Fant ingen værstasjon på Netatmo-kontoen")
    dev = devs[0]
    out = {}
    ts = lambda s: z(datetime.fromtimestamp(s, timezone.utc)) if s else None  # noqa: E731
    main_d = dev.get("dashboard_data") or {}
    if main_d.get("Pressure") is not None:          # bare lufttrykk fra innendørsmodulen, ikke innetemperatur
        out["p"] = main_d.get("Pressure")
    for m in dev.get("modules") or []:
        dd = m.get("dashboard_data") or {}
        if not dd or m.get("reachable") is False:
            continue
        t = m.get("type")
        if t == "NAModule1":                        # utendørs
            out.update({"ta": dd.get("Temperature"), "rh": dd.get("Humidity"), "t": ts(dd.get("time_utc")),
                        "tmin": dd.get("min_temp"), "tmax": dd.get("max_temp"), "trend": dd.get("temp_trend")})
        elif t == "NAModule3":                      # regnmåler
            out.update({"rain1h": dd.get("sum_rain_1"), "rain24": dd.get("sum_rain_24")})
        elif t == "NAModule2":                      # vindmåler (km/t -> m/s)
            kmh = lambda v: round(v / 3.6, 1) if v is not None else None  # noqa: E731
            out.update({"ws": kmh(dd.get("WindStrength")), "wg": kmh(dd.get("GustStrength")), "wd": dd.get("WindAngle")})
    if out.get("ta") is None:
        raise RuntimeError("Fant ingen utendørsmåling fra Netatmo")
    out["fetched"] = z(now)
    return out


# ---------- MET farevarsler ----------
ALERT_KEYS = ("title", "area", "eventAwarenessName", "event", "riskMatrixColor", "description",
              "consequences", "instruction", "geographicDomain", "triggerLevel", "type")


def fetch_alerts(now):
    url = f"https://api.met.no/weatherapi/metalerts/2.0/current.json?lat={LAT:.2f}&lon={LON:.2f}&lang=no"
    js = json.loads(get(url, "metalerts.json"))
    out = []
    for f in js.get("features", []):
        p = f.get("properties", {})
        if p.get("type") == "Cancel":
            continue
        iv = (f.get("when") or {}).get("interval") or [None, None]
        end = parse_time(iv[1]) if iv[1] else None
        if end and end < now:
            continue
        a = {k: (p.get(k) or "").strip() if isinstance(p.get(k), str) else p.get(k) for k in ALERT_KEYS}
        a["id"] = p.get("id")
        if iv[0]:
            a["start"] = z(parse_time(iv[0]))
        if end:
            a["end"] = z(end)
        out.append(a)
    order = {"Red": 0, "Orange": 1, "Yellow": 2}
    out.sort(key=lambda a: (order.get(a.get("riskMatrixColor"), 3), a.get("start", "")))
    return out


# ---------- Reis Nordland: trafikkmeldinger for båt og ferge ----------
TRAFFIC_URL = "https://trafikkmelding.reisnordland.no/api/Deviations/Full"
# Rutene velges på navn (rutenummer står i navnet), så sommer- og vintervarianter kommer med av seg selv.
TRAFFIC_GROUPS = [
    ("hurtigbat", "Hurtigbåt til og fra Træna", re.compile(r"Helgelandspendelen|Træna lokal|18-191|18-195", re.I)),
    ("ferge", "Ferge Træna–Stokkvågen", re.compile(r"Træna\s*[-–]\s*Stokkvågen|18-192", re.I)),
    ("nex1", "Hurtigbåt Bodø–Sandnessjøen (NEX 1)", re.compile(r"\bNEX\s*1\b|23-731", re.I)),
]


def oslo_time(s):
    """Reis Nordland oppgir norsk lokaltid uten tidssone."""
    if not s:
        return None
    dt = datetime.fromisoformat(s.split(".")[0])
    return dt.replace(tzinfo=OSLO) if dt.tzinfo is None else dt


def fetch_traffic(now):
    js = json.loads(get(TRAFFIC_URL, "traffic.json"))
    if not isinstance(js, list):
        raise RuntimeError("Uventet svar fra Reis Nordland")
    groups = [{"key": k, "title": t, "items": []} for k, t, _ in TRAFFIC_GROUPS]
    for m in js:
        name = str(m.get("Route_Name") or "")
        until = oslo_time(m.get("Published_Until"))
        if until and until < now:
            continue                      # utløpt melding
        for g, (_, _, rx) in zip(groups, TRAFFIC_GROUPS):
            if rx.search(name):
                created = oslo_time(m.get("Created"))
                updated = oslo_time(m.get("LastUpdated")) or created
                text = re.sub(r"\r\n?", "\n", str(m.get("Text") or "")).strip()
                item = {"id": m.get("Id"), "title": str(m.get("Titel") or "").strip(), "text": text,
                        "route": name.strip(), "type": m.get("DeviationType_Name") or ""}
                if created:
                    item["created"] = z(created)
                if updated:
                    item["updated"] = z(updated)
                if until:
                    item["until"] = z(until)
                urls = [u for u in (m.get("Urls") or []) if isinstance(u, (str, dict))]
                if urls and m.get("ShowUrls"):
                    item["urls"] = urls
                g["items"].append(item)
                break
    for g in groups:
        g["items"].sort(key=lambda i: i.get("updated", ""), reverse=True)
    return {"fetched": z(now), "groups": groups}


def main():
    now = datetime.now(timezone.utc)
    if os.environ.get("NOW"):
        now = parse_time(os.environ["NOW"])
    errors = []
    old = {}
    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except Exception:  # noqa: BLE001
        pass

    def attempt(name, fn, fallback):
        try:
            return fn(now)
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {e}")
            return fallback

    water = attempt("vannstand", fetch_water, old.get("water"))
    waves = attempt("bølger", fetch_waves, old.get("waves"))
    wx = attempt("vær", fetch_weather, (old.get("weather"), old.get("weather6")))
    kp = attempt("nordlys", fetch_kp, old.get("kp"))
    traffic = attempt("trafikkmeldinger", fetch_traffic, old.get("traffic"))
    alerts = attempt("farevarsler", fetch_alerts, old.get("alerts"))
    netatmo = attempt("egen værstasjon", fetch_netatmo, old.get("netatmo"))
    if not water:
        print("Ingen vannstandsdata, avbryter.", errors, file=sys.stderr)
        sys.exit(1)
    weather, weather6 = wx

    doc = {"updated": z(now), "station": "Træna (TAZ)", "levels": LEVELS,
           "water": water, "waves": waves or [], "weather": weather or [], "weather6": weather6 or [],
           "kp": kp or []}
    if traffic:
        doc["traffic"] = traffic
    if alerts is not None:
        doc["alerts"] = alerts
    if netatmo:
        doc["netatmo"] = netatmo
    if errors:
        doc["errors"] = errors

    def fut(arr):
        f = [r for r in arr if parse_time(r["t"]) >= now - timedelta(hours=1)]
        return f or arr
    s = {}
    fw = fut(water)
    m = max(fw, key=lambda r: r["fc"]); s.update(maxWater=m["fc"], maxWaterAt=m["t"])
    if waves:
        m = max(fut(waves), key=lambda r: r["hs"]); s.update(maxWave=m["hs"], maxWaveAt=m["t"])
    if weather:
        fa = fut(weather)
        m = max(fa, key=lambda r: r.get("ws", 0)); s.update(maxWind=m.get("ws"), maxWindAt=m["t"])
        g = [r for r in fa if "wg" in r]
        if g:
            m = max(g, key=lambda r: r["wg"]); s.update(maxGust=m["wg"], maxGustAt=m["t"])
    doc["summary"] = s

    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, OUT)
    print(f"Skrev {OUT}: {len(water)} vannstand, {len(doc['waves'])} bølger, "
          f"{len(doc['weather'])}+{len(doc['weather6'])} vær, {len(doc['kp'])} Kp. {s}")
    if errors:
        print("Feil (gamle data beholdt der det gikk):", *errors, sep="\n  ", file=sys.stderr)


if __name__ == "__main__":
    main()
