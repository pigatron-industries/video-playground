# Keyframe App — NiceGUI + canvas hybrid

A local tool for building a video from keyframed segments: each segment holds
a prompt plus optional start/end frame images, gets rendered into a clip by an
external generation API (or you upload one), and the clips are concatenated
into `final.mp4`. The timeline is editable — insert/duplicate/delete/reorder/
resize — across up to three tracks.

## Run it
```bash
pip install -r requirements.txt
python launch.py
```
Opens at http://127.0.0.1:8080. Set `native=True` in `launch.py` once you want
it in a real desktop window (via pywebview) instead of a browser tab.

Generation talks to the diffusers-playground workflow API on
`http://localhost:8070` by default; override with `VIDEO_API_BASE_URL`.

## Layout
```
launch.py               entry point — mounts API + page, restores last project,
                        starts the render-queue worker
backend/
  models.py             Segment / Track / RenderPlan schemas (+ legacy migration)
  plan_ops.py           every timeline edit: add/duplicate/remove/move/resize
  storage.py            project folder persistence, content-addressed media
  queue.py              single background worker draining segment renders
  generate.py           generation-API client (queue job, poll, store clip)
  render.py             ffmpeg helpers + final concat
  api.py                /api/* routes (project state, images/clips/renders, etc.)
frontend/
  app.py                the NiceGUI page: toolbar, sidebar tabs, timeline wiring
  timeline.py/.js       native timeline widget — canvas rows, drag/click logic,
                        playhead + ruler scrubbing
  compositor.py/.js     live multi-track preview — synced video slots driven by
                        one playhead (instant seek, no pre-render)
  segment_tab.py        selected-segment editor (prompt, frames, clip, generate)
  project_tab.py        resolution + track count / mirror-right settings
  media_tab.py          browse the project's stored clips/images
  render_queue_tab.py   pending renders and their statuses
tests/                  pytest suite for models, plan_ops, nav & track helpers
```

## Tracks
A `RenderPlan` holds a list of **tracks** (1–3, configurable in the Project
tab; default 1). Each track is an ordered list of segments laid end to end from
t=0 *within that row*; segment ids are globally unique across tracks. Track 0
is Main, track 1 Left, track 2 Right — positional, no ids. The second track
carries a `mirror_right` flag: with it on, the right side of the preview shows
a horizontally flipped copy of the left track's video instead of an independent
third track (and its timeline row is hidden). Compositing side tracks into the
*final output* isn't wired up yet — concat currently uses each segment's own
clip, main track first; the live preview does composite them.

Older projects saved as a flat `segments` list migrate automatically: the list
becomes the single Main track (a pydantic before-validator in `models.py`).

Selection is a pair — selected track plus optional segment on it. Insert acts
on the selected track; Duplicate/Delete/resize are id-based and find their own
track, so stale selections fail safely. Arrow keys: ←/→ move within a track,
↑/↓ switch tracks (skipping hidden rows).

## Timeline widget
`frontend/timeline.js` is plain client-side canvas code wrapped by
`frontend/timeline.py`. Python owns the state and pushes props (`tracks`,
statuses, prompts, selection, cursor); the widget reports settled interactions
back as events — `select {track,id}`, `resize {track,id,duration}`,
`reorder {track,from,to}`, `seek {t}` — which app.py applies through
`plan_ops` and saves. Dragging never touches Python mid-gesture, so it stays
responsive; a hidden right row is filtered client-side via the payload's
per-track `hidden` flag, so event track indices always point at real plan
tracks. The ruler band scrubs the playhead: seeks stream to app.py (throttled
while dragging) and drive the compositor preview; selecting a segment moves
the playhead to its start.

## Preview compositor
`frontend/compositor.js` (+ `compositor.py`) is the live multi-track preview:
one video slot per visible track — [Left | Main | Right], or a flipped copy of
the left track when mirror-right is on — all driven by a single global
playhead time. Tracks run concurrently from t=0 within their own row, so the
cursor maps directly onto every slot: crossing a segment boundary swaps that
slot's `src`, everything else is an instant seek. Nothing is pre-rendered;
play/pause/loop and the time readout are client-side, and playback ticks back
to app.py so the timeline playhead follows along. The final encoded output
(per-track concat strips assembled into thirds) is still to come — the preview
is not pixel-identical to it by design.

## Storage
A project is a folder: `timeline.json` (the plan, with backups before each
save), `images/`, `clips/` and `renders/`. Rendered/uploaded clips are stored
content-addressed (`<sha256>.mp4`) so identical renders dedupe and re-rendering
never clobbers an earlier take — previous takes stay reachable via the
segment's history. The last opened folder is remembered in a config file and
restored on launch.

## Tests
```bash
.venv/bin/python -m pytest tests/ -q
```
Covers the track model + legacy migration, all plan_ops edits (including
track-scoping rules), arrow-key navigation helpers, and track-count resizing.

## Known gaps / TODOs
- The final output doesn't composite tracks yet: `concat` still lays every
  segment's clip end to end. Planned: cached per-track concat strips + one
  ffmpeg assembly pass into thirds (with `hflip` for mirror-right).
- Drag-in source clips with trim handles and a waveform on the timeline are
  still to come (trim/speed ffmpeg plumbing exists in `render.py`).