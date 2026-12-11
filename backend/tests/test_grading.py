"""Tests for the grading engine: shared deviations, land grader, LSO grader."""

from __future__ import annotations

import math
import re

import pytest

from app.detection.detector import TrackSample, analyze_track
from app.grading.config import load_grading_config
from app.grading.deviations import (
    ApproachAnalysis,
    build_approach_analysis,
    estimate_course_deg,
)
from app.grading.land_grader import grade_land_landing
from app.grading.lso_grader import grade_carrier_approach
from app.pipeline import LandingPipeline
from tests.conftest import GRADING_YAML
from tests.helpers import (
    DECK_ALTITUDE_M,
    LAT0,
    LON0,
    make_approach_samples,
    make_carrier_state,
)

CONFIG = load_grading_config(GRADING_YAML)


def _carrier_event(gs_offset_m: float = 0.0, **kwargs):
    samples = make_approach_samples(gs_offset_m=gs_offset_m, **kwargs)
    carriers = {"C1": make_carrier_state()}
    events = analyze_track(samples, DECK_ALTITUDE_M, carriers)
    assert len(events) == 1
    return events[0]


def _land_event(**kwargs):
    samples = make_approach_samples(
        glideslope_deg=3.0,
        approach_speed_ms=30.0,
        touchdown_speed_ms=None,
        **kwargs,
    )
    events = analyze_track(samples, DECK_ALTITUDE_M, carriers={})
    assert len(events) == 1
    return events[0]


# ---------------------------------------------------------------------------
# Shared deviation math
# ---------------------------------------------------------------------------


def test_deviation_series_ideal_approach() -> None:
    event = _carrier_event()
    analysis = build_approach_analysis(event, CONFIG.carrier_glideslope_deg)

    assert analysis.kind == "carrier"
    assert analysis.course_deg == pytest.approx(0.0, abs=1.0)
    assert len(analysis.samples) == len(event.approach)

    inbound = [s for s in analysis.samples if s.time < -10]
    for sample in inbound:
        assert sample.glideslope_deviation == pytest.approx(0.0, abs=1.5)
        assert sample.centerline_deviation == pytest.approx(0.0, abs=1.0)
        assert sample.distance_to_go > 500.0


def test_window_excludes_touchdown_sample() -> None:
    event = _carrier_event()
    analysis = build_approach_analysis(event, 3.5)
    window = analysis.window(3.0)
    assert window
    assert all(s.time < analysis.touchdown_time for s in window)


def test_estimate_course_deg_prefers_touchdown_heading_over_curved_track() -> None:
    """A continuous turn onto final (overhead break / tactical initial, the
    normal way fighters land in DCS) makes a two-point position bearing
    over the whole captured approach an unreliable course estimate: it
    cuts across the turn instead of reading the runway heading. The
    aircraft's own heading at touchdown must win whenever ACMI supplied
    it (Issue: production landings showed 160-1200m "centerline
    deviation" while touchdown itself was only ~20-30m off centerline --
    a systematic angular bias from this exact 2-point method)."""
    # Quarter-circle-ish turn: well clear of a straight line from the first
    # to the last point.
    samples = [
        TrackSample(time=0.0, latitude=0.0, longitude=0.0),
        TrackSample(time=10.0, latitude=0.01, longitude=0.01),
        TrackSample(time=20.0, latitude=0.02, longitude=0.005),
    ]
    position_bearing = estimate_course_deg(samples, None)
    # Default kind is "carrier": touchdown heading still wins (de-crabbed at
    # the angled deck).
    assert estimate_course_deg(samples, 330.0) == pytest.approx(330.0)
    # Sanity check the scenario is meaningful: the position-only fallback
    # really does disagree substantially with the touchdown heading.
    angular_diff = abs(((330.0 - position_bearing + 180) % 360) - 180)
    assert angular_diff > 30


def test_estimate_course_deg_land_uses_stabilized_track_not_heading() -> None:
    """Issue #26: a land crosswind approach crabs the heading away from the
    runway course. The runway course equals the ground *track* on the
    stabilized final, so a landed course must follow the track (here ~000,
    straight north), not the crabbed touchdown heading (030)."""
    # Straight-in final due north; positions share a longitude.
    samples = [
        TrackSample(time=0.0, latitude=34.990, longitude=140.0),
        TrackSample(time=10.0, latitude=34.995, longitude=140.0),
        TrackSample(time=20.0, latitude=35.000, longitude=140.0),
    ]
    assert estimate_course_deg(samples, 30.0, kind="land") == pytest.approx(0.0, abs=0.5)
    # Without a track (no positions) the heading is the last-resort fallback.
    empty = [TrackSample(time=0.0, latitude=None, longitude=None)]
    assert estimate_course_deg(empty, 30.0, kind="land") == pytest.approx(30.0)


def test_land_course_avoids_crosswind_crab_bias() -> None:
    """End-to-end: a crabbed land approach grades with an unbiased centerline
    and reports the crosswind crab angle for the UI (Issue #26)."""
    samples = make_approach_samples(
        glideslope_deg=3.0,
        approach_speed_ms=30.0,
        touchdown_speed_ms=None,
    )
    # Crab the heading 30 deg while the ground track stays straight down the
    # runway centerline (course 0).
    for s in samples:
        s.heading = 30.0
    events = analyze_track(samples, DECK_ALTITUDE_M, carriers={})
    assert len(events) == 1
    event = events[0]
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)

    assert analysis.kind == "land"
    # Course follows the runway track, not the crabbed heading.
    assert analysis.course_deg == pytest.approx(0.0, abs=1.0)
    assert analysis.crosswind_crab_deg == pytest.approx(30.0, abs=1.0)

    result = grade_land_landing(analysis, CONFIG)
    # The crab must not leak into the centerline component.
    centerline = next(c for c in result.components if c.name == "centerline")
    assert centerline.evidence["max_abs_deviation_m"] == pytest.approx(0.0, abs=1.0)
    assert result.metrics["crosswind_crab_deg"] == pytest.approx(30.0, abs=1.0)


# ---------------------------------------------------------------------------
# Land grader (FR-4)
# ---------------------------------------------------------------------------


def test_land_grader_smooth_landing_scores_high() -> None:
    event = _land_event(pre_touchdown_descent_ms=1.2)
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)
    result = grade_land_landing(analysis, CONFIG)

    assert result.grade in ("A", "B")
    assert result.score >= 78
    assert result.comment
    evidence = {c.name: c.evidence for c in result.components}
    assert evidence["descent_rate"]["touchdown_descent_rate_fpm"] < 250


def test_land_grader_hard_landing_scores_low() -> None:
    event = _land_event(pre_touchdown_descent_ms=4.5)
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)
    result = grade_land_landing(analysis, CONFIG)

    descent = next(c for c in result.components if c.name == "descent_rate")
    assert descent.score <= 30
    assert result.grade in ("C", "D", "E")


def test_land_grader_centerline_uses_final_segment_not_whole_approach() -> None:
    """A wide turn onto final (typical fighter overhead-break entry) puts
    early samples far off the straight-line course estimate; that must not
    tank the centerline score the way it tanks a real off-axis final. Only
    glideslope was windowed to the final 15s -- centerline used every
    sample in the whole ~60s/2nm approach, including the turn."""
    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 100.0
    samples = [
        DeviationSample(
            time=float(t),
            distance_to_go=3000.0 - t * 10,
            glideslope_deviation=0.0,
            centerline_deviation=800.0,
            speed=70.0,
            agl=300.0,
        )
        for t in range(0, 40, 5)
    ] + [
        DeviationSample(
            time=float(t),
            distance_to_go=(100 - t) * 30,
            glideslope_deviation=0.0,
            centerline_deviation=2.0,
            speed=70.0,
            agl=(100 - t) * 5,
        )
        for t in range(86, 100)
    ]
    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=1.0,
        samples=samples,
    )
    result = grade_land_landing(analysis, CONFIG)
    centerline = next(c for c in result.components if c.name == "centerline")
    assert centerline.evidence["max_abs_deviation_m"] == pytest.approx(2.0)
    assert centerline.score >= 90


def test_land_grader_off_centerline_penalized() -> None:
    event = _land_event(lateral_offset_m=25.0, pre_touchdown_descent_ms=1.2)
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)
    result = grade_land_landing(analysis, CONFIG)

    centerline = next(c for c in result.components if c.name == "centerline")
    assert centerline.score < 40
    smooth = grade_land_landing(
        build_approach_analysis(_land_event(pre_touchdown_descent_ms=1.2), 3.0), CONFIG
    )
    assert result.score < smooth.score


def test_land_grader_comment_states_deviations_in_feet() -> None:
    """Issue D-4: 高度・偏差は ft で見せる。コメント文だけメートルが残っていた。"""
    event = _land_event(lateral_offset_m=25.0, gs_offset_m=10.0,
                        pre_touchdown_descent_ms=1.2)
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)
    result = grade_land_landing(analysis, CONFIG)

    assert "ft" in result.comment
    assert " m）" not in result.comment
    assert " m ずれた" not in result.comment

    # 文面の数値が実際に ft へ換算されている (m のまま出ていない) こと。
    centerline = next(c for c in result.components if c.name == "centerline")
    dev_m = centerline.evidence["max_abs_deviation_m"]
    assert f"{dev_m / 0.3048:.0f} ft" in result.comment


def _analysis_with_gs_deviations(devs: list[float]):
    """指定のグライドスロープ偏差を持つ analysis を組む。

    偏差は AGL に埋め込む: 採点は角度 (AGL と距離の比) で行うので、
    ``glideslope_deviation`` だけを差し替えて AGL を放置すると幾何的に
    矛盾したサンプルになり、何をテストしているのか分からなくなる。
    距離は ±30 m の偏差が現実的な範囲に収まるよう最終進入相当に取る。

    滑走路が解決できた進入として組む (``distance_to_threshold`` を入れ、
    geometry を runway にする)。一定オフセットの高低を測れるのは
    照準点基準の測り方だけで、滑走路が無いときの経路角フィットは
    平行移動を原理的に見ない --- そちらで組むと「-30 m 低い進入」が
    誤差ゼロとして通り、何も検証しないテストになる。
    """
    import math

    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 100.0
    tan_slope = math.tan(math.radians(3.0))
    samples = []
    for i, dev in enumerate(devs):
        distance_to_go = 1250.0 + (len(devs) - 1 - i) * 250.0
        samples.append(
            DeviationSample(
                time=touchdown_time - len(devs) + i,
                distance_to_go=distance_to_go,
                glideslope_deviation=dev,
                centerline_deviation=1.0,
                speed=70.0,
                agl=distance_to_go * tan_slope + dev,
                distance_to_threshold=distance_to_go - 300.0,
            )
        )
    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=1.0,
        geometry={"kind": "runway", "airbase": "TEST", "name": "09"},
        samples=samples,
    )


def test_a_parallel_offset_is_an_aim_point_not_a_slope_error() -> None:
    """A path 30 m below the reference line everywhere is a 3.0 deg path aimed
    572 m short of the reference origin (30 m / tan 3 deg). The angle is
    right, so it is not scored as "low"; the comment says where the line met
    the runway instead, which is what the pilot has to move."""
    result = grade_land_landing(_analysis_with_gs_deviations([-30.0] * 12), CONFIG)
    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.evidence["mean_signed_error_deg"] == pytest.approx(0.0, abs=0.02)
    assert glideslope.evidence["mean_signed_deviation_m"] == pytest.approx(-30.0)
    assert glideslope.evidence["aim_point_from_threshold_m"] == pytest.approx(300.0 - 572.0, abs=3.0)
    assert glideslope.evidence["threshold_crossing_height_m"] == pytest.approx(-14.3, abs=0.3)
    assert "狙点は基準点（閾値 +300 m）より 572 m 手前だった" in result.comment
    # The line meets the runway's height 272 m before the threshold; a
    # "-47 ft crossing height" is true but unreadable, so it says where.
    assert "延長線は閾値の 272 m 手前で滑走路面の高さに達する" in result.comment
    assert "低かった" not in result.comment and "高かった" not in result.comment

    high = grade_land_landing(_analysis_with_gs_deviations([30.0] * 12), CONFIG)
    assert "より 572 m 奥だった（閾値 +872 m、閾値通過高 150 ft）" in high.comment
    assert "高かった" not in high.comment


def test_a_small_aim_point_offset_is_not_remarked_on() -> None:
    """Within 100 m of the reference origin the anchor is inside the
    uncertainty of the default origin itself, so the comment stays quiet."""
    result = grade_land_landing(_analysis_with_gs_deviations([-4.0] * 12), CONFIG)
    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert abs(glideslope.evidence["aim_point_from_threshold_m"] - 300.0) < 100.0
    assert "狙点" not in result.comment


