"""MCP server for the Keyframe timeline app.

Exposes the same editing operations as the REST API (insert/fill/update/delete/
duplicate segments, read beats) as MCP tools, so an AI client like OpenClaw or
Claude Desktop can drive the timeline directly.

Two ways to run it:

* **Mounted on the running app** (preferred — shares the in-memory plan, so
  edits show up in the open browser within ~0.5s via its live-refresh timer):

      from backend.mcp_server import mount_mcp
      mount_mcp(nicegui_app)          # serves streamable HTTP at /mcp

* **Standalone over stdio** (for MCP clients that only speak stdio; spawns its
  own process and reopens the last project from config.json — edits land on
  disk but an already-open browser won't see them until it reloads):

      python -m backend.mcp_server
"""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from backend import storage
from backend.beats import (analyze_beats, audio_items_from_plan,
                           beat_snapped_duration, duration_in_beats,
                           load_cached_beats)
from backend.models import RenderPlan, Segment
# plan_ops functions the tools wrap; the two whose names collide with tool
# names get underscore aliases so the wrappers can call them without recursion.
from backend.plan_ops import (DEFAULT_DURATION, add_segment, assign_clip,
                              remove_segment, resize_segment, set_clip_offset)
from backend.plan_ops import duplicate_segment as _duplicate_segment_impl
from backend.plan_ops import fill_track as _fill_track_impl
from backend.render import probe_duration

mcp = MCPServer(
    "keyframe-timeline",
    version="1.0.0",
    description="Edit the Keyframe video timeline: insert/fill/update/delete/"
                "duplicate segments, assign clips, read beat analysis. Operates "
                "on the project currently open in the running app instance.",
)


def _require_plan() -> RenderPlan:
    """The open project's plan, or an error when no folder is open."""
    if storage.active_folder() is None:
        raise RuntimeError("No project folder open")
    return storage.load_plan()


def _seg_dict(seg: Segment) -> dict[str, Any]:
    """Segment as a plain dict for MCP responses (includes the derived
    duration_seconds, which pydantic doesn't serialize by default)."""
    return {**seg.model_dump(), "duration_seconds": seg.duration_seconds}


def _cached_beats(plan: RenderPlan) -> dict | None:
    base = storage.active_folder()
    if base is None:
        return None
    items = audio_items_from_plan(plan)
    return load_cached_beats(base, items) if items else None


@mcp.tool()
def get_project_state() -> dict[str, Any]:
    """Get the currently open project: folder path and full timeline plan
    (tracks with their segments, snap-to-beat setting, beat onset)."""
    folder = storage.active_folder()
    if folder is None:
        return {"path": None, "plan": None}
    return {"path": str(folder), "plan": storage.load_plan().model_dump()}


@mcp.tool()
def get_beats(analyze: bool = False) -> dict[str, Any]:
    """Get the project's beat analysis (bpm, beats, energy sections, structural
    boundaries) and the chosen onset.

    Args:
        analyze: Run the librosa pass now when no fresh cache exists (slower,
            but populates the cache for later calls).
    """
    plan = _require_plan()
    base = storage.active_folder()
    items = audio_items_from_plan(plan)
    result = load_cached_beats(base, items) if items else None
    if result is None and analyze:
        if not items:
            raise RuntimeError("The project has no rendered audio segments to analyze")
        result = analyze_beats(items, base)
    return {"result": result, "onset": plan.beat_onset}


