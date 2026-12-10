"""Heavy airframes' landings on the paths production actually runs.

A KC-135 stands 3.75 m up on its wheels and a C-130J 4.49 m (Tacview's AGL is
the reference point's height), above the 3 m weight-on-wheels threshold, so
none of their landings was ever recorded. The ingest gate, the detector, the
removal-driven final pass, the rebuild of a stored row and the rescan of a
flight all have to apply the airframe's own ceiling, or one of them drops
the landing the others found. Each test drives ACMI lines through
``TrackIngestor.handle_line`` with the shipped grading configuration.

Runs on SQLite locally and on whatever ``DLT_TEST_ACTIVE_POSTGRES_URL`` names.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.detection.detector import DetectionConfig
from app.grading.config import load_grading_config
from app.ingest import TrackIngestor
from app.models.database import create_engine, create_session_factory
from app.models.entities import Flight, Landing
from app.pipeline import LandingPipeline
from app.rescan import rescan_flight
from app.runways.models import Runway
from app.runways.provider import RunwayProvider
from tests.conftest import GRADING_YAML
from tests.helpers import (
    create_async_test_schema,
    database_url_for_test,
    make_runway_arrival_samples,
)

SEEDS = Path(__file__).resolve().parents[2] / "config" / "runways"


@pytest.fixture
async def session_factory(tmp_path: Path):  # noqa: ANN201
    engine = create_engine(database_url_for_test(tmp_path, "heavy.db"))
    await create_async_test_schema(engine)
    yield create_session_factory(engine)
    await engine.dispose()


def _pipeline(session_factory, tmp_path: Path) -> LandingPipeline:  # noqa: ANN001
    return LandingPipeline(
        session_factory,
        load_grading_config(GRADING_YAML),
        runway_provider=RunwayProvider(None, tmp_path / "cache", seed_dir=SEEDS),
    )


def _lines(name: str, on_ground_height_m: float, *, removed_after_s: float | None = None) -> list[str]:
    """An arrival on Nellis 21L as a DCS2ACMI 1.9.5 recording has it (with AGL)."""
    runways = [
        Runway.from_dict(r)
        for r in json.loads((SEEDS / "runways-Nevada.json").read_text(encoding="utf-8"))["runways"]
    ]
    r21l = next(r for r in runways if r.airbase == "Nellis" and r.name == "21L")
    gpi = r21l.glidepath_intercept_m
    high, low = r21l.tdz_elevation_m, r21l.elevation_m
    assert gpi is not None and high is not None

    def ground(x: float) -> float:
        return high if x <= gpi else high - (high - low) * (x - gpi) / (r21l.length_m - gpi)

    samples = make_runway_arrival_samples(
        r21l.threshold_lat,
        r21l.threshold_lon,
        r21l.heading_deg,
        ground_at=ground,
        on_ground_height_m=on_ground_height_m,
        with_agl=True,
    )
    if removed_after_s is not None:
        samples = [s for s in samples if s.time <= removed_after_s]
    lines = [
        "FileType=text/acmi/tacview",
        "FileVersion=2.2",
        "0,ReferenceTime=2024-01-01T00:00:00Z,RecordingTime=2024-01-01T09:00:00Z,DataSource=Test",
    ]
    for index, sample in enumerate(samples):
        assert sample.agl is not None
        lines.append(f"#{1000.0 + sample.time:.2f}")
        props = [
            f"T={sample.longitude:.7f}|{sample.latitude:.7f}|{sample.altitude:.2f}"
            f"|0|0|{sample.heading:.1f}",
            f"AGL={sample.agl:.2f}",
        ]
        if index == 0:
            props += ["Type=Air+FixedWing", f"Name={name}", "Pilot=Tester"]
        lines.append("A1," + ",".join(props))
    if removed_after_s is not None:
        lines += [f"#{1000.0 + removed_after_s + 0.5:.2f}", "-A1"]
    return lines


async def _ingest(
    session_factory,  # noqa: ANN001
    pipeline: LandingPipeline,
    lines: list[str],
    *,
    detection: DetectionConfig | None = None,
) -> None:
    ingestor = TrackIngestor(
        session_factory,
        landing_listener=pipeline.handle_landing,
        landing_finalize_listener=pipeline.finalize_landing,
        detection_config=detection or pipeline._config.to_detection_config(),  # noqa: SLF001
        deck_altitude_for=pipeline.deck_altitude_for,
        runway_surface_for=pipeline.runway_surface_at,
        keep_all_tracks=True,
    )
    try:
        for line in lines:
            await ingestor.handle_line(line)
    finally:
        await ingestor.close()


async def _rows(session_factory) -> list[Landing]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(select(Landing).order_by(Landing.id))).scalars().all())


async def test_a_kc135_landing_is_recorded_and_rebuilds_to_itself(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    pipeline = _pipeline(session_factory, tmp_path)
    await _ingest(session_factory, pipeline, _lines("KC-135", 3.75))

    (row,) = await _rows(session_factory)
    assert row.airframe == "KC-135"
    assert row.kind == "land"
    assert row.outcome == "full_stop"
    assert row.outcome_status == "final"
    assert row.touchdown_time == pytest.approx(1000.0, abs=0.5)

    # The rebuild re-detects from the raw track with the row's airframe.
    await _pipeline(session_factory, tmp_path).rebuild(row)
    (after,) = await _rows(session_factory)
    assert after.touchdown_time == row.touchdown_time
    assert after.approach_track["samples"] == row.approach_track["samples"]


async def test_a_c130_removed_before_the_dwell_is_still_confirmed(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    """The removal-driven final pass runs after the parser dropped the object.

    It must still judge the aircraft as a C-130J, from the last identity the
    ingestor held; with the default 3 m ceiling it finds nothing and the
    provisional row is never confirmed.
    """
    pipeline = _pipeline(session_factory, tmp_path)
    await _ingest(session_factory, pipeline, _lines("C-130J-30", 4.49, removed_after_s=8.0))

    (row,) = await _rows(session_factory)
    assert row.airframe == "C-130J-30"
    assert row.outcome == "full_stop"
    assert row.outcome_status == "final"
    assert row.touchdown_time == pytest.approx(1000.0, abs=0.5)


async def test_the_rescan_finds_a_heavy_landing_the_import_missed(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    """What an import before this change left behind: the raw track, no row."""
    pipeline = _pipeline(session_factory, tmp_path)
    await _ingest(
        session_factory, pipeline, _lines("KC-135", 3.75), detection=DetectionConfig()
    )
    assert await _rows(session_factory) == []
    async with session_factory() as session:
        flight_id = (await session.execute(select(Flight.id))).scalar_one()

    report = await rescan_flight(session_factory, pipeline, flight_id, apply=True)

    (found,) = report.landings
    assert found.airframe == "KC-135"
    assert found.outcome == "full_stop"
    assert found.touchdown_time == pytest.approx(1000.0, abs=0.5)
    (row,) = await _rows(session_factory)
    assert row.touchdown_time == pytest.approx(found.touchdown_time)


async def test_a_fighter_on_the_same_runway_is_unchanged(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    pipeline = _pipeline(session_factory, tmp_path)
    await _ingest(session_factory, pipeline, _lines("F-16C_50", 1.82))

    (row,) = await _rows(session_factory)
    assert row.airframe == "F-16C_50"
    assert row.outcome == "full_stop"
    # 3 m is 1.2 m above where an F-16 rests: contact registers ~0.3 s early.
    assert row.touchdown_time == pytest.approx(1000.0, abs=0.5)
