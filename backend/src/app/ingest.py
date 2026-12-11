"""Ingest pipeline: ACMI parser events -> ORM entities -> SQLite.

Raw track samples are NOT all persisted (see :mod:`app.retention`): an
aircraft's samples are held in memory and written only around its landings,
together with the samples of the ship it landed on over the same span; statics are
written as they come; weapons, shells, chaff and ground units not at all.
``keep_all_tracks`` restores the old write-everything behaviour for a
session recorded on purpose as validation data.

Lines are parsed incrementally and persisted in batches: a single session is
reused across events and committed once ``max_batch_size`` pending writes
have accumulated, ``max_batch_age_s`` seconds have passed since the batch's
first write, or on :meth:`close`. This avoids one transaction per telemetry
line while keeping memory bounded *and* bounding how long the write lock is
held: SQLite only allows one writer at a time, so a batch left open for
longer than another writer's ``busy_timeout`` (e.g. the ACMI file import,
Issue #18) makes that writer fail with "database is locked" even though it
never touches more than ``max_batch_size`` rows itself. The count-only
version of this trigger held the lock long enough to reproduce that under
light traffic (a handful of objects updating a few times a second easily
takes several seconds to reach 200 pending writes).

Landing detection (FR-2) hooks in here: aircraft samples are mirrored into
rolling buffers, carrier/static objects into lightweight state holders, and
:class:`app.detection.detector.analyze_track` runs when the detection state
can actually have changed (Issue #47): a fresh airborne -> on-deck contact,
a still-unfinalized landing, or a forced final pass. Running the full
buffer scan on *every* update line made long recordings quadratic -- a
cruising aircraft contributed a full O(n log n) re-analysis per update for
nothing, since no new touchdown is possible while the newest sample is
airborne. New landing events are forwarded to the optional
``landing_listener`` callback (the grading pipeline).
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from itertools import chain
from logging import getLogger
from typing import Any

from sqlalchemy import bindparam, insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.acmi.models import (
    AcmiObject,
    MissionEvent,
    ObjectRemoveEvent,
    ObjectUpdateEvent,
)
from app.acmi.parser import AcmiParseError, AcmiParser
from app.detection.classify import ObjectClass, classify_object_type
from app.detection.detector import (
    CarrierState,
    DeckAltitudeResolver,
    DetectionConfig,
    LandingEvent,
    RollingTrackBuffer,
    RunwaySurface,
    RunwaySurfaceResolver,
    TrackSample,
    analyze_track,
    is_on_deck,
    runway_wow,
)
from app.detection.geometry import haversine_m
from app.models.entities import DcsObject, Flight, Track
from app.retention import retention_history_s, retention_window

logger = getLogger(__name__)

#: Column order of a raw track row as the ingestor holds it in memory. A
#: tuple rather than the column dict: an aircraft's history is ~3,000 rows,
#: and a dict per row costs about twice the memory.
TRACK_COLUMNS: tuple[str, ...] = (
    "flight_id",
    "object_id",
    "mission_time",
    "latitude",
    "longitude",
    "altitude",
    "u",
    "v",
    "roll",
    "pitch",
    "yaw",
    "heading",
    "speed",
    "on_ground",
    "agl",
    "aoa",
)
_ROW_TIME = TRACK_COLUMNS.index("mission_time")

#: Retained rows kept queued while commits keep failing, at most (roughly 100
#: landings' worth). A failed batch no longer drops them; this bounds how
#: much memory an unwritable database can make the ingestor hold.
MAX_PENDING_RETAINED_ROWS = 200_000

#: Radius (m) within which a static object / carrier is used as the ground
#: elevation reference for WOW estimation.
GROUND_REFERENCE_RADIUS_M = 5000.0

#: Default maximum age of a buffered ACMI batch before it is flushed (Issue #43).
DEFAULT_BATCH_AGE_S = 2.0

#: A mission-time jump backwards by more than this many seconds means the
#: exporter restarted its session: a DCS mission restart resets the ACMI
#: frame clock to zero while this ingestor keeps running. Everything keyed
#: on mission time (flight row, object rows, rolling buffers, dedup keys)
#: describes the previous mission and has to be rotated (Issue #48 follow-up:
#: duplicates like landings #280/#285/#288 and cross-mission finalize
#: corruption). Small negative jitter from buffering stays well below this.
SESSION_REGRESSION_S = 120.0

#: Ground-speed estimate bounds; documented on the TrackIngestor attributes
#: of the same names, which alias these.
GROUND_SPEED_MIN_BASELINE_S = 1.0
GROUND_SPEED_MAX_BASELINE_S = 15.0
GROUND_SPEED_MIN_DISTANCE_M = 5.0
GROUND_SPEED_MAX_PLAUSIBLE_MS = 1000.0
#: See TrackIngestor.POSITION_JUMP_SPEED_MS.
POSITION_JUMP_SPEED_MS = 1000.0


def _position_fixes(
    history_newest_first: Iterable[TrackSample], oldest: float
) -> Iterator[tuple[float, float, float]]:
    """Each distinct position in the history as ``(lat, lon, first_seen)``.

    An ACMI partial update repeats the last known position verbatim, so a run
    of consecutive samples with identical coordinates is one position report.
    It was true when it was first seen, not at the time of the later lines
    that only carried it forward. Runs are yielded newest first.
    ``first_seen`` is the run's earliest sample.

    Samples without coordinates (rejected jumps) are skipped. The walk stops
    at the first sample older than ``oldest``. If that sample continues the
    open run, the run is dropped as well: it started too long ago to be timed.
    """
    run: tuple[float, float, float] | None = None
    for sample in history_newest_first:
        if sample.latitude is None or sample.longitude is None:
            continue
        if run is not None and sample.latitude == run[0] and sample.longitude == run[1]:
            if sample.time < oldest:
                return
            run = (run[0], run[1], sample.time)
            continue
        if run is not None:
            yield run
        if sample.time < oldest:
            return
        run = (sample.latitude, sample.longitude, sample.time)
    if run is not None:
        yield run


def ground_speed_from_history(
    history_newest_first: Iterable[TrackSample],
    time: float,
    latitude: float,
    longitude: float,
) -> float | None:
    """Two-point ground speed against an earlier position of the same object.

    Differentiates position reports, not lines (:func:`_position_fixes`).
    When positions refresh more slowly than the object's other properties,
    timing a position by the newest line that repeated it would shorten
    ``dt`` and inflate the speed. A position refreshed every 2 s against
    lines every 0.05 s read up to twice the true speed (Issue #27).

    Walks back for a position first seen at least
    ``GROUND_SPEED_MIN_BASELINE_S`` before the current one, but never past
    ``GROUND_SPEED_MAX_BASELINE_S`` of stale data, that the object has moved
    at least ``GROUND_SPEED_MIN_DISTANCE_M`` from. Returns the implied speed
    unless it is implausible.

    A function rather than a method because two places must compute it the
    same way: live ingest (over the rolling buffer) and the rebuild of a
    stored landing from the raw ``tracks`` table (app/rebuild.py). A speed
    derived differently there would change FAST / SLOW on a row that was
    only being re-cut.
    """
    fixes = _position_fixes(history_newest_first, time - GROUND_SPEED_MAX_BASELINE_S)
    fix_time = time
    for index, (fix_lat, fix_lon, first_seen) in enumerate(fixes):
        if index == 0 and fix_lat == latitude and fix_lon == longitude:
            # This line only repeats the newest report; time it by that.
            fix_time = first_seen
            continue
        if fix_time - first_seen < GROUND_SPEED_MIN_BASELINE_S:
            continue
        distance = haversine_m(fix_lat, fix_lon, latitude, longitude)
        if distance < GROUND_SPEED_MIN_DISTANCE_M:
            # Too close to tell motion from noise: keep walking back within
            # the fresh window for a report that actually moved.
            continue
        speed = distance / (fix_time - first_seen)
        if speed > GROUND_SPEED_MAX_PLAUSIBLE_MS:
            return None
        return speed
    return None


def reject_impossible_position(
    history_newest_first: Iterable[TrackSample], sample: TrackSample
) -> TrackSample:
    """``sample`` without its coordinates if it jumped impossibly far.

    Returns ``sample`` itself when kept. The implied speed is measured from
    when the newest position was first seen, for the same reason as in
    :func:`ground_speed_from_history`. A real position report that arrives
    after a run of repeated lines would otherwise look like a jump over one
    line's ``dt`` and lose its coordinates. A newest sample without
    coordinates (itself rejected) means no comparison, so a respawn costs one
    sample. See ``TrackIngestor.POSITION_JUMP_SPEED_MS``. Shared with the
    rebuild for the same reason as :func:`ground_speed_from_history`.
    """
    if sample.latitude is None or sample.longitude is None:
        return sample
    history = iter(history_newest_first)
    newest = next(history, None)
    if (
        newest is None
        or newest.latitude is None
        or newest.longitude is None
        or sample.time <= newest.time
    ):
        return sample
    distance = haversine_m(newest.latitude, newest.longitude, sample.latitude, sample.longitude)
    first_seen = newest.time
    for previous in history:
        if distance <= POSITION_JUMP_SPEED_MS * (sample.time - first_seen):
            # Plausible already; an earlier first report only lowers the speed.
            return sample
        if (
            previous.latitude != newest.latitude
            or previous.longitude != newest.longitude
            or newest.time - previous.time > GROUND_SPEED_MAX_BASELINE_S
        ):
            break
        first_seen = previous.time
    if distance <= POSITION_JUMP_SPEED_MS * (sample.time - first_seen):
        return sample
    return replace(sample, latitude=None, longitude=None)


def deck_altitude_under(
    sample: TrackSample,
    carriers: Iterable[CarrierState],
    deck_altitude_for: DeckAltitudeResolver | None,
    proximity_m: float,
) -> float | None:
    """Deck altitude (MSL) under ``sample``, or ``None`` if not over a ship.

    The detection gate's O(1)-ish answer for a single sample, rather than
    the whole-buffer sweep :func:`app.detection.detector._reference_surfaces`
    does. ``None`` whenever the deck height is unknown, so the gate falls
    back to the terrain-referenced test. Shared with the rescan of old raw
    tracks (app/rescan.py), which has to ask the gate's question the gate's
    way to find the contacts live ingest would have analysed.
    """
    if deck_altitude_for is None:
        return None
    if sample.latitude is None or sample.longitude is None:
        return None
    best: float | None = None
    best_distance = proximity_m
    for carrier in carriers:
        deck = deck_altitude_for(carrier)
        if deck is None:
            continue
        position = carrier.position_at(sample.time)
        if position is None:
            continue
        distance = haversine_m(sample.latitude, sample.longitude, position[0], position[1])
        if distance <= best_distance:
            best = (carrier.altitude_at(sample.time) or 0.0) + deck
            best_distance = distance
    return best


def nearest_ground_reference(
    latitude: float | None,
    longitude: float | None,
    positions: Iterable[tuple[float, float, float]],
) -> float | None:
    """Altitude of the nearest ``(lat, lon, alt)`` within ``GROUND_REFERENCE_RADIUS_M``.

    ``positions`` are the carriers' and statics' latest known positions,
    carriers first (a static at the same distance wins, as it always has).
    """
    if latitude is None or longitude is None:
        return None
    best: float | None = None
    best_distance = GROUND_REFERENCE_RADIUS_M
    for lat, lon, alt in positions:
        distance = haversine_m(latitude, longitude, lat, lon)
        if distance <= best_distance:
            best_distance = distance
            best = alt
    return best


def gate_wow(
    sample: TrackSample,
    deck_altitude: float | None,
    ground_reference: Callable[[], float | None],
    config: DetectionConfig,
    runway_surface: Callable[[], RunwaySurface | None] | None = None,
) -> bool | None:
    """The detection gate's weight-on-wheels estimate for one sample.

    Over a ship the surface is the deck and Tacview's (sea-referenced) AGL is
    not trusted. The nearest ship/static is only consulted when the sample
    itself carries neither AGL nor OnGround, hence the callable; the runway
    seeds only when that finds nothing either -- the order
    :func:`app.detection.detector.analyze_track` uses, so the gate admits
    exactly the contacts the full pass can see.
    """
    if deck_altitude is not None:
        return is_on_deck(sample, deck_altitude, config, trust_sample_agl=False)
    if sample.on_ground is None and sample.agl is None:
        ground = ground_reference()
        if ground is None and runway_surface is not None:
            return runway_wow(sample, runway_surface(), config)
        return is_on_deck(sample, ground, config, trust_sample_agl=True)
    return is_on_deck(sample, None, config, trust_sample_agl=True)


@dataclass
class LandingContext:
    """Everything the grading pipeline needs about one detected landing.

    ``object_row_id`` / ``carrier_row_id`` carry the ORM row ids already
    resolved by the ingestor; the pipeline must not re-query them because
    the ingest transaction may not be committed yet.
    """

    flight_id: int | None
    acmi_object_id: str
    pilot: str | None
    airframe: str | None
    event: LandingEvent
    object_row_id: int | None = None
    carrier_row_id: int | None = None
    source_id: str = "default"
    flight_reference_time: str | None = None


#: Called for every newly detected landing. Returns the persisted row id so
#: the ingestor can correlate a later finalized event with the provisional
#: record (Issue #5 two-phase confirmation).
LandingListener = Callable[[LandingContext], Awaitable[int | None]]

#: Called when an already-reported provisional landing is settled; receives
#: the row id returned earlier by ``LandingListener``.
LandingFinalizeListener = Callable[[int, LandingContext], Awaitable[None]]


#: ``_object_meta`` tuple layout: (type, name, pilot, group, country).
_META_FIELDS = {"type": 0, "name": 1, "pilot": 2, "group": 3, "country": 4}


def _identity(
    source: Any | None, meta: tuple[str | None, ...] | None, field: str
) -> str | None:
    """One identity field, from the live parser object or the last known one.

    ``source`` is ``None`` on the removal-driven detection pass, because the
    parser pops the object before emitting the remove event -- and that is
    exactly when the ACMI id becomes free for another object to claim, so it
    is the worst moment to fall back to the (now reusable) database row.
    """
    if source is not None:
        return getattr(source, field, None)
    if meta is None:
        return None
    index = _META_FIELDS[field]
    return meta[index] if index < len(meta) else None


class TrackIngestor:
    """Consumes raw ACMI lines, parses them, and stores tracks in the DB."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        max_batch_size: int = 200,
        max_batch_age_s: float = DEFAULT_BATCH_AGE_S,
        landing_listener: LandingListener | None = None,
        landing_finalize_listener: LandingFinalizeListener | None = None,
        sample_buffer_s: float = 600.0,
        source_id: str = "default",
        detection_config: DetectionConfig | None = None,
        deck_altitude_for: DeckAltitudeResolver | None = None,
        keep_all_tracks: bool = False,
        runway_surface_for: RunwaySurfaceResolver | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._max_batch_size = max(1, max_batch_size)
        self._max_batch_age_s = max_batch_age_s
        self._source_id = source_id
        self._parser = AcmiParser()
        self._flight_id: int | None = None
        #: acmi object id -> ``objects.id`` row
        self._object_row_ids: dict[str, int] = {}
        #: acmi object id -> identity fields already persisted for that row.
        #: Updating type/name/pilot/... on every update line made each line a
        #: SELECT + ORM UPDATE; tracking the last persisted tuple means the
        #: row is only touched when identity actually changes (Issue #47).
        self._object_meta: dict[str, tuple[str | None, ...]] = {}
        #: ``objects.id`` -> last seen time to be stamped at the next flush.
        #: ``last_seen`` changes on every line, but per-batch accuracy is
        #: plenty for a "when was this seen last" column; deferring turns one
        #: UPDATE per line into one per touched object per batch (Issue #47).
        self._dirty_last_seen: dict[int, float] = {}
        self._session: AsyncSession | None = None
        self._pending = 0
        #: Track samples of the open batch, as plain column dicts. They go to
        #: the DB as a single executemany INSERT at flush time (Issue #47)
        #: instead of one ORM instance per line.
        self._pending_tracks: list[dict[str, Any]] = []
        #: monotonic timestamp of the current batch's first pending write.
        self._batch_opened_at: float | None = None

        # --- landing detection state (FR-2) -------------------------------
        self._landing_listener = landing_listener
        self._landing_finalize_listener = landing_finalize_listener
        self._sample_buffer_s = sample_buffer_s
        self._detection_config = detection_config or DetectionConfig()
        #: 甲板高の解決器 (grading 側の carriers.yaml 由来)。無ければ空母の
        #: 接地は検出されない --- 甲板がどれだけ高いか知らずに「甲板の上に
        #: いる」とは言えないので、推測するより検出しない方を選ぶ。
        self._deck_altitude_for = deck_altitude_for
        #: AGL も OnGround も無く、近くに艦も静的オブジェクトも無い録画で
        #: 最後に頼る地面 (滑走路シードの舗装面の高さ)。無ければ従来どおり、
        #: そういう録画の着陸は検出されない。
        self._runway_surface_for = runway_surface_for
        self._aircraft_buffers: dict[str, RollingTrackBuffer] = {}
        self._carrier_states: dict[str, CarrierState] = {}
        #: static object id -> (lat, lon, altitude)
        self._static_positions: dict[str, tuple[float, float, float]] = {}
        #: (acmi id, touchdown time) pairs already reported as final.
        self._reported_landings: set[tuple[str, float]] = set()
        #: (acmi id, touchdown time) -> landing row id reported provisionally
        #: and still awaiting its final outcome (Issue #5).
        self._provisional_ids: dict[tuple[str, float], int] = {}
        #: Aircraft with provisional events outstanding: the detection pass
        #: keeps running for these until they finalize (Issue #47 gate).
        self._provisional_aircraft: set[str] = set()
        #: Newest sample's WOW estimate per aircraft; a transition to
        #: on-deck is what can create a new touchdown candidate.
        self._last_wow: dict[str, bool | None] = {}
        #: The detection config as it applies to each aircraft, keyed by the
        #: ACMI Name it was resolved for (the ceiling of the WOW test depends
        #: on the airframe; see DetectionConfig.for_airframe). Re-resolved
        #: when the id is handed to another airframe.
        self._airframe_detection: dict[str, tuple[str | None, DetectionConfig]] = {}
        #: Highest mission time seen in the current ACMI session.
        self._session_time_high: float | None = None
        #: (ReferenceTime, RecordingTime) of the current ACMI session.
        #: The exporter re-sends both in a fresh global object line whenever
        #: its session restarts. ReferenceTime alone is the .miz in-game date
        #: and is identical across sessions of the same mission; RecordingTime
        #: is when the recording session started and is what actually
        #: distinguishes them.
        self._session_signature: tuple[str, str] | None = None

        # --- raw track retention (app/retention.py) ------------------------
        #: Write every sample of every object, as before retention existed.
        self._keep_all_tracks = keep_all_tracks
        #: acmi id -> recent raw rows (``TRACK_COLUMNS`` tuples, oldest
        #: first) of each aircraft and carrier, long enough to write a whole
        #: landing window once the stream has passed its end.
        self._raw_history: dict[str, deque[tuple[Any, ...]]] = {}
        self._raw_history_s = retention_history_s(self._detection_config)
        #: acmi id -> retention windows ``(start, end)`` still to be written,
        #: merged and sorted.
        self._retention_windows: dict[str, list[tuple[float, float]]] = {}
        #: acmi id -> mission time of the newest raw row already written, so
        #: overlapping windows (a touch-and-go series) never write a row twice.
        self._retained_through: dict[str, float] = {}
        #: Retained rows (column dicts) staged but not yet committed; they
        #: survive a failed batch (see _stage_rows).
        self._pending_retained: list[dict[str, Any]] = []

    @property
    def parser(self) -> AcmiParser:
        return self._parser

    @property
    def carrier_states(self) -> dict[str, CarrierState]:
        return self._carrier_states

    async def handle_line(self, line: str) -> None:
        """Process one raw line coming from the stream client.

        ``feed_line`` is called once per ACMI line and is deliberately NOT
        offloaded to a worker thread (Issue #31 proposed ``asyncio.to_thread``
        here). One line is microseconds of pure-Python parsing, while a
        ``to_thread`` hop costs tens of microseconds of scheduling and, because
        each call is awaited before the next, buys no parallelism -- and the
        GIL would prevent it even if it did. On a 4.8 M-line recording that is
        millions of round trips added to an import that is already the slowest
        path in the system. The event loop is yielded instead on a line count
        by the caller (see ``ImportJobManager._process``), which is where the
        latency actually needs bounding.
        """
        try:
            events = self._parser.feed_line(line)
        except AcmiParseError as exc:
            logger.warning("skipping unparsable ACMI line: %s", exc)
            return

        try:
            for event in events:
                if isinstance(event, ObjectUpdateEvent):
                    await self._handle_update(event)
                elif isinstance(event, ObjectRemoveEvent):
                    await self._handle_remove(event)
                elif isinstance(event, MissionEvent):
                    logger.debug(
                        "mission event %s at t=%.2f ids=%s text=%r",
                        event.event_type,
                        event.time,
                        list(event.object_ids),
                        event.text,
                    )
        except (Exception, asyncio.CancelledError):
            # Any write failure has to take the session with it, not just a
            # failure at commit time. The explicit session.flush() calls that
            # fetch row ids for foreign keys raise *before* _flush() is ever
            # reached, and SQLAlchemy deactivates the transaction on a failed
            # flush -- so leaving the session in place makes every subsequent
            # line raise PendingRollbackError, including close(). The live
            # source's supervisor catches that, sleeps a second and calls
            # run() again on the same ingestor, so a single "database is
            # locked" would otherwise wedge ingestion into a permanent
            # reconnect loop that stores nothing until the container restarts.
            # A cancelled line can leave an incomplete ORM flush too. Roll
            # it back before the stream's final batch flush or import close.
            await self._discard_session()
            raise

    async def flush(self) -> None:
        """Commit the open batch and release SQLite's write lock.

        A caller that is driving this ingestor in a loop and wants to write to
        the same database from another session has to call this first. The
        batch may already hold the write lock -- ``_ensure_flight`` and the
        new-object path both ``session.flush()`` to obtain row ids for foreign
        keys -- and nothing will commit it while the caller is awaiting its own
        write, so the second writer would sit out its ``busy_timeout`` and fail
        with "database is locked".
        """
        await self._flush(force=True)

    async def close(self) -> None:
        """Write what the landing windows hold, flush, and release the session."""
        self._stage_all_retention_windows()
        if self._pending_retained:
            # Left over from a failed batch, with no session open to retry in.
            self._get_session()
        await self._flush(force=True)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _get_session(self) -> AsyncSession:
        """Create a new short-lived session for the current batch.

        Using a new session per batch (instead of reusing one across commits)
        ensures the SQLite write lock is released between batches. This allows
        concurrent writers (API / import / regrade) to acquire the lock during
        the gap between ingest batches.
        """
        if self._session is None:
            self._session = self._session_factory(autoflush=False)
            self._pending = 0
            self._batch_opened_at = time.monotonic()
        return self._session

    async def _discard_session(self) -> None:
        """Drop the current batch after a write failure; never raises."""
        session, self._session = self._session, None
        self._pending = 0
        self._batch_opened_at = None
        # The batch's samples were never committed; dropping them matches the
        # pre-#47 ORM behaviour where the discarded session took its pending
        # objects with it. Retained landing rows are kept for the next batch:
        # nothing else holds them any more (see _stage_rows).
        self._pending_tracks.clear()
        if session is None:
            return
        try:
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001 - already unwinding another error
                logger.debug("rollback failed while discarding batch", exc_info=True)
        finally:
            try:
                await session.close()
            except Exception:  # noqa: BLE001 - same
                logger.debug("close failed while discarding batch", exc_info=True)

    async def _flush(self, force: bool = False) -> None:
        if self._session is None:
            return
        batch_expired = (
            self._batch_opened_at is not None
            and time.monotonic() - self._batch_opened_at >= self._max_batch_age_s
        )
        if not force and self._pending < self._max_batch_size and not batch_expired:
            return
        # Detach the session before touching it, so the cleanup below cannot be
        # confused by a partially torn-down state. Closing it releases SQLite's
        # write lock immediately; the next batch gets a fresh one from
        # _get_session().
        #
        # The cleanup deliberately does not run through a `finally` that reads
        # self._session: an earlier revision cleared self._session in the
        # `except` branch and then dereferenced it again in `finally`, so a
        # commit failure surfaced as `AttributeError: 'NoneType' object has no
        # attribute 'close'` and the real error was discarded. "database is
        # locked" is precisely the failure this batching scheme exists to
        # avoid, so it has to arrive at the caller as itself.
        session, self._session = self._session, None
        self._pending = 0
        self._batch_opened_at = None
        dirty_last_seen = self._dirty_last_seen
        pending_tracks = self._pending_tracks
        retained = len(self._pending_retained)
        failed = False
        try:
            # Track samples as one executemany INSERT instead of one ORM
            # object per line (Issue #47): the ORM unit-of-work state per
            # row cost ~0.5 ms per sample on a 275k-line recording, which
            # dominated everything else once the detection gate removed the
            # quadratic scan.
            if pending_tracks:
                self._pending_tracks = []
            rows = pending_tracks + self._pending_retained[:retained]
            if rows:
                await session.execute(insert(Track), rows)
            # Deferred object last_seen stamps (Issue #47): one executemany
            # UPDATE for every touched object of the batch instead of one
            # statement per update line. Built on the Core table object: the
            # ORM-enabled update() would route executemany into its bulk
            # semantics, which demand per-row primary keys in the params.
            if dirty_last_seen:
                objects_table = DcsObject.__table__
                await session.execute(
                    objects_table.update()
                    .where(objects_table.c.id == bindparam("b_row_id"))
                    .values(last_seen=bindparam("last_seen")),
                    [
                        {"b_row_id": row_id, "last_seen": seen_at}
                        for row_id, seen_at in dirty_last_seen.items()
                    ],
                )
            await session.commit()
        except (Exception, asyncio.CancelledError):
            failed = True
            try:
                await session.rollback()
            except Exception:  # preserve the write error or cancellation
                logger.debug("rollback failed while flushing batch", exc_info=True)
            raise
        else:
            dirty_last_seen.clear()
            del self._pending_retained[:retained]
        finally:
            try:
                await session.close()
            except Exception:
                if not failed:
                    raise
                logger.debug("close failed while flushing batch", exc_info=True)

    async def _ensure_flight(self) -> int:
        if self._flight_id is not None:
            return self._flight_id
        header = self._parser.header
        session = self._get_session()
        flight = Flight(
            source_id=self._source_id,
            reference_time=header.get("ReferenceTime"),
            recording_time=header.get("RecordingTime"),
            data_source=header.get("DataSource"),
            data_recorder=header.get("DataRecorder"),
            title=header.get("Title"),
            theater=header.get("Theater"),
        )
        session.add(flight)
        await session.flush()
        self._flight_id = flight.id
        self._pending += 1
        logger.info("created flight record id=%d", self._flight_id)
        return self._flight_id

    async def _handle_update(self, event: ObjectUpdateEvent) -> None:
        await self._maybe_rotate_session(event)
        if event.obj_id == "0":
            # Global object carries mission metadata only; the flight row is
            # created lazily on the first real object update so that header
            # values have already arrived.
            return

        flight_id = await self._ensure_flight()
        source = self._parser.objects.get(event.obj_id)

        session = self._get_session()
        object_row_id = self._object_row_ids.get(event.obj_id)
        meta = (
            (source.type, source.name, source.pilot, source.group, source.country)
            if source is not None
            else None
        )
        if object_row_id is None:
            result = await session.execute(
                select(DcsObject).where(
                    DcsObject.flight_id == flight_id,
                    DcsObject.acmi_id == event.obj_id,
                )
            )
            dcs_object = result.scalar_one_or_none()
            if dcs_object is None:
                dcs_object = DcsObject(
                    flight_id=flight_id,
                    acmi_id=event.obj_id,
                    first_seen=source.first_seen if source else event.time,
                    last_seen=source.last_seen if source else event.time,
                    type=meta[0] if meta else None,
                    name=meta[1] if meta else None,
                    pilot=meta[2] if meta else None,
                    group_name=meta[3] if meta else None,
                    country=meta[4] if meta else None,
                )
                session.add(dcs_object)
                await session.flush()
            elif source is not None:
                # Row left over from an earlier ingestor for this flight:
                # refresh its identity once, like the pre-#47 code did.
                dcs_object.type = meta[0]
                dcs_object.name = meta[1]
                dcs_object.pilot = meta[2]
                dcs_object.group_name = meta[3]
                dcs_object.country = meta[4]
                dcs_object.last_seen = source.last_seen
            object_row_id = dcs_object.id
            self._object_row_ids[event.obj_id] = object_row_id
            self._object_meta[event.obj_id] = meta
        elif source is not None and meta != self._object_meta.get(event.obj_id):
            # Identity changed (renamed unit, slot handover, ...): rare, so a
            # SELECT + ORM update is affordable here. The old per-line
            # session.get() was the steady-state path and dominated the
            # ingest's DB round trips (Issue #47).
            dcs_object = await session.get(DcsObject, object_row_id)
            if dcs_object is not None:
                dcs_object.type = meta[0]
                dcs_object.name = meta[1]
                dcs_object.pilot = meta[2]
                dcs_object.group_name = meta[3]
                dcs_object.country = meta[4]
                dcs_object.last_seen = source.last_seen
            self._object_meta[event.obj_id] = meta
        elif source is not None:
            # Unchanged identity: defer the last_seen stamp to the batch
            # flush (Issue #47).
            self._dirty_last_seen[object_row_id] = source.last_seen

        track = self._build_track(flight_id, object_row_id, source, event.time)
        obj_class = classify_object_type(source.type) if source is not None else None
        if track is not None:
            self._keep_track(event.obj_id, obj_class, track)
        await self._flush()

        if source is not None:
            self._update_detection_state(event.obj_id, source)
            if obj_class == ObjectClass.AIRCRAFT:
                await self._maybe_detect_landing(event.obj_id)
        if self._retention_windows:
            now = self._session_time_high
            await self._write_retention_windows(event.time if now is None else now)

    async def _handle_remove(self, event: ObjectRemoveEvent) -> None:
        object_row_id = self._object_row_ids.get(event.obj_id)
        if object_row_id is None or self._flight_id is None:
            return
        session = self._get_session()
        dcs_object = await session.get(DcsObject, object_row_id)
        if dcs_object is not None:
            dcs_object.removed = True
            dcs_object.last_seen = event.time
            self._pending += 1
            await self._flush()
        # A disappearing aircraft may have been on deck: run a final detection
        # pass so end-of-track landings are still reported. The parser has
        # already dropped the object, so classify from the stored DB row.
        if dcs_object is not None and (
            classify_object_type(dcs_object.type) == ObjectClass.AIRCRAFT
        ):
            await self._maybe_detect_landing(event.obj_id, force_final=True)
        # Nothing more of this object will arrive: write what its windows
        # have, and free the ACMI id's history for whatever claims it next.
        self._stage_retention_windows(event.obj_id, due_by=None)
        self._raw_history.pop(event.obj_id, None)
        self._retained_through.pop(event.obj_id, None)
        await self._flush()

    # ------------------------------------------------------------------
    # Raw track retention (app/retention.py)
    # ------------------------------------------------------------------

    def _keep_track(
        self, obj_id: str, obj_class: ObjectClass | None, track: tuple[Any, ...]
    ) -> None:
        """Route one raw row: write it now, hold it for a window, or drop it."""
        if self._keep_all_tracks or obj_class == ObjectClass.STATIC:
            # Statics barely update, and the rebuild's ground reference reads
            # where each one last stood.
            self._pending_tracks.append(dict(zip(TRACK_COLUMNS, track)))
            self._pending += 1
            return
        if obj_class not in (ObjectClass.AIRCRAFT, ObjectClass.CARRIER):
            # Weapons, shells, chaff, ground units: nothing reads them.
            return
        history = self._raw_history.get(obj_id)
        if history is None:
            history = self._raw_history[obj_id] = deque()
        history.append(track)
        cutoff = track[_ROW_TIME] - self._raw_history_s
        windows = self._retention_windows.get(obj_id)
        while history and history[0][_ROW_TIME] < cutoff:
            old = history.popleft()
            # A window still open when its start leaves the history -- the
            # ship of a deck that keeps taking traps less than two minutes
            # apart, each one pushing the merged window's end further out --
            # has its rows written on the way out instead of lost.
            if windows and any(start <= old[_ROW_TIME] <= end for start, end in windows):
                if old[_ROW_TIME] > self._retained_through.get(obj_id, float("-inf")):
                    self._stage_rows(obj_id, [old])

    def _retain_landing(self, obj_id: str, landing: LandingEvent) -> None:
        """Mark the raw span of ``landing`` for writing: the aircraft's, and
        its ship's when it landed on one.

        Only the ship the landing names (see app/retention.py for why). Called
        on every analysis of the landing: the touchdown walks forward as
        bounces are absorbed, and the window follows it.
        """
        if self._keep_all_tracks:
            return
        start, end = retention_window(
            landing.first_contact_time, landing.touchdown.time, self._detection_config
        )
        targets = [obj_id] + ([landing.carrier_obj_id] if landing.carrier_obj_id else [])
        for target in targets:
            windows = self._retention_windows.setdefault(target, [])
            merged_start, merged_end = start, end
            kept: list[tuple[float, float]] = []
            for window in windows:
                if window[1] < merged_start or window[0] > merged_end:
                    kept.append(window)
                else:
                    merged_start = min(merged_start, window[0])
                    merged_end = max(merged_end, window[1])
            kept.append((merged_start, merged_end))
            kept.sort()
            self._retention_windows[target] = kept

    def _stage_retention_windows(self, obj_id: str, *, due_by: float | None) -> None:
        """Queue the held rows of ``obj_id``'s windows that end by ``due_by``.

        ``due_by=None`` writes every window now with whatever the history
        holds: the object is gone, the session is rotating, or the ingestor
        is closing, so no more of it is coming.
        """
        windows = self._retention_windows.get(obj_id)
        if not windows:
            return
        due = [w for w in windows if due_by is None or w[1] <= due_by]
        if not due:
            return
        remaining = [w for w in windows if w not in due]
        if remaining:
            self._retention_windows[obj_id] = remaining
        else:
            del self._retention_windows[obj_id]
        history = self._raw_history.get(obj_id)
        if not history:
            return
        written_through = self._retained_through.get(obj_id, float("-inf"))
        rows = [
            row
            for row in history
            if row[_ROW_TIME] > written_through
            and any(start <= row[_ROW_TIME] <= end for start, end in due)
        ]
        if rows:
            self._stage_rows(obj_id, rows)

    def _stage_rows(self, obj_id: str, rows: list[tuple[Any, ...]]) -> None:
        """Queue retained rows (oldest first) for the next commit.

        They go to ``_pending_retained``, not ``_pending_tracks``: a failed
        batch drops the latter, and these rows are already gone from the
        window and the history, so dropping them would lose the landing's
        raw data for good. They leave the queue only once committed.
        """
        # Open the batch first: a landing pass has just committed and closed
        # it, and _flush() has nothing to commit into without a session.
        self._get_session()
        self._pending_retained.extend(dict(zip(TRACK_COLUMNS, row)) for row in rows)
        self._pending += len(rows)
        self._retained_through[obj_id] = rows[-1][_ROW_TIME]
        overflow = len(self._pending_retained) - MAX_PENDING_RETAINED_ROWS
        if overflow > 0:
            # Only while the database keeps refusing writes; bound the memory.
            del self._pending_retained[:overflow]
            logger.warning(
                "dropped %d retained track rows: the database has refused writes "
                "for too long", overflow
            )

    async def _write_retention_windows(self, now: float) -> None:
        """Write every window the stream has passed the end of."""
        for obj_id in list(self._retention_windows):
            self._stage_retention_windows(obj_id, due_by=now)
        await self._flush()

    def _stage_all_retention_windows(self) -> None:
        for obj_id in list(self._retention_windows):
            self._stage_retention_windows(obj_id, due_by=None)

    # ------------------------------------------------------------------
    # Session rotation (mission restart handling)
    # ------------------------------------------------------------------

    async def _maybe_rotate_session(self, event: ObjectUpdateEvent) -> None:
        """Start a new ingest session when the ACMI timeline restarts.

        Two signals, either of which is sufficient:

        - The global object re-announces a different ``RecordingTime`` (or
          ``ReferenceTime``): the exporter began a new recording session --
          a DCS mission restart re-sends the header block. ReferenceTime is
          NOT enough on its own: it is the mission file's in-game date and
          stays identical across restarts of the same .miz (verified on a
          live server: 50 flight rows, one ReferenceTime).
        - Mission time regresses by more than ``SESSION_REGRESSION_S``:
          catches exporters that restart the frame clock without re-sending
          the header.

        Without the rotation, the previous mission's state leaks into the
        new one: frozen rolling buffers kept the old mission's landings
        alive for hours (re-detected as duplicate rows whenever the object
        id was recycled), stale provisional keys were popped by the new
        mission's events (rows overwritten with a foreign touchdown), and
        object rows changed pilot/type mid-life. Reported-landing keys are
        deliberately kept across rotations: they are keyed by
        (obj id, first contact time), so a stale entry can only ever
        suppress a re-detection, never a new event.
        """
        header = self._parser.header
        recording_time = header.get("RecordingTime")
        rotated = False
        if recording_time:
            signature = (header.get("ReferenceTime") or "", recording_time)
            if self._session_signature is not None and signature != self._session_signature:
                await self._rotate_session(
                    f"session signature changed {self._session_signature} -> {signature}"
                )
                rotated = True
            self._session_signature = signature
        if (
            not rotated
            and self._session_time_high is not None
            and event.time < self._session_time_high - SESSION_REGRESSION_S
        ):
            await self._rotate_session(
                f"mission time regressed from t={self._session_time_high:.2f} to t={event.time:.2f}"
            )
            rotated = True
        if rotated:
            # Re-seed from the next (new-session) update: this event's time
            # still belongs to whichever side of the restart it arrived on.
            self._session_time_high = None
        elif self._session_time_high is None or event.time > self._session_time_high:
            self._session_time_high = event.time

    async def _rotate_session(self, reason: str) -> None:
        """Flush the old session and drop every per-session detection state.

        The pending batch belongs to the previous mission and is committed
        first. Object rows are NOT reused across the rotation even for the
        same ACMI id: ids are recycled by the next mission (a "503" can be
        an F/A-18 in one mission and an Apache in the next), so the new
        session gets fresh rows with correct identity and first_seen.
        """
        logger.warning("ACMI session restart detected (%s); rotating", reason)
        # The previous mission's windows get what they hold; their tails are
        # not coming.
        self._stage_all_retention_windows()
        await self._flush(force=True)
        self._raw_history.clear()
        self._retained_through.clear()
        self._flight_id = None
        self._object_row_ids.clear()
        self._object_meta.clear()
        self._dirty_last_seen.clear()
        self._aircraft_buffers.clear()
        self._carrier_states.clear()
        self._static_positions.clear()
        self._last_wow.clear()
        self._airframe_detection.clear()
        self._provisional_aircraft.clear()

    # ------------------------------------------------------------------
    # Landing detection hooks (FR-2)
    # ------------------------------------------------------------------

    def _update_detection_state(self, obj_id: str, source: AcmiObject) -> None:
        obj_class = classify_object_type(source.type)
        if obj_class == ObjectClass.CARRIER:
            state = self._carrier_states.setdefault(
                obj_id,
                CarrierState(
                    obj_id,
                    source.name,
                    source.type,
                    max_age_s=self._sample_buffer_s,
                ),
            )
            state.name = source.name
            state.type = source.type
            if (
                source.latitude is not None
                and source.longitude is not None
                and source.altitude is not None
            ):
                sample = (
                    source.last_seen,
                    source.latitude,
                    source.longitude,
                    source.altitude,
                    source.heading or 0.0,
                    source.speed or 0.0,
                )
                state.append(sample)
        elif obj_class == ObjectClass.STATIC:
            if (
                source.latitude is not None
                and source.longitude is not None
                and source.altitude is not None
            ):
                self._static_positions[obj_id] = (
                    source.latitude,
                    source.longitude,
                    source.altitude,
                )
        elif obj_class == ObjectClass.AIRCRAFT:
            if source.latitude is not None and source.longitude is not None:
                self.record_aircraft_sample(
                    obj_id,
                    TrackSample(
                        time=source.last_seen,
                        latitude=source.latitude,
                        longitude=source.longitude,
                        altitude=source.altitude,
                        agl=source.agl,
                        speed=self._ground_speed_ms(obj_id, source),
                        heading=source.heading,
                        aoa=source.aoa,
                        on_ground=source.on_ground,
                        roll=source.roll,
                        pitch=source.pitch,
                    ),
                )

    def _gate_deck_altitude(self, sample: TrackSample) -> float | None:
        """Deck altitude (MSL) under ``sample``; see :func:`deck_altitude_under`."""
        if not self._carrier_states:
            return None
        return deck_altitude_under(
            sample,
            self._carrier_states.values(),
            self._deck_altitude_for,
            self._detection_config.carrier_proximity_m,
        )

    #: Minimum baseline (s) for the two-point ground-speed estimate below.
    #: ACMI partial updates that omit T=lon|lat frequently repeat the last
    #: known position verbatim (spec-correct "unchanged" semantics), so the
    #: *immediately* preceding buffered sample is often a near-duplicate of
    #: the current one. Differentiating against it divides a near-zero
    #: distance by a near-zero dt, which reads as exactly 0 m/s on one pair
    #: and spikes into the thousands on the next (observed live: 1364 m/s).
    #: Matches the existing pattern used for vertical speed
    #: (_vertical_speed / _descent_rate_before below) instead of a fixed
    #: 0.05s jitter guard.
    GROUND_SPEED_MIN_BASELINE_S = GROUND_SPEED_MIN_BASELINE_S
    #: A baseline older than this is too stale to trust: the aircraft may have
    #: travelled a very different path in between, so the resulting speed is
    #: noise rather than a measurement (observed live: 1364 m/s spikes). This
    #: bounds a previously unbounded lookback that could reach minutes back.
    GROUND_SPEED_MAX_BASELINE_S = GROUND_SPEED_MAX_BASELINE_S
    #: Below this horizontal displacement over the baseline the estimate is
    #: dominated by ACMI partial-update duplication (the last known position
    #: repeated verbatim) and quantization noise, not real motion.
    GROUND_SPEED_MIN_DISTANCE_M = GROUND_SPEED_MIN_DISTANCE_M
    #: Above this ground speed the estimate is implausible for crewed aircraft
    #: and must be discarded instead of skewing FAST/SLOW factor detection.
    GROUND_SPEED_MAX_PLAUSIBLE_MS = GROUND_SPEED_MAX_PLAUSIBLE_MS

    def _ground_speed_ms(self, obj_id: str, source: AcmiObject) -> float | None:
        """Best-available horizontal speed in m/s (Issue D-2 / #27).

        DCS's own Tacview export never emits ``TAS``/``CAS``/``IAS`` (verified
        against a live server: real aircraft object lines carry only
        position/attitude/identity properties), so ``AcmiObject.speed`` is
        always ``None`` for real games. Fall back to a ground speed estimate
        against this aircraft's own buffered positions
        (:func:`ground_speed_from_history`).
        """
        if source.speed is not None:
            return source.speed
        if source.latitude is None or source.longitude is None:
            return None
        buffer = self._aircraft_buffers.get(obj_id)
        if buffer is None:
            return None
        return ground_speed_from_history(
            buffer.iter_reverse(), source.last_seen, source.latitude, source.longitude
        )

    def _ground_altitude_for(
        self, latitude: float | None, longitude: float | None
    ) -> float | None:
        """Elevation of the nearest carrier deck / static within range."""
        return nearest_ground_reference(
            latitude,
            longitude,
            chain(
                (
                    state.samples[-1][1:4]
                    for state in self._carrier_states.values()
                    if state.samples
                ),
                self._static_positions.values(),
            ),
        )

    def _runway_surface_at(self, sample: TrackSample) -> RunwaySurface | None:
        if (
            self._runway_surface_for is None
            or sample.latitude is None
            or sample.longitude is None
        ):
            return None
        return self._runway_surface_for(sample.latitude, sample.longitude)

    def _detection_config_for(self, obj_id: str) -> DetectionConfig:
        """The detection config for this aircraft's airframe.

        The name falls back to the last known identity like the landing row's
        ``airframe`` does: the removal-driven final pass runs after the parser
        has dropped the object, and judging that pass with the default
        ceiling would leave a C-130's provisional landing unconfirmed.
        """
        airframe = _identity(
            self._parser.objects.get(obj_id), self._object_meta.get(obj_id), "name"
        )
        cached = self._airframe_detection.get(obj_id)
        if cached is not None and cached[0] == airframe:
            return cached[1]
        config = self._detection_config.for_airframe(airframe)
        self._airframe_detection[obj_id] = (airframe, config)
        return config

    async def _maybe_detect_landing(
        self, obj_id: str, *, force_final: bool = False
    ) -> None:
        buffer = self._aircraft_buffers.get(obj_id)
        if buffer is None:
            return
        last = buffer.last()
        if last is None:
            return

        # --- detection gate (Issue #47) ------------------------------------
        # analyze_track re-scans and re-sorts the whole rolling buffer, so
        # running it on every update line made long recordings quadratic:
        # an aircraft cruising at altitude contributed a full O(n log n)
        # pass per update that could never find anything, because a
        # candidate touchdown requires an airborne -> on-deck transition.
        # Estimate WOW for the newest sample -- O(1), without copying the
        # buffer -- and only run the full pass when it just became on-deck
        # (fresh contact), when the aircraft still has provisional events to
        # finalize (bounce merging / two-phase confirmation, Issue #5), or
        # when forced. The ground reference is only needed when the sample
        # itself cannot answer the WOW question, so skip the haversine walk
        # otherwise.
        #
        # The gate has to ask the SAME question the full pass will ask, or it
        # answers for a surface the analysis does not use. Over a carrier that
        # surface is the deck, and Tacview's AGL is measured to the sea: an
        # aircraft on a 19.5 m deck reports 19.5 m AGL, the gate says "not on
        # deck", and the deck-aware pass behind it never runs. Deck-
        # referencing every sample and then never reaching the code that uses
        # it is how this shipped inert. The same goes for the airframe: a
        # KC-135 stands 3.75 m up on its wheels, so the gate has to use the
        # ceiling the full pass will use.
        detection = self._detection_config_for(obj_id)
        wow_now = gate_wow(
            last,
            self._gate_deck_altitude(last),
            lambda: self._ground_altitude_for(last.latitude, last.longitude),
            detection,
            lambda: self._runway_surface_at(last),
        )
        wow_before = self._last_wow.get(obj_id)
        self._last_wow[obj_id] = wow_now
        new_contact = wow_before is not True and wow_now is True
        if (
            not force_final
            and not new_contact
            and obj_id not in self._provisional_aircraft
        ):
            return

        # Full pass: snapshot only now, after the gate admitted this update.
        samples = buffer.snapshot()
        # The whole buffer is re-analysed with the current ground reference,
        # so always recompute it here even if the gate skipped it.
        ground_altitude = self._ground_altitude_for(last.latitude, last.longitude)

        events = analyze_track(
            samples,
            ground_altitude,
            self._carrier_states,
            config=detection,
            current_time=None if force_final else last.time,
            deck_altitude_for=self._deck_altitude_for,
            runway_surface_for=self._runway_surface_for,
        )
        if not events:
            self._settle_provisional_state(obj_id)
            return
        for landing in events:
            self._retain_landing(obj_id, landing)

        # Landing events are rare; commit pending ingest writes first so the
        # grading pipeline can open its own write transaction without
        # hitting SQLite's single-writer lock. Doing this only when there is
        # actually an event keeps the common case (every aircraft update,
        # dozens of times a second with several AI aircraft in the mission)
        # from forcing a synchronous disk commit each time.
        await self._flush(force=True)
        source = self._parser.objects.get(obj_id)
        for landing in events:
            # Key on the first ground contact, not the touchdown: the
            # touchdown is the *last* contact of a merged bounce sequence and
            # therefore walks forward as the live buffer grows and further
            # bounces are absorbed. Keying on it made every bounce look like
            # a brand-new landing (one bouncy arrival produced three rows)
            # and orphaned the earlier provisional rows at "provisional"
            # forever, because their key never came back to be popped.
            # Use the full-precision timestamp (not a rounded value): rounding
            # to 1 ms can split the provisional and final keys of the same
            # landing when floating-point representation differs by a hair,
            # defeating the two-phase correlation (Issue #30).
            key = (obj_id, landing.first_contact_time)
            context = LandingContext(
                flight_id=self._flight_id,
                acmi_object_id=obj_id,
                # 除去起因の検出 (force_final) では、パーサは既にオブジェクトを
                # 落としているので source が None になる。そこで素通しすると
                # pilot / airframe が NULL のまま着陸行に焼き付き、機体名を
                # 行に持たせた意味が消える --- しかも「ID が解放された直後」は
                # まさに別オブジェクトへの使い回しが起きる場面で、objects 行が
                # 当てにならない可能性が最も高い。直前まで保持していた identity
                # (_object_meta) を控えとして使う。
                pilot=_identity(source, self._object_meta.get(obj_id), "pilot"),
                airframe=_identity(source, self._object_meta.get(obj_id), "name"),
                event=landing,
                object_row_id=self._object_row_ids.get(obj_id),
                carrier_row_id=(
                    self._object_row_ids.get(landing.carrier_obj_id)
                    if landing.carrier_obj_id
                    else None
                ),
                source_id=self._source_id,
                flight_reference_time=self._parser.header.get("ReferenceTime"),
            )

            if not landing.finalized and not force_final:
                # Two-phase confirmation (Issue #5): report the touchdown
                # immediately as provisional; the final verdict arrives in a
                # later analysis pass once the dwell window has elapsed.
                if key in self._provisional_ids or key in self._reported_landings:
                    continue
                landing_id = await self._dispatch(context, provisional=True)
                if landing_id is not None:
                    self._provisional_ids[key] = landing_id
                    self._provisional_aircraft.add(obj_id)
                continue

            pending_id = self._provisional_ids.pop(key, None)
            if pending_id is not None:
                self._reported_landings.add(key)
                await self._finalize(pending_id, context)
                continue
            if key in self._reported_landings:
                continue
            self._reported_landings.add(key)
            await self._dispatch(context, provisional=False)

        self._settle_provisional_state(obj_id)

    def _settle_provisional_state(self, obj_id: str) -> None:
        """Stop re-running detection for ``obj_id`` once nothing is pending.

        The detection gate keeps the full pass alive for aircraft with
        provisional events; once every pending key has been finalized (or
        vanished), there is nothing left to re-classify until the next
        on-deck transition, so the aircraft can leave the gate again.
        """
        if obj_id not in self._provisional_aircraft:
            return
        if any(key[0] == obj_id for key in self._provisional_ids):
            return
        self._provisional_aircraft.discard(obj_id)

    async def _dispatch(self, context: LandingContext, *, provisional: bool) -> int | None:
        event = context.event
        logger.info(
            "landing detected (%s): obj=%s kind=%s outcome=%s t=%.2f",
            "provisional" if provisional else "final",
            context.acmi_object_id,
            event.kind,
            event.outcome,
            event.touchdown.time,
        )
        if self._landing_listener is None:
            return None
        try:
            return await self._landing_listener(context)
        except Exception:
            logger.exception("landing listener failed")
            return None

    async def _finalize(self, landing_id: int, context: LandingContext) -> None:
        event = context.event
        logger.info(
            "landing finalized: id=%d obj=%s kind=%s outcome=%s t=%.2f",
            landing_id,
            context.acmi_object_id,
            event.kind,
            event.outcome,
            event.touchdown.time,
        )
        if self._landing_finalize_listener is None:
            return
        try:
            await self._landing_finalize_listener(landing_id, context)
        except Exception:
            logger.exception("landing finalize listener failed")

    def record_aircraft_sample(self, obj_id: str, sample: TrackSample) -> None:
        """Public hook so tests/hosts can feed detection buffers directly."""
        buffer = self._aircraft_buffers.setdefault(
            obj_id, RollingTrackBuffer(self._sample_buffer_s)
        )
        sample = self._reject_impossible_position(obj_id, buffer, sample)
        buffer.append(sample)

    #: Above this implied speed since the previous position report the new
    #: position is physically impossible for a crewed aircraft and its
    #: coordinates are discarded (alt/AGL/speed/heading are kept). A corrupted
    #: recording (observed live: a TacView client capture whose lat/lon cycled
    #: across the whole map while altitude stayed coherent) otherwise wrecks
    #: every chart and grading built on the track. The rejected sample still
    #: becomes the next baseline, so a legitimate teleport (respawn) costs one
    #: rejected sample instead of poisoning the rest of the track.
    POSITION_JUMP_SPEED_MS = POSITION_JUMP_SPEED_MS

    def _reject_impossible_position(
        self, obj_id: str, buffer: RollingTrackBuffer, sample: TrackSample
    ) -> TrackSample:
        kept = reject_impossible_position(buffer.iter_reverse(), sample)
        if kept is not sample:
            logger.debug(
                "position jump rejected: obj=%s at t=%.2f", obj_id, sample.time
            )
        return kept

    def _build_track(
        self,
        flight_id: int,
        object_row_id: int,
        source: AcmiObject | None,
        mission_time: float,
    ) -> tuple[Any, ...] | None:
        """One raw track row, as a ``TRACK_COLUMNS`` tuple.

        The ORM ``Track`` instance was dropped for the bulk write path
        (Issue #47): samples arrive at tens of lines per second and the ORM
        unit-of-work bookkeeping per instance outweighed the SQL itself. The
        rows that do get written become column dicts for one executemany
        INSERT at flush time.
        """
        if not isinstance(source, AcmiObject):
            return None
        has_position = any(
            value is not None
            for value in (
                source.latitude,
                source.longitude,
                source.altitude,
                source.u,
                source.v,
            )
        )
        if not has_position:
            return None
        return (
            flight_id,
            object_row_id,
            mission_time,
            source.latitude,
            source.longitude,
            source.altitude,
            source.u,
            source.v,
            source.roll,
            source.pitch,
            source.yaw,
            source.heading,
            source.speed,
            source.on_ground,
            source.agl,
            source.aoa,
        )