def test_land_grader_reports_wander_instead_of_a_direction_when_oscillating() -> None:
    """上下に振れて一方向に寄っていない進入を「高め」「低め」と言い切らない。"""
    result = grade_land_landing(
        _analysis_with_gs_deviations([30.0, -30.0] * 6), CONFIG
    )
    assert "安定しなかった" in result.comment
    assert "高め" not in result.comment and "低め" not in result.comment
    # 振れ幅は採点に効いたままである (相殺されて満点にならない)。
    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.evidence["mean_abs_deviation_m"] == pytest.approx(30.0)
    assert glideslope.evidence["mean_signed_deviation_m"] == pytest.approx(0.0)
    # 採点に使うのは角度。振れの散らばりが絶対値側に残り、符号付き
    # (トレンド) はそれより十分小さい — これが「一方向に寄っていない」の
    # 判定条件そのもので、講評が向きを言い切らない根拠になっている。
    signed = glideslope.evidence["mean_signed_error_deg"]
    absolute = glideslope.evidence["mean_abs_error_deg"]
    assert absolute > 0.5
    assert abs(signed) < absolute / 2
    assert glideslope.score < 60


def test_pipeline_reload_config_picks_up_file_changes(tmp_path) -> None:
    """Issue #40: editing grading.yaml and reloading applies new thresholds to
    subsequent gradings without a server restart."""
    from pathlib import Path

    from app.grading.land_grader import MS_TO_FPM

    config_path = tmp_path / "grading.yaml"
    original = Path(GRADING_YAML).read_text(encoding="utf-8")
    config_path.write_text(original, encoding="utf-8")

    pipeline = LandingPipeline(
        None, load_grading_config(config_path), grading_config_path=config_path
    )
    analysis = _analysis_with_gs_deviations([0.0] * 12)
    # ~350 fpm: inside the "fair" band before the tweak.
    analysis.touchdown_descent_rate_ms = 350.0 / MS_TO_FPM
    before = next(
        c
        for c in grade_land_landing(analysis, pipeline._config).components
        if c.name == "descent_rate"
    ).score

    # Tighten the fair band so the same descent rate drops a band.
    modified = original.replace("fair: 450", "fair: 300")
    assert modified != original
    config_path.write_text(modified, encoding="utf-8")
    pipeline.reload_config()

    after = next(
        c
        for c in grade_land_landing(analysis, pipeline._config).components
        if c.name == "descent_rate"
    ).score
    assert after < before


async def test_config_reload_endpoint_requires_and_reloads(tmp_path) -> None:
    """Issue #40: POST /api/config/reload is token-protected and hot-reloads."""
    from pathlib import Path

    from app.api.main import create_app
    from tests.test_auth import make_settings, open_client

    config_path = tmp_path / "grading.yaml"
    original = Path(GRADING_YAML).read_text(encoding="utf-8")
    config_path.write_text(original, encoding="utf-8")

    settings = make_settings(tmp_path, grading_config_path=str(config_path), auth_token="secret")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with await open_client(app) as client:
            # No token -> rejected.
            denied = await client.post("/api/config/reload")
            assert denied.status_code == 401
            # With token -> reloaded.
            ok = await client.post(
                "/api/config/reload", headers={"X-Auth-Token": "secret"}
            )
            assert ok.status_code == 200
            assert ok.json()["reloaded"] is True


def test_land_grader_letter_bands() -> None:
    letters = CONFIG.land_grading["letters"]
    assert letters["A"] > letters["B"] > letters["C"] > letters["D"]


# ---------------------------------------------------------------------------
# LSO grader (FR-3)
# ---------------------------------------------------------------------------


def test_lso_perfect_pass_is_ok() -> None:
    event = _carrier_event()
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert result.grade == "OK"
    assert result.factors == []


