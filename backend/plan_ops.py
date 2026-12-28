"""Pure edit operations on a RenderPlan's tracks.

Each track is an ordered list of segments; position in that list *is* position
on the timeline for that row. Most operations stay within one track — inserting
or removing there never shifts anything on another track — except cross-track
moves (see :func:`move_segment_across_tracks`), which take a segment off one
track and slot it between two others on another. Every function mutates the
plan in place and returns something the caller needs for UI follow-up (or
None/False when the request was invalid, e.g. a stale selection). Persisting
and refreshing the UI is the caller's job."""

from backend.beats import beat_snapped_duration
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


def insert_segments(plan: RenderPlan, track_idx: int, slot: int,
                    durations: list[float]) -> list[Segment]:
    """Insert one new segment per entry in ``durations`` into ``track_idx``,
    landing between the segments around ``slot`` — all before the segment
    currently at that index (appended when ``slot`` is past the track's end),
    in order, pushing the existing ones right. Each new segment seeds its start
    frame from the segment before it, like :func:`add_segment`. Returns the
    created segments; empty for an out-of-range track or no durations."""
    if not (0 <= track_idx < len(plan.tracks)) or not durations:
        return []
    track = plan.tracks[track_idx]
    slot = max(0, min(int(slot), len(track.segments)))
    created: list[Segment] = []
    for i, duration in enumerate(durations):
        pos = slot + i
        before_id = track.segments[pos].id if pos < len(track.segments) else None
        seg = add_segment(plan, track_idx, before_id=before_id, duration=duration)
        if seg is None:  # defensive — the track index was just validated
            break
        created.append(seg)
    return created


def fill_track(
    plan: RenderPlan, track_idx: int, target_end: float,
    beats: list[float] | None = None,
) -> list[Segment]:
    """Append empty segments to ``track_idx`` until it reaches ``target_end``
    seconds — the timeline Fill button's pure logic.

    Filling starts where the track currently ends (after its last segment) and
    keeps appending until the remaining space is smaller than MIN_DURATION. Each
    new segment spans :func:`beat_snapped_duration` when ``beats`` are given
    (4 beats, ending on the nearest detected beat), otherwise DEFAULT_DURATION;
    the final one is trimmed so the track ends exactly at ``target_end``.

    Returns the segments added, in order — empty when there's nothing to fill
    (an out-of-range track, or one that already reaches/passes ``target_end``)."""
    if not (0 <= track_idx < len(plan.tracks)):
        return []
    track = plan.tracks[track_idx]
    start = sum(s.duration_seconds for s in track.segments)
    added: list[Segment] = []
    while target_end - start >= MIN_DURATION:
        duration = DEFAULT_DURATION
        if beats:
            snapped = beat_snapped_duration(beats, start)
            if snapped is not None:
                duration = snapped
        # Trim the last segment so the track ends exactly at target_end instead
        # of overshooting it (snapped lengths rarely divide the space evenly).
        duration = min(duration, target_end - start)
        seg = add_segment(plan, track_idx, before_id=None, duration=duration)
        if seg is None:  # defensive — the track index was just validated
            break
        added.append(seg)
        start += seg.duration_seconds
    return added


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


def move_segment_across_tracks(plan: RenderPlan, src_idx: int, seg_id: str,
                               dst_idx: int, to_slot: int) -> bool:
    """Move the segment ``seg_id`` from track ``src_idx`` onto track ``dst_idx``,
    inserted at slot ``to_slot`` — later segments on the destination track slide
    right to make room (and earlier ones on the source track close the gap).
    ``to_slot`` is clamped into the destination's range, so dropping past its end
    appends. Returns False for out-of-range tracks or an unknown segment id."""
    if not (0 <= src_idx < len(plan.tracks) and 0 <= dst_idx < len(plan.tracks)):
        return False
    src = plan.tracks[src_idx]
    i = src.index_of(seg_id)
    if i is None:
        return False
    seg = src.segments.pop(i)
    dst = plan.tracks[dst_idx]
    to_slot = max(0, min(int(to_slot), len(dst.segments)))
    dst.segments.insert(to_slot, seg)
    return True


def _nearest_beat_index(beats: list[float], t: float) -> int:
    """Index of the detected beat closest to ``t`` (earliest on a tie)."""
    best_i, best_d = 0, abs(beats[0] - t)
    for i in range(1, len(beats)):
        d = abs(beats[i] - t)
        if d < best_d:
            best_i, best_d = i, d
    return best_i


