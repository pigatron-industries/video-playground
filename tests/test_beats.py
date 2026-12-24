"""Tests for backend/beats.py — audio beat detection."""

import json
from pathlib import Path

import pytest

from backend.beats import (
    _audio_strip_key,
    _CACHE_VERSION,
    _extend_beats_to_head,
    _extend_beats_to_tail,
    analyze_beats,
    audio_items_from_plan,
    beat_snapped_duration,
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

    cache.write_text(json.dumps({'v': _CACHE_VERSION, 'result': result}))
    sidecar.write_text(key)

    loaded = load_cached_beats(tmp_path, items)
    assert loaded == result


def test_load_cached_beats_old_version(tmp_path: Path) -> None:
    """Cache written by an older analysis version → treated as stale."""
    renders = tmp_path / 'renders'
    renders.mkdir()
    cache = renders / 'beats.json'
    sidecar = renders / 'beats.key'

    items = [('/fake/clip.mp3', 10.0)]
    key = _audio_strip_key(items)
    # Pre-versioning format: the bare result, no wrapper.
    cache.write_text(json.dumps({'bpm': 128.5, 'beats': [0.469, 0.938]}))
    sidecar.write_text(key)

    assert load_cached_beats(tmp_path, items) is None


def test_analyze_beats_no_items(tmp_path: Path) -> None:
    """Empty items list → None."""
    (tmp_path / 'renders').mkdir()
    assert analyze_beats([], tmp_path) is None


# ---- beat_snapped_duration -------------------------------------------------

def test_beat_snapped_duration_on_grid() -> None:
    """Evenly spaced beats, start on a beat → exactly 4 intervals."""
    # 120 BPM: beats every 0.5s.
    beats = [i * 0.5 for i in range(20)]
    assert beat_snapped_duration(beats, 0.0) == pytest.approx(2.0)
    assert beat_snapped_duration(beats, 3.0) == pytest.approx(2.0)


def test_beat_snapped_duration_off_grid_ends_on_beat() -> None:
    """Start between beats → duration ends on the nearest beat to start+4 intervals."""
    beats = [i * 0.5 for i in range(20)]
    dur = beat_snapped_duration(beats, 0.13)
    # target end = 0.13 + 2.0 = 2.13 → nearest beat is 2.0 (d=0.13) vs 2.5 (d=0.37).
    assert dur == pytest.approx(1.87)
    assert any(abs(b - (0.13 + dur)) < 1e-6 for b in beats)


def test_beat_snapped_duration_uneven_beats() -> None:
    """Median gap drives the target span; end still locks to a detected beat."""
    # Mostly 0.5s gaps with one glitchy short gap.
    beats = [0.0, 0.5, 1.0, 1.2, 1.7, 2.2, 2.7]
    dur = beat_snapped_duration(beats, 0.0)
    # Median gap is 0.5 → target end 2.0; nearest beat to 2.0 is 1.7 or 2.2?
    # |2.0-1.7|=0.3, |2.0-2.2|=0.2 → locks to 2.2.
    assert dur == pytest.approx(2.2)


def test_beat_snapped_duration_past_last_beat() -> None:
    """Start beyond the last beat → falls back to n × median interval."""
    beats = [0.0, 0.5, 1.0]
    assert beat_snapped_duration(beats, 10.0) == pytest.approx(2.0)


def test_beat_snapped_duration_too_few_beats() -> None:
    """Fewer than two beats (or no gaps) → None so the caller can fall back."""
    assert beat_snapped_duration([], 0.0) is None
    assert beat_snapped_duration([1.0], 0.0) is None
    assert beat_snapped_duration([1.0, 1.0, 1.0], 0.0) is None


def test_beat_snapped_duration_custom_count() -> None:
    """n_beats scales the span."""
    beats = [i * 0.5 for i in range(20)]
    assert beat_snapped_duration(beats, 0.0, n_beats=8) == pytest.approx(4.0)


# ---- _extend_beats_to_head ---------------------------------------------------

def test_extend_beats_head_reruns_when_intro_is_missed(monkeypatch) -> None:
    """Main pass starts late → head re-run merges earlier beats."""
    import numpy as np
    import librosa

    sr = 10  # tiny sample rate keeps the slice math obvious
    y = np.zeros(20 * sr)                        # 20 s of audio
    main = [2.0 + i * 0.5 for i in range(17)]    # beats 2.0 .. 10.0, interval 0.5

    # Identity frames_to_time so beat_track can return times directly.
    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))

    calls = []

    def fake_beat_track(y=None, sr=None, **kwargs):
        slice_dur = len(y) / sr
        calls.append(slice_dur)
        # Head run covers t=0..4.0 (first beat + 4 intervals of context);
        # the slice starts at zero so frame times are already absolute.
        return 136.0, np.arange(0.0, 1.6, 0.5)   # beats 0.0 .. 1.5

    monkeypatch.setattr(librosa.beat, 'beat_track', fake_beat_track)

    out = _extend_beats_to_head(y, sr, main)

    # One round: the merged list now starts at 0.0, within two intervals of
    # the audio start, so it stops.
    assert calls == [4.0]
    expected = list(np.arange(0.0, 1.6, 0.5)) + main
    assert out == pytest.approx(expected)


