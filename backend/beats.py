"""Beat detection and energy banding for audio tracks using librosa.

Analyzes the concatenated audio bed (same content as renders/audio.m4a) and
returns beat timestamps in seconds plus the estimated BPM, together with an
energy sectioning of the track (low/mid/high loudness bands). Results are cached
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
_CACHE_VERSION = 4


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

    # stdin detached: ffmpeg's interactive TTY mode can deadlock an encode
    # launched from the app's own terminal (see backend.render._detached).
    subprocess.run(["ffmpeg", "-nostdin", *args[1:], str(out_path)],
                   check=True, capture_output=True,
                   stdin=subprocess.DEVNULL)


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


def _merge_short_runs(runs: list[list], min_s: float) -> list[list]:
    """Absorb runs shorter than ``min_s`` into their longer neighbour so a brief
    blip can't become its own section. Runs are ``[start, end, level]`` triples
    laid end to end; the shortest under-length run is merged into whichever
    neighbour is longer (or the only one when it's at an edge), and this repeats
    until every remaining run clears the minimum."""
    while len(runs) > 1:
        idx = min(range(len(runs)), key=lambda i: runs[i][1] - runs[i][0])
        if runs[idx][1] - runs[idx][0] >= min_s:
            break
        prev = runs[idx - 1] if idx > 0 else None
        nxt = runs[idx + 1] if idx + 1 < len(runs) else None
        run = runs.pop(idx)
        if prev is None:
            nxt[0] = run[0]
        elif nxt is None or (prev[1] - prev[0]) >= (nxt[1] - nxt[0]):
            prev[1] = run[1]
        else:
            nxt[0] = run[0]
    return runs


def _energy_sections(y: np.ndarray, sr: int, smooth_s: float = 3.0,
                     min_section_s: float = 1.0) -> dict | None:
    """Split the audio into low/mid/high energy sections by loudness.

    RMS loudness is computed per frame and smoothed over ``smooth_s`` seconds so
    single hits don't flicker the banding; frames are then split into three bands
    at the 33rd/66th percentiles of the smoothed curve — thresholds relative to
    the track itself, so a quiet song still gets a meaningful 'high' — and
    contiguous runs become sections. Runs shorter than ``min_section_s`` are
    absorbed into their longer neighbour (see :func:`_merge_short_runs`).

    Returns ``{'sections': [{'start', 'end', 'level'}]}`` with levels in
    ``low``/``mid``/``high``, or None when the audio is silent or has no
    loudness variation worth highlighting.
    """
    import librosa

    rms = librosa.feature.rms(y=y)[0]
    if len(rms) == 0 or float(np.max(rms)) <= 1e-6:
        return None  # silence — nothing to band

    # Smooth with a moving average over ~smooth_s seconds (librosa's default hop
    # is 512 samples, so the window size follows the sample rate). Reflect-pad
    # first: zero-padding would ramp the track's edges toward silence and invent
    # quiet intro/outro sections that aren't really there.
    win = max(1, int(smooth_s * sr / 512))
    if win > 1 and len(rms) > 1:
        pad = min(win // 2, len(rms) - 1)
        padded = np.pad(rms, pad, mode='reflect')
        smoothed = np.convolve(padded, np.ones(win) / win, mode='same')[pad:pad + len(rms)]
    else:
        smoothed = rms

    lo_t, hi_t = np.percentile(smoothed, [100 / 3, 200 / 3])
    if lo_t >= hi_t:
        return None  # flat loudness throughout — no sections to highlight
    # Near-constant loudness (within ~10% of the median) isn't worth banding
    # either — it would just split the track into arbitrary slivers.
    med = float(np.median(smoothed))
    if hi_t - lo_t < 0.1 * max(med, 1e-9):
        return None

    times = librosa.frames_to_time(np.arange(len(smoothed)), sr=sr)
    duration = len(y) / sr

    runs: list[list] = []
    cur_level = None
    cur_start = 0.0
    for t, v in zip(times, smoothed):
        level = 'low' if v < lo_t else ('mid' if v < hi_t else 'high')
        if cur_level is None:
            cur_level = level
            continue
        if level != cur_level:
            runs.append([cur_start, float(t), cur_level])
            cur_level = level
            cur_start = float(t)
    runs.append([cur_start, duration, cur_level])

    runs = _merge_short_runs(runs, min_section_s)
    sections = [{'start': round(s, 3), 'end': round(e, 3), 'level': lv}
                for s, e, lv in runs]
    return {'sections': sections}


def _drop_similar_boundaries(boundaries: list[float], feats: np.ndarray, fps: float,
                             duration: float, t0: float = 0.0,
                             sim_threshold: float = 0.97) -> list[float]:
    """Drop boundaries whose neighbouring sections have nearly identical mean
    features — repeated material (e.g. two choruses back to back with nothing
    between) shouldn't read as a new section. ``feats`` is the smoothed,
    per-dimension-normalised feature matrix; ``fps`` its frame rate and ``t0``
    the absolute time of its first frame."""
    if len(boundaries) < 2:
        return boundaries

    edges = [0.0] + list(boundaries) + [duration]
    times = t0 + np.arange(len(feats)) / fps
    means = []
    for a, b in zip(edges, edges[1:]):
        mask = (times >= a) & (times < b)
        means.append(feats[mask].mean(axis=0) if mask.any() else np.zeros(feats.shape[1]))

    kept = []
    for i, t in enumerate(boundaries):
        m1, m2 = means[i], means[i + 1]
        n1, n2 = float(np.linalg.norm(m1)), float(np.linalg.norm(m2))
        sim = float(np.dot(m1, m2) / (n1 * n2)) if n1 > 0 and n2 > 0 else 0.0
        if sim <= sim_threshold:
            kept.append(t)
    return kept


def _structural_boundaries(y: np.ndarray, sr: int, smooth_s: float = 1.0,
                           window_s: float = 2.0, min_gap_s: float = 8.0) -> list[float]:
    """Detect structural change points (verse→chorus, drop, breakdown…) in the audio.

    Builds a per-frame feature vector from MFCCs, chroma and spectral shape,
    normalises each dimension across the track, smooths it over ``smooth_s``
    seconds, then measures how much the features shift when comparing the
    ``window_s`` before each moment to the ``window_s`` after — a novelty curve.
    Peaks in that curve become section boundaries, subject to several guards
    against spurious detections:

    - candidates must sit at least ``min_gap_s`` apart (strongest first);
    - the track's features must actually move: if the strongest interior novelty
      is less than ~3× the average novelty, there's no structure to find;
    - a boundary only survives if it's strong relative to the track's own peak
      (≥ 30% of it), and at most ``duration // 10`` boundaries are kept;
    - adjacent sections with nearly identical mean features are merged back
      together (:func:`_drop_similar_boundaries`).

    Returns boundary times in seconds — empty for featureless, looping or very
    short audio. This is a heuristic: expect major changes (drops, verse/chorus
    switches) to be caught and minor ones to be missed or occasionally invented.
    """
    import librosa

    duration = len(y) / sr
    if duration < 2 * window_s + min_gap_s:
        return []

    # --- per-frame features, each dimension normalised across time -----------
    mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=14)[1:]   # drop c0 (loudness)
    chroma = librosa.feature.chroma_stft(y=y, sr=sr)
    centroid = librosa.feature.spectral_centroid(y=y, sr=sr)
    rolloff = librosa.feature.spectral_rolloff(y=y, sr=sr)
    bandwidth = librosa.feature.spectral_bandwidth(y=y, sr=sr)

    parts = [mfcc, chroma, centroid, rolloff, bandwidth]
    n = min(p.shape[1] for p in parts)  # keep the features frame-aligned
    feats = np.vstack([p[:, :n] for p in parts]).T           # (frames, dims)

    fps = sr / 512.0  # librosa's default hop is 512 samples
    # librosa zero-pads the signal at both ends (center=True), so the first and
    # last frames are energy ramps; on an otherwise stationary track those would
    # dominate a z-normalised feature space and leak into every window that
    # contains them. Trim ~0.2 s off each end before normalising.
    trim = min(max(1, int(0.2 * fps)), n // 4)
    feats = feats[trim:n - trim]
    t0 = trim / fps  # absolute time of the first remaining frame

    mu = feats.mean(axis=0)
    sd = feats.std(axis=0)
    sd[sd < 1e-9] = 1.0
    feats = (feats - mu) / sd

    # Smooth over ~smooth_s seconds so single hits don't read as changes
    # (reflect-padded, like the energy curve).
    m = len(feats)
    win = max(1, int(smooth_s * fps))
    if win > 1 and m > 1:
        pad = min(win // 2, m - 1)
        kernel = np.ones(win) / win
        smoothed = np.empty_like(feats)
        for d in range(feats.shape[1]):
            col = np.pad(feats[:, d], pad, mode='reflect')
            smoothed[:, d] = np.convolve(col, kernel, mode='same')[pad:pad + m]
        feats = smoothed

    # --- novelty curve: distance between the windows around each frame -------
    k = max(1, int(window_s * fps))
    cs = np.vstack([np.zeros((1, feats.shape[1])), np.cumsum(feats, axis=0)])
    idx = np.arange(m)
    lo = np.clip(idx - k, 0, m)
    hi = np.clip(idx + k, 0, m)
    left = (cs[idx] - cs[lo]) / np.maximum(idx - lo, 1)[:, None]
    right = (cs[hi] - cs[idx]) / np.maximum(hi - idx, 1)[:, None]
    novelty = np.sqrt(((left - right) ** 2).sum(axis=1))

    # Candidates must sit clear of the track's edges: each comparison window
    # reaches back/forward ``window_s`` seconds, and the feature matrix's own
    # head/tail (plus the smoothing spread around it) is unreliable for about
    # ``smooth_s`` more — windows overlapping that zone read as fake changes.
    times = t0 + idx / fps
    margin = window_s + smooth_s
    interior = (times >= margin) & (times <= duration - margin)
    if not interior.any():
        return []
    nov_in = novelty[interior]
    peak = float(nov_in.max())
    mean_nov = float(nov_in.mean())
    if peak < 3.0 * max(mean_nov, 1e-9):
        return []  # features barely move — a loop or a pad, not a song

    # --- pick peaks: strongest first, min spacing, relative threshold --------
    thr = 0.3 * peak
    min_gap = max(1, int(min_gap_s * fps))
    max_n = min(16, max(2, int(duration // 10)))
    picked: list[int] = []
    for i in np.argsort(novelty)[::-1]:
        if len(picked) >= max_n or novelty[i] < thr:
            break
        i = int(i)
        if not interior[i]:
            continue
        if all(abs(i - j) >= min_gap for j in picked):
            picked.append(i)

    boundaries = _drop_similar_boundaries(
        sorted(float(times[j]) for j in picked), feats, fps, duration, t0=t0)
    return [round(t, 3) for t in boundaries]


def analyze_beats(items: list[tuple[str, float]], base_dir: Path) -> dict | None:
    """Analyze the audio bed's beats, energy and structure; return
    ``{bpm, beats, energy, structure}`` or None on failure.

    ``items`` is the audio track's segments as (clip_path, duration_seconds), laid
    end to end from t=0 — the same layout contract a video slot uses. ``base_dir``
    is the project folder; the bed and cache live in its renders/ subfolder.

    ``bpm`` is None and ``beats`` empty when no steady beat is detected but the
    track still has energy sections to show; ``energy``/``structure`` are None
    when the audio yields nothing bandable or segmentable. Returns None only when
    there are no clips or the audio yields neither beats nor any structure at all
    (e.g. silence).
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
            ["ffmpeg", "-nostdin", "-y", "-i", str(bed_path), "-acodec",
             "pcm_s16le", "-ar", "22050", "-ac", "1", str(wav_path)],
            check=True, capture_output=True, stdin=subprocess.DEVNULL)

        y, sr = sf.read(str(wav_path))
        # soundfile returns (n_samples, n_channels); we asked for mono so squeeze.
        if y.ndim > 1:
            y = y.squeeze()

        # Energy banding and structural change points ride along with the same
        # analysis pass and cache. Structure is best-effort: a failure there
        # shouldn't cost us the beats or the energy curve.
        energy = _energy_sections(y, sr)
        structure = None
        try:
            bounds = _structural_boundaries(y, sr)
            if bounds:
                structure = {"boundaries": bounds}
        except Exception as exc:  # noqa: BLE001 — segmentation is best-effort
            print(f"beat analysis: structural segmentation failed: {exc}")

        tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
        if len(beat_frames) == 0:
            # No steady beat (ambient/pad material) — still useful with just the
            # energy sections; only give up when there's nothing at all.
            if not energy and not structure:
                return None
            result = {"bpm": None, "beats": [], "energy": energy,
                      "structure": structure}
        else:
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
                "energy": energy,
                "structure": structure,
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


