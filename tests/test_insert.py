"""Tests for add_segment (backend/plan_ops.py) — the timeline Insert button's
pure logic. A fresh empty segment lands before ``before_id`` on its track (or at
the end when None), seeded with the previous segment's end frame so consecutive
segments line up; later segments slide back to make room.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_insert.py
"""

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import add_segment


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


def test_insert_before_middle_segment() -> None:
    plan = plan_with(seg('a'), seg('b'))
    new = add_segment(plan, before_id='b')

    assert new is not None and new is plan.tracks[0].segments[1]
    # Order: a, <new>, b — the selected (b) keeps its 5s, shifted later.
    assert [s.id for s in plan.tracks[0].segments] == ['a', new.id, 'b']
    assert plan.tracks[0].span_of('b') == (10.0, 15.0)


def test_insert_before_first_segment() -> None:
    plan = plan_with(seg('a'), seg('b'))
    new = add_segment(plan, before_id='a')

    # No preceding segment — the fresh one becomes the head, with nothing to seed from.
    assert [s.id for s in plan.tracks[0].segments] == [new.id, 'a', 'b']
    assert new.start_image_path is None
    assert plan.tracks[0].span_of('a') == (5.0, 10.0)


def test_insert_at_end_when_nothing_selected() -> None:
    plan = plan_with(seg('a'), seg('b'))
    new = add_segment(plan)

    # Appended after the last segment; existing ones are untouched.
    assert [s.id for s in plan.tracks[0].segments] == ['a', 'b', new.id]
    assert plan.tracks[0].span_of(new.id) == (10.0, 15.0)


def test_insert_bootstraps_empty_timeline() -> None:
    plan = RenderPlan()
    new = add_segment(plan)

    # One default-length (5s) segment forming the whole timeline.
    assert [s.id for s in plan.tracks[0].segments] == [new.id]
    assert plan.tracks[0].span_of(new.id) == (0.0, 5.0)


def test_insert_respects_custom_length() -> None:
    plan = plan_with(seg('a'))
    new = add_segment(plan, duration=3.0)

    assert new.duration_frames == 72  # 3s at the default 24fps
    assert new.duration_seconds == 3.0


def test_new_segment_seeds_previous_end_frame() -> None:
    a = seg('a', end_image_path='a-end.png')
    b = seg('b', start_image_path='stale.png')
    plan = plan_with(a, b)

    new = add_segment(plan, before_id='b')
    # The fresh segment picks up where 'a' ends, so the chain stays connected.
    assert new.start_image_path == 'a-end.png'


def test_insert_rejects_unknown_segment() -> None:
    plan = plan_with(seg('a'))
    assert add_segment(plan, before_id='zz-qq') is None
    assert [s.id for s in plan.tracks[0].segments] == ['a']


# --- track scoping ----------------------------------------------------------

def test_insert_targets_the_given_track() -> None:
    main = Track(segments=[seg('m1'), seg('m2')])
    left = Track(segments=[seg('l1')])
    plan = RenderPlan(tracks=[main, left])

    new = add_segment(plan, track_idx=1, before_id='l1')
    assert new is not None
    # The new segment lands on the left track (before l1); main is untouched.
    assert [s.id for s in plan.tracks[1].segments] == [new.id, 'l1']
    assert [s.id for s in plan.tracks[0].segments] == ['m1', 'm2']


def test_insert_seeds_from_its_own_track_only() -> None:
    # Each track seeds from its own previous segment — a main-track end frame
    # must not leak into an insert on another track.
    main = Track(segments=[seg('m1', end_image_path='main-end.png')])
    left = Track(segments=[seg('l1', start_image_path='stale.png')])
    plan = RenderPlan(tracks=[main, left])

    new = add_segment(plan, track_idx=1)
    assert new.start_image_path is None  # nothing precedes it on the left track


def test_insert_rejects_out_of_range_track() -> None:
    plan = RenderPlan(tracks=[Track(segments=[seg('a')])])
    assert add_segment(plan, track_idx=1) is None
    assert add_segment(plan, track_idx=-1) is None
    assert [s.id for s in plan.tracks[0].segments] == ['a']


def test_before_id_on_another_track_is_rejected() -> None:
    # before_id resolves within the target track only — an id living on another
    # track doesn't silently insert somewhere unexpected.
    main = Track(segments=[seg('m1')])
    left = Track(segments=[seg('l1')])
    plan = RenderPlan(tracks=[main, left])

    assert add_segment(plan, track_idx=1, before_id='m1') is None
    assert [s.id for s in plan.tracks[1].segments] == ['l1']