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
- **Drop between segments**: hovering an OS file drag near a slot boundary (within ~12px) switches to insertion mode — a dashed cyan line marks the point, and dropping creates one new segment per file *between* the two existing segments (`insert_segments()` in `backend/plan_ops.py`), pushing them right. With Snap to Beat on, each new segment spans 4 beats ending on a beat (Insert/Fill rule) and the track's boundaries from the insertion point onward are re-locked so the shifted ones stay on the music.

## Phase 4: Energy banding (done)
- **Energy sections**: the same analysis pass that finds beats also bands the
  track's loudness into low/mid/high sections (`_energy_sections()` in
  `backend/beats.py`). RMS is computed per frame and smoothed over a ~3 s window
  (reflect-padded, so the track's edges don't ramp toward silence and invent fake
  quiet intro/outro sections); frames are split at the 33rd/66th percentiles of
  the smoothed curve — thresholds relative to the track itself, so a quiet song
  still gets a meaningful "high" — and contiguous runs become sections. Runs
  shorter than 1 s are absorbed into their longer neighbour (`_merge_short_runs`)
  so a brief blip can't flicker a section of its own. Tracks whose loudness
  barely varies (< ~10% spread between the band thresholds) get no sections at
  all — there's nothing worth highlighting.
- **Result shape**: `analyze_beats` now returns `{bpm, beats, energy}`, where
  `energy` is `{'sections': [{'start', 'end', 'level'}]}` (level in
  low/mid/high) or None. A track with no steady beat but real dynamics still
  produces a result (`bpm: None`, empty `beats`) so the energy strip works for
  ambient/pad material too; only fully silent/featureless audio returns None.
- **Cache**: rides along in `renders/beats.json` under the same content key —
  `_CACHE_VERSION` bumped to 3, so existing caches re-analyze once automatically.
- **Frontend** (`timeline.js` + `.py`): new `energy` prop and `set_energy()`;
  the widget draws a thin (8 px) strip between the ruler and the first track row,
  colouring each section with a warm intensity ramp (dim slate → orange → red),
  thin dividers at boundaries, and an "Energy" label in the gutter.
- **UI** (`app.py`): `push_beats()` pushes beats and energy together (the analysis
  result carries both); the Analyze Beats toast now summarises both ("Detected N
  beats at X BPM, M energy sections"). Cached results load on project open as
  before.

## Phase 5: Structural change points (done)
- **Section boundaries**: `_structural_boundaries()` in `backend/beats.py` finds
  where the *music* changes (verse→chorus, drop, breakdown…), independent of the
  loudness banding. It builds a per-frame feature vector from MFCCs (minus c0),
  chroma and spectral shape (centroid/rolloff/bandwidth), z-normalises each
  dimension across the track, trims ~0.2 s off each end (librosa's zero-padded
  edge frames would otherwise dominate the normalised space), smooths over ~1 s,
  then computes a novelty curve: at every frame, the distance between the mean
  feature vector of the `window_s` (2 s) before it and the one after (cumsum
  window means, so it's O(n)).
- **Guards against spurious detections** — this is a heuristic, not ground truth:
  - candidates must sit ≥ `min_gap_s` (8 s) apart, strongest first;
  - the track's features must actually move: if the strongest interior novelty
    is less than ~3× the average, there's no structure (loops/pads get nothing);
  - a boundary only survives at ≥ 30% of the track's own peak novelty, and at
    most `duration // 10` boundaries are kept;
  - candidates must clear the track edges by `window_s + smooth_s` — comparison
    windows overlapping the feature matrix's unreliable head/tail read as fake
    changes;
  - adjacent sections with nearly identical mean features (cosine > 0.97) are
    merged back together (`_drop_similar_boundaries`), so repeated material
    doesn't split into fake new sections.
- **Result shape**: `analyze_beats` now returns `{bpm, beats, energy, structure}`;
  `structure` is `{'boundaries': [t, ...]}` or None. `_CACHE_VERSION` bumped to
  4 (existing caches re-analyze once). Segmentation failures are best-effort —
  they never cost the beats or energy curve.
- **Frontend** (`timeline.js` + `.py`): new `structure` prop and
  `set_structure()`; each boundary is drawn as a thin dashed vertical line from
  the ruler down across all track rows, so sections read as dividers between
  segments. The Analyze Beats toast adds "N section changes".
- **Accuracy expectations**: on real music expect major changes (drops,
  verse/chorus switches) to be caught and minor ones missed or occasionally
  invented; the constants (`smooth_s`, `window_s`, `min_gap_s`, thresholds) are
  parameters of `_structural_boundaries` if tuning is needed.

## Phase 6: Manual onset beat (done)
- **Problem**: librosa's first detected beat isn't always the true downbeat —
  a pickup note or a weak intro can make it lock onto a later beat, and since
  the ruler's downbeat estimate counts every 4th beat from `beats[0]`, the whole
  track reads as off-phase.
- **Interaction**: Cmd-click (or Option-click) any beat tick on the ruler to mark
  it as the onset — the beat that starts bar 1. The click must land within ~8 px
  of a tick (`ONSET_TOL_PX`); a plain click still scrubs the playhead, and the
  modifier check happens before scrubbing so it never seeks too.
- **Effect**: the downbeat estimate re-phases from the chosen beat (strong ticks
  every 4th beat counting from it, beats before it keep its phase), and the onset
  itself is drawn as a bright cyan tick with a small triangle above the ruler.
  Beat snapping / Insert / Fill are unaffected — they lock to nearest beats, not
  to the phase.
- **Persistence**: the chosen index is stored in two places. The project file
  (`timeline.json` → `RenderPlan.beat_onset`) is the durable one — it survives
  cache invalidation, so an audio edit that forces a fresh analysis doesn't lose
  the choice; `push_beats()` re-applies it (clamped to the beat list) whenever
  beats are pushed. `save_beat_onset()` in `backend/beats.py` also writes it into
  the cached analysis (`renders/beats.json` → `result['onset']`) as a fast path;
  when both exist, the plan's choice wins. Older project files without the key
  load with no stored onset (beat 0). The widget adopts whatever index the pushed
  beats carry.
- **Wiring**: the widget emits `'beatonset' {index, t}`; `app.py` stores it on
  the in-memory beats state, echoes it back to the ruler, saves it into the plan
  and the cache (with a confirmation toast).

## Testing
- Unit tests for cache logic, key generation, plan extraction, head/tail extension, energy banding, structural segmentation, and onset persistence (`tests/test_beats.py`).
- Integration test with real audio fixture (120 BPM percussive pattern) verifies end-to-end analysis; a second integration test generates a quiet→loud→quiet bed with ffmpeg and checks the low/high/low sectioning.
- All existing tests continue to pass.
