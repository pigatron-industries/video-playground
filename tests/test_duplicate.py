"""Tests for duplicate_segment (backend/plan_ops.py) — the timeline Duplicate
button's pure logic. The copy lands immediately after its source on the same
track with a fresh id, mirroring prompt / frames / trim / clip + earlier takes
so it is playable straight away; later segments slide back to make room.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_duplicate.py
"""

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import duplicate_segment


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


def test_middle_segment_duplicated_and_tail_shifted() -> None:
    plan = plan_with(seg('a', 10.0), seg('b', 20.0))
    copy = duplicate_segment(plan, 'a')
    assert copy is not None
    assert [s.id for s in plan.tracks[0].segments] == ['a', copy.id, 'b']
    # The copy runs a -> a+10s; b slid back by one segment length.
    track = plan.tracks[0]
    assert track.span_of(copy.id) == (10.0, 20.0)
    assert track.span_of('b') == (20.0, 40.0)


def test_last_segment_duplicated() -> None:
    plan = plan_with(seg('a', 5.0))
    copy = duplicate_segment(plan, 'a')
    assert [s.id for s in plan.tracks[0].segments] == ['a', copy.id]
    assert plan.tracks[0].span_of(copy.id) == (5.0, 10.0)


def test_unknown_segment_rejected() -> None:
    plan = plan_with(seg('a'))
    assert duplicate_segment(plan, 'zz-qq') is None
    assert [s.id for s in plan.tracks[0].segments] == ['a']


def test_copy_mirrors_source_and_original_untouched() -> None:
    src = seg(
        'a', 10.0, prompt='pan left', start_image_path='s.png', end_image_path='e.png',
        status='done', output_path='/clips/abc.mp4', history=['/clips/old.mp4'],
    )
    plan = plan_with(src)

    copy = duplicate_segment(plan, 'a')
    assert copy is not None and copy.id != src.id
    # The original is untouched...
    assert (src.prompt, src.status, src.output_path) == ('pan left', 'done', '/clips/abc.mp4')
    # ...and the copy mirrors it: prompt, frames, images, clip + earlier takes.
    assert copy.duration_frames == src.duration_frames
    assert copy.prompt == 'pan left'
    assert (copy.start_image_path, copy.end_image_path) == ('s.png', 'e.png')
    assert copy.status == 'done'
    assert copy.output_path == '/clips/abc.mp4'
    assert copy.history == ['/clips/old.mp4']
    # Deep copy: mutating the copy's history must not touch the source's.
    copy.history.append('/clips/new.mp4')
    assert src.history == ['/clips/old.mp4']


def test_copy_of_unrendered_segment_starts_empty() -> None:
    src = seg('a', prompt='hold still', start_image_path='s.png', status='empty')
    plan = plan_with(src)

    copy = duplicate_segment(plan, 'a')
    assert copy.prompt == 'hold still'
    assert copy.start_image_path == 's.png'
    assert copy.status == 'empty'
    assert copy.output_path is None


def test_copy_clears_stale_error() -> None:
    src = seg('a', status='error', error='ffmpeg exploded')
    plan = plan_with(src)

    copy = duplicate_segment(plan, 'a')
    # No clip to play yet, so the copy is empty — and not marked as errored.
    assert copy.status == 'empty'
    assert copy.error is None


# --- track scoping ----------------------------------------------------------

def test_duplicate_stays_on_its_own_track() -> None:
    main = Track(segments=[seg('m1'), seg('m2')])
    left = Track(segments=[seg('l1', 3.0)])
    plan = RenderPlan(tracks=[main, left])

    copy = duplicate_segment(plan, 'l1')
    assert copy is not None
    # The copy lands right after l1 on the left track; main is untouched.
    assert [s.id for s in plan.tracks[1].segments] == ['l1', copy.id]
    assert [s.id for s in plan.tracks[0].segments] == ['m1', 'm2']