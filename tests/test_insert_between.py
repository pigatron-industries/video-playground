"""Tests for insert_segments (backend/plan_ops.py) — dropping files from Finder
between two existing timeline segments creates one new segment per file at the
drop boundary, pushing the existing ones right. Also covers the beat re-snap the
app applies afterwards so the shifted boundaries stay on the music.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_insert_between.py
"""

import pytest

from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import insert_segments, snap_track_to_beats


def seg(id_: str, seconds: float = 5.0, **kwargs) -> Segment:
    return Segment(id=id_, duration_frames=int(seconds * 24), **kwargs)


def fseg(id_: str, frames: int) -> Segment:
    """A segment with an exact frame count (beat-aligned tests need precision)."""
    return Segment(id=id_, duration_frames=frames)


# --- the insertion itself ----------------------------------------------------

def test_insert_between_two_segments_pushes_right() -> None:
    a = seg('a', 4.0, prompt='A')
    b = seg('b', 6.0, prompt='B')
    plan = RenderPlan(tracks=[Track(segments=[a, b])])

    created = insert_segments(plan, 0, 1, [2.0, 3.0])
    assert [s.id for s in plan.tracks[0].segments] == ['a', created[0].id,
                                                       created[1].id, 'b']
    # Durations follow the requested order; spans re-derive from the new layout.
    track = plan.tracks[0]
    assert [s.duration_seconds for s in track.segments] == [4.0, 2.0, 3.0, 6.0]
    assert track.span_of('b') == (9.0, 15.0)


def test_insert_at_front_and_append() -> None:
    a = seg('a', 4.0)
    b = seg('b', 6.0)
    plan = RenderPlan(tracks=[Track(segments=[a, b])])

    # Slot 0: before everything on the track.
    created = insert_segments(plan, 0, 0, [1.5])
    assert [s.id for s in plan.tracks[0].segments] == [created[0].id, 'a', 'b']

    # Slot past the end: clamped to an append.
    created = insert_segments(plan, 0, 9, [2.5])
    assert [s.id for s in plan.tracks[0].segments][-1] == created[0].id
    assert len(plan.tracks[0].segments) == 4


def test_insert_into_empty_track() -> None:
    plan = RenderPlan(tracks=[Track(segments=[])])
    created = insert_segments(plan, 0, 0, [5.0, 5.0])
    assert len(created) == 2
    assert [s.duration_seconds for s in plan.tracks[0].segments] == [5.0, 5.0]


def test_insert_seeds_start_frame_from_previous_segment() -> None:
    # Like add_segment, each new segment picks up the end frame of whatever now
    # sits before it — here the segment preceding the insertion point.
    a = seg('a', end_image_path='/images/a_end.png')
    b = seg('b')
    plan = RenderPlan(tracks=[Track(segments=[a, b])])

    created = insert_segments(plan, 0, 1, [2.0])
    assert created[0].start_image_path == '/images/a_end.png'


def test_insert_rejects_bad_track_or_empty_durations() -> None:
    plan = RenderPlan(tracks=[Track(segments=[seg('a')])])
    assert insert_segments(plan, 5, 0, [2.0]) == []
    assert insert_segments(plan, -1, 0, [2.0]) == []
    assert insert_segments(plan, 0, 0, []) == []
    assert [s.id for s in plan.tracks[0].segments] == ['a']


# --- beat snapping after an insertion ----------------------------------------

def _ends_on_beats(track: Track, beats: list[float], tol: float = 1 / 24 + 1e-3) -> bool:
    """True when every segment end sits within ``tol`` of some detected beat."""
    return all(min(abs(end - b) for b in beats) <= tol
               for _, end in (track.span_of(s.id) for s in track.segments))


def test_insertion_resnaps_shifted_boundaries() -> None:
    # Irregularly spaced beats at frame-exact positions (41, 94 and 155 frames
    # at 24fps). The track is beat-aligned; inserting an off-grid segment in the
    # middle pushes b's end off the grid.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3)]
    a = fseg('a', 41)   # ends on beat 1
    b = fseg('b', 53)   # starts at beat 1, ends on beat 2
    plan = RenderPlan(tracks=[Track(segments=[a, b])])
    assert _ends_on_beats(plan.tracks[0], beats)

    # Insert a 61-frame segment between them: boundaries land off-grid.
    created = insert_segments(plan, 0, 1, [61 / 24])
    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['a', created[0].id, 'b']
    assert not _ends_on_beats(track, beats)

    # Re-snapping from the insertion slot locks every boundary back onto a beat.
    assert snap_track_to_beats(plan, 0, beats, start_idx=1) is True
    assert [s.id for s in track.segments] == ['a', created[0].id, 'b']  # order kept
    assert _ends_on_beats(track, beats)


def test_insertion_snap_leaves_earlier_slots_alone() -> None:
    # w sits deliberately off-grid before the insertion point; it must keep its
    # duration while everything from the slot onward re-locks onto beats.
    beats = [0.0, round(41 / 24, 3), round(94 / 24, 3), round(155 / 24, 3)]
    w = fseg('w', 50)   # ends at ~2.083s — off-grid on purpose
    x = fseg('x', 61)
    plan = RenderPlan(tracks=[Track(segments=[w, x])])

    created = insert_segments(plan, 0, 1, [41 / 24])
    assert snap_track_to_beats(plan, 0, beats, start_idx=1) is True

    track = plan.tracks[0]
    assert [s.id for s in track.segments] == ['w', created[0].id, 'x']
    # w keeps its off-grid duration exactly.
    assert w.duration_frames == 50
    w_end = track.span_of('w')[1]
    assert min(abs(w_end - b) for b in beats) > 1 / 24
    # From the inserted segment onward every boundary lands on a beat.
    assert track.span_of(created[0].id)[1] == pytest.approx(round(94 / 24, 3),
                                                            abs=1 / 24)
    assert track.span_of('x')[1] == pytest.approx(round(155 / 24, 3), abs=1 / 24)
