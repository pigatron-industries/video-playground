import hashlib
import json
import os
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path

from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from backend.storage import project_dir, save_clip


def _process_source_clip(segment: Segment, out_path: Path) -> None:
    trim_in = segment.trim_in or 0
    # trim_out is a seconds value for ffmpeg; fall back to the segment's length
    # in seconds (its stored duration is an integer frame count).
    trim_out = segment.trim_out or segment.duration_seconds
    speed = segment.speed_factor or 1.0

    filters = []
    if speed != 1.0:
        filters.append(f"setpts={1 / speed:.6f}*PTS")

    cmd = [
        "ffmpeg", "-y",
        "-ss", str(trim_in), "-to", str(trim_out),
        "-i", segment.source_clip_path,
    ]
    if filters:
        cmd += ["-vf", ",".join(filters)]
    cmd += [str(out_path)]

    # TODO: audio speed remap (atempo, chained for >2x/<0.5x) once dragged
    # clips with audio are wired up end to end.
    subprocess.run(cmd, check=True, capture_output=True)


def detect_fps(video_path: Path | str) -> float | None:
    """Probe a video file's frame rate with ffprobe and return it as a float.

    Best-effort: returns None (rather than raising) if ffprobe is missing, the
    file can't be read, or no usable frame-rate field is present — callers then
    keep their existing/default fps."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "json", str(video_path)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError, json.JSONDecodeError):
        return None

    streams = data.get("streams") or []
    if not streams:
        return None
    stream = streams[0]
    for key in ("avg_frame_rate", "r_frame_rate"):
        value = str(stream.get(key) or "")
        num, sep, den = value.partition("/")
        if not sep:
            continue
        try:
            numerator, denominator = float(num), float(den)
        except ValueError:
            continue
        if denominator:
            return numerator / denominator
    return None


def probe_video_size(video_path: Path | str) -> tuple[int, int] | None:
    """Probe a video file's (width, height) with ffprobe and return them as ints.

    Best-effort like :func:`detect_fps`: returns None (rather than raising) if
    ffprobe is missing, the file can't be read, or no usable dimensions are
    present."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height",
             "-of", "json", str(video_path)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError, json.JSONDecodeError):
        return None

    streams = data.get("streams") or []
    if not streams:
        return None
    stream = streams[0]
    width, height = stream.get("width"), stream.get("height")
    if not width or not height:
        return None
    return int(width), int(height)


