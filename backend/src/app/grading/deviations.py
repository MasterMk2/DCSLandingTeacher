"""Shared approach-segment deviation math (FR-3 / FR-4).

Given the cut-out final-approach segment and the touchdown point, computes
per-sample:

- ``distance_to_go``      : meters to the reference point along the course,
- ``glideslope_deviation``: meters above (+) / below (-) the ideal slope,
- ``centerline_deviation``: signed lateral offset, right of course (+).

Reference frames (Issue #3):

- Carrier with resolved geometry and the ship's own track: a frame that
  MOVES WITH THE DECK. At every sample time the ship is re-positioned from
  its track, the glideslope's end point (the target wire, a reference
  height above the deck) is placed on the angled deck, and the aircraft is
  expressed relative to that: course = ship heading + angled-deck offset,
  AGL = height above the deck. What an LSO and the FLOLS see.
- Carrier with geometry but no ship track (analyses built by hand): the
  same, frozen at the touchdown instant.
- A resolved runway: the glidepath intercept point on the runway -- where
  DCS's own ILS glidepath meets it when the seed knows that, else the
  default aiming point -- and the published heading. The reference line
  is anchored at a fixed point on the runway, not at wherever the aircraft
  happened to touch down; the land grader separately fits the path that was
  actually flown and reports its angle and its own intercept. Heights are
  measured from the runway's height at that point
  (:attr:`Runway.glidepath_origin_elevation_m`), not from the airfield's one
  elevation, which some sloping DCS strips miss by tens of metres.
- Nothing resolved: the legacy approximation, referenced to the touchdown
  point itself.

All positions are projected onto a local tangent plane via
:func:`app.detection.geometry.transform_to_frame`.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Any

from app.detection.detector import LandingEvent, TrackSample
from app.detection.geometry import (
    haversine_m,
    interpolate_position,
    offset_position,
    transform_to_frame,
)
from app.grading.carriers import FlolsGeometry
from app.runways.models import DEFAULT_AIMING_POINT_M, Runway

#: ``geometry["frame"]`` of a carrier analysis referenced to the moving deck.
#: Analyses without it were written before the deck was tracked: they sit in
#: a frame frozen at the touchdown instant (and, before 2026-09-26, on an
#: angled deck pointing the wrong way), so nothing that reads the pattern
#: relative to the ship can be computed from them.
MOVING_DECK_FRAME = "moving_deck"


def _optional_float(value: Any) -> float | None:
    return float(value) if value is not None else None


@dataclass
class DeviationSample:
    time: float
    distance_to_go: float
    glideslope_deviation: float | None
    centerline_deviation: float | None
    speed: float | None = None
    aoa: float | None = None
    agl: float | None = None
    #: Metres still to fly to the runway threshold; negative once the
    #: aircraft is over the runway. ``None`` when no runway is known, which
    #: is what tells the grader to fall back to an AGL-based cut-off.
    distance_to_threshold: float | None = None
    #: ``distance_to_go`` without the clamp at zero: negative once the
    #: aircraft is PAST the reference point. The clamped value is what the
    #: graders want (a distance), but it collapses everything beyond the
    #: aiming point onto one line -- which is exactly where the break and
    #: the upwind leg of an overhead pattern live, so a plan view of the
    #: pattern cannot be drawn from it. ``None`` on tracks recorded before
    #: this field existed.
    signed_distance_to_go: float | None = None
    #: ACMI ``Roll`` / ``Pitch`` in degrees, as recorded. ``None`` on tracks
    #: stored before they were carried through, and on sources that omit
    #: attitude. Evidence for the break: the bank actually flown, next to
    #: the load factor derived from the turn.
    roll: float | None = None
    pitch: float | None = None
    #: True heading in degrees (ACMI ``Yaw``; the flat-world heading only
    #: when the source omits it), as recorded. The attitude the 3D view
    #: draws needs it next to roll and pitch: the direction of the track is
    #: not the nose's, by the crab in a crosswind and by the ship's motion
    #: in a moving-deck frame. ``None`` on tracks stored before it was kept.
    heading: float | None = None
    #: Normal load factor (G) and ground-track turn rate (deg/s, right
    #: positive) derived from the track by :mod:`app.grading.kinematics`.
    #: Recomputed on every grade / re-grade, so a stored value always
    #: reflects the current derivation rather than the one in force when the
    #: row was first written.
    load_factor: float | None = None
    turn_rate_deg_s: float | None = None
    #: Angle of attack (deg) ESTIMATED from the track and the attitude by
    #: :mod:`app.grading.aoa` -- the velocity from the same fit as the load
    #: factor, turned into body axes with heading / pitch / roll. ``aoa``
    #: above is what the recording itself carried, which DCS servers never
    #: send; this is what the AOA judgement uses when ``aoa`` is missing.
    #: Recomputed on every grade / re-grade, like the load factor.
    aoa_est: float | None = None
    #: Position in an EARTH-FIXED copy of the frame (the moving-deck frame
    #: frozen at the touchdown instant), carrier samples only. The fields
    #: above follow the deck, which is right for everything measured against
    #: the ship and wrong for kinematics: a turning ship makes that frame
    #: rotate, and differentiating in it adds Coriolis terms to the G
    #: (~0.5 G per deg/s of ship turn at pattern speeds). ``None`` wherever
    #: the frame above is already earth-fixed (land, and every carrier track
    #: stored before the deck was tracked).
    fixed_along: float | None = None
    fixed_lateral: float | None = None

    def as_dict(self) -> dict:
        return {
            "time": round(self.time, 3),
            "distance_to_go": round(self.distance_to_go, 2),
            "glideslope_deviation": (
                round(self.glideslope_deviation, 2)
                if self.glideslope_deviation is not None
                else None
            ),
            "centerline_deviation": (
                round(self.centerline_deviation, 2)
                if self.centerline_deviation is not None
                else None
            ),
            "speed": self.speed,
            "aoa": self.aoa,
            "agl": round(self.agl, 2) if self.agl is not None else None,
            "distance_to_threshold": (
                round(self.distance_to_threshold, 2)
                if self.distance_to_threshold is not None
                else None
            ),
            "signed_distance_to_go": (
                round(self.signed_distance_to_go, 2)
                if self.signed_distance_to_go is not None
                else None
            ),
            "roll": round(self.roll, 2) if self.roll is not None else None,
            "pitch": round(self.pitch, 2) if self.pitch is not None else None,
            "heading": round(self.heading, 2) if self.heading is not None else None,
            "load_factor": (
                round(self.load_factor, 3) if self.load_factor is not None else None
            ),
            "turn_rate_deg_s": (
                round(self.turn_rate_deg_s, 2)
                if self.turn_rate_deg_s is not None
                else None
            ),
            "aoa_est": round(self.aoa_est, 2) if self.aoa_est is not None else None,
            "fixed_along": (
                round(self.fixed_along, 2) if self.fixed_along is not None else None
            ),
            "fixed_lateral": (
                round(self.fixed_lateral, 2) if self.fixed_lateral is not None else None
            ),
        }

    def glideslope_error_deg(self, reference_slope_deg: float) -> float | None:
        """Angular glidepath error, degrees (positive = above the slope).

        Deviation in metres is not comparable between samples: the same
        angular error is a much larger distance far out than close in, so
        grading absolute metres against fixed thresholds effectively judges
        a 1.5 km-out sample by ILS Cat III tolerances. Aviation references
        the slope angularly (PAPI, ILS), so graders do too.
        """
        if self.agl is None or self.distance_to_go <= 1.0:
            return None
        actual = math.degrees(math.atan2(self.agl, self.distance_to_go))
        return actual - reference_slope_deg


@dataclass
class ApproachAnalysis:
    """Deviations and state over the final approach, ready for graders."""

    kind: str                       # "carrier" | "land"
    outcome: str                    # "full_stop" | "touch_and_go" | "bolter"
    glideslope_deg: float
    course_deg: float
    touchdown_time: float
    touchdown_speed_ms: float | None
    touchdown_descent_rate_ms: float
    samples: list[DeviationSample] = field(default_factory=list)
    #: Per-carrier FLOLS geometry used for this analysis (Issue #3).
    #: ``None`` means the legacy touchdown-referenced approximation.
    geometry: dict[str, Any] | None = None
    #: 進入パターン ("overhead" | "straight_in" | "unknown")。採点側が
    #: オーバーヘッド固有の項目を出すかどうかの判断に使う。
    approach_pattern: str = "unknown"
    #: 機体名 (ACMI の Name)。接地降下率の許容幅は機体クラスで大きく違う
    #: ので、採点にはこれが要る。再採点でも同じ判断ができるよう、
    #: :meth:`as_dict` で approach_track に一緒に保存する。
    airframe: str | None = None
    #: Crosswind crab angle (touchdown heading - the ground track actually
    #: flown on the stabilized final) in degrees for land landings, or
    #: ``None`` when it cannot be derived (Issue #26). Reported for the UI
    #: as evidence only -- nothing scores it.
    crosswind_crab_deg: float | None = None

    def window(self, seconds_before_touchdown: float) -> list[DeviationSample]:
        """Samples strictly before touchdown within the given lookback.

        The touchdown sample itself (distance-to-go == 0, deviation == 0 by
        construction) is excluded so it does not dilute the at-the-ramp
        evaluation.
        """
        limit = self.touchdown_time - seconds_before_touchdown
        return [
            s for s in self.samples if limit <= s.time < self.touchdown_time
        ]

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "outcome": self.outcome,
            "glideslope_deg": self.glideslope_deg,
            "course_deg": round(self.course_deg, 2),
            "touchdown_time": self.touchdown_time,
            "touchdown_speed_ms": self.touchdown_speed_ms,
            "touchdown_descent_rate_ms": round(self.touchdown_descent_rate_ms, 3),
            "geometry": self.geometry,
            "approach_pattern": self.approach_pattern,
            "airframe": self.airframe,
            "crosswind_crab_deg": self.crosswind_crab_deg,
            "samples": [s.as_dict() for s in self.samples],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "ApproachAnalysis":
        """Rebuild an analysis from :meth:`as_dict` output (re-grading).

        Validates the stored JSON up front (Issue #44) so a corrupt
        ``approach_track`` fails with a clear error instead of an opaque
        ``TypeError`` deep in the grader.

        Every field :class:`DeviationSample` stores has to be rebuilt here.
        ``distance_to_threshold`` in particular is what tells the grader it
        may score the glidepath against the runway aiming point; dropping it
        silently demotes every re-grade to the touchdown-referenced
        approximation, and the only symptom is slightly different scores.
        """
        if not isinstance(data, dict):
            raise ValueError("approach_track must be an object")
        raw_samples = data.get("samples")
        if not isinstance(raw_samples, list):
            raise ValueError("approach_track.samples must be a list")
        samples: list[DeviationSample] = []
        for index, row in enumerate(raw_samples):
            if not isinstance(row, dict):
                raise ValueError(f"approach_track.samples[{index}] must be an object")
            try:
                samples.append(
                    DeviationSample(
                        time=float(row["time"]),
                        distance_to_go=float(row["distance_to_go"]),
                        glideslope_deviation=(
                            float(row["glideslope_deviation"])
                            if row.get("glideslope_deviation") is not None
                            else None
                        ),
                        centerline_deviation=(
                            float(row["centerline_deviation"])
                            if row.get("centerline_deviation") is not None
                            else None
                        ),
                        speed=row.get("speed"),
                        aoa=row.get("aoa"),
                        agl=row.get("agl"),
                        distance_to_threshold=(
                            float(row["distance_to_threshold"])
                            if row.get("distance_to_threshold") is not None
                            else None
                        ),
                        signed_distance_to_go=(
                            float(row["signed_distance_to_go"])
                            if row.get("signed_distance_to_go") is not None
                            else None
                        ),
                        roll=_optional_float(row.get("roll")),
                        pitch=_optional_float(row.get("pitch")),
                        heading=_optional_float(row.get("heading")),
                        load_factor=_optional_float(row.get("load_factor")),
                        turn_rate_deg_s=_optional_float(row.get("turn_rate_deg_s")),
                        aoa_est=_optional_float(row.get("aoa_est")),
                        fixed_along=_optional_float(row.get("fixed_along")),
                        fixed_lateral=_optional_float(row.get("fixed_lateral")),
                    )
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"approach_track.samples[{index}] invalid: {exc}"
                ) from exc
        try:
            return cls(
                kind=data["kind"],
                outcome=data["outcome"],
                glideslope_deg=float(data["glideslope_deg"]),
                course_deg=float(data.get("course_deg", 0.0)),
                touchdown_time=float(data["touchdown_time"]),
                touchdown_speed_ms=(
                    float(data["touchdown_speed_ms"])
                    if data.get("touchdown_speed_ms") is not None
                    else None
                ),
                touchdown_descent_rate_ms=float(data.get("touchdown_descent_rate_ms", 0.0)),
                geometry=data.get("geometry"),
                approach_pattern=data.get("approach_pattern") or "unknown",
                airframe=data.get("airframe"),
                crosswind_crab_deg=data.get("crosswind_crab_deg"),
                samples=samples,
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"approach_track missing/invalid field: {exc}") from exc


#: Final stabilized segment (seconds before touchdown) used to estimate the
#: runway/landing course for land landings. A long two-point bearing across
#: the whole captured approach picks up the turn onto final; the last ~12 s
#: are assumed stabilized on a straight final whose ground track equals the
#: runway heading.
STABILIZED_FINAL_S = 12.0

#: Largest heading-minus-track difference still explainable as a crosswind
#: crab. A 30 deg crab on a 140 kt final already needs ~70 kt of direct
#: crosswind; beyond this the stabilized-final window is far more likely to
#: still be inside the turn onto final than to be a real crab, so the course
#: estimate falls back to the touchdown heading.
MAX_PLAUSIBLE_CRAB_DEG = 40.0

#: Minimum straight-line displacement over the stabilized-final window for its
#: two-point bearing to be a measurement rather than noise. Measured against
#: the recorded landings: real finals cover >= 478 m in 12 s, while hovering /
#: near-stopped cases cover <= 141 m and yield bearings up to 36 deg off.
MIN_TRACK_DISPLACEMENT_M = 300.0

#: Largest disagreement between the first and second halves of the window
#: still consistent with a straight final. Beyond this the window is inside a
#: turn, and a chord across a turn is not the runway course.
MAX_TRACK_CURVATURE_DEG = 8.0


def _position_bearing(
    lat0: float, lon0: float, lat1: float, lon1: float
) -> float | None:
    if (lat0, lon0) == (lat1, lon1):
        return None
    dx = math.radians(lon1 - lon0) * math.cos(math.radians((lat0 + lat1) / 2))
    dy = math.radians(lat1 - lat0)
    return math.degrees(math.atan2(dx, dy)) % 360.0


def _stabilized_track_course(
    samples: list[TrackSample],
    window_s: float = STABILIZED_FINAL_S,
    touchdown_time: float | None = None,
) -> float | None:
    """Ground-track bearing over the final ``window_s`` of the approach.

    The stabilized final is a straight line whose track equals the runway
    course; using it avoids both the turn-onto-final curvature and the
    crosswind crab angle that would contaminate a heading-based estimate.

    Returns ``None`` -- meaning "no usable estimate", so callers fall back to
    the touchdown heading -- unless the window really looks like a stabilized
    final. Two guards, both from measurements against the recorded landings:

    * The aircraft must have covered :data:`MIN_TRACK_DISPLACEMENT_M`. A
      two-point bearing over a few metres is quantization noise, and ACMI
      repeats the last position verbatim on partial updates. Replaying this
      function over the stored tracks separates cleanly: every real final
      moved >= 478 m through the window, while every helicopter/near-stopped
      case moved <= 141 m and produced bearings up to 36 deg off the runway.
    * The two halves of the window must agree. A tight circuit whose rollout
      is inside the window (a helicopter, a short-field overhead) is still
      turning, and a chord across a turn is not the runway course -- which is
      the whole reason the earlier whole-approach bearing was abandoned.
    """
    pts = [
        (s.latitude, s.longitude, s.time)
        for s in samples
        if s.latitude is not None
        and s.longitude is not None
        and (touchdown_time is None or s.time <= touchdown_time)
    ]
    if len(pts) < 2:
        return None
    t_last = pts[-1][2]
    t_cut = t_last - window_s
    seg = [p for p in pts if p[2] >= t_cut]
    if len(seg) < 2:
        # Not enough data inside the window; fall back to the whole segment.
        seg = pts
    lat0, lon0, _ = seg[0]
    lat1, lon1, _ = seg[-1]
    if haversine_m(lat0, lon0, lat1, lon1) < MIN_TRACK_DISPLACEMENT_M:
        return None
    course = _position_bearing(lat0, lon0, lat1, lon1)
    if course is None:
        return None
    if len(seg) >= 4:
        mid = len(seg) // 2
        first = _position_bearing(lat0, lon0, seg[mid][0], seg[mid][1])
        second = _position_bearing(seg[mid][0], seg[mid][1], lat1, lon1)
        if (
            first is not None
            and second is not None
            and abs(_angular_diff(second, first)) > MAX_TRACK_CURVATURE_DEG
        ):
            return None
    return course


def _angular_diff(a: float, b: float) -> float:
    """Signed smallest difference a - b in degrees, in (-180, 180]."""
    return (a - b + 180.0) % 360.0 - 180.0


def estimate_course_deg(
    samples: list[TrackSample],
    touchdown_heading: float | None,
    kind: str = "carrier",
    touchdown_time: float | None = None,
    stabilized_track: float | None = None,
) -> float:
    """Estimate the landing course when nothing published one.

    Only reached when neither per-carrier FLOLS geometry nor a resolved runway
    supplied a course; with a resolved runway the runway heading is used
    directly and nothing has to be estimated. Whatever this returns becomes
    the axis of the runway frame, so an error here appears as lateral
    deviation that grows with distance from the touchdown point.

    ``stabilized_track`` lets a caller that already walked the stabilized-final
    ground track hand it in instead of paying a second walk (Issue #47).

    Land: the ground track over the stabilized final
    (:data:`STABILIZED_FINAL_S`), not the heading. On a final flown down the
    centerline the track *is* the runway course, while the heading is offset
    by the crosswind crab angle -- and using a crabbed heading as the axis
    reports an aircraft that was tracking the centerline exactly as ~500 m off
    it a kilometre out (Issue #26). The whole-approach two-point bearing this
    replaces was abandoned because it picked up the turn onto final, but that
    was measured over the entire captured approach, which has since grown from
    60 s / 2 nm to 300 s / 8 nm; a 12 s window sits after rollout for any
    normal pattern.

    Carrier: the touchdown heading, because the aircraft de-crabs and aligns
    with the angled deck at the ramp, so heading reads the deck course even
    through a turn onto final.
    """
    if kind == "land":
        track = (
            stabilized_track
            if stabilized_track is not None
            else _stabilized_track_course(samples, touchdown_time=touchdown_time)
        )
        if track is not None:
            if (
                touchdown_heading is None
                or abs(_angular_diff(touchdown_heading, track))
                <= MAX_PLAUSIBLE_CRAB_DEG
            ):
                return track
            # Too far from the heading to be a crab: the window is probably
            # still inside the turn onto final (a tight pattern, a helicopter
            # circling to land). Fall through to the heading, which cannot be
            # contaminated by the turn.
    if touchdown_heading is not None:
        return touchdown_heading
    points = [
        (s.latitude, s.longitude)
        for s in samples
        if s.latitude is not None and s.longitude is not None
    ]
    if len(points) >= 2:
        # Use the first and last points of the inbound segment.
        lat0, lon0 = points[0]
        lat1, lon1 = points[-1]
        if (lat0, lon0) != (lat1, lon1):
            dx = math.radians(lon1 - lon0) * math.cos(math.radians((lat0 + lat1) / 2))
            dy = math.radians(lat1 - lat0)
            return math.degrees(math.atan2(dx, dy)) % 360.0
    return 0.0


@dataclass(frozen=True)
class ShipPose:
    """Where the ship was, and which way it pointed, at one instant."""

    latitude: float
    longitude: float
    altitude: float
    heading_deg: float


def ship_pose_at(
    track: list[tuple[float, float, float, float, float, float]], time: float
) -> ShipPose | None:
    """Interpolate a :class:`~app.detection.detector.CarrierState` track.

    Heading is interpolated along the shorter way round, not stepped: a ship
    turning 1 deg/s between 0.5 s updates would otherwise swing the whole
    frame by half a degree at every sample, which is 20 m at 2.5 km.
    """
    if not track:
        return None
    position = interpolate_position(track, time)
    if position is None:
        return None
    index = bisect_right(track, time, key=lambda row: row[0])
    if index <= 0:
        altitude, heading = track[0][3], track[0][4]
    elif index >= len(track):
        altitude, heading = track[-1][3], track[-1][4]
    else:
        t0, _, _, alt0, hdg0, _ = track[index - 1]
        t1, _, _, alt1, hdg1, _ = track[index]
        frac = (time - t0) / (t1 - t0) if t1 > t0 else 0.0
        altitude = alt0 + (alt1 - alt0) * frac
        heading = (hdg0 + _angular_diff(hdg1, hdg0) * frac) % 360.0
    return ShipPose(position[0], position[1], altitude, heading)


def glideslope_end(
    pose: ShipPose, geometry: FlolsGeometry
) -> tuple[float, float, float]:
    """``(lat, lon, course_deg)`` of the glideslope's end point on this deck.

    The ramp (stern end of the landing area) is placed from the ship's
    position and heading, then the target wire ``touchdown_target_m`` further
    along the landing course.
    """
    course = (pose.heading_deg + geometry.landing_course_offset_deg) % 360.0
    ramp_lat, ramp_lon = offset_position(
        pose.latitude,
        pose.longitude,
        pose.heading_deg,
        geometry.ramp_along_m,
        geometry.ramp_lateral_m,
    )
    end_lat, end_lon = offset_position(
        ramp_lat, ramp_lon, course, geometry.touchdown_target_m, 0.0
    )
    return end_lat, end_lon, course


def _ship_motion(
    track: list[tuple[float, float, float, float, float, float]],
) -> tuple[float | None, float]:
    """Mean ground speed (m/s) and total heading change (deg) of the ship.

    Reported with the analysis so a reader can see the deck was steady: the
    Case I pattern is flown relative to a ship steaming a constant course,
    and one that turned under it is a different exercise.
    """
    if len(track) < 2:
        return None, 0.0
    distance = sum(
        haversine_m(a[1], a[2], b[1], b[2]) for a, b in zip(track, track[1:])
    )
    span = track[-1][0] - track[0][0]
    turned = sum(_angular_diff(b[4], a[4]) for a, b in zip(track, track[1:]))
    return (distance / span if span > 0 else None), turned


def _moving_deck_analysis(
    event: LandingEvent,
    geometry: FlolsGeometry,
    airframe: str | None,
) -> ApproachAnalysis:
    """Deviations against a deck that moves under the approach.

    Each sample is placed relative to where the glideslope's end point was
    AT THAT SAMPLE'S TIME. Freezing the deck at the touchdown instant -- what
    this did until 2026-09-26 -- is harmless for the last second and wrong
    for everything before it: a ship making 15 m/s is 45 m further on 3 s
    before the trap, which reads 2.8 m "low" on a 3.5 deg ball, and 2 km on
    by the time of the break.

    The height is always altitude minus the deck: Tacview's own AGL is
    measured to the sea and reads ~20 m on the flight deck.
    """
    touchdown = event.touchdown
    track = event.carrier_track
    tan_slope = math.tan(math.radians(geometry.glideslope_deg))

    at_touchdown = ship_pose_at(track, touchdown.time)
    assert at_touchdown is not None  # caller checked the track is non-empty
    fixed_lat, fixed_lon, fixed_course = glideslope_end(at_touchdown, geometry)
    ship_speed, ship_turn = _ship_motion(track)

    payload = geometry.as_dict()
    payload.update(
        {
            "frame": MOVING_DECK_FRAME,
            "ship_heading_deg": round(at_touchdown.heading_deg, 2),
            "ship_altitude_m": round(at_touchdown.altitude, 2),
            "ship_speed_ms": round(ship_speed, 2) if ship_speed is not None else None,
            "ship_heading_change_deg": round(ship_turn, 1),
        }
    )
    analysis = ApproachAnalysis(
        kind=event.kind,
        outcome=event.outcome,
        glideslope_deg=geometry.glideslope_deg,
        course_deg=fixed_course,
        touchdown_time=touchdown.time,
        touchdown_speed_ms=touchdown.speed,
        touchdown_descent_rate_ms=touchdown.descent_rate_ms,
        geometry=payload,
        approach_pattern=event.approach_pattern,
        airframe=airframe,
    )
    for sample in event.approach:
        if sample.latitude is None or sample.longitude is None:
            continue
        pose = ship_pose_at(track, sample.time)
        if pose is None:
            continue
        end_lat, end_lon, course = glideslope_end(pose, geometry)
        along, lateral = transform_to_frame(
            sample.latitude, sample.longitude, end_lat, end_lon, course
        )
        fixed_along, fixed_lateral = transform_to_frame(
            sample.latitude, sample.longitude, fixed_lat, fixed_lon, fixed_course
        )
        agl = (
            sample.altitude - (pose.altitude + geometry.deck_altitude_m)
            if sample.altitude is not None
            else None
        )
        distance_to_go = max(0.0, -along)
        gs_dev = (
            agl - geometry.reference_height_m - distance_to_go * tan_slope
            if agl is not None
            else None
        )
        analysis.samples.append(
            DeviationSample(
                time=sample.time,
                distance_to_go=distance_to_go,
                glideslope_deviation=gs_dev,
                centerline_deviation=lateral,
                speed=sample.speed,
                aoa=sample.aoa,
                agl=agl,
                # The ramp is the landing area's threshold.
                distance_to_threshold=-along - geometry.touchdown_target_m,
                signed_distance_to_go=-along,
                roll=sample.roll,
                pitch=sample.pitch,
                heading=sample.heading,
                fixed_along=fixed_along,
                fixed_lateral=fixed_lateral,
            )
        )
    return analysis


def build_approach_analysis(
    event: LandingEvent,
    glideslope_deg: float,
    ground_altitude_m: float | None = None,
    geometry: FlolsGeometry | None = None,
    runway: Runway | None = None,
    aiming_point_m: float = DEFAULT_AIMING_POINT_M,
    airframe: str | None = None,
) -> ApproachAnalysis:
    """Compute the deviation time series for one detected landing event.

    With ``geometry`` (Issue #3) and the ship's track on the event, the
    deviations are referenced to the moving deck
    (:func:`_moving_deck_analysis`). With ``geometry`` alone the same frame
    is frozen at the touchdown instant: origin at the glideslope's end on the
    deck, course = ship heading plus the angled-deck offset, AGL against the
    deck, slope from the geometry.

    With ``runway`` (land landings) the origin is the runway's *glidepath
    intercept point* -- where DCS's ILS glidepath meets the runway when the
    seed carries it (:attr:`Runway.glidepath_intercept_m`), else
    ``aiming_point_m`` past the threshold -- and the course is the published
    runway heading. Two things matter here. Anchoring at the touchdown point
    instead would make the reference line move with however long the pilot
    floats in the flare, which reads as a systematic "low" bias on every
    correctly flown approach (a 600 m float alone shifts the whole approach
    down by 600 m * tan 3 deg = 31 m). And anchoring at a point DCS does not
    use reads as a constant offset on every approach flown down the game's
    own ILS: DCS sites its glideslopes a median 228 m past the threshold, so
    the 300 m default alone showed such an approach 4 m "low" the whole way
    in (72 m * tan 3 deg), which is a 0.75 deg error at the threshold.

    Without either, the legacy approximation applies: everything is
    referenced to the touchdown point and a course estimated from it.
    """
    touchdown = event.touchdown
    if geometry is not None and event.kind == "carrier" and event.carrier_track:
        return _moving_deck_analysis(event, geometry, airframe)

    threshold_along: float | None = None
    # Walk the stabilized-final ground track once for land landings (Issue
    # #47): the course estimate below and the crosswind-crab readout both
    # need it, and it used to be computed twice per landing.
    stabilized_track: float | None = None
    if event.kind == "land":
        stabilized_track = _stabilized_track_course(
            event.approach, touchdown_time=touchdown.time
        )
    # Over a deck, Tacview's AGL is height above the SEA (~20 m standing on
    # a Nimitz), so it is never "height above the landing surface" there.
    trust_sample_agl = not (touchdown.surface_is_deck or geometry is not None)
    reference_height = 0.0

    if geometry is not None and event.carrier_latitude is not None:
        pose = ShipPose(
            event.carrier_latitude,
            event.carrier_longitude,
            event.carrier_altitude_m or 0.0,
            event.carrier_heading_deg or 0.0,
        )
        ref_lat, ref_lon, course = glideslope_end(pose, geometry)
        deck_elevation: float | None = pose.altitude + geometry.deck_altitude_m
        slope_deg = geometry.glideslope_deg
        geometry_payload = geometry.as_dict()
        reference_height = geometry.reference_height_m
        threshold_along = geometry.touchdown_target_m
    elif runway is not None:
        course = runway.heading_deg
        origin_m = runway.glidepath_origin_m(aiming_point_m)
        ref_lat, ref_lon = runway.aiming_point(origin_m)
        # The reference line starts ON the runway at the origin, so heights
        # are measured from the runway's height there: the ILS antenna's
        # ground where it shows the strip sloping away from the field
        # elevation. The airfield's single elevation misses sloping strips by
        # up to 30 m, which moved every height on those approaches -- the
        # 50 ft window floor, the 1000 ft gate, the fitted line's aim point
        # and threshold crossing height -- by as much.
        deck_elevation = runway.glidepath_origin_elevation_m
        slope_deg = glideslope_deg
        geometry_payload = {
            "kind": "runway",
            # Metres from the threshold to the origin, whatever decided it;
            # the plan / 3D views place the runway from this.
            "aiming_point_m": origin_m,
            "aiming_point_source": runway.glidepath_source,
            # The height every sample's ``agl`` is measured from. A re-grade
            # needs it to move stored heights onto a corrected seed.
            "aiming_point_elevation_m": round(deck_elevation, 2),
            **runway.as_dict(),
        }
        # The threshold sits ``origin_m`` short of the origin, so a sample's
        # distance-to-threshold is its distance-to-go minus that.
        threshold_along = origin_m
    else:
        course = estimate_course_deg(
            event.approach,
            touchdown.heading,
            kind=event.kind,
            touchdown_time=touchdown.time,
            stabilized_track=stabilized_track,
        )
        ref_lat, ref_lon = touchdown.latitude, touchdown.longitude
        deck_elevation = (
            ground_altitude_m if ground_altitude_m is not None else touchdown.ground_altitude_m
        )
        slope_deg = glideslope_deg
        geometry_payload = None

    crosswind_crab_deg: float | None = None
    if event.kind == "land" and touchdown.heading is not None:
        # Measured against the ground track actually flown on the stabilized
        # final rather than against ``course``: ``course`` is normally the
        # published runway heading, and heading-minus-track is the crab angle
        # regardless of where the course came from. UI evidence only --
        # nothing scores it (Issue #26).
        #
        # Stays None when the track is unavailable. Falling back to ``course``
        # would report a measured 0.0 deg for a hovering helicopter, because
        # with no runway ``course`` is the touchdown heading itself.
        if stabilized_track is not None:
            crosswind_crab_deg = _angular_diff(touchdown.heading, stabilized_track)

    analysis = ApproachAnalysis(
        kind=event.kind,
        outcome=event.outcome,
        glideslope_deg=slope_deg,
        course_deg=course,
        touchdown_time=touchdown.time,
        touchdown_speed_ms=touchdown.speed,
        touchdown_descent_rate_ms=touchdown.descent_rate_ms,
        geometry=geometry_payload,
        approach_pattern=event.approach_pattern,
        airframe=airframe,
        crosswind_crab_deg=crosswind_crab_deg,
    )

    tan_slope = math.tan(math.radians(slope_deg))
    for sample in event.approach:
        if sample.latitude is None or sample.longitude is None:
            continue
        along, lateral = transform_to_frame(
            sample.latitude, sample.longitude, ref_lat, ref_lon, course
        )
        distance_to_go = max(0.0, -along)
        distance_to_threshold = (
            -along - threshold_along if threshold_along is not None else None
        )

        agl: float | None
        if runway is not None and sample.altitude is not None:
            # Height above the *runway* at the glidepath origin, not above
            # whatever terrain happens to be under the aircraft: DCS's own
            # AGL follows the ground, so over a valley or a ridge on final it
            # does not describe the aircraft's position relative to the
            # landing surface at all.
            agl = sample.altitude - deck_elevation
        elif trust_sample_agl and sample.agl is not None:
            agl = sample.agl
        elif sample.altitude is not None and deck_elevation is not None:
            agl = sample.altitude - deck_elevation
        else:
            agl = None

        gs_dev = (
            agl - reference_height - (distance_to_go * tan_slope)
            if agl is not None
            else None
        )
        analysis.samples.append(
            DeviationSample(
                time=sample.time,
                distance_to_go=distance_to_go,
                glideslope_deviation=gs_dev,
                centerline_deviation=lateral,
                speed=sample.speed,
                aoa=sample.aoa,
                agl=agl,
                distance_to_threshold=distance_to_threshold,
                signed_distance_to_go=-along,
                roll=sample.roll,
                pitch=sample.pitch,
                heading=sample.heading,
            )
        )
    return analysis


def reanchor_runway_reference(
    analysis: ApproachAnalysis,
    runway: Runway,
    aiming_point_m: float = DEFAULT_AIMING_POINT_M,
) -> bool:
    """Move a stored runway analysis onto the runway's current glidepath origin.

    A re-grade reads the deviations back from the stored approach track, so a
    seed that gained (or corrected) its ILS intercept would otherwise never
    reach the rows graded before it. ``distance_to_threshold`` is stored per
    sample and does not depend on the origin, so every origin-relative field
    can be rebuilt from it: the signed and the clamped distance-to-go, and the
    deviation against the reference slope.

    The heights move the same way. Each sample's ``agl`` is its altitude less
    the height stored as ``aiming_point_elevation_m`` -- or, on rows written
    before that key, less the field's ``elevation_m`` they stored -- so moving
    them onto the runway's current origin height is one constant shift, with
    no altitude needed.

    Only applies when ``runway`` is the same landing direction the analysis
    was built against; a different resolution means the stored threshold
    distances are in another frame and nothing here can be trusted. Returns
    whether anything changed.
    """
    geometry = analysis.geometry
    if not geometry or geometry.get("kind") != "runway":
        return False
    if geometry.get("airbase") != runway.airbase or geometry.get("name") != runway.name:
        return False
    # What the stored heights were measured from: read before the runway's
    # fields in ``geometry`` are refreshed below. Compared rounded, as stored,
    # so a second pass finds nothing to move.
    measured_from = geometry.get("aiming_point_elevation_m", geometry.get("elevation_m"))
    elevation = round(runway.glidepath_origin_elevation_m, 2)
    height_shift = 0.0
    if measured_from is not None and abs(float(measured_from) - elevation) >= 0.005:
        height_shift = float(measured_from) - elevation
    origin_m = runway.glidepath_origin_m(aiming_point_m)
    stored = geometry.get("aiming_point_m")
    origin_moved = stored is None or abs(float(stored) - origin_m) > 1e-6
    changed = False
    if origin_moved or height_shift:
        tan_slope = math.tan(math.radians(analysis.glideslope_deg))
        for sample in analysis.samples:
            moved = False
            if origin_moved and sample.distance_to_threshold is not None:
                signed = sample.distance_to_threshold + origin_m
                sample.signed_distance_to_go = signed
                sample.distance_to_go = max(0.0, signed)
                moved = True
            if sample.agl is not None and (moved or height_shift):
                sample.agl += height_shift
                sample.glideslope_deviation = sample.agl - sample.distance_to_go * tan_slope
        changed = True
    if origin_moved:
        geometry["aiming_point_m"] = origin_m
    if geometry.get("aiming_point_elevation_m") != elevation:
        geometry["aiming_point_elevation_m"] = elevation
        changed = True
    if geometry.get("aiming_point_source") != runway.glidepath_source:
        geometry["aiming_point_source"] = runway.glidepath_source
        changed = True
    # The seed's own values behind the two anchors, as a fresh build stores them.
    current = runway.as_dict()
    for key in ("glidepath_intercept_m", "elevation_m", "tdz_elevation_m"):
        if key in current:
            if geometry.get(key) != current[key]:
                geometry[key] = current[key]
                changed = True
        elif key in geometry:
            del geometry[key]
            changed = True
    return changed
