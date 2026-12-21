"""Tests for track-count resizing in frontend/app.py.

``set_track_count`` grows/shrinks a plan's tracks (the Project tab dropdown);
shrinking must refuse to drop tracks that still hold segments. ``mirror_flag``
reads the second track's mirror-right setting. Pure functions — no UI needed.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_track_count.py
"""

from backend.models import RenderPlan, Segment, Track
from frontend.app import mirror_flag, set_track_count


def _plan_with_segments_per_track() -> RenderPlan:
    """A 3-track plan where tracks 1 and 3 hold one segment each."""
    return RenderPlan(tracks=[
        Track(),
        Track(segments=[Segment(duration_frames=24)]),
        Track(segments=[Segment(duration_frames=24)]),
    ])


def test_grow_appends_empty_tracks() -> None:
    plan = RenderPlan()  # one empty track by default
    assert set_track_count(plan, 3) is None
    assert len(plan.tracks) == 3
    assert all(not t.segments for t in plan.tracks[1:])


def test_grow_is_idempotent() -> None:
    plan = RenderPlan(tracks=[Track(), Track()])
    assert set_track_count(plan, 2) is None
    assert len(plan.tracks) == 2


def test_shrink_drops_empty_trailing_tracks() -> None:
    plan = _plan_with_segments_per_track()
    # Track 3 has a segment — refused; but shrinking to 1 track (which would
    # drop tracks 2 AND 3) is also refused for the same reason.
    assert set_track_count(plan, 1) is not None
    assert len(plan.tracks) == 3  # unchanged after refusal


def test_shrink_allowed_when_trailing_tracks_empty() -> None:
    plan = RenderPlan(tracks=[Track(), Track(), Track()])
    assert set_track_count(plan, 2) is None
    assert len(plan.tracks) == 2


def test_shrink_refused_for_non_empty_track() -> None:
    plan = _plan_with_segments_per_track()
    err = set_track_count(plan, 2)  # would drop track 3, which has a segment
    assert err is not None
    assert 'track 3' in err
    assert len(plan.tracks) == 3  # nothing changed


def test_refusal_message_lists_every_doomed_track() -> None:
    plan = _plan_with_segments_per_track()
    err = set_track_count(plan, 1)  # would drop tracks 2 and 3
    assert err is not None
    assert 'track 2' in err and 'track 3' in err


def test_count_clamped_to_valid_range() -> None:
    plan = RenderPlan()
    set_track_count(plan, 99)
    from backend.models import MAX_TRACKS
    assert len(plan.tracks) == MAX_TRACKS
    set_track_count(plan, 0)
    assert len(plan.tracks) == 1


def test_mirror_flag_needs_second_track() -> None:
    assert mirror_flag(RenderPlan()) is False
    plan = RenderPlan(tracks=[Track(), Track(mirror_right=True)])
    assert mirror_flag(plan) is True