def test_extend_beats_head_multiple_rounds(monkeypatch) -> None:
    """A long missed intro is walked back in rounds until near t=0."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(20 * sr)
    main = [6.0 + i * 0.5 for i in range(9)]     # beats 6.0 .. 10.0, interval 0.5

    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))

    calls = []

    def fake_beat_track(y=None, sr=None, **kwargs):
        slice_dur = len(y) / sr
        calls.append(slice_dur)
        if slice_dur == 8.0:   # round 1: start t=6.0 + 4*interval of context
            return 136.0, np.arange(4.0, 5.6, 0.5)   # beats 4.0 .. 5.5
        if slice_dur == 6.0:   # round 2: start t=4.0 + 4*interval of context
            return 136.0, np.arange(0.0, 3.6, 0.5)   # beats 0.0 .. 3.5
        return 136.0, np.array([])

    monkeypatch.setattr(librosa.beat, 'beat_track', fake_beat_track)

    out = _extend_beats_to_head(y, sr, main)

    assert calls == [8.0, 6.0]
    expected = (list(np.arange(0.0, 3.6, 0.5)) + list(np.arange(4.0, 5.6, 0.5))
                + main)
    assert out == pytest.approx(expected)


def test_extend_beats_head_skipped_when_first_beat_is_early(monkeypatch) -> None:
    """First beat within two intervals of the start → no re-run at all."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(20 * sr)
    main = [0.4 + i * 0.5 for i in range(20)]    # starts at 0.4; interval 0.5

    def boom(**kwargs):
        raise AssertionError('beat_track should not be called')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_head(y, sr, main) == main


def test_extend_beats_head_no_new_beats(monkeypatch) -> None:
    """Head run finds nothing earlier (e.g. true silence intro) → unchanged."""
    import numpy as np
    import librosa

    # sr high enough that the head slice clears librosa's default n_fft=2048.
    sr = 1000
    y = np.zeros(20 * sr)
    main = [2.0 + i * 0.5 for i in range(17)]    # starts at 2.0, 2 s of intro

    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))
    monkeypatch.setattr(librosa.beat, 'beat_track',
                        lambda y=None, sr=None, **kwargs: (136.0, np.array([])))

    assert _extend_beats_to_head(y, sr, main) == main


def test_extend_beats_head_too_few_beats(monkeypatch) -> None:
    """Fewer than two beats → no interval to work with, returned unchanged."""
    import numpy as np
    import librosa

    def boom(**kwargs):
        raise AssertionError('beat_track should not be called')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_head(np.zeros(100), 10, []) == []
    assert _extend_beats_to_head(np.zeros(100), 10, [5.0]) == [5.0]


def test_extend_beats_head_extrapolates_intro(monkeypatch) -> None:
    """Re-run finds nothing earlier → grid walks backwards over onset-rich intro."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(12 * sr)                       # 12 s; with identity mapping below, frame i ↔ time i
    main = [3.0 + i for i in range(8)]          # beats 3.0 .. 10.0, interval 1.0

    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))
    # Head re-run finds nothing earlier — forces the extrapolation fallback.
    monkeypatch.setattr(librosa.beat, 'beat_track',
                        lambda y=None, sr=None, **kwargs: (136.0, np.array([])))

    # Onset envelope: strong at the confirmed beats (3..6) and across the intro.
    oenv = np.zeros(12)
    for t in (0, 1, 2, 3, 4, 5, 6):
        oenv[t] = 20.0
    monkeypatch.setattr(librosa.onset, 'onset_strength',
                        lambda y=None, sr=None, **kwargs: oenv)

    out = _extend_beats_to_head(y, sr, main)

    # ref mean = 20 → threshold 5; candidates 2.0, 1.0, 0.0 all pass; -1.0 stops.
    assert out == pytest.approx([0.0, 1.0, 2.0] + main)


def test_extend_beats_head_extrapolation_stops_at_weak_intro(monkeypatch) -> None:
    """Silent/pad-only lead-in (no onsets at candidates) → no invented beats."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(12 * sr)
    main = [3.0 + i for i in range(8)]          # beats 3.0 .. 10.0, interval 1.0

    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))
    monkeypatch.setattr(librosa.beat, 'beat_track',
                        lambda y=None, sr=None, **kwargs: (136.0, np.array([])))

    # Onsets only at the confirmed beats; the intro is a silent pad.
    oenv = np.zeros(12)
    for t in (3, 4, 5, 6):
        oenv[t] = 20.0
    monkeypatch.setattr(librosa.onset, 'onset_strength',
                        lambda y=None, sr=None, **kwargs: oenv)

    out = _extend_beats_to_head(y, sr, main)

    # threshold 5; candidate 2.0 has local onset 0 → stop immediately.
    assert out == pytest.approx(main)


def test_extend_beats_head_failure_is_best_effort(monkeypatch) -> None:
    """A failing head run keeps the original beats instead of losing them."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(20 * sr)
    main = [2.0 + i * 0.5 for i in range(17)]

    def boom(y=None, sr=None, **kwargs):
        raise RuntimeError('librosa exploded')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_head(y, sr, main) == main


# ---- _extend_beats_to_tail ---------------------------------------------------

def test_extend_beats_reruns_when_track_ends_early(monkeypatch) -> None:
    """Main pass stops well before the audio end → tail re-runs merge later beats."""
    import numpy as np
    import librosa

    sr = 10  # tiny sample rate keeps the slice math obvious
    y = np.zeros(20 * sr)                        # 20 s of audio
    main = [i * 0.5 for i in range(21)]          # beats 0.0 .. 10.0, interval 0.5

    # Identity frames_to_time so beat_track can return times directly.
    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))

    calls = []

    def fake_beat_track(y=None, sr=None, **kwargs):
        slice_dur = len(y) / sr
        calls.append(slice_dur)
        if slice_dur == 12.0:   # first tail run starts at t=8.0 (last - 4*interval)
            return 136.0, np.arange(2.5, 7.6, 0.5)   # absolute 10.5 .. 15.5
        if slice_dur == 6.5:    # second run starts at t=13.5 (last - 4*interval)
            return 136.0, np.arange(2.5, 6.1, 0.5)   # absolute 16.0 .. 19.5
        return 136.0, np.array([])

    monkeypatch.setattr(librosa.beat, 'beat_track', fake_beat_track)

    out = _extend_beats_to_tail(y, sr, main)

    # Two rounds: the first extends to 15.5 s, the second to 19.5 s; then the
    # remaining tail (0.5 s) is within two intervals of the end, so it stops.
    assert calls == [12.0, 6.5]
    expected = main + list(np.arange(10.5, 19.6, 0.5))
    assert out == pytest.approx(expected)


def test_extend_beats_skipped_when_tail_is_short(monkeypatch) -> None:
    """Last beat within two intervals of the end → no re-run at all."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(12 * sr)
    main = [i * 0.5 for i in range(23)]          # ends at 11.0; only 1.0 s of tail

    def boom(**kwargs):
        raise AssertionError('beat_track should not be called')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_tail(y, sr, main) == main


def test_extend_beats_no_new_beats(monkeypatch) -> None:
    """Tail run finds nothing (e.g. true silence) → beats unchanged."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(20 * sr)
    main = [i * 0.5 for i in range(21)]          # ends at 10.0, 10 s of tail left

    monkeypatch.setattr(librosa, 'frames_to_time',
                        lambda frames, sr=None: np.asarray(frames, dtype=float))
    monkeypatch.setattr(librosa.beat, 'beat_track',
                        lambda y=None, sr=None, **kwargs: (136.0, np.array([])))

    assert _extend_beats_to_tail(y, sr, main) == main


def test_extend_beats_too_few_beats(monkeypatch) -> None:
    """Fewer than two beats → no interval to work with, returned unchanged."""
    import numpy as np
    import librosa

    def boom(**kwargs):
        raise AssertionError('beat_track should not be called')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_tail(np.zeros(100), 10, []) == []
    assert _extend_beats_to_tail(np.zeros(100), 10, [1.0]) == [1.0]


def test_extend_beats_failure_is_best_effort(monkeypatch) -> None:
    """A failing tail run keeps the original beats instead of losing them."""
    import numpy as np
    import librosa

    sr = 10
    y = np.zeros(20 * sr)
    main = [i * 0.5 for i in range(21)]

    def boom(y=None, sr=None, **kwargs):
        raise RuntimeError('librosa exploded')

    monkeypatch.setattr(librosa.beat, 'beat_track', boom)
    assert _extend_beats_to_tail(y, sr, main) == main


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