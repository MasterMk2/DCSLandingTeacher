"""The height of the runway under (or near) a position, from the runway seeds.

Landing detection's last-resort ground reference
(:class:`app.detection.detector.RunwaySurface`): a recording that carries
neither ``AGL`` nor ``OnGround`` -- DCS2ACMI 1.9.1 wrote no AGL at all -- and
has no ship or static object near the field has nothing else to tell an
aircraft rolling down a runway from one flying over it.

A seed holds one ``elevation_m`` per airfield. Measured against Tacview's AGL
on real recordings, DCS levels the paved strip to that height at most fields
(median within 0.3 m at nine of ten, single samples up to 1.3 m; the same 15 m
past the edges and 60 m past the ends). The tenth, Incirlik, rises 21 m from
end to end, and Nellis 2.5 m;
those come out right only through ``tdz_elevation_m``, the height of an end
with an ILS (``scripts/dlt_ils_from_beacons.py``). The strip is modelled as a
straight line between its two ends: each end's ILS height at the glidepath
intercept where there is one, the field's elevation at the threshold where
there is not. At Nellis that line stays within 0.8 m of the strip.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from app.detection.detector import RunwaySurface
from app.detection.geometry import (
    haversine_m,
    meters_per_degree_latitude,
    meters_per_degree_longitude,
    offset_position,
    transform_to_frame,
)
from app.runways.models import Runway, heading_difference_deg

#: How far beyond a strip's sides and ends its height still holds -- the
#: widest bands measured level with the strip (see the module docstring).
STRIP_SIDE_TOLERANCE_M = 15.0
STRIP_END_TOLERANCE_M = 60.0
#: How far from a strip its height is still offered, as the reference for
#: "clearly airborne": the land approach capture (8 nm) plus a margin, so
#: every sample an approach can be cut from has a height.
SURFACE_RADIUS_M = 16_000.0
#: Side of one index cell, degrees. Small enough that a cell holds a handful
#: of strips, large enough that one strip spans only a few cells.
CELL_DEG = 0.1
#: How close a reciprocal's threshold must be to a direction's far end for
#: the two to be the same strip.
_PAIR_DISTANCE_M = 150.0
_PAIR_HEADING_DEG = 10.0


@dataclass(frozen=True)
class _Strip:
    """One paved strip, in the frame of one of its landing directions."""

    runway: Runway
    #: ``(metres past runway's threshold, height)`` points, ascending.
    profile: tuple[tuple[float, float], ...]

    def elevation_at(self, along: float) -> float:
        points = self.profile
        if along <= points[0][0]:
            return points[0][1]
        for (a0, e0), (a1, e1) in zip(points, points[1:]):
            if along <= a1:
                return e0 if a1 <= a0 else e0 + (e1 - e0) * (along - a0) / (a1 - a0)
        return points[-1][1]


def _end_point(runway: Runway, *, from_far_end_of: Runway | None = None) -> tuple[float, float]:
    """Where along ``from_far_end_of`` (or ``runway`` itself) this end's height applies."""
    if runway.tdz_elevation_m is not None and runway.glidepath_intercept_m is not None:
        along, height = runway.glidepath_intercept_m, runway.tdz_elevation_m
    else:
        along, height = 0.0, runway.elevation_m
    if from_far_end_of is not None:
        along = from_far_end_of.length_m - along
    return along, height


def _reciprocal(runway: Runway, runways: list[Runway]) -> Runway | None:
    far_lat, far_lon = offset_position(
        runway.threshold_lat, runway.threshold_lon, runway.heading_deg, runway.length_m, 0.0
    )
    best: Runway | None = None
    best_distance = _PAIR_DISTANCE_M
    for other in runways:
        if other is runway or other.airbase != runway.airbase:
            continue
        if heading_difference_deg(other.heading_deg, runway.heading_deg + 180.0) > _PAIR_HEADING_DEG:
            continue
        distance = haversine_m(far_lat, far_lon, other.threshold_lat, other.threshold_lon)
        if distance <= best_distance:
            best, best_distance = other, distance
    return best


