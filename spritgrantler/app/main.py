"""Spritgrantler – sammelt Spritpreise der E-Control und liefert Live-Daten + Statistik."""
import asyncio
import json
import logging
import math
import os
import random
import sqlite3
import statistics
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from app.nodered import tankalarm_flow
from app.route import Corridor, fetch_route, thin

log = logging.getLogger("spritgrantler")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

API = "https://api.e-control.at/sprit/1.0"
FUELS = ("DIE", "SUP")
TZ = ZoneInfo("Europe/Vienna")
BASE = Path(__file__).parent
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "spritgrantler.db"


# ---------------------------------------------------------------- Konfiguration
def load_config() -> dict:
    cfg = {
        "region": "Österreich",      # "Österreich", "Wien", Bundesland-Name oder Bezirkscodes "901,902"
        "interval_min": 30,          # Abfrageintervall
        "retention_days": 90,        # Löschfrist
        "request_delay_s": 2.5,      # Pause zwischen API-Anfragen (Schutz vor Sperre)
        "center_lat": 48.2082,       # Standardmitte der Karte (Stephansplatz)
        "center_lon": 16.3738,
        "demo": False,               # Demo-Daten statt echter API
    }
    opt = Path("/data/options.json")  # Home-Assistant-App-Optionen
    if opt.exists():
        try:
            cfg.update(json.loads(opt.read_text()))
        except Exception as e:  # noqa: BLE001
            log.warning("options.json nicht lesbar: %s", e)
    for k in list(cfg):
        env = os.environ.get(k.upper())
        if env is not None:
            t = type(cfg[k])
            cfg[k] = env.lower() in ("1", "true", "yes") if t is bool else t(env)
    return cfg


CFG = load_config()
STATE = {"last_round": None, "last_round_obs": 0, "last_error": None, "targets": [], "running": False}


