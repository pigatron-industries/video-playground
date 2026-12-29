from fastapi import APIRouter, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from backend.beats import (analyze_beats, audio_items_from_plan,
                           beat_snapped_duration, duration_in_beats,
                           load_cached_beats)
from backend.models import OpenProjectRequest, RenderPlan, Segment
from backend.plan_ops import (DEFAULT_DURATION, add_segment, assign_clip,
                              duplicate_segment, fill_track, remove_segment,
                              resize_segment, set_clip_offset)
from backend.queue import render_queue
from backend.render import concat_segments, probe_duration
from backend.storage import (active_folder, load_plan, project_dir, resolve_clip,
                             save_clip, save_image, save_plan, set_active_folder)

router = APIRouter()


# ---------------------------------------------------------------------------
# Request bodies for the AI/editing endpoints below. Durations are always in
# seconds (the user-facing unit); they're stored as integer frames by plan_ops.
# ---------------------------------------------------------------------------
class InsertSegmentRequest(BaseModel):
    """Insert one new segment into a track. ``before_id`` places it before that
    segment (append when None). ``duration`` is optional: with beat snapping on
    (the request's flag, else the project's Snap to Beat preference) and fresh
    beats cached, a new segment spans 4 beats ending on a detected beat — the
    same rule the timeline's Insert button uses; otherwise it falls back to the
    default duration. ``clip`` is an absolute filesystem path: the file is stored
    content-addressed in clips/ and assigned to the new segment in one call, so
    you can go from "here's a video file" to "playable timeline block" without a
    second request."""
    before_id: str | None = None
    duration: float | None = None
    snap_to_beats: bool | None = None
    clip: str | None = None
    # Length as a whole number of beats instead of seconds — converted with the
    # project's beat analysis (the segment ends on the detected beat that many
    # intervals after its start). Wins over ``duration``; needs an analyzed audio
    # track.
    duration_beats: int | None = None


class FillTrackRequest(BaseModel):
    """Append segments until the track reaches ``target_end`` seconds. Beat
    snapping follows the same rule as InsertSegmentRequest."""
    target_end: float
    snap_to_beats: bool | None = None


class SegmentUpdateRequest(BaseModel):
    """Edit a segment in place; only the fields present are changed.
    ``clip`` is either an absolute filesystem path (stored content-addressed in
    clips/ like InsertSegmentRequest's) or a filename already in clips/ — either
    way it makes the segment playable straight away, the same as dropping a file
    onto its timeline block."""
    duration: float | None = None
    prompt: str | None = None
    mirror: bool | None = None
    # Keep this segment's clip sound out of the final mix (see RenderPlan.
    # keep_clip_audio for the project-level switch).
    muted: bool | None = None
    clip: str | None = None
    # Seconds into the clip file where playback starts (clamped so the segment's
    # full length still fits inside the clip).
    clip_offset: float | None = None
    # New length as a whole number of beats instead of seconds — converted with
    # the project's beat analysis so the segment ends on the detected beat that
    # many intervals after its start. Wins over ``duration``; needs an analyzed
    # audio track.
    duration_beats: int | None = None


def _seg_payload(seg: Segment) -> dict:
    """A segment as JSON for API responses — its fields plus the derived
    ``duration_seconds`` (a pydantic property, so not serialized by default)."""
    return {**seg.model_dump(), "duration_seconds": seg.duration_seconds}


def _require_project() -> RenderPlan:
    """The open project's plan, or a 400 when no folder is open (load_plan
    raises via project_dir — this just gives the editing routes one check)."""
    if active_folder() is None:
        raise HTTPException(400, "No project folder open")
    return load_plan()


def _cached_beats(plan: RenderPlan) -> dict | None:
    """The fresh cached beat analysis for the plan's audio track, or None when
    there's no audio track / nothing analyzed yet."""
    base = active_folder()
    if base is None:
        return None
    items = audio_items_from_plan(plan)
    return load_cached_beats(base, items) if items else None


def _resolve_track(plan: RenderPlan, track_idx: int):
    if not (0 <= track_idx < len(plan.tracks)):
        raise HTTPException(404, f"No track {track_idx} in the open project")
    return plan.tracks[track_idx]