def probe_duration(video_path: Path | str) -> float | None:
    """Probe a video's duration in seconds with ffprobe.

    Best-effort like the other probes here: returns None (rather than raising)
    if ffprobe is missing, the file can't be read, or no duration field is
    present."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "json", str(video_path)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError, json.JSONDecodeError):
        return None
    try:
        return float(data["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        return None


def extract_audio_clip(src: Path | str) -> Path:
    """Strip the audio out of ``src`` and store it as an audio clip in clips/.

    Used when a video file is assigned to an *audio* segment: instead of
    rejecting the mismatch, the picture track is dropped (``-vn``) and the
    sound kept. The result is encoded to AAC in an .m4a container — the same
    shape the final mux produces — and saved content-addressed via save_clip,
    so assigning the same video twice reuses one file. Raises
    ``subprocess.CalledProcessError`` when ffmpeg can't read a stream (e.g. a
    silent file with no audio at all), which callers surface as an error."""
    src = Path(src)
    with tempfile.NamedTemporaryFile(suffix='.m4a', delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(src), "-vn",
             "-c:a", "aac", "-b:a", "192k", str(tmp_path)],
            check=True, capture_output=True,
        )
        return save_clip(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def concat_segments(plan: RenderPlan) -> Path:
    """Concat every *video* track's segments into final.mp4, then mux the audio
    track's clips (if any) in as the soundtrack.

    Multi-track compositing is not wired up here yet — side video tracks are
    stored but don't play; the audio track does contribute: its segments' clips
    are concatenated (each trimmed to its segment length, resampled to a common
    rate) into one audio bed and muxed onto the picture with -shortest."""
    clips_dir = project_dir() / "clips"
    concat_list = clips_dir / "concat.txt"
    # Every video segment contributes its own clip, main track first. (Multi-track
    # compositing is not wired up yet — side tracks are stored but don't play.)
    sources = [s.output_path for t in plan.video_tracks for s in t.segments]
    concat_list.write_text("\n".join(f"file '{p}'" for p in sources))

    # The concat demuxer's stream-copy mode needs identical video parameters on
    # every input. Uploaded/generated clips can differ in size, so probe first:
    # uniform sizes keep the fast copy path; mixed sizes fall back to a
    # letterboxed re-encode at the largest dimensions seen, which never
    # distorts any clip.
    sizes = [probe_video_size(p) for p in sources]
    known = [s for s in sizes if s is not None]
    if known and len(known) == len(sizes) and len(set(sizes)) == 1:
        codec_args = ["-c", "copy"]
    else:
        # Letterbox target: the largest dimensions seen among the probeable
        # inputs (a clip whose size can't be read is simply ignored here).
        width = max(w for w, _ in known) if known else 768
        height = max(h for _, h in known) if known else 448
        width -= width % 2
        height -= height % 2
        vf = (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
              f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
        codec_args = ["-vf", vf, "-c:v", "libx264", "-crf", "21",
                      "-preset", "fast", "-an"]

    final_path = project_dir() / "final.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0",
         "-i", str(concat_list), *codec_args, str(final_path)],
        check=True, capture_output=True,
    )

    audio_track = plan.audio_track
    # (clip path, segment length in seconds): each clip is trimmed to its
    # segment's slot so an over-long upload can't bleed into the next one.
    audio_items = ([(s.output_path, s.duration_seconds) for s in audio_track.segments]
                   if audio_track is not None else [])
    if audio_items:
        _mux_audio_bed(final_path, audio_items)
    return final_path


def _audio_strip_key(items: list[tuple[str, float]]) -> str:
    """Content key for an audio bed — the clip identities, their order and the
    lengths they're trimmed to (a resized segment changes the bed)."""
    material = [[Path(p).name, round(dur, 3)] for p, dur in items]
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def _mux_audio_bed(video_path: Path, audio_items: list[tuple[str, float]]) -> None:
    """Concatenate the audio track's clips into one bed and mux it onto
    ``video_path``.

    Each clip is trimmed to its segment's length so the bed lines up with the
    picture timeline; inputs are resampled to a common rate before concatenation
    because uploaded clips can differ in codec/sample layout. The bed is cached
    under a fixed renders/audio.m4a name (its .key sidecar records the clip
    identities + lengths it was built from), so an unchanged audio track isn't
    re-encoded on every concat and edited tracks overwrite the old bed instead
    of leaving orphans; -shortest trims whichever of picture/sound runs longer."""
    root = project_dir()
    bed_path = root / "renders" / "audio.m4a"
    key = _audio_strip_key(audio_items)
    with _path_lock(bed_path):
        if not _sidecar_matches(bed_path, key):
            parts = []
            for i, (clip, dur) in enumerate(audio_items):
                parts.append(f"[{i}:a]atrim=end={dur:.3f},asetpts=PTS-STARTPTS,"
                             f"aformat=sample_rates=48000:channel_layouts=stereo[a{i}]")
            parts.append("".join(f"[a{i}]" for i in range(len(audio_items)))
                         + f"concat=n={len(audio_items)}:v=0:a=1[out]")
            args = ["ffmpeg", "-y"]
            for clip, _dur in audio_items:
                args += ["-i", str(clip)]
            args += ["-filter_complex", ";".join(parts), "-map", "[out]",
                     "-c:a", "aac", "-b:a", "192k"]
            _run_ffmpeg_to(args, bed_path)
            # Stamp only after the encode succeeded; a crash in between leaves a
            # mismatch that triggers a re-render.
            _sidecar(bed_path).write_text(key)

    tmp = video_path.with_name(f".final-muxed-{os.getpid()}.mp4")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(video_path), "-i", str(bed_path),
             "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac",
             "-shortest", str(tmp)],
            check=True, capture_output=True,
        )
        os.replace(tmp, video_path)
    finally:
        tmp.unlink(missing_ok=True)  # a no-op once the rename succeeded


