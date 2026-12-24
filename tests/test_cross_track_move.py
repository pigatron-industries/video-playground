"""Tests for move_segment_across_tracks (backend/plan_ops.py) — dragging a
timeline segment from one track onto another. The segment keeps its id,
durations and render state; it lands between two segments on the destination
track (pushing them right), and the source track closes the gap it leaves.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_cross_track_move.py
"""

import pytest

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import move_segment_across_tracks, snap_track_to_beats


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def fseg(id_: str, frames: int) -> Segment:
    """A segment with an exact frame count (beat-aligned tests need precision)."""
    return Segment(id=id_, duration_frames=frames)


def two_track_plan(main_segs, left_segs) -> RenderPlan:
    return RenderPlan(tracks=[Track(segments=list(main_segs)),
                              Track(segments=list(left_segs))])


# --- the move itself ---------------------------------------------------------

def test_move_between_tracks_pushes_destination_right() -> None:
    m1 = seg('m1', prompt='M1')
    m2 = seg('m2', prompt='M2')
    l1 = seg('l1', 3.0, prompt='L1')
    l2 = seg('l2', 4.0, prompt='L2')
    plan = two_track_plan([m1, m2], [l1, l2])

    # Move m2 (slot 1 on main) between l1 and l2 on the left track.
    assert move_segment_across_tracks(plan, 0, 'm2', 1, 1) is True
    assert [s.id for s in plan.tracks[0].segments] == ['m1']       # gap closed
    assert [s.id for s in plan.tracks[1].segments] == ['l1', 'm2', 'l2']
    # Spans re-derive from the new arrangement on each track.
    assert plan.tracks[1].span_of('m2') == (3.0, 8.0)
    assert plan.tracks[1].span_of('l2') == (8.0, 12.0)


def test_move_to_front_and_append() -> None:
    m1 = seg('m1')
    l1 = seg('l1', 3.0)
    l2 = seg('l2', 4.0)
    plan = two_track_plan([m1], [l1, l2])

    # Slot 0: before everything on the destination track.
    assert move_segment_across_tracks(plan, 0, 'm1', 1, 0) is True
    assert [s.id for s in plan.tracks[1].segments] == ['m1', 'l1', 'l2']

    # Slot past the end: clamped to an append (same-track move via the clamp).
    assert move_segment_across_tracks(plan, 1, 'm1', 1, 9) is True
    assert [s.id for s in plan.tracks[1].segments] == ['l1', 'l2', 'm1']


def test_move_into_empty_track() -> None:
    m1 = seg('m1')
    plan = two_track_plan([m1], [])

    assert move_segment_across_tracks(plan, 0, 'm1', 1, 0) is True
    assert [s.id for s in plan.tracks[0].segments] == []
    assert [s.id for s in plan.tracks[1].segments] == ['m1']


def test_render_state_travels_with_the_segment() -> None:
    m = seg('m', status='done', output_path='/clips/m.mp4', prompt='M')
    l = seg('l')
    plan = two_track_plan([m], [l])

    assert move_segment_across_tracks(plan, 0, 'm', 1, 0) is True
    moved = plan.tracks[1].segments[0]
    assert (moved.id, moved.prompt, moved.status, moved.output_path) == \
        ('m', 'M', 'done', '/clips/m.mp4')


def test_unknown_segment_or_track_rejected() -> None:
    plan = two_track_plan([seg('a'), seg('b')], [seg('c')])

    assert move_segment_across_tracks(plan, 0, 'zz', 1, 0) is False
    assert move_segment_across_tracks(plan, 5, 'a', 1, 0) is False   # no such track
    assert move_segment_across_tracks(plan, 0, 'a', -1, 0) is False
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'b']
    assert [s.id for s in plan.tracks[1].segments] == ['c']


# --- beat snapping after a cross-track move ----------------------------------

def _ends_on_beats(track: Track, beats: list[float], tol: float = 1 / 24 + 1e-3) -> bool:
    """True when every segment end sits within ``tol`` of some detected beat."""
    return all(min(abs(end - b) for b in beats) <= tol
               for _, end in (track.span_of(s.id) for s in track.segments))


def test_cross_track_move_resnaps_both_tracks() -> None:
    # Irregularly spaced beats at frame-exact positions (41, 94 and 155 frames
    # at 24fps). Both tracks start beat-aligned; moving a segment across shifts
    # boundaries off the grid on both rows.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3)]
    a = fseg('a', 41)   # ends on beat 1
    b = fseg('b', 53)   # starts at beat 1, ends on beat 2
    c = fseg('c', 41)   # on track 1: starts at 0, ends on beat 1
    e = fseg('e', 53)   # on track 1: starts at beat 1, ends on beat 2
    plan = RenderPlan(tracks=[Track(segments=[a, b]), Track(segments=[c, e])])
    assert _ends_on_beats(plan.tracks[0], beats)
    assert _ends_on_beats(plan.tracks[1], beats)

    # Move c (slot 0 on track 1) onto track 0 at slot 1 -> [a, c, b] / [e].
    assert move_segment_across_tracks(plan, 1, 'c', 0, 1) is True
    assert not _ends_on_beats(plan.tracks[0], beats)
    # Track 1's single segment e now starts at 0 and ends off-grid too.
    assert not _ends_on_beats(plan.tracks[1], beats)

    # Re-snapping each affected track (as the app does after a cross-track drop)
    # locks every boundary back onto the nearest beat in its new position.
    assert snap_track_to_beats(plan, 0, beats, start_idx=1) is True
    assert snap_track_to_beats(plan, 1, beats, start_idx=0) is True
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'c', 'b']
    assert _ends_on_beats(plan.tracks[0], beats)
    assert _ends_on_beats(plan.tracks[1], beats)


def test_cross_track_snap_leaves_earlier_slots_alone() -> None:
    # w sits deliberately off-grid before the insertion slot on the destination;
    # it must keep its duration while everything from the slot onward re-locks.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3)]
    w = fseg('w', 50)   # ends at ~2.083s — off-grid on purpose
    x = fseg('x', 61)
    m = fseg('m', 41)
    plan = RenderPlan(tracks=[Track(segments=[w, x]), Track(segments=[m])])

    # Move m onto track 0 at slot 1 -> [w, m, x]; w is before the insertion.
    assert move_segment_across_tracks(plan, 1, 'm', 0, 1) is True
    assert snap_track_to_beats(plan, 0, beats, start_idx=1) is True

    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['w', 'm', 'x']
    # w keeps its off-grid duration exactly.
    assert w.duration_frames == 50
    w_end = track.span_of('w')[1]
    assert min(abs(w_end - b) for b in beats) > 1 / 24
    # From m onward every boundary lands on a beat.
    assert track.span_of('m')[1] == pytest.approx(round(94 / 24, 3), abs=1 / 24)
    assert track.span_of('x')[1] == pytest.approx(round(155 / 24, 3), abs=1 / 24)
