"""Tests for move_segment (backend/plan_ops.py) — the timeline reorder logic.
Segments keep their own ids, durations and render state; moving one permutes
the list order within its track and every span is re-derived from the new
arrangement.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_reorder.py
"""

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import move_segment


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