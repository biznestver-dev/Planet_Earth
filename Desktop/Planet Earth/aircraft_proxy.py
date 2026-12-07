import json
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


OPENSKY_URL = (
    "https://opensky-network.org/api/states/all"
    "?lamin=-85&lomin=-180&lamax=85&lomax=180"
)
CACHE_SECONDS = 20
METADATA_URL = "https://api.adsbdb.com/v0/aircraft/"
METADATA_CACHE_SECONDS = 6 * 60 * 60
METADATA_RETRY_SECONDS = 120
MAX_NEW_LOOKUPS_PER_REFRESH = 12
MAX_PENDING_LOOKUPS = 60
aircraft_cache = None
aircraft_cache_time = 0.0
aircraft_cache_lock = threading.Lock()
aircraft_metadata_cache = {}
aircraft_metadata_pending = set()
aircraft_metadata_lock = threading.Lock()
aircraft_metadata_executor = ThreadPoolExecutor(max_workers=4)


def load_aircraft_metadata(icao):
    request = urllib.request.Request(
        f"{METADATA_URL}{icao}",
        headers={"User-Agent": "PlanetEarthLiveAircraft/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError):
        metadata = {}
        expires_in = METADATA_RETRY_SECONDS
    else:
        response_data = payload.get("response") if isinstance(payload, dict) else None
        aircraft_data = response_data.get("aircraft") if isinstance(response_data, dict) else None
        aircraft_data = aircraft_data if isinstance(aircraft_data, dict) else {}
        metadata = {
            "t": aircraft_data.get("icao_type") or "",
            "manufacturer": aircraft_data.get("manufacturer") or "",
            "model": aircraft_data.get("model") or "",
            "registration": aircraft_data.get("registration") or "",
        }
        expires_in = METADATA_CACHE_SECONDS

    with aircraft_metadata_lock:
        aircraft_metadata_cache[icao] = (time.monotonic() + expires_in, metadata)
        aircraft_metadata_pending.discard(icao)


def enrich_aircraft(aircraft):
    new_lookups = 0
    for plane in aircraft:
        icao = str(plane.get("hex") or "").strip().lower()
        metadata = {}
        if re.fullmatch(r"[0-9a-f]{6}", icao):
            with aircraft_metadata_lock:
                cached = aircraft_metadata_cache.get(icao)
                if cached and cached[0] > time.monotonic():
                    metadata = cached[1]
                else:
                    aircraft_metadata_cache.pop(icao, None)
                    if (
                        icao not in aircraft_metadata_pending
                        and new_lookups < MAX_NEW_LOOKUPS_PER_REFRESH
                        and len(aircraft_metadata_pending) < MAX_PENDING_LOOKUPS
                    ):
                        aircraft_metadata_pending.add(icao)
                        aircraft_metadata_executor.submit(load_aircraft_metadata, icao)
                        new_lookups += 1

        plane["t"] = metadata.get("t", "")
        plane["manufacturer"] = metadata.get("manufacturer", "")
        plane["model"] = metadata.get("model", "")
        plane["registration"] = metadata.get("registration", "")


def load_aircraft():
    request = urllib.request.Request(
        OPENSKY_URL,
        headers={"User-Agent": "PlanetEarthLiveAircraft/1.0"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.load(response)

    states = payload.get("states") or []
    aircraft = []
    for state in states:
        if len(state) < 11 or state[5] is None or state[6] is None or state[8] is not False:
            continue
        barometric_m = state[7]
        geometric_m = state[13] if len(state) > 13 else None
        if barometric_m is not None and not 0 <= barometric_m <= 20000:
            barometric_m = None
        if geometric_m is not None and not 0 <= geometric_m <= 20000:
            geometric_m = None
        if barometric_m is None:
            barometric_m = geometric_m
        aircraft.append({
            "hex": state[0],
            "flight": state[1] or "",
            "r": state[2] or "",
            "ts": state[3] * 1000 if state[3] is not None else None,
            "lat": state[6],
            "lon": state[5],
            "alt_baro": barometric_m * 3.28084 if barometric_m is not None else None,
            "alt_geom": geometric_m * 3.28084 if geometric_m is not None else None,
            "gs": state[9] * 1.943844 if state[9] is not None else 0,
            "track": state[10] or 0,
            "vr": state[11] or 0,
            "t": "",
        })

    aircraft.sort(key=lambda plane: plane["alt_baro"] or plane["alt_geom"] or 0, reverse=True)
    return {"ac": aircraft[:1000]}


class AircraftHandler(SimpleHTTPRequestHandler):
    def do_GET(self):
        global aircraft_cache, aircraft_cache_time
        if urlparse(self.path).path != "/api/aircraft":
            super().do_GET()
            return

        try:
            with aircraft_cache_lock:
                now = time.monotonic()
                if aircraft_cache is None or now - aircraft_cache_time >= CACHE_SECONDS:
                    aircraft_cache = load_aircraft()
                    aircraft_cache_time = now
                response_data = {"ac": [plane.copy() for plane in aircraft_cache["ac"]]}
            enrich_aircraft(response_data["ac"])
            body = json.dumps(response_data).encode("utf-8")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
            self.send_error(502, f"Aircraft data unavailable: {error}")
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 4173), AircraftHandler)
    print("Aircraft proxy listening at http://127.0.0.1:4173")
    server.serve_forever()
