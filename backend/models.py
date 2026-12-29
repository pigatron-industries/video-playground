import secrets
from typing import Literal

from pydantic import BaseModel, Field, model_validator


def new_segment_id() -> str:
    return f"seg{secrets.token_hex(4)}"


# Frame rate assumed for a segment until its rendered clip is probed (the real
# rate is then stored on ``Segment.fps``). Used to turn user-facing seconds into
# an integer frame count when creating or resizing segments.
DEFAULT_FPS = 24.0

# The most *video* tracks the UI offers in project settings (1-3, default 1).
# The model itself doesn't enforce a cap so hand-edited files still load; the
# Project tab is where the limit lives. The optional audio track (kind='audio')
# sits after the video tracks and doesn't count toward this cap.
MAX_TRACKS = 3

# File extensions the media panel treats as audio clips (stored alongside video
# clips in clips/ with their original extension preserved).
AUDIO_EXTS = {'.mp3', '.wav', '.m4a', '.aac', '.ogg', '.flac'}


class Segment(BaseModel):
    id: str = Field(default_factory=new_segment_id)
    # Length of this segment in *frames* (the storage unit). Convert to seconds
    # for display/layout via ``duration_seconds`` using the segment's own fps.
    duration_frames: int
    # Frame rate associated with this segment's clip. Defaults to DEFAULT_FPS and
    # is updated from a ffprobe of the rendered clip once one exists (generate.py).
    fps: float = DEFAULT_FPS
    prompt: str = ""
    start_image_path: str | None = None
    end_image_path: str | None = None
    source_clip_path: str | None = None
    trim_in: float | None = None
    trim_out: float | None = None
    speed_factor: float | None = None
    # Where playback of this segment's clip starts *within the clip file itself*,
    # in frames at the segment's fps (the Edit tab's Clip Offset slider). 0 plays
    # the clip from its first frame; larger values skip ahead — a 10s clip in a
    # 4s segment with an offset of 6s shows the clip's 6–10s span. The UI clamps
    # it to what fits (clip duration − segment duration); rendering trims from
    # this point instead of the clip's start.
    clip_offset_frames: int = 0
    # When True, this segment's clip plays horizontally flipped (the Edit tab's
    # Mirror switch). The live preview CSS-flips it; composite rendering bakes
    # the flip into its track strip. A mirror-right slot flips on top of this,
    # so it still shows the mirror image of what the left side displays.
    mirror: bool = False
    # When True, the segment's clip sound is left out of the final mix (the Edit
    # tab's Mute switch) — even while the project keeps original clip audio
    # (RenderPlan.keep_clip_audio). Audio-track segments mute their clip too.
    muted: bool = False
    status: Literal["empty", "queued", "rendering", "done", "error"] = "empty"
    # This segment's video clip — generated from frames or uploaded directly; a
    # content-addressed path in clips/. Every track's segments carry one.
    output_path: str | None = None
    # Earlier takes of this segment, newest first (content-addressed clip
    # paths). A re-render pushes the previous take here instead of overwriting
    # its file, so old takes stay playable and reusable.
    history: list[str] = []
    error: str | None = None

    @model_validator(mode='before')
    @classmethod
    def _migrate_legacy_duration(cls, data):
        """Load old timeline.json files that stored the length as a float number of
        seconds under ``duration``. Convert it to integer frames at the default rate
        (24fps) so both file formats load into ``duration_frames``."""
        if isinstance(data, dict) and 'duration_frames' not in data:
            legacy = data.get('duration')
            if legacy is not None:
                fps = float(data.get('fps') or DEFAULT_FPS)
                data['duration_frames'] = max(1, int(round(float(legacy) * fps)))
        return data

    @property
    def duration_seconds(self) -> float:
        """This segment's length in seconds, at its own frame rate."""
        return self.duration_frames / self.fps if self.fps else 0.0


class Track(BaseModel):
    """One row of the timeline: an ordered list of segments laid end to end from
    t=0 *within this track* (a segment's start is the sum of the durations before
    it here — see ``span_of``).

    Video tracks are positional, not named: index 0 is the main video, index 1
    the left/side video and index 2 the right/side video. Each track defines its
    own segments independently — boundaries on one track need not line up with any
    other. The optional audio track (``kind='audio'``) always sits after the
    video tracks; its segments hold audio clips that are muxed into the final
    render instead of composited as picture."""

    segments: list[Segment] = []
    # 'video' rows are composited side by side; 'audio' rows contribute sound to
    # the final export only (excluded from composite previews and slots).
    kind: Literal["video", "audio"] = "video"
    # Only meaningful on the second track (index 1): when True, the right side
    # shows a horizontally flipped copy of this track's video instead of an
    # independent third track — so no third track is needed while mirroring.
    # The compositing that consumes it is deferred; the flag is stored now so
    # projects keep their choice when rendering is re-wired to tracks.
    mirror_right: bool = False

    @property
    def duration(self) -> float:
        """This track's total length in seconds (each segment at its own fps)."""
        return round(sum(s.duration_seconds for s in self.segments), 1)

    def index_of(self, seg_id: str | None) -> int | None:
        return next((i for i, s in enumerate(self.segments) if s.id == seg_id), None)

    def get(self, seg_id: str | None) -> Segment | None:
        i = self.index_of(seg_id)
        return self.segments[i] if i is not None else None

    def span_of(self, seg_id: str) -> tuple[float, float] | None:
        """(start, end) in seconds of a segment within this track, or None if it
        isn't on this track."""
        t = 0.0
        for s in self.segments:
            end = round(t + s.duration_seconds, 3)
            if s.id == seg_id:
                return t, end
            t = end
        return None


