"""Tests for the clip-content cap on timeline edge-resize.

Dragging a segment's right edge must not make it longer than its clip can
actually play: the available content is the clip's length minus where playback
starts within it (``clip_offset_frames``). The widget caps mid-drag using the
``clipDur``/``clipOff`` fields ``tracks_payload`` sends; the server re-applies
the same cap when the drag settles, since frame quantization or beat snapping
could otherwise push a hair past what the clip holds.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_resize_clip_cap.py
"""

import frontend.app as app
from backend.models import RenderPlan, Segment, Track
from backend.plan_ops import resize_segment
from frontend.app import clamp_duration_to_clip, tracks_payload


def _seg(frames: int = 96, offset_frames: int = 0, path: str | None = None) -> Segment:
    """A segment at the default 24fps; ``frames`` of 96 is 4s."""
    return Segment(id='s1', duration_frames=frames, clip_offset_frames=offset_frames,
                   output_path=path)


def test_tracks_payload_carries_clip_content(monkeypatch) -> None:
    monkeypatch.setitem(app._clip_duration_cache, '/c/a.mp4', 10.0)
    seg = _seg(path='/c/a.mp4', offset_frames=144)  # playback starts 6s into the clip
    plan = RenderPlan(tracks=[Track(segments=[seg])])
    s = tracks_payload(plan)[0]['segments'][0]
    assert s['clipDur'] == 10.0
    assert s['clipOff'] == 6.0


def test_tracks_payload_clip_fields_are_null_without_a_clip() -> None:
    plan = RenderPlan(tracks=[Track(segments=[_seg()])])
    s = tracks_payload(plan)[0]['segments'][0]
    assert s['clipDur'] is None
    assert s['clipOff'] == 0.0


def test_clamp_caps_at_remaining_clip_content(monkeypatch) -> None:
    monkeypatch.setitem(app._clip_duration_cache, '/c/a.mp4', 10.0)
    seg = _seg(path='/c/a.mp4', offset_frames=144)  # only the clip's 6–10s span is left
    assert clamp_duration_to_clip(seg, 8.0) == 4.0   # past the cap — trimmed to what fits
    assert clamp_duration_to_clip(seg, 2.0) == 2.0   # under the cap — untouched


def test_clamp_accounts_for_the_start_offset(monkeypatch) -> None:
    monkeypatch.setitem(app._clip_duration_cache, '/c/a.mp4', 10.0)
    no_off = _seg(path='/c/a.mp4')                   # plays from the clip's start
    late_off = _seg(path='/c/a.mp4', offset_frames=216)  # starts at 9s — only 1s left
    assert clamp_duration_to_clip(no_off, 7.0) == 7.0
    assert clamp_duration_to_clip(late_off, 7.0) == 1.0


def test_clamp_without_a_known_clip_is_uncapped() -> None:
    seg = _seg()  # no output_path — nothing to probe
    assert clamp_duration_to_clip(seg, 30.0) == 30.0


def test_clamped_drag_settles_as_an_exact_frame_count(monkeypatch) -> None:
    monkeypatch.setitem(app._clip_duration_cache, '/c/a.mp4', 10.0)
    seg = _seg(frames=120, path='/c/a.mp4', offset_frames=144)  # starts at 5s
    plan = RenderPlan(tracks=[Track(segments=[seg])])
    duration = clamp_duration_to_clip(seg, 8.0)     # the settled drag's request
    assert resize_segment(plan, 's1', duration) is True
    assert seg.duration_frames == 96               # exactly 4s at 24fps — no frame of overflow