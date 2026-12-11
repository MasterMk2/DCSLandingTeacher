"""Weight-on-wheels for airframes whose reference point stands above 3 m.

Tacview's AGL is the height of the aircraft's reference point, not of its
wheels. Measured on eight real DCS2ACMI 1.9.5 recordings (median AGL below
8 m/s): fighters 1.2-2.4 m, B-1B 3.72 m, KC-135 / E-3A 3.75 m, Tu-22M3
3.10 m, C-130J-30 4.49 m. With the single 3 m threshold the heavies never
counted as on the ground: the real arrivals of an E-3A, a KC-135 and a B-1B
in those recordings produced no landing, while a parked Tu-22M3 whose AGL
wobbled from 3.03 to 3.00 m and B-1Bs taxiing at 4-10 m/s did.

The tracks here are synthetic, shaped like those recordings.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.detection.detector import (
    AirframeGroundHeight,
    DetectionConfig,
    TrackSample,
    analyze_track,
    ground_height_for,
    is_on_deck,
    runway_wow,
    RunwaySurface,
)
from app.grading.config import load_grading_config
from app.rescan import find_contacts
from app.runways.models import Runway
from app.runways.surface import RunwaySurfaceIndex
from tests.helpers import make_runway_arrival_samples

GRADING_YAML = Path(__file__).resolve().parents[5] / "config" / "grading.yaml"

LAT, LON, HEADING = 36.2254842, -115.0435592, 41.16
FIELD = 561.31

#: (ACMI Name, resting AGL measured on real recordings, expected ceiling)
HEAVIES = [
    ("C-130J-30", 4.49, 5.49),
    ("KC-135", 3.75, 4.75),
    ("E-3A", 3.75, 4.75),
    ("B-1B", 3.72, 4.72),
    ("Tu-22M3", 3.10, 4.10),
]


@pytest.fixture(scope="module")
def config() -> DetectionConfig:
    """The shipped configuration, the one production runs."""
    return load_grading_config(GRADING_YAML).to_detection_config()


def _flat(_x: float) -> float:
    return FIELD


def _arrival(height: float, **kwargs) -> list[TrackSample]:  # noqa: ANN003
    return make_runway_arrival_samples(
        LAT, LON, HEADING, ground_at=_flat, on_ground_height_m=height, with_agl=True, **kwargs
    )


@pytest.mark.parametrize(("airframe", "rest", "ceiling"), HEAVIES)
def test_listed_airframes_get_their_resting_height_plus_the_margin(
    config: DetectionConfig, airframe: str, rest: float, ceiling: float
) -> None:
    mine = config.for_airframe(airframe)
    assert mine.airframe_on_ground_agl_m == pytest.approx(rest)
    assert mine.wow_ceiling_m == pytest.approx(ceiling)
    # The band's bottom is not the airframe's business.
    assert mine.wow_agl_threshold_m == config.wow_agl_threshold_m


@pytest.mark.parametrize(
    "airframe",
    # Fighters, and the names a careless token would catch: the AI C-130 is
    # another model, KC135MPRS was never measured.
    ["F-16C_50", "FA-18C_hornet", "F-15C", "F-14BU", "A-10C_2", "C-130", "KC135MPRS", "", None],
)
def test_every_other_airframe_is_judged_exactly_as_before(
    config: DetectionConfig, airframe: str | None
) -> None:
    assert config.for_airframe(airframe) is config
    assert config.wow_ceiling_m == config.wow_agl_threshold_m == 3.0


def test_matching_ignores_case_and_takes_the_first_row(config: DetectionConfig) -> None:
    row = ground_height_for("c-130j-30", config.on_ground_agl_by_airframe)
    assert row is not None and row.name == "c130j"
    assert ground_height_for("C-130", config.on_ground_agl_by_airframe) is None


@pytest.mark.parametrize(("airframe", "rest", "ceiling"), HEAVIES)
def test_a_heavy_landing_is_found_where_it_touches_down(
    config: DetectionConfig, airframe: str, rest: float, ceiling: float
) -> None:
    samples = _arrival(rest)

    (event,) = analyze_track(samples, None, config=config.for_airframe(airframe))
    assert event.kind == "land"
    assert event.outcome == "full_stop"
    # Contact registers when the reference point comes down through the
    # ceiling, 1 m above where it rests: on a 3 deg final at 72 m/s that is
    # ~0.26 s before the wheels are down.
    assert event.first_contact_time == pytest.approx(0.0, abs=0.5)
    assert event.touchdown.speed == pytest.approx(72.0)


def test_the_single_threshold_never_saw_them(config: DetectionConfig) -> None:
    """What every listed airframe got before: no landing at all."""
    for _airframe, rest, _ceiling in HEAVIES:
        assert analyze_track(_arrival(rest), None, config=config) == []


def test_a_heavy_touch_and_go_is_a_touch_and_go(config: DetectionConfig) -> None:
    samples = _arrival(3.75, outcome="touch_and_go")
    (event,) = analyze_track(samples, None, config=config.for_airframe("KC-135"))
    assert event.outcome == "touch_and_go"
    assert event.first_contact_time == pytest.approx(0.0, abs=0.5)


def _parked(agl: list[tuple[float, float]], speed: float) -> list[TrackSample]:
    """An aircraft on the ground, moving ``speed`` m/s, with the given AGL."""
    from app.detection.geometry import offset_position

    out = []
    for t, height in agl:
        lat, lon = offset_position(LAT, LON, HEADING, speed * t, 0.0)
        out.append(
            TrackSample(
                time=t,
                latitude=lat,
                longitude=lon,
                altitude=FIELD + height,
                agl=height,
                speed=speed,
                heading=HEADING,
            )
        )
    return out


def test_a_taxiing_b1b_whose_agl_dips_under_3_m_has_not_landed(
    config: DetectionConfig,
) -> None:
    # Measured: B-1Bs taxiing at 4-10 m/s with AGL 3.4-3.6 m dip to 2.6-2.9 m
    # over bumps, and each dip was stored as a landing (31 of the 39 B-1B
    # landings on the production server touched down below 25 m/s).
    heights = [3.45, 3.44, 3.30, 2.95, 2.75, 3.13, 3.45, 3.46, 3.47] * 6
    samples = _parked([(i * 0.25, h) for i, h in enumerate(heights)], speed=8.0)

    assert analyze_track(samples, None, config=config) != []  # what happened
    assert analyze_track(samples, None, config=config.for_airframe("B-1B")) == []


def test_a_b1b_taxiing_off_a_bump_above_its_ceiling_has_not_landed(
    config: DetectionConfig,
) -> None:
    # Measured: a B-1B taxiing at ~10 m/s rose from 3.78 m to 4.95 m AGL
    # over 8 s -- past its 4.72 m ceiling -- and dropped back to 3.84 m.
    # Height alone cannot tell that from a touchdown (taxiing B-1Bs rose up
    # to 4 m above their resting height on a crowded parking spot); that it
    # had not flown for minutes can.
    rise = [3.78 + 1.17 * k / 32 for k in range(33)]
    heights = [3.78] * 20 + rise + [3.84] * 40
    samples = _parked([(i * 0.25, h) for i, h in enumerate(heights)], speed=10.0)

    assert analyze_track(samples, None, config=config.for_airframe("B-1B")) == []


def test_listing_an_airframe_that_rests_low_changes_nothing() -> None:
    """Only a ceiling actually raised above 3 m brings the flight guard.

    An F-16 listed at its measured 1.82 m keeps the 3 m ceiling, so it is
    judged exactly as unlisted -- including a drop under 3 m while taxiing,
    which the guard would otherwise swallow.
    """
    plain = DetectionConfig()
    listed = DetectionConfig(
        on_ground_agl_by_airframe=(AirframeGroundHeight("viper", ("F-16",), 1.82),)
    ).for_airframe("F-16C_50")
    assert listed.airframe_on_ground_agl_m == pytest.approx(1.82)
    assert listed.wow_ceiling_m == plain.wow_ceiling_m == 3.0

    heights = [1.82] * 20 + [2.5, 3.1, 3.3, 3.1, 2.6] + [1.82] * 40
    samples = _parked([(i * 0.25, h) for i, h in enumerate(heights)], speed=10.0)
    before = analyze_track(samples, None, config=plain)
    assert before != []
    assert [e.first_contact_time for e in analyze_track(samples, None, config=listed)] == [
        e.first_contact_time for e in before
    ]


def test_a_parked_tu22m3_wobbling_through_3_m_has_not_landed(config: DetectionConfig) -> None:
    # Measured: a parked Tu-22M3 at 3.03 m that read 3.00 m once was stored
    # as a full-stop landing with no speed at all.
    heights = [3.03] * 20 + [3.00] * 20
    samples = _parked([(i * 2.0, h) for i, h in enumerate(heights)], speed=0.0)

    assert analyze_track(samples, None, config=config) != []  # what happened
    assert analyze_track(samples, None, config=config.for_airframe("Tu-22M3")) == []


def test_the_rescan_gate_uses_the_same_ceiling(config: DetectionConfig) -> None:
    samples = _arrival(4.49)
    assert find_contacts(samples, [], [], config, None) == []
    (contact,) = find_contacts(samples, [], [], config.for_airframe("C-130J-30"), None)
    assert contact == pytest.approx(0.0, abs=0.5)


def test_the_runway_seed_fallback_uses_the_same_ceiling(config: DetectionConfig) -> None:
    """A recording with no AGL at all (PR #83's last resort)."""
    from app.detection.geometry import offset_position

    far = offset_position(LAT, LON, HEADING, 2877.3, 0.0)
    strip = [
        Runway("Field", "03R", LAT, LON, FIELD, HEADING, 2877.3, 60.0),
        Runway("Field", "21L", far[0], far[1], FIELD, (HEADING + 180.0) % 360.0, 2877.3, 60.0),
    ]
    resolver = RunwaySurfaceIndex(strip).surface_at
    samples = make_runway_arrival_samples(LAT, LON, HEADING, ground_at=_flat, on_ground_height_m=4.49)

    assert analyze_track(samples, None, config=config, runway_surface_for=resolver) == []
    (event,) = analyze_track(
        samples, None, config=config.for_airframe("C-130J-30"), runway_surface_for=resolver
    )
    assert event.outcome == "full_stop"
    assert event.first_contact_time == pytest.approx(0.0, abs=0.5)


def test_only_the_top_of_the_band_moves(config: DetectionConfig) -> None:
    """Over a deck and on a seed, the bottom stays at -wow_agl_threshold_m."""
    c130 = config.for_airframe("C-130J-30")
    deck = 20.0

    def at(height: float) -> TrackSample:
        return TrackSample(time=0.0, altitude=deck + height)

    assert is_on_deck(at(4.5), deck, c130, trust_sample_agl=False) is True
    assert is_on_deck(at(4.5), deck, config, trust_sample_agl=False) is False
    assert is_on_deck(at(-3.5), deck, c130, trust_sample_agl=False) is False

    strip = RunwaySurface(elevation_m=deck, on_strip=True)
    assert runway_wow(at(4.5), strip, c130) is True
    assert runway_wow(at(5.6), strip, c130) is False
    assert runway_wow(at(-3.5), strip, c130) is None
