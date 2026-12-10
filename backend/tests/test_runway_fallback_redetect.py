"""The runway-seed ground reference on the paths that re-read raw tracks.

Live ingest, the file import, the rebuild of a stored row and the rescan of a
flight all have to ask the same question the same way, or a landing found on
the way in comes back from a rebuild as "no landing here" -- or the rescan
never finds one the import missed. Each test drives ACMI lines through
``TrackIngestor.handle_line`` against the bundled Nevada seed, so the raw
samples re-read are the ones ingest actually wrote.

Runs on SQLite locally and on whatever ``DLT_TEST_ACTIVE_POSTGRES_URL`` names.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.api.errors import AppError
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
    engine = create_engine(database_url_for_test(tmp_path, "fallback.db"))
    await create_async_test_schema(engine)
    yield create_session_factory(engine)
    await engine.dispose()


def _pipeline(session_factory, tmp_path: Path, *, with_runways: bool = True) -> LandingPipeline:  # noqa: ANN001
    provider = RunwayProvider(None, tmp_path / "cache", seed_dir=SEEDS) if with_runways else None
    return LandingPipeline(
        session_factory, load_grading_config(GRADING_YAML), runway_provider=provider
    )


def _nellis_21l_lines() -> list[str]:
    runways = [
        Runway.from_dict(r)
        for r in json.loads((SEEDS / "runways-Nevada.json").read_text(encoding="utf-8"))["runways"]
    ]
    r21l = next(r for r in runways if r.airbase == "Nellis" and r.name == "21L")
    assert r21l.tdz_elevation_m is not None and r21l.glidepath_intercept_m is not None
    gpi, high, low = r21l.glidepath_intercept_m, r21l.tdz_elevation_m, r21l.elevation_m

    def ground(x: float) -> float:
        return high if x <= gpi else high - (high - low) * (x - gpi) / (r21l.length_m - gpi)

    samples = make_runway_arrival_samples(
        r21l.threshold_lat, r21l.threshold_lon, r21l.heading_deg, ground_at=ground
    )
    lines = [
        "FileType=text/acmi/tacview",
        "FileVersion=2.2",
        "0,ReferenceTime=2024-01-01T00:00:00Z,RecordingTime=2024-01-01T09:00:00Z,DataSource=Test",
    ]
    for index, sample in enumerate(samples):
        lines.append(f"#{1000.0 + sample.time:.2f}")
        props = [
            f"T={sample.longitude:.7f}|{sample.latitude:.7f}|{sample.altitude:.2f}"
            f"|0|0|{sample.heading:.1f}"
        ]
        if index == 0:
            props += ["Type=Air+FixedWing", "Name=F-16C_50", "Pilot=Tester"]
        lines.append("A1," + ",".join(props))
    return lines


async def _ingest(
    session_factory, pipeline: LandingPipeline, *, runway_fallback: bool = True  # noqa: ANN001
) -> None:
    ingestor = TrackIngestor(
        session_factory,
        landing_listener=pipeline.handle_landing,
        landing_finalize_listener=pipeline.finalize_landing,
        detection_config=pipeline._config.to_detection_config(),  # noqa: SLF001
        deck_altitude_for=pipeline.deck_altitude_for,
        runway_surface_for=pipeline.runway_surface_at if runway_fallback else None,
        keep_all_tracks=True,
    )
    try:
        for line in _nellis_21l_lines():
            await ingestor.handle_line(line)
    finally:
        await ingestor.close()


async def _rows(session_factory) -> list[Landing]:  # noqa: ANN001
    async with session_factory() as session:
        return list((await session.execute(select(Landing).order_by(Landing.id))).scalars().all())


async def test_a_landing_found_on_the_runway_seed_rebuilds_to_itself(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    await _ingest(session_factory, _pipeline(session_factory, tmp_path))
    (before,) = await _rows(session_factory)
    assert before.kind == "land"
    assert before.touchdown_time == pytest.approx(1000.0, abs=0.5)

    await _pipeline(session_factory, tmp_path).rebuild(before)

    (after,) = await _rows(session_factory)
    assert after.touchdown_time == before.touchdown_time
    assert after.grade == before.grade
    assert after.approach_track["samples"] == before.approach_track["samples"]

    # Without the seeds the rebuild has nothing to stand the jet on.
    with pytest.raises(AppError) as raised:
        await _pipeline(session_factory, tmp_path, with_runways=False).rebuild(after)
    assert raised.value.error_code == "REBUILD_NO_MATCH"


async def test_the_rescan_finds_a_landing_the_import_missed(
    session_factory, tmp_path: Path  # noqa: ANN001
) -> None:
    """What an import before this change left behind: the raw track, no row."""
    pipeline = _pipeline(session_factory, tmp_path)
    await _ingest(session_factory, pipeline, runway_fallback=False)
    assert await _rows(session_factory) == []
    async with session_factory() as session:
        flight_id = (await session.execute(select(Flight.id))).scalar_one()

    report = await rescan_flight(session_factory, pipeline, flight_id, apply=True)

    (found,) = report.landings
    assert found.kind == "land"
    assert found.outcome == "full_stop"
    assert found.touchdown_time == pytest.approx(1000.0, abs=0.5)
    (row,) = await _rows(session_factory)
    assert row.touchdown_time == pytest.approx(found.touchdown_time)
