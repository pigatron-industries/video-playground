# Beat Analysis Feature

## Overview
Added beat detection to the audio track using librosa. The feature analyzes the concatenated audio bed (same content as renders/audio.m4a) and marks beats on the timeline ruler with tick marks and a BPM label.

## Implementation

### Backend (`backend/beats.py`)
- **Beat detection**: Uses `librosa.beat.beat_track` to detect tempo and beat timestamps.
- **Audio bed building**: Concatenates audio track segments (trimmed to their segment durations) into a single m4a file via ffmpeg, mirroring the render pipeline's `_mux_audio_bed`.
- **Decoding**: Converts the m4a bed to mono 22kHz WAV via ffmpeg for reliable librosa/soundfile loading.
- **Caching**: Results are cached as `renders/beats.json` with a sidecar key file (`renders/beats.key`). The key is a content hash of clip identities + durations, so re-analysis only happens when the audio bed changes.
- **API**:
  - `analyze_beats(items, base_dir)` → `{bpm, beats: [t0, t1, ...]}` or None
  - `load_cached_beats(base_dir, items)` → cached result if fresh, else None
  - `audio_items_from_plan(plan)` → extracts (clip_path, duration) pairs from the audio track

### Frontend (`frontend/timeline.js` + `.py`)
- **New prop**: `beats: {bpm, beats} | null`
- **Drawing**: Beat markers are drawn on the ruler band:
  - Thin cyan tick at each beat time
  - Stronger tick every 4th beat (downbeat estimate)
  - BPM label near the start of the ruler ("120 BPM")
- **API**: `timeline.set_beats(beats)` pushes markers to the widget.

### UI (`frontend/project_tab.py` + `app.py`)
- **"Analyze Beats" button** in the Project tab, visible only when an audio track exists.
- **Handler** (`analyze_project_beats`):
  - Checks cache first (fast path).
  - Runs librosa analysis in a background thread via `run.io_bound`.
  - Pushes results to the timeline and notifies the user.
- **Project load**: Cached beats are automatically loaded when opening a project with an audio track.

## Dependencies
Added to `requirements.txt`:
- `librosa>=0.10.0` — beat tracking, tempo estimation
- `numpy>=1.24.0` — audio array manipulation (librosa dependency)

Librosa pulls in: scipy, soundfile, numba, scikit-learn, pooch, and others (~150MB installed).

## Usage
1. Enable the audio track in the Project tab.
2. Add rendered audio clips to the audio track (drag from Media tab or upload).
3. Click "Analyze Beats" in the Project tab.
4. Beat markers appear on the timeline ruler with a BPM label.
5. Results are cached until the audio bed changes (clip swap, resize, reorder).

## Future Work (Phase 2)
- **Snapping**: Feed beat times into the resize/reorder snap logic (`boundsOf`) so segment boundaries can snap to beats.
- **Downbeat detection**: Use librosa's `librosa.beat.plp` for actual downbeat estimation instead of the every-4th-beat heuristic.
- **Waveform display**: Draw the audio waveform on the audio track row (mentioned in README TODOs).

## Testing
- Unit tests for cache logic, key generation, and plan extraction (`tests/test_beats.py`).
- Integration test with real audio fixture (120 BPM percussive pattern) verifies end-to-end analysis.
- All 141 existing tests continue to pass.
