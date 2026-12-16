"""Where Menions delivers: Kampala Capital City (its five divisions: Central, Kawempe, Makindye,
Nakawa and Rubaga), plus a corridor along Entebbe Road out to Kajjansi and not past it.

Both shapes are in app/data/service_area.geojson (from OpenStreetMap): the city's boundary as a
polygon, and the road as a line with a corridor width either side ("corridor_m"). The corridor
ends square at Kajjansi, so nothing beyond it counts as inside.

A location is INSIDE, on the EDGE (outside, but within SERVICE_AREA_EDGE_M of the area: an owner
or admin decides), or OUTSIDE (refused). No map service is called: it's plain geometry on our
own copy of the shapes."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from app.config import get_settings

SHAPES = Path(__file__).parent / "data" / "service_area.geojson"
AREA_NAME = "Kampala's five divisions and along Entebbe Road as far as Kajjansi"
_M_PER_DEGREE = 111_320

Point = tuple[float, float]  # (lng, lat), as GeoJSON has it


class Where(StrEnum):
    INSIDE = "inside"
    EDGE = "edge"
    OUTSIDE = "outside"


@dataclass(frozen=True)
class Check:
    where: Where
    metres_outside: int  # 0 when inside

    @property
    def distance_text(self) -> str:
        m = self.metres_outside
        return f"{m} m" if m < 1000 else f"{m / 1000:.1f} km"


@dataclass(frozen=True)
class _Shapes:
    polygons: list[list[list[Point]]]  # each: [outer ring, holes...]
    corridors: list[tuple[list[Point], float]]  # (line, metres either side)


@lru_cache(maxsize=1)
def _shapes() -> _Shapes:
    polygons, corridors = [], []
    for feature in json.loads(SHAPES.read_text())["features"]:
        geometry = feature["geometry"]
        if geometry["type"] in ("Polygon", "MultiPolygon"):
            polys = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
            polygons += [[[(float(x), float(y)) for x, y in ring] for ring in poly] for poly in polys]
        elif geometry["type"] == "LineString":
            line = [(float(x), float(y)) for x, y in geometry["coordinates"]]
            corridors.append((line, float(feature["properties"]["corridor_m"])))
    return _Shapes(polygons, corridors)


def _in_ring(ring: list[Point], lat: float, lng: float) -> bool:
    inside = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:], strict=False):
        if (y1 > lat) != (y2 > lat) and lng < (x2 - x1) * (lat - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def _segment(a: Point, b: Point, lat: float, lng: float) -> tuple[float, float]:
    """(distance in metres from the point to segment a-b, where along it: 0 at a, 1 at b; unclamped).
    Flat-earth maths: exact enough over a few kilometres."""
    kx, ky = _M_PER_DEGREE * math.cos(math.radians(lat)), _M_PER_DEGREE
    ax, ay = (a[0] - lng) * kx, (a[1] - lat) * ky
    dx, dy = (b[0] - a[0]) * kx, (b[1] - a[1]) * ky
    length = dx * dx + dy * dy
    t = 0.0 if length == 0 else -(ax * dx + ay * dy) / length
    c = max(0.0, min(1.0, t))
    return math.hypot(ax + c * dx, ay + c * dy), t


def _metres_to_ring(ring: list[Point], lat: float, lng: float) -> float:
    return min(_segment(a, b, lat, lng)[0] for a, b in zip(ring, ring[1:], strict=False))


def _metres_outside_corridor(line: list[Point], width: float, lat: float, lng: float) -> float:
    """0 inside the corridor. The far end is cut square: everything past a line across the road at
    its last point (Kajjansi) is outside, measured to that square end."""
    kx, ky = _M_PER_DEGREE * math.cos(math.radians(lat)), _M_PER_DEGREE
    end = line[-1]
    # The road's direction at its end, over its last 200 m or so (single segments can be tiny).
    back = next((q for q in reversed(line[:-1])
                 if math.hypot((end[0] - q[0]) * kx, (end[1] - q[1]) * ky) >= 200), line[0])  # fmt: skip
    ux, uy = (end[0] - back[0]) * kx, (end[1] - back[1]) * ky
    norm = math.hypot(ux, uy)
    ux, uy = ux / norm, uy / norm
    px, py = (lng - end[0]) * kx, (lat - end[1]) * ky
    along = px * ux + py * uy
    if along > 0:  # past the end
        across = abs(px * uy - py * ux)
        return math.hypot(along, max(0.0, across - width))
    return max(0.0, min(_segment(a, b, lat, lng)[0] for a, b in zip(line, line[1:], strict=False)) - width)


def check(lat: float, lng: float) -> Check:
    shapes = _shapes()
    for outer, *holes in shapes.polygons:
        if _in_ring(outer, lat, lng) and not any(_in_ring(h, lat, lng) for h in holes):
            return Check(Where.INSIDE, 0)
    distances = [_metres_to_ring(ring, lat, lng) for poly in shapes.polygons for ring in poly]
    distances += [_metres_outside_corridor(line, width, lat, lng) for line, width in shapes.corridors]
    metres = round(min(distances))
    if metres == 0:
        return Check(Where.INSIDE, 0)
    edge = get_settings().service_area_edge_m
    return Check(Where.EDGE if metres <= edge else Where.OUTSIDE, metres)