def _strips(runways: list[Runway]) -> list[_Strip]:
    strips: list[_Strip] = []
    paired: set[int] = set()
    for runway in runways:
        if id(runway) in paired:
            continue
        reciprocal = _reciprocal(runway, runways)
        points = [_end_point(runway)]
        if reciprocal is not None:
            paired.add(id(reciprocal))
            points.append(_end_point(reciprocal, from_far_end_of=runway))
        else:
            points.append((runway.length_m, points[0][1]))
        strips.append(_Strip(runway, tuple(sorted(points))))
    return strips


def _cell(latitude: float, longitude: float) -> tuple[int, int]:
    # floor, not int(): int() truncates toward zero, so the cells either side
    # of the equator and of 0 deg longitude would share index 0 and that one
    # cell would be twice as wide as the rest.
    return math.floor(latitude / CELL_DEG), math.floor(longitude / CELL_DEG)


class RunwaySurfaceIndex:
    """Answers :meth:`surface_at` for every runway it was built from."""

    def __init__(self, runways: Iterable[Runway]) -> None:
        self._cells: dict[tuple[int, int], list[_Strip]] = {}
        for strip in _strips(list(runways)):
            for cell in self._cells_of(strip):
                self._cells.setdefault(cell, []).append(strip)

    @staticmethod
    def _cells_of(strip: _Strip) -> list[tuple[int, int]]:
        runway = strip.runway
        far = offset_position(
            runway.threshold_lat, runway.threshold_lon, runway.heading_deg, runway.length_m, 0.0
        )
        lats = (runway.threshold_lat, far[0])
        lons = (runway.threshold_lon, far[1])
        # 1% slack over the radius: the box only has to contain everything
        # within reach, and the exact test runs on what it contains.
        reach = (SURFACE_RADIUS_M + runway.width_m + STRIP_END_TOLERANCE_M) * 1.01
        d_lat = reach / meters_per_degree_latitude(0.0)
        widest = max(abs(min(lats) - d_lat), abs(max(lats) + d_lat))
        d_lon = reach / max(meters_per_degree_longitude(widest), 1.0)
        low = _cell(min(lats) - d_lat, min(lons) - d_lon)
        high = _cell(max(lats) + d_lat, max(lons) + d_lon)
        return [
            (i, j) for i in range(low[0], high[0] + 1) for j in range(low[1], high[1] + 1)
        ]

    def surface_at(self, latitude: float, longitude: float) -> RunwaySurface | None:
        """The strip under the position, else the nearest within reach, else ``None``."""
        best: tuple[tuple[int, float], _Strip, float] | None = None
        for strip in self._cells.get(_cell(latitude, longitude), ()):
            runway = strip.runway
            along, lateral = transform_to_frame(
                latitude, longitude, runway.threshold_lat, runway.threshold_lon, runway.heading_deg
            )
            over_end = max(0.0, -along, along - runway.length_m)
            over_side = max(0.0, abs(lateral) - runway.width_m / 2.0)
            on_strip = over_end <= STRIP_END_TOLERANCE_M and over_side <= STRIP_SIDE_TOLERANCE_M
            distance = math.hypot(over_end, over_side)
            if not on_strip and distance > SURFACE_RADIUS_M:
                continue
            # On a strip beats near one; between parallel strips the
            # centreline the position is nearest to wins.
            key = (0, abs(lateral)) if on_strip else (1, distance)
            if best is None or key < best[0]:
                best = (key, strip, along)
        if best is None:
            return None
        key, strip, along = best
        clamped = min(max(along, 0.0), strip.runway.length_m)
        return RunwaySurface(elevation_m=strip.elevation_at(clamped), on_strip=key[0] == 0)