def _snap_duration(plan: RenderPlan, start: float, override: bool | None) -> float | None:
    """Beat-snapped duration for a segment starting at ``start``, or None when
    snapping is off / no beats are cached. ``override`` (the request's flag)
    wins over the project's Snap to Beat preference."""
    snap = plan.snap_to_beats if override is None else override
    if not snap:
        return None
    beats = (_cached_beats(plan) or {}).get('beats') or []
    return beat_snapped_duration(beats, start) if beats else None


def _beats_duration(plan: RenderPlan, start: float, n_beats: int) -> float:
    """Length of ``n_beats`` beats from ``start``, locked to the detected grid —
    a 400 when the project has no fresh beat analysis to convert with."""
    beats = (_cached_beats(plan) or {}).get('beats') or []
    duration = duration_in_beats(beats, start, n_beats)
    if duration is None:
        raise HTTPException(
            400, "duration_beats needs a beat analysis — analyze the audio "
                 "track first (GET /projects/beats?analyze=true)")
    return duration


# ---------------------------------------------------------------------------
# Projects / plans
# ---------------------------------------------------------------------------
@router.get("/projects/state")
def project_state() -> dict:
    """Return the currently active project (folder path + plan) or null if none is open."""
    folder = active_folder()
    if folder is None:
        return {"path": None, "plan": None}
    return {"path": str(folder), "plan": load_plan()}


@router.post("/projects/open")
def open_project(req: OpenProjectRequest) -> dict:
    """Point the app at a project folder (creating it if needed) and load
    its timeline into the in-memory session state so the UI can restore
    the canvas. Returns the resolved folder path plus the plan."""
    folder = set_active_folder(req.path)
    return {"path": str(folder), "plan": load_plan()}


@router.post("/projects")
def save_project(plan: RenderPlan) -> RenderPlan:
    save_plan(plan)
    return plan


@router.get("/projects")
def get_project() -> RenderPlan:
    return load_plan()


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
@router.post("/projects/images")
async def upload_image(file: UploadFile) -> dict:
    data = await file.read()
    dest = save_image(file.filename, data)
    # dest.name is the content-addressed (deduplicated) filename.
    return {"path": str(dest), "url": f"/api/projects/images/{dest.name}"}


