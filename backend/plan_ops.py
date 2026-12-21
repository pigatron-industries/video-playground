"""Pure edit operations on a RenderPlan's tracks.

Each track is an ordered list of segments; position in that list *is* position
on the timeline for that row, and every operation stays within one track —
inserting or removing here never shifts anything on another track. Every
function mutates the plan in place and returns something the caller needs for
UI follow-up (or None/False when the request was invalid, e.g. a stale
selection). Persisting and refreshing the UI is the caller's job."""

from backend.models import DEFAULT_FPS, RenderPlan, Segment, new_segment_id

# User-facing length limits in *seconds* (the unit the UI and this module's
# public API speak). Values are stored as integer frames at a segment's own fps.
MIN_DURATION = 0.5
DEFAULT_DURATION = 5.0


def _seconds_to_frames(seconds: float, fps: float) -> int:
    """Clamp to MIN_DURATION seconds and convert to an integer frame count."""
    clamped = max(MIN_DURATION, float(seconds))
    return max(1, int(round(clamped * fps)))


def add_segment(
    plan: RenderPlan, track_idx: int = 0, before_id: str | None = None,
    duration: float = DEFAULT_DURATION,
) -> Segment | None:
    """Insert a new empty segment into ``track_idx``, before ``before_id``, or
    append it when ``before_id`` is None. Its start frame is seeded from the
    previous segment's end frame *on that track* so consecutive segments line
    up. Returns None for an out-of-range track or unknown ``before_id``."""
    if not (0 <= track_idx < len(plan.tracks)):
        return None
    track = plan.tracks[track_idx]
    if before_id is None:
        idx = len(track.segments)
    else:
        idx = track.index_of(before_id)
        if idx is None:
            return None
    # New segments have no rendered clip yet, so they use the default frame rate.
    seg = Segment(duration_frames=_seconds_to_frames(duration, DEFAULT_FPS))
    if idx > 0:
        seg.start_image_path = track.segments[idx - 1].end_image_path
    track.segments.insert(idx, seg)
    return seg


def duplicate_segment(plan: RenderPlan, seg_id: str) -> Segment | None:
    """Insert a copy (prompt, frames, trim/speed, clip + earlier takes)
    immediately after ``seg_id`` on the same track. The copy references the
    same content-addressed clip, so it is playable straight away."""
    t_idx = plan.track_index_of(seg_id)
    if t_idx is None:
        return None
    track = plan.tracks[t_idx]
    idx = track.index_of(seg_id)
    assert idx is not None  # guaranteed by track_index_of
    copy = track.segments[idx].model_copy(deep=True, update={"id": new_segment_id()})
    copy.status = "done" if copy.output_path else "empty"
    copy.error = None
    track.segments.insert(idx + 1, copy)
    return copy


def remove_segment(plan: RenderPlan, seg_id: str) -> int | None:
    """Remove a segment from its track; later segments *on that track* slide
    back to fill its time. Returns the index it occupied (so the caller can
    select whatever now sits there), or None for an unknown id."""
    t_idx = plan.track_index_of(seg_id)
    if t_idx is None:
        return None
    track = plan.tracks[t_idx]
    idx = track.index_of(seg_id)
    assert idx is not None  # guaranteed by track_index_of
    del track.segments[idx]
    return idx


def move_segment(plan: RenderPlan, track_idx: int, from_idx: int, to_idx: int) -> bool:
    """Move the segment in slot ``from_idx`` to slot ``to_idx`` within one
    track. Returns False for out-of-range slots or a no-op move."""
    if not (0 <= track_idx < len(plan.tracks)):
        return False
    segments = plan.tracks[track_idx].segments
    n = len(segments)
    if not (0 <= from_idx < n and 0 <= to_idx < n) or from_idx == to_idx:
        return False
    segments.insert(to_idx, segments.pop(from_idx))
    return True


def resize_segment(plan: RenderPlan, seg_id: str, duration: float) -> bool:
    """Set a segment's length. ``duration`` is in seconds (the user-facing unit);
    it's stored as an integer frame count at the segment's own frame rate. Later
    segments on its track shift automatically. Returns False when nothing changed."""
    seg = plan.find(seg_id)
    if seg is None:
        return False
    new_frames = _seconds_to_frames(duration, seg.fps)
    if new_frames == seg.duration_frames:
        return False
    seg.duration_frames = new_frames
    return True


def assign_clip(seg: Segment, path: str) -> None:
    """Make ``path`` this segment's current clip and mark it done — whether the
    clip was rendered or uploaded. The previous take (if any) moves to the front
    of its history so it stays reachable; assigning a path already in the
    history doesn't duplicate it there."""
    prev = seg.output_path
    if prev and prev != path:
        seg.history = [p for p in seg.history if p != path]
        seg.history.insert(0, prev)
    seg.status = 'done'
    seg.error = None
    seg.output_path = path