# ---------------------------------------------------------------------------
# Composited preview rendering
#
# The live compositor widget (frontend/compositor.js) plays each track's clips
# directly in the browser. This is the pre-rendered version of the same thing:
# per-track concat strips assembled by one ffmpeg pass into side-by-side cells —
# thirds for three tracks, halves for two, full frame for one — with mirror-right
# slots flipped, shorter tracks frozen onto their last frame and clip-less
# segments rendered as black. Every artifact
# has a fixed filename (composite.mp4, tracks/track-<n>.mp4) so re-renders
# overwrite in place instead of piling up orphans; a small .key sidecar beside
# each records the content key it was rendered from, and that — not the name —
# is what decides freshness. The final export can reuse this same assembly pass
# with different encoding settings.
# ---------------------------------------------------------------------------

# Preview encodings: fast to produce, keyframes about every second so scrubbing
# lands quickly. Strips are intermediates the assembly pass re-encodes anyway —
# kept at a higher quality so the two lossy steps don't compound visibly.
STRIP_CRF = "18"
COMPOSITE_CRF = "20"
PRESET = "fast"

# Format marker mixed into the strip and composite content keys: bump it when
# the pixel layout changes in a way the segment list doesn't capture (e.g. the
# switch from letterboxed to full-height fitting), so caches rendered under the
# old rules invalidate themselves instead of being served stale.
_FIT_FORMAT = "full-height-1"

# Process-wide locks keyed by output path. NiceGUI runs one page instance per
# browser tab, so every open tab schedules its own composite renders — without
# a shared lock two tabs could settle on the same key together and run ffmpeg
# against the same file at once (interleaved writes = an undecodable mp4).
_path_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}


def _path_lock(path: Path) -> threading.Lock:
    """The shared lock for ``path``, created on first use. Entries are never
    removed — a session only ever sees a handful of distinct render keys."""
    with _path_locks_guard:
        lock = _path_locks.get(str(path))
        if lock is None:
            lock = _path_locks[str(path)] = threading.Lock()
        return lock


def _run_ffmpeg_to(args: list[str], out_path: Path) -> None:
    """Run ffmpeg (``args`` excludes the output file), writing to a temp file
    beside ``out_path`` and atomically renaming it into place.

    Readers — the browser fetching renders/, or the assembly pass reading strips
    — only ever see a complete mp4: os.replace is atomic within one filesystem,
    so an interrupted render leaves the previous file (or nothing) behind, never
    a half-written one that 'exists' would otherwise treat as fresh.

    The temp name keeps ffmpeg's output suffix on purpose: ffmpeg chooses the
    muxer from the output extension, and a bare '.part' fails with EINVAL
    (exit 234) before writing anything."""
    tmp = out_path.with_name(
        f".{out_path.stem}.{os.getpid()}-{uuid.uuid4().hex[:8]}.part"
        f"{out_path.suffix or '.mp4'}")
    try:
        subprocess.run([*args, str(tmp)], check=True, capture_output=True)
        os.replace(tmp, out_path)
    finally:
        tmp.unlink(missing_ok=True)  # a no-op once the rename succeeded


def _sidecar(path: Path) -> Path:
    """The little text file beside a fixed-name artifact that records which
    content key it was rendered from. The filename alone no longer implies
    freshness (re-renders overwrite the same name), so the sidecar decides."""
    return path.with_name(f"{path.stem}.key")


