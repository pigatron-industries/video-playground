# Beat Analysis Feature

## Overview
Added beat detection to the audio track using librosa. The feature analyzes the concatenated audio bed (same content as renders/audio.m4a) and marks beats on the timeline ruler with tick marks and a BPM label.

## Implementation

### Backend (`backend/beats.py`)
- **Beat detection**: Uses `librosa.beat.beat_track` to detect tempo and beat timestamps.
- **Audio bed building**: Concatenates audio track segments (trimmed to their segment durations) into a single m4a file via ffmpeg, mirroring the render pipeline's `_mux_audio_bed`.
- **Decoding**: Converts the m4a bed to mono 22kHz WAV via ffmpeg for reliable librosa/soundfile loading.
- **Caching**: Results are cached as `renders/beats.json` with a sidecar key file (`renders/beats.key`). The key is a content hash of clip identities + durations, so re-analysis only happens when the audio bed changes. Cached results also carry a small version tag (`v`), so caches written by older analysis logic are treated as stale and re-analyzed automatically.
- **Head/tail extension**: librosa's global DP tracker can skip an intro whose onset envelope is weak or sparse (the first beat lands well after the music starts) and end its path before the music does (during a fade-out it drops beats that are still clearly present). When the first/last detected beat sits more than two median inter-beat intervals inside the audio, `beat_track` is re-run on a slice covering that end plus a few beats of context (so it locks onto the same grid) and the earlier/later beats are merged in (`_extend_beats_to_head` / `_extend_beats_to_tail`). Each repeats until no new beats appear. Re-running doesn't always recover an abrupt intro, so as a fallback the head grid is walked backwards from the first detection while each candidate beat still has onset evidence (≥ 25% of the mean onset strength at the confirmed beats near the start) — a silent or pad-only lead-in stops the walk. Best-effort throughout: a failure just keeps the original detections.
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
- **"Analyze Beats" button** in the Segment tab → Load tab, visible only when an audio segment is selected.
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
3. Click "Analyze Beats" in the Segment tab → Load tab (select an audio segment first).
4. Beat markers appear on the timeline ruler with a BPM label.
5. Results are cached until the audio bed changes (clip swap, resize, reorder).
6. Toggle "Snap to Beat" in the timeline toolbar; dragging a segment's right edge then locks it to the nearest beat.

## Future Work
- **Downbeat detection**: Use librosa's `librosa.beat.plp` for actual downbeat estimation instead of the every-4th-beat heuristic.
- **Waveform display**: Draw the audio waveform on the audio track row (mentioned in README TODOs).


## Phase 2: Snap to Beat (done)
- **"Snap to Beat" toggle** in the timeline toolbar (next to Duplicate/Insert/Delete);
  highlighted cyan while active. Turning it on with no beats analyzed shows a hint
  pointing at the Analyze Beats button. The preference is stored on the plan
  (`RenderPlan.snap_to_beats` → timeline.json) and restored when a project is opened;
  older projects without the key load with snapping off.
- **Client-side snapping** (`timeline.js`): dragging a segment's right edge locks it
  to the nearest beat within `SNAP_TOL_PX` (12 px ≈ 0.3 s at PPS=40). The scan uses
  the sorted beat list and stops early once past the tolerance window. Snapped
  durations keep full precision — the usual 0.1 s rounding would pull them off the beat.
- **Visual feedback**: while resizing with snapping on, a dashed cyan line marks the
  edge when it's locked to a beat.
- **Follow-up segments keep their beat span** (`resnap_after_resize()` in
  `backend/plan_ops.py`): detected intervals are rarely perfectly even, so keeping a
  later segment's length in seconds doesn't keep its end on the music once an earlier
  resize shifts it. Instead each segment after the resized one keeps the *number of
  beats* it spanned — its old start/end map to their nearest detected beats, and its
  new end locks to the beat that many intervals after its new start. Off-grid ends
  keep a nearest-beat estimate of their span; segments past the last beat or under
  MIN_DURATION keep their duration.
- **Server side** (`app.py`): `toggle_snap_to_beat()` flips per-page state and pushes
  the `snapToBeat` prop via `Timeline.set_snap_to_beat()`; all ruler-beat updates now
  go through `push_beats()`, which also tracks whether beats are loaded for the hint.
- The settled duration still passes through `resize_segment()`'s frame quantization,
  so a snapped boundary can be off by at most one frame (<0.04 s) — unavoidable since
  durations are stored as integer frames.
- **Insert with snapping**: when "Snap to Beat" is on and beats are loaded, clicking
  Insert adds a segment spanning exactly 4 beats instead of the 5 s default. The end
  locks to the nearest detected beat (`beat_snapped_duration()` in `backend/beats.py`,
  using the median inter-beat interval so a stray detection glitch can't skew it);
  with evenly spaced beats and an on-grid start that's exactly 4 intervals.
- **Reorder snapping**: when "Snap to Beat" is on and beats are loaded, dropping a
  drag-reorder re-locks the boundaries from the first affected slot onward
  (`snap_track_to_beats()` in `backend/plan_ops.py`): each segment's duration is
  adjusted so its end lands on the nearest detected beat in its new position. Slots
  before the move keep their durations exactly, even when off-grid. A beat that would
  squash a segment below MIN_DURATION is skipped for the next viable one; segments
  running past the last beat keep their duration. Durations stay frame-quantized, so
  boundaries can be off by at most half a frame — same caveat as edge-resize.
  Cross-track moves (dragging a segment onto another row) re-snap both rows: the
  destination from the insertion slot, the source from where the gap closed.

## Phase 3: Finder file drops (done)
- **Drag any file from Finder** onto a timeline segment to assign it as that segment's clip.
- The client uploads the first dropped file via `POST /api/projects/files`, which stores it content-addressed in `clips/` and returns the filename.
- The widget then emits a `'filedrop'` event; Python applies the same kind rules as Media-tab drops (video → audio segment extracts sound, audio can't stand in for picture), assigns the clip, selects the segment, and notifies.
- Visual feedback: the target block gets the same dashed highlight during the drag as Media-tab clips do.

## Testing
- Unit tests for cache logic, key generation, plan extraction, and head/tail extension (`tests/test_beats.py`).
- Integration test with real audio fixture (120 BPM percussive pattern) verifies end-to-end analysis.
- All 141 existing tests continue to pass.
