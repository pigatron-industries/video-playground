"""Tests for resnap_after_resize (backend/plan_ops.py) — resizing a segment with
beat snapping on keeps every later segment locked to the music: each one preserves
the *number of beats* it spanned, so slightly uneven detected intervals can't pull
its end off the grid.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_resize.py
"""

import pytest

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import _nearest_beat_index, resnap_after_resize


def fseg(id_: str, frames: int) -> Segment:
    """A segment with an exact frame count (beat-aligned tests need precision)."""
    return Segment(id=id_, duration_frames=frames)


def plan_with(*segs: Segment) -> RenderPlan:
    """A single-track plan holding the given segments."""
    return RenderPlan(tracks=[Track(segments=list(segs))])


def beat_span(track: Track, seg_id: str, beats: list[float]) -> tuple[int, int]:
    """(start, end) indices of the beats nearest a segment's edges."""
    start, end = track.span_of(seg_id)
    return (_nearest_beat_index(beats, start), _nearest_beat_index(beats, end))


def test_resize_keeps_later_segments_on_the_same_number_of_beats() -> None:
    # Unevenly spaced beats (frame positions 0, 12, 25, 44, 52, 70 at 24fps —
    # intervals of 12, 13, 19, 8 and 18 frames), so keeping a duration in
    # seconds would *not* keep its end on the grid after an earlier resize.
    beats = [round(f / 24, 3) for f in (0, 12, 25, 44, 52, 70)]
    a = fseg('a', 25)   # ends on beat idx 2
    b = fseg('b', 27)   # spans beats idx 2 -> 4 (two intervals)
    c = fseg('c', 18)   # spans beats idx 4 -> 5 (one interval)
    plan = plan_with(a, b, c)

    # Grow a so it ends on beat idx 3 (the client sends the snapped beat time).
    assert resnap_after_resize(plan, 'a', beats[3], beats) is True
    track = plan.tracks[0]
    assert a.duration_frames == 44

    # b keeps its two-beat span: it now starts at beat idx 3 and ends on beat
    # idx 5 — even though those intervals are wider than the old ones. (span_of
    # rounds each boundary to ms, so allow a frame of slack.)
    assert b.duration_frames == 26
    assert track.span_of('b')[1] == pytest.approx(beats[5], abs=1 / 24)
    assert beat_span(track, 'b', beats) == (3, 5)

    # c would need a beat past the last detection — it keeps its duration.
    assert c.duration_frames == 18


def test_resize_resnaps_off_grid_later_segments() -> None:
    # b's end (1.75s) sits between beats; its span is estimated from the nearest
    # beats (idx 2 -> 3, one interval) and re-locked onto beat 2.0 after a grows.
    beats = [0.0, 0.5, 1.0, 1.5, 2.0]
    a = fseg('a', 24)   # ends on beat idx 2
    b = fseg('b', 18)   # 0.75s — off-grid end at 1.75s
    plan = plan_with(a, b)

    assert resnap_after_resize(plan, 'a', 1.5, beats) is True
    track = plan.tracks[0]
    assert a.duration_frames == 36          # ends on beat idx 3 (1.5s)
    assert b.duration_frames == 12          # one interval later: ends on 2.0s
    assert track.span_of('b') == (1.5, 2.0)


def test_resize_without_beats_is_a_plain_resize() -> None:
    plan = plan_with(fseg('a', 24), fseg('b', 36))
    assert resnap_after_resize(plan, 'a', 2.0, []) is True
    track = plan.tracks[0]
    assert [s.duration_frames for s in track.segments] == [48, 36]


def test_resizing_the_last_segment_only_changes_it() -> None:
    beats = [0.0, 0.5, 1.0, 1.5]
    plan = plan_with(fseg('a', 24), fseg('b', 36))
    assert resnap_after_resize(plan, 'b', 1.0, beats) is True
    track = plan.tracks[0]
    assert [s.duration_frames for s in track.segments] == [24, 24]


def test_unknown_segment_returns_false() -> None:
    plan = plan_with(fseg('a', 24))
    assert resnap_after_resize(plan, 'nope', 1.0, [0.0, 0.5]) is False