def _sidecar_matches(path: Path, key: str) -> bool:
    """True when ``path`` exists and its sidecar records exactly ``key`` — a
    complete artifact of the current content, not a stale one from an earlier
    plan (or a half-finished render that never got stamped)."""
    if not path.exists():
        return False
    try:
        return _sidecar(path).read_text().strip() == key
    except OSError:
        return False


def _output_is_decodable(path: Path) -> bool:
    """True when ffmpeg can decode ``path`` end to end without errors.

    Guards the 'file exists == fresh' cache against corrupt artifacts (a flaky
    drive, an interrupted write): one broken mp4 cached as fresh would show
    black in the browser forever and nothing would re-render it."""
    try:
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
            capture_output=True, text=True, timeout=300)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    return proc.returncode == 0 and not (proc.stderr or "").strip()


def _even(n: float) -> int:
    """Round down to an even integer ≥ 2 (yuv420p needs even dimensions)."""
    return max(2, int(n) - int(n) % 2)


def _full_height_fit(size: tuple[int, int] | None, width: int, height: int) -> str:
    """ffmpeg scale/crop/pad chain fitting a source of ``size`` into a
    ``width``×``height`` box at *full height*, aspect ratio kept.

    The source is scaled to exactly ``height`` tall; if that makes it wider than
    the box it's centre-cropped to ``width`` (the overflow is trimmed at the
    edges), otherwise it's padded with black at the sides — so the picture always
    spans the full height of its cell. A source whose size couldn't be probed
    falls back to letterboxing inside the box."""
    if size is None:
        return (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
    w0, h0 = size
    scaled_w = _even(round(height * w0 / h0))
    if scaled_w >= width:
        return f"scale={scaled_w}:{height},crop={width}:{height}"
    return f"scale={scaled_w}:{height},pad={width}:{height}:(ow-iw)/2:0"


def slot_cell_size(width: int, height: int, n_slots: int) -> tuple[int, int]:
    """Size of one slot's cell in an N-way composite.

    Cells are equal-width vertical slices of the project frame (thirds for three
    tracks, halves for two); a single track gets the full frame. Widths round
    down to even so every cell fits yuv420p — with awkward widths the composite
    ends up a few pixels narrower than ``width``."""
    if n_slots <= 1:
        return _even(width), _even(height)
    return _even(width / n_slots), _even(height)


def composite_layout(plan: RenderPlan | None) -> list[dict] | None:
    """Screen-order slot layout for rendered compositing, or None when the plan
    isn't renderable yet.

    Mirrors the live compositor's slot order ([Left, Main, Right], with a
    flipped copy of Left replacing Right while mirror-right is on), and reports
    a layout as soon as every visible video track has at least one segment.
    Segments without a clip (empty placeholders, failed or still-queued renders)
    don't block the composite — they render as black for their duration in the
    track strip, so the timeline keeps its shape and re-renders automatically
    once a clip lands. The audio track never gets a slot (it contributes sound,
    not picture). Each entry is {'track': plan track index, 'mirror': bool}; a
    mirror slot reuses its source track's strip (flipped during assembly
    instead)."""
    if not plan or not plan.video_tracks:
        return None

    def ready(track: Track | None) -> bool:
        # Only an empty track has nothing to composite; clip-less segments are
        # filled with black at strip-render time.
        return track is not None and bool(track.segments)

    vt = plan.video_tracks  # kind='video' rows only, in plan order
    mirror = len(vt) > 1 and bool(vt[1].mirror_right)
    left = vt[1] if len(vt) >= 2 else None
    right = vt[2] if len(vt) >= 3 and not mirror else None

    # Everything with a visible slot must be ready; the mirrored-over right
    # track is ignored (the timeline hides that row for the same reason).
    checks = [vt[0]]
    if left is not None:
        checks.append(left)
    if right is not None:
        checks.append(right)
    if not all(ready(t) for t in checks):
        return None

    # Slot 'track' values are *plan* indices (the strips and the key look tracks
    # up by position in plan.tracks), so map back from the video-only view.
    def plan_idx(track: Track) -> int:
        return plan.tracks.index(track)

    slots: list[dict] = []
    if left is not None:
        slots.append({"track": plan_idx(left), "mirror": False})
    slots.append({"track": plan_idx(vt[0]), "mirror": False})
    if mirror:
        slots.append({"track": plan_idx(left), "mirror": True})
    elif right is not None:
        slots.append({"track": plan_idx(right), "mirror": False})
    return slots


def composite_key(plan: RenderPlan | None) -> str | None:
    """Short content key for the plan's composited preview video.

    Built from what actually changes the rendered pixels: each visible slot's
    source track (clip file names — clips are content-addressed, so a name is a
    content identity — plus trimmed durations and per-segment mirror flags;
    clip-less segments contribute ``null`` in place of a name since they render
    as black), the slot mirror flag and the project resolution. Returns None
    when the plan isn't renderable yet (see :func:`composite_layout`)."""
    layout = composite_layout(plan)
    if not layout:
        return None
    material = {
        "fit": _FIT_FORMAT,
        "slots": [
            {"track": s["track"], "mirror": s["mirror"],
             "segs": [[Path(seg.output_path).name if seg.output_path else None,
                       round(seg.duration_seconds, 3), bool(seg.mirror)]
                      for seg in plan.tracks[s["track"]].segments]}
            for s in layout
        ],
        "w": plan.width,
        "h": plan.height,
    }
    blob = json.dumps(material, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def composite_path(base_dir: Path | None = None) -> Path:
    """Where the composited preview lives — a fixed name in renders/ so every
    re-render overwrites it instead of leaving orphans behind (freshness is
    tracked by the .key sidecar beside it). Flat in renders/ so the existing
    /api/projects/renders route serves it."""
    root = project_dir() if base_dir is None else base_dir
    return root / "renders" / "composite.mp4"


def composite_is_fresh(key: str, base_dir: Path | None = None) -> bool:
    """True when a composited preview for content ``key`` exists on disk — the
    fixed-name mp4 is there *and* its sidecar records this exact key."""
    root = project_dir() if base_dir is None else base_dir
    return _sidecar_matches(composite_path(root), key)


def _track_strip_key(track: Track) -> str:
    """Content key for one track's concat strip — clip identities, durations and
    per-segment mirror flags (the flip is baked into the strip itself); a
    clip-less segment contributes ``null`` in place of a name (it renders as
    black).

    Deliberately excludes the project resolution and the slot-level mirror flag:
    strips normalize to their clips' own largest size, so changing those reuses
    the existing strips instead of re-rendering them."""
    material = {"fit": _FIT_FORMAT,
                "segs": [[Path(s.output_path).name if s.output_path else None,
                          round(s.duration_seconds, 3), bool(s.mirror)]
                         for s in track.segments]}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def render_track_strip(track: Track, out_path: Path) -> Path:
    """Concat one track's clips into a single strip video, each trimmed to its
    segment's length.

    Every input is normalized the same way before concatenation (trim → reset
    timestamps → fixed frame rate → full-height fit), because ffmpeg's concat
    filter needs uniform inputs — uploaded and generated clips can differ in
    size, frame rate or length. Mirrored segments get their hflip baked in here.

    The full-height fit scales each clip to the strip's full height keeping its
    aspect ratio: clips wider than the strip are centre-cropped to its width
    (the overflow is trimmed at the edges), narrower ones are padded with black
    at the sides — so every segment spans the strip top to bottom. Clips whose
    size can't be probed fall back to letterboxing inside the strip.

    Segments without a clip (empty placeholders, failed or still-queued renders)
    contribute a black ``lavfi`` color source of the segment's own duration at
    its position in the concat — so the strip keeps the timeline's shape with a
    black gap instead of freezing the previous clip over it or dropping the
    slot. When a clip is assigned later the track's key changes and the strip
    re-renders with real picture."""
    clips = [s.output_path for s in track.segments]  # None entries render black
    durs = [round(s.duration_seconds, 3) for s in track.segments]

    sizes = [probe_video_size(c) if c else None for c in clips]
    known = [s for s in sizes if s is not None]
    width = _even(max(w for w, _ in known)) if known else 768
    height = _even(max(h for _, h in known)) if known else 448

    parts = []
    labels = []
    for i, (seg, dur) in enumerate(zip(track.segments, durs)):
        # Per-segment mirror is baked here (the Edit tab's switch): a mirrored
        # segment inside a mirror-right slot gets flipped again during assembly,
        # so the two flips cancel and it stays a mirror image of the left side.
        flip = ",hflip" if seg.mirror else ""
        parts.append(
            f"[{i}:v]trim=duration={dur},setpts=PTS-STARTPTS,"
            f"fps={DEFAULT_FPS:g},"
            f"{_full_height_fit(sizes[i], width, height)},"
            f"setsar=1{flip},format=yuv420p[v{i}]")
        labels.append(f"[v{i}]")
    parts.append("".join(labels) + f"concat=n={len(clips)}:v=1:a=0[out]")

    args = ["ffmpeg", "-y"]
    # Inputs stay in segment order so the [i:v] filter chains line up; a
    # clip-less segment's black source is generated at the strip's own size and
    # frame rate, making its normalization chain a harmless no-op.
    for seg, dur in zip(track.segments, durs):
        if seg.output_path:
            args += ["-i", str(seg.output_path)]
        else:
            args += ["-f", "lavfi", "-i",
                     f"color=c=black:s={width}x{height}:r={DEFAULT_FPS:g}:d={dur:.3f}"]
    args += ["-filter_complex", ";".join(parts), "-map", "[out]",
             "-c:v", "libx264", "-crf", STRIP_CRF, "-preset", PRESET, "-an"]
    _run_ffmpeg_to(args, out_path)
    if not _output_is_decodable(out_path):
        # Drop it rather than cache a corrupt strip: the assembly pass would
        # otherwise bake its garbage into every composite built from this track.
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"strip render failed validation: {out_path}")
    return out_path


def render_composite(plan: RenderPlan, base_dir: Path | None = None) -> Path:
    """Render the plan's composited preview video and return its path.

    Two stages: per-track concat strips (fixed-name under renders/tracks/, so
    only tracks whose clips or durations changed are re-rendered), then one
    assembly pass that fits each strip into its cell at full height (aspect
    ratio kept; wider strips centre-cropped, narrower ones padded at the sides) —
    flips mirror slots, freezes shorter
    tracks onto their last frame (tpad) and stacks them side by side. Every
    artifact has a fixed filename and carries a .key sidecar recording the
    content it was rendered from, so re-renders overwrite in place instead of
    leaving orphans behind; re-calling with an unchanged plan is a no-op. Writes
    are atomic (temp file + rename) and every artifact passes a decode check
    before its sidecar is stamped, so a corrupt or interrupted render is deleted
    and retried rather than served as black forever. A per-path lock keeps
    concurrent callers (one scheduler per browser tab) from rendering the same
    key twice at once.

    ``base_dir`` overrides the active project folder — callers that snapshot a
    plan for a background thread pass the folder it was taken from, so switching
    projects mid-render can't misplace the output."""
    layout = composite_layout(plan)
    key = composite_key(plan)
    if layout is None or key is None:
        raise ValueError("plan has no visible video segments to composite")

    root = project_dir() if base_dir is None else base_dir
    out_path = composite_path(root)
    # One render per output path at a time (see _path_locks): the loser of the
    # race waits here and then finds the file already fresh.
    with _path_lock(out_path):
        # Fixed filename: an existing mp4 only counts as fresh when its sidecar
        # records this exact plan's key — not merely because it exists.
        if _sidecar_matches(out_path, key):
            return out_path

        tracks_dir = root / "renders" / "tracks"
        tracks_dir.mkdir(parents=True, exist_ok=True)

        # Stage 1 — strips for the distinct source tracks (a mirror slot reuses
        # the left track's strip; it gets flipped during assembly instead). Each
        # has a fixed per-track-index name, so re-renders overwrite in place.
        strips: dict[int, Path] = {}
        for slot in layout:
            t_idx = slot["track"]
            if t_idx not in strips:
                track = plan.tracks[t_idx]
                skey = _track_strip_key(track)
                spath = tracks_dir / f"track-{t_idx}.mp4"
                with _path_lock(spath):
                    if not _sidecar_matches(spath, skey):
                        render_track_strip(track, spath)
                        # Stamp only a validated strip (render_track_strip raises
                        # on a failed decode check), so a corrupt one is retried.
                        _sidecar(spath).write_text(skey)
                strips[t_idx] = spath

        # Stage 2 — assembly. Probe each strip for its real length (trim rounding can
        # drift a frame from the plan's arithmetic) and size (the cell fit needs
        # its aspect ratio); pad every input to the longest with cloned last
        # frames, matching the live preview's freeze-past-end.
        durations = []
        sizes = []
        for slot in layout:
            spath = strips[slot["track"]]
            d = probe_duration(spath)
            if d is None:
                d = sum(s.duration_seconds for s in plan.tracks[slot["track"]].segments)
            durations.append(d)
            sizes.append(probe_video_size(spath))
        total = max(durations)

        cell_w, cell_h = slot_cell_size(plan.width, plan.height, len(layout))
        parts = []
        labels = []
        for i, slot in enumerate(layout):
            flip = ",hflip" if slot["mirror"] else ""
            pad_for = total - durations[i]
            tpad = f",tpad=stop_mode=clone:stop_duration={pad_for:.3f}" if pad_for > 1e-6 else ""
            # Full-height fit into the cell (same rule as the strip stage): the
            # strip spans the cell top to bottom, wider ones centre-cropped and
            # narrower ones padded at the sides.
            parts.append(
                f"[{i}:v]{_full_height_fit(sizes[i], cell_w, cell_h)},"
                f"setsar=1{flip}{tpad}[s{i}]")
            labels.append(f"[s{i}]")
        if len(layout) > 1:
            parts.append("".join(labels) + f"hstack=inputs={len(layout)}[out]")

        args = ["ffmpeg", "-y"]
        for slot in layout:
            args += ["-i", str(strips[slot["track"]])]
        out_label = "[out]" if len(layout) > 1 else labels[0]
        args += ["-filter_complex", ";".join(parts), "-map", out_label,
                 "-c:v", "libx264", "-crf", COMPOSITE_CRF, "-preset", PRESET,
                 # Keyframe about every second: scrubbing lands on a nearby frame
                 # instead of decoding from the start.
                 "-g", f"{DEFAULT_FPS:g}", "-an", "-movflags", "+faststart"]
        _run_ffmpeg_to(args, out_path)

        if not _output_is_decodable(out_path):
            # Never cache a corrupt composite: without a sidecar stamp nothing
            # claims it is fresh, and a broken mp4 would show black in the
            # browser with nothing to re-render it. Deleting lets the next
            # scheduler tick try again (after backoff).
            out_path.unlink(missing_ok=True)
            raise RuntimeError(f"composite render failed validation: {out_path}")

        # Stamp the sidecar only after the video is on disk and validated, so a
        # crash in between leaves a mismatch that triggers a re-render.
        _sidecar(out_path).write_text(key)

    # Fixed names keep at most one strip per track index; drop leftovers from
    # tracks that no longer exist so renders/ never accumulates orphans.
    for spath in sorted(tracks_dir.glob("track-*.mp4")):
        try:
            idx = int(spath.stem[len("track-"):])
        except ValueError:
            continue
        if idx >= len(plan.tracks):
            spath.unlink(missing_ok=True)
            _sidecar(spath).unlink(missing_ok=True)
    return out_path
