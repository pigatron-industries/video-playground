"""Tests for backend/beats.py — audio beat detection."""

import json
from pathlib import Path

import pytest

from backend.beats import (
    _audio_strip_key,
    analyze_beats,
    audio_items_from_plan,
    load_cached_beats,
)
from backend.models import RenderPlan, Segment, Track


def test_audio_strip_key_deterministic() -> None:
    """Same items in same order → same key."""
    items = [('/path/to/clip1.mp3', 5.0), ('/path/to/clip2.wav', 3.5)]
    k1 = _audio_strip_key(items)
    k2 = _audio_strip_key(items)
    assert k1 == k2
    assert len(k1) == 16


def test_audio_strip_key_order_matters() -> None:
    """Different order → different key."""
    items_a = [('/a.mp3', 5.0), ('/b.mp3', 3.0)]
    items_b = [('/b.mp3', 3.0), ('/a.mp3', 5.0)]
    assert _audio_strip_key(items_a) != _audio_strip_key(items_b)


def test_audio_items_from_plan_empty() -> None:
    """No audio track → empty list."""
    plan = RenderPlan(tracks=[Track(kind='video')])
    assert audio_items_from_plan(plan) == []
    assert audio_items_from_plan(None) == []


def test_audio_items_from_plan_no_segments() -> None:
    """Audio track exists but has no segments → empty list."""
    plan = RenderPlan(tracks=[Track(kind='audio', segments=[])])
    assert audio_items_from_plan(plan) == []


def test_audio_items_from_plan_skips_unrendered() -> None:
    """Only segments with status='done' and an output_path are included."""
    seg_done = Segment(duration_frames=120, fps=24.0, status='done',
                       output_path='/clips/abc.mp3')
    seg_empty = Segment(duration_frames=48, fps=24.0, status='empty')
    seg_queued = Segment(duration_frames=96, fps=24.0, status='queued',
                         output_path='/clips/xyz.wav')
    plan = RenderPlan(tracks=[Track(kind='audio', segments=[seg_done, seg_empty, seg_queued])])
    items = audio_items_from_plan(plan)
    assert len(items) == 1
    assert items[0] == ('/clips/abc.mp3', 5.0)


def test_load_cached_beats_no_cache(tmp_path: Path) -> None:
    """No cache file → None."""
    (tmp_path / 'renders').mkdir()
    items = [('/fake/clip.mp3', 10.0)]
    assert load_cached_beats(tmp_path, items) is None


def test_load_cached_beats_stale_key(tmp_path: Path) -> None:
    """Cache exists but key doesn't match → None."""
    renders = tmp_path / 'renders'
    renders.mkdir()
    cache = renders / 'beats.json'
    sidecar = renders / 'beats.key'
    cache.write_text(json.dumps({'bpm': 120.0, 'beats': [0.5, 1.0, 1.5]}))
    sidecar.write_text('stalekey123')

    items = [('/fake/clip.mp3', 10.0)]
    assert load_cached_beats(tmp_path, items) is None


def test_load_cached_beats_fresh(tmp_path: Path) -> None:
    """Cache exists and key matches → returns the cached result."""
    renders = tmp_path / 'renders'
    renders.mkdir()
    cache = renders / 'beats.json'
    sidecar = renders / 'beats.key'

    items = [('/fake/clip.mp3', 10.0)]
    key = _audio_strip_key(items)
    result = {'bpm': 128.5, 'beats': [0.469, 0.938, 1.406]}

    cache.write_text(json.dumps(result))
    sidecar.write_text(key)

    loaded = load_cached_beats(tmp_path, items)
    assert loaded == result


def test_analyze_beats_no_items(tmp_path: Path) -> None:
    """Empty items list → None."""
    (tmp_path / 'renders').mkdir()
    assert analyze_beats([], tmp_path) is None


# Integration test with real audio — skipped unless a fixture file exists.
@pytest.mark.skipif(not Path('tests/fixtures/test_audio.mp3').exists(),
                    reason='test fixture not present')
def test_analyze_beats_real_audio(tmp_path: Path) -> None:
    """End-to-end: build bed, run librosa, cache result."""
    import shutil
    src = Path('tests/fixtures/test_audio.mp3')
    dst = tmp_path / 'clip.mp3'
    shutil.copy(src, dst)

    (tmp_path / 'renders').mkdir()
    items = [(str(dst), 5.0)]
    result = analyze_beats(items, tmp_path)

    assert result is not None
    assert 'bpm' in result
    assert 'beats' in result
    assert isinstance(result['bpm'], float)
    assert result['bpm'] > 0
    assert len(result['beats']) > 0
    assert all(isinstance(t, float) for t in result['beats'])

    # Cache should now be fresh.
    cached = load_cached_beats(tmp_path, items)
    assert cached == result