def test_lso_high_pass_gets_high_factor() -> None:
    event = _carrier_event(gs_offset_m=5.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    names = [f.name for f in result.factors]
    assert "HIGH" in names
    high = next(f for f in result.factors if f.name == "HIGH")
    assert high.evidence["mean_glideslope_deviation_m"] > high.evidence["threshold_m"]
    assert result.grade == "OK-"


def test_lso_low_pass_gets_low_factor() -> None:
    event = _carrier_event(gs_offset_m=-3.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    names = [f.name for f in result.factors]
    assert "LOW" in names
    assert result.grade == "OK-"


def test_lso_dangerously_low_is_cut() -> None:
    event = _carrier_event(gs_offset_m=-6.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert result.grade == "CUT"
    assert any(f.name == "LOW" for f in result.factors)


def test_lso_slow_pass_gets_slow_factor() -> None:
    event = _carrier_event(touchdown_speed_ms=55.0)  # vs ~70 m/s approach
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    slow = next(f for f in result.factors if f.name == "SLOW")
    assert slow.evidence["speed_ratio"] < slow.evidence["threshold_ratio"]
    assert result.grade == "OK-"


def test_lso_fast_pass_gets_fast_factor() -> None:
    event = _carrier_event(touchdown_speed_ms=85.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert any(f.name == "FAST" for f in result.factors)


def test_lso_offline_pass_gets_offline_factor() -> None:
    event = _carrier_event(lateral_offset_m=8.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    offline = next(f for f in result.factors if f.name == "OFFLINE")
    assert offline.evidence["max_lateral_deviation_m"] > offline.evidence["threshold_m"]


def test_lso_bolter_is_no_grade() -> None:
    event = _carrier_event(outcome="touch_and_go")
    assert event.outcome == "bolter"
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert result.grade == "_NO_GRADE_"
    assert any(f.name == "BOLTER" for f in result.factors)


def test_lso_multiple_majors_cut() -> None:
    # HIGH + FAST + OFFLINE at once -> three majors -> CUT.
    event = _carrier_event(
        gs_offset_m=5.0, lateral_offset_m=8.0, touchdown_speed_ms=85.0
    )
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert result.grade == "CUT"


def test_lso_disabled_factors_never_emitted() -> None:
    event = _carrier_event()
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    disabled = {
        name
        for name, cfg in CONFIG.lso_grading["factors"].items()
        if isinstance(cfg, dict) and cfg.get("enabled") is False
    }
    assert disabled  # config declares them
    assert all(f.name not in disabled for f in result.factors)


# ---------------------------------------------------------------------------
# BURBLE heuristic (Issue #4 / O-3)
# ---------------------------------------------------------------------------


def test_lso_burble_detected_on_sudden_sink() -> None:
    # Steady approach at ~4.3 m/s sink, then ~7 m/s over the last 3 s:
    # the characteristic burble sink. BURBLE is disabled by default
    # (Issue #23: unvalidated heuristic, no wind data in ACMI), so enable it
    # explicitly for this test of the heuristic itself.
    from app.grading.config import apply_config_overrides

    enabled_config = apply_config_overrides(
        CONFIG,
        {"lso_grading": {"factors": {"BURBLE": {"enabled": True}}}},
    )

    event = _carrier_event(pre_touchdown_descent_ms=7.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, enabled_config)

    burble = next((f for f in result.factors if f.name == "BURBLE"), None)
    assert burble is not None
    assert burble.severity == "minor"
    assert burble.evidence["method"] == "descent_rate_increase_heuristic"
    assert (
        burble.evidence["extra_descent_ms"] >= burble.evidence["threshold_ms"]
    )
    assert (
        burble.evidence["recent_descent_ms"]
        > burble.evidence["baseline_descent_ms"]
    )


def test_lso_smooth_pass_has_no_burble() -> None:
    event = _carrier_event()
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert all(f.name != "BURBLE" for f in result.factors)
    assert result.grade == "OK"


def test_lso_burble_respects_enabled_flag() -> None:
    from app.grading.config import apply_config_overrides

    disabled_config = apply_config_overrides(
        CONFIG,
        {"lso_grading": {"factors": {"BURBLE": {"enabled": False}}}},
    )

    event = _carrier_event(pre_touchdown_descent_ms=7.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, disabled_config)

    assert all(f.name != "BURBLE" for f in result.factors)


def test_lso_burble_disabled_by_default() -> None:
    """BURBLE must be disabled out of the box (Issue #23).

    The heuristic is unvalidated and ACMI 2.2 has no wind data, so it must
    not influence grades until tuned against real DCS approach data.
    """
    event = _carrier_event(pre_touchdown_descent_ms=7.0)
    analysis = build_approach_analysis(event, 3.5)
    result = grade_carrier_approach(analysis, CONFIG)

    assert all(f.name != "BURBLE" for f in result.factors)


def test_lso_burble_insufficient_samples_is_silent() -> None:
    # A very short approach segment cannot support the baseline comparison;
    # the detector must stay silent rather than guess.
    from app.grading.deviations import ApproachAnalysis, DeviationSample
    from app.grading.lso_grader import _detect_burble

    analysis = ApproachAnalysis(
        kind="carrier",
        outcome="full_stop",
        glideslope_deg=3.5,
        course_deg=0.0,
        touchdown_time=0.0,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=2.0,
        samples=[DeviationSample(time=-1.0, distance_to_go=70.0,
                                 glideslope_deviation=0.0,
                                 centerline_deviation=0.0, agl=6.0)],
    )
    assert _detect_burble(
        analysis, {"enabled": True, "extra_descent_ms": 1.5}
    ) is None


# ---------------------------------------------------------------------------
# Issue D-5: land glideslope reference is fixed at 3 degrees.
# ---------------------------------------------------------------------------


def test_land_glideslope_defaults_to_three_degrees() -> None:
    """Land approaches are graded against a 3-degree path (Issue D-5).

    The default must be 3.0 both in the shipped YAML and in the in-code
    fallback, and ``glideslope_for`` must route land events to it.
    """
    from app.grading.config import GradingConfig

    # Shipped configuration.
    assert CONFIG.land_glideslope_deg == pytest.approx(3.0)
    assert CONFIG.glideslope_for("land") == pytest.approx(3.0)
    # Carrier path stays on the FLOLS 3.5-degree datum.
    assert CONFIG.glideslope_for("carrier") == pytest.approx(3.5)

    # In-code fallback when no YAML is present.
    assert GradingConfig({}).land_glideslope_deg == pytest.approx(3.0)


def test_land_analysis_uses_three_degree_reference() -> None:
    """The deviation series for a land landing is built on the 3.0-degree slope."""
    event = _land_event(pre_touchdown_descent_ms=1.2)
    analysis = build_approach_analysis(event, CONFIG.land_glideslope_deg)
    assert analysis.glideslope_deg == pytest.approx(3.0)


# ---------------------------------------------------------------------------
# Overhead patterns (the way fighters actually land in DCS)
# ---------------------------------------------------------------------------


def _pattern_analysis(
    *,
    downwind_lat_m: float = 2200.0,
    downwind_agl_m: float = 450.0,
    downwind_agl_drift_m: float = 0.0,
    downwind_course_error_deg: float = 0.0,
    final_slope_deg: float = 3.0,
    rollout_lat_m: float = 0.0,
    final_speed_ms: float = 90.0,
    downwind_speed_ms: float = 120.0,
    touchdown_speed_ms: float = 82.0,
    touchdown_descent_ms: float = 2.35,
    approach_pattern: str = "overhead",
    airframe: str | None = "F-16C_50",
    with_downwind: bool = True,
) -> "ApproachAnalysis":
    """Synthetic overhead circuit: downwind -> base turn -> final.

    Built directly in runway coordinates (distance-to-go / lateral offset),
    which is the frame the graders work in, so the test states the geometry
    it means instead of hoping a lat/lon fixture lands on it.
    """
    import math

    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 120.0
    tan_slope = math.tan(math.radians(final_slope_deg))
    samples: list[DeviationSample] = []

    def add(time: float, dtg: float, lateral: float, agl: float, speed: float) -> None:
        samples.append(
            DeviationSample(
                time=time,
                distance_to_go=max(dtg, 0.0),
                glideslope_deviation=agl - max(dtg, 0.0) * math.tan(math.radians(3.0)),
                centerline_deviation=lateral,
                speed=speed,
                agl=agl,
            )
        )

    final_start_dtg = 2250.0
    base_start_dtg = 2900.0

    if with_downwind:
        # 20 s flying the reciprocal, abeam at downwind_lat_m.
        downwind_travel = downwind_speed_ms * 20.0
        drift_rate = math.tan(math.radians(downwind_course_error_deg))
        for step in range(21):
            fraction = step / 20.0
            travelled = downwind_travel * fraction
            add(
                60.0 + step,
                base_start_dtg - downwind_travel + travelled,
                downwind_lat_m + travelled * drift_rate,
                downwind_agl_m + downwind_agl_drift_m * fraction,
                downwind_speed_ms,
            )

    # 15 s descending base turn onto final.
    turn_start_agl = downwind_agl_m + downwind_agl_drift_m
    final_start_agl = final_start_dtg * tan_slope
    for step in range(1, 16):
        fraction = step / 15.0
        add(
            80.0 + step,
            base_start_dtg + (final_start_dtg - base_start_dtg) * fraction,
            downwind_lat_m + (rollout_lat_m - downwind_lat_m) * fraction,
            turn_start_agl + (final_start_agl - turn_start_agl) * fraction,
            downwind_speed_ms + (final_speed_ms - downwind_speed_ms) * fraction,
        )

    # 25 s stabilized final at the requested slope.
    for step in range(1, 26):
        fraction = step / 25.0
        dtg = final_start_dtg * (1.0 - fraction)
        add(
            95.0 + step,
            dtg,
            rollout_lat_m * (1.0 - fraction),
            dtg * tan_slope,
            final_speed_ms,
        )

    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=touchdown_speed_ms,
        touchdown_descent_rate_ms=touchdown_descent_ms,
        approach_pattern=approach_pattern,
        airframe=airframe,
        samples=samples,
    )


def test_glidepath_is_judged_from_the_rollout_not_a_fixed_lookback() -> None:
    """A textbook 3 deg final must score as one even when a base turn
    precedes it inside the old fixed 30 s window.

    Production landing #11 was flown at 3.0-3.3 deg and graded E: the
    window reached 8 s into the descending base turn, the least-squares
    fit through turn+final came out at 5.4 deg, and the glideslope
    component floored at 5/100.
    """
    analysis = _pattern_analysis()
    result = grade_land_landing(analysis, CONFIG)

    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.evidence["mean_abs_error_deg"] < 0.35
    assert glideslope.score > 90
    # The cut really was made, and at the roll-out (25 s of final here).
    assert result.metrics["rollout_before_touchdown_s"] == pytest.approx(25.0, abs=2.0)


def _jink(analysis: "ApproachAnalysis", times: dict[float, float]) -> "ApproachAnalysis":
    """Move the samples at ``times`` sideways by the given metres."""
    for sample in analysis.samples:
        if sample.time in times:
            sample.centerline_deviation = (sample.centerline_deviation or 0.0) + times[
                sample.time
            ]
    return analysis


def test_a_lineup_correction_in_the_flare_does_not_move_the_start_of_final() -> None:
    """Production landing #1651's neighbours: a sideways step a second before
    touchdown put the roll-out -- and with it the start of the graded final
    -- 0.2-0.3 s before touchdown, so a final flown from 1.5 km out had no
    glidepath judged at all. Below 15 m after the last descent the aircraft is
    flaring; a kick there is lining up, not turning onto final."""
    analysis = _jink(_pattern_analysis(), {118.0: 30.0, 119.0: 60.0})
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["rollout_before_touchdown_s"] == pytest.approx(25.0, abs=2.0)
    assert result.metrics["final_start_anchor"] == "rollout"
    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.score is not None and glideslope.score > 90


def test_a_single_position_jump_on_final_is_not_a_turn() -> None:
    """One sample 60 m off the line reads as two 18 deg chords (the track angle
    is a 2 s chord). Neither lasts a second, so the final still starts at the
    roll-out out of the base turn, 25 s out -- not 13 s out, after the jump."""
    analysis = _jink(_pattern_analysis(), {105.0: 60.0})
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["rollout_before_touchdown_s"] == pytest.approx(25.0, abs=2.0)


def test_a_turn_that_runs_into_the_flare_keeps_its_late_rollout() -> None:
    """A curved approach that is still turning as it descends through 15 m
    really did roll out over the threshold. Its turn started well above the
    flare, so it counts, and its end is where it ended: moving the start of
    final in front of the turn would grade the curve against a straight 3 deg
    line."""
    from app.grading.deviations import ApproachAnalysis, DeviationSample

    samples = []
    # 40 s curving descent from 120 m: the track stays 25 deg off the
    # runway course until 1 s before touchdown (lateral closes 38 m/s).
    for step in range(41):
        time = 80.0 + step
        remaining = 40.0 - step
        samples.append(
            DeviationSample(
                time=time,
                distance_to_go=82.0 * remaining,
                glideslope_deviation=None,
                centerline_deviation=38.0 * max(remaining - 1.0, 0.0),
                speed=90.0,
                agl=max(120.0 * remaining / 40.0, 0.0),
                signed_distance_to_go=82.0 * remaining,
            )
        )
    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=120.0,
        touchdown_speed_ms=82.0,
        touchdown_descent_rate_ms=2.0,
        approach_pattern="unknown",
        airframe="TF-51D",
        samples=samples,
    )
    from app.grading.pattern import segment_approach

    segments = segment_approach(analysis, CONFIG.land_grading)
    assert segments.rollout_time is not None
    assert analysis.touchdown_time - segments.rollout_time < 3.0


def test_a_circuit_flown_from_a_touch_and_go_still_finds_its_rollout() -> None:
    """A closed pattern's record begins at the previous ground contact, a few
    metres up and already turning off the runway heading. "Low" alone is not
    the flare: only the descent at the END is, so that turn still counts and
    the circuit is still an overhead with its roll-out 25 s out."""
    from app.grading.deviations import DeviationSample

    analysis = _pattern_analysis()
    # 5 s climbing out of the previous touchdown on the reciprocal, joining
    # the start of the downwind (t=60 s, 2900 - 2400 m to go, 2200 m abeam).
    climb = [
        DeviationSample(
            time=55.0 + step,
            distance_to_go=0.0,
            glideslope_deviation=None,
            centerline_deviation=2200.0 - 60.0 * (5 - step),
            speed=120.0,
            agl=4.0 + 2.0 * step,
            signed_distance_to_go=500.0 - 120.0 * (5 - step),
        )
        for step in range(5)
    ]
    analysis.samples = climb + analysis.samples
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["rollout_before_touchdown_s"] == pytest.approx(25.0, abs=2.0)
    assert result.metrics["approach_pattern"] == "overhead"


def test_approach_speed_reference_excludes_the_downwind() -> None:
    """"On speed" means the speed held on final, not an average that
    includes the 120 m/s downwind -- which made every normal touchdown
    look slow (landing #11: ratio 0.87 -> "off speed")."""
    analysis = _pattern_analysis(final_speed_ms=90.0, downwind_speed_ms=120.0)
    result = grade_land_landing(analysis, CONFIG)

    speed = next(c for c in result.components if c.name == "touchdown_speed")
    assert speed.evidence["speed_reference"] == "final"
    assert speed.evidence["mean_approach_speed_ms"] == pytest.approx(90.0, abs=1.0)
    assert speed.evidence["verdict"] == "on speed"


def test_fighter_touchdown_is_not_judged_by_transport_bands() -> None:
    """~460 fpm is a normal F-16 touchdown and a firm airliner one."""
    fighter = _pattern_analysis(touchdown_descent_ms=2.35, airframe="F-16C_50")
    airliner = _pattern_analysis(touchdown_descent_ms=2.35, airframe="Yak-52")

    fighter_rate = next(
        c for c in grade_land_landing(fighter, CONFIG).components
        if c.name == "descent_rate"
    )
    default_rate = next(
        c for c in grade_land_landing(airliner, CONFIG).components
        if c.name == "descent_rate"
    )
    assert fighter_rate.evidence["airframe_class"] == "fighter"
    assert default_rate.evidence["airframe_class"] == "default"
    assert fighter_rate.score > 75
    assert default_rate.score < fighter_rate.score


def test_carrier_jets_are_not_marked_down_for_an_fclp_touchdown() -> None:
    """艦載機はフレアしない接地が前提: FCLP の ~716 fpm は「良好」。

    A Hornet on-speed (~135 kt) down a 3 deg glideslope with no flare
    touches at 135 * 101.3 * tan 3 deg = 716 fpm -- the carrier technique,
    flown ashore as field carrier landing practice, on gear designed for
    ~24 ft/s. On the fighter bands that scored 47 and read "hard".
    """
    fclp = 716.0 / (60.0 / 0.3048)
    hornet = grade_land_landing(
        _pattern_analysis(touchdown_descent_ms=fclp, airframe="FA-18C_hornet"), CONFIG
    )
    viper = grade_land_landing(
        _pattern_analysis(touchdown_descent_ms=fclp, airframe="F-16C_50"), CONFIG
    )
    hornet_rate = next(c for c in hornet.components if c.name == "descent_rate")
    viper_rate = next(c for c in viper.components if c.name == "descent_rate")

    assert hornet_rate.evidence["airframe_class"] == "carrier"
    assert hornet_rate.evidence["verdict"] == "good"
    assert hornet_rate.score > 80
    # The land-based fighter is still judged as one: it is meant to flare.
    assert viper_rate.evidence["airframe_class"] == "fighter"
    assert viper_rate.score < 55


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("FA-18C_hornet", "carrier"),
        ("F-14B", "carrier"),
        ("F-14A-135-GR", "carrier"),
        # Su-33 contains the fighter token "Su-3": the carrier class must be
        # asked first, in the code defaults too (production reads those).
        ("Su-33", "carrier"),
        ("F-16C_50", "fighter"),
        ("Su-27", "fighter"),
        ("AV8BNA", "fighter"),
        ("F4U-1D", "default"),
        ("UH-1H", "helicopter"),
    ],
)
def test_airframe_classes_put_carrier_jets_first(name: str, expected: str) -> None:
    from app.grading.config import GradingConfig
    from app.grading.land_grader import airframe_class

    for config in (CONFIG, GradingConfig({})):
        classes = config.land_grading["airframe_classes"]
        assert airframe_class(name, classes) == expected, (name, config)


def test_the_carrier_band_never_scores_below_the_fighter_band() -> None:
    """Moving an airframe to the carrier class can only raise its score."""
    from app.grading.land_grader import _descent_rate_score

    bands = CONFIG.land_grading["descent_rate_fpm"]
    for fpm in range(0, 2600, 5):
        carrier, _ = _descent_rate_score(float(fpm), bands["carrier"])
        fighter, _ = _descent_rate_score(float(fpm), bands["fighter"])
        assert carrier >= fighter - 1e-9, fpm


def test_descent_rate_score_is_continuous_across_bands() -> None:
    """A step function makes two indistinguishable landings differ by 25
    points because one crossed a threshold by 1 fpm."""
    from app.grading.land_grader import _descent_rate_score

    bands = {"excellent": 300, "good": 450, "fair": 650, "hard": 850}
    just_under, _ = _descent_rate_score(449.0, bands)
    just_over, _ = _descent_rate_score(451.0, bands)
    assert abs(just_under - just_over) < 1.0


def test_a_firm_touchdown_is_called_hard_in_the_comment() -> None:
    """「接地はやや硬かった」は操縦者の言い方ではない。強い接地は「ハード」と書く。"""
    from app.grading.land_grader import _build_comment, _descent_rate_score

    bands = {"excellent": 300, "good": 450, "fair": 650, "hard": 850}
    expected = {
        200.0: "接地は非常に滑らかだった（200 fpm）",
        400.0: "接地は良好だった（400 fpm）",
        600.0: "接地はややハードだった（600 fpm）",
        800.0: "接地はハードだった（800 fpm）",
        1200.0: "接地は非常にハードだった（1200 fpm）",
    }
    for fpm, phrase in expected.items():
        _, label = _descent_rate_score(fpm, bands)
        comment = _build_comment(None, label, None, None, None, None, descent_fpm=fpm)
        assert phrase in comment, comment
        assert "硬" not in comment, comment


def test_the_downwind_leg_decides_whether_a_pattern_was_flown() -> None:
    """The pattern is scored when the track HOLDS a pattern, not when the
    detector said so.

    The label on the landing row is a heading-rate heuristic computed at
    ingest, and it is wrong often enough to matter: it called 207 of 403
    production land landings "overhead", 63 of them with no downwind leg in
    the recording at all -- every sweeping turn onto a long final and every
    helicopter arrival. Those were then scored on the roll-out alignment
    alone, which every approach ever flown has. So the geometry decides,
    both ways round: a circuit is judged as one even when the label says
    straight-in, and a track with no downwind gets no pattern component
    even when the label says overhead.
    """
    circuit_labelled_straight_in = grade_land_landing(
        _pattern_analysis(approach_pattern="straight_in"), CONFIG
    )
    no_downwind_labelled_overhead = grade_land_landing(
        _pattern_analysis(with_downwind=False, approach_pattern="overhead"), CONFIG
    )

    pattern = next(
        c for c in circuit_labelled_straight_in.components if c.name == "pattern"
    )
    assert pattern.evidence["downwind_judged"] is True
    assert pattern.score > 90
    assert circuit_labelled_straight_in.metrics["approach_pattern"] == "overhead"

    assert all(c.name != "pattern" for c in no_downwind_labelled_overhead.components)
    assert no_downwind_labelled_overhead.metrics["approach_pattern"] != "overhead"
    # 検出器のラベルは捨てずに残す (どちらが変わったのか追えるように)。
    assert (
        no_downwind_labelled_overhead.metrics["approach_pattern_detected"] == "overhead"
    )


def test_pattern_component_catches_an_overshot_rollout() -> None:
    """Rolling out through the centerline is the classic break-turn error."""
    clean = grade_land_landing(_pattern_analysis(rollout_lat_m=0.0), CONFIG)
    overshot = grade_land_landing(_pattern_analysis(rollout_lat_m=-400.0), CONFIG)

    clean_pattern = next(c for c in clean.components if c.name == "pattern")
    overshot_pattern = next(c for c in overshot.components if c.name == "pattern")
    assert overshot_pattern.evidence["overshoot_m"] == pytest.approx(400.0, abs=20.0)
    # Rolled out on the far side of the centerline: offset is negative.
    assert overshot_pattern.evidence["rollout_offset_m"] < 0
    assert overshot_pattern.score < clean_pattern.score
    assert "オーバーシュート" in overshot.comment


def test_pattern_component_catches_a_wandering_downwind() -> None:
    wandering = grade_land_landing(
        _pattern_analysis(downwind_agl_drift_m=-160.0, downwind_course_error_deg=20.0),
        CONFIG,
    )
    pattern = next(c for c in wandering.components if c.name == "pattern")
    assert pattern.evidence["downwind_course_error_deg"] == pytest.approx(20.0, abs=3.0)
    assert pattern.evidence["downwind_altitude_spread_m"] == pytest.approx(160.0, abs=15.0)
    assert pattern.score < 70
    assert "ダウンウィンド" in wandering.comment


def test_a_recording_without_the_downwind_is_not_penalised_for_it() -> None:
    """Older landings were captured with a 60 s window that often cut the
    circuit off. Missing data must drop out of the weighted mean, not
    quietly subtract its weight from the score."""
    full = grade_land_landing(_pattern_analysis(), CONFIG)
    clipped = grade_land_landing(_pattern_analysis(with_downwind=False), CONFIG)

    clipped_pattern = next(
        (c for c in clipped.components if c.name == "pattern"), None
    )
    if clipped_pattern is not None:
        assert clipped_pattern.evidence["downwind_judged"] is False
    assert clipped.score == pytest.approx(full.score, abs=6.0)


def test_overhead_landing_flown_well_earns_a_high_grade() -> None:
    """End-to-end guard on the calibration: 33 production landings had
    produced no A and no B at all."""
    result = grade_land_landing(
        _pattern_analysis(touchdown_descent_ms=1.6), CONFIG
    )
    assert result.grade in ("A", "B")


# ---------------------------------------------------------------------------
# Stabilization gate: how far back "final" reaches on a straight-in
# ---------------------------------------------------------------------------


def _straight_in_analysis(
    *,
    duration_s: float = 120.0,
    start_agl_m: float = 600.0,
    slope_deg: float = 3.0,
    level_off_agl_m: float | None = None,
    speed_ms: float = 90.0,
) -> "ApproachAnalysis":
    """A straight-in with no turn: the roll-out anchor never fires.

    ``level_off_agl_m`` inserts 30 s of level flight at that height before
    the descent resumes -- the case the gate has to get right.
    """
    import math

    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 300.0
    tan_slope = math.tan(math.radians(slope_deg))
    samples: list[DeviationSample] = []
    start_dtg = start_agl_m / tan_slope

    def add(time: float, dtg: float, agl: float) -> None:
        samples.append(
            DeviationSample(
                time=time,
                distance_to_go=max(dtg, 0.0),
                glideslope_deviation=agl - max(dtg, 0.0) * tan_slope,
                centerline_deviation=0.0,
                speed=speed_ms,
                agl=agl,
                signed_distance_to_go=dtg,
            )
        )

    steps = int(duration_s)
    for step in range(steps + 1):
        fraction = step / steps
        dtg = start_dtg * (1.0 - fraction)
        agl = dtg * tan_slope
        if level_off_agl_m is not None and agl < level_off_agl_m:
            agl = level_off_agl_m
        add(touchdown_time - duration_s + step, dtg, agl)
    if level_off_agl_m is not None:
        # Resume the descent for the last 30 s so it still touches down.
        for step in range(1, 31):
            fraction = step / 30.0
            add(
                touchdown_time - 30.0 + step,
                start_dtg * 0.1 * (1.0 - fraction),
                level_off_agl_m * (1.0 - fraction),
            )

    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=speed_ms * 0.92,
        touchdown_descent_rate_ms=1.2,
        approach_pattern="straight_in",
        airframe="F-16C_50",
        samples=samples,
    )


