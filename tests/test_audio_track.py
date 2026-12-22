"""Tests for the optional audio track (kind='audio').

The audio track is a trailing plan row holding audio-only segments: it never
counts toward the video-track cap, never gets a composite slot, and its clips
are muxed into the final export instead of composited as picture. These cover
the pure helpers in frontend/app.py plus the model/render-side filters — no UI
or ffmpeg needed.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_audio_track.py
"""

import backend.storage as storage
from backend.models import RenderPlan, Segment, Track
from backend.render import composite_layout
from frontend.app import (
    audio_flag,
    audio_payload,
    compositor_slots,
    mirror_flag,
    set_audio_track,
    set_track_count,
    track_hidden,
    tracks_payload,
)


def _video_plan(n: int = 1, mirror: bool = False) -> RenderPlan:
    return RenderPlan(tracks=[
        Track(mirror_right=mirror) if i == 1 else Track() for i in range(n)
    ])


# -- model helpers ---------------------------------------------------------

def test_audio_track_property_and_video_tracks() -> None:
    plan = _video_plan(2)
    assert set_audio_track(plan, True) is None
    assert len(plan.tracks) == 3
    assert plan.audio_track is plan.tracks[2]
    assert [t.kind for t in plan.video_tracks] == ['video', 'video']


def test_set_audio_track_adds_and_removes() -> None:
    plan = _video_plan()
    set_audio_track(plan, True)
    assert audio_flag(plan) is True
    assert set_audio_track(plan, False) is None  # empty — removable
    assert audio_flag(plan) is False
    assert len(plan.tracks) == 1


def test_set_audio_track_is_idempotent() -> None:
    plan = _video_plan()
    set_audio_track(plan, True)
    set_audio_track(plan, True)  # no second audio row
    assert sum(1 for t in plan.tracks if t.kind == 'audio') == 1


def test_removing_non_empty_audio_track_refused() -> None:
    plan = _video_plan()
    set_audio_track(plan, True)
    plan.audio_track.segments.append(Segment(duration_frames=24))
    err = set_audio_track(plan, False)
    assert err is not None
    assert 'audio' in err.lower()
    assert audio_flag(plan) is True  # unchanged after refusal


# -- track count interaction ------------------------------------------------

def test_track_count_ignores_audio_track() -> None:
    plan = _video_plan()
    set_audio_track(plan, True)
    # Growing to 3 *video* tracks keeps the audio row trailing.
    assert set_track_count(plan, 3) is None
    assert [t.kind for t in plan.tracks] == ['video', 'video', 'video', 'audio']
    # Shrinking to 1 video track keeps it too.
    assert set_track_count(plan, 1) is None
    assert [t.kind for t in plan.tracks] == ['video', 'audio']


def test_shrink_refuses_non_empty_video_track_with_audio_present() -> None:
    plan = _video_plan(2)
    set_audio_track(plan, True)
    plan.video_tracks[1].segments.append(Segment(duration_frames=24))
    err = set_track_count(plan, 1)
    assert err is not None
    # The audio row survives the refusal untouched.
    assert [t.kind for t in plan.tracks] == ['video', 'video', 'audio']


# -- positional consumers filter by kind ------------------------------------

def test_mirror_flag_ignores_audio_track() -> None:
    # One video track + audio: no second *video* track, so no mirror flag.
    plan = _video_plan(1)
    set_audio_track(plan, True)
    assert mirror_flag(plan) is False


def test_track_hidden_never_hides_audio_row() -> None:
    plan = _video_plan(3, mirror=True)
    set_audio_track(plan, True)
    audio_idx = len(plan.tracks) - 1
    assert track_hidden(audio_idx, plan) is False
    # The mirrored-over right video row is still hidden.
    assert track_hidden(2, plan) is True


def test_compositor_slots_exclude_audio_track() -> None:
    plan = _video_plan(1)
    set_audio_track(plan, True)
    slots = compositor_slots(plan)
    assert [s['label'] for s in slots] == ['Main']  # audio gets no slot


