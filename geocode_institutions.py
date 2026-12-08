#!/usr/bin/env python3
"""Look up the country of each institution that users entered at sign-up.

    python geocode_institutions.py            # look up new institutions
    python geocode_institutions.py --retry    # also retry ones that failed before
    python geocode_institutions.py --backfill # add country info to older entries

Reads approved users' institutions from users.db and writes
<data folder>/institution_locations.json. Each entry stores the institution's
coordinates plus its country (name, ISO code, and a representative point for
the country) and, for the US, the state. The website shows only the country,
or for the US one of four broad regions; never the state or exact location. Existing
entries, including ones you edit by hand, are never overwritten.

Uses OpenStreetMap Nominatim (free, ~1 request/second). Run it on the VM with the
same data folder as the website, e.g.:
    cd /opt/csc-agn
    sudo -u cscagn env IMBH_DATA=/var/lib/csc-agn/appdata \\
        /opt/csc-agn/.venv/bin/python geocode_institutions.py
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.parse
import urllib.request

from ecsc.common import DATA, USERS_DB

LOCATIONS = DATA / "institution_locations.json"
USER_AGENT = "eCSC-user-map/1.0 (contact: set-your-email@example.edu)"  # Nominatim requires a real contact
BASE = "https://nominatim.openstreetmap.org/"


def normalize(text):
    return " ".join(text.split()).casefold()


def _get(endpoint, **params):
    params.update(format="json", **{"accept-language": "en"})
    request = urllib.request.Request(
        BASE + endpoint + "?" + urllib.parse.urlencode(params), headers={"User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.load(response)
    time.sleep(1.1)  # Nominatim usage policy: max 1 request per second
    return data


def lookup(query):
    results = _get("search", q=query, limit=1, addressdetails=1)
    if not results:
        return None
    hit = results[0]
    address = hit.get("address", {})
    return {
        "lat": float(hit["lat"]),
        "lon": float(hit["lon"]),
        "country": address.get("country", ""),
        "country_code": address.get("country_code", "").upper(),
        "state": address.get("state", ""),
    }


def reverse_place(lat, lon):
    address = _get("reverse", lat=lat, lon=lon, zoom=5).get("address", {})
    return address.get("country", ""), address.get("country_code", "").upper(), address.get("state", "")


def country_point(code, name):
    """A representative point for a whole country."""
    for extra in ({"featuretype": "country"}, {}):
        results = _get("search", q=name, countrycodes=code.lower(), limit=1, **extra)
        if results:
            return float(results[0]["lat"]), float(results[0]["lon"])
    return None


def geocode(institution):
    # Try the full text, then just the first comma-separated part
    # ("University of X, Department of Y" -> "University of X").
    candidates = [institution]
    head = institution.split(",")[0].strip()
    if head and head != institution:
        candidates.append(head)
    for query in candidates:
        found = lookup(query)
        if found:
            return found
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--retry", action="store_true", help="retry institutions that previously failed")
    parser.add_argument("--backfill", action="store_true",
                        help="add missing country info to entries that already have coordinates")
    args = parser.parse_args()

    con = sqlite3.connect(f"{USERS_DB.resolve().as_uri()}?mode=ro", uri=True)
    columns = {row[1] for row in con.execute("PRAGMA table_info(users)")}
    if "institution" not in columns:
        sys.exit(f"{USERS_DB} has no 'institution' column yet.")
    where = "approved=1 AND " if "approved" in columns else ""
    names = [r[0] for r in con.execute(
        f"SELECT institution FROM users WHERE {where}institution IS NOT NULL AND TRIM(institution) != ''"
    )]
    con.close()

    locations = json.loads(LOCATIONS.read_text()) if LOCATIONS.is_file() else {}
    save = lambda: LOCATIONS.write_text(json.dumps(locations, indent=2, ensure_ascii=False))
    points = {  # country code -> (lat, lon), reused so each country is looked up once
        e["country_code"]: (e["country_lat"], e["country_lon"])
        for e in locations.values()
        if e.get("country_code") and e.get("country_lat") is not None
    }

    def ensure_country(entry):
        """Fill in country name/code/point for an entry that has coordinates."""
        if not entry.get("country_code") or (entry["country_code"] == "US" and "state" not in entry):
            country, code, state = reverse_place(entry["lat"], entry["lon"])
            entry["country"] = entry.get("country") or country
            entry["country_code"] = entry.get("country_code") or code
            if entry["country_code"] == "US":
                entry["state"] = state       # used only to pick a broad US region
        code = entry.get("country_code")
        if code and entry.get("country_lat") is None:
            if code not in points:
                found = country_point(code, entry.get("country") or code)
                if found:
                    points[code] = found
            if code in points:
                entry["country_lat"], entry["country_lon"] = points[code]

    if args.backfill:
        for key, entry in locations.items():
            complete = (entry.get("country_code") and entry.get("country_lat") is not None
                        and (entry["country_code"] != "US" or "state" in entry))
            if entry.get("lat") is None or complete:
                continue
            try:
                ensure_country(entry)
                print(f"  fill  {entry.get('name', key)} -> {entry.get('country')} ({entry.get('country_code')})")
            except Exception as error:  # noqa: BLE001
                print(f"  ERROR {entry.get('name', key)}: {error}")
            save()

    todo = {}
    for name in names:
        key = normalize(name)
        entry = locations.get(key)
        if entry is None or (args.retry and entry.get("lat") is None):
            todo.setdefault(key, " ".join(name.split()))

    print(f"{len(set(map(normalize, names)))} institutions, {len(todo)} to look up")
    failed = []
    for key, display in todo.items():
        try:
            found = geocode(display)
            if found:
                locations[key] = {"name": display, **found}
                ensure_country(locations[key])
        except Exception as error:  # noqa: BLE001 - network problems shouldn't lose earlier results
            print(f"  ERROR {display}: {error}")
            found = None
        if found:
            print(f"  ok    {display} -> {locations[key]['country']} ({locations[key]['country_code']})")
        else:
            locations.setdefault(key, {"name": display, "lat": None, "lon": None, "country": ""})
            failed.append(display)
            print(f"  FAIL  {display}")
        save()

    save()
    print(f"Wrote {LOCATIONS}")
    if failed:
        print(f"\n{len(failed)} not found. Edit {LOCATIONS} and fill in lat/lon/country/country_code by hand:")
        for name in failed:
            print("  -", name)
    return 0


if __name__ == "__main__":
    sys.exit(main())