def test_long_straight_in_is_judged_over_its_whole_stabilized_final() -> None:
    """A 3 nm stabilized final must be judged over the 3 nm it was flown.

    With a fixed 30 s lookback only the last kilometre counted, so most of
    the approach the pilot actually flew never entered the score.
    """
    result = grade_land_landing(_straight_in_analysis(), CONFIG)

    assert result.metrics["final_start_anchor"] == "gate"
    # 1000 ft on a 3 deg path is ~5.8 km; at 90 m/s that is ~65 s.
    assert result.metrics["final_window_s"] > 50.0
    assert result.metrics["rollout_before_touchdown_s"] is None


def test_gate_never_shortens_an_overhead_final() -> None:
    """The gate is crossed on base in a circuit, so the roll-out still wins:
    grading an overhead approach from 1000 ft would drag the base turn back
    into the window, which is the bug this whole segmentation exists for."""
    result = grade_land_landing(_pattern_analysis(), CONFIG)
    assert result.metrics["final_start_anchor"] == "rollout"
    assert result.metrics["final_window_s"] == pytest.approx(25.0, abs=2.0)


def test_a_level_off_on_final_stays_inside_the_window() -> None:
    """Levelling off below the gate and then diving is an unstable approach.

    The gate is defined by height, not by how close to the slope the
    aircraft was, precisely so this shows up. A tolerance-based rule would
    cut the level segment out and report the approach as on slope.
    """
    stable = grade_land_landing(_straight_in_analysis(), CONFIG)
    level_off = grade_land_landing(
        _straight_in_analysis(level_off_agl_m=270.0), CONFIG
    )

    stable_gs = next(c for c in stable.components if c.name == "glideslope")
    level_gs = next(c for c in level_off.components if c.name == "glideslope")
    assert level_gs.score < stable_gs.score


def test_low_approach_without_a_gate_falls_back_to_the_fixed_window() -> None:
    """Nothing to roll out of and never above 1000 ft (a slow rotary-wing
    approach): the fixed lookback is all that is left, and it must still
    produce a window rather than nothing."""
    analysis = _straight_in_analysis(duration_s=90.0, start_agl_m=150.0, speed_ms=20.0)
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["final_start_anchor"] is None
    assert result.metrics["final_window_s"] is None
    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.evidence["samples"] > 0


def test_path_angle_method_does_not_claim_high_or_low() -> None:
    """Without a resolved runway the reference is the touchdown point and
    the metric is the SLOPE of a fitted line, not a position relative to an
    ideal path. Production landing #2 was dragged in flat and low (40 m
    below a 3 deg path a kilometre out) and the comment said "理想より高め",
    because it had descended steeply before flattening and the regression
    trend picked that up. Report the trend as a trend."""
    result = grade_land_landing(_straight_in_analysis(slope_deg=4.5), CONFIG)

    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.evidence["method"] == "path-angle"
    assert "傾きが理想より急だった" in result.comment
    assert "高かった" not in result.comment
    assert "低かった" not in result.comment


def test_comment_never_conjugates_a_na_adjective_as_an_i_adjective() -> None:
    """講評文は活用済みの述語を辞書から引く。語幹に語尾を継ぎ足す作りだと
    「急」+「かった」で「急かった」のような日本語が出る (実際に出た)。"""
    from app.grading.land_grader import _DESCENT_JA, _SPEED_JA

    broken = ("急かった", "滑らかかった", "良好かった", "適正かった", "不明かった")
    comments = [
        grade_land_landing(_pattern_analysis(touchdown_descent_ms=rate), CONFIG).comment
        for rate in (0.5, 1.6, 2.35, 3.5, 6.0)
    ]
    comments.append(grade_land_landing(_straight_in_analysis(slope_deg=4.5), CONFIG).comment)
    comments.append(grade_land_landing(_straight_in_analysis(slope_deg=1.8), CONFIG).comment)
    for comment in comments:
        for bad in broken:
            assert bad not in comment, comment
    # 全ての判定値に対応する述語があること (辞書漏れは英語のまま出る)。
    assert all(v.endswith(("った", "不明")) for v in _DESCENT_JA.values())
    assert all(v.endswith(("った", "かった")) for v in _SPEED_JA.values())


def test_downwind_course_is_the_angle_of_the_leg_not_a_mean_of_samples() -> None:
    """方位差は脚全体を 1 本の直線と見たときの滑走路軸との角度差。

    サンプルごとの進行方向を絶対値平均する作りだと、系統的なずれと
    ふらつきが同じ数字に混ざり、しかも「どちら向きにずれていたか」が
    消えるので軌跡ビューに直線を引けない。
    """
    drifting = _pattern_analysis(downwind_course_error_deg=12.0)
    result = grade_land_landing(drifting, CONFIG)
    pattern = next(c for c in result.components if c.name == "pattern")

    assert pattern.evidence["downwind_course_error_deg"] == pytest.approx(12.0, abs=1.5)
    # 符号付きも出す: ビューはこの傾きで直線を引く。
    assert pattern.evidence["downwind_course_offset_deg"] is not None
    assert abs(pattern.evidence["downwind_course_offset_deg"]) == pytest.approx(
        pattern.evidence["downwind_course_error_deg"], abs=0.01
    )
    # 直線に乗っている脚なので残差はほぼゼロ。
    assert pattern.evidence["downwind_course_rms_m"] < 5.0


def _circuit_with_curved_base(
    *,
    downwind_offset_deg: float = 11.5,
    downwind_s: float = 10.0,
    turn_rate_deg_s: float = 8.0,
    speed_ms: float = 90.0,
    step_s: float = 0.25,
    initial_s: float = 0.0,
    break_rate_deg_s: float = 9.0,
    break_sink_ms: float = 0.0,
) -> "ApproachAnalysis":
    """A circuit flown by integrating a heading, not by joining waypoints.

    The other fixtures interpolate straight between waypoints, so their
    turns have zero turn rate everywhere except at one corner. That cannot
    reproduce what landing #27 hit (leg-finding walking into the base turn)
    nor exercise the break at all.

    With ``initial_s`` the track starts on the initial, flies THROUGH the
    aiming point and breaks onto the downwind -- the only way to test the
    break, which lives entirely past the touchdown point.
    """
    import math

    from app.grading.deviations import ApproachAnalysis, DeviationSample

    # Track angle measured from the runway course: 0 is the landing
    # direction, 180 the reciprocal.
    downwind_angle = 180.0 - downwind_offset_deg
    dtg = 800.0
    lateral = 1500.0
    agl = 460.0
    time = 0.0
    samples: list[DeviationSample] = []

    def add() -> None:
        samples.append(
            DeviationSample(
                time=time,
                distance_to_go=max(dtg, 0.0),
                glideslope_deviation=None,
                centerline_deviation=lateral,
                speed=speed_ms,
                agl=agl,
                signed_distance_to_go=dtg,
            )
        )

    def advance(current_angle: float) -> None:
        nonlocal dtg, lateral
        radians = math.radians(current_angle)
        dtg -= speed_ms * step_s * math.cos(radians)
        lateral += speed_ms * step_s * math.sin(radians)

    if initial_s > 0.0:
        # Rewind to a point on the initial that ends up on the downwind
        # after flying in and breaking; the exact start does not matter, only
        # that the aircraft crosses the aiming point before turning.
        dtg = speed_ms * initial_s
        lateral = 0.0
        angle = 0.0
        for _ in range(int(initial_s / step_s)):
            add()
            advance(angle)
            time += step_s
        while angle < downwind_angle:
            add()
            advance(angle)
            angle = min(downwind_angle, angle + break_rate_deg_s * step_s)
            agl -= break_sink_ms * step_s
            time += step_s

    angle = downwind_angle
    for _ in range(int(downwind_s / step_s)):
        add()
        advance(angle)
        time += step_s

    # Turn all the way onto final, then a short stabilized final.
    while angle > 0.0 or angle < -170.0:
        add()
        advance(angle)
        angle = (angle + turn_rate_deg_s * step_s + 180.0) % 360.0 - 180.0
        agl = max(agl - 3.0 * step_s, 60.0)
        time += step_s
    for _ in range(int(20.0 / step_s)):
        add()
        advance(0.0)
        agl = max(agl - 3.0 * step_s, 5.0)
        time += step_s
    touchdown_time = time
    add()

    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=speed_ms * 0.92,
        touchdown_descent_rate_ms=1.6,
        approach_pattern="overhead",
        airframe="F-16C_50",
        samples=samples,
    )


