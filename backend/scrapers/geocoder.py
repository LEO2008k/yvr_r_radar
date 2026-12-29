import time
import httpx
import urllib.parse
from typing import Tuple, Optional

# In-memory cache to avoid redundant lookups for the same address
_GEOCODE_CACHE: dict[str, Tuple[Optional[float], Optional[float]]] = {}
_LAST_NOMINATIM_CALL = 0.0

# Built-in Lower Mainland & BC coordinates (zero external API calls)
KNOWN_LOCATIONS: dict[str, Tuple[float, float]] = {
    "vancouver": (49.2827, -123.1207),
    "downtown vancouver": (49.2827, -123.1207),
    "surrey": (49.1913, -122.8490),
    "burnaby": (49.2488, -122.9805),
    "richmond": (49.1666, -123.1336),
    "coquitlam": (49.2838, -122.7932),
    "port coquitlam": (49.2625, -122.7811),
    "port moody": (49.2849, -122.8678),
    "new westminster": (49.2057, -122.9110),
    "north vancouver": (49.3200, -123.0724),
    "west vancouver": (49.3286, -123.1602),
    "maple ridge": (49.2197, -122.5929),
    "maple-ridge": (49.2197, -122.5929),
    "pitt meadows": (49.2215, -122.6895),
    "mission": (49.1337, -122.3111),
    "langley": (49.1042, -122.6604),
    "abbotsford": (49.0504, -122.3045),
    "chilliwack": (49.1747, -121.9532),
    "squamish": (49.7016, -123.1558),
    "whistler": (50.1163, -122.9574),
    "white rock": (49.0253, -122.8030),
    "white-rock": (49.0253, -122.8030),
    "delta": (49.0847, -123.0586),
    "bc place": (49.2768, -123.1120),
    "rogers arena": (49.2778, -123.1088),
    "vancouver convention centre": (49.2890, -123.1163),
    "canada place": (49.2888, -123.1111),
    "pacific central station": (49.2736, -123.0978),
    "yvr": (49.1967, -123.1815),
    "vancouver international airport": (49.1967, -123.1815),
    "granville island": (49.2712, -123.1340),
    "stanley park": (49.3043, -123.1443),
    "science world": (49.2734, -123.1038),
    "queen elizabeth theatre": (49.2800, -123.1124),
    "orpheum": (49.2803, -123.1204),
    "commodore ballroom": (49.2806, -123.1213),
    "pne": (49.2819, -123.0389),
    "pacific coliseum": (49.2856, -123.0425),
    "metrotown": (49.2276, -123.0076),
    "river rock": (49.1963, -123.1269),
    "tsawwassen": (49.0084, -123.1281),
    "horseshoe bay": (49.3742, -123.2728),
}


def get_lat_lng(address: str) -> Tuple[Optional[float], Optional[float]]:
    """
    100% free geocoder using local Lower Mainland lookup + OpenStreetMap Nominatim fallback.
    Zero paid APIs (Google Geocoding API completely removed).
    """
    global _LAST_NOMINATIM_CALL

    if not address or not address.strip():
        return None, None

    raw = address.strip()
    norm = raw.lower()

    # 1. Instant local match for known cities/venues (zero network calls)
    if norm in KNOWN_LOCATIONS:
        return KNOWN_LOCATIONS[norm]

    search_address = f"{raw}, BC, Canada" if "canada" not in norm and "bc" not in norm else raw

    if search_address in _GEOCODE_CACHE:
        return _GEOCODE_CACHE[search_address]

    # 2. Free OpenStreetMap Nominatim fallback (strictly rate-limited to <= 1 req/sec)
    elapsed = time.monotonic() - _LAST_NOMINATIM_CALL
    if elapsed < 1.1:
        time.sleep(1.1 - elapsed)
    _LAST_NOMINATIM_CALL = time.monotonic()

    url = (
        "https://nominatim.openstreetmap.org/search"
        f"?q={urllib.parse.quote(search_address)}&format=json&limit=1&countrycodes=ca"
    )
    headers = {
        "User-Agent": "YVR-Rideshare-Radar/2.0 (self-hosted personal app)",
        "Accept-Language": "en",
    }

    try:
        with httpx.Client(headers=headers, timeout=8.0) as client:
            response = client.get(url)
            if response.status_code == 200:
                data = response.json()
                if isinstance(data, list) and len(data) > 0:
                    lat = float(data[0]["lat"])
                    lng = float(data[0]["lon"])
                    _GEOCODE_CACHE[search_address] = (lat, lng)
                    return lat, lng
    except Exception as e:
        print(f"Nominatim geocoding failed for '{search_address}': {e}")

    # 3. Partial local venue/city substring fallback before returning None
    for key, coords in KNOWN_LOCATIONS.items():
        if key in norm:
            _GEOCODE_CACHE[search_address] = coords
            return coords

    _GEOCODE_CACHE[search_address] = (None, None)
    return None, None