def resnap_after_resize(plan: RenderPlan, seg_id: str, duration: float,
                        beats: list[float]) -> bool:
    """Resize ``seg_id`` and re-lock every later segment on its track to beats.

    Detected beat intervals are rarely perfectly even, so keeping a segment's
    length in seconds doesn't keep its end on the music once an earlier resize
    shifts it. Instead each later segment keeps the *number of beats* it spanned:
    its old start and end are mapped to their nearest detected beats, and its new
    end is locked to the beat that many intervals after its new start — so a
    segment covering beats 3–5 still covers exactly two intervals even when those
    intervals differ slightly. Segments whose ends were off-grid keep their
    nearest-beat estimate of the span; one that would run past the last beat or
    land under MIN_DURATION keeps its duration. With no beats this is just
    :func:`resize_segment`. Returns True when anything changed."""
    if not beats:
        return resize_segment(plan, seg_id, duration)
    t_idx = plan.track_index_of(seg_id)
    if t_idx is None:
        return False
    track = plan.tracks[t_idx]
    idx = track.index_of(seg_id)
    assert idx is not None  # guaranteed by track_index_of

    # Beat span of every later segment in the *old* layout — the resized
    # segment's current duration still counts toward their starts.
    spans: dict[str, int] = {}
    t = 0.0
    for i, s in enumerate(track.segments):
        if i > idx:
            start_i = _nearest_beat_index(beats, t)
            end_i = _nearest_beat_index(beats, t + s.duration_seconds)
            spans[s.id] = max(end_i - start_i, 0)
        t += s.duration_seconds

    changed = resize_segment(plan, seg_id, duration)

    # Walk the later segments in their new positions, anchoring each end to the
    # beat ``span`` intervals after its (new) start.
    t = sum(s.duration_seconds for s in track.segments[:idx + 1])
    for s in track.segments[idx + 1:]:
        span = spans.get(s.id, 0)
        if span >= 1:
            target_i = _nearest_beat_index(beats, t) + span
            # A beat closer than MIN_DURATION would squash the segment — step to
            # the next one that can hold it.
            while target_i < len(beats) and beats[target_i] - t < MIN_DURATION:
                target_i += 1
            if target_i < len(beats):
                new_frames = _seconds_to_frames(beats[target_i] - t, s.fps)
                if new_frames != s.duration_frames:
                    s.duration_frames = new_frames
                    changed = True
        # Past the last beat there's nothing to anchor to — keep the duration.
        t += s.duration_seconds
    return changed


def snap_track_to_beats(plan: RenderPlan, track_idx: int, beats: list[float],
                        start_idx: int = 0) -> bool:
    """Re-lock boundaries on ``track_idx`` to a beat — used after a reorder.

    A move permutes the segments but keeps their durations, so the cumulative
    boundaries shift off the music's grid. From slot ``start_idx`` onward (the
    first slot the move affected), each segment's duration is adjusted so its
    end lands on the nearest detected beat in its new position; slots before it
    keep their durations exactly, even when off-grid. A beat that would squash
    a segment below MIN_DURATION is skipped for the next-nearest viable one; a
    track running past the last beat keeps whatever it has there. Returns True
    when any duration changed."""
    if not (0 <= track_idx < len(plan.tracks)) or not beats:
        return False
    segments = plan.tracks[track_idx].segments
    t = 0.0
    changed = False
    for i, seg in enumerate(segments):
        if i < start_idx:
            # Untouched by the move — carry its duration into the walk without
            # re-snapping it.
            t += seg.duration_seconds
            continue
        end = t + seg.duration_seconds
        target = min(beats, key=lambda b: abs(b - end))
        if target - t < MIN_DURATION:
            viable = [b for b in beats if b - t >= MIN_DURATION]
            if not viable:
                t = end  # nothing can hold this segment — leave it as is
                continue
            target = min(viable, key=lambda b: abs(b - end))
        new_frames = _seconds_to_frames(target - t, seg.fps)
        if new_frames != seg.duration_frames:
            seg.duration_frames = new_frames
            changed = True
        # Advance by the quantized duration actually displayed, so each snap is
        # anchored to what the timeline shows rather than an idealized grid.
        t += seg.duration_seconds
    return changed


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


def set_clip_offset(seg: Segment, seconds: float,
                    clip_duration: float | None) -> bool:
    """Set where the segment's clip playback starts — ``seconds`` into the clip
    file (stored as an integer frame count at the segment's fps). When the clip's
    duration is known, the offset is clamped so the whole segment still fits
    inside it (at most clip_duration − segment_duration); an unknown duration
    only floors the value at 0. Returns True when the stored frames changed."""
    max_offset = max(0.0, clip_duration - seg.duration_seconds) \
        if clip_duration is not None else None
    seconds = max(0.0, float(seconds))
    if max_offset is not None:
        seconds = min(seconds, max_offset)
    frames = int(round(seconds * seg.fps))
    if frames == seg.clip_offset_frames:
        return False
    seg.clip_offset_frames = frames
    return True


def assign_clip(seg: Segment, path: str) -> None:
    """Make ``path`` this segment's current clip and mark it done — whether the
    clip was rendered or uploaded. The previous take (if any) moves to the front
    of its history so it stays reachable; assigning a path already in the
    history doesn't duplicate it there."""
    prev = seg.output_path
    # A path already listed as an earlier take must not stay there once it's
    # current again (e.g. re-picking a removed clip from the history).
    seg.history = [p for p in seg.history if p != path]
    if prev and prev != path:
        seg.history.insert(0, prev)
    seg.status = 'done'
    seg.error = None
    seg.output_path = path


def remove_clip(seg: Segment) -> bool:
    """Detach this segment's current clip and mark it empty again. The take moves
    to the front of its history (like :func:`assign_clip` does on replacement),
    so it stays reachable via "Earlier renders" — only the reference is cleared,
    the file itself stays in clips/. Returns False when there was no clip."""
    prev = seg.output_path
    if not prev:
        return False
    if prev not in seg.history:
        seg.history.insert(0, prev)
    seg.status = 'empty'
    seg.error = None
    seg.output_path = None
    return True