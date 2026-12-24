"""Tests for fill_track (backend/plan_ops.py) — the timeline Fill button's pure
logic. It appends segments to a track from its current end up to ``target_end``
(the audio track's length), each spanning 4 beats when beats are given, with the
final one trimmed so the track ends exactly at ``target_end``.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_fill.py
"""

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import fill_track


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


# --- default-length filling --------------------------------------------------

def test_fill_empty_track_to_target() -> None:
    plan = plan_with()
    added = fill_track(plan, 0, target_end=12.0)

    # 5s chunks until the remainder is small: 5 + 5 + 2 = 12 exactly.
    assert len(added) == 3
    assert [s.duration_seconds for s in plan.tracks[0].segments] == [5.0, 5.0, 2.0]
    assert plan.tracks[0].duration == 12.0


def test_fill_continues_after_last_segment() -> None:
    plan = plan_with(seg('a'), seg('b'))  # already 10s long
    added = fill_track(plan, 0, target_end=13.0)

    assert [s.id for s in plan.tracks[0].segments] == ['a', 'b'] + [s.id for s in added]
    assert len(added) == 1
    assert added[0].duration_seconds == 3.0  # trimmed to the remaining space
    assert plan.tracks[0].duration == 13.0


def test_fill_stops_when_remainder_is_tiny() -> None:
    plan = plan_with(seg('a'))  # 5s
    added = fill_track(plan, 0, target_end=5.3)

    # Only 0.3s left — below MIN_DURATION, so nothing is appended.
    assert added == []
    assert len(plan.tracks[0].segments) == 1


def test_fill_noop_when_already_at_target() -> None:
    plan = plan_with(seg('a'), seg('b'))  # 10s
    assert fill_track(plan, 0, target_end=10.0) == []
    assert fill_track(plan, 0, target_end=8.0) == []  # even past the end
    assert len(plan.tracks[0].segments) == 2


def test_fill_rejects_out_of_range_track() -> None:
    plan = RenderPlan(tracks=[Track(segments=[seg('a')])])
    assert fill_track(plan, 1, target_end=10.0) == []
    assert len(plan.tracks[0].segments) == 1


def test_fill_targets_the_given_track_only() -> None:
    main = Track(segments=[seg('m1')])
    left = Track(segments=[seg('l1'), seg('l2')])
    plan = RenderPlan(tracks=[main, left])

    added = fill_track(plan, 1, target_end=14.0)
    assert len(added) == 1 and added[0].duration_seconds == 4.0
    assert plan.tracks[1].duration == 14.0
    assert plan.tracks[0].duration == 5.0  # main untouched


def test_fill_seeds_previous_end_frame() -> None:
    a = seg('a', end_image_path='a-end.png')
    plan = RenderPlan(tracks=[Track(segments=[a])])

    added = fill_track(plan, 0, target_end=10.0)
    assert len(added) == 1
    # The fresh segment picks up where 'a' ends, so the chain stays connected.
    assert added[0].start_image_path == 'a-end.png'


# --- beat-snapped filling ----------------------------------------------------

def test_fill_snaps_segments_to_beats() -> None:
    # Even beats every 0.5s → a 4-beat segment spans exactly 2.0s.
    beats = [i * 0.5 for i in range(40)]
    plan = plan_with(seg('a'))  # starts at 5.0s, on the grid
    added = fill_track(plan, 0, target_end=13.0, beats=beats)

    # 2s snapped chunks: 5→7→9→11→13 — four of them, no trimming needed.
    assert len(added) == 4
    assert all(s.duration_seconds == 2.0 for s in added)
    assert plan.tracks[0].duration == 13.0


def test_fill_snapped_final_segment_is_trimmed() -> None:
    beats = [i * 0.5 for i in range(40)]
    plan = plan_with()
    added = fill_track(plan, 0, target_end=7.0, beats=beats)

    # 2s chunks: 2 + 2 + 2 + 1 — the last is trimmed to land exactly on 7.0.
    assert [s.duration_seconds for s in added] == [2.0, 2.0, 2.0, 1.0]
    assert plan.tracks[0].duration == 7.0


def test_fill_without_beats_uses_default_duration() -> None:
    beats = [i * 0.5 for i in range(40)]
    plan = plan_with()
    added = fill_track(plan, 0, target_end=12.0, beats=None)

    assert [s.duration_seconds for s in added] == [5.0, 5.0, 2.0]


def test_fill_ignores_unusable_beats() -> None:
    # Fewer than two beats — beat_snapped_duration returns None, so the fill
    # falls back to default-length segments instead of failing.
    plan = plan_with()
    added = fill_track(plan, 0, target_end=12.0, beats=[1.0])

    assert [s.duration_seconds for s in added] == [5.0, 5.0, 2.0]