class RenderPlan(BaseModel):
    """The whole project timeline: a list of tracks (see ``Track``), each an
    ordered list of segments laid end to end from t=0 within that track. The
    first track is the main video; optional second/third tracks hold side videos
    and define their own segments independently.

    Older timeline.json files stored a single flat ``segments`` list (and even
    earlier, ``keyframes``/``total_duration`` plus per-segment start/end times);
    the migration validator below wraps the legacy list into one main track and
    pydantic ignores any other stale keys."""

    # Project-wide generation resolution ([width, height]) applied to every
    # rendered clip; edit via the "Project" tab in the UI.
    width: int = 768
    height: int = 448
    tracks: list[Track] = Field(default_factory=lambda: [Track()])
    # The timeline's "Snap to Beat" preference — travels with the project file so
    # reopening a project restores the toggle. Older files without this key load
    # with snapping off (the pydantic default).
    snap_to_beats: bool = False
    # When True, the sound tracks of the video clips themselves ride along in the
    # final mix (Project tab's "Keep clip sound" switch): every unmuted segment's
    # clip audio is concatenated into a bed alongside the audio track's and mixed
    # in. Older files without this key load with it off (the pydantic default).
    keep_clip_audio: bool = False
    # Index (into the analyzed beat list) of the manually chosen onset beat —
    # bar 1, set by Cmd/Option-clicking a tick on the ruler. Travels with the
    # project file so it survives cache invalidation (the analysis cache in
    # renders/beats.json is rebuilt whenever the audio bed changes). None means
    # "use librosa's first detected beat" (index 0).
    beat_onset: int | None = None
    # Manually adjusted section-change times (seconds), set by dragging the dashed
    # boundary lines on the timeline. Takes precedence over the analysis result's
    # ``structure.boundaries`` so manual tweaks survive re-analysis after an audio
    # edit; None means "use whatever the analysis found".
    section_boundaries: list[float] | None = None

    @model_validator(mode='before')
    @classmethod
    def _migrate_legacy_segments(cls, data):
        """Wrap a legacy single-``segments`` timeline.json into one main track so
        both file formats load into ``tracks``. Per-segment side-video fields from
        that era (left/right video paths, mirror flag) are simply dropped — no
        project files use them yet."""
        if isinstance(data, dict) and 'tracks' not in data:
            segments = data.get('segments')
            if isinstance(segments, list):
                data['tracks'] = [{'segments': segments}]
        return data

    @property
    def duration(self) -> float:
        """Total timeline length in seconds — the longest track. Tracks run
        independently, so the project lasts until its last-finishing track does."""
        return max((t.duration for t in self.tracks), default=0.0)

    @property
    def video_tracks(self) -> list[Track]:
        """The picture tracks (kind='video'), in plan order — always the leading
        rows; the optional audio track trails them."""
        return [t for t in self.tracks if t.kind == 'video']

    @property
    def audio_track(self) -> Track | None:
        """The optional audio track (the trailing kind='audio' row), or None."""
        return next((t for t in self.tracks if t.kind == 'audio'), None)

    def find(self, seg_id: str | None) -> Segment | None:
        """The segment with this id anywhere across all tracks (segment ids are
        unique project-wide), or None when there is no such segment."""
        if not seg_id:
            return None
        for track in self.tracks:
            seg = track.get(seg_id)
            if seg is not None:
                return seg
        return None

    def track_index_of(self, seg_id: str | None) -> int | None:
        """Index of the track holding ``seg_id``, or None when there is no such
        segment. Lets id-based edits find their own track without the caller
        having to pass it (and go stale)."""
        if not seg_id:
            return None
        for i, track in enumerate(self.tracks):
            if track.index_of(seg_id) is not None:
                return i
        return None


class OpenProjectRequest(BaseModel):
    """The absolute server-side path of the folder to open as the active
    project. Created (with its image/clip subfolders) if it doesn't exist."""
    path: str