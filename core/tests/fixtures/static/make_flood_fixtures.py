"""Build the flood-map test fixtures.

These are small hand-built GeoJSON files, NOT real FEMA data. They exist so the lookup
math (point-in-polygon, nearest distance, status combination) is testable offline. The
polygons are placed over real NYC waterfront areas so the four status cases are
geographically sensible, and are deliberately arranged so that:

  * Red Hook, Brooklyn       -> in BOTH maps
  * Lower Manhattan (Pier 11)-> in the 2007 effective map ONLY
  * Gowanus, Brooklyn        -> in the 2015 preliminary map ONLY  (the 2015 maps
                                expanded the floodplain, which is the real pattern)
  * Upper West Side          -> in NEITHER map

Real NFHL extracts replace these in phase 2; see docs and the setup_flood job.
"""

import json
from pathlib import Path

OUT = Path(__file__).parent


def box(west, south, east, north, zone, sfha="T"):
    return {
        "type": "Feature",
        "properties": {"FLD_ZONE": zone, "SFHA_TF": sfha},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[
                [west, south], [east, south], [east, north], [west, north], [west, south],
            ]],
        },
    }


def collection(features):
    return {
        "type": "FeatureCollection",
        "crs": {"type": "name", "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"}},
        "features": features,
    }


# --- 2007 effective map: Red Hook + the Lower Manhattan waterfront ---
effective = collection([
    # Red Hook, Brooklyn (also in the 2015 map).
    box(-74.0200, 40.6700, -74.0050, 40.6800, "AE"),
    # Lower Manhattan east waterfront, around Pier 11 (NOT in the 2015 fixture).
    box(-74.0120, 40.7000, -74.0000, 40.7080, "AE"),
    # A coastal high-velocity zone on the Rockaways, for a V-zone case.
    box(-73.8400, 40.5700, -73.8000, 40.5800, "VE"),
    # An X zone: mapped, but NOT a Special Flood Hazard Area. Must be ignored.
    box(-73.9800, 40.7500, -73.9700, 40.7600, "X", sfha="F"),
])

# --- 2015 preliminary map: Red Hook + Gowanus (the expanded floodplain) ---
preliminary = collection([
    # Red Hook again, very slightly wider.
    box(-74.0210, 40.6690, -74.0040, 40.6810, "AE"),
    # Gowanus, Brooklyn: added by the 2015 preliminary maps (NOT in the 2007 fixture).
    box(-73.9950, 40.6700, -73.9850, 40.6800, "AE"),
])

(OUT / "flood_effective_2007.geojson").write_text(json.dumps(effective, indent=1))
(OUT / "flood_prelim_2015.geojson").write_text(json.dumps(preliminary, indent=1))
print("wrote both fixtures to", OUT)