def test_downwind_leg_ends_where_the_turn_starts_not_where_the_cone_does() -> None:
    """The leg's ends must come from turn rate, never from how close to the
    reciprocal it was.

    Closeness to the reciprocal is the quantity being measured, so using it
    to bound the leg is self-referential -- and biased in the worst
    direction: the further off a downwind is, the less band is left before
    the base turn counts as part of it, the harder the fit is pulled toward
    the turn, and the better aligned the leg is reported to be. Landing #27
    flew a rock-steady 11.6 deg off for 9 s and came out as 6.4 deg with a
    40 m residual, so the line drawn on the plan view visibly missed the
    track.
    """
    from app.grading.config import apply_config_overrides
    from app.grading.pattern import pattern_metrics, segment_approach

    analysis = _circuit_with_curved_base(downwind_offset_deg=11.5, downwind_s=10.0)
    segments = segment_approach(analysis, CONFIG.land_grading)
    metrics = pattern_metrics(analysis, segments)

    assert metrics["downwind_course_offset_deg"] == pytest.approx(11.5, abs=1.5)
    # The fitted line actually lies on the leg.
    assert metrics["downwind_course_rms_m"] < 5.0
    # The turn is not part of the leg.
    assert metrics["downwind_duration_s"] == pytest.approx(10.0, abs=2.0)

    # And the bias is gone: a leg that is off by twice as much reads as
    # twice as much, rather than being dragged back toward the reciprocal.
    wider = _circuit_with_curved_base(downwind_offset_deg=23.0, downwind_s=10.0)
    wider_metrics = pattern_metrics(
        wider, segment_approach(wider, CONFIG.land_grading)
    )
    assert wider_metrics["downwind_course_offset_deg"] == pytest.approx(23.0, abs=2.0)

    # A cone tight enough to clip the leg must not silently shorten it
    # either -- it should simply stop calling it a downwind.
    tight = apply_config_overrides(CONFIG, {"land_grading": {"downwind_cone_deg": 10.0}})
    clipped = pattern_metrics(wider, segment_approach(wider, tight.land_grading))
    assert (clipped["downwind_duration_s"] or 0.0) < 5.0


def test_break_turn_altitude_is_scored() -> None:
    """The break is a LEVEL 180 deg turn; height lost in it is what puts the
    downwind off pattern altitude, so it is graded.

    The break could not even be FOUND until 2026-08-27: the track-angle
    series was built from the clamped ``distance_to_go``, which is zero for
    everything past the aiming point -- exactly where the break happens.
    Landing #54's series had a 31 s hole in it and the break came out as
    2 samples of the 77 it actually had.
    """
    from app.grading.pattern import pattern_metrics, segment_approach

    level = _circuit_with_curved_base(initial_s=20.0, break_sink_ms=0.0)
    segments = segment_approach(level, CONFIG.land_grading)
    metrics = pattern_metrics(level, segments)

    # A 168 deg break at 9 deg/s is ~19 s of turning.
    assert metrics["break_duration_s"] is not None
    assert metrics["break_duration_s"] > 10.0
    assert metrics["break_altitude_spread_m"] == pytest.approx(0.0, abs=2.0)

    graded = grade_land_landing(level, CONFIG)
    pattern = next(c for c in graded.components if c.name == "pattern")
    assert pattern.evidence["break_judged"] is True
    assert pattern.evidence["sub_scores"]["break_altitude"] == pytest.approx(100.0)


def test_a_break_flown_level_beats_one_flown_downhill() -> None:
    from app.grading.pattern import pattern_metrics, segment_approach

    def spread(analysis) -> float:
        return pattern_metrics(
            analysis, segment_approach(analysis, CONFIG.land_grading)
        )["break_altitude_spread_m"]

    level = _circuit_with_curved_base(initial_s=20.0, break_sink_ms=0.0)
    # 5 m/s of sink through a ~19 s break is ~95 m -- the middle of the
    # 19-294 m range measured on this server's real overhead landings.
    sinking = _circuit_with_curved_base(initial_s=20.0, break_sink_ms=5.0)
    assert spread(sinking) > 60.0
    assert spread(sinking) > spread(level)

    def break_score(analysis) -> float:
        component = next(
            c for c in grade_land_landing(analysis, CONFIG).components
            if c.name == "pattern"
        )
        return component.evidence["sub_scores"]["break_altitude"]

    assert break_score(sinking) < break_score(level)
    assert "ブレイク中に高度が" in grade_land_landing(sinking, CONFIG).comment


def test_a_recording_that_never_caught_the_break_is_not_judged_on_it() -> None:
    """Older captures start on the downwind. Absent is not the same as bad."""
    from app.grading.pattern import pattern_metrics, segment_approach

    no_break = _circuit_with_curved_base(initial_s=0.0)
    metrics = pattern_metrics(
        no_break, segment_approach(no_break, CONFIG.land_grading)
    )
    assert metrics["break_duration_s"] is None

    pattern = next(
        c for c in grade_land_landing(no_break, CONFIG).components if c.name == "pattern"
    )
    assert pattern.evidence["break_judged"] is False
    assert "break_altitude" not in pattern.evidence["sub_scores"]


# ---------------------------------------------------------------------------
# Operational hardening around the grader (Issues #36 / #42 / #44)
# ---------------------------------------------------------------------------


async def test_reap_stale_provisionals_finalizes_old_ones(session_factory) -> None:
    """Issue #36: provisionals older than the max age are force-finalized while
    recent ones stay provisional waiting for their final detection."""
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import select

    from app.api.main import _settle_stale_provisionals
    from app.models.entities import DcsObject, Flight, Landing

    now = datetime.now(timezone.utc)
    async with session_factory() as session:
        flight = Flight(source_id="default")
        session.add(flight)
        await session.flush()
        obj_old = DcsObject(flight_id=flight.id, acmi_id="A1", first_seen=0.0, last_seen=1.0)
        obj_new = DcsObject(flight_id=flight.id, acmi_id="A2", first_seen=0.0, last_seen=1.0)
        session.add_all([obj_old, obj_new])
        await session.flush()
        session.add_all(
            [
                Landing(
                    flight_id=flight.id, object_id=obj_old.id,
                    outcome_status="provisional",
                    created_at=now - timedelta(seconds=400),
                ),
                Landing(
                    flight_id=flight.id, object_id=obj_new.id,
                    outcome_status="provisional",
                    created_at=now - timedelta(seconds=10),
                ),
            ]
        )
        await session.commit()

    reaped = await _settle_stale_provisionals(
        session_factory, now - timedelta(seconds=300)
    )
    assert reaped == 1

    async with session_factory() as session:
        result = await session.execute(
            select(Landing).order_by(Landing.object_id)
        )
        rows = result.scalars().all()
    assert rows[0].outcome_status == "final"
    assert rows[1].outcome_status == "provisional"


def test_approach_analysis_from_dict_rejects_malformed_json() -> None:
    """Issue #44: a corrupt stored approach_track must fail loudly, not with an
    opaque TypeError deep in the grader."""
    from app.grading.deviations import ApproachAnalysis

    with pytest.raises(ValueError):
        ApproachAnalysis.from_dict({"samples": "not a list"})
    with pytest.raises(ValueError):
        ApproachAnalysis.from_dict({"samples": [{"time": 1.0}]})


async def test_regrade_malformed_track_returns_structured_error(tmp_path) -> None:
    """Issues #44/#42: a corrupt approach_track yields the standard error
    envelope (422 / MALFORMED_APPROACH_TRACK) instead of a raw 500."""
    from app.api.main import create_app
    from app.models.entities import DcsObject, Flight, Landing
    from tests.test_auth import make_settings, open_client

    settings = make_settings(tmp_path, auth_token="secret")
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        sf = app.state.session_factory
        async with sf() as s:
            flight = Flight(source_id="default")
            s.add(flight)
            await s.flush()
            obj = DcsObject(
                flight_id=flight.id, acmi_id="A1", first_seen=0.0, last_seen=1.0
            )
            s.add(obj)
            await s.flush()
            landing = Landing(
                flight_id=flight.id,
                object_id=obj.id,
                outcome_status="final",
                approach_track={"samples": "not a list"},
            )
            s.add(landing)
            await s.flush()
            await s.commit()
            lid = landing.id
        async with await open_client(app) as client:
            resp = await client.post(
                f"/api/landings/{lid}/regrade",
                headers={"X-Auth-Token": "secret"},
            )
            assert resp.status_code == 422
            body = resp.json()
            assert body["error"] == "MALFORMED_APPROACH_TRACK"
            assert "message" in body


def test_land_course_falls_back_to_heading_when_the_window_is_still_turning() -> None:
    """The stabilized-final track is only trusted while it stays within a
    plausible crab of the touchdown heading. A tight pattern whose last
    seconds are still in the turn produces a track tens of degrees off the
    runway -- exactly the contamination the whole-approach bearing suffered
    from -- so the heading takes over (Issue #26 / MAX_PLAUSIBLE_CRAB_DEG)."""
    # Ground track due north, heading 120: 120 deg apart, far past any crab.
    samples = [
        TrackSample(time=0.0, latitude=34.990, longitude=140.0),
        TrackSample(time=10.0, latitude=34.995, longitude=140.0),
        TrackSample(time=20.0, latitude=35.000, longitude=140.0),
    ]
    assert estimate_course_deg(samples, 120.0, kind="land") == pytest.approx(120.0)

    # A believable 20 deg crab still yields the track, not the heading.
    assert estimate_course_deg(samples, 20.0, kind="land") == pytest.approx(
        0.0, abs=0.5
    )


def test_code_defaults_agree_with_the_shipped_yaml() -> None:
    """``_DEFAULTS`` and ``config/grading.yaml`` must carry the same numbers.

    This is not tidiness. ``load_grading_config()`` falls back to ``_DEFAULTS``
    without a word when the configured path is missing, and in production it
    IS missing -- the container mounts an empty directory over /app/config, so
    the defaults in code are the live configuration and the YAML is inert.
    Any value that lives only in the YAML is therefore silently absent from
    the running server.

    That is how ``lso_grading.factors`` shipped as ``{}``: every carrier
    landing came out "OK" with the comment "On centerline, on glidepath, on
    speed." because not one factor could fire. No test noticed, because every
    LSO test loads the YAML (``CONFIG`` above) and none exercised the path
    production actually runs.

    Compares thresholds only. Prose (``details``) is deliberately kept in the
    YAML alone, so it is excluded rather than duplicated.

    LSO factors that the YAML only DECLARES -- the ones marked
    ``enabled: false`` with no threshold, so the UI could list them -- are
    allowed to be absent from the defaults, because no grade can depend on
    them. That exemption is not taken on trust: it is proved per factor
    below, so adding a real threshold to one of them fails this test.
    """
    import yaml

    from app.grading.config import _DEFAULTS

    with open(GRADING_YAML, encoding="utf-8") as stream:
        shipped = yaml.safe_load(stream)

    PROSE = {"details"}
    #: Keys the LSO detectors actually read off a factor.
    ACTIONABLE = {
        "gs_deviation_m", "speed_ratio", "lateral_deviation_m",
        "speed_range_ms", "auto", "extra_descent_ms",
    }

    yaml_factors = shipped["lso_grading"]["factors"]
    declaration_only = set()
    for name, cfg in yaml_factors.items():
        if name in _DEFAULTS["lso_grading"]["factors"]:
            continue
        actionable = ACTIONABLE & set(cfg)
        assert not actionable and cfg.get("enabled") is False, (
            f"lso_grading.factors.{name} is absent from _DEFAULTS but could still "
            f"change a grade (enabled={cfg.get('enabled')!r}, keys={sorted(actionable)}). "
            "Production reads the defaults, so copy it across."
        )
        declaration_only.add(name)
    for name in declaration_only:
        yaml_factors.pop(name)

    def compare(defaults, yaml_side, path: str, mismatches: list[str]) -> None:
        if isinstance(defaults, dict) and isinstance(yaml_side, dict):
            for key in sorted(set(defaults) | set(yaml_side)):
                if key in PROSE:
                    continue
                here = f"{path}.{key}" if path else key
                if key not in defaults:
                    mismatches.append(f"{here}: missing from _DEFAULTS (yaml has {yaml_side[key]!r})")
                elif key not in yaml_side:
                    mismatches.append(f"{here}: missing from grading.yaml (defaults have {defaults[key]!r})")
                else:
                    compare(defaults[key], yaml_side[key], here, mismatches)
        elif defaults != yaml_side:
            mismatches.append(f"{path}: defaults={defaults!r} yaml={yaml_side!r}")

    mismatches: list[str] = []
    for section in (
        "geometry", "approach", "detection", "land_grading", "lso_grading", "aoa_bands"
    ):
        compare(_DEFAULTS[section], shipped[section], section, mismatches)
    assert not mismatches, "code defaults and grading.yaml disagree:\n  " + "\n  ".join(mismatches)


