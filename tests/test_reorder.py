"""Tests for move_segment (backend/plan_ops.py) — the timeline reorder logic.
Segments keep their own ids, durations and render state; moving one permutes
the list order and every span is re-derived from the new arrangement.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_reorder.py
"""

from backend.models import RenderPlan, Segment
from backend.plan_ops import move_segment


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def test_swap_two_segments_moves_content_and_durations() -> None:
    zoom = seg('zoom', 5.0, prompt='zoom')
    pan = seg('pan', 3.0, prompt='pan', status='done', output_path='/clips/pan.mp4')
    plan = RenderPlan(segments=[zoom, pan])

    assert move_segment(plan, 1, 0) is True
    # Content moved with its segment: "pan" (3s) now runs first.
    assert [s.id for s in plan.segments] == ['pan', 'zoom']
    assert plan.span_of('pan') == (0.0, 3.0)
    assert plan.span_of('zoom') == (3.0, 8.0)
    # Render state travelled with the segment.
    assert (pan.prompt, pan.status, pan.output_path) == ('pan', 'done', '/clips/pan.mp4')


def test_move_middle_to_front_among_three() -> None:
    s1 = seg('s1', 5.0, prompt='S1')
    s2 = seg('s2', 4.0, prompt='S2')
    s3 = seg('s3', 6.0, prompt='S3')
    plan = RenderPlan(segments=[s1, s2, s3])

    assert move_segment(plan, 1, 0) is True
    assert [s.id for s in plan.segments] == ['s2', 's1', 's3']
    # Durations follow their segments; spans re-derive from the new order.
    assert [s.duration_frames for s in plan.segments] == [96, 120, 144]
    assert plan.span_of('s1') == (4.0, 9.0)
    assert plan.span_of('s3') == (9.0, 15.0)


def test_move_to_end_shifts_intermediates_left() -> None:
    s1 = seg('s1', prompt='S1')
    s2 = seg('s2', prompt='S2')
    s3 = seg('s3', prompt='S3')
    plan = RenderPlan(segments=[s1, s2, s3])

    assert move_segment(plan, 0, 2) is True
    assert [s.id for s in plan.segments] == ['s2', 's3', 's1']


def test_noop_when_same_slot() -> None:
    plan = RenderPlan(segments=[seg('a'), seg('b')])
    before = [(s.id, s.prompt) for s in plan.segments]

    assert move_segment(plan, 0, 0) is False
    assert [(s.id, s.prompt) for s in plan.segments] == before


def test_out_of_range_rejected() -> None:
    plan = RenderPlan(segments=[seg('a'), seg('b')])
    assert move_segment(plan, 2, 0) is False   # from beyond last slot
    assert move_segment(plan, 0, 9) is False   # to beyond last slot
    assert move_segment(plan, -1, 0) is False  # negative
    assert [s.id for s in plan.segments] == ['a', 'b']


def test_single_segment_cannot_reorder() -> None:
    plan = RenderPlan(segments=[seg('only')])
    assert move_segment(plan, 0, 0) is False