# ---------------------------------------------------------------- Datenbank
def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    con = db()
    con.execute("PRAGMA auto_vacuum=INCREMENTAL")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS stations(
            id INTEGER PRIMARY KEY, name TEXT, address TEXT, postal TEXT, city TEXT,
            lat REAL, lon REAL, opening TEXT, updated INTEGER);
        CREATE TABLE IF NOT EXISTS prices(
            id INTEGER PRIMARY KEY, station_id INTEGER, fuel TEXT, price REAL,
            first_seen INTEGER, last_seen INTEGER);
        CREATE INDEX IF NOT EXISTS ix_prices_sf ON prices(station_id, fuel, last_seen);
        CREATE INDEX IF NOT EXISTS ix_prices_ls ON prices(last_seen);
        CREATE TABLE IF NOT EXISTS rounds(
            ts INTEGER, fuel TEXT, n INTEGER, min REAL, p25 REAL, median REAL,
            PRIMARY KEY(ts, fuel));
        CREATE TABLE IF NOT EXISTS fillups(
            id INTEGER PRIMARY KEY, user_id TEXT, user_name TEXT, ts INTEGER, station_id INTEGER,
            station_name TEXT, lat REAL, lon REAL, fuel TEXT, liters REAL, price REAL,
            market_median REAL, market_min REAL, local_min REAL, local_min_name TEXT,
            day_best REAL, day_best_ts INTEGER, day_final INTEGER DEFAULT 0, created INTEGER);
        CREATE INDEX IF NOT EXISTS ix_fill_user ON fillups(user_id, ts);
        CREATE TABLE IF NOT EXISTS prefs(
            user_id TEXT PRIMARY KEY, default_fuel TEXT, updated INTEGER);
        CREATE TABLE IF NOT EXISTS alarms(
            user_id TEXT PRIMARY KEY, name TEXT, enabled INTEGER DEFAULT 0, notify TEXT, fuels TEXT DEFAULT 'DIE',
            place TEXT DEFAULT 'here', sent TEXT DEFAULT '{}', updated INTEGER);
        """
    )
    try:
        con.execute("ALTER TABLE prefs ADD COLUMN places TEXT")  # Firma usw. je Benutzer
    except sqlite3.OperationalError:
        pass
    con.commit()
    con.close()


def upsert_station(con, s: dict, now: int):
    loc = s.get("location") or {}
    if loc.get("latitude") is None:
        return
    con.execute(
        """INSERT INTO stations(id,name,address,postal,city,lat,lon,opening,updated)
           VALUES(?,?,?,?,?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name, address=excluded.address,
             postal=excluded.postal, city=excluded.city, lat=excluded.lat, lon=excluded.lon,
             opening=excluded.opening, updated=excluded.updated""",
        (s["id"], s.get("name"), loc.get("address"), loc.get("postalCode"), loc.get("city"),
         loc["latitude"], loc["longitude"], json.dumps(s.get("openingHours") or []), now),
    )


def record_price(con, station_id: int, fuel: str, price: float, now: int):
    """Speichert nur Änderungen: gleicher Preis verlängert den bestehenden Eintrag."""
    gap = CFG["interval_min"] * 60 * 3
    row = con.execute(
        "SELECT id, price, last_seen FROM prices WHERE station_id=? AND fuel=? ORDER BY last_seen DESC LIMIT 1",
        (station_id, fuel),
    ).fetchone()
    if row and abs(row["price"] - price) < 1e-6 and now - row["last_seen"] <= gap:
        con.execute("UPDATE prices SET last_seen=? WHERE id=?", (now, row["id"]))
    else:
        con.execute(
            "INSERT INTO prices(station_id,fuel,price,first_seen,last_seen) VALUES(?,?,?,?,?)",
            (station_id, fuel, price, now, now),
        )


def ingest(con, stations: list, fuel: str, now: int) -> dict:
    """Station-Liste der API speichern, gibt {station_id: preis} zurück."""
    seen = {}
    for s in stations or []:
        if not isinstance(s, dict) or "id" not in s:
            continue
        upsert_station(con, s, now)
        for p in s.get("prices") or []:
            if p.get("fuelType") == fuel and p.get("amount"):
                record_price(con, s["id"], fuel, float(p["amount"]), now)
                seen[s["id"]] = float(p["amount"])
    return seen


def pct(vals, q):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * q
    f, c = math.floor(k), math.ceil(k)
    return v[f] if f == c else v[f] + (v[c] - v[f]) * (k - f)


def store_round(con, ts: int, fuel: str, prices: list):
    if not prices:
        return
    con.execute(
        "INSERT OR REPLACE INTO rounds(ts,fuel,n,min,p25,median) VALUES(?,?,?,?,?,?)",
        (ts, fuel, len(prices), min(prices), pct(prices, 0.25), statistics.median(prices)),
    )


def cleanup():
    cut = int(time.time()) - CFG["retention_days"] * 86400
    con = db()
    con.execute("DELETE FROM prices WHERE last_seen < ?", (cut,))
    con.execute("DELETE FROM rounds WHERE ts < ?", (cut,))
    con.execute("DELETE FROM stations WHERE updated < ? AND id NOT IN (SELECT DISTINCT station_id FROM prices)", (cut,))
    con.commit()
    con.execute("PRAGMA incremental_vacuum")
    con.close()


# ---------------------------------------------------------------- E-Control-API
_client: httpx.AsyncClient | None = None


def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(timeout=20, headers={"User-Agent": "Spritgrantler/1.0 (privat, Home Assistant)"})
    return _client


async def api_get(path: str, **params):
    r = await client().get(f"{API}{path}", params=params)
    r.raise_for_status()
    return r.json()


async def resolve_targets() -> list:
    """Liefert die Abfrageziele: Bezirke (PB) oder als Fallback ein Punkteraster."""
    region = str(CFG["region"]).strip()
    if region and all(part.strip().isdigit() for part in region.split(",")):
        return [("PB", int(c)) for c in region.split(",")]
    try:
        regions = await api_get("/regions", includeCities="false")
        out = []
        for bl in regions:
            if region.lower() in ("österreich", "oesterreich", "austria", "at") or bl.get("name", "").lower() == region.lower():
                out += [("PB", sub["code"]) for sub in bl.get("subRegions", []) if sub.get("type") == "PB"]
        if out:
            return out
        log.warning("Region '%s' nicht gefunden – nutze Punkteraster", region)
    except Exception as e:  # noqa: BLE001
        log.warning("Regionen nicht abrufbar (%s) – nutze Punkteraster", e)
    # Fallback: Raster mit 2,5 km Abstand, 9 km um die Mitte
    lat0, lon0, pts = CFG["center_lat"], CFG["center_lon"], []
    step_lat, step_lon = 2.5 / 111.0, 2.5 / (111.0 * math.cos(math.radians(lat0)))
    for i in range(-4, 5):
        for j in range(-4, 5):
            la, lo = lat0 + i * step_lat, lon0 + j * step_lon
            if haversine(lat0, lon0, la, lo) <= 9.5:
                pts.append(("PT", (round(la, 5), round(lo, 5))))
    return pts


async def fetch_target(t, fuel):
    kind, val = t
    if kind == "PB":
        return await api_get("/search/gas-stations/by-region", code=val, type="PB", fuelType=fuel, includeClosed="false")
    return await api_get("/search/gas-stations/by-address", latitude=val[0], longitude=val[1], fuelType=fuel, includeClosed="false")


async def collect_round():
    if not STATE["targets"]:
        STATE["targets"] = await resolve_targets()
        log.info("%d Abfrageziele", len(STATE["targets"]))
    ts = int(time.time())
    total = 0
    for fuel in FUELS:
        seen: dict = {}
        for t in STATE["targets"]:
            try:
                data = await fetch_target(t, fuel)
                con = db()
                seen.update(ingest(con, data, fuel, ts))
                con.commit()
                con.close()
                STATE["last_error"] = None
            except Exception as e:  # noqa: BLE001
                STATE["last_error"] = f"{t}: {e}"
                log.warning("Abfrage fehlgeschlagen %s %s: %s", t, fuel, e)
            await asyncio.sleep(CFG["request_delay_s"])
        con = db()
        store_round(con, ts, fuel, list(seen.values()))
        con.commit()
        con.close()
        total += len(seen)
    STATE["last_round"], STATE["last_round_obs"] = ts, total
    log.info("Runde fertig: %d Preise", total)


async def collector_loop():
    STATE["running"] = True
    last_clean = 0
    # Sensoren sofort aus den gespeicherten Daten melden, nicht erst nach der ersten Sammelrunde
    await publish_ha_sensors()
    while True:
        start = time.time()
        try:
            if CFG["demo"]:
                demo_tick()
            else:
                await collect_round()
            await publish_ha_sensors()
            await run_alarms()
            if start - last_clean > 6 * 3600:
                cleanup()
                prune_tiles()
                last_clean = start
        except Exception as e:  # noqa: BLE001
            STATE["last_error"] = str(e)
            log.exception("Sammelrunde fehlgeschlagen")
        await asyncio.sleep(max(30, CFG["interval_min"] * 60 - (time.time() - start)))


# ---------------------------------------------------------------- Demo-Daten
BRANDS = ["OMV", "BP", "Shell", "ENI", "Avanti", "Turmöl", "JET", "Diskont", "SB-Tankstelle", "IQ", "Genol", "Lagerhaus"]
STREETS = ["Triester Straße", "Wagramer Straße", "Brünner Straße", "Linzer Straße", "Altmannsdorfer Straße", "Handelskai",
           "Gürtel", "Erdberger Lände", "Laxenburger Straße", "Hernalser Hauptstraße", "Simmeringer Hauptstraße",
           "Prager Straße", "Hadikgasse", "Donaufelder Straße", "Favoritenstraße", "Leopoldauer Straße"]


def demo_price(base: float, offset: float, t: datetime, seed: int) -> float:
    """Preis mit realistischem Tagesmuster: Sprung um 12 Uhr, Abschmelzen bis abends, Wochenende günstiger."""
    h = t.hour + t.minute / 60
    rnd = random.Random(seed * 1000 + t.toordinal())
    jump = 0.07 + rnd.random() * 0.05
    if h < 12:
        day = 0.0 - (0.012 if h >= 9 else 0.0)
    elif h < 12.25:
        day = jump * 0.6
    else:
        day = jump - min(jump * 0.85, (h - 12) * jump / 7.5)
        if h >= 21:
            day += 0.01
    weekend = -0.015 if t.weekday() >= 5 else 0.0
    trend = math.sin(t.toordinal() / 6.0) * 0.03
    return round(base + offset + day + weekend + trend + rnd.random() * 0.004, 3)


def demo_stations():
    rnd = random.Random(42)
    out = []
    for i in range(110):
        r = math.sqrt(rnd.random()) * 9.5
        a = rnd.random() * 2 * math.pi
        la = CFG["center_lat"] + r * math.cos(a) / 111
        lo = CFG["center_lon"] + r * math.sin(a) / (111 * math.cos(math.radians(CFG["center_lat"])))
        out.append({
            "id": 900000 + i, "name": f"{rnd.choice(BRANDS)} {rnd.choice(STREETS).split()[0]}",
            "location": {"address": f"{rnd.choice(STREETS)} {rnd.randint(1, 240)}", "postalCode": f"1{rnd.randint(1, 23):02d}0",
                         "city": "Wien", "latitude": la, "longitude": lo},
            "openingHours": [{"day": d, "label": d, "from": "06:00", "to": "22:00"} for d in ("MO", "DI", "MI", "DO", "FR", "SA", "SO")],
            "off": rnd.uniform(-0.06, 0.09),
        })
    return out


DEMO = demo_stations()


def demo_snapshot(t: datetime):
    snap = {"DIE": [], "SUP": []}
    for s in DEMO:
        for fuel, base in (("DIE", 1.62), ("SUP", 1.58)):
            snap[fuel].append((s, demo_price(base, s["off"], t, s["id"] + (7 if fuel == "SUP" else 0))))
    return snap


def demo_ingest(con, t: datetime):
    ts = int(t.timestamp())
    for fuel, rows in demo_snapshot(t).items():
        # Wie die echte API: nur die günstigsten Stationen haben Preise
        rows.sort(key=lambda x: x[1])
        keep = rows[: int(len(rows) * 0.55)]
        for s, p in keep:
            upsert_station(con, s, ts)
            record_price(con, s["id"], fuel, p, ts)
        store_round(con, ts, fuel, [p for _, p in keep])


def demo_seed():
    con = db()
    if con.execute("SELECT COUNT(*) FROM rounds").fetchone()[0]:
        con.close()
        return
    days = min(CFG["retention_days"], 120)
    log.info("Erzeuge Demo-Daten (%d Tage)…", days)
    now = datetime.now(TZ).replace(second=0, microsecond=0)
    t = now - timedelta(days=days)
    while t <= now:
        demo_ingest(con, t)
        t += timedelta(minutes=CFG["interval_min"])
    con.commit()
    con.close()


def demo_tick():
    con = db()
    demo_ingest(con, datetime.now(TZ))
    con.commit()
    con.close()
    STATE["last_round"] = int(time.time())


def purge_demo():
    """Entfernt Demo-Daten, sobald der Demo-Modus ausgeschaltet ist (Tankbuch bleibt erhalten)."""
    con = db()
    n = con.execute("SELECT COUNT(*) FROM stations WHERE id BETWEEN 900000 AND 900999").fetchone()[0]
    if n:
        first_real = con.execute("SELECT MIN(first_seen) FROM prices WHERE station_id NOT BETWEEN 900000 AND 900999").fetchone()[0]
        con.execute("DELETE FROM prices WHERE station_id BETWEEN 900000 AND 900999")
        con.execute("DELETE FROM stations WHERE id BETWEEN 900000 AND 900999")
        # Demo-Runden liegen vor dem ersten echten Preis; ohne echte Preise sind alle Runden Demo
        con.execute("DELETE FROM rounds WHERE ts < ?", (first_real or int(time.time()) + 1,))
        con.commit()
        con.execute("VACUUM")
        log.info("Demo-Daten entfernt (%d Tankstellen)", n)
    con.close()


# ---------------------------------------------------------------- Hilfen
def haversine(a, b, c, d):
    r = 6371.0
    p1, p2 = math.radians(a), math.radians(c)
    dp, dl = p2 - p1, math.radians(d - b)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


_live_cache: dict = {}


async def live_refresh(lat: float, lon: float, fuel: str):
    """Holt die nächstgelegenen Tankstellen direkt bei der E-Control (max. alle 5 Min. je Ort)."""
    if CFG["demo"]:
        return
    key = (round(lat, 2), round(lon, 2), fuel)
    if time.time() - _live_cache.get(key, 0) < 300:
        return
    _live_cache[key] = time.time()
    try:
        data = await api_get("/search/gas-stations/by-address", latitude=lat, longitude=lon, fuelType=fuel, includeClosed="false")
        con = db()
        ingest(con, data, fuel, int(time.time()))
        con.commit()
        con.close()
    except Exception as e:  # noqa: BLE001
        log.warning("Live-Abfrage fehlgeschlagen: %s", e)


def local(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, TZ)


def check_fuel(fuel: str) -> str:
    fuel = fuel.upper()
    if fuel not in FUELS:
        raise HTTPException(400, "fuel muss DIE oder SUP sein")
    return fuel


def hourly_profile(con, fuel: str, days: int):
    """Abweichung des Medians je Stunde vom jeweiligen Tagesschnitt, in Cent."""
    since = int(time.time()) - days * 86400
    rows = con.execute("SELECT ts, median, min FROM rounds WHERE fuel=? AND ts>=? ORDER BY ts", (fuel, since)).fetchall()
    by_day: dict = {}
    for r in rows:
        t = local(r["ts"])
        by_day.setdefault(t.date(), []).append((t, r["median"], r["min"]))
    hours = [[] for _ in range(24)]
    heat = [[[] for _ in range(24)] for _ in range(7)]
    full = {d: v for d, v in by_day.items() if len(v) >= 24}  # unvollständige Tage auslassen
    day_mean = {d: sum(v[1] for v in vals) / len(vals) for d, vals in full.items()}
    for d, vals in full.items():
        mean = day_mean[d]
        # Wochen-Basis: Mittel der Tage d-3 … d+3, damit Wochentags-Effekte sichtbar bleiben
        near = [day_mean[d + timedelta(days=k)] for k in range(-3, 4) if d + timedelta(days=k) in day_mean]
        base = sum(near) / len(near) if len(near) >= 4 else None
        for t, med, _ in vals:
            hours[t.hour].append((med - mean) * 100)
            if base is not None:
                heat[t.weekday()][t.hour].append((med - base) * 100)
    avg = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
    full_days = len(full)
    return [avg(h) for h in hours], [[avg(c) for c in row] for row in heat], full_days


# ---------------------------------------------------------------- Web-App
@asynccontextmanager
async def lifespan(_app):
    init_db()
    if CFG["demo"]:
        demo_seed()
    else:
        purge_demo()
    await mqtt_start()
    task = asyncio.create_task(collector_loop())
    yield
    task.cancel()


app = FastAPI(title="Spritgrantler", lifespan=lifespan)


@app.get("/api/config")
def api_config():
    return {"center": [CFG["center_lat"], CFG["center_lon"]], "region": CFG["region"], "demo": CFG["demo"],
            "interval_min": CFG["interval_min"], "retention_days": CFG["retention_days"]}


@app.get("/api/stations")
async def api_stations(lat: float, lon: float, radius_km: float = Query(5, ge=0.5, le=60), fuel: str = "DIE"):
    fuel = check_fuel(fuel)
    await live_refresh(lat, lon, fuel)
    now = int(time.time())
    fresh = CFG["interval_min"] * 60 * 4
    con = db()
    rows = con.execute(
        """SELECT s.*, p.price, p.first_seen, p.last_seen FROM stations s
           JOIN prices p ON p.id = (SELECT id FROM prices WHERE station_id=s.id AND fuel=? ORDER BY last_seen DESC LIMIT 1)""",
        (fuel,),
    ).fetchall()
    out = []
    for r in rows:
        dist = haversine(lat, lon, r["lat"], r["lon"])
        if dist > radius_km:
            continue
        out.append({"id": r["id"], "name": r["name"], "address": r["address"], "postal": r["postal"], "city": r["city"],
                    "lat": r["lat"], "lon": r["lon"], "dist_km": round(dist, 2), "price": r["price"],
                    "since": r["first_seen"], "seen": r["last_seen"], "fresh": now - r["last_seen"] <= fresh,
                    "opening": json.loads(r["opening"] or "[]")})
    con.close()
    out.sort(key=lambda x: (not x["fresh"], x["price"]))
    return {"fuel": fuel, "now": now, "stations": out}


@app.get("/api/station/{sid}")
def api_station(sid: int, fuel: str = "DIE"):
    fuel = check_fuel(fuel)
    con = db()
    s = con.execute("SELECT * FROM stations WHERE id=?", (sid,)).fetchone()
    if not s:
        raise HTTPException(404, "Tankstelle unbekannt")
    hist = [dict(r) for r in con.execute(
        "SELECT price, first_seen, last_seen FROM prices WHERE station_id=? AND fuel=? ORDER BY first_seen", (sid, fuel))]
    since = int(time.time()) - 7 * 86400
    market = [[r["ts"], r["median"]] for r in con.execute(
        "SELECT ts, median FROM rounds WHERE fuel=? AND ts>=? ORDER BY ts", (fuel, since))]
    con.close()
    # Kennzahlen der letzten 7 Tage: zeitgewichteter Schnitt, Tiefstwert, Anteil der Runden unter dem Markt
    recent = [h for h in hist if h["last_seen"] >= since]
    stats = None
    if recent:
        w = [(h["price"], max(60, h["last_seen"] - max(h["first_seen"], since))) for h in recent]
        avg = sum(p * d for p, d in w) / sum(d for _, d in w)
        below = seen = 0
        for ts, med in market:
            pr = next((h["price"] for h in recent if h["first_seen"] <= ts <= h["last_seen"] + 60), None)
            if pr is not None:
                seen += 1
                below += pr < med
        stats = {"avg": round(avg, 3), "min": min(h["price"] for h in recent),
                 "below_market": round(100 * below / seen) if seen else None, "seen_rounds": seen}
    return {"id": sid, "name": s["name"], "history": hist, "market": market, "stats": stats}


@app.get("/api/summary")
def api_summary(fuel: str = "DIE"):
    fuel = check_fuel(fuel)
    con = db()
    last = con.execute("SELECT * FROM rounds WHERE fuel=? ORDER BY ts DESC LIMIT 1", (fuel,)).fetchone()
    week = con.execute("SELECT AVG(median) a, AVG(min) m FROM rounds WHERE fuel=? AND ts>=?",
                       (fuel, int(time.time()) - 7 * 86400)).fetchone()
    day_ago = con.execute("SELECT median FROM rounds WHERE fuel=? AND ts<=? ORDER BY ts DESC LIMIT 1",
                          (fuel, int(time.time()) - 86400)).fetchone()
    hours, _, full_days = hourly_profile(con, fuel, 30)
    cheapest = None
    if last:
        c = con.execute("""SELECT s.id, s.name, s.address, s.postal, s.city, s.lat, s.lon, p.price FROM prices p
                           JOIN stations s ON s.id=p.station_id WHERE p.fuel=? AND p.last_seen>=?
                           ORDER BY p.price ASC, p.last_seen DESC LIMIT 1""", (fuel, last["ts"] - 60)).fetchone()
        if c:
            cheapest = dict(c)
    con.close()
    now = datetime.now(TZ)
    h = now.hour
    rec = recommend(hours, full_days, now)
    return {
        "fuel": fuel, "round_ts": last["ts"] if last else None,
        "min": last["min"] if last else None, "median": last["median"] if last else None,
        "n": last["n"] if last else 0,
        "week_median": round(week["a"], 3) if week and week["a"] else None,
        "week_min": round(week["m"], 3) if week and week["m"] else None,
        "median_24h_ago": day_ago["median"] if day_ago else None,
        "full_days": full_days, "hour": h, "recommendation": rec, "cheapest": cheapest,
    }


def de(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def recommend(hours, full_days, now: datetime):
    h = now.hour
    best = [i for i, v in sorted(enumerate(hours), key=lambda x: (x[1] is None, x[1] or 0)) if hours[i] is not None][:3]
    if full_days < 3 or hours[h] is None:
        # Regel-basiert, solange zu wenig eigene Daten vorliegen
        if h < 12:
            return {"level": "good", "title": "Jetzt tanken", "text": "Vor 12 Uhr ist Sprit meist am günstigsten. Um 12 Uhr dürfen Tankstellen erhöhen.",
                    "best_hours": [9, 10, 11], "learning": True}
        if h < 17:
            return {"level": "wait", "title": "Lieber warten", "text": "Nach der 12-Uhr-Erhöhung sinken die Preise bis zum Abend wieder.",
                    "best_hours": [9, 10, 11], "learning": True}
        return {"level": "ok", "title": "Okay zum Tanken", "text": "Abends ist der Mittagsaufschlag meist abgebaut. Am günstigsten bleibt der Vormittag.",
                "best_hours": [9, 10, 11], "learning": True}
    cur = hours[h]
    later = [(i, hours[i]) for i in range(h + 1, 24) if hours[i] is not None]
    cheaper_later = min(later, key=lambda x: x[1]) if later else None
    if 11 <= h < 12:
        return {"level": "good", "title": "Jetzt tanken", "text": "Letzte Chance vor der 12-Uhr-Erhöhung.", "best_hours": best, "learning": False}
    if cheaper_later and cur - cheaper_later[1] >= 1.0:
        return {"level": "wait", "title": f"Warte bis {cheaper_later[0]} Uhr",
                "text": f"Dann im Schnitt {de(cur - cheaper_later[1])} Cent pro Liter günstiger als jetzt.",
                "best_hours": best, "learning": False}
    if cur <= 0:
        return {"level": "good", "title": "Jetzt tanken", "text": f"Gerade {de(abs(cur))} Cent unter dem Tagesschnitt.", "best_hours": best, "learning": False}
    return {"level": "ok", "title": "Okay zum Tanken", "text": f"{de(cur)} Cent über dem Tagesschnitt. Heute wird es kaum noch billiger.",
            "best_hours": best, "learning": False}


@app.get("/api/stats")
def api_stats(fuel: str = "DIE", days: int = Query(30, ge=1, le=365)):
    fuel = check_fuel(fuel)
    con = db()
    hours, heat, full_days = hourly_profile(con, fuel, days)
    since = int(time.time()) - days * 86400
    rows = con.execute("SELECT ts, min, median FROM rounds WHERE fuel=? AND ts>=? ORDER BY ts", (fuel, since)).fetchall()
    weekly = days > 62
    daily: dict = {}
    for r in rows:
        dt = local(r["ts"]).date()
        if weekly:
            dt = dt - timedelta(days=dt.weekday())
        d = dt.isoformat()
        e = daily.setdefault(d, {"min": 9, "med": []})
        e["min"] = min(e["min"], r["min"])
        e["med"].append(r["median"])
    trend = [{"day": d, "min": round(v["min"], 3), "median": round(statistics.median(v["med"]), 3)} for d, v in daily.items()]
    since48 = int(time.time()) - 48 * 3600
    intraday = [{"ts": r["ts"], "min": r["min"], "median": r["median"]} for r in rows if r["ts"] >= since48]
    con.close()
    weekday = []
    for row in heat:
        vals = [v for v in row if v is not None]
        weekday.append(round(sum(vals) / len(vals), 2) if vals else None)
    period = None
    if rows:
        meds = [r["median"] for r in rows]
        period = {"min": min(r["min"] for r in rows), "median_avg": round(sum(meds) / len(meds), 3),
                  "median_max": max(meds), "median_min": min(meds)}
    return {"fuel": fuel, "days": days, "weekly": weekly, "hours": hours, "heat": heat, "weekday": weekday,
            "full_days": full_days, "trend": trend, "intraday": intraday, "period": period}


@app.get("/api/info")
def api_info():
    con = db()
    counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("stations", "prices", "rounds")}
    first = con.execute("SELECT MIN(ts) FROM rounds").fetchone()[0]
    con.close()
    size = sum(p.stat().st_size for p in DATA_DIR.glob("spritgrantler.db*"))
    return {"db_bytes": size, "counts": counts, "first_round": first, "last_round": STATE["last_round"],
            "last_error": STATE["last_error"], "targets": len(STATE["targets"]), **api_config()}


# ---------------------------------------------------------------- Home Assistant + Adresssuche
SUP_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
HA_API = os.environ.get("HA_API", "http://supervisor/core/api")
_geo_cache: dict = {}
_geo_last = [0.0]


async def ha_states() -> list:
    r = await client().get(f"{HA_API}/states", headers={"Authorization": f"Bearer {SUP_TOKEN}"})
    r.raise_for_status()
    return r.json()


@app.get("/api/ha/me")
async def api_ha_me(request: Request):
    """Standort der Person, die gerade in Home Assistant angemeldet ist (über Ingress-Header)."""
    uid = request.headers.get("X-Remote-User-Id")
    uname = request.headers.get("X-Remote-User-Display-Name") or request.headers.get("X-Remote-User-Name")
    if not uid or not SUP_TOKEN:
        return {"found": False, "user": uname, "reason": "no_ingress"}
    try:
        for s in await ha_states():
            a = s.get("attributes", {})
            if s.get("entity_id", "").startswith("person.") and a.get("user_id") == uid:
                has = a.get("latitude") is not None and a.get("longitude") is not None
                return {"found": True, "has_location": has, "entity_id": s["entity_id"],
                        "name": a.get("friendly_name") or uname, "state": s.get("state"),
                        "lat": a.get("latitude"), "lon": a.get("longitude"), "source": a.get("source"),
                        "accuracy": a.get("gps_accuracy"), "updated": s.get("last_updated")}
        return {"found": False, "user": uname, "reason": "no_person"}
    except Exception as e:  # noqa: BLE001
        log.warning("Home-Assistant-API nicht erreichbar: %s", e)
        return {"found": False, "user": uname, "reason": "api_error"}


@app.get("/api/ha/locations")
async def api_ha_locations():
    """Zone Zuhause aus Home Assistant (nur als HA-App verfügbar). Andere Personen werden bewusst nicht angezeigt."""
    if not SUP_TOKEN:
        return {"available": False, "locations": []}
    try:
        out = []
        for s in await ha_states():
            eid, a = s.get("entity_id", ""), s.get("attributes", {})
            if a.get("latitude") is None or a.get("longitude") is None:
                continue
            if eid == "zone.home":
                name = "Zuhause" if eid == "zone.home" else a.get("friendly_name", eid)
                out.append({"id": eid, "name": name, "lat": a["latitude"], "lon": a["longitude"],
                            "state": s.get("state"), "home": eid == "zone.home"})
        out.sort(key=lambda x: (not x["home"], x["name"]))
        return {"available": True, "locations": out}
    except Exception as e:  # noqa: BLE001
        log.warning("Home-Assistant-API nicht erreichbar: %s", e)
        return {"available": False, "locations": [], "error": str(e)}


@app.get("/api/geocode")
async def api_geocode(q: str = Query(..., min_length=3, max_length=200)):
    """Adresssuche über OpenStreetMap Nominatim, auf Österreich beschränkt."""
    key = q.strip().lower()
    if key in _geo_cache:
        return _geo_cache[key]
    wait = 1.1 - (time.time() - _geo_last[0])  # Nominatim: max. 1 Anfrage pro Sekunde
    if wait > 0:
        await asyncio.sleep(wait)
    _geo_last[0] = time.time()
    try:
        r = await client().get("https://nominatim.openstreetmap.org/search",
                               params={"q": q, "format": "jsonv2", "countrycodes": "at", "limit": 6,
                                       "accept-language": "de", "addressdetails": 0})
        r.raise_for_status()
        res = {"results": [{"name": x.get("display_name", ""), "lat": float(x["lat"]), "lon": float(x["lon"])} for x in r.json()]}
    except Exception as e:  # noqa: BLE001
        log.warning("Adresssuche fehlgeschlagen: %s", e)
        raise HTTPException(502, "Adresssuche nicht erreichbar")
    _geo_cache[key] = res
    return res


# ---------------------------------------------------------------- Orte je Benutzer (Firma) und Strecke A → B
class PlaceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    lat: float = Field(..., ge=-90, le=90)
    lon: float = Field(..., ge=-180, le=180)


class PlacesIn(BaseModel):
    work: PlaceIn | None = None


def user_places(con, uid: str) -> dict:
    r = con.execute("SELECT places FROM prefs WHERE user_id=?", (uid,)).fetchone()
    try:
        return json.loads(r["places"]) if r and r["places"] else {}
    except ValueError:
        return {}


@app.get("/api/places")
async def api_places_get(request: Request):
    uid, _ = who(request)
    home = await ha_home() if SUP_TOKEN else None
    con = db()
    try:
        pl = user_places(con, uid)
    finally:
        con.close()
    return {"home": {"name": "Zuhause", "lat": home[0], "lon": home[1]} if home and home[0] is not None else None,
            "work": pl.get("work")}


@app.put("/api/places")
async def api_places_put(body: PlacesIn, request: Request):
    uid, _ = who(request)
    con = db()
    try:
        pl = user_places(con, uid)
        if body.work is None:
            pl.pop("work", None)
        else:
            pl["work"] = body.work.model_dump()
        con.execute("INSERT INTO prefs(user_id, places, updated) VALUES(?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET places=excluded.places, updated=excluded.updated",
                    (uid, json.dumps(pl, ensure_ascii=False), int(time.time())))
        con.commit()
    finally:
        con.close()
    return await api_places_get(request)


async def commute_corridor(uid: str, home):
    """Route Zuhause → Firma des Benutzers, oder None ohne hinterlegte Firma."""
    con = db()
    try:
        work = user_places(con, uid).get("work")
    finally:
        con.close()
    if not work or not home or home[0] is None:
        return None
    rt = await fetch_route(client(), home, (work["lat"], work["lon"]))
    return Corridor(rt["coords"])


@app.get("/api/route")
async def api_route(from_lat: float, from_lon: float, to_lat: float, to_lon: float, fuel: str = "DIE",
                    corridor_km: float = Query(1.5, ge=0.2, le=5)):
    """Tankstellen entlang der Strecke A → B, sortiert nach Preis."""
    fuel = check_fuel(fuel)
    a, b = (from_lat, from_lon), (to_lat, to_lon)
    if haversine(*a, *b) < 0.2:
        raise HTTPException(400, "Start und Ziel liegen zu nah beieinander")
    rt = await fetch_route(client(), a, b)
    cor = Corridor(rt["coords"])
    # aktuelle Preise entlang der Strecke direkt bei der E-Control holen
    for la, lo in cor.samples():
        await live_refresh(la, lo, fuel)
    now = int(time.time())
    fresh = CFG["interval_min"] * 60 * 4
    con = db()
    try:
        rows = con.execute(
            """SELECT s.*, p.price, p.first_seen, p.last_seen FROM stations s
               JOIN prices p ON p.id = (SELECT id FROM prices WHERE station_id=s.id AND fuel=? ORDER BY last_seen DESC LIMIT 1)""",
            (fuel,)).fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        if not cor.in_bbox(r["lat"], r["lon"], corridor_km):
            continue
        dist, at = cor.locate(r["lat"], r["lon"])
        if dist > corridor_km:
            continue
        out.append({"id": r["id"], "name": r["name"], "address": r["address"], "postal": r["postal"], "city": r["city"],
                    "lat": r["lat"], "lon": r["lon"], "dist_km": round(dist, 2), "at_km": round(at, 1),
                    "detour_min": round(dist * 2 / 35 * 60), "price": r["price"], "since": r["first_seen"],
                    "seen": r["last_seen"], "fresh": now - r["last_seen"] <= fresh,
                    "opening": json.loads(r["opening"] or "[]")})
    out.sort(key=lambda x: (not x["fresh"], x["price"], x["dist_km"]))
    return {"fuel": fuel, "now": now, "distance_km": round(rt["distance_km"], 1), "duration_min": round(rt["duration_min"]),
            "exact": rt["exact"], "corridor_km": corridor_km, "route": [[round(la, 5), round(lo, 5)] for la, lo in thin(rt["coords"])],
            "stations": out}


# ---------------------------------------------------------------- Tankbuch
class FillupIn(BaseModel):
    station_id: int | None = None
    station_name: str = Field(..., min_length=1, max_length=120)
    fuel: str = "DIE"
    liters: float = Field(..., gt=0.5, le=300)
    price: float = Field(..., gt=0.5, lt=5)
    ts: int | None = None
    lat: float | None = None
    lon: float | None = None


def who(request: Request):
    uid = request.headers.get("X-Remote-User-Id") or "lokal"
    name = request.headers.get("X-Remote-User-Display-Name") or request.headers.get("X-Remote-User-Name") or "Ich"
    return uid, name


def market_at(con, fuel: str, ts: int):
    r = con.execute("SELECT median, min FROM rounds WHERE fuel=? AND ts<=? AND ts>=? ORDER BY ts DESC LIMIT 1",
                    (fuel, ts, ts - 3 * 3600)).fetchone()
    if not r:
        r = con.execute("SELECT median, min FROM rounds WHERE fuel=? ORDER BY ABS(ts-?) LIMIT 1", (fuel, ts)).fetchone()
    return (r["median"], r["min"]) if r else (None, None)


def local_min_at(con, fuel: str, ts: int, lat, lon, km=5.0):
    if lat is None or lon is None:
        return None, None
    slack = CFG["interval_min"] * 60
    rows = con.execute(
        """SELECT p.price, s.name, s.lat, s.lon FROM prices p JOIN stations s ON s.id=p.station_id
           WHERE p.fuel=? AND p.first_seen<=? AND p.last_seen>=?""", (fuel, ts, ts - slack)).fetchall()
    best = None
    for r in rows:
        if haversine(lat, lon, r["lat"], r["lon"]) <= km and (best is None or r["price"] < best[0]):
            best = (r["price"], r["name"])
    return best if best else (None, None)


def day_best(con, station_id, fuel: str, ts: int):
    """Günstigster Preis dieser Tankstelle am selben Kalendertag."""
    if not station_id:
        return None, None
    d = local(ts)
    start = int(datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp())
    end = start + 86400
    r = con.execute("""SELECT price, first_seen FROM prices WHERE station_id=? AND fuel=? AND first_seen<? AND last_seen>=?
                       ORDER BY price ASC, first_seen ASC LIMIT 1""", (station_id, fuel, end, start)).fetchone()
    return (r["price"], max(r["first_seen"], start)) if r else (None, None)


def fill_view(con, f) -> dict:
    f = dict(f)
    if not f["day_final"]:
        db_, dts = day_best(con, f["station_id"], f["fuel"], f["ts"])
        if db_ is not None:
            f["day_best"], f["day_best_ts"] = db_, dts
        d = local(f["ts"])
        if time.time() > datetime(d.year, d.month, d.day, tzinfo=TZ).timestamp() + 86400 + 3600:
            con.execute("UPDATE fillups SET day_best=?, day_best_ts=?, day_final=1 WHERE id=?", (f["day_best"], f["day_best_ts"], f["id"]))
    L = f["liters"]
    f["total"] = round(L * f["price"], 2)
    f["vs_median"] = round((f["market_median"] - f["price"]) * L, 2) if f["market_median"] else None
    f["vs_local"] = round((f["price"] - f["local_min"]) * L, 2) if f["local_min"] else None
    f["vs_day"] = round((f["price"] - f["day_best"]) * L, 2) if f["day_best"] else None
    return f


@app.post("/api/fillups")
def api_fill_add(body: FillupIn, request: Request):
    fuel = check_fuel(body.fuel)
    uid, uname = who(request)
    ts = body.ts or int(time.time())
    if ts > time.time() + 300:
        raise HTTPException(400, "Zeitpunkt liegt in der Zukunft")
    con = db()
    lat, lon = body.lat, body.lon
    if body.station_id:
        s = con.execute("SELECT lat, lon FROM stations WHERE id=?", (body.station_id,)).fetchone()
        if s:
            lat, lon = s["lat"], s["lon"]
    med, mn = market_at(con, fuel, ts)
    lmin, lname = local_min_at(con, fuel, ts, lat, lon)
    cur = con.execute(
        """INSERT INTO fillups(user_id,user_name,ts,station_id,station_name,lat,lon,fuel,liters,price,
           market_median,market_min,local_min,local_min_name,created) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (uid, uname, ts, body.station_id, body.station_name.strip(), lat, lon, fuel, body.liters, body.price,
         med, mn, lmin, lname, int(time.time())))
    fid = cur.lastrowid
    f = fill_view(con, con.execute("SELECT * FROM fillups WHERE id=?", (fid,)).fetchone())
    con.commit()
    con.close()
    return f


