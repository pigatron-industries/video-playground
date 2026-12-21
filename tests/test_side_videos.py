"""Tests for the optional left/right side videos on a Segment (landscape
projects): the model fields, their persistence in timeline.json (the save
file), and that duplicating a segment carries them over.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_side_videos.py
"""

from backend.models import RenderPlan, Segment
from backend.plan_ops import assign_clip, duplicate_segment


def test_side_videos_default_to_none() -> None:
    seg = Segment(duration_frames=120)
    assert seg.left_video_path is None
    assert seg.right_video_path is None
    assert seg.mirror_right_video is False


def test_mirror_flag_round_trips_through_save_file() -> None:
    """mirror_right_video persists in timeline.json like the side paths."""
    plan = RenderPlan(
        width=1344, height=768,  # landscape
        segments=[Segment(
            id='seg1', duration_frames=120,
            left_video_path='/proj/clips/left.mp4',
            mirror_right_video=True,
        )],
    )
    reloaded = RenderPlan.model_validate_json(plan.model_dump_json())
    seg = reloaded.get('seg1')
    assert seg is not None
    assert seg.mirror_right_video is True


def test_legacy_timeline_without_mirror_flag_loads() -> None:
    """Older save files have no mirror field; it loads as False."""
    legacy = '{"width": 768, "height": 448, "segments": ' \
             '[{"id": "seg1", "duration_frames": 120}]}'
    plan = RenderPlan.model_validate_json(legacy)
    seg = plan.get('seg1')
    assert seg is not None
    assert seg.mirror_right_video is False


def test_save_file_round_trip_keeps_side_videos() -> None:
    """timeline.json (model_dump_json / model_validate_json) carries the new
    fields, so attached side videos survive a save + reload."""
    plan = RenderPlan(
        width=1344, height=768,  # landscape
        segments=[Segment(
            id='seg1', duration_frames=120,
            left_video_path='/proj/clips/left.mp4',
            right_video_path='/proj/clips/right.mp4',
        )],
    )
    reloaded = RenderPlan.model_validate_json(plan.model_dump_json())
    seg = reloaded.get('seg1')
    assert seg is not None
    assert seg.left_video_path == '/proj/clips/left.mp4'
    assert seg.right_video_path == '/proj/clips/right.mp4'


def test_legacy_timeline_without_side_videos_loads() -> None:
    """Older save files have no left/right fields; they load with the defaults."""
    legacy = '{"width": 768, "height": 448, "segments": ' \
             '[{"id": "seg1", "duration_frames": 120}]}'
    plan = RenderPlan.model_validate_json(legacy)
    seg = plan.get('seg1')
    assert seg is not None
    assert seg.left_video_path is None
    assert seg.right_video_path is None


def test_side_videos_are_independent_of_the_center_clip() -> None:
    """Attaching side videos does not touch the main clip / render status, and
    assigning a new center take leaves them attached."""
    seg = Segment(duration_frames=120)
    seg.left_video_path = '/proj/clips/left.mp4'
    seg.right_video_path = '/proj/clips/right.mp4'

    assign_clip(seg, '/proj/clips/center.mp4')
    assert seg.output_path == '/proj/clips/center.mp4'
    assert seg.status == 'done'
    assert seg.left_video_path == '/proj/clips/left.mp4'
    assert seg.right_video_path == '/proj/clips/right.mp4'


def test_duplicate_copies_side_videos() -> None:
    src = Segment(
        id='a', duration_frames=120, status='done',
        output_path='/clips/center.mp4',
        left_video_path='/clips/left.mp4', right_video_path='/clips/right.mp4',
        mirror_right_video=True,
        render_video_path='/clips/composite.mp4',
    )
    plan = RenderPlan(segments=[src])

    copy = duplicate_segment(plan, 'a')
    assert copy is not None and copy.id != src.id
    assert copy.left_video_path == '/clips/left.mp4'
    assert copy.right_video_path == '/clips/right.mp4'
    assert copy.mirror_right_video is True
    # The copy shares the composited trio preview file (render_composite keeps
    # it on disk while any segment still references it).
    assert copy.render_video_path == '/clips/composite.mp4'
    # The original keeps its own attachments.
    assert src.left_video_path == '/clips/left.mp4'
    assert src.right_video_path == '/clips/right.mp4'
