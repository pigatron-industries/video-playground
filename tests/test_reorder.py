"""Tests for move_segment (backend/plan_ops.py) — the timeline reorder logic.
Segments keep their own ids, durations and render state; moving one permutes
the list order within its track and every span is re-derived from the new
arrangement.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_reorder.py
"""

import pytest

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import move_segment, snap_track_to_beats


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


def test_swap_two_segments_moves_content_and_durations() -> None:
    zoom = seg('zoom', 5.0, prompt='zoom')
    pan = seg('pan', 3.0, prompt='pan', status='done', output_path='/clips/pan.mp4')
    plan = plan_with(zoom, pan)

    assert move_segment(plan, 0, 1, 0) is True
    # Content moved with its segment: "pan" (3s) now runs first.
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['pan', 'zoom']
    assert track.span_of('pan') == (0.0, 3.0)
    assert track.span_of('zoom') == (3.0, 8.0)
    # Render state travelled with the segment.
    assert (pan.prompt, pan.status, pan.output_path) == ('pan', 'done', '/clips/pan.mp4')


def test_move_middle_to_front_among_three() -> None:
    s1 = seg('s1', 5.0, prompt='S1')
    s2 = seg('s2', 4.0, prompt='S2')
    s3 = seg('s3', 6.0, prompt='S3')
    plan = plan_with(s1, s2, s3)

    assert move_segment(plan, 0, 1, 0) is True
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['s2', 's1', 's3']
    # Durations follow their segments; spans re-derive from the new order.
    assert [s.duration_frames for s in track.segments] == [96, 120, 144]
    assert track.span_of('s1') == (4.0, 9.0)
    assert track.span_of('s3') == (9.0, 15.0)


def test_move_to_end_shifts_intermediates_left() -> None:
    s1 = seg('s1', prompt='S1')
    s2 = seg('s2', prompt='S2')
    s3 = seg('s3', prompt='S3')
    plan = plan_with(s1, s2, s3)

    assert move_segment(plan, 0, 0, 2) is True
    assert [s.id for s in plan.tracks[0].segments] == ['s2', 's3', 's1']


def test_noop_when_same_slot() -> None:
    plan = plan_with(seg('a'), seg('b'))
    before = [(s.id, s.prompt) for s in plan.tracks[0].segments]

    assert move_segment(plan, 0, 0, 0) is False
    assert [(s.id, s.prompt) for s in plan.tracks[0].segments] == before


def test_out_of_range_rejected() -> None:
    plan = plan_with(seg('a'), seg('b'))
    assert move_segment(plan, 0, 2, 0) is False   # from beyond last slot
    assert move_segment(plan, 0, 0, 9) is False   # to beyond last slot
    assert move_segment(plan, 0, -1, 0) is False  # negative
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'b']


def test_single_segment_cannot_reorder() -> None:
    plan = plan_with(seg('only'))
    assert move_segment(plan, 0, 0, 0) is False


# --- track scoping ----------------------------------------------------------

def test_move_targets_the_given_track_only() -> None:
    main = Track(segments=[seg('m1'), seg('m2')])
    left = Track(segments=[seg('l1'), seg('l2')])
    plan = RenderPlan(tracks=[main, left])

    assert move_segment(plan, 1, 0, 1) is True
    # Left track permuted; main untouched.
    assert [s.id for s in plan.tracks[1].segments] == ['l2', 'l1']
    assert [s.id for s in plan.tracks[0].segments] == ['m1', 'm2']


def test_out_of_range_track_rejected() -> None:
    plan = RenderPlan(tracks=[Track(segments=[seg('a'), seg('b')])])
    assert move_segment(plan, 1, 0, 1) is False   # no second track
    assert move_segment(plan, -1, 0, 1) is False
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'b']


# --- beat snapping after a reorder -------------------------------------------

def fseg(id_: str, frames: int) -> Segment:
    """A segment with an exact frame count (beat-aligned tests need precision)."""
    return Segment(id=id_, duration_frames=frames)


def _ends_on_beats(track: Track, beats: list[float], tol: float = 1 / 24 + 1e-3) -> bool:
    """True when every segment end sits within ``tol`` of some detected beat."""
    return all(min(abs(end - b) for b in beats) <= tol
               for _, end in (track.span_of(s.id) for s in track.segments))


