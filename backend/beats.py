"""Beat detection for audio tracks using librosa.

Analyzes the concatenated audio bed (same content as renders/audio.m4a) and
returns beat timestamps in seconds plus the estimated BPM. Results are cached
as a sidecar JSON file keyed by the audio strip's content hash, so re-analysis
only happens when clips or durations change.
"""

import hashlib
import json
import statistics
import subprocess
from pathlib import Path

import numpy as np


def _audio_strip_key(items: list[tuple[str, float]]) -> str:
    """Content key for an audio bed — the clip identities, their order and the
    lengths they're trimmed to (a resized segment changes the bed). Mirrors
    render._audio_strip_key so both caches stay in sync."""
    material = [[Path(p).name, round(dur, 3)] for p, dur in items]
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def _sidecar(path: Path) -> Path:
    """The little text file beside a fixed-name artifact that records which
    content key it was rendered from."""
    return path.with_name(f"{path.stem}.key")


def _sidecar_matches(path: Path, key: str) -> bool:
    """True when ``path`` exists and its sidecar records exactly ``key``."""
    if not path.exists():
        return False
    try:
        return _sidecar(path).read_text().strip() == key
    except OSError:
        return False


# Bump when the analysis output changes for the same audio content (e.g. new
# extension logic) so caches written by older versions are re-analyzed instead
# of served as fresh.
_CACHE_VERSION = 2