@mcp.tool()
def insert_segment(track_idx: int, before_id: str | None = None,
                   duration: float | None = None, snap_to_beats: bool | None = None,
                   clip: str | None = None, duration_beats: int | None = None) -> dict[str, Any]:
    """Insert a new segment into a track.

    Args:
        track_idx: Track index (0 = first video track, audio track is last).
        before_id: Insert before this segment ID; append when None.
        duration: Length in seconds. When omitted and beat snapping applies,
            the segment spans 4 beats ending on a detected beat.
        snap_to_beats: Override the project's Snap to Beat preference (None =
            use the project setting).
        clip: Absolute filesystem path to a video file — stored
            content-addressed in clips/ and assigned to the new segment, so it
            comes back playable (status done) in one call.
        duration_beats: Length as a whole number of beats instead of seconds —
            converted with the project's beat analysis (the segment ends on the
            detected beat that many intervals after its start). Wins over
            ``duration`` and the snap-to-beats default; requires an analyzed
            audio track.

    Returns the created segment with its ID, duration and clip path.
    """
    plan = _require_plan()
    if not (0 <= track_idx < len(plan.tracks)):
        raise RuntimeError(f"No track {track_idx} in the open project")
    track = plan.tracks[track_idx]
    if before_id is not None and track.index_of(before_id) is None:
        raise RuntimeError(f"No segment {before_id} on track {track_idx}")

    start = (track.span_of(before_id)[0] if before_id is not None
             else track.duration)
    dur = duration
    if duration_beats is not None:
        beats = (_cached_beats(plan) or {}).get("beats") or []
        dur = duration_in_beats(beats, start, duration_beats)
        if dur is None:
            raise RuntimeError(
                "duration_beats needs a beat analysis — analyze the audio track "
                "first (get_beats with analyze=true)")
    elif dur is None:
        snap = plan.snap_to_beats if snap_to_beats is None else snap_to_beats
        beats = ((_cached_beats(plan) or {}).get("beats") or []) if snap else []
        dur = beat_snapped_duration(beats, start) if beats else None

    seg = add_segment(plan, track_idx, before_id=before_id,
                      duration=dur if dur is not None else DEFAULT_DURATION)
    assert seg is not None  # track index and before_id were just validated

    if clip:
        src = Path(clip).expanduser()
        if not src.is_file():
            raise RuntimeError(f"Clip file not found: {clip}")
        assign_clip(seg, str(storage.save_clip(src)))

    storage.save_plan(plan)
    return _seg_dict(seg)


@mcp.tool()
def fill_track(track_idx: int, target_end: float,
               snap_to_beats: bool | None = None) -> dict[str, Any]:
    """Append segments until the track reaches ``target_end`` seconds.

    Args:
        track_idx: Track index to fill.
        target_end: Total duration in seconds the track should reach.
        snap_to_beats: Override the project's Snap to Beat preference (None =
            use the project setting).

    Returns the IDs of the segments added and the track's new total duration.
    """
    plan = _require_plan()
    if not (0 <= track_idx < len(plan.tracks)):
        raise RuntimeError(f"No track {track_idx} in the open project")
    snap = plan.snap_to_beats if snap_to_beats is None else snap_to_beats
    beats = ((_cached_beats(plan) or {}).get("beats") or None) if snap else None
    added = _fill_track_impl(plan, track_idx, target_end, beats=beats)
    storage.save_plan(plan)
    return {"added": [s.id for s in added], "count": len(added),
            "track_duration": plan.tracks[track_idx].duration}