def test_reorder_resnaps_boundaries_to_beats() -> None:
    # Irregularly spaced beats at frame-exact positions (41, 94 and 155 frames
    # at 24fps). The segments span beat-to-beat, but their lengths are not
    # multiples of one common interval — so permuting them shifts every
    # boundary off the grid.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3)]
    a = fseg('a', 41)   # ends on beat 1
    b = fseg('b', 53)   # starts at beat 1, ends on beat 2
    c = fseg('c', 61)   # starts at beat 2, ends on beat 3
    plan = plan_with(a, b, c)
    assert _ends_on_beats(plan.tracks[0], beats)

    # Move the last segment to the front: boundaries land off-grid.
    assert move_segment(plan, 0, 2, 0) is True
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['c', 'a', 'b']
    assert not _ends_on_beats(track, beats)

    # Re-snapping locks each end back onto the nearest beat in its new slot.
    assert snap_track_to_beats(plan, 0, beats) is True
    assert [s.id for s in track.segments] == ['c', 'a', 'b']  # order kept
    assert _ends_on_beats(track, beats)


def test_snap_leaves_segments_before_the_move_untouched() -> None:
    # Dragging a segment backwards leaves the slots before it alone: w sits
    # deliberately off-grid and must keep its duration, while everything from
    # the first affected slot onward re-locks onto beats.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3), 9.0]
    w = fseg('w', 50)   # ends at ~2.083s — off-grid on purpose
    x = fseg('x', 61)
    y = fseg('y', 61)
    z = fseg('z', 43)
    plan = plan_with(w, x, y, z)

    # Move y (slot 2) back to slot 1 -> [w, y, x, z]; w is before the move.
    assert move_segment(plan, 0, 2, 1) is True
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['w', 'y', 'x', 'z']

    assert snap_track_to_beats(plan, 0, beats, start_idx=min(2, 1)) is True
    # w keeps its off-grid duration exactly — its end stays far from any beat.
    assert w.duration_frames == 50
    w_end = track.span_of('w')[1]
    assert min(abs(w_end - b) for b in beats) > 1 / 24
    # From y onward every boundary lands on a beat in the new arrangement.
    assert track.span_of('y')[1] == pytest.approx(3.917, abs=1 / 24)
    assert track.span_of('x')[1] == pytest.approx(round(155 / 24, 3), abs=1 / 24)
    assert track.span_of('z')[1] == pytest.approx(9.0, abs=1 / 24)


def test_snap_is_noop_when_boundaries_already_on_beats() -> None:
    # Evenly spaced beats and durations that are exact multiples of the
    # interval: any permutation keeps boundaries on-grid, so nothing changes.
    beats = [i * 0.5 for i in range(9)]  # 0 .. 4.0
    plan = plan_with(seg('a', 1.0), seg('b', 1.5), seg('c', 1.5))

    assert move_segment(plan, 0, 2, 0) is True   # c first: 0, 1.5, 3.0, 4.0
    track = plan.tracks[0]
    assert _ends_on_beats(track, beats)
    before = [s.duration_frames for s in track.segments]
    assert snap_track_to_beats(plan, 0, beats) is False
    assert [s.duration_frames for s in track.segments] == before


def test_snap_skips_beat_that_would_squash_segment() -> None:
    # y's nearest beat (0.4) would leave it under MIN_DURATION, so the next
    # viable one (1.2) is used; z then runs past the last beat and keeps its
    # duration untouched rather than being stretched back onto an old beat.
    beats = [0.0, 0.4, 1.2]
    y = fseg('y', 14)   # ~0.583s — nearest beat 0.4 is too close to the start
    z = fseg('z', 48)   # 2.0s
    plan = plan_with(z, y)

    assert move_segment(plan, 0, 1, 0) is True   # y first
    assert snap_track_to_beats(plan, 0, beats) is True
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['y', 'z']
    # y locks onto beat 1.2 (29 frames); z is left as it was.
    assert y.duration_frames == 29
    assert track.span_of('y') == (0.0, round(29 / 24, 3))
    assert z.duration_frames == 48


def test_snap_rejects_empty_beats_and_bad_track() -> None:
    plan = plan_with(seg('a', 1.0), seg('b', 1.0))
    assert snap_track_to_beats(plan, 0, []) is False
    assert snap_track_to_beats(plan, 5, [0.0, 1.0]) is False