"""Tests for remove_segment (backend/plan_ops.py) — the timeline Delete button's
pure logic. Segments carry their own durations and sit end to end from t=0, so
removing one makes later segments slide back automatically (spans are derived).

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_delete.py
"""

from backend.models import RenderPlan, Segment
from backend.plan_ops import remove_segment


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def test_middle_segment_removed_and_tail_slides_back() -> None:
    plan = RenderPlan(segments=[seg('a'), seg('b'), seg('c')])
    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.segments] == ['a', 'c']
    # c slid back into b's old slot: it now runs 5s -> 10s.
    assert plan.span_of('c') == (5.0, 10.0)
    assert plan.duration == 10.0


def test_last_segment_removed() -> None:
    plan = RenderPlan(segments=[seg('a'), seg('b')])
    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.segments] == ['a']
    assert plan.span_of('a') == (0.0, 5.0)


def test_first_segment_removed_moves_follower_to_front() -> None:
    plan = RenderPlan(segments=[seg('a'), seg('b', 6.0)])
    assert remove_segment(plan, 'a') == 0
    # The follower keeps its own 6s length, now starting at t=0.
    assert [s.id for s in plan.segments] == ['b']
    assert plan.span_of('b') == (0.0, 6.0)


def test_removed_segment_keeps_others_full_state() -> None:
    keep = seg('a', prompt='hold')
    gone = seg('b', prompt='pan left', status='done', output_path='/clips/gone.mp4')
    follower = seg(
        'c', prompt='zoom in', start_image_path='s.png', end_image_path='e.png',
        status='done', output_path='/clips/zoom.mp4', history=['/clips/old.mp4'],
    )
    plan = RenderPlan(segments=[keep, gone, follower])

    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.segments] == ['a', 'c']
    # The survivor is the very same object — every field kept; only its derived
    # span changed as it slid back.
    assert plan.get('c') is follower
    assert (follower.prompt, follower.status) == ('zoom in', 'done')
    assert (follower.start_image_path, follower.end_image_path) == ('s.png', 'e.png')
    assert follower.output_path == '/clips/zoom.mp4'
    assert follower.history == ['/clips/old.mp4']
    assert plan.span_of('c') == (5.0, 10.0)


def test_removing_only_segment_empties_plan() -> None:
    plan = RenderPlan(segments=[seg('a', prompt='only')])
    assert remove_segment(plan, 'a') == 0
    assert plan.segments == []
    assert plan.duration == 0.0


def test_unknown_segment_rejected() -> None:
    plan = RenderPlan(segments=[seg('a')])
    assert remove_segment(plan, 'zz-qq') is None
    assert [s.id for s in plan.segments] == ['a']