def test_carrier_grading_still_works_when_the_yaml_is_missing() -> None:
    """The production path: no config file at all, only the code defaults.

    Every other LSO test loads the YAML, so an empty ``factors`` table was
    invisible to the suite while being exactly what the live server ran.
    """
    from app.grading.config import GradingConfig

    defaults_only = GradingConfig({})
    assert defaults_only.lso_grading["factors"], "no factor can fire without thresholds"

    high = grade_carrier_approach(_carrier_event_analysis(gs_offset_m=6.0), defaults_only)
    assert [f.name for f in high.factors] == ["HIGH"]
    assert high.grade == "OK-"

    clean = grade_carrier_approach(_carrier_event_analysis(), defaults_only)
    assert clean.factors == []
    assert clean.grade == "OK"


def _carrier_event_analysis(**kwargs):
    event = _carrier_event(**kwargs)
    return build_approach_analysis(event, CONFIG.carrier_glideslope_deg)


def test_carrier_course_prefers_the_touchdown_heading_over_the_track() -> None:
    """On the boat the aircraft de-crabs onto the angled deck at the ramp, so
    the heading reads the deck course even through a turn onto final."""
    samples = [
        TrackSample(time=0.0, latitude=34.990, longitude=140.0),
        TrackSample(time=10.0, latitude=34.995, longitude=140.0),
        TrackSample(time=20.0, latitude=35.000, longitude=140.0),
    ]
    assert estimate_course_deg(samples, 9.0, kind="carrier") == pytest.approx(9.0)


# ---------------------------------------------------------------------------
# What the grader is allowed to have an opinion about
# ---------------------------------------------------------------------------


def test_a_component_that_could_not_be_measured_carries_no_score() -> None:
    """Unmeasurable is not "average".

    A neutral 50 reads as a verdict -- "we looked, it was middling" -- on
    something nobody measured, and it lands at a fifth to a quarter of the
    weight. Across 403 production land landings it was doing that to 216
    glideslope components, 82 centerline and 39 speed. The component has to
    drop out of the weighted mean instead, saying why.
    """
    from app.grading.deviations import DeviationSample

    # Short final inside the 200 m distance floor: no approach angle to
    # derive, but a real approach segment exists (40 m AGL, above the
    # 100 ft minimum-flight gate) and a reference speed to judge. The
    # drop-out must not need an airframe class to trigger.
    touchdown_time = 100.0
    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=2.0,
        touchdown_descent_rate_ms=0.5,
        airframe="TF-51D",  # not rotary: the drop-out must not need a class
        samples=[
            DeviationSample(
                time=touchdown_time - 8.0 + i * 0.25,
                distance_to_go=150.0,
                glideslope_deviation=1.0,
                centerline_deviation=0.4,
                speed=2.0,
                agl=40.0,
            )
            for i in range(32)
        ],
    )
    result = grade_land_landing(analysis, CONFIG)

    glideslope = next(c for c in result.components if c.name == "glideslope")
    assert glideslope.score is None
    assert glideslope.evidence["unscored_reason"] == "not-measured"
    assert result.metrics["unmeasured_components"] == ["glideslope"]
    # 残った項目だけで正規化する: 測れなかったことが減点になっていない。
    assert result.metrics["measured_weight"] == pytest.approx(0.75)
    measured = [c for c in result.components if c.score is not None]
    expected = sum(c.score * c.weight for c in measured) / 0.75
    assert result.score == pytest.approx(expected, abs=0.05)


def test_the_touchdown_speed_reference_is_never_the_touchdown_itself() -> None:
    """A recording that caught only the touchdown cannot judge its speed.

    The old fallback averaged "all samples", which includes the touchdown
    sample -- so with a single-sample track the reference WAS the number
    being judged, the ratio came out 1.00, and the component scored 100 for
    a landing whose approach was never recorded. 37 of 403 production
    landings hold exactly one approach sample.
    """
    from app.grading.deviations import DeviationSample

    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=100.0,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=1.0,
        airframe="F-16C_50",
        samples=[
            DeviationSample(
                time=100.0,
                distance_to_go=0.0,
                glideslope_deviation=0.0,
                centerline_deviation=0.0,
                speed=70.0,
                agl=0.5,
            )
        ],
    )
    result = grade_land_landing(analysis, CONFIG)

    speed = next(c for c in result.components if c.name == "touchdown_speed")
    assert speed.score is None
    assert speed.evidence["speed_ratio"] is None
    assert speed.evidence["speed_reference"] == "none"


def test_a_landing_nobody_recorded_the_approach_of_gets_no_grade() -> None:
    """Renormalising the weights is right up to a point, and past it the
    number stops being a grade: with only the descent rate left, a smooth
    touchdown scored 100/A for an approach that was never recorded."""
    from app.grading.deviations import DeviationSample

    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=100.0,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=0.3,  # very smooth -> descent_rate 100
        airframe="F-16C_50",
        samples=[
            DeviationSample(
                time=100.0,
                distance_to_go=0.0,
                glideslope_deviation=0.0,
                centerline_deviation=None,
                speed=70.0,
                agl=0.5,
            )
        ],
    )
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["measured_components"] == ["descent_rate"]
    assert result.metrics["measured_weight"] == pytest.approx(0.30)
    assert result.metrics["graded"] is False
    assert result.grade is None
    assert result.score is None
    assert "成績を付けていません" in result.comment


def test_rotary_wing_speed_and_glidepath_are_measured_but_not_scored() -> None:
    """The touchdown/approach speed ratio and the 3 deg reference slope are
    fixed-wing quantities. A helicopter decelerates to the hover, so the
    ratio is undefined by construction -- production rotary landings ran
    0.17-1.39 with a median of 0.57 and 84 of 130 scored <= 30 -- and its
    approach angle has no published reference to judge against. Both are
    reported and left out of the score."""
    helicopter = grade_land_landing(
        _pattern_analysis(
            airframe="UH-1H",
            downwind_speed_ms=40.0,
            final_speed_ms=25.0,
            touchdown_speed_ms=3.0,
            touchdown_descent_ms=0.4,
        ),
        CONFIG,
    )

    speed = next(c for c in helicopter.components if c.name == "touchdown_speed")
    glideslope = next(c for c in helicopter.components if c.name == "glideslope")
    assert speed.score is None and glideslope.score is None
    for component in (speed, glideslope):
        assert (
            component.evidence["unscored_reason"] == "not-applicable-to-airframe-class"
        )
    # 測定値そのものは根拠として残す (採点しないだけ)。
    assert speed.evidence["speed_ratio"] is not None
    assert "採点していません" in helicopter.comment

    # 同じ軌跡を戦闘機で飛べば、どちらも採点される。
    fighter = grade_land_landing(_pattern_analysis(airframe="F-16C_50"), CONFIG)
    assert all(c.score is not None for c in fighter.components)


def test_the_speed_reference_is_the_speed_held_on_final_not_the_whole_final() -> None:
    """The bands are a tolerance around a speed that was HELD.

    The final now starts at the roll-out or the 1000 ft gate, which on a
    straight-in is a minute and several km out, so averaging all of it
    includes the deceleration onto approach speed and reads high. Measured
    over 165 production fixed-wing landings, the whole-final mean put the
    median ratio at 0.87 -- under the 0.88 "on speed" floor -- against 0.91
    over the last 10 s.
    """
    from app.grading.config import apply_config_overrides
    from app.grading.deviations import DeviationSample

    # A straight-in from above the 1000 ft gate (so the final is cut at the
    # gate, as on a real one), decelerating 120 -> 80 m/s and touching down
    # at 78: on speed against what it settled on, slow against the average
    # of a final that still holds the deceleration.
    touchdown_time = 200.0
    import math

    tan_slope = math.tan(math.radians(3.0))
    samples = []
    for step in range(121):
        fraction = step / 120.0
        dtg = 8000.0 * (1.0 - fraction)
        # 120 kt-ish inbound, slowed onto approach speed in the middle third,
        # then held at 80 for the last ~20 s.
        speed = 120.0 - 40.0 * min(1.0, max(0.0, (fraction - 0.5) / 0.35))
        samples.append(
            DeviationSample(
                time=touchdown_time - 120.0 + step,
                distance_to_go=dtg,
                glideslope_deviation=0.0,
                centerline_deviation=0.0,
                speed=speed,
                agl=dtg * tan_slope,
                signed_distance_to_go=dtg,
            )
        )
    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=78.0,
        touchdown_descent_rate_ms=1.5,
        airframe="F-16C_50",
        samples=samples,
    )

    held = grade_land_landing(analysis, CONFIG)
    speed = next(c for c in held.components if c.name == "touchdown_speed")
    assert speed.evidence["mean_approach_speed_ms"] == pytest.approx(80.0, abs=1.0)
    assert speed.score == pytest.approx(100.0)

    # 窓を長く取れば減速区間が混ざり、同じ着陸が「遅い」に転ぶ。
    whole = grade_land_landing(
        analysis,
        apply_config_overrides(
            CONFIG, {"land_grading": {"speed_reference_window_s": 300.0}}
        ),
    )
    whole_speed = next(c for c in whole.components if c.name == "touchdown_speed")
    assert whole_speed.evidence["mean_approach_speed_ms"] > 95.0
    assert whole_speed.evidence["verdict"] == "slow"
    assert whole_speed.score < 50.0


def test_a_carrier_grade_says_which_geometry_produced_it() -> None:
    """Every LSO deviation is measured against the ramp, so the grade is only
    worth what the geometry is -- and both weak cases were invisible in it.

    Nothing pinned this metric when it was added, so the values were free to
    drift or vanish silently.
    """
    from app.grading.carriers import FlolsGeometry

    # No entry for the ship: distances are referenced to the touchdown point.
    fallback = grade_carrier_approach(_carrier_event_analysis(), CONFIG)
    assert fallback.metrics["geometry_confidence"] == "fallback"
    assert fallback.metrics["flols_geometry"]["source"] == "touchdown_reference_fallback"

    geometry = FlolsGeometry(
        key="stennis",
        deck_altitude_m=19.5,
        ramp_along_m=-140.0,
        ramp_lateral_m=-10.0,
        glideslope_deg=3.5,
        landing_course_offset_deg=9.0,
        beam_width_m=12.0,
        validated=False,
    )
    analysis = _carrier_event_analysis()
    analysis.geometry = geometry.as_dict()
    assert (
        grade_carrier_approach(analysis, CONFIG).metrics["geometry_confidence"]
        == "unvalidated"
    )

    # And the only branch the shipped config can never produce today.
    analysis.geometry = {**geometry.as_dict(), "validated": True}
    assert (
        grade_carrier_approach(analysis, CONFIG).metrics["geometry_confidence"]
        == "validated"
    )


def test_no_shipped_carrier_entry_claims_to_be_validated() -> None:
    """Guards the comment in lso_grader: "validated" is unreachable from the
    file we ship. If someone adds measured geometry, this test is where they
    find out the claim needs updating."""
    from app.grading.carriers import load_carrier_geometry_book
    from tests.conftest import REPO_ROOT

    book = load_carrier_geometry_book(REPO_ROOT / "config" / "carriers.yaml")
    for _name, _type, geometry in book._entries.values():
        assert not geometry.validated, (
            f"{geometry.key} now claims validated geometry -- update the "
            "geometry_confidence comment in lso_grader.py"
        )


# ---------------------------------------------------------------------------
# Minimum-flight gate: a hop is not an approach
# ---------------------------------------------------------------------------