@app.get("/api/fillups")
def api_fill_list(request: Request):
    uid, uname = who(request)
    con = db()
    items = [fill_view(con, f) for f in con.execute("SELECT * FROM fillups WHERE user_id=? ORDER BY ts DESC", (uid,))]
    con.commit()
    con.close()
    s = lambda key: round(sum(i[key] for i in items if i[key] is not None), 2)  # noqa: E731
    liters = round(sum(i["liters"] for i in items), 1)
    spent = round(sum(i["total"] for i in items), 2)
    with_med = [i for i in items if i["market_median"]]
    summary = {
        "count": len(items), "liters": liters, "spent": spent,
        "avg_price": round(spent / liters, 3) if liters else None,
        "avg_market": round(sum(i["market_median"] * i["liters"] for i in with_med) / sum(i["liters"] for i in with_med), 3) if with_med else None,
        "saved_vs_median": s("vs_median"), "missed_local": s("vs_local"), "missed_day": s("vs_day"),
    }
    monthly: dict = {}
    for i in items:
        m = local(i["ts"]).strftime("%Y-%m")
        e = monthly.setdefault(m, {"month": m, "saved": 0.0, "liters": 0.0, "spent": 0.0})
        e["saved"] += i["vs_median"] or 0
        e["liters"] += i["liters"]
        e["spent"] += i["total"]
    months = [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in e.items()} for e in sorted(monthly.values(), key=lambda x: x["month"])]
    return {"user": uname, "items": items, "summary": summary, "monthly": months}


