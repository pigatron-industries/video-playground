"""Tests for remove_clip (backend/plan_ops.py) — detaching a segment's current
clip: it moves to the front of its history (staying reachable via "Earlier
renders"), the segment goes back to empty, and the file itself is untouched.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_remove_clip.py
"""

from backend.models import Segment
from backend.plan_ops import remove_clip


def test_remove_clears_output_and_marks_empty() -> None:
    seg = Segment(duration_frames=120, output_path='/clips/abc.mp4', status='done')
    assert remove_clip(seg) is True
    assert seg.output_path is None
    assert seg.status == 'empty'


def test_remove_moves_take_to_history_front() -> None:
    seg = Segment(duration_frames=120, output_path='/clips/abc.mp4', status='done')
    remove_clip(seg)
    assert seg.history == ['/clips/abc.mp4']


def test_remove_keeps_existing_history_order() -> None:
    # The removed take lands in front of the earlier ones.
    seg = Segment(
        duration_frames=120, output_path='/clips/c.mp4', status='done',
        history=['/clips/b.mp4', '/clips/a.mp4'],
    )
    remove_clip(seg)
    assert seg.history == ['/clips/c.mp4', '/clips/b.mp4', '/clips/a.mp4']


def test_remove_clears_stale_error() -> None:
    seg = Segment(duration_frames=120, output_path='/clips/abc.mp4',
                  status='error', error='boom')
    remove_clip(seg)
    assert seg.status == 'empty'
    assert seg.error is None


def test_remove_without_clip_returns_false() -> None:
    seg = Segment(duration_frames=120)
    assert remove_clip(seg) is False
    assert seg.output_path is None
    assert seg.history == []


def test_removed_take_can_be_reassigned_from_history() -> None:
    # Round trip: remove, then pick the take back up via assign_clip.
    from backend.plan_ops import assign_clip
    seg = Segment(duration_frames=120)
    assign_clip(seg, '/clips/abc.mp4')
    remove_clip(seg)
    assert seg.status == 'empty'
    assign_clip(seg, seg.history[0])
    assert seg.output_path == '/clips/abc.mp4'
    assert seg.status == 'done'
    assert seg.history == []


def test_remove_does_not_duplicate_history_entry() -> None:
    # The current take is already listed in history (e.g. after a reassign);
    # removing it must not leave two copies.
    seg = Segment(
        duration_frames=120, output_path='/clips/a.mp4', status='done',
        history=['/clips/a.mp4'],
    )
    remove_clip(seg)
    assert seg.history == ['/clips/a.mp4']