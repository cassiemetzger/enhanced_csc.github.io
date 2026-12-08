"""Map a US state to one of the four broad US Census regions.

Only the broad region (Northeast, Midwest, South, West) is ever shown publicly --
never the state, institution, or exact location.
"""

_STATES = {
    "Northeast": "Connecticut, Maine, Massachusetts, New Hampshire, Rhode Island, Vermont, "
                 "New Jersey, New York, Pennsylvania",
    "Midwest": "Illinois, Indiana, Michigan, Ohio, Wisconsin, Iowa, Kansas, Minnesota, "
               "Missouri, Nebraska, North Dakota, South Dakota",
    "South": "Delaware, District of Columbia, Florida, Georgia, Maryland, North Carolina, "
             "South Carolina, Virginia, West Virginia, Alabama, Kentucky, Mississippi, "
             "Tennessee, Arkansas, Louisiana, Oklahoma, Texas",
    "West": "Arizona, Colorado, Idaho, Montana, Nevada, New Mexico, Utah, Wyoming, "
            "Alaska, California, Hawaii, Oregon, Washington",
}
REGION_BY_STATE = {
    state.strip().casefold(): region
    for region, states in _STATES.items() for state in states.split(",")
}

# Fixed map point for each region (a central spot, not any user's location).
REGION_ANCHOR = {
    "Northeast": (42.0, -75.0),
    "Midwest": (41.5, -90.5),
    "South": (33.5, -86.0),
    "West": (40.0, -113.0),
}
REGION_LABEL = {
    "Northeast": "Northeastern United States",
    "Midwest": "Midwestern United States",
    "South": "Southern United States",
    "West": "Western United States",
}


def us_region(state):
    """Return (label, lat, lon) for a US state name, or None if it isn't recognised."""
    region = REGION_BY_STATE.get((state or "").strip().casefold())
    if region is None:
        return None
    lat, lon = REGION_ANCHOR[region]
    return REGION_LABEL[region], lat, lon