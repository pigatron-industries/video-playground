"""Tests for the multi-track timeline model (backend/models.py): tracks hold
their own independent segment lists, a fresh project starts with one main track,
and old single-``segments`` timeline.json files migrate into that shape on load.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_tracks_model.py
"""

import json

from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track


def _seg(seconds: float) -> Segment:
    """A segment of the given length at the default frame rate."""
    return Segment(duration_frames=int(round(seconds * DEFAULT_FPS)))


# --- defaults ---------------------------------------------------------------

def test_new_plan_defaults_to_one_empty_main_track() -> None:
    plan = RenderPlan()
    assert len(plan.tracks) == 1
    assert plan.tracks[0].segments == []
    assert plan.tracks[0].mirror_right is False
    assert plan.duration == 0.0


def test_dict_without_segments_or_tracks_gets_default_track() -> None:
    # A file (or payload) carrying only project settings still loads with the
    # default single main track rather than failing on a missing field.
    plan = RenderPlan.model_validate({'width': 448, 'height': 768})
    assert len(plan.tracks) == 1
    assert plan.tracks[0].segments == []


# --- legacy migration -------------------------------------------------------

def test_legacy_flat_segments_list_migrates_into_one_track() -> None:
    # Old timeline.json shape: width/height + a single flat segments list.
    data = {
        'width': 1344,
        'height': 768,
        'segments': [
            {'duration_frames': int(round(5.0 * DEFAULT_FPS))},
            {'duration_frames': int(round(2.0 * DEFAULT_FPS))},
        ],
    }
    plan = RenderPlan.model_validate(data)
    assert len(plan.tracks) == 1
    track = plan.tracks[0]
    assert [s.duration_seconds for s in track.segments] == [5.0, 2.0]
    assert (plan.width, plan.height) == (1344, 768)
    # The legacy key is gone from the model's view of the world.
    assert not hasattr(plan, 'segments')


def test_legacy_float_duration_still_migrates_inside_tracks() -> None:
    # Both migrations compose: a legacy seconds-based segment inside a legacy
    # flat list still lands on integer frames at 24fps.
    plan = RenderPlan.model_validate({'segments': [{'duration': 5.0}]})
    seg = plan.tracks[0].segments[0]
    assert seg.duration_frames == int(round(5.0 * DEFAULT_FPS))


def test_legacy_side_video_fields_are_dropped_not_rejected() -> None:
    # No project files use the old per-segment side-video fields yet, but a stray
    # one must not break loading — pydantic ignores unknown keys.
    data = {'segments': [{
        'duration_frames': 120,
        'left_video_path': '/somewhere/left.mp4',
        'right_video_path': '/somewhere/right.mp4',
        'mirror_right_video': True,
        'render_video_path': '/somewhere/trio.mp4',
    }]}
    plan = RenderPlan.model_validate(data)
    seg = plan.tracks[0].segments[0]
    assert seg.duration_frames == 120
    dumped = seg.model_dump()
    for gone in ('left_video_path', 'right_video_path',
                 'mirror_right_video', 'render_video_path'):
        assert gone not in dumped


def test_migration_skipped_when_tracks_present() -> None:
    # A file already using tracks must not be re-wrapped from a stray "segments".
    data = {
        'tracks': [{'segments': [{'duration_frames': 72}]}],
        'segments': [{'duration_frames': 999}],
    }
    plan = RenderPlan.model_validate(data)
    assert len(plan.tracks) == 1
    assert [s.duration_frames for s in plan.tracks[0].segments] == [72]


# --- durations and lookup ---------------------------------------------------

def test_plan_duration_is_the_longest_track() -> None:
    # Tracks are independent: the project runs until its last track finishes.
    main = Track(segments=[_seg(5.0), _seg(5.0)])          # 10s
    left = Track(segments=[_seg(3.0)])                      # 3s
    right = Track(segments=[_seg(7.0), _seg(4.0)])          # 11s
    plan = RenderPlan(tracks=[main, left, right])
    assert main.duration == 10.0
    assert left.duration == 3.0
    assert right.duration == 11.0
    assert plan.duration == 11.0


def test_find_locates_segments_across_tracks() -> None:
    a, b = _seg(5.0), _seg(2.0)
    plan = RenderPlan(tracks=[Track(segments=[a]), Track(segments=[b])])
    assert plan.find(a.id) is a
    assert plan.find(b.id) is b
    assert plan.find('nope') is None
    assert plan.find(None) is None


def test_track_index_get_and_span_are_scoped_to_the_track() -> None:
    a, b = _seg(5.0), _seg(3.0)
    track = Track(segments=[a, b])
    other = Track(segments=[_seg(1.0)])
    assert track.index_of(a.id) == 0
    assert track.index_of(b.id) == 1
    assert track.get(b.id) is b
    # A segment on another track isn't visible from here.
    assert track.get(other.segments[0].id) is None
    assert track.span_of(a.id) == (0.0, 5.0)
    span = track.span_of(b.id)
    assert span is not None
    assert abs(span[0] - 5.0) < 1e-9 and abs(span[1] - 8.0) < 1e-9


# --- persistence ------------------------------------------------------------

def test_tracks_round_trip_through_json() -> None:
    plan = RenderPlan(tracks=[
        Track(segments=[_seg(5.0)]),
        Track(mirror_right=True, segments=[_seg(2.0)]),
    ])
    raw = plan.model_dump_json()
    data = json.loads(raw)
    # The saved shape is project settings + tracks; the legacy flat list is gone.
    assert set(data) == {'width', 'height', 'tracks', 'snap_to_beats', 'beat_onset',
                         'section_boundaries', 'keep_clip_audio'}

    reloaded = RenderPlan.model_validate_json(raw)
    assert len(reloaded.tracks) == 2
    assert [s.id for s in reloaded.tracks[0].segments] == \
        [plan.tracks[0].segments[0].id]
    assert reloaded.tracks[1].mirror_right is True
    assert reloaded.tracks[1].segments[0].duration_seconds == 2.0


def test_snap_to_beats_preference_round_trips() -> None:
    # The toggle's state travels with the project file so reopening restores it.
    plan = RenderPlan(snap_to_beats=True)
    reloaded = RenderPlan.model_validate_json(plan.model_dump_json())
    assert reloaded.snap_to_beats is True


def test_snap_to_beats_defaults_off_for_older_files() -> None:
    # timeline.json files saved before the preference existed simply lack the
    # key — they load with snapping off rather than failing.
    plan = RenderPlan.model_validate({'width': 768, 'height': 448, 'tracks': []})
    assert plan.snap_to_beats is False


def test_beat_onset_round_trips() -> None:
    # The manually chosen onset beat (bar 1) travels with the project file so it
    # survives cache invalidation when the audio bed changes.
    plan = RenderPlan(beat_onset=3)
    reloaded = RenderPlan.model_validate_json(plan.model_dump_json())
    assert reloaded.beat_onset == 3


def test_beat_onset_defaults_none_for_older_files() -> None:
    # timeline.json files saved before the field existed lack the key — they
    # load with no stored onset (librosa's first detected beat) rather than failing.
    plan = RenderPlan.model_validate({'width': 768, 'height': 448, 'tracks': []})
    assert plan.beat_onset is None