@router.get("/projects/images/{filename}")
def get_image(filename: str) -> FileResponse:
    path = project_dir() / "images" / filename
    if not path.exists():
        raise HTTPException(404, "Image not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Rendered clips — content-addressed (<sha256>.mp4) files written by
# backend/generate.py into clips/, played in the preview window once a
# segment's status is "done".
# ---------------------------------------------------------------------------
@router.post("/projects/files")
async def upload_project_file(file: UploadFile) -> dict:
    """Store a file dropped from the OS (Finder) into clips/ under its
    content-addressed name. Returns the stored filename so the client can emit
    'filedrop' and Python can assign it to the target segment."""
    if not active_folder():
        raise HTTPException(400, "No project folder open")
    data = await file.read()
    # Write to a temp file, then save_clip content-addresses it.
    import tempfile
    from pathlib import Path
    suffix = Path(file.filename or '').suffix.lower() or '.mp4'
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(data)
        tmp_path = Path(tmp.name)
    try:
        dest = save_clip(tmp_path)
        return {"name": dest.name}
    finally:
        tmp_path.unlink(missing_ok=True)


@router.post("/projects/files/from-path")
async def upload_project_file_from_path(req: dict) -> dict:
    """Store a file from an absolute filesystem path (sent by apps like XnViewMP
    that drag with text/uri-list instead of File objects). The path is read
    directly and stored content-addressed in clips/."""
    if not active_folder():
        raise HTTPException(400, "No project folder open")
    path_str = req.get('path')
    if not path_str:
        raise HTTPException(400, "Missing 'path' in request body")
    from pathlib import Path
    src_path = Path(path_str)
    if not src_path.is_file():
        raise HTTPException(404, f"File not found: {path_str}")
    dest = save_clip(src_path)
    return {"name": dest.name}


@router.get("/projects/clips/{filename}")
def get_clip(filename: str) -> FileResponse:
    path = project_dir() / "clips" / filename
    if not path.exists():
        raise HTTPException(404, "Clip not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Derived renders — artifacts rendered from project media (composite.mp4,
# tracks/track-<n>.mp4 + pieces/, composite/<chunk>.mp4, audio.m4a), kept in
# renders/ so they never mix with the raw clips/ folder. Fixed-name files carry
# a .key sidecar recording the content key they were rendered from; pieces and
# chunks are content-addressed by their own keys.
# ---------------------------------------------------------------------------
@router.get("/projects/renders/{filename}")
def get_render(filename: str) -> FileResponse:
    path = project_dir() / "renders" / filename
    if not path.exists():
        raise HTTPException(404, "Render not found")
    return FileResponse(path)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
@router.post("/projects/segments/{segment_id}/render")
def render_segment(segment_id: str) -> dict:
    plan = load_plan()
    segment = plan.find(segment_id)
    if not segment:
        raise HTTPException(404, f"No segment {segment_id} in the open project")

    segment.status = "queued"
    save_plan(plan)
    render_queue.enqueue(segment_id)
    return {"status": "queued", "segment_id": segment_id}


@router.get("/projects/segments/{segment_id}/status")
def segment_status(segment_id: str) -> Segment:
    plan = load_plan()
    segment = plan.find(segment_id)
    if not segment:
        raise HTTPException(404, f"No segment {segment_id} in the open project")
    return segment


@router.post("/projects/concat")
def concat_project() -> dict:
    plan = load_plan()
    missing = [s.id for t in plan.tracks for s in t.segments if s.status != "done"]
    if missing:
        raise HTTPException(400, f"Segments not yet rendered: {missing}")
    if not any(t.segments for t in plan.video_tracks):
        # An audio-only project has no picture to mux onto.
        raise HTTPException(400, "The video tracks have no segments")
    final_path = concat_segments(plan)
    return {"output_path": str(final_path)}


# ---------------------------------------------------------------------------
# Timeline editing — the same operations the UI performs through plan_ops, so
# an AI client (or any HTTP caller) can read the timeline and edit it directly.
# Edits mutate the shared in-memory plan and save; the open page picks them up
# via its live-refresh timer (see frontend/app.py's refresh_live_panels).
# ---------------------------------------------------------------------------
@router.get("/projects/beats")
def get_beats(analyze: bool = False) -> dict:
    """The project's beat analysis: ``{bpm, beats, energy, structure}`` from the
    cache, or ``result: null`` when nothing has been analyzed (or the audio bed
    changed since). Pass ``analyze=true`` to run the librosa pass now — it runs
    on a worker thread (this is a sync route) and caches its result."""
    plan = _require_project()
    base = active_folder()
    items = audio_items_from_plan(plan)
    result = load_cached_beats(base, items) if items else None
    if result is None and analyze:
        if not items:
            raise HTTPException(400, "The project has no rendered audio segments to analyze")
        result = analyze_beats(items, base)
    return {"result": result, "onset": plan.beat_onset}


@router.post("/projects/tracks/{track_idx}/segments")
def insert_track_segment(track_idx: int, req: InsertSegmentRequest) -> dict:
    """Insert one new segment into a track — before ``before_id``, or appended
    when it's None. With ``clip`` (an absolute filesystem path), the file is
    stored content-addressed in clips/ and assigned to the new segment in the
    same call, so you get a playable block in one request. Returns the created
    segment."""
    plan = _require_project()
    track = _resolve_track(plan, track_idx)
    if req.before_id is not None and track.index_of(req.before_id) is None:
        raise HTTPException(404, f"No segment {req.before_id} on track {track_idx}")

    duration = req.duration
    start = (track.span_of(req.before_id)[0] if req.before_id is not None
             else track.duration)
    if req.duration_beats is not None:
        # Explicit beat count wins over both the seconds value and snapping.
        duration = _beats_duration(plan, start, req.duration_beats)
    elif duration is None:
        # No explicit length: snap to the beat grid when that's asked for and
        # beats are cached (the Insert button's rule), else the default.
        duration = _snap_duration(plan, start, req.snap_to_beats)
    seg = add_segment(plan, track_idx, before_id=req.before_id,
                      duration=duration if duration is not None else DEFAULT_DURATION)

    # One-call clip assignment: store the file content-addressed and wire it up.
    if req.clip:
        from pathlib import Path
        src = Path(req.clip).expanduser()
        if not src.is_file():
            raise HTTPException(404, f"Clip file not found: {req.clip}")
        dest = save_clip(src)
        assign_clip(seg, str(dest))

    save_plan(plan)
    return {"segment": _seg_payload(seg)}


@router.post("/projects/tracks/{track_idx}/fill")
def fill_track_endpoint(track_idx: int, req: FillTrackRequest) -> dict:
    """Append empty segments until the track reaches ``target_end`` seconds —
    the timeline Fill button's operation. Each new segment spans 4 beats when
    beat snapping applies and beats are cached; the last is trimmed so the
    track ends exactly at ``target_end``."""
    plan = _require_project()
    track = _resolve_track(plan, track_idx)
    snap = plan.snap_to_beats if req.snap_to_beats is None else req.snap_to_beats
    beats = ((_cached_beats(plan) or {}).get('beats') or None) if snap else None
    added = fill_track(plan, track_idx, req.target_end, beats=beats)
    save_plan(plan)
    return {"added": [s.id for s in added], "count": len(added),
            "track_duration": track.duration}


@router.patch("/projects/segments/{segment_id}")
def update_segment(segment_id: str, req: SegmentUpdateRequest) -> dict:
    """Edit a segment: ``duration`` (seconds — later segments on its track shift
    automatically), ``duration_beats`` (a whole number of beats, converted with
    the project's beat analysis; wins over ``duration``), ``prompt``, ``mirror``,
    ``muted``, ``clip_offset`` (seconds into the clip where playback starts)
    and/or ``clip``. Only present fields change."""
    plan = _require_project()
    seg = plan.find(segment_id)
    if seg is None:
        raise HTTPException(404, f"No segment {segment_id} in the open project")
    changed = False
    new_duration = req.duration
    if req.duration_beats is not None:
        # Explicit beat count wins over the seconds value; the segment's start
        # on its track anchors where the beat span begins.
        t_idx = plan.track_index_of(segment_id)
        start = plan.tracks[t_idx].span_of(segment_id)[0] if t_idx is not None else 0.0
        new_duration = _beats_duration(plan, start, req.duration_beats)
    if new_duration is not None:
        changed = resize_segment(plan, segment_id, new_duration) or changed
    if req.prompt is not None and req.prompt != seg.prompt:
        seg.prompt = req.prompt
        changed = True
    if req.mirror is not None and req.mirror != seg.mirror:
        seg.mirror = req.mirror
        changed = True
    if req.muted is not None and req.muted != seg.muted:
        seg.muted = req.muted
        changed = True
    if req.clip is not None:
        try:
            src = resolve_clip(req.clip)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc))
        assign_clip(seg, str(save_clip(src)))
        changed = True
    if req.clip_offset is not None:
        # Probe the (possibly just-assigned) clip so the offset can be clamped
        # to what fits; an unprobeable clip only floors the value at 0.
        clip_dur = probe_duration(seg.output_path) if seg.output_path else None
        changed = set_clip_offset(seg, req.clip_offset, clip_dur) or changed
    if changed:
        save_plan(plan)
    return {"segment": _seg_payload(plan.find(segment_id))}


@router.delete("/projects/segments/{segment_id}")
def delete_segment(segment_id: str) -> dict:
    """Remove a segment; later segments on its track slide back to fill its
    time. Returns the index it occupied."""
    plan = _require_project()
    idx = remove_segment(plan, segment_id)
    if idx is None:
        raise HTTPException(404, f"No segment {segment_id} in the open project")
    save_plan(plan)
    return {"removed_index": idx}


@router.post("/projects/segments/{segment_id}/duplicate")
def duplicate_segment_endpoint(segment_id: str) -> dict:
    """Insert a copy of the segment (prompt, frames, clip + earlier takes)
    immediately after it on the same track."""
    plan = _require_project()
    copy = duplicate_segment(plan, segment_id)
    if copy is None:
        raise HTTPException(404, f"No segment {segment_id} in the open project")
    save_plan(plan)
    return {"segment": _seg_payload(copy)}


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}