@app.delete("/api/fillups/{fid}")
def api_fill_delete(fid: int, request: Request):
    uid, _ = who(request)
    con = db()
    n = con.execute("DELETE FROM fillups WHERE id=? AND user_id=?", (fid, uid)).rowcount
    con.commit()
    con.close()
    if not n:
        raise HTTPException(404, "Eintrag nicht gefunden")
    return {"deleted": fid}


# ---------------------------------------------------------------- Empfehlungen
WD_NAMES = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def de1(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def de2(x: float) -> str:
    return f"{x:.2f}".replace(".", ",")


def when_label(dt: datetime, now: datetime) -> str:
    days = (dt.date() - now.date()).days
    day = "heute" if days == 0 else "morgen" if days == 1 else "übermorgen" if days == 2 else WD_NAMES[dt.weekday()]
    return f"{day} {dt.hour}–{dt.hour + 1} Uhr"


@app.get("/api/recommendations")
def api_recommendations(request: Request, fuel: str = "DIE", lat: float | None = None, lon: float | None = None,
                        radius_km: float = Query(5, ge=0.5, le=60)):
    fuel = check_fuel(fuel)
    con = db()
    recs = []
    hours, _, full30 = hourly_profile(con, fuel, 30)
    _, heat, full90 = hourly_profile(con, fuel, 90)
    now = datetime.now(TZ)

    # 1) Nächstes günstiges Zeitfenster (Wochentag × Stunde ggü. Wochenschnitt)
    if full90 >= 7:
        cand = []
        for k in range(1, 7 * 24):
            dt = (now + timedelta(hours=k)).replace(minute=0, second=0, microsecond=0)
            v = heat[dt.weekday()][dt.hour]
            if v is not None:
                cand.append((v, dt))
        cur = heat[now.weekday()][now.hour]
        if cand:
            best48 = min((c for c in cand if c[1] <= now + timedelta(hours=48)), default=None, key=lambda c: c[0])
            best7 = min(cand, key=lambda c: c[0])
            if best48:
                diff = (cur - best48[0]) if cur is not None else None
                txt = f"Im Schnitt {de1(abs(best48[0]))} ct {'unter' if best48[0] < 0 else 'über'} dem Wochenschnitt"
                if diff is not None and diff > 0.3:
                    txt += f", {de1(diff)} ct/l günstiger als jetzt"
                recs.append({"kind": "time", "level": "good", "title": f"Nächstes gutes Zeitfenster: {when_label(best48[1], now)}", "text": txt + "."})
            if best7 and best7[1] > now + timedelta(hours=48) and best48 and best7[0] < best48[0] - 0.5:
                recs.append({"kind": "time", "level": "info", "title": f"Diese Woche am günstigsten: {when_label(best7[1], now)}",
                             "text": f"Noch {de1(best48[0] - best7[0])} ct/l weniger als das nächste Zeitfenster. Lohnt sich, wenn der Tank so lange reicht."})
    elif full30 >= 3:
        best = min((i for i, v in enumerate(hours) if v is not None), key=lambda i: hours[i])
        recs.append({"kind": "time", "level": "good", "title": f"Am günstigsten meist {best}–{best + 1} Uhr",
                     "text": f"Im Schnitt {de1(abs(hours[best]))} ct unter dem Tagesschnitt. Für Wochentags-Tipps brauche ich noch {max(0, 7 - full90)} Tage Daten."})
    else:
        recs.append({"kind": "time", "level": "info", "title": "Vormittags vor 12 Uhr tanken",
                     "text": "Um 12 Uhr dürfen Tankstellen erhöhen. Eigene Auswertungen gibt es nach ein paar Tagen Sammeln."})

    # 2) Preistendenz
    days = {}
    for r in con.execute("SELECT ts, median FROM rounds WHERE fuel=? AND ts>=?", (fuel, int(time.time()) - 8 * 86400)):
        days.setdefault(local(r["ts"]).date(), []).append(r["median"])
    dm = [statistics.median(v) for d, v in sorted(days.items()) if len(v) >= 12]
    if len(dm) >= 4:
        last3 = dm[-3:]
        slope = (last3[-1] - last3[0]) * 100 / 2  # ct pro Tag
        wk = sum(dm[:-1]) / len(dm[:-1])
        vs = (dm[-1] - wk) * 100
        if slope > 0.4:
            recs.append({"kind": "trend", "level": "warn", "title": "Preise steigen",
                         "text": f"Seit drei Tagen im Schnitt +{de1(slope)} ct pro Tag. Wenn du ohnehin tanken musst: lieber jetzt voll tanken."})
        elif slope < -0.4:
            recs.append({"kind": "trend", "level": "good", "title": "Preise fallen",
                         "text": f"Seit drei Tagen im Schnitt {de1(slope)} ct pro Tag. Nur so viel tanken wie nötig und in ein paar Tagen voll machen."})
        else:
            recs.append({"kind": "trend", "level": "info", "title": "Preise stabil",
                         "text": f"Heute {de1(abs(vs))} ct {'über' if vs > 0 else 'unter'} dem Schnitt der letzten Woche. Kein Grund zur Eile."})

    # 3) Stammtankstellen im Umkreis: im Schnitt am weitesten unter dem Median
    if lat is not None and lon is not None:
        since = int(time.time()) - 30 * 86400
        rounds = [(r["ts"], r["median"]) for r in con.execute("SELECT ts, median FROM rounds WHERE fuel=? AND ts>=? ORDER BY ts", (fuel, since))]
        if rounds:
            import bisect
            rts = [r[0] for r in rounds]
            agg: dict = {}
            for r in con.execute("""SELECT p.station_id, p.price, p.first_seen, p.last_seen, s.name, s.lat, s.lon
                                    FROM prices p JOIN stations s ON s.id=p.station_id WHERE p.fuel=? AND p.last_seen>=?""", (fuel, since)):
                if haversine(lat, lon, r["lat"], r["lon"]) > radius_km:
                    continue
                i = min(len(rts) - 1, bisect.bisect_left(rts, (r["first_seen"] + r["last_seen"]) // 2))
                dur = max(r["last_seen"] - r["first_seen"], CFG["interval_min"] * 60)
                e = agg.setdefault(r["station_id"], {"name": r["name"], "w": 0.0, "dev": 0.0, "dist": haversine(lat, lon, r["lat"], r["lon"])})
                e["w"] += dur
                e["dev"] += (r["price"] - rounds[i][1]) * 100 * dur
            ranked = sorted(((v["dev"] / v["w"], v) for v in agg.values() if v["w"] >= 48 * 3600), key=lambda x: x[0])[:3]
            if ranked:
                names = "; ".join(f"{v['name']} ({de1(abs(d))} ct {'unter' if d < 0 else 'über'} Ø, {de1(v['dist'])} km)" for d, v in ranked)
                recs.append({"kind": "station", "level": "good", "title": f"Verlässlich günstig im Umkreis: {ranked[0][1]['name']}",
                             "text": f"Über die letzten 30 Tage gerechnet: {names}.", "stations": [v["name"] for _, v in ranked]})

    # 4) Persönlich aus dem Tankbuch
    uid = request.headers.get("X-Remote-User-Id") or "lokal"
    fills = con.execute("SELECT ts, liters FROM fillups WHERE user_id=? AND fuel=? ORDER BY ts DESC LIMIT 30", (uid, fuel)).fetchall()
    valid_h = [i for i, v in enumerate(hours) if v is not None]
    if len(fills) >= 3 and valid_h:
        hrs = sorted(local(f["ts"]).hour for f in fills)
        typ = hrs[len(hrs) // 2]
        avg_l = sum(f["liters"] for f in fills) / len(fills)
        best = min(valid_h, key=lambda i: hours[i])
        if hours[typ] is not None and hours[typ] - hours[best] > 0.5:
            eur = (hours[typ] - hours[best]) / 100 * avg_l
            recs.append({"kind": "personal", "level": "warn", "title": f"Du tankst meist um {typ} Uhr",
                         "text": f"Um {best} Uhr wäre es im Schnitt {de1(hours[typ] - hours[best])} ct/l günstiger. Bei deinen üblichen {round(avg_l)} l sind das {de2(eur)} € pro Tankfüllung."})
        else:
            recs.append({"kind": "personal", "level": "good", "title": "Deine Tankzeit passt",
                         "text": f"Du tankst meist um {typ} Uhr, das gehört zu den günstigen Stunden."})

    # 5) Potenzial allgemein
    if valid_h and full30 >= 3:
        spread = max(hours[i] for i in valid_h) - min(hours[i] for i in valid_h)
        recs.append({"kind": "potential", "level": "info", "title": f"Bis zu {de1(spread)} ct/l Unterschied im Tagesverlauf",
                     "text": f"Bei 50 l Tankfüllung sind das bis zu {de2(spread / 100 * 50)} € zwischen der teuersten und der günstigsten Stunde."})
    con.commit()
    con.close()
    return {"fuel": fuel, "recommendations": recs, "days": full90}


# ---------------------------------------------------------------- Tagestipp (für die Push-Nachricht in der Früh)
def daily_trend(con, fuel: str):
    """Steigung der Tagesmediane der letzten drei Tage in ct pro Tag, None bei zu wenig Daten."""
    days = {}
    for r in con.execute("SELECT ts, median FROM rounds WHERE fuel=? AND ts>=?", (fuel, int(time.time()) - 8 * 86400)):
        days.setdefault(local(r["ts"]).date(), []).append(r["median"])
    dm = [statistics.median(v) for _, v in sorted(days.items()) if len(v) >= 12]
    if len(dm) < 4:
        return None
    return (dm[-1] - dm[-3]) * 100 / 2


def daily_tip(con, fuel: str, now: datetime, home=None, radius_km: float = 5, liters: float = 50) -> dict:
    """Plant den Tag: bestes Zeitfenster heute, Vergleich mit den nächsten Tagen, Trend, günstigste Tankstelle bei Zuhause."""
    label = FUEL_LABEL[fuel]
    hours, _, full30 = hourly_profile(con, fuel, 30)
    _, heat, full90 = hourly_profile(con, fuel, 90)
    use_week = full90 >= 7

    def val(dt):
        v = heat[dt.weekday()][dt.hour] if use_week else hours[dt.hour]
        return v

    start = max(now.hour, 6)
    today = [(h, val(now.replace(hour=h))) for h in range(start, 22)]
    today = [(h, v) for h, v in today if v is not None]
    out = {"fuel": fuel, "learning": full30 < 3}
    lines = []
    if not today or full30 < 3:
        title = f"{label}: heute vor 12 Uhr tanken"
        lines.append("Um 12 Uhr dürfen Tankstellen erhöhen, der Vormittag ist meist am günstigsten. Eigene Auswertungen folgen nach ein paar Tagen Sammeln.")
        out.update(best_from=9, best_to=12, verdict="today")
    else:
        bh, bv = min(today, key=lambda x: x[1])
        # zusammenhängendes Fenster um die beste Stunde (max. 0,5 ct schlechter)
        ok = {h for h, v in today if v - bv <= 0.5}
        a = b = bh
        while a - 1 in ok:
            a -= 1
        while b + 1 in ok:
            b += 1
        worst = max(v for _, v in today)
        spread = worst - bv
        out.update(best_from=a, best_to=b + 1, best_ct=round(bv, 2), spread_ct=round(spread, 2))
        # bessere Tage in den nächsten drei Tagen?
        better = None
        if use_week:
            for k in range(1, 4):
                day = (now + timedelta(days=k)).replace(minute=0, second=0, microsecond=0)
                cand = [(val(day.replace(hour=h)), h) for h in range(6, 22) if val(day.replace(hour=h)) is not None]
                if cand:
                    v, h = min(cand)
                    if v <= bv - 1.5 and (better is None or v < better[0]):
                        better = (v, day.replace(hour=h))
        trend = daily_trend(con, fuel)
        out["trend_ct_per_day"] = round(trend, 2) if trend is not None else None
        rising = trend is not None and trend > 0.4
        window = f"{a}–{b + 1} Uhr"
        ref = "Wochenschnitt" if use_week else "Tagesschnitt"
        if better and not rising:
            out["verdict"] = "later"
            title = f"{label}: besser {when_label(better[1], now)}"
            lines.append(f"Dann im Schnitt {de1(bv - better[0])} ct/l günstiger als heute zur besten Zeit. Musst du heute tanken: {window}.")
            out.update(later_day=better[1].strftime("%Y-%m-%d"), later_hour=better[1].hour)
        else:
            out["verdict"] = "today"
            title = f"{label}: heute {window} tanken"
            noon = " – vor der 12-Uhr-Erhöhung" if b + 1 <= 12 else ""
            lines.append(f"Im Schnitt {de1(abs(bv))} ct {'unter' if bv < 0 else 'über'} dem {ref}{noon}.")
        if trend is not None:
            if rising:
                lines.append(f"Preise steigen seit drei Tagen (+{de1(trend)} ct pro Tag), nicht zu lange warten.")
            elif trend < -0.4:
                lines.append(f"Preise fallen seit drei Tagen ({de1(trend)} ct pro Tag).")
        if spread >= 1:
            lines.append(f"Zur ungünstigsten Stunde zahlst du heute bis zu {de2(spread / 100 * liters)} € mehr pro {round(liters)} l.")
    # günstigste Tankstelle bei Zuhause, aktueller Preis
    if home and home[0] is not None:
        last = con.execute("SELECT ts FROM rounds WHERE fuel=? ORDER BY ts DESC LIMIT 1", (fuel,)).fetchone()
        if last:
            rows = con.execute("""SELECT s.name, s.address, s.city, s.lat, s.lon, p.price FROM prices p JOIN stations s ON s.id=p.station_id
                                  WHERE p.fuel=? AND p.last_seen>=? ORDER BY p.price""", (fuel, last["ts"] - 60)).fetchall()
            near = [(r, haversine(home[0], home[1], r["lat"], r["lon"])) for r in rows]
            near = [x for x in near if x[1] <= radius_km]
            if near:
                r, d = near[0]
                price_txt = f"{r['price']:.3f}".replace(".", ",")
                lines.append(f"Günstigste in {round(radius_km)} km: {r['name']}, gerade {price_txt} € ({de1(d)} km).")
                out.update(station=r["name"], station_price=r["price"], station_address=f"{r['address']}, {r['city']}",
                           distance_km=round(d, 1),
                           navigation=f"https://www.google.com/maps/dir/?api=1&destination={r['lat']},{r['lon']}")
    out["title"] = title
    out["message"] = " ".join(lines)
    return out


@app.get("/api/daily_tip")
async def api_daily_tip(fuel: str = "DIE", lat: float | None = None, lon: float | None = None):
    """Tagestipp zum Testen und für eigene Automationen; ohne Koordinaten wird die Zone Zuhause genommen."""
    fuel = check_fuel(fuel)
    home = (lat, lon) if lat is not None and lon is not None else await ha_home()
    con = db()
    try:
        return daily_tip(con, fuel, datetime.now(TZ), home)
    finally:
        con.close()


@app.get("/api/nodered/notify_targets")
async def api_notify_targets():
    """Push-Dienste der Companion-App (notify.mobile_app_*) zur Auswahl im Info-Tab."""
    if not SUP_TOKEN:
        return {"targets": []}
    try:
        r = await client().get(f"{HA_API}/services", headers={"Authorization": f"Bearer {SUP_TOKEN}"})
        r.raise_for_status()
        out = []
        for d in r.json():
            if d.get("domain") == "notify":
                out += [f"notify.{k}" for k in d.get("services", {}) if k.startswith("mobile_app_")]
        return {"targets": sorted(out)}
    except Exception as e:  # noqa: BLE001
        log.warning("Push-Dienste nicht lesbar: %s", e)
        return {"targets": []}


@app.get("/api/nodered/tankalarm.json")
def api_nodered_tankalarm(notify: str | None = None, download: bool = True):
    if notify and not (notify.replace("notify.", "", 1).replace("_", "").isalnum()):
        raise HTTPException(400, "Ungültiger Push-Dienst")
    body = json.dumps(tankalarm_flow(notify), ensure_ascii=False, indent=1)
    headers = {"Content-Disposition": 'attachment; filename="spritgrantler-tankalarm.json"'} if download else {}
    return Response(body, media_type="application/json", headers=headers)


@app.get("/api/cheap_now")
async def api_cheap_now(fuel: str = "DIE"):
    fuel = check_fuel(fuel)
    home = await ha_home()
    con = db()
    try:
        return cheap_now(con, fuel, home)
    finally:
        con.close()


async def ha_home():
    if not SUP_TOKEN:
        return (CFG["center_lat"], CFG["center_lon"])
    try:
        for s in await ha_states():
            if s.get("entity_id") == "zone.home":
                a = s.get("attributes", {})
                return (a.get("latitude"), a.get("longitude"))
    except Exception:  # noqa: BLE001
        pass
    return (CFG["center_lat"], CFG["center_lon"])


# ---------------------------------------------------------------- Jetzt günstig (für Push-Alarme)
CHEAP_DAYS = 14          # Vergleichszeitraum
CHEAP_ON = 0.15          # einschalten, wenn höchstens 15 % der Zeit günstiger war
CHEAP_OFF = 0.30         # ausschalten erst über 30 % (verhindert Flattern)
_cheap_state: dict = {}


def cheap_now(con, fuel: str, home, radius_km: float = 5, days: int = CHEAP_DAYS, key=None, corridor=None,
              corridor_km: float = 1.5) -> dict:
    """Ist die günstigste Tankstelle um Zuhause (oder entlang einer Strecke) gerade so billig wie selten?"""
    label = FUEL_LABEL[fuel]
    out = {"on": False, "learning": True}
    if corridor is None and (not home or home[0] is None):
        return {**out, "text": "Keine Zone Zuhause bekannt."}
    if corridor is not None:
        a, b, c_, d_ = corridor.bbox
        pad = corridor_km / 111.0 * 2
        near = {}
        for r in con.execute("SELECT id, name, address, city, lat, lon FROM stations WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
                             (a - pad, b + pad, c_ - pad * 1.6, d_ + pad * 1.6)):
            dist, _ = corridor.locate(r["lat"], r["lon"])
            if dist <= corridor_km:
                near[r["id"]] = r
        lat, lon = home if home and home[0] is not None else (a, c_)
    else:
        lat, lon = home
        dlat, dlon = radius_km / 111.0, radius_km / (111.0 * max(0.2, math.cos(math.radians(lat))))
        near = {r["id"]: r for r in con.execute(
            "SELECT id, name, address, city, lat, lon FROM stations WHERE lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?",
            (lat - dlat, lat + dlat, lon - dlon, lon + dlon)) if haversine(lat, lon, r["lat"], r["lon"]) <= radius_km}
    last = con.execute("SELECT ts FROM rounds WHERE fuel=? ORDER BY ts DESC LIMIT 1", (fuel,)).fetchone()
    if not near or not last:
        return {**out, "text": "Noch keine Preise in der Nähe von Zuhause."}
    since = int(time.time()) - days * 86400
    ids = ",".join(str(i) for i in near)
    rows = con.execute(f"SELECT station_id, price, first_seen, last_seen FROM prices WHERE fuel=? AND last_seen>=? "
                       f"AND station_id IN ({ids}) ORDER BY first_seen", (fuel, since)).fetchall()
    rts = [r["ts"] for r in con.execute("SELECT ts FROM rounds WHERE fuel=? AND ts>=? ORDER BY ts", (fuel, since))]
    # günstigster Preis in der Nähe je Sammelrunde
    mins = []
    for ts in rts:
        best = None
        for r in rows:
            if r["first_seen"] > ts:
                break
            if r["last_seen"] >= ts - 60 and (best is None or r["price"] < best):
                best = r["price"]
        if best is not None:
            mins.append((ts, best))
    cur = [r for r in rows if r["last_seen"] >= last["ts"] - 60]
    if not cur:
        return {**out, "text": "Gerade keine aktuellen Preise in der Nähe von Zuhause."}
    c = min(cur, key=lambda r: r["price"])
    st = near[c["station_id"]]
    p = c["price"]
    d = corridor.locate(st["lat"], st["lon"])[0] if corridor is not None else haversine(lat, lon, st["lat"], st["lon"])
    out.update(price=p, station=st["name"], station_address=f"{st['address']}, {st['city']}", distance_km=round(d, 1),
               navigation=f"https://www.google.com/maps/dir/?api=1&destination={st['lat']},{st['lon']}")
    if not mins or mins[0][0] > time.time() - 3 * 86400:
        out["text"] = f"Lernt noch: Für einen Vergleich braucht es mindestens 3 Tage Preise um Zuhause."
        return out
    vals = sorted(v for _, v in mins)
    share = sum(1 for v in vals if v < p - 1e-6) / len(vals)
    med = statistics.median(vals)
    key = key or fuel
    was_on = _cheap_state.get(key, False)
    on = (share <= CHEAP_ON and p <= med - 0.01) or (was_on and share <= CHEAP_OFF and p < med)
    _cheap_state[key] = on
    below = (med - p) * 100
    ptxt = f"{p:.3f}".replace(".", ",")
    text = f"{ptxt} € bei {st['name']} ({de1(d)} km {'Umweg' if corridor is not None else 'entfernt'})"
    if below > 0.05:
        text += f", {de1(below)} ct unter dem {days}-Tage-Schnitt"
    text += "."
    if p <= vals[0] + 1e-6:
        text += f" So günstig war es in den letzten {days} Tagen noch nie."
    else:
        text += f" Günstiger war es {'nur ' if share <= 0.2 else ''}{round(share * 100)} % der Zeit."
    out.update(on=on, learning=False, share_cheaper=round(share * 100), median=round(med, 3), minimum=round(vals[0], 3),
               below_median_ct=round(below, 1), days=days, text=text, title=f"{label} gerade günstig")
    return out


# ---------------------------------------------------------------- Persönlicher Tankalarm
# Jeder Home-Assistant-Benutzer kann ihn im Info-Tab einschalten. Nach jeder Sammelrunde prüft die App
# für seinen Standort (oder Zuhause), ob es gerade günstig ist, und schickt eine Push an sein Handy.
ALARM_FROM, ALARM_TO = 7, 21   # keine Push in der Nacht


def slugify(txt: str) -> str:
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", txt).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", t).strip("_")


async def notify_targets() -> list[str]:
    if not SUP_TOKEN:
        return []
    r = await client().get(f"{HA_API}/services", headers={"Authorization": f"Bearer {SUP_TOKEN}"})
    r.raise_for_status()
    out = []
    for d in r.json():
        if d.get("domain") == "notify":
            out += [f"notify.{k}" for k in d.get("services", {}) if k.startswith("mobile_app_")]
    return sorted(out)


async def ha_template(tpl: str) -> str:
    r = await client().post(f"{HA_API}/template", headers={"Authorization": f"Bearer {SUP_TOKEN}"}, json={"template": tpl})
    r.raise_for_status()
    return r.text.strip()


async def person_of(uid: str, states: list | None = None):
    for st in states if states is not None else await ha_states():
        a = st.get("attributes", {})
        if st.get("entity_id", "").startswith("person.") and a.get("user_id") == uid:
            return st
    return None


async def guess_notify(person: dict | None, targets: list[str]) -> str | None:
    """Handy der Person: Gerätename hinter ihren Trackern -> notify.mobile_app_<gerät>."""
    if not person:
        return None
    for tr in person.get("attributes", {}).get("device_trackers", []):
        cands = []
        try:
            name = await ha_template("{{ device_attr(device_id('%s'), 'name') or '' }}" % tr)
            if name:
                cands.append(slugify(name))
        except Exception:  # noqa: BLE001
            pass
        base = tr.split(".", 1)[-1]
        cands += [base] + [base.removesuffix(sfx) for sfx in ("_geocoded", "_location", "_standort", "_gps")]
        for c in cands:
            if f"notify.mobile_app_{c}" in targets:
                return f"notify.mobile_app_{c}"
    return None


def alarm_row(con, uid: str):
    r = con.execute("SELECT * FROM alarms WHERE user_id=?", (uid,)).fetchone()
    return dict(r) if r else None


async def alarm_place(person, home, place: str, uid: str | None = None):
    """Ort für den Vergleich: aktueller Standort der Person, Zuhause oder der Arbeitsweg (Korridor)."""
    a = (person or {}).get("attributes", {})
    if place == "work" and uid:
        try:
            cor = await commute_corridor(uid, home)
            if cor is not None:
                return home, "Arbeitsweg", cor
        except Exception as e:  # noqa: BLE001
            log.warning("Arbeitsweg nicht berechenbar: %s", e)
    if place == "here" and a.get("latitude") is not None:
        return (a["latitude"], a["longitude"]), "Standort", None
    return home, "Zuhause", None


async def send_push(notify: str, title: str, message: str, actions=None, tag="spritgrantler_tankalarm"):
    service = notify.split(".", 1)[-1]
    data = {"tag": tag, "group": "spritgrantler", "channel": "Tankalarm", "importance": "high",
            "notification_icon": "mdi:piggy-bank-outline", "actions": actions or []}
    if addon_slug():
        data.update(clickAction=f"/hassio/ingress/{addon_slug()}", url=f"/hassio/ingress/{addon_slug()}")
    r = await client().post(f"{HA_API}/services/notify/{service}", headers={"Authorization": f"Bearer {SUP_TOKEN}"},
                            json={"title": title, "message": message, "data": data})
    r.raise_for_status()


def push_content(hits: list[tuple[str, dict]], where: str):
    names = [FUEL_LABEL[f].replace(" 95", "") for f, _ in hits]
    title = (" und ".join(names)) + " gerade günstig" + {"Zuhause": "", "Arbeitsweg": " am Arbeitsweg"}.get(where, " in deiner Nähe")
    message = "\n\n".join(f"{FUEL_LABEL[f].replace(' 95', '')}: {c['text']}" for f, c in hits)
    navs = [(f, c) for f, c in hits if c.get("navigation")]
    if len(navs) == 2 and navs[0][1].get("station") == navs[1][1].get("station"):
        actions = [{"action": "URI", "title": "Navigieren", "uri": navs[0][1]["navigation"]}]
    else:
        actions = [{"action": "URI", "title": f"{FUEL_LABEL[f].replace(' 95', '')} navigieren", "uri": c["navigation"]} for f, c in navs]
    return title, message, actions


async def run_alarms():
    """Nach jeder Sammelrunde: alle eingeschalteten Alarme prüfen und bei Bedarf eine Push schicken."""
    if not SUP_TOKEN:
        return
    con = db()
    try:
        rows = [dict(r) for r in con.execute("SELECT * FROM alarms WHERE enabled=1 AND notify IS NOT NULL")]
        if not rows:
            return
        states = await ha_states()
        home = next(((s["attributes"].get("latitude"), s["attributes"].get("longitude"))
                     for s in states if s.get("entity_id") == "zone.home"), (CFG["center_lat"], CFG["center_lon"]))
        now = datetime.now(TZ)
        today = now.strftime("%Y-%m-%d")
        quiet = not (ALARM_FROM <= now.hour < ALARM_TO)
        for a in rows:
            person = await person_of(a["user_id"], states)
            loc, where, cor = await alarm_place(person, home, a["place"], a["user_id"])
            sent = json.loads(a["sent"] or "{}")
            hits = []
            for fuel in [f for f in (a["fuels"] or "DIE").split(",") if f in FUELS]:
                ch = cheap_now(con, fuel, loc, key=(a["user_id"], fuel, where), corridor=cor)
                if ch["on"] and sent.get(fuel) != today:
                    hits.append((fuel, ch))
            if not hits or quiet:
                continue
            title, message, actions = push_content(hits, where)
            try:
                await send_push(a["notify"], title, message, actions)
                for f, _ in hits:
                    sent[f] = today
                con.execute("UPDATE alarms SET sent=? WHERE user_id=?", (json.dumps(sent), a["user_id"]))
                con.commit()
                log.info("Tankalarm an %s: %s", a["name"] or a["user_id"], title)
            except Exception as e:  # noqa: BLE001
                log.warning("Tankalarm an %s fehlgeschlagen: %s", a["notify"], e)
    except Exception as e:  # noqa: BLE001
        log.warning("Tankalarme nicht geprüft: %s", e)
    finally:
        con.close()


class AlarmIn(BaseModel):
    enabled: bool | None = None
    notify: str | None = None
    fuels: list[str] | None = None
    place: str | None = None


async def alarm_view(request: Request) -> dict:
    uid, uname = who(request)
    if not SUP_TOKEN or uid == "lokal":
        return {"available": False, "reason": "Nur in Home Assistant verfügbar."}
    states = await ha_states()
    person = await person_of(uid, states)
    targets = await notify_targets()
    con = db()
    try:
        row = alarm_row(con, uid)
        suggested = await guess_notify(person, targets)
        cfg = {"enabled": bool(row and row["enabled"]), "notify": (row or {}).get("notify") or suggested,
               "fuels": ((row or {}).get("fuels") or "DIE").split(","), "place": (row or {}).get("place") or "here"}
        home = next(((s["attributes"].get("latitude"), s["attributes"].get("longitude"))
                     for s in states if s.get("entity_id") == "zone.home"), (CFG["center_lat"], CFG["center_lon"]))
        loc, where, cor = await alarm_place(person, home, cfg["place"], uid)
        status = {}
        for fuel in FUELS:
            ch = cheap_now(con, fuel, loc, key=("view", uid, fuel, where), corridor=cor)
            status[fuel] = {k: ch.get(k) for k in ("on", "learning", "text", "price", "station", "distance_km")}
        has_work = bool(user_places(con, uid).get("work"))
        return {"available": True, "user": uname, "person": person["entity_id"] if person else None, "has_work": has_work,
                "has_location": bool(person and person["attributes"].get("latitude") is not None),
                "targets": targets, "suggested": suggested, "where": where, "status": status,
                "quiet": [ALARM_FROM, ALARM_TO], **cfg}
    finally:
        con.close()


@app.get("/api/alarm")
async def api_alarm_get(request: Request):
    return await alarm_view(request)


@app.put("/api/alarm")
async def api_alarm_put(body: AlarmIn, request: Request):
    uid, uname = who(request)
    if not SUP_TOKEN or uid == "lokal":
        raise HTTPException(400, "Nur in Home Assistant verfügbar")
    if body.notify is not None and not (body.notify.startswith("notify.mobile_app_") and slugify(body.notify[7:]) == body.notify[7:]):
        raise HTTPException(400, "Ungültiger Push-Dienst")
    if body.place is not None and body.place not in ("here", "home", "work"):
        raise HTTPException(400, "place muss here, home oder work sein")
    fuels = None
    if body.fuels is not None:
        fuels = [f for f in body.fuels if f in FUELS]
        if not fuels:
            raise HTTPException(400, "Mindestens ein Kraftstoff")
    con = db()
    try:
        row = alarm_row(con, uid) or {}
        notify = body.notify if body.notify is not None else row.get("notify")
        if notify is None:
            notify = await guess_notify(await person_of(uid), await notify_targets())
        con.execute("""INSERT INTO alarms(user_id, name, enabled, notify, fuels, place, updated) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(user_id) DO UPDATE SET name=excluded.name, enabled=excluded.enabled, notify=excluded.notify,
                       fuels=excluded.fuels, place=excluded.place, updated=excluded.updated""",
                    (uid, uname, int(body.enabled if body.enabled is not None else row.get("enabled", 0)), notify,
                     ",".join(fuels) if fuels else row.get("fuels", "DIE"), body.place or row.get("place", "here"), int(time.time())))
        con.commit()
    finally:
        con.close()
    return await alarm_view(request)


@app.post("/api/alarm/test")
async def api_alarm_test(request: Request):
    """Schickt sofort eine Push mit dem aktuellen Stand – auch wenn es gerade nicht günstig ist."""
    v = await alarm_view(request)
    if not v.get("available"):
        raise HTTPException(400, v.get("reason", "nicht verfügbar"))
    if not v.get("notify"):
        raise HTTPException(400, "Kein Handy gewählt")
    hits = [(f, v["status"][f]) for f in v["fuels"] if v["status"].get(f, {}).get("text")]
    if not hits:
        raise HTTPException(400, "Noch keine Preise")
    con = db()
    try:
        person = await person_of(who(request)[0])
        states = await ha_states()
        home = next(((s["attributes"].get("latitude"), s["attributes"].get("longitude"))
                     for s in states if s.get("entity_id") == "zone.home"), (CFG["center_lat"], CFG["center_lon"]))
        loc, where, cor = await alarm_place(person, home, v["place"], who(request)[0])
        full = [(f, cheap_now(con, f, loc, key=("test", f), corridor=cor)) for f, _ in hits]
    finally:
        con.close()
    title, message, actions = push_content(full, where)
    try:
        await send_push(v["notify"], "Tankalarm-Test (" + {"Zuhause": "Zuhause", "Arbeitsweg": "Arbeitsweg"}.get(where, "dein Standort") + ")",
                        message, actions, tag="spritgrantler_tankalarm_test")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Push fehlgeschlagen: {e}")
    return {"ok": True, "notify": v["notify"]}


# ---------------------------------------------------------------- Sensoren in Home Assistant
FUEL_SLUG = {"DIE": "diesel", "SUP": "super"}
FUEL_LABEL = {"DIE": "Diesel", "SUP": "Super 95"}


# Sensoren gehen bevorzugt per MQTT-Discovery nach Home Assistant: dann gibt es ein echtes Gerät
# "Spritgrantler" mit eindeutigen IDs, die Werte bleiben über Neustarts erhalten (retained).
# Ohne MQTT-Broker wird wie bisher über die REST-API geschrieben.
APP_VERSION = "1.19.0"
MQTT = {"client": None, "ok": False, "announced": set(), "cleaned": False}
DISC_PREFIX = "homeassistant"
BASE_TOPIC = "spritgrantler"
META_KEYS = ("friendly_name", "unit_of_measurement", "state_class", "icon", "device_class")


async def mqtt_start():
    """Holt die Zugangsdaten von Mosquitto beim Supervisor und verbindet sich."""
    if MQTT["client"] is not None:
        return
    try:
        if os.environ.get("MQTT_HOST"):
            # Betrieb ohne Home-Assistant-Supervisor, z. B. Docker
            cfg = {"host": os.environ["MQTT_HOST"], "port": os.environ.get("MQTT_PORT", 1883),
                   "username": os.environ.get("MQTT_USER"), "password": os.environ.get("MQTT_PASSWORD")}
        elif SUP_TOKEN:
            r = await client().get("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {SUP_TOKEN}"})
            if r.status_code != 200:
                log.info("Kein MQTT-Broker gefunden, Sensoren laufen über die REST-API")
                return
            cfg = r.json().get("data", {})
        else:
            return
        import paho.mqtt.client as mqtt

        c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="spritgrantler")
        if cfg.get("username"):
            c.username_pw_set(cfg["username"], cfg.get("password"))
        if cfg.get("ssl"):
            c.tls_set()
        c.will_set(f"{BASE_TOPIC}/status", "offline", retain=True)

        def on_connect(cl, _u, _f, rc, _p=None):
            MQTT["ok"] = not rc.is_failure
            if MQTT["ok"]:
                MQTT["announced"].clear()  # nach einem Reconnect Discovery erneut senden
                cl.publish(f"{BASE_TOPIC}/status", "online", retain=True)
                cl.subscribe(f"{DISC_PREFIX}/status")
                log.info("MQTT verbunden (%s:%s)", cfg.get("host"), cfg.get("port"))

        def on_disconnect(*_a):
            MQTT["ok"] = False

        def on_message(_cl, _u, m):
            if m.topic == f"{DISC_PREFIX}/status" and m.payload == b"online":
                MQTT["announced"].clear()  # Home Assistant neu gestartet

        c.on_connect, c.on_disconnect, c.on_message = on_connect, on_disconnect, on_message
        c.reconnect_delay_set(2, 60)
        c.connect_async(cfg.get("host", "core-mosquitto"), int(cfg.get("port", 1883)), keepalive=60)
        c.loop_start()
        MQTT["client"] = c
        for _ in range(50):
            if MQTT["ok"]:
                break
            await asyncio.sleep(0.1)
    except Exception as e:  # noqa: BLE001
        log.warning("MQTT nicht verfügbar, Sensoren laufen über die REST-API: %s", e)


def addon_slug() -> str | None:
    host = os.environ.get("HOSTNAME", "")
    return host.replace("-", "_") if "_" not in host and "-" in host else None


async def remove_rest_state(entity: str):
    """Entfernt einen alten, per REST geschriebenen Zustand, damit das MQTT-Gerät die Entitäts-ID bekommt."""
    if not SUP_TOKEN:
        return
    try:
        await client().delete(f"{HA_API}/states/{entity}", headers={"Authorization": f"Bearer {SUP_TOKEN}"})
    except Exception:  # noqa: BLE001
        pass


async def mqtt_announce(entity: str, attrs: dict):
    oid = entity.split(".", 1)[1]
    await remove_rest_state(entity)
    name = attrs.get("friendly_name", oid).removeprefix("Spritgrantler ").strip()
    slug = addon_slug()
    conf = {
        "name": name,
        "unique_id": oid,
        "default_entity_id": entity,
        "state_topic": f"{BASE_TOPIC}/{oid}/state",
        "json_attributes_topic": f"{BASE_TOPIC}/{oid}/attributes",
        "availability_topic": f"{BASE_TOPIC}/status",
        "device": {"identifiers": ["spritgrantler"], "name": "Spritgrantler", "manufacturer": "Corezone",
                   "model": "Spritpreise Österreich (E-Control)", "sw_version": APP_VERSION,
                   **({"configuration_url": f"homeassistant://hassio/ingress/{slug}"} if slug else {})},
        "origin": {"name": "Spritgrantler", "sw_version": APP_VERSION, "support_url": "https://github.com/Corezone/spritgrantler"},
    }
    for k in ("unit_of_measurement", "state_class", "icon", "device_class"):
        if k in attrs:
            conf[k] = attrs[k]
    if attrs.get("unit_of_measurement"):
        conf["suggested_display_precision"] = 3
    domain = entity.split(".", 1)[0]
    MQTT["client"].publish(f"{DISC_PREFIX}/{domain}/spritgrantler/{oid}/config", json.dumps(conf, ensure_ascii=False), retain=True)
    MQTT["announced"].add(entity)
    await asyncio.sleep(0.2)


async def ha_set(entity: str, state, attrs: dict):
    if isinstance(state, bool):
        state = ("ON" if state else "OFF") if MQTT["ok"] else ("on" if state else "off")
    if MQTT["ok"]:
        if entity not in MQTT["announced"]:
            await mqtt_announce(entity, attrs)
        oid = entity.split(".", 1)[1]
        extra = {k: v for k, v in attrs.items() if k not in META_KEYS}
        MQTT["client"].publish(f"{BASE_TOPIC}/{oid}/attributes", json.dumps(extra, ensure_ascii=False, default=str), retain=True)
        MQTT["client"].publish(f"{BASE_TOPIC}/{oid}/state", str(state), retain=True)
        return
    await client().post(f"{HA_API}/states/{entity}", headers={"Authorization": f"Bearer {SUP_TOKEN}"},
                        json={"state": state, "attributes": attrs})


async def publish_ha_sensors():
    """Schreibt nach jeder Sammelrunde Sensoren nach Home Assistant (für Automationen und Node-RED)."""
    if not SUP_TOKEN and not MQTT["ok"]:
        return
    try:
        home = await ha_home()
        con = db()
        now = datetime.now(TZ)
        for fuel in FUELS:
            slug, label = FUEL_SLUG[fuel], FUEL_LABEL[fuel]
            last = con.execute("SELECT * FROM rounds WHERE fuel=? ORDER BY ts DESC LIMIT 1", (fuel,)).fetchone()
            if not last:
                continue
            rows = con.execute("""SELECT s.id, s.name, s.address, s.postal, s.city, s.lat, s.lon, p.price FROM prices p
                                  JOIN stations s ON s.id=p.station_id WHERE p.fuel=? AND p.last_seen>=?
                                  ORDER BY p.price ASC""", (fuel, last["ts"] - 60)).fetchall()
            base = {"unit_of_measurement": "€/l", "state_class": "measurement", "icon": "mdi:gas-station"}
            stamp = datetime.fromtimestamp(last["ts"], TZ).isoformat()

            def st_attrs(r, name):
                return {**base, "friendly_name": name, "station": r["name"], "address": f"{r['address']}, {r['postal']} {r['city']}",
                        "station_latitude": r["lat"], "station_longitude": r["lon"],
                        "navigation": f"https://www.google.com/maps/dir/?api=1&destination={r['lat']},{r['lon']}", "updated": stamp}
            if rows:
                await ha_set(f"sensor.spritgrantler_{slug}_guenstigster", rows[0]["price"], st_attrs(rows[0], f"Spritgrantler {label} günstigster Österreich"))
            if home and home[0] is not None:
                near = [r for r in rows if haversine(home[0], home[1], r["lat"], r["lon"]) <= 5]
                if near:
                    a = st_attrs(near[0], f"Spritgrantler {label} günstigster Zuhause 5 km")
                    a["distance_km"] = round(haversine(home[0], home[1], near[0]["lat"], near[0]["lon"]), 1)
                    await ha_set(f"sensor.spritgrantler_{slug}_guenstigster_zuhause", near[0]["price"], a)
            await ha_set(f"sensor.spritgrantler_{slug}_median", round(last["median"], 3),
                         {**base, "icon": "mdi:chart-bell-curve", "friendly_name": f"Spritgrantler {label} Median", "stations": last["n"], "updated": stamp})
            hours, _, full_days = hourly_profile(con, fuel, 30)
            rec = recommend(hours, full_days, now)
            tip = daily_tip(con, fuel, now, home)
            await ha_set(f"sensor.spritgrantler_{slug}_tagestipp", tip["title"][:250],
                         {"friendly_name": f"Spritgrantler {label} Tagestipp", "icon": "mdi:calendar-clock",
                          **({"app_path": f"/hassio/ingress/{addon_slug()}"} if addon_slug() else {}),
                          **{k: v for k, v in tip.items() if k != "title"}, "updated": stamp})
            ch = cheap_now(con, fuel, home)
            app_path = {"app_path": f"/hassio/ingress/{addon_slug()}"} if addon_slug() else {}
            await ha_set(f"binary_sensor.spritgrantler_{slug}_jetzt_guenstig", ch["on"],
                         {"friendly_name": f"Spritgrantler {label} jetzt günstig", "icon": "mdi:piggy-bank-outline", **app_path,
                          **{k: v for k, v in ch.items() if k != "on"}, "updated": stamp})
            await ha_set(f"sensor.spritgrantler_{slug}_empfehlung", rec["title"],
                         {"friendly_name": f"Spritgrantler {label} Empfehlung", "icon": "mdi:clock-check-outline",
                          "text": rec["text"], "level": rec["level"], "best_hours": rec["best_hours"], "updated": stamp})
        con.close()
    except Exception as e:  # noqa: BLE001
        log.warning("Sensoren nach Home Assistant fehlgeschlagen: %s", e)


# ---------------------------------------------------------------- Kartenkacheln (OSM-Proxy mit Cache)
TILE_DIR = DATA_DIR / "tiles"
TILE_MAX_AGE = 30 * 86400
TILE_UA = "Spritgrantler/1.5 (Home-Assistant-App; https://github.com/Corezone/spritgrantler)"


@app.get("/tiles/{z}/{x}/{y}.png")
async def tile(z: int, x: int, y: int):
    """Holt OSM-Kacheln serverseitig mit eigener Kennung und speichert sie 30 Tage (OSM Tile Usage Policy)."""
    if not (0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        raise HTTPException(404)
    path = TILE_DIR / str(z) / str(x) / f"{y}.png"
    fresh = path.exists() and time.time() - path.stat().st_mtime < TILE_MAX_AGE
    if not fresh:
        try:
            r = await client().get(f"https://tile.openstreetmap.org/{z}/{x}/{y}.png", headers={"User-Agent": TILE_UA})
            r.raise_for_status()
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(r.content)
            tmp.replace(path)
        except Exception as e:  # noqa: BLE001
            if not path.exists():
                log.warning("Kachel %s/%s/%s nicht ladbar: %s", z, x, y, e)
                raise HTTPException(502, "Kachel nicht verfügbar")
    return Response(path.read_bytes(), media_type="image/png", headers={"Cache-Control": "public, max-age=604800"})


def prune_tiles():
    cut = time.time() - 2 * TILE_MAX_AGE
    if TILE_DIR.exists():
        for f in TILE_DIR.rglob("*.png"):
            if f.stat().st_mtime < cut:
                f.unlink(missing_ok=True)


# ---------------------------------------------------------------- Einstellungen je Benutzer
class PrefsIn(BaseModel):
    default_fuel: str | None = None


@app.get("/api/prefs")
def api_prefs_get(request: Request):
    uid, _ = who(request)
    con = db()
    r = con.execute("SELECT default_fuel FROM prefs WHERE user_id=?", (uid,)).fetchone()
    con.close()
    return {"default_fuel": r["default_fuel"] if r else None}


@app.put("/api/prefs")
def api_prefs_put(body: PrefsIn, request: Request):
    if body.default_fuel not in (None, "DIE", "SUP"):
        raise HTTPException(400, "default_fuel muss DIE oder SUP sein")
    uid, _ = who(request)
    con = db()
    con.execute("INSERT INTO prefs(user_id, default_fuel, updated) VALUES(?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET default_fuel=excluded.default_fuel, updated=excluded.updated",
                (uid, body.default_fuel, int(time.time())))
    con.commit()
    con.close()
    return {"default_fuel": body.default_fuel}


# ---------------------------------------------------------------- Administrator?
# Die Ingress-Header sagen nur, wer angemeldet ist. Ob die Person Administrator ist, fragt die App
# über die WebSocket-API von Home Assistant ab (Benutzerliste) und merkt es sich 10 Minuten.
_admin_cache: dict = {"ts": 0, "admins": set()}


async def ha_admins() -> set[str]:
    if time.time() - _admin_cache["ts"] < 600:
        return _admin_cache["admins"]
    import websockets
    url = HA_API.replace("https://", "wss://").replace("http://", "ws://").removesuffix("/api") + "/websocket"
    async with websockets.connect(url, open_timeout=10, close_timeout=2) as ws:
        json.loads(await ws.recv())  # auth_required
        await ws.send(json.dumps({"type": "auth", "access_token": SUP_TOKEN}))
        if json.loads(await ws.recv()).get("type") != "auth_ok":
            raise RuntimeError("Anmeldung an der WebSocket-API fehlgeschlagen")
        await ws.send(json.dumps({"id": 1, "type": "config/auth/list"}))
        msg = json.loads(await ws.recv())
    if not msg.get("success"):
        raise RuntimeError(msg.get("error", {}).get("message", "Benutzerliste nicht lesbar"))
    admins = {u["id"] for u in msg["result"] if u.get("is_admin") or "system-admin" in (u.get("group_ids") or [])}
    _admin_cache.update(ts=time.time(), admins=admins)
    return admins


async def is_admin(request: Request) -> bool:
    if not SUP_TOKEN:
        return True  # ohne Home Assistant (Docker): wer die App erreicht, verwaltet sie
    uid = request.headers.get("X-Remote-User-Id")
    if not uid:
        return False
    try:
        return uid in await ha_admins()
    except Exception as e:  # noqa: BLE001
        log.warning("Administrator-Prüfung fehlgeschlagen: %s", e)
        return False


@app.get("/api/me")
async def api_me(request: Request):
    uid, name = who(request)
    return {"id": uid, "name": name, "is_admin": await is_admin(request)}


# ---------------------------------------------------------------- Preisdaten exportieren / importieren
# Zum Zusammenführen zweier Installationen (z. B. Haus und Gartenhaus). Nur Tankstellen, Preise und
# Sammelrunden – Tankbuch, Alarme und Einstellungen hängen an Benutzern der jeweiligen Instanz.
EXPORT_FORMAT = "spritgrantler-preise-1"


@app.get("/api/export")
async def api_export(request: Request):
    if not await is_admin(request):
        raise HTTPException(403, "Nur Administratoren dürfen Preisdaten exportieren")
    import gzip
    con = db()
    try:
        data = {
            "format": EXPORT_FORMAT, "version": APP_VERSION, "exported": int(time.time()),
            "stations": [list(r) for r in con.execute(
                "SELECT id, name, address, postal, city, lat, lon, opening, updated FROM stations")],
            "prices": [list(r) for r in con.execute(
                "SELECT station_id, fuel, price, first_seen, last_seen FROM prices WHERE station_id < 900000")],
            "rounds": [list(r) for r in con.execute("SELECT ts, fuel, n, min, p25, median FROM rounds")],
        }
    finally:
        con.close()
    body = gzip.compress(json.dumps(data, separators=(",", ":")).encode())
    name = f"spritgrantler-preise-{datetime.now(TZ):%Y-%m-%d}.json.gz"
    return Response(body, media_type="application/gzip", headers={"Content-Disposition": f'attachment; filename="{name}"'})


def merge_import(con, data: dict) -> dict:
    """Führt Preisdaten zusammen, ohne Vorhandenes zu löschen."""
    st_new = 0
    for r in data.get("stations", []):
        cur = con.execute("INSERT OR IGNORE INTO stations(id, name, address, postal, city, lat, lon, opening, updated) "
                          "VALUES(?,?,?,?,?,?,?,?,?)", r[:9])
        st_new += cur.rowcount
    # Sammelrunden: nur übernehmen, wenn es in 10 Minuten um diesen Zeitpunkt noch keine gibt
    rd_new = 0
    for ts, fuel, n, mn, p25, med in data.get("rounds", []):
        if fuel not in FUELS:
            continue
        if con.execute("SELECT 1 FROM rounds WHERE fuel=? AND ts BETWEEN ? AND ?", (fuel, ts - 600, ts + 600)).fetchone():
            continue
        con.execute("INSERT OR IGNORE INTO rounds(ts, fuel, n, min, p25, median) VALUES(?,?,?,?,?,?)", (ts, fuel, n, mn, p25, med))
        rd_new += 1
    # Preise: gleicher Preis an derselben Tankstelle, der sich überschneidet oder höchstens 2 h Lücke hat,
    # wird zu einem Zeitraum verbunden; sonst als eigener Zeitraum eingefügt
    pr_new = pr_merged = 0
    for sid, fuel, price, fs, ls in data.get("prices", []):
        if fuel not in FUELS or sid >= 900000:
            continue
        hit = con.execute("""SELECT id, first_seen, last_seen FROM prices WHERE station_id=? AND fuel=? AND price=?
                             AND first_seen <= ? AND last_seen >= ? ORDER BY last_seen DESC LIMIT 1""",
                          (sid, fuel, price, ls + 7200, fs - 7200)).fetchone()
        if hit:
            nfs, nls = min(hit["first_seen"], fs), max(hit["last_seen"], ls)
            if (nfs, nls) != (hit["first_seen"], hit["last_seen"]):
                con.execute("UPDATE prices SET first_seen=?, last_seen=? WHERE id=?", (nfs, nls, hit["id"]))
            pr_merged += 1
        else:
            con.execute("INSERT INTO prices(station_id, fuel, price, first_seen, last_seen) VALUES(?,?,?,?,?)", (sid, fuel, price, fs, ls))
            pr_new += 1
    return {"stations": st_new, "rounds": rd_new, "prices_new": pr_new, "prices_merged": pr_merged}


@app.post("/api/import")
async def api_import(request: Request):
    if not await is_admin(request):
        raise HTTPException(403, "Nur Administratoren dürfen Preisdaten importieren")
    import gzip
    raw = await request.body()
    if len(raw) > 200 * 1024 * 1024:
        raise HTTPException(413, "Datei zu groß")
    try:
        data = json.loads(gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)
    except Exception:  # noqa: BLE001
        raise HTTPException(400, "Keine gültige Spritgrantler-Exportdatei")
    if not isinstance(data, dict) or data.get("format") != EXPORT_FORMAT:
        raise HTTPException(400, "Keine gültige Spritgrantler-Exportdatei")
    res = await asyncio.to_thread(merge_import_tx, data)
    _live_cache.clear()
    log.info("Preisdaten importiert: %s", res)
    return res


def merge_import_tx(data: dict) -> dict:
    con = db()
    try:
        res = merge_import(con, data)
        con.commit()
        return res
    finally:
        con.close()


# ---------------------------------------------------------------- Daten löschen
class ResetIn(BaseModel):
    prices: bool = False
    fillups: bool = False
    tiles: bool = False


@app.post("/api/reset")
async def api_reset(body: ResetIn, request: Request):
    """Löscht gezielt Daten: Preise/Statistik (alle, nur Administratoren), eigenes Tankbuch, Kartenkacheln."""
    import shutil
    uid, _ = who(request)
    if body.prices and not await is_admin(request):
        raise HTTPException(403, "Preise und Statistik dürfen nur Administratoren löschen")
    done = []
    con = db()
    if body.prices:
        for tbl in ("prices", "rounds", "stations"):
            con.execute(f"DELETE FROM {tbl}")
        _live_cache.clear()
        STATE["last_round"] = None
        done.append("prices")
    if body.fillups:
        con.execute("DELETE FROM fillups WHERE user_id=?", (uid,))
        done.append("fillups")
    con.commit()
    if body.prices or body.fillups:
        con.execute("VACUUM")
    con.close()
    if body.tiles and TILE_DIR.exists():
        shutil.rmtree(TILE_DIR, ignore_errors=True)
        done.append("tiles")
    log.info("Daten gelöscht: %s", ", ".join(done) or "nichts")
    return {"deleted": done}


@app.get("/")
def index():
    return FileResponse(BASE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