def _hop_analysis(*, agl_m: float, airframe: str = "UH-1H") -> "ApproachAnalysis":
    """A helicopter that lifts to ``agl_m`` for a few seconds and sets down.

    Gentle and on the centerline, so descent-rate + centerline alone would
    score 100 -- the exact case that used to come out an A.
    """
    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 100.0
    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=3.0,
        touchdown_descent_rate_ms=0.4,
        airframe=airframe,
        samples=[
            DeviationSample(
                time=touchdown_time - 5.0 + i * 0.25,
                distance_to_go=10.0,
                glideslope_deviation=1.0,
                centerline_deviation=0.3,
                speed=3.0,
                agl=agl_m,
            )
            for i in range(20)
        ],
    )


def test_a_hop_that_never_reaches_100ft_gets_no_grade() -> None:
    """A few metres up and straight back down is not an approach.

    Before the minimum-flight gate this scored 100/A on descent rate +
    centerline keeping (rotary weight 0.55 clears the 0.5 coverage floor).
    The components and evidence stay; the grade must not.
    """
    result = grade_land_landing(_hop_analysis(agl_m=5.0), CONFIG)

    assert result.metrics["max_agl_m"] == pytest.approx(5.0)
    assert result.metrics["graded"] is False
    assert result.metrics["ungraded_reason"] == "insufficient-flight"
    assert result.grade is None
    assert result.score is None
    # The touchdown itself is still described; only the verdict is withheld.
    assert "成績を付けていません" in result.comment
    assert "100 ft" in result.comment
    # Components are kept for evidence, not zeroed.
    by_name = {c.name: c for c in result.components}
    assert by_name["descent_rate"].score == pytest.approx(100.0)
    assert by_name["centerline"].score == pytest.approx(100.0)


def test_the_same_hop_above_100ft_is_graded() -> None:
    """Control: the gate is about the amount of flying, not the airframe."""
    result = grade_land_landing(_hop_analysis(agl_m=40.0), CONFIG)

    assert result.metrics["max_agl_m"] == pytest.approx(40.0)
    assert result.metrics["graded"] is True
    assert result.metrics["ungraded_reason"] is None
    assert result.grade is not None
    assert result.score is not None


def test_the_minimum_flight_gate_can_be_disabled() -> None:
    """Setting ``min_flight_agl_m`` to 0 restores the old behaviour."""
    from app.grading.config import apply_config_overrides

    config = apply_config_overrides(CONFIG, {"land_grading": {"min_flight_agl_m": 0}})
    result = grade_land_landing(_hop_analysis(agl_m=5.0), config)

    assert result.metrics["graded"] is True
    assert result.grade == "A"
    assert result.score == pytest.approx(100.0)


def test_a_hop_reports_insufficient_flight_even_when_coverage_is_also_short() -> None:
    """The flight gate is the more fundamental reason: with a single sample
    the coverage floor would already withhold the grade, but a hop that
    never flew must say so rather than blame the recording."""
    from app.grading.deviations import ApproachAnalysis, DeviationSample

    touchdown_time = 100.0
    analysis = ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=70.0,
        touchdown_descent_rate_ms=0.3,
        airframe="F-16C_50",
        samples=[
            DeviationSample(
                time=touchdown_time - 2.0,
                distance_to_go=10.0,
                glideslope_deviation=0.0,
                centerline_deviation=None,
                speed=70.0,
                agl=4.0,
            ),
            DeviationSample(
                time=touchdown_time,
                distance_to_go=0.0,
                glideslope_deviation=0.0,
                centerline_deviation=None,
                speed=70.0,
                agl=0.5,
            ),
        ],
    )
    result = grade_land_landing(analysis, CONFIG)

    assert result.metrics["ungraded_reason"] == "insufficient-flight"
    assert result.grade is None


# ---------------------------------------------------------------------------
# Break kinematics: the G actually pulled in the break, measured not scored
# ---------------------------------------------------------------------------


def test_break_g_is_read_off_the_turn() -> None:
    """A 9 deg/s break at 90 m/s is a 1.75 G level turn:
    n = sqrt(1 + (v * omega / g)^2). The circuit fixture integrates exactly
    that, so the number the metrics report is checkable by hand."""
    import math

    from app.grading.kinematics import G0, annotate_kinematics
    from app.grading.pattern import pattern_metrics, segment_approach

    analysis = _circuit_with_curved_base(initial_s=20.0)
    annotate_kinematics(analysis)
    metrics = pattern_metrics(analysis, segment_approach(analysis, CONFIG.land_grading))

    omega = math.radians(9.0)
    expected = math.sqrt(1.0 + (90.0 * omega / G0) ** 2)
    assert metrics["break_max_load_factor"] == pytest.approx(expected, rel=0.05)
    assert metrics["break_sustained_load_factor"] == pytest.approx(expected, rel=0.05)
    # A fixture turning at a constant rate holds constant G: no wobble.
    assert metrics["break_load_factor_std"] < 0.05
    assert metrics["break_sustained_s"] > 10.0
    # The fixture's track angle sweeps through +168 deg (lateral grows
    # positive: right-hand in this frame). The break LEG starts only once the
    # track is initial_align_deg (20) off the initial and its angles are
    # smoothed over 2 s, so the change summed over the leg is short of the
    # full sweep -- but it is the turn, not a wrapped fragment of it.
    assert 120.0 < metrics["break_heading_change_deg"] <= 170.0
    assert metrics["break_mean_turn_rate_deg_s"] == pytest.approx(9.0, rel=0.25)
    assert metrics["break_entry_speed_ms"] == pytest.approx(90.0)
    assert metrics["break_entry_agl_m"] == pytest.approx(460.0, abs=1.0)
    # The break starts once the aircraft has flown through the aiming point.
    assert metrics["break_start_along_m"] < 0.0
    # No Roll in the synthetic record: bank is not invented from the G.
    assert metrics["break_max_bank_deg"] is None


def test_break_g_reaches_the_grade_metrics_and_the_comment() -> None:
    analysis = _circuit_with_curved_base(initial_s=20.0)
    result = grade_land_landing(analysis, CONFIG)
    assert result.metrics["pattern_break_max_load_factor"] == pytest.approx(1.75, abs=0.1)
    assert "ブレイクは最大 1.8 G" in result.comment
    # The sustained mean sits right on 1.75 and rounds either way.
    assert re.search(r"定常 1\.[78] G ±", result.comment)
    # The G is evidence, not a score: the pattern sub-scores are unchanged.
    pattern = next(c for c in result.components if c.name == "pattern")
    assert set(pattern.evidence["sub_scores"]) <= {
        "alignment", "break_altitude", "downwind_course", "downwind_altitude"
    }


def test_recorded_bank_is_reported_next_to_the_derived_g() -> None:
    analysis = _circuit_with_curved_base(initial_s=20.0)
    for sample in analysis.samples:
        sample.roll = -55.0
    # A corrupt attitude sample (seen in real recordings: Roll of 13000 deg
    # on the ground) must not become the maximum bank.
    analysis.samples[0].roll = 13605.0
    metrics = grade_land_landing(analysis, CONFIG).metrics
    assert metrics["pattern_break_max_bank_deg"] == pytest.approx(55.0)
    assert metrics["pattern_break_mean_bank_deg"] == pytest.approx(55.0)


def test_a_regrade_of_an_old_track_gains_the_g_series() -> None:
    """Rows graded before the kinematics existed hold no load factors. A
    re-grade derives them from the stored positions, so the chart and the
    break metrics appear without re-parsing any ACMI."""
    from app.grading.deviations import ApproachAnalysis

    stored = _circuit_with_curved_base(initial_s=20.0).as_dict()
    for row in stored["samples"]:
        row.pop("load_factor")
        row.pop("turn_rate_deg_s")
    rebuilt = ApproachAnalysis.from_dict(stored)
    assert all(s.load_factor is None for s in rebuilt.samples)
    result = grade_land_landing(rebuilt, CONFIG)
    assert result.metrics["pattern_break_max_load_factor"] is not None
    served = rebuilt.as_dict()["samples"]
    assert sum(1 for s in served if s["load_factor"] is not None) > len(served) // 2


def test_a_straight_in_carries_a_one_g_series_and_no_break_metrics() -> None:
    result = grade_land_landing(_straight_in_analysis(), CONFIG)
    assert "pattern_break_max_load_factor" not in result.metrics
    assert "ブレイク" not in result.comment


# ---------------------------------------------------------------------------
# Where the break leg starts and ends (pattern.BreakBounds)
# ---------------------------------------------------------------------------


def _circuit_from_plan(
    plan: list[tuple[float, float]],
    *,
    start_angle_deg: float = 0.0,
    speed_ms: float = 90.0,
    step_s: float = 0.25,
    downwind_s: float = 15.0,
    agl_m: float = 460.0,
) -> "ApproachAnalysis":
    """A circuit flown from a plan of ``(seconds, turn rate deg/s)`` legs.

    The plan is everything BEFORE the downwind, starting on a track angle
    of ``start_angle_deg`` (0 = the landing direction). A level downwind of
    ``downwind_s`` follows at whatever angle the plan ended on, then a
    descending base turn all the way round to final and a 20 s final. All
    turns are integrated exactly, like :func:`_circuit_with_curved_base`,
    so the break's duration and heading change are known to the test.
    """
    import math

    from app.grading.deviations import ApproachAnalysis, DeviationSample

    angle = start_angle_deg
    dtg = 0.0
    lateral = 0.0
    agl = agl_m
    time = 0.0
    samples: list[DeviationSample] = []

    def add() -> None:
        samples.append(
            DeviationSample(
                time=time,
                distance_to_go=max(dtg, 0.0),
                glideslope_deviation=None,
                centerline_deviation=lateral,
                speed=speed_ms,
                agl=agl,
                signed_distance_to_go=dtg,
            )
        )

    def advance(track_angle: float) -> None:
        nonlocal dtg, lateral
        radians = math.radians(track_angle)
        dtg -= speed_ms * step_s * math.cos(radians)
        lateral += speed_ms * step_s * math.sin(radians)

    for seconds, rate in plan:
        for _ in range(int(round(seconds / step_s))):
            add()
            advance(angle)
            angle += rate * step_s
            time += step_s
    for _ in range(int(downwind_s / step_s)):
        add()
        advance(angle)
        time += step_s
    # Base turn: keep turning the same way round to the landing direction.
    remaining = (-angle) % 360.0
    while remaining > 0.0:
        add()
        advance(angle)
        turned = min(8.0 * step_s, remaining)
        angle += turned
        remaining -= turned
        agl = max(agl - 3.0 * step_s, 60.0)
        time += step_s
    for _ in range(int(20.0 / step_s)):
        add()
        advance(angle)
        agl = max(agl - 3.0 * step_s, 5.0)
        time += step_s
    touchdown_time = time
    add()
    return ApproachAnalysis(
        kind="land",
        outcome="full_stop",
        glideslope_deg=3.0,
        course_deg=0.0,
        touchdown_time=touchdown_time,
        touchdown_speed_ms=speed_ms * 0.92,
        touchdown_descent_rate_ms=1.6,
        approach_pattern="overhead",
        airframe="F-16C_50",
        samples=samples,
    )


def _break_of(analysis: "ApproachAnalysis") -> dict:
    from app.grading.kinematics import annotate_kinematics
    from app.grading.pattern import pattern_metrics, segment_approach

    annotate_kinematics(analysis)
    return pattern_metrics(analysis, segment_approach(analysis, CONFIG.land_grading), CONFIG.land_grading)


def test_a_two_stage_break_is_the_big_turn_not_the_adjustment() -> None:
    """A third of the real breaks here are flown as a 130-150 deg break, a
    pause, then a gentle turn onto the downwind. The break is the big turn;
    the "last continuous turn" rule would have reported the 30 deg tail."""
    circuit = _circuit_from_plan([(10.0, 0.0), (14.0, 10.0), (8.0, 0.0), (6.0, 5.0)])
    metrics = _break_of(circuit)
    assert metrics["break_judged"] is True
    assert metrics["break_duration_s"] == pytest.approx(14.0, abs=2.5)
    assert 125.0 <= metrics["break_heading_change_deg"] <= 150.0
    # It started at the roll-in off the initial, ~10 s into the record.
    assert metrics["break_start_time"] == pytest.approx(10.0, abs=2.5)


def test_the_break_is_the_last_turn_of_at_least_ninety_degrees() -> None:
    """A big turn, half a minute straight, a 50 deg adjustment onto the
    downwind: the break is the big turn, and nothing before it counts."""
    circuit = _circuit_from_plan([(12.0, 10.0), (30.0, 0.0), (5.0, 10.0)])
    metrics = _break_of(circuit)
    assert metrics["break_judged"] is True
    assert 105.0 <= metrics["break_heading_change_deg"] <= 130.0
    assert metrics["break_duration_s"] == pytest.approx(12.0, abs=2.5)
    assert metrics["break_end_time"] < 16.0


