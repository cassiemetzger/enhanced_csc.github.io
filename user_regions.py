"""Turn an exact location into a broad world region, e.g. "Eastern North America".

Only the broad region (continent + general direction) is ever shown publicly;
exact coordinates and institution names stay on the server.
"""
import math

_CONTINENT_CODES = {
    "Africa": "DZ AO BJ BW BF BI CV CM CF TD KM CG CD CI DJ EG GQ ER SZ ET GA GM GH GN GW KE LS LR LY MG MW ML MR MU YT MA MZ NA NE NG RE RW ST SN SC SL SO ZA SS SD TZ TG TN UG EH ZM ZW SH",
    "Asia": "AF AM AZ BH BD BT BN KH CN CY GE HK IN ID IR IQ IL JP JO KZ KW KG LA LB MO MY MV MN MM NP KP OM PK PS PH QA SA SG KR LK SY TW TJ TH TL TR TM AE UZ VN YE",
    "Europe": "AL AD AT BY BE BA BG HR CZ DK EE FO FI FR DE GI GR GG HU IS IE IM IT JE XK LV LI LT LU MT MD MC ME NL MK NO PL PT RO RU SM RS SK SI ES SJ SE CH UA GB VA AX",
    "North America": "AG BS BB BZ CA KY CR CU DM DO SV GL GD GP GT HT HN JM MQ MX MS NI PA PR KN LC PM VC TT TC US VG VI AW BM BQ CW SX MF BL AI",
    "South America": "AR BO BR CL CO EC FK GF GY PY PE SR UY VE GS",
    "Oceania": "AS AU CK FJ PF GU KI MH FM NR NC NZ NU NF MP PW PG PN WS SB TK TO TV VU WF CC CX HM",
    "Antarctica": "AQ BV TF",
}
CONTINENT_BY_COUNTRY = {
    code: continent for continent, codes in _CONTINENT_CODES.items() for code in codes.split()
}

# Reference point for each continent, the radius (degrees) that counts as "Central",
# and how far from the reference point the map bubble for each direction is drawn.
# Tune these if a region label looks wrong for a particular country.
CONTINENT_CENTER = {
    "North America": (40, -100, 10, 14),
    "South America": (-15, -60, 10, 12),
    "Europe": (50, 12, 7, 10),
    "Africa": (5, 20, 12, 14),
    "Asia": (35, 95, 8, 18),
    "Oceania": (-25, 140, 12, 14),
}
_DIRECTION_ADJECTIVE = {"N": "Northern", "S": "Southern", "E": "Eastern", "W": "Western", "C": "Central"}


def _nearest_continent(lat, lon):
    """Fallback when no country code is known (approximate)."""
    def distance(center):
        clat, clon = center[0], center[1]
        a = math.radians(lat), math.radians(lon)
        b = math.radians(clat), math.radians(clon)
        cosine = (math.sin(a[0]) * math.sin(b[0])
                  + math.cos(a[0]) * math.cos(b[0]) * math.cos(a[1] - b[1]))
        return math.acos(max(-1, min(1, cosine)))
    return min(CONTINENT_CENTER, key=lambda name: distance(CONTINENT_CENTER[name]))


def broad_region(lat, lon, country_code=None):
    """Return {"continent", "label", "lat", "lon"} -- the lat/lon is a fixed anchor
    point for the region, never the real location."""
    continent = CONTINENT_BY_COUNTRY.get((country_code or "").strip().upper())
    if continent is None:
        continent = _nearest_continent(lat, lon)
    if continent == "Antarctica":
        return {"continent": continent, "label": "Antarctica", "lat": -80.0, "lon": 0.0}

    clat, clon, central_radius, offset = CONTINENT_CENTER[continent]
    dlat = lat - clat
    dlon = (lon - clon + 180) % 360 - 180          # wrap across the date line
    dlon *= math.cos(math.radians(clat))
    if math.hypot(dlat, dlon) <= central_radius:
        direction = "C"
    elif abs(dlat) >= abs(dlon):
        direction = "N" if dlat > 0 else "S"
    else:
        direction = "E" if dlon > 0 else "W"

    anchor_lat, anchor_lon = clat, clon
    if direction == "N":
        anchor_lat += offset
    elif direction == "S":
        anchor_lat -= offset
    elif direction in "EW":
        step = offset / max(0.3, math.cos(math.radians(clat)))
        anchor_lon += step if direction == "E" else -step
    return {
        "continent": continent,
        "label": f"{_DIRECTION_ADJECTIVE[direction]} {continent}",
        "lat": round(anchor_lat, 2),
        "lon": round(anchor_lon, 2),
    }