def _read_beat_cache(cache_path: Path) -> dict | None:
    """Read a cached beat result, or None when missing, corrupt, or written by
    an older analysis version."""
    try:
        data = json.loads(cache_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get('v') != _CACHE_VERSION:
        return None
    result = data.get('result')
    return result if isinstance(result, dict) else None


def _build_audio_bed(items: list[tuple[str, float]], out_path: Path) -> None:
    """Concatenate the audio track's clips into one bed at ``out_path``.

    Each clip is trimmed to its segment's length so the bed lines up with the
    picture timeline; inputs are resampled to a common rate before concatenation.
    Mirrors render._mux_audio_bed but writes a standalone file for analysis."""
    if not items:
        raise ValueError("No audio clips to analyze")

    parts = []
    for i, (clip, dur) in enumerate(items):
        parts.append(f"[{i}:a]atrim=end={dur:.3f},asetpts=PTS-STARTPTS,"
                     f"aformat=sample_rates=48000:channel_layouts=stereo[a{i}]")
    # Join the per-clip filters with semicolons, then append the concat filter.
    filter_complex = ";".join(parts) + ";" + \
                     "".join(f"[a{i}]" for i in range(len(items))) + \
                     f"concat=n={len(items)}:v=0:a=1[out]"

    args = ["ffmpeg", "-y"]
    for clip, _dur in items:
        args += ["-i", str(clip)]
    args += ["-filter_complex", filter_complex, "-map", "[out]",
             "-c:a", "aac", "-b:a", "192k"]

    subprocess.run(args + [str(out_path)], check=True, capture_output=True)


def _extend_beats_to_tail(y: np.ndarray, sr: int, beat_times: list[float],
                          max_rounds: int = 5) -> list[float]:
    """Re-run beat tracking on the audio tail when the main pass stops early.

    librosa's global DP tracker can end its path before the music does — during
    a fade-out it drops beats that are still clearly present. When the last
    detected beat sits more than two median inter-beat intervals before the end
    of the audio, ``beat_track`` is re-run on a slice starting a few beats
    before the last detection (so it locks onto the same grid) and any later
    beats are merged in. Repeats until no new beats are found or ``max_rounds``
    is reached.

    Best-effort: returns ``beat_times`` unchanged if anything goes wrong.
    """
    if len(beat_times) < 2:
        return beat_times
    gaps = [b - a for a, b in zip(beat_times, beat_times[1:]) if b > a]
    if not gaps:
        return beat_times
    interval = statistics.median(gaps)
    duration = len(y) / sr

    merged = list(beat_times)
    try:
        import librosa
        for _ in range(max_rounds):
            last = merged[-1]
            if duration - last <= 2 * interval:
                break
            # A few beats of context so the tail run locks onto the same phase.
            start_t = max(0.0, last - max(4 * interval, 1.0))
            _, frames = librosa.beat.beat_track(y=y[int(start_t * sr):], sr=sr)
            if len(frames) == 0:
                break
            tail = [t + start_t for t in librosa.frames_to_time(frames, sr=sr).tolist()]
            # Beats at or before the previous cutoff are already covered; keep
            # only those clearly past it so the merge can't duplicate detections.
            new = sorted(t for t in tail if t > last + 0.5 * interval)
            if not new:
                break
            merged = merged + new
    except Exception as exc:  # noqa: BLE001 — extension is best-effort
        print(f"beat analysis: tail extension failed: {exc}")
    return merged


def _extend_beats_to_head(y: np.ndarray, sr: int, beat_times: list[float],
                          max_rounds: int = 5) -> list[float]:
    """Re-run beat tracking on the audio head when the main pass starts late.

    Mirror image of :func:`_extend_beats_to_tail`: librosa's global DP tracker
    can skip an intro whose onset envelope is weak or sparse, so the first
    detected beat lands well after the music actually begins. When that gap is
    more than two median inter-beat intervals, ``beat_track`` is re-run on a
    slice covering the start plus a few beats past the first detection (so it
    locks onto the same grid) and any earlier beats are merged in. Repeats
    until no new beats are found or ``max_rounds`` is reached.

    Re-running doesn't always recover an abrupt intro — librosa's DP can refuse
    to place beats there no matter how much context it gets. As a fallback the
    grid is then walked backwards from the first detection while each candidate
    still has onset evidence; a silent or pad-only lead-in stops the walk so no
    beats are invented.

    Best-effort: returns ``beat_times`` unchanged if anything goes wrong.
    """
    if len(beat_times) < 2:
        return beat_times
    gaps = [b - a for a, b in zip(beat_times, beat_times[1:]) if b > a]
    if not gaps:
        return beat_times
    interval = statistics.median(gaps)
    duration = len(y) / sr

    merged = list(beat_times)
    try:
        import librosa
        for _ in range(max_rounds):
            first = merged[0]
            if first <= 2 * interval:
                break
            # A few beats of context past the first detection so the head run
            # locks onto the same phase; the slice always starts at t=0.
            end_t = min(duration, first + max(4 * interval, 1.0))
            _, frames = librosa.beat.beat_track(y=y[:int(end_t * sr)], sr=sr)
            if len(frames) == 0:
                break
            # Slice starts at zero, so frame times are already absolute.
            head = librosa.frames_to_time(frames, sr=sr).tolist()
            # Beats at or after the previous start are already covered; keep
            # only those clearly before it so the merge can't duplicate.
            new = sorted(t for t in head if t < first - 0.5 * interval)
            if not new:
                break
            merged = new + merged

        # Fallback: walk the grid backwards from the first detection while each
        # candidate still has onset evidence (see docstring).
        first = merged[0]
        if first > 2 * interval:
            oenv = librosa.onset.onset_strength(
                y=y[:int(min(duration, first + 4 * interval) * sr)], sr=sr)
            ot = librosa.frames_to_time(np.arange(len(oenv)), sr=sr)
            # Reference onset strength at the confirmed beats near the start.
            ref = [oenv[np.argmin(abs(ot - t))]
                   for t in (first + k * interval for k in range(4))
                   if 0 <= t < duration]
            if ref:
                threshold = max(0.25 * sum(ref) / len(ref), 1e-9)
                t = first - interval
                while t >= 0.0:
                    window = (ot >= t - 0.1) & (ot <= t + 0.1)
                    local = oenv[window].max() if window.any() else 0.0
                    if local < threshold:
                        break
                    merged.insert(0, t)
                    t -= interval
    except Exception as exc:  # noqa: BLE001 — extension is best-effort
        print(f"beat analysis: head extension failed: {exc}")
    return merged


def analyze_beats(items: list[tuple[str, float]], base_dir: Path) -> dict | None:
    """Analyze the audio bed's beats and return ``{bpm, beats}`` or None on failure.

    ``items`` is the audio track's segments as (clip_path, duration_seconds), laid
    end to end from t=0 — the same layout contract a video slot uses. ``base_dir``
    is the project folder; the bed and cache live in its renders/ subfolder.

    Returns None when there are no clips or librosa can't find beats (e.g. silence).
    """
    if not items:
        return None

    key = _audio_strip_key(items)
    bed_path = base_dir / "renders" / "beats-source.m4a"
    cache_path = base_dir / "renders" / "beats.json"

    # Fast path: cached result for this exact content.
    if _sidecar_matches(cache_path, key):
        cached = _read_beat_cache(cache_path)
        if cached is not None:
            return cached

    # Build the bed (or reuse a fresh one from a previous run).
    if not _sidecar_matches(bed_path, key):
        try:
            _build_audio_bed(items, bed_path)
            _sidecar(bed_path).write_text(key)
        except subprocess.CalledProcessError as exc:
            print(f"beat analysis: ffmpeg failed to build audio bed: {exc}")
            return None

    # Decode to raw PCM via ffmpeg (librosa.load doesn't handle m4a reliably).
    try:
        import librosa
        import soundfile as sf

        # Decode the bed to a temporary WAV file that librosa/soundfile can read.
        wav_path = base_dir / "renders" / "beats-source.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(bed_path), "-acodec", "pcm_s16le",
             "-ar", "22050", "-ac", "1", str(wav_path)],
            check=True, capture_output=True)

        y, sr = sf.read(str(wav_path))
        # soundfile returns (n_samples, n_channels); we asked for mono so squeeze.
        if y.ndim > 1:
            y = y.squeeze()

        tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
        if len(beat_frames) == 0:
            return None
        # tempo can be a scalar float or a 1-element numpy array depending on
        # librosa version / input. Normalize to a plain float.
        if isinstance(tempo, np.ndarray):
            bpm = float(tempo.item()) if tempo.size == 1 else float(tempo[0])
        else:
            bpm = float(tempo)
        beat_times = librosa.frames_to_time(beat_frames, sr=sr).tolist()
        # The global DP tracker can skip a weak intro or stop early on a fading
        # tail — extend both ends.
        beat_times = _extend_beats_to_head(y, sr, beat_times)
        beat_times = _extend_beats_to_tail(y, sr, beat_times)
        result = {
            "bpm": bpm,
            "beats": [round(t, 3) for t in beat_times],
        }
    except Exception as exc:  # noqa: BLE001 — librosa can fail on weird audio
        print(f"beat analysis failed: {exc}")
        return None

    # Cache the result (versioned so future logic changes invalidate it).
    try:
        cache_path.write_text(json.dumps({'v': _CACHE_VERSION, 'result': result}))
        _sidecar(cache_path).write_text(key)
    except OSError:
        pass  # caching is best-effort

    return result