def test_a_spiral_onto_the_downwind_is_cut_to_its_last_half_turn() -> None:
    """540 deg of spiral in 54 s: what is reported is the final ~210 deg,
    never the whole orbit -- entries "at 20,097 ft" came from legs like it."""
    circuit = _circuit_from_plan([(54.0, 10.0)])
    metrics = _break_of(circuit)
    assert metrics["break_judged"] is True
    assert 150.0 <= abs(metrics["break_heading_change_deg"]) <= 210.0
    assert metrics["break_duration_s"] <= 60.0


def test_a_forty_five_degree_join_is_reported_but_not_judged() -> None:
    # The straight run before the join is kept shorter than the downwind:
    # at 135 deg it sits inside the downwind cone, and the leg finder takes
    # the LONGEST non-turning run there as the downwind.
    circuit = _circuit_from_plan([(10.0, 0.0), (9.0, 5.0)], start_angle_deg=135.0)
    metrics = _break_of(circuit)
    assert metrics["break_duration_s"] is not None
    assert abs(metrics["break_heading_change_deg"]) < 90.0
    assert metrics["break_judged"] is False
    pattern = next(c for c in grade_land_landing(circuit, CONFIG).components if c.name == "pattern")
    assert "break_altitude" not in pattern.evidence["sub_scores"]


def test_a_capture_that_starts_mid_break_reports_the_bigger_turn_unjudged() -> None:
    """Landing #56: the record begins with the aircraft already 77 deg into
    its break. Neither remaining turn reaches 90 deg, so nothing is judged,
    but the leg shown is the larger turn, not the 40 deg tail."""
    circuit = _circuit_from_plan([(6.0, 10.0), (7.0, 0.0), (8.0, 5.0)], start_angle_deg=77.0)
    metrics = _break_of(circuit)
    assert metrics["break_judged"] is False
    assert 45.0 <= metrics["break_heading_change_deg"] <= 70.0
    assert metrics["break_duration_s"] == pytest.approx(6.0, abs=2.5)


def test_the_one_percent_rule_is_reported_next_to_the_g_and_never_scored() -> None:
    """Entry at 90 m/s is 175 kt, so the rule of thumb says 1.75 G; the
    fixture's 10 deg/s break pulls exactly that."""
    circuit = _circuit_from_plan([(10.0, 0.0), (17.0, 10.0)])
    result = grade_land_landing(circuit, CONFIG)
    metrics = result.metrics
    assert metrics["pattern_break_one_percent_rule_g"] == pytest.approx(1.75, abs=0.02)
    assert metrics["pattern_break_max_g_to_one_percent"] == pytest.approx(1.0, abs=0.12)
    assert re.search(r"1% ルール目標 1\.[78] G", result.comment)
    pattern = next(c for c in result.components if c.name == "pattern")
    assert "one_percent" not in " ".join(pattern.evidence["sub_scores"])


def test_the_one_percent_ratio_is_left_out_below_a_hundred_knots() -> None:
    circuit = _circuit_from_plan([(10.0, 0.0), (17.0, 10.0)], speed_ms=40.0)
    metrics = _break_of(circuit)
    assert metrics["break_one_percent_rule_g"] == pytest.approx(0.78, abs=0.02)
    assert metrics["break_max_g_to_one_percent"] is None


# ---------------------------------------------------------------------------
# Runway-anchored reference: DCS's ILS glidepath intercept, and re-anchoring
# a stored analysis on a re-grade.
# ---------------------------------------------------------------------------


def _runway_behind_touchdown(
    threshold_short_m: float = 300.0, elevation_m: float = DECK_ALTITUDE_M, **fields
):
    """A runway whose threshold is ``threshold_short_m`` before the synthetic
    touchdown point (the approach in :func:`_land_event` flies north onto
    ``LAT0``/``LON0``), by default at the altitude the samples are built on."""
    from app.detection.geometry import offset_position
    from app.runways.models import Runway

    lat, lon = offset_position(LAT0, LON0, 0.0, -threshold_short_m, 0.0)
    return Runway("Test", "36", lat, lon, elevation_m, 0.0, 2500.0, 45.0, **fields)


def test_runway_reference_is_anchored_at_the_default_aiming_point_without_an_ils() -> None:
    analysis = build_approach_analysis(_land_event(), 3.0, runway=_runway_behind_touchdown())

    assert analysis.geometry is not None
    assert analysis.geometry["kind"] == "runway"
    assert analysis.geometry["aiming_point_m"] == 300.0
    assert analysis.geometry["aiming_point_source"] == "default"
    assert "glidepath_intercept_m" not in analysis.geometry
    inbound = [s for s in analysis.samples if s.time < -5]
    for sample in inbound:
        # The synthetic approach flies 3 deg onto the touchdown point, which
        # is the 300 m aiming point here: on the reference line.
        assert sample.glideslope_deviation == pytest.approx(0.0, abs=1.5)
        assert sample.distance_to_threshold == pytest.approx(sample.distance_to_go - 300.0, abs=0.01)


def test_runway_reference_is_anchored_at_dcs_ils_glidepath_when_the_seed_has_one() -> None:
    """DCS puts this ILS 200 m past the threshold: 100 m short of where the
    synthetic approach is aimed. The reference line now ends 100 m closer to
    the aircraft, so every sample is 100 m nearer the origin and reads a
    constant 100 m * tan 3 deg ABOVE the line. The threshold distances do not
    depend on the anchor."""
    import math

    event = _land_event()
    default = build_approach_analysis(event, 3.0, runway=_runway_behind_touchdown())
    ils = build_approach_analysis(
        event, 3.0, runway=_runway_behind_touchdown(glidepath_intercept_m=200.0)
    )

    assert ils.geometry is not None
    assert ils.geometry["aiming_point_m"] == 200.0
    assert ils.geometry["aiming_point_source"] == "ils"
    assert ils.geometry["glidepath_intercept_m"] == 200.0
    expected_offset = 100.0 * math.tan(math.radians(3.0))
    for before, after in zip(default.samples, ils.samples):
        if before.time >= -5:
            continue
        assert after.distance_to_go == pytest.approx(before.distance_to_go - 100.0, abs=0.01)
        assert after.distance_to_threshold == pytest.approx(before.distance_to_threshold, abs=0.01)
        assert after.glideslope_deviation == pytest.approx(expected_offset, abs=1.5)


def test_reanchoring_a_stored_analysis_matches_building_it_on_the_new_anchor() -> None:
    """A re-grade reads the stored track back; the seed may have gained its
    ILS since. Rebuilding every origin-relative field from the stored
    threshold distances must give exactly what a fresh build gives."""
    from app.grading.deviations import reanchor_runway_reference

    event = _land_event()
    with_ils = _runway_behind_touchdown(glidepath_intercept_m=200.0)
    stored = build_approach_analysis(event, 3.0, runway=_runway_behind_touchdown())
    fresh = build_approach_analysis(event, 3.0, runway=with_ils)

    assert reanchor_runway_reference(stored, with_ils) is True
    assert stored.geometry == fresh.geometry
    for moved, built in zip(stored.samples, fresh.samples):
        assert moved.distance_to_go == pytest.approx(built.distance_to_go, abs=1e-6)
        assert moved.signed_distance_to_go == pytest.approx(built.signed_distance_to_go, abs=1e-6)
        assert moved.glideslope_deviation == pytest.approx(built.glideslope_deviation, abs=1e-6)
    # Idempotent, and silent about a runway that is not the stored one.
    assert reanchor_runway_reference(stored, with_ils) is False
    other = _runway_behind_touchdown(glidepath_intercept_m=150.0)
    other = type(other)(**{**other.__dict__, "name": "18"})
    before = [s.distance_to_go for s in stored.samples]
    assert reanchor_runway_reference(stored, other) is False
    assert [s.distance_to_go for s in stored.samples] == before


#: A strip whose seed has the field elevation 20 m below it -- Incirlik 23 is
#: 16 m above its field, McCarran 25L 30 m below -- and the ILS antenna on
#: the strip, 300 m past the threshold: where the synthetic approach is aimed.
_FIELD_BELOW_M = 20.0


def _sloping(**fields):
    return _runway_behind_touchdown(
        elevation_m=DECK_ALTITUDE_M - _FIELD_BELOW_M, glidepath_intercept_m=300.0, **fields
    )


def test_a_sloping_strip_measures_the_approach_from_its_touchdown_zone() -> None:
    """Measured from the one field elevation, every height on this approach
    read 20 m high: the reference deviation, the threshold crossing height,
    and the fitted line met the runway 380 m (20 m / tan 3 deg) short of
    where it was aimed. Measured from the strip at the glidepath origin, the
    3 deg approach onto the aim point is what it reads as."""
    from app.grading.land_grader import grade_land_landing

    event = _land_event()
    analysis = build_approach_analysis(
        event, 3.0, runway=_sloping(tdz_elevation_m=DECK_ALTITUDE_M)
    )

    assert analysis.geometry is not None
    assert analysis.geometry["aiming_point_elevation_m"] == DECK_ALTITUDE_M
    for sample in analysis.samples:
        if sample.time < -5:
            assert sample.glideslope_deviation == pytest.approx(0.0, abs=1.5)
    result = grade_land_landing(analysis, CONFIG)
    glideslope = next(c for c in result.components if c.name == "glideslope")
    tch = 300.0 * math.tan(math.radians(3.0))
    assert glideslope.evidence["threshold_crossing_height_m"] == pytest.approx(tch, abs=1.5)
    assert glideslope.evidence["aim_point_from_threshold_m"] == pytest.approx(300.0, abs=30.0)


def test_reanchoring_moves_stored_heights_onto_the_touchdown_zone() -> None:
    """Rows graded before the seed's touchdown-zone heights were used measured
    every height from the field elevation they stored. A re-grade moves them
    by the one constant between the two, and then reads exactly what a fresh
    build on the current seed reads -- and back, should the seed lose it."""
    from app.grading.deviations import ApproachAnalysis, reanchor_runway_reference

    event = _land_event()
    field = _sloping()
    strip = _sloping(tdz_elevation_m=DECK_ALTITUDE_M)
    built = build_approach_analysis(event, 3.0, runway=field)
    assert built.geometry is not None
    # As a row from before the key existed, read back from the database.
    del built.geometry["aiming_point_elevation_m"]
    stored = ApproachAnalysis.from_dict(built.as_dict())

    for runway in (strip, field):
        fresh = build_approach_analysis(event, 3.0, runway=runway)
        assert reanchor_runway_reference(stored, runway) is True
        assert stored.geometry == fresh.geometry
        for moved, rebuilt in zip(stored.samples, fresh.samples, strict=True):
            assert moved.agl == pytest.approx(rebuilt.agl, abs=0.011)
            assert moved.glideslope_deviation == pytest.approx(
                rebuilt.glideslope_deviation, abs=0.011
            )
        heights = [s.agl for s in stored.samples]
        assert reanchor_runway_reference(stored, runway) is False
        assert [s.agl for s in stored.samples] == heights


def test_the_bundled_seeds_take_the_antenna_ground_only_where_the_strip_slopes() -> None:
    """Measured on aircraft standing on the strips (production roll-outs per
    airframe against level fields; AGL recordings): Senaki 09's antenna stands
    0.45 m below a strip at the field elevation, so the field's height is
    kept there; Incirlik and Beslan rise, and McCarran 25L lies 30 m below
    the field's one elevation."""
    import json
    from pathlib import Path

    from app.runways.models import Runway

    seeds = Path(__file__).resolve().parents[2] / "config" / "runways"

    def seeded(theatre: str, airbase: str, name: str) -> Runway:
        data = json.loads((seeds / f"runways-{theatre}.json").read_text(encoding="utf-8"))
        return next(
            Runway.from_dict(r)
            for r in data["runways"]
            if r["airbase"] == airbase and r["name"] == name
        )

    senaki = seeded("Caucasus", "Senaki", "09")
    assert senaki.tdz_elevation_m is not None
    assert senaki.glidepath_origin_elevation_m == senaki.elevation_m
    for theatre, airbase, name, height in (
        ("Caucasus", "Beslan", "10", None),
        ("Syria", "Incirlik", "05", None),
        ("Syria", "Incirlik", "23", 63.88),
        ("Nevada", "McCarran International", "25L", 631.50),
    ):
        runway = seeded(theatre, airbase, name)
        assert runway.tdz_elevation_m is not None
        assert runway.glidepath_origin_elevation_m == runway.tdz_elevation_m != runway.elevation_m
        if height is not None:
            assert runway.glidepath_origin_elevation_m == pytest.approx(height, abs=0.01)