# -- soundtrack payload (compositor preview playback) -------------------------

def test_audio_payload_none_without_track() -> None:
    plan = _video_plan(1)
    assert audio_payload(plan) is None
    assert audio_payload(None) is None


def test_audio_payload_none_when_track_empty() -> None:
    plan = _video_plan(1)
    set_audio_track(plan, True)  # track exists but holds no segments yet
    assert audio_payload(plan) is None


def test_audio_payload_shape_and_urls() -> None:
    done = lambda: Segment(duration_frames=48, status='done', output_path='/x/clips/song.m4a')
    plan = _video_plan(1)
    set_audio_track(plan, True)
    plan.audio_track.segments = [done(), Segment(duration_frames=24)]  # second has no clip yet
    payload = audio_payload(plan)
    assert payload is not None
    segs = payload['segments']
    assert len(segs) == 2
    assert segs[0]['url'] == '/api/projects/clips/song.m4a'
    assert segs[0]['duration'] == 2.0  # 48 frames at the default fps, in seconds
    assert segs[1]['url'] is None      # not rendered/assigned yet — widget stays silent there
    assert segs[1]['status'] != 'done'


def test_audio_payload_survives_track_count_changes() -> None:
    """The soundtrack payload reads plan.audio_track, so resizing video tracks
    never disturbs it."""
    done = lambda: Segment(duration_frames=24, status='done', output_path='/x/clips/a.m4a')
    plan = _video_plan(1)
    set_audio_track(plan, True)
    plan.audio_track.segments.append(done())
    before = audio_payload(plan)
    set_track_count(plan, 3)
    assert audio_payload(plan) == before


def test_tracks_payload_carries_kind() -> None:
    plan = _video_plan(2)
    set_audio_track(plan, True)
    payload = tracks_payload(plan)
    assert [p['kind'] for p in payload] == ['video', 'video', 'audio']


# -- rendered-composite layout ----------------------------------------------

def test_composite_layout_ignores_audio_track() -> None:
    done = lambda: Segment(duration_frames=24, status='done', output_path='c.mp4')
    plan = RenderPlan(tracks=[Track(segments=[done()])])
    set_audio_track(plan, True)
    plan.audio_track.segments.append(done())  # audio segment must not block layout
    layout = composite_layout(plan)
    assert layout == [{'track': 0, 'mirror': False}]


def test_composite_layout_with_two_video_tracks_and_audio() -> None:
    done = lambda: Segment(duration_frames=24, status='done', output_path='c.mp4')
    plan = RenderPlan(tracks=[Track(segments=[done()]), Track(segments=[done()])])
    set_audio_track(plan, True)
    layout = composite_layout(plan)
    # [Left, Main] — the audio row is not mistaken for a side video track.
    assert [s['track'] for s in layout] == [1, 0]


# -- clip storage -------------------------------------------------------------

def test_save_clip_preserves_source_suffix(tmp_path) -> None:
    """Audio uploads keep their .mp3/.wav/... suffix (players and ffmpeg need
    the right container); video clips stay .mp4 as before."""
    folder = tmp_path / 'project'
    storage.set_active_folder(str(folder), persist=False)
    try:
        src_mp3 = tmp_path / 'song.mp3'
        src_mp3.write_bytes(b'fake-audio')
        stored = storage.save_clip(src_mp3)
        assert stored.suffix == '.mp3'
        assert stored.name.startswith(stored.stem[:8])  # content-addressed name

        src_mp4 = tmp_path / 'clip.mp4'
        src_mp4.write_bytes(b'fake-video')
        assert storage.save_clip(src_mp4).suffix == '.mp4'

        # No suffix at all falls back to .mp4 (rendered clips always are).
        src_bare = tmp_path / 'noext'
        src_bare.write_bytes(b'x')
        assert storage.save_clip(src_bare).suffix == '.mp4'
    finally:
        storage.set_active_folder(str(tmp_path / 'empty'), persist=False)