#!/usr/bin/env python3
"""Look up map coordinates for the institutions that users entered at sign-up.

    python geocode_institutions.py            # geocode new institutions
    python geocode_institutions.py --retry    # also retry ones that failed before

Reads approved users' institutions from users.db and writes
<ECSC_DATA>/institution_locations.json. Existing entries (including ones you
edit by hand) are never overwritten. Institutions that can't be found are
listed at the end and saved with "lat": null so you can fill them in manually.

Uses OpenStreetMap Nominatim (free, ~1 request/second). Run it on a machine
with internet access, e.g. the VM:
    sudo -u cscagn /opt/csc-agn/.venv/bin/python /opt/csc-agn/geocode_institutions.py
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
USER_AGENT = "eCSC-user-map/1.0 (contact: cassidy.metzger@sao.si.edu)"  # Nominatim requires a real contact


def normalize(text):
    return " ".join(text.split()).casefold()


def lookup(query):
    url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
        {"q": query, "format": "json", "limit": 1, "addressdetails": 1}
    )
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=20) as response:
        results = json.load(response)
    if not results:
        return None
    hit = results[0]
    return {
        "lat": float(hit["lat"]),
        "lon": float(hit["lon"]),
        "country": hit.get("address", {}).get("country", ""),
    }


def geocode(institution):
    # Try the full text, then just the first comma-separated part
    # ("University of X, Department of Y" -> "University of X").
    candidates = [institution]
    head = institution.split(",")[0].strip()
    if head and head != institution:
        candidates.append(head)
    for query in candidates:
        found = lookup(query)
        time.sleep(1.1)  # Nominatim usage policy: max 1 request per second
        if found:
            return found
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--retry", action="store_true", help="retry institutions that previously failed")
    args = parser.parse_args()

    con = sqlite3.connect(f"{USERS_DB.resolve().as_uri()}?mode=ro", uri=True)
    columns = {row[1] for row in con.execute("PRAGMA table_info(users)")}
    where = "approved=1 AND " if "approved" in columns else ""
    names = [r[0] for r in con.execute(
        f"SELECT institution FROM users WHERE {where}institution IS NOT NULL AND TRIM(institution) != ''"
    )]
    con.close()

    locations = json.loads(LOCATIONS.read_text()) if LOCATIONS.is_file() else {}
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
        except Exception as error:  # noqa: BLE001 - network problems shouldn't lose earlier results
            print(f"  ERROR {display}: {error}")
            found = None
        if found:
            locations[key] = {"name": display, **found}
            print(f"  ok    {display} -> {found['lat']:.3f}, {found['lon']:.3f} ({found['country']})")
        else:
            locations[key] = {"name": display, "lat": None, "lon": None, "country": ""}
            failed.append(display)
            print(f"  FAIL  {display}")
        LOCATIONS.write_text(json.dumps(locations, indent=2, ensure_ascii=False))

    LOCATIONS.write_text(json.dumps(locations, indent=2, ensure_ascii=False))
    print(f"Wrote {LOCATIONS}")
    if failed:
        print(f"\n{len(failed)} not found. Edit {LOCATIONS} and fill in lat/lon/country by hand:")
        for name in failed:
            print("  -", name)
    return 0


if __name__ == "__main__":
    sys.exit(main())