def save_beat_onset(base_dir: Path, onset_index: int) -> bool:
    """Record a manually chosen onset beat in the cached analysis.

    The onset is the index (into ``result['beats']``) of the beat that starts
    bar 1 — librosa's first detection isn't always the true downbeat, so the
    user can pick it by Cmd-clicking a beat tick on the ruler. Stored as
    ``result['onset']`` inside ``renders/beats.json`` so reopening the project
    restores the choice; a fresh analysis writes no onset (back to index 0).
    The app also stores the choice in the project file (``RenderPlan.beat_onset``),
    which takes precedence — that's what survives cache invalidation when the
    audio bed changes.

    Returns True when the cache was updated, False when there's nothing to
    update (missing/corrupt/stale-version cache, or an empty beat list)."""
    cache_path = base_dir / "renders" / "beats.json"
    try:
        data = json.loads(cache_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or data.get('v') != _CACHE_VERSION:
        return False
    result = data.get('result')
    if not isinstance(result, dict) or not result.get('beats'):
        return False
    idx = max(0, min(int(onset_index), len(result['beats']) - 1))
    result['onset'] = idx
    try:
        cache_path.write_text(json.dumps({'v': _CACHE_VERSION, 'result': result}))
    except OSError:
        return False
    return True


def save_structure_boundaries(base_dir: Path, boundaries: list[float]) -> bool:
    """Record manually moved section-change times in the cached analysis.

    The dashed boundary lines on the timeline can be dragged to new times; the
    settled list is stored as ``result['structure']['boundaries']`` inside
    ``renders/beats.json`` so reopening the project restores the tweaks. A fresh
    analysis overwrites them (back to what the audio yields). The app also stores
    the list in the project file (``RenderPlan.section_boundaries``), which takes
    precedence — that's what survives cache invalidation when the audio bed
    changes.

    Returns True when the cache was updated, False when there's nothing to
    update (missing/corrupt/stale-version cache)."""
    cache_path = base_dir / "renders" / "beats.json"
    try:
        data = json.loads(cache_path.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict) or data.get('v') != _CACHE_VERSION:
        return False
    result = data.get('result')
    if not isinstance(result, dict):
        return False
    bounds = sorted(round(float(b), 3) for b in boundaries)
    result['structure'] = {'boundaries': bounds}
    try:
        cache_path.write_text(json.dumps({'v': _CACHE_VERSION, 'result': result}))
    except OSError:
        return False
    return True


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


def duration_in_beats(beats: list[float], start: float, n_beats: int) -> float | None:
    """Length of a segment spanning ``n_beats`` beats from ``start``, locked to the
    detected beat grid.

    The start is mapped to its nearest detected beat and the end to the beat that
    many intervals later — so the segment covers exactly ``n_beats`` detected
    intervals even when they're uneven (the same rule :func:`resnap_after_resize`
    uses to keep spans stable). Past the last detection there's nothing to lock
    to, so it falls back to the median inter-beat interval. Returns None when
    there are no usable beats (caller decides how to fall back or error)."""
    if not beats or n_beats < 1:
        return None
    gaps = [b - a for a, b in zip(beats, beats[1:]) if b > a]
    if not gaps:
        return None
    interval = statistics.median(gaps)
    # Index of the detected beat closest to the start (earliest on a tie).
    idx = min(range(len(beats)), key=lambda i: abs(beats[i] - start))
    end_idx = idx + n_beats
    if end_idx < len(beats):
        duration = beats[end_idx] - start
    else:
        duration = n_beats * interval
    # Degenerate case (start past the last beat): pure intervals.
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