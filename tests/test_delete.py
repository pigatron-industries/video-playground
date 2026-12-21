"""Tests for remove_segment (backend/plan_ops.py) — the timeline Delete button's
pure logic. Segments carry their own durations and sit end to end from t=0 on
their track, so removing one makes later segments *on that track* slide back
automatically (spans are derived).

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_delete.py
"""

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import remove_segment


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


def test_middle_segment_removed_and_tail_slides_back() -> None:
    plan = plan_with(seg('a'), seg('b'), seg('c'))
    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'c']
    # c slid back into b's old slot: it now runs 5s -> 10s.
    assert plan.tracks[0].span_of('c') == (5.0, 10.0)
    assert plan.duration == 10.0


def test_last_segment_removed() -> None:
    plan = plan_with(seg('a'), seg('b'))
    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.tracks[0].segments] == ['a']
    assert plan.tracks[0].span_of('a') == (0.0, 5.0)


def test_first_segment_removed_moves_follower_to_front() -> None:
    plan = plan_with(seg('a'), seg('b', 6.0))
    assert remove_segment(plan, 'a') == 0
    # The follower keeps its own 6s length, now starting at t=0.
    assert [s.id for s in plan.tracks[0].segments] == ['b']
    assert plan.tracks[0].span_of('b') == (0.0, 6.0)


def test_removed_segment_keeps_others_full_state() -> None:
    keep = seg('a', prompt='hold')
    gone = seg('b', prompt='pan left', status='done', output_path='/clips/gone.mp4')
    follower = seg(
        'c', prompt='zoom in', start_image_path='s.png', end_image_path='e.png',
        status='done', output_path='/clips/zoom.mp4', history=['/clips/old.mp4'],
    )
    plan = plan_with(keep, gone, follower)

    assert remove_segment(plan, 'b') == 1
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'c']
    # The survivor is the very same object — every field kept; only its derived
    # span changed as it slid back.
    assert plan.find('c') is follower
    assert (follower.prompt, follower.status) == ('zoom in', 'done')
    assert (follower.start_image_path, follower.end_image_path) == ('s.png', 'e.png')
    assert follower.output_path == '/clips/zoom.mp4'
    assert follower.history == ['/clips/old.mp4']
    assert plan.tracks[0].span_of('c') == (5.0, 10.0)


def test_removing_only_segment_empties_track() -> None:
    plan = plan_with(seg('a', prompt='only'))
    assert remove_segment(plan, 'a') == 0
    assert plan.tracks[0].segments == []
    assert plan.duration == 0.0


def test_unknown_segment_rejected() -> None:
    plan = plan_with(seg('a'))
    assert remove_segment(plan, 'zz-qq') is None
    assert [s.id for s in plan.tracks[0].segments] == ['a']


# --- track scoping ----------------------------------------------------------

def test_delete_leaves_other_tracks_untouched() -> None:
    main = Track(segments=[seg('m1'), seg('m2')])
    left = Track(segments=[seg('l1'), seg('l2')])
    plan = RenderPlan(tracks=[main, left])

    assert remove_segment(plan, 'l1') == 0
    # Only the left track slid back; main keeps both segments and its length.
    assert [s.id for s in plan.tracks[1].segments] == ['l2']
    assert [s.id for s in plan.tracks[0].segments] == ['m1', 'm2']
    assert plan.tracks[0].duration == 10.0


def test_delete_finds_segment_on_any_track() -> None:
    # The id alone locates the track — no stale index needed from the caller.
    main = Track(segments=[seg('m1')])
    right = Track(segments=[seg('r1'), seg('r2')])
    plan = RenderPlan(tracks=[main, Track(), right])

    assert remove_segment(plan, 'r2') == 1
    assert [s.id for s in plan.tracks[2].segments] == ['r1']
    assert len(plan.tracks) == 3  # the empty middle track stays put