def load_cached_beats(base_dir: Path, items: list[tuple[str, float]]) -> dict | None:
    """Load the cached beat analysis for ``items`` if it's fresh, else None.

    Use this to check whether beats are already available without re-analyzing;
    call :func:`analyze_beats` when this returns None and you want to compute them.
    """
    if not items:
        return None
    key = _audio_strip_key(items)
    cache_path = base_dir / "renders" / "beats.json"
    if not _sidecar_matches(cache_path, key):
        return None
    return _read_beat_cache(cache_path)


def beat_snapped_duration(beats: list[float], start: float, n_beats: int = 4) -> float | None:
    """Duration for a new segment starting at ``start`` that spans ``n_beats`` beats.

    The end is locked to the nearest detected beat, so with evenly spaced beats
    and an on-grid start this is exactly ``n_beats`` intervals; otherwise it's
    the closest span that still ends on a beat. Returns None when there aren't
    enough beats to work with (caller falls back to its default duration)."""
    if not beats or len(beats) < 2:
        return None
    # Median inter-beat interval — robust against a stray detection glitch.
    gaps = [b - a for a, b in zip(beats, beats[1:]) if b > a]
    if not gaps:
        return None
    interval = statistics.median(gaps)
    target_end = start + n_beats * interval
    end = min(beats, key=lambda b: abs(b - target_end))
    duration = end - start
    # Degenerate case (start past the last beat): fall back to pure intervals.
    if duration < 0.1:
        duration = n_beats * interval
    return round(duration, 3)


def audio_items_from_plan(plan) -> list[tuple[str, float]]:
    """Extract the audio track's segments as (clip_path, duration_seconds) pairs.

    Returns an empty list when there's no audio track or it has no segments with
    clips yet. The paths are absolute; durations are in seconds at each segment's
    own fps."""
    if not plan:
        return []
    track = plan.audio_track
    if track is None:
        return []
    items = []
    for seg in track.segments:
        if seg.status == 'done' and seg.output_path:
            items.append((seg.output_path, seg.duration_seconds))
    return items