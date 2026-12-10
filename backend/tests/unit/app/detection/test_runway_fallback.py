"""Landing detection on a recording that carries neither AGL nor OnGround.

DCS2ACMI 1.9.1 (DCS 2.8, 2023) wrote no AGL at all. With no ship and no static
object near the field -- the common case -- nothing told an aircraft rolling
down a runway from one flying over it, so such a recording imported "complete"
with zero landings. The runway seeds are the last resort
(:class:`app.detection.detector.RunwaySurface`).

The strip below is shaped like Nellis 03R/21L, whose 21 end stands 2.29 m above
the field elevation the seed holds (measured on a real recording, and what the
seed's ``tdz_elevation_m`` carries). The tracks are synthetic: position and
altitude only, like the recordings this is for.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.detection.detector import TrackSample, analyze_track
from app.detection.geometry import offset_position
from app.rescan import find_contacts
from app.detection.detector import DetectionConfig
from app.runways.models import Runway
from app.runways.surface import RunwaySurfaceIndex
from tests.helpers import (
    DECK_ALTITUDE_M,
    F16_ON_GROUND_HEIGHT_M,
    make_approach_samples,
    make_runway_arrival_samples,
)

LAT, LON, HEADING = 36.2254842, -115.0435592, 41.16
LENGTH, WIDTH, FIELD = 2877.3, 60.0, 561.31
HIGH_END_GPI_M, HIGH_END_M = 254.6, 563.60


def _strip(*, high_end_ils: bool = False) -> list[Runway]:
    far = offset_position(LAT, LON, HEADING, LENGTH, 0.0)
    low = Runway("Field", "03R", LAT, LON, FIELD, HEADING, LENGTH, WIDTH)
    high = Runway(
        "Field",
        "21L",
        far[0],
        far[1],
        FIELD,
        (HEADING + 180.0) % 360.0,
        LENGTH,
        WIDTH,
        glidepath_intercept_m=HIGH_END_GPI_M if high_end_ils else None,
        tdz_elevation_m=HIGH_END_M if high_end_ils else None,
    )
    return [low, high]


def _resolver(**kwargs: bool):
    return RunwaySurfaceIndex(_strip(**kwargs)).surface_at


def _21l_threshold() -> tuple[float, float, float]:
    far = offset_position(LAT, LON, HEADING, LENGTH, 0.0)
    return far[0], far[1], (HEADING + 180.0) % 360.0


def _nellis_ground_21l(x: float) -> float:
    """The strip as measured, metres past the 21L threshold."""
    if x <= HIGH_END_GPI_M:
        return HIGH_END_M
    return HIGH_END_M - (HIGH_END_M - FIELD) * (x - HIGH_END_GPI_M) / (LENGTH - HIGH_END_GPI_M)


def _flat(_x: float) -> float:
    return FIELD


def test_a_full_stop_without_agl_is_found_on_the_runway() -> None:
    samples = make_runway_arrival_samples(LAT, LON, HEADING, ground_at=_flat)

    # What the import did before: no reference, no landing.
    assert analyze_track(samples, None) == []

    (event,) = analyze_track(samples, None, runway_surface_for=_resolver())
    assert event.kind == "land"
    assert event.outcome == "full_stop"
    assert event.touchdown.time == pytest.approx(0.0, abs=0.5)
    assert event.touchdown.ground_altitude_m == pytest.approx(FIELD)


def test_a_touch_and_go_without_agl_is_found_on_the_runway() -> None:
    samples = make_runway_arrival_samples(
        LAT, LON, HEADING, ground_at=_flat, outcome="touch_and_go"
    )
    (event,) = analyze_track(samples, None, runway_surface_for=_resolver())
    assert event.outcome == "touch_and_go"
    assert event.touchdown.time == pytest.approx(0.0, abs=0.5)


@pytest.mark.parametrize("outcome", ["full_stop", "touch_and_go"])
def test_the_ils_height_puts_the_high_end_on_the_ground(outcome: str) -> None:
    """Landing 21L, at the end 2.29 m above the field elevation. Against the
    level seed the jet stands 4.1 m "up" there: the touch-and-go is never on
    the ground at all, and the full stop is found 20 s down the runway. That
    is what the real recording did before the seed carried the ILS height."""
    lat, lon, heading = _21l_threshold()
    samples = make_runway_arrival_samples(
        lat, lon, heading, ground_at=_nellis_ground_21l, outcome=outcome
    )

    (event,) = analyze_track(samples, None, runway_surface_for=_resolver(high_end_ils=True))
    assert event.outcome == outcome
    assert event.touchdown.time == pytest.approx(0.0, abs=0.5)

    level = analyze_track(samples, None, runway_surface_for=_resolver())
    assert not any(abs(e.touchdown.time) < 3.0 for e in level)


def _rolling(ground_at, *, start_along: float, speed: float, seconds: float) -> list[TrackSample]:
    samples = []
    for i in range(int(seconds * 5)):
        t = i / 5.0
        along = start_along + speed * t
        lat, lon = offset_position(LAT, LON, HEADING, along, 0.0)
        samples.append(
            TrackSample(
                time=t,
                latitude=lat,
                longitude=lon,
                altitude=ground_at(along) + F16_ON_GROUND_HEIGHT_M,
                speed=speed,
                heading=HEADING,
            )
        )
    return samples


def test_rolling_down_a_slope_the_seed_misses_is_not_a_landing() -> None:
    """A strip 5 m higher at one end than its seed knows, and no ILS there.
    Taxiing from the high end the jet reads 6.8 m "up", then on the ground
    once it reaches the part the seed has right: airborne, then down. It
    never left the ground, so that is not a landing."""

    def sloped(x: float) -> float:
        return FIELD + 5.0 * max(0.0, 1.0 - x / 2000.0)

    samples = _rolling(sloped, start_along=0.0, speed=10.0, seconds=200.0)
    resolver = _resolver(high_end_ils=False)
    heights = [s.altitude - FIELD for s in samples if s.altitude is not None]
    assert heights[0] > 3.0 > heights[-1]  # the trap is really there
    assert analyze_track(samples, None, runway_surface_for=resolver) == []


def test_a_seed_above_the_strip_misses_the_landing_rather_than_inventing_one() -> None:
    """The opposite error: the strip 10 m BELOW what the seed says (bundled
    ILS heights put some ends 4-30 m under the field elevation). On the way
    down the jet crosses the seed's +-3 m band in the air, ~10 m up. That
    crossing must not become a touchdown: the jet then sinks below the band,
    which is the same "went through the surface" a deck contact is dropped
    for. A landing nobody can place is not recorded."""
    samples = make_runway_arrival_samples(
        LAT, LON, HEADING, ground_at=lambda _x: FIELD - 10.0, outcome="full_stop"
    )
    assert analyze_track(samples, None, runway_surface_for=_resolver()) == []


def test_taxiing_from_the_apron_onto_the_strip_is_not_a_landing() -> None:
    """Aprons are not levelled to the strip's height: off the strip a low
    sample is "unknown", never "airborne", so lining up is no touchdown."""
    samples = []
    for i in range(300):
        t = i / 5.0
        # 30 s on an apron 150 m beside the strip and 1.7 m above it, then
        # straight onto the centreline.
        lateral, ground = (150.0, FIELD + 1.7) if t < 30.0 else (0.0, FIELD)
        lat, lon = offset_position(LAT, LON, HEADING, 600.0 + t, lateral)
        samples.append(
            TrackSample(
                time=t,
                latitude=lat,
                longitude=lon,
                altitude=ground + F16_ON_GROUND_HEIGHT_M,
                speed=5.0,
                heading=HEADING,
            )
        )
    assert analyze_track(samples, None, runway_surface_for=_resolver()) == []


def test_crossing_a_higher_taxiway_after_landing_is_not_a_second_landing() -> None:
    """Within a minute of touching down -- inside the window in which the jet
    still counts as "just flew" -- it turns off onto a taxiway 1.7 m above
    the strip and crosses back over it. Off the strip that reads 3.5 m "up";
    only treating it as unknown rather than airborne keeps the crossing from
    being a second touchdown."""
    arrival = make_runway_arrival_samples(LAT, LON, HEADING, ground_at=_flat)
    stopped = [s for s in arrival if s.time <= 30.0]
    stop_lat, stop_lon = stopped[-1].latitude, stopped[-1].longitude
    assert stop_lat is not None and stop_lon is not None
    taxi = []
    for i in range(1, 101):
        t = 30.0 + i / 5.0
        # Out to 150 m beside the centreline and back, over 20 s.
        lateral = 150.0 * (1.0 - abs(t - 40.0) / 10.0)
        lat, lon = offset_position(stop_lat, stop_lon, HEADING, 0.0, lateral)
        ground = FIELD + 1.7 if lateral > WIDTH / 2 + 15.0 else FIELD
        taxi.append(
            TrackSample(
                time=t,
                latitude=lat,
                longitude=lon,
                altitude=ground + F16_ON_GROUND_HEIGHT_M,
                speed=8.0,
                heading=HEADING,
            )
        )
    events = analyze_track(stopped + taxi, None, runway_surface_for=_resolver())
    assert len(events) == 1
    assert events[0].touchdown.time == pytest.approx(0.0, abs=0.5)


def test_a_low_pass_is_not_a_landing() -> None:
    samples = make_runway_arrival_samples(LAT, LON, HEADING, ground_at=_flat, outcome="touch_and_go")
    # Hold 8 m above the strip wherever the arrival touched it.
    low = [
        replace(s, altitude=max(s.altitude or 0.0, FIELD + F16_ON_GROUND_HEIGHT_M + 8.0))
        for s in samples
    ]
    assert analyze_track(low, None, runway_surface_for=_resolver()) == []


def _never_called(_lat: float, _lon: float):
    raise AssertionError("the runway seeds must not be consulted")


def test_recordings_that_worked_before_never_consult_the_seeds() -> None:
    """OnGround, AGL and a static object's height all come first, exactly as
    before; the seeds are only for samples none of them covers."""
    with_flag = make_approach_samples(outcome="full_stop")
    assert analyze_track(with_flag, None, runway_surface_for=_never_called) == analyze_track(
        with_flag, None
    )

    with_agl = [
        replace(s, on_ground=None, agl=(s.altitude or 0.0) - DECK_ALTITUDE_M) for s in with_flag
    ]
    assert analyze_track(with_agl, None, runway_surface_for=_never_called) == analyze_track(
        with_agl, None
    )

    bare = [replace(s, on_ground=None) for s in with_flag]
    assert analyze_track(
        bare, DECK_ALTITUDE_M, runway_surface_for=_never_called
    ) == analyze_track(bare, DECK_ALTITUDE_M)


def test_the_rescan_gate_finds_the_contact_the_same_way() -> None:
    samples = make_runway_arrival_samples(LAT, LON, HEADING, ground_at=_flat)
    config = DetectionConfig()
    assert find_contacts(samples, [], [], config, None) == []
    contacts = find_contacts(samples, [], [], config, None, _resolver())
    assert contacts
    assert contacts[0] == pytest.approx(0.0, abs=0.5)