@mcp.tool()
def update_segment(segment_id: str, duration: float | None = None,
                   prompt: str | None = None, mirror: bool | None = None,
                   clip: str | None = None,
                   clip_offset: float | None = None,
                   duration_beats: int | None = None) -> dict[str, Any]:
    """Edit a segment in place; only the fields provided are changed.

    Args:
        segment_id: The segment to edit.
        duration: New length in seconds (later segments on its track shift).
        prompt: Generation prompt text.
        mirror: Whether the clip plays horizontally flipped.
        clip_offset: Seconds into the clip file where playback starts (clamped so
            the segment's full length still fits inside the clip).
        clip: Either an absolute filesystem path (stored content-addressed in
            clips/, like insert_segment's) or a filename already in clips/ —
            either way it assigns the clip and marks the segment done, like
            dropping a file onto its timeline block.
        duration_beats: New length as a whole number of beats instead of seconds
            — converted with the project's beat analysis so the segment ends on
            the detected beat that many intervals after its start. Wins over
            ``duration``; requires an analyzed audio track.

    Returns the updated segment.
    """
    plan = _require_plan()
    seg = plan.find(segment_id)
    if seg is None:
        raise RuntimeError(f"No segment {segment_id} in the open project")
    changed = False
    new_duration = duration
    if duration_beats is not None:
        t_idx = plan.track_index_of(segment_id)
        start = plan.tracks[t_idx].span_of(segment_id)[0] if t_idx is not None else 0.0
        beats = (_cached_beats(plan) or {}).get("beats") or []
        new_duration = duration_in_beats(beats, start, duration_beats)
        if new_duration is None:
            raise RuntimeError(
                "duration_beats needs a beat analysis — analyze the audio track "
                "first (get_beats with analyze=true)")
    if new_duration is not None:
        changed = resize_segment(plan, segment_id, new_duration) or changed
    if prompt is not None and prompt != seg.prompt:
        seg.prompt = prompt
        changed = True
    if mirror is not None and mirror != seg.mirror:
        seg.mirror = mirror
        changed = True
    if clip is not None:
        try:
            src = storage.resolve_clip(clip)
        except FileNotFoundError as exc:
            raise RuntimeError(str(exc))
        assign_clip(seg, str(storage.save_clip(src)))
        changed = True
    if clip_offset is not None:
        # Probe the (possibly just-assigned) clip so the offset can be clamped
        # to what fits; an unprobeable clip only floors the value at 0.
        clip_dur = probe_duration(seg.output_path) if seg.output_path else None
        changed = set_clip_offset(seg, clip_offset, clip_dur) or changed
    if changed:
        storage.save_plan(plan)
    return _seg_dict(plan.find(segment_id))


@mcp.tool()
def delete_segment(segment_id: str) -> dict[str, Any]:
    """Remove a segment; later segments on its track slide back to fill its
    time. Returns the index it occupied."""
    plan = _require_plan()
    idx = remove_segment(plan, segment_id)
    if idx is None:
        raise RuntimeError(f"No segment {segment_id} in the open project")
    storage.save_plan(plan)
    return {"removed_index": idx}


@mcp.tool()
def duplicate_segment(segment_id: str) -> dict[str, Any]:
    """Insert a copy of the segment (prompt, frames, clip + earlier takes)
    immediately after it on the same track. Returns the new copy."""
    plan = _require_plan()
    copy = _duplicate_segment_impl(plan, segment_id)
    if copy is None:
        raise RuntimeError(f"No segment {segment_id} in the open project")
    storage.save_plan(plan)
    return _seg_dict(copy)


def mount_mcp(app) -> None:
    """Serve MCP over streamable HTTP at ``/mcp`` on a NiceGUI/FastAPI app.

    Mounted sub-apps never receive lifespan events, so the session manager's
    context (its anyio task group) is entered manually between startup and
    shutdown instead."""
    mcp_app = mcp.streamable_http_app(streamable_http_path="/")

    # Mounted sub-apps never receive lifespan events, so the session manager's
    # context (its anyio task group) is chained onto the host app's own
    # lifespan instead — entered and exited in the same task, as anyio requires.
    original = app.router.lifespan_context

    @asynccontextmanager
    async def _merged_lifespan(host):
        async with original(host) as state:
            async with mcp_app.router.lifespan_context(mcp_app):
                yield state

    app.router.lifespan_context = _merged_lifespan
    app.mount("/mcp", mcp_app)


if __name__ == "__main__":
    # Standalone stdio server: reopen the last project so tools have something
    # to work on, then serve. (The mounted-on-the-app mode shares state with
    # the browser; this one is its own process writing the same timeline.json.)
    storage.restore_last_project()
    mcp.run("stdio")