# Keyframe App — NiceGUI + canvas hybrid

A local tool for building a video from keyframed segments: each segment holds
a prompt plus optional start/end frame images, gets rendered into a clip by an
external generation API (or you upload one), and the clips are concatenated
into `final.mp4`. The timeline is editable — insert/duplicate/delete/reorder/
resize, including dragging a segment between tracks — across up to three tracks.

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
  render.py             ffmpeg helpers, final concat, rendered composite preview
  api.py                /api/* routes (project state, images/clips/renders, etc.)
frontend/
  app.py                the NiceGUI page: toolbar, sidebar tabs, timeline wiring
  timeline.py/.js       native timeline widget — canvas rows, drag/click logic,
                        playhead + ruler scrubbing
  compositor.py/.js     multi-track preview widget — synced video slots driven
                        by one playhead; shows live slots or the rendered
                        composite mp4 depending on what's fresh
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
`reorder {track,src_track,from,to}` (a drag that crosses rows carries a
different source/destination track), `seek {t}` — which app.py applies through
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
slot's `src`, everything else is an instant seek. During playback each slot's
element plays natively (`video.play()`) on its own decoder — the animation-frame
clock only advances the playhead, swaps src at boundaries and re-seeks elements
that drift more than 0.5s, so steady-state playback involves no per-frame
seeking. Play/pause/loop and the time readout are client-side, and playback
ticks back to app.py so the timeline playhead follows along.

### Rendered composite preview
Once every visible track's segments are rendered, ffmpeg pre-renders the same
layout into a single mp4 (`backend/render.py`) — incrementally, so an edit only
re-encodes what actually changed:

1. **Pieces** — each segment is rendered once into a normalized clip cached under
   `renders/tracks/pieces/<content-key>.mp4` (trim → fixed frame rate → cover fit
   to its slot's cell size, mirror baked in; clip-less segments are black). Each
   clip is cropped exactly once. Untouched segments never re-encode. The whole
   preview pipeline runs at `PREVIEW_SCALE` (half) of the project resolution —
   encode cost scales with pixel count, so this is ~4x faster and still sharp in
   the small preview widget; the final export renders at full size.
2. **Strips** — each track's strip (`renders/tracks/track-<n>.mp4`) is a
   stream-copy concat of its cached pieces: no re-encode, so editing one segment
   costs one small piece render instead of the whole track.
3. **Chunks** — the timeline is cut into windows at every segment boundary across
   the visible tracks; each window is rendered once (strips trimmed to it, cover-
   fitted into their cells so narrow clips scale up and crop top/bottom instead of
   leaving black side bars, a 1px black divider between adjacent slots, mirror
   slots flipped, shorter tracks frozen onto their last frame) and cached under
   `renders/composite/<content-key>.mp4`. A window's key covers its bounds plus
   the segments overlapping it — that's what marks a portion of the timeline
   stale: only windows whose content changed re-render.
4. **Splice** — `composite.mp4` is a stream-copy concat of the chunks, keeping
   its fixed name and `.key` sidecar (the whole-plan key), so "the file exists
   with this sidecar" means "it's fresh". Pieces/chunks no longer referenced by
   the plan are swept after each render.

app.py renders it automatically: once the plan has carried a renderable content
key for ~1.5s without changing, an ffmpeg job runs in the background (live slots
keep showing until its mp4 lands). The preview **auto-switches** to the rendered
composite when one exists and falls back to live slots while it's missing or
rendering; a small corner badge names the current mode (Live / Rendering… /
Rendered). Failures back off for 15s so a bad clip can't spin ffmpeg. For the
final export (`concat_segments`), multi-slot projects render the composite at
full resolution and remux it into `final.mp4` with the audio bed.

## Storage
A project is a folder: `timeline.json` (the plan, with backups before each
save), `images/`, `clips/` and `renders/`. Rendered/uploaded clips are stored
content-addressed (`<sha256>.mp4`) so identical renders dedupe and re-rendering
never clobbers an earlier take — previous takes stay reachable via the
segment's history. The last opened folder is remembered in a config file and
restored on launch.

## API for AI / script-driven editing
The `/api/*` routes double as an editing interface — everything the timeline UI
does is available over HTTP, so an AI client (or any script) can read the
timeline and edit it while you watch:

- `GET /api/projects/state` — open project folder + full plan
- `GET /api/projects/beats?analyze=true` — cached beat analysis (`bpm`, beats,
  energy sections, structural boundaries), or run the librosa pass on demand
- `POST /api/projects/tracks/{i}/segments` — insert a segment (`before_id?`,
  `duration?`, `clip?` — an absolute file path stored content-addressed and
  assigned in the same call; with Snap to Beat on and beats cached it spans
  4 beats)
- `POST /api/projects/tracks/{i}/fill` — append segments up to `target_end`
- `PATCH /api/segments/{id}` — set `duration` (seconds), `prompt`, `mirror`,
  or `clip` (an absolute file path, stored content-addressed like insert's, or
  a filename already in `clips/`)
- `DELETE /api/segments/{id}`, `POST /api/segments/{id}/duplicate`

Edits mutate the same in-memory plan the UI uses and are saved to
`timeline.json`; an open page picks them up within ~0.5 s via its live-refresh
timer (it fingerprints the layout and beat cache, so internal edits never cause
a redundant redraw).

## MCP server
The same operations are exposed as [MCP](https://modelcontextprotocol.io) tools
for AI clients like OpenClaw or Claude Desktop. The app serves them over
streamable HTTP at `http://127.0.0.1:8099/mcp`, sharing the running process's
in-memory plan — so MCP edits appear in the open browser just like REST ones.

Tools: `get_project_state`, `get_beats` (`analyze?`), `insert_segment`
(`track_idx`, `before_id?`, `duration?`, `snap_to_beats?`, `clip?`),
`fill_track`, `update_segment`, `delete_segment`, `duplicate_segment`.

Client config (OpenClaw / Claude-style JSON):
```json
{
  "mcpServers": {
    "keyframe-timeline": {
      "url": "http://127.0.0.1:8099/mcp"
    }
  }
}
```

Clients that only speak stdio can run `python -m backend.mcp_server` instead —
it reopens the last project from `config.json`, but it's a separate process, so
an already-open browser won't see its edits until reload.

## Tests
```bash
.venv/bin/python -m pytest tests/ -q
```
Covers the track model + legacy migration, all plan_ops edits (including
track-scoping rules), arrow-key navigation helpers, track-count resizing, the
rendered-composite pipeline (layout/key rules + mocked ffmpeg commands), and
the REST editing endpoints (`tests/test_api_editing.py`).

## Known gaps / TODOs
- The final output doesn't composite tracks yet: `concat` still lays every
  segment's clip end to end (main track first, side tracks appended). The
  rendered preview already builds the right thing (pieces → per-track strips →
  window chunks with `hflip` for mirror-right); re-wiring "Render" onto it is
  the follow-up. The concat *is* incremental now: uniform-size clips splice
  losslessly, mixed sizes cache letterbox-fitted pieces under
  `renders/final/pieces/`, and a `.key` sidecar makes an unchanged Render click
  a no-op.
- Drag-in source clips with trim handles and a waveform on the timeline are
  still to come (trim/speed ffmpeg plumbing exists in `render.py`).