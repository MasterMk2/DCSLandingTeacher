"""The runway surface the detector falls back to when a recording has no AGL.

The geometry under test is constructed, except where a test says it reads the
bundled seeds: those check that the seeds carry the slope measured on real
recordings, which is the whole point of ``tdz_elevation_m``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.detection.geometry import haversine_m, offset_position
from app.runways.models import Runway
from app.runways.provider import CACHE_VERSION, RunwayProvider
from app.runways.surface import (
    CELL_DEG,
    STRIP_END_TOLERANCE_M,
    STRIP_SIDE_TOLERANCE_M,
    SURFACE_RADIUS_M,
    RunwaySurfaceIndex,
)

SEEDS = Path(__file__).resolve().parents[2] / "config" / "runways"

LENGTH_M = 2500.0
WIDTH_M = 45.0
FIELD_M = 100.0


def _pair(
    lat: float,
    lon: float,
    heading: float,
    *,
    elevation: float = FIELD_M,
    tdz: tuple[float, float] | None = None,
    reciprocal_tdz: tuple[float, float] | None = None,
) -> list[Runway]:
    """Both directions of one strip; ``tdz`` is ``(intercept_m, height)``."""
    far = offset_position(lat, lon, heading, LENGTH_M, 0.0)
    first = Runway(
        airbase="Field",
        name="A",
        threshold_lat=lat,
        threshold_lon=lon,
        elevation_m=elevation,
        heading_deg=heading,
        length_m=LENGTH_M,
        width_m=WIDTH_M,
        glidepath_intercept_m=tdz[0] if tdz else None,
        tdz_elevation_m=tdz[1] if tdz else None,
    )
    second = Runway(
        airbase="Field",
        name="B",
        threshold_lat=far[0],
        threshold_lon=far[1],
        elevation_m=elevation,
        heading_deg=(heading + 180.0) % 360.0,
        length_m=LENGTH_M,
        width_m=WIDTH_M,
        glidepath_intercept_m=reciprocal_tdz[0] if reciprocal_tdz else None,
        tdz_elevation_m=reciprocal_tdz[1] if reciprocal_tdz else None,
    )
    return [first, second]


# Western and eastern longitudes, both hemispheres' worth of headings: the
# cell index floors coordinates, and a truncating version would misfile every
# negative longitude (Nevada is -115).
PLACES = [(36.2255, -115.0436), (41.6, 41.6), (-13.5, 144.9), (36.25, 0.03)]
HEADINGS = [0.0, 41.16, 90.0, 135.0, 221.16, 315.0]


@pytest.mark.parametrize(("lat", "lon"), PLACES)
@pytest.mark.parametrize("heading", HEADINGS)
def test_the_strip_and_its_measured_margins_are_on_it(
    lat: float, lon: float, heading: float
) -> None:
    index = RunwaySurfaceIndex(_pair(lat, lon, heading))

    def at(along: float, lateral: float):
        point = offset_position(lat, lon, heading, along, lateral)
        return index.surface_at(*point)

    for along, lateral in [
        (LENGTH_M / 2, 0.0),
        (10.0, 0.0),
        (LENGTH_M - 10.0, 0.0),
        (LENGTH_M / 2, WIDTH_M / 2 + STRIP_SIDE_TOLERANCE_M - 1.0),
        (LENGTH_M / 2, -(WIDTH_M / 2 + STRIP_SIDE_TOLERANCE_M - 1.0)),
        (-(STRIP_END_TOLERANCE_M - 1.0), 0.0),
        (LENGTH_M + STRIP_END_TOLERANCE_M - 1.0, 0.0),
    ]:
        surface = at(along, lateral)
        assert surface is not None, (along, lateral)
        assert surface.on_strip, (along, lateral)
        assert surface.elevation_m == pytest.approx(FIELD_M)

    for along, lateral in [
        (LENGTH_M / 2, WIDTH_M / 2 + STRIP_SIDE_TOLERANCE_M + 5.0),
        (LENGTH_M / 2, -(WIDTH_M / 2 + STRIP_SIDE_TOLERANCE_M + 5.0)),
        (-(STRIP_END_TOLERANCE_M + 5.0), 0.0),
        (LENGTH_M + STRIP_END_TOLERANCE_M + 5.0, 0.0),
        (-5000.0, 0.0),
        (LENGTH_M / 2, 8000.0),
    ]:
        surface = at(along, lateral)
        assert surface is not None, (along, lateral)
        assert not surface.on_strip, (along, lateral)


@pytest.mark.parametrize(("lat", "lon"), PLACES)
@pytest.mark.parametrize("bearing", [0.0, 60.0, 135.0, 200.0, 270.0, 330.0])
def test_reach_ends_at_the_radius_in_every_direction(
    lat: float, lon: float, bearing: float
) -> None:
    """Asserted against haversine, not a sample point inside the bound: the
    cell box only has to contain the radius, and a box one notch too small in
    any direction would drop positions that are genuinely in reach."""
    index = RunwaySurfaceIndex(_pair(lat, lon, 41.16))
    centre = offset_position(lat, lon, 41.16, LENGTH_M / 2, 0.0)
    # Measured from the strip's middle, so the nearest point of the strip is
    # never further than half its length plus its half width away.
    inside = SURFACE_RADIUS_M - 50.0
    outside = SURFACE_RADIUS_M + LENGTH_M / 2 + WIDTH_M + STRIP_END_TOLERANCE_M + 50.0
    near = offset_position(*centre, bearing, inside, 0.0)
    far = offset_position(*centre, bearing, outside, 0.0)
    assert haversine_m(*centre, *near) == pytest.approx(inside, rel=1e-3)
    assert index.surface_at(*near) is not None
    assert index.surface_at(*far) is None


def test_a_strip_straddling_index_cells_is_found_from_both_sides() -> None:
    # Threshold a few metres either side of a cell corner, west and south.
    lat = 36.2 - 0.00002
    lon = -115.0 - 0.00002
    index = RunwaySurfaceIndex(_pair(lat, lon, 45.0))
    for d_lat in (-CELL_DEG / 1000, CELL_DEG / 1000):
        for d_lon in (-CELL_DEG / 1000, CELL_DEG / 1000):
            surface = index.surface_at(lat + d_lat, lon + d_lon)
            assert surface is not None
            assert surface.on_strip


def test_an_ils_height_slopes_the_strip_between_its_ends() -> None:
    """Nellis-shaped: the 21 end (with an ILS) 2.29 m above the field
    elevation the 03 end keeps. The surface is a straight line from the 03
    threshold to the 21 glidepath intercept, and level beyond it."""
    lat, lon, heading = 36.2255, -115.0436, 41.16
    intercept, high = 254.6, FIELD_M + 2.29
    index = RunwaySurfaceIndex(_pair(lat, lon, heading, reciprocal_tdz=(intercept, high)))

    def height(along: float) -> float:
        surface = index.surface_at(*offset_position(lat, lon, heading, along, 0.0))
        assert surface is not None
        assert surface.on_strip
        return surface.elevation_m

    gpi = LENGTH_M - intercept
    assert height(0.0) == pytest.approx(FIELD_M)
    assert height(gpi / 2) == pytest.approx(FIELD_M + 2.29 / 2, abs=0.01)
    assert height(gpi) == pytest.approx(high, abs=0.01)
    assert height(LENGTH_M - 20.0) == pytest.approx(high, abs=0.01)


def test_ils_heights_at_both_ends() -> None:
    lat, lon, heading = 37.0, 35.4, 52.72
    index = RunwaySurfaceIndex(
        _pair(lat, lon, heading, tdz=(200.0, FIELD_M + 1.0), reciprocal_tdz=(300.0, FIELD_M + 16.0))
    )
    surface = index.surface_at(*offset_position(lat, lon, heading, 1250.0, 0.0))
    assert surface is not None
    expected = FIELD_M + 1.0 + 15.0 * (1250.0 - 200.0) / (LENGTH_M - 300.0 - 200.0)
    assert surface.elevation_m == pytest.approx(expected, abs=0.01)


def _bundled(theatre: str) -> list[Runway]:
    data = json.loads((SEEDS / f"runways-{theatre}.json").read_text(encoding="utf-8"))
    return [Runway.from_dict(r) for r in data["runways"]]


def _named(runways: list[Runway], airbase: str, name: str) -> Runway:
    return next(r for r in runways if r.airbase == airbase and r.name == name)


def test_the_bundled_nellis_seed_slopes_21l_as_measured() -> None:
    """Measured on a recording without AGL (an F-16 rolling out on 21L, its
    on-ground AGL 1.82 m taken from AGL recordings): the strip stands
    ~563.6 m at the 21 end and ~561.3 m at the 03 end. A level 561.31 m
    put a jet on the ground at the 21 end 4.6 m "up", which is why the
    seed carries the ILS height."""
    runways = _bundled("Nevada")
    index = RunwaySurfaceIndex(runways)
    r21l = _named(runways, "Nellis", "21L")
    r03r = _named(runways, "Nellis", "03R")

    touchdown_zone = index.surface_at(
        *offset_position(r21l.threshold_lat, r21l.threshold_lon, r21l.heading_deg, 300.0, 0.0)
    )
    assert touchdown_zone is not None
    assert touchdown_zone.on_strip
    assert touchdown_zone.elevation_m == pytest.approx(563.6, abs=0.3)

    low_end = index.surface_at(
        *offset_position(r03r.threshold_lat, r03r.threshold_lon, r03r.heading_deg, 100.0, 0.0)
    )
    assert low_end is not None
    assert low_end.elevation_m == pytest.approx(561.31, abs=0.3)


def test_the_bundled_incirlik_seed_rises_as_measured() -> None:
    """Measured against Tacview's AGL: 0.6 m above the field elevation near
    the 05 threshold, 15.9 m at the 23 touchdown zone."""
    runways = _bundled("Syria")
    index = RunwaySurfaceIndex(runways)
    r05 = _named(runways, "Incirlik", "05")
    r23 = _named(runways, "Incirlik", "23")
    for runway, measured in ((r05, 0.6), (r23, 15.9)):
        surface = index.surface_at(
            *offset_position(
                runway.threshold_lat, runway.threshold_lon, runway.heading_deg, 250.0, 0.0
            )
        )
        assert surface is not None
        assert surface.elevation_m - r05.elevation_m == pytest.approx(measured, abs=1.0)


def _seed_dir(tmp_path: Path, theatre: str, runways: list[Runway]) -> Path:
    seeds = tmp_path / "seeds"
    seeds.mkdir(exist_ok=True)
    (seeds / f"runways-{theatre}.json").write_text(
        json.dumps(
            {
                "version": CACHE_VERSION,
                "theatre": theatre,
                "exact": True,
                "runways": [r.as_dict() for r in runways],
            }
        ),
        encoding="utf-8",
    )
    return seeds


def test_the_provider_reads_the_seeds_once_and_follows_new_theatres(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lat, lon = 36.2255, -115.0436
    provider = RunwayProvider(
        None, tmp_path / "cache", seed_dir=_seed_dir(tmp_path, "Here", _pair(lat, lon, 41.16))
    )
    reads = 0
    original = provider._cached_theatres  # noqa: SLF001

    def counting():
        nonlocal reads
        reads += 1
        return original()

    monkeypatch.setattr(provider, "_cached_theatres", counting)
    on = offset_position(lat, lon, 41.16, 500.0, 0.0)
    for _ in range(50):
        surface = provider.surface_at(*on)
        assert surface is not None
        assert surface.on_strip
    assert reads == 1  # per sample would re-read every seed file every time

    elsewhere = (41.6, 41.6)
    assert provider.surface_at(*elsewhere) is None
    provider._remember("There", _pair(*elsewhere, 90.0))  # noqa: SLF001  # a sweep
    surface = provider.surface_at(*offset_position(*elsewhere, 90.0, 500.0, 0.0))
    assert surface is not None
    assert surface.on_strip
    assert reads == 2
