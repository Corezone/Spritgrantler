"""Strecke von A nach B: Route über OSRM (OpenStreetMap) und Tankstellen im Korridor entlang der Route."""
import math

OSRM = "https://router.project-osrm.org/route/v1/driving/{lon1},{lat1};{lon2},{lat2}"
_route_cache: dict = {}


def _key(a, b):
    return (round(a[0], 3), round(a[1], 3), round(b[0], 3), round(b[1], 3))


async def fetch_route(client, a, b) -> dict:
    """Route als Liste von (lat, lon) plus Länge und Fahrzeit. Fällt auf die Luftlinie zurück."""
    k = _key(a, b)
    if k in _route_cache:
        return _route_cache[k]
    try:
        r = await client.get(OSRM.format(lat1=a[0], lon1=a[1], lat2=b[0], lon2=b[1]),
                             params={"overview": "full", "geometries": "geojson", "alternatives": "false", "steps": "false"},
                             timeout=20)
        r.raise_for_status()
        rt = r.json()["routes"][0]
        res = {"coords": [(lat, lon) for lon, lat in rt["geometry"]["coordinates"]],
               "distance_km": rt["distance"] / 1000, "duration_min": rt["duration"] / 60, "exact": True}
    except Exception:  # noqa: BLE001
        d = haversine(a[0], a[1], b[0], b[1])
        n = max(2, int(d / 2))
        res = {"coords": [(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n) for i in range(n + 1)],
               "distance_km": d, "duration_min": d / 70 * 60, "exact": False}
    if len(_route_cache) > 200:
        _route_cache.clear()
    _route_cache[k] = res
    return res


def haversine(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    h = 0.5 - math.cos((lat2 - lat1) * p) / 2 + math.cos(lat1 * p) * math.cos(lat2 * p) * (1 - math.cos((lon2 - lon1) * p)) / 2
    return 12742 * math.asin(math.sqrt(h))


class Corridor:
    """Projiziert die Route in ein lokales km-Raster und misst Abstand und Position entlang der Strecke."""

    def __init__(self, coords):
        self.lat0 = sum(c[0] for c in coords) / len(coords)
        self.kx = 111.32 * math.cos(math.radians(self.lat0))
        self.ky = 110.57
        self.pts = [(c[1] * self.kx, c[0] * self.ky) for c in coords]
        self.cum = [0.0]
        for i in range(1, len(self.pts)):
            (x1, y1), (x2, y2) = self.pts[i - 1], self.pts[i]
            self.cum.append(self.cum[-1] + math.hypot(x2 - x1, y2 - y1))
        lats, lons = [c[0] for c in coords], [c[1] for c in coords]
        self.bbox = (min(lats), max(lats), min(lons), max(lons))

    def locate(self, lat, lon):
        """(Abstand zur Route in km, Position entlang der Route in km)."""
        px, py = lon * self.kx, lat * self.ky
        best = (1e9, 0.0)
        for i in range(1, len(self.pts)):
            (x1, y1), (x2, y2) = self.pts[i - 1], self.pts[i]
            dx, dy = x2 - x1, y2 - y1
            seg = dx * dx + dy * dy
            t = 0.0 if seg == 0 else max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg))
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
            if d < best[0]:
                best = (d, self.cum[i - 1] + t * math.sqrt(seg))
        return best

    def in_bbox(self, lat, lon, km):
        dlat, dlon = km / 111.0, km / max(1e-6, self.kx)
        a, b, c, d = self.bbox
        return a - dlat <= lat <= b + dlat and c - dlon <= lon <= d + dlon

    def samples(self, every_km=12, max_n=8):
        """Punkte entlang der Route für Live-Abfragen bei der E-Control."""
        total = self.cum[-1]
        n = min(max_n, max(1, int(total / every_km) + 1))
        out = []
        for j in range(n):
            target = total * (j + 0.5) / n
            i = next((k for k in range(1, len(self.cum)) if self.cum[k] >= target), len(self.cum) - 1)
            x, y = self.pts[i]
            out.append((y / self.ky, x / self.kx))
        return out


def thin(coords, max_points=700):
    if len(coords) <= max_points:
        return coords
    step = len(coords) / max_points
    out = [coords[int(i * step)] for i in range(max_points)]
    out.append(coords[-1])
    return out
