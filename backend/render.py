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


def _final_key(sources: list[str | None], sizes: list[tuple[int, int] | None],
               durations: list[float], offsets: list[float],
               audio_items: list[tuple[str, float, float]]) -> str:
    """Content key for the final export — the source clip identities in concat
    order (``None`` for a black placeholder), their lengths and where playback
    starts within each clip, the letterbox target box they're fitted to and the
    audio bed's clip identities + lengths + offsets. Recorded beside final.mp4 as
    a .key sidecar, so an unchanged plan (picture *and* sound) makes Render a
    no-op."""
    known_sizes = [s for s in sizes if s is not None]
    width = max((w for w, _ in known_sizes), default=768)
    height = max((h for _, h in known_sizes), default=448)
    material = {"sources": [[Path(p).name if p else None, round(d, 3), round(o, 3)]
                            for p, d, o in zip(sources, durations, offsets)],
                "w": _even(width), "h": _even(height),
                "audio": [[Path(p).name, round(dur, 3), round(off, 3)]
                          for p, dur, off in audio_items]}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def _final_piece_key(clip: str | None, width: int, height: int,
                     duration: float, offset: float) -> str:
    """Content key for one segment's letterbox-fitted piece of the final export —
    clip identity (content-addressed name; ``None`` for a black placeholder), the
    target box it's fitted to, its length and where playback starts within the
    clip. Pieces are cached under their key, so an untouched segment never
    re-encodes even when its neighbours change."""
    material = {"w": width, "h": height,
                "clip": Path(clip).name if clip else None,
                "dur": round(duration, 3), "off": round(offset, 3)}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def render_final_piece(src: str | None, width: int, height: int,
                       duration: float, offset: float, out_path: Path) -> Path:
    """Render one segment as a standalone piece of the final export: scaled to fit
    inside ``width``×``height`` keeping its aspect ratio and letterboxed with
    black padding — the same chain (and pixels) the mixed-size concat fallback has
    always produced, just cached per segment. ``offset`` is where playback starts
    within the clip (seconds); a clip-less segment (empty placeholder, queued or
    failed render) contributes a black piece of its own duration instead, so the
    export keeps the timeline's shape."""
    if src:
        # Skip ahead into the clip when an offset is set, then play ``duration``.
        trim = (f"trim=start={offset:.3f}:end={offset + duration:.3f},"
                f"setpts=PTS-STARTPTS," if offset > 1e-6 else "")
        vf = (f"{trim}scale={width}:{height}:force_original_aspect_ratio=decrease,"
              f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,format=yuv420p")
        args = ["ffmpeg", "-y", "-i", str(src), "-vf", vf]
    else:
        args = ["ffmpeg", "-y", "-f", "lavfi", "-i",
                f"color=c=black:s={width}x{height}:r={DEFAULT_FPS:g}"
                f":d={duration:.3f}",
                "-vf", f"fps={DEFAULT_FPS:g},format=yuv420p"]
    args += ["-c:v", "libx264", "-crf", FINAL_CRF, "-preset", PRESET,
             # moov atom up front so browsers can start playback/seeking without
             # fetching the file tail first.
             "-movflags", "+faststart", "-an"]
    _run_ffmpeg_to(args, out_path)
    if not _output_is_decodable(out_path):
        # Drop it rather than cache a corrupt piece: the final splice would
        # otherwise bake its garbage into the export.
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"final piece render failed validation: {out_path}")
    return out_path


def concat_segments(plan: RenderPlan) -> Path:
    """Render the plan's full video into final.mp4 and mux the audio track's
    clips (if any) in as the soundtrack.

    When the on-screen layout has more than one slot — side video tracks, or a
    mirror-right copy of the left one — the picture is the composited timeline:
    the same pixels the preview shows (every visible track fitted into its cell),
    produced by the incremental composite pipeline and remuxed into final.mp4.
    A single-track project keeps the simpler splice path below.

    Incremental like the composite preview: when every clip shares one size the
    export is a lossless stream-copy splice of the source clips themselves (a
    remux — nothing worth caching). Mixed sizes fall back to per-segment pieces,
    each letterbox-fitted into the largest dimensions seen and cached under
    ``renders/final/pieces/<content-key>.mp4``; final.mp4 is then a stream-copy
    splice of those pieces, so an edit re-encodes only the segments that changed.
    A .key sidecar beside final.mp4 records the whole-plan key (picture order +
    box + audio bed), making an unchanged Render click a no-op; stale pieces are
    swept after each build.

    The audio track contributes: its segments' clips are concatenated (each
    trimmed to its segment length, resampled to a common rate) into one audio
    bed and muxed onto the picture with -shortest."""
    root = project_dir()
    final_path = root / "final.mp4"
    layout = composite_layout(plan)

    audio_track = plan.audio_track
    # (clip path, segment length in seconds, offset into the clip): each clip is
    # trimmed to its segment's slot — starting at the segment's clip offset — so
    # an over-long upload can't bleed into the next one.
    audio_items = ([(s.output_path, s.duration_seconds,
                     s.clip_offset_frames / s.fps if s.fps else 0.0)
                    for s in audio_track.segments]
                   if audio_track is not None else [])

    # Compositing path: several slots on screen -> final.mp4 is the composited
    # picture plus the audio bed. The composite pipeline is incremental and a
    # no-op when nothing changed, so an unchanged Render click stays cheap; the
    # sidecar key covers both the picture content and the soundtrack, so either
    # changing rebuilds (and re-muxes) the export.
    if layout and len(layout) > 1:
        ckey = composite_key(plan)
        key = hashlib.sha256(json.dumps(
            {"composite": ckey, "audio": _audio_strip_key(audio_items)},
            sort_keys=True).encode("utf-8")).hexdigest()[:16]
        with _path_lock(final_path):
            if _sidecar_matches(final_path, key):
                return final_path
            # The composite itself is cached window-by-window; this call only
            # re-renders what changed (or nothing at all when it's fresh).
            picture = render_composite(plan, root)
            # Remux the preview file into the fixed export name — a copy, not a
            # rename, so composite.mp4 stays where the live preview expects it.
            _copy_concat([picture], final_path)
            if not _output_is_decodable(final_path):
                # Never cache a corrupt export: without the sidecar stamp nothing
                # claims it is fresh, and deleting lets the next Render retry.
                final_path.unlink(missing_ok=True)
                raise RuntimeError(f"final concat failed validation: {final_path}")
            _sidecar(final_path).write_text(key)
        if audio_items:
            _mux_audio_bed(final_path, audio_items)
        return final_path

    # Single-slot path: every video segment contributes its own clip, main track
    # first — a plain end-to-end splice of the timeline. A segment without a clip
    # (empty placeholder, queued or failed render) contributes a black piece of
    # its own duration instead, so the export keeps the timeline's shape.
    video_segs = [s for t in plan.video_tracks for s in t.segments]
    sources = [s.output_path if s.status == 'done' and s.output_path else None
               for s in video_segs]
    durations = [s.duration_seconds for s in video_segs]
    # Where playback starts within each clip (seconds); 0 for clip-less segments.
    offsets = [(s.clip_offset_frames / s.fps if s.fps else 0.0)
               if s.status == 'done' and s.output_path else 0.0
               for s in video_segs]

    # The concat demuxer's stream-copy mode needs identical video parameters on
    # every input. Uploaded/generated clips can differ in size, so probe first:
    # uniform sizes keep the fast copy path; mixed sizes (or any clip-less
    # segment) fall back to cached letterboxed pieces at the largest dimensions
    # seen, which never distorts any clip (a clip whose size can't be read is
    # ignored when sizing the box). A clip offset also rules out the copy path —
    # stream-copy splices whole files and can't trim into one.
    sizes = [probe_video_size(p) if p else None for p in sources]
    known = [s for s in sizes if s is not None]
    uniform = (not any(s is None for s in sources) and bool(known)
               and len(known) == len(sizes) and len(set(sizes)) == 1
               and not any(offsets))
    width = _even(max(w for w, _ in known)) if known else 768
    height = _even(max(h for _, h in known)) if known else 448

    key = _final_key(sources, sizes, durations, offsets, audio_items)
    with _path_lock(final_path):
        # An existing final.mp4 only counts as fresh when its sidecar records
        # this exact plan's key — picture order and soundtrack included.
        if _sidecar_matches(final_path, key):
            return final_path

        pieces_dir = root / "renders" / "final" / "pieces"
        if uniform:
            # Lossless stream-copy splice of the source clips — already just a
            # remux, so there are no pieces to cache.
            _copy_concat([Path(p) for p in sources], final_path)
        else:
            pieces_dir.mkdir(parents=True, exist_ok=True)
            piece_paths: list[Path] = []
            for src, dur, off in zip(sources, durations, offsets):
                ppath = pieces_dir / f"{_final_piece_key(src, width, height, dur, off)}.mp4"
                with _path_lock(ppath):
                    # Content-addressed name: an existing file is by definition
                    # the right content (and complete — writes are atomic).
                    if not ppath.exists():
                        render_final_piece(src, width, height, dur, off, ppath)
                piece_paths.append(ppath)
            _copy_concat(piece_paths, final_path)

        if not _output_is_decodable(final_path):
            # Never cache a corrupt export: without the sidecar stamp nothing
            # claims it is fresh, and deleting lets the next Render retry.
            final_path.unlink(missing_ok=True)
            raise RuntimeError(f"final concat failed validation: {final_path}")

        # Stamp only after the video is on disk and validated; a crash in between
        # leaves a mismatch that triggers a re-render.
        _sidecar(final_path).write_text(key)

    if audio_items:
        _mux_audio_bed(final_path, audio_items)

    # Garbage collection — pieces are content-addressed, so old keys linger as
    # orphans once the plan moves on; drop everything this export no longer uses
    # (the uniform path has none, so switching back to uniform sizes sweeps them).
    keep_pieces = ({f"{_final_piece_key(p, width, height, d, o)}.mp4"
                    for p, d, o in zip(sources, durations, offsets)}
                   if not uniform else set())
    if pieces_dir.exists():
        for pfile in pieces_dir.glob("*.mp4"):
            if pfile.name not in keep_pieces:
                pfile.unlink(missing_ok=True)
    return final_path


def _audio_strip_key(items: list[tuple[str, float, float]]) -> str:
    """Content key for an audio bed — the clip identities, their order, the
    lengths they're trimmed to and where playback starts within each (a resized
    or re-offset segment changes the bed)."""
    material = [[Path(p).name, round(dur, 3), round(off, 3)] for p, dur, off in items]
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def _mux_audio_bed(video_path: Path, audio_items: list[tuple[str, float, float]]) -> None:
    """Concatenate the audio track's clips into one bed and mux it onto
    ``video_path``.

    Each clip is trimmed to its segment's length — starting at the segment's clip
    offset — so the bed lines up with the picture timeline; inputs are resampled
    to a common rate before concatenation because uploaded clips can differ in
    codec/sample layout. The bed is cached under a fixed renders/audio.m4a name
    (its .key sidecar records the clip identities + lengths + offsets it was built
    from), so an unchanged audio track isn't re-encoded on every concat and edited
    tracks overwrite the old bed instead of leaving orphans; -shortest trims
    whichever of picture/sound runs longer."""
    root = project_dir()
    bed_path = root / "renders" / "audio.m4a"
    key = _audio_strip_key(audio_items)
    with _path_lock(bed_path):
        if not _sidecar_matches(bed_path, key):
            parts = []
            for i, (clip, dur, off) in enumerate(audio_items):
                start = f"start={off:.3f}:" if off > 1e-6 else ""
                parts.append(f"[{i}:a]atrim={start}end={dur:.3f},asetpts=PTS-STARTPTS,"
                             f"aformat=sample_rates=48000:channel_layouts=stereo[a{i}]")
            parts.append("".join(f"[a{i}]" for i in range(len(audio_items)))
                         + f"concat=n={len(audio_items)}:v=0:a=1[out]")
            args = ["ffmpeg", "-y"]
            for clip, _dur, _off in audio_items:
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
             "-movflags", "+faststart",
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
# directly in the browser. This is the pre-rendered version of the same thing,
# built incrementally so an edit only re-encodes what actually changed:
#
#   1. pieces    — every segment is rendered once into a normalized clip cached
#                  under renders/tracks/pieces/<content-key>.mp4 (trim → fixed
#                  frame rate → cover fit to the track's size, mirror baked in;
#                  clip-less segments render as black).
#   2. strips    — each track's strip is a stream-copy concat of its cached
#                  pieces (renders/tracks/track-<n>.mp4): no re-encode, so an
#                  edited segment costs one small piece render, not the whole
#                  track.
#   3. chunks    — the composite timeline is cut into windows at every segment
#                  boundary across the visible tracks; each window [a,b) is
#                  rendered once (strips trimmed to the window, cover-fitted into
#                  their cells with a 1px divider between them, flipped/padded as
#                  needed) and cached under renders/composite/<content-key>.mp4. A
#                  window's key covers its bounds plus the segments overlapping it,
#                  so untouched windows reuse their chunk byte-for-byte — that is
#                  the "stale portion" of the timeline: exactly the windows whose
#                  key changed since the last render.
#   4. splice    — composite.mp4 is a stream-copy concat of the chunks in order,
#                  keeping its fixed name and .key sidecar contract (the whole-
#                  plan key) so the frontend's freshness logic is unchanged.
#
# Mirror-right slots reuse their source track's strip (flipped during chunk
# rendering), shorter tracks freeze onto their last frame inside each window,
# and every artifact passes a decode check before it is cached. The final export
# can reuse this same assembly pass with different encoding settings.
# ---------------------------------------------------------------------------

# Preview encodings: fast to produce, keyframes about every second so scrubbing
# lands quickly. Strips are intermediates the assembly pass re-encodes anyway —
# kept at a higher quality so the two lossy steps don't compound visibly.
STRIP_CRF = "18"
COMPOSITE_CRF = "20"
PRESET = "fast"

# The final export's mixed-size fallback encode (letterboxed pieces): the same
# settings the whole-timeline re-encode has always used, now cached per segment.
FINAL_CRF = "21"

# Format marker mixed into the strip and composite content keys: bump it when
# the pixel layout changes in a way the segment list doesn't capture (e.g. the
# switch from letterboxed to full-height fitting), so caches rendered under the
# old rules invalidate themselves instead of being served stale.
_FIT_FORMAT = "cover-3"  # v3: cover fit (narrow clips scale up, crop top/bottom) + 1px dividers between cells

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


# Generous per-ffmpeg-call ceiling: every call in the pipeline (piece, strip
# remux, chunk, composite) finishes in well under this even for long timelines.
# ffmpeg 8.x can intermittently deadlock its filtergraph on multi-input jobs
# (all threads idle, no packets flowing) — without a timeout such a hang blocks
# the render forever and the preview never lands. On timeout the child is
# killed, the call raises, and the scheduler's backoff retries it.
_FFMPEG_TIMEOUT_S = 1800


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
        subprocess.run([*args, str(tmp)], check=True, capture_output=True,
                       timeout=_FFMPEG_TIMEOUT_S)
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


def _cover_fit(size: tuple[int, int] | None, width: int, height: int) -> str:
    """ffmpeg scale/crop chain fitting a source of ``size`` into a
    ``width``×``height`` box by *covering* it, aspect ratio kept.

    The source is scaled so both dimensions are at least the box's, then
    centre-cropped to exactly the box — the picture always fills its cell with no
    black bars. Sources wider than the box keep the full-height fit (scaled to
    ``height``, sides cropped); narrower ones are scaled up until they span the
    full width and lose their top/bottom edges instead. A source whose size
    couldn't be probed falls back to ffmpeg's runtime cover scale."""
    if size is None:
        return (f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height}")
    w0, h0 = size
    if height * w0 > width * h0:
        # Wider than the box → full-height fit, centre-crop the sides.
        scaled_w = _even(round(height * w0 / h0))
        return f"scale={scaled_w}:{height},crop={width}:{height}"
    # Narrower than (or exactly as wide as) the box → match its width and crop
    # top/bottom, so the picture spans the cell instead of padding at the sides.
    scaled_h = _even(round(width * h0 / w0))
    return f"scale={width}:{scaled_h},crop={width}:{height}"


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
                       round(seg.duration_seconds, 3), bool(seg.mirror),
                       round(seg.clip_offset_frames / seg.fps if seg.fps else 0.0, 3)]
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
                          round(s.duration_seconds, 3), bool(s.mirror),
                          round(s.clip_offset_frames / s.fps if s.fps else 0.0, 3)]
                         for s in track.segments]}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def _track_piece_dims(track: Track) -> tuple[int, int]:
    """The normalized size a track's pieces are fitted to: the largest clip
    dimensions seen among its segments (unprobeable clips ignored), falling back
    to 768x448 when nothing can be probed. A bigger clip arriving on the track
    changes every piece's target size, so all of them re-render — rare in
    practice, since generated clips share the project resolution."""
    sizes = [probe_video_size(s.output_path) if s.output_path else None
             for s in track.segments]
    known = [s for s in sizes if s is not None]
    width = _even(max(w for w, _ in known)) if known else 768
    height = _even(max(h for _, h in known)) if known else 448
    return width, height


def _segment_piece_key(seg: Segment, width: int, height: int) -> str:
    """Content key for one segment's normalized piece — clip identity (clips are
    content-addressed, so the file name is a content identity), trimmed duration,
    mirror flag, where playback starts within the clip and the track dimensions
    it's fitted to. Pieces are cached under their key, so an untouched segment
    never re-encodes even when its neighbours change."""
    material = {"fit": _FIT_FORMAT, "w": width, "h": height,
                "clip": Path(seg.output_path).name if seg.output_path else None,
                "dur": round(seg.duration_seconds, 3), "mirror": bool(seg.mirror),
                "off": round(seg.clip_offset_frames / seg.fps if seg.fps else 0.0, 3)}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def render_segment_piece(seg: Segment, width: int, height: int, out_path: Path) -> Path:
    """Render one segment as a standalone normalized clip: trimmed to its slot's
    length — starting at the segment's clip offset within the file — at the fixed
    frame rate, cover-fitted into ``width``×``height`` (aspect kept; wider sources
    are centre-cropped at the sides, narrower ones scaled up and cropped top/bottom),
    with the per-segment mirror flag baked in. A clip-less segment contributes a black color source of its own
    duration instead."""
    dur = round(seg.duration_seconds, 3)
    off = round(seg.clip_offset_frames / seg.fps if seg.fps else 0.0, 3)
    flip = ",hflip" if seg.mirror else ""
    args = ["ffmpeg", "-y"]
    # A clip that's recorded on the segment but gone from disk (moved/renamed/
    # deleted outside the app) renders as black like a clip-less segment, rather
    # than failing the whole track strip and the composite with it.
    if seg.output_path and Path(seg.output_path).exists():
        size = probe_video_size(seg.output_path)
        # Resample to the fixed rate *before* trimming: trimming a differently
        # rated source (e.g. 30fps clips on a 24fps timeline) keeps whole source
        # frames, and the last one can extend past ``dur`` — the fps filter then
        # rounds the span up to the next frame boundary, making every piece up to
        # a frame longer than nominal. Those errors accumulate through the strip
        # concat and drag segment cuts off the beat grid by the end of the
        # timeline. Trimming after ``fps`` lands on exact CFR boundaries instead.
        # The clip offset rides along as the trim's start point.
        span = f"start={off:.3f}:end={off + dur:.3f}" if off > 1e-6 else f"duration={dur}"
        args += ["-i", str(seg.output_path),
                 "-vf", (f"fps={DEFAULT_FPS:g},"
                         f"trim={span},setpts=PTS-STARTPTS,"
                          f"{_cover_fit(size, width, height)},"
                         f"setsar=1{flip},format=yuv420p")]
    else:
        args += ["-f", "lavfi", "-i",
                 f"color=c=black:s={width}x{height}:r={DEFAULT_FPS:g}:d={dur:.3f}",
                 "-vf", f"fps={DEFAULT_FPS:g},setsar=1,format=yuv420p"]
    args += ["-c:v", "libx264", "-crf", STRIP_CRF, "-preset", PRESET,
             "-movflags", "+faststart", "-an"]
    _run_ffmpeg_to(args, out_path)
    if not _output_is_decodable(out_path):
        # Drop it rather than cache a corrupt piece: the strip concat would
        # otherwise bake its garbage into every composite built from this track.
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"piece render failed validation: {out_path}")
    return out_path


def _copy_concat(sources: list[Path], out_path: Path) -> None:
    """Splice ``sources`` end to end into ``out_path`` with stream copy — a remux,
    no re-encode. The inputs must share codec parameters; the render pipeline
    guarantees that by encoding them itself (pieces fit one track's size, chunks
    share the cell geometry and encoder settings). Written atomically like
    :func:`_run_ffmpeg_to`."""
    list_path = out_path.with_name(f".{out_path.stem}-concat.txt")
    list_path.write_text("\n".join(f"file '{p}'" for p in sources))
    tmp = out_path.with_name(
        f".{out_path.stem}.{os.getpid()}-{uuid.uuid4().hex[:8]}.part.mp4")
    try:
        subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                        "-i", str(list_path), "-c", "copy",
                        # Stream-copy remux: still moves moov to the front so
                        # the browser can stream composite.mp4 / final.mp4.
                        "-movflags", "+faststart", str(tmp)],
                       check=True, capture_output=True,
                       timeout=_FFMPEG_TIMEOUT_S)
        os.replace(tmp, out_path)
    finally:
        list_path.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)  # a no-op once the rename succeeded


def render_track_strip(track: Track, out_path: Path) -> Path:
    """Assemble one track's concat strip from its cached per-segment pieces.

    Each segment is first rendered (once per content key) into a normalized piece
    under renders/tracks/pieces/ — trim → fixed frame rate → cover fit to the
    track's size, mirror baked in; clip-less segments render as black. The strip
    itself is then a stream-copy concat of those pieces: an edit re-encodes only
    the segments that changed instead of the whole track."""
    width, height = _track_piece_dims(track)
    pieces_dir = out_path.parent / "pieces"  # renders/tracks/pieces/
    pieces_dir.mkdir(parents=True, exist_ok=True)

    piece_paths: list[Path] = []
    for seg in track.segments:
        ppath = pieces_dir / f"{_segment_piece_key(seg, width, height)}.mp4"
        with _path_lock(ppath):
            # Content-addressed name: an existing file is by definition the right
            # content (and complete — writes are atomic), so it's never re-rendered.
            if not ppath.exists():
                render_segment_piece(seg, width, height, ppath)
        piece_paths.append(ppath)

    _copy_concat(piece_paths, out_path)
    if not _output_is_decodable(out_path):
        # Drop it rather than cache a corrupt strip: the assembly pass would
        # otherwise bake its garbage into every composite built from this track.
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"strip render failed validation: {out_path}")
    return out_path


def _composite_windows(plan: RenderPlan, layout: list[dict]) -> list[tuple[float, float]]:
    """The time windows the composite is rendered in: cuts at every segment
    boundary across the visible tracks (plus t=0), so a window's pixels depend
    only on the segments overlapping it. Editing one segment can then re-render
    just its own window instead of the whole preview."""
    bounds = {0.0}
    for t_idx in sorted({s["track"] for s in layout}):
        t = 0.0
        for seg in plan.tracks[t_idx].segments:
            t += seg.duration_seconds
            if t > 1e-6:
                bounds.add(round(t, 3))
    ordered = sorted(bounds)
    return [(ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1)]


def _chunk_key(plan: RenderPlan, layout: list[dict], a: float, b: float) -> str:
    """Content key for the composite window [a, b): its bounds, the project
    resolution and — per slot — the segments overlapping the window (clip name or
    ``null`` for black, duration, mirror flag). Windows whose content is untouched
    keep their key and reuse the cached chunk; this is what marks a portion of the
    timeline stale."""
    slots = []
    for slot in layout:
        track = plan.tracks[slot["track"]]
        t = 0.0
        segs = []
        for seg in track.segments:
            end = round(t + seg.duration_seconds, 3)
            if t < b - 1e-6 and end > a + 1e-6:  # overlaps [a, b)?
                segs.append([Path(seg.output_path).name if seg.output_path else None,
                             round(seg.duration_seconds, 3), bool(seg.mirror),
                             round(seg.clip_offset_frames / seg.fps if seg.fps else 0.0, 3)])
            t = end
        slots.append({"track": slot["track"], "mirror": slot["mirror"], "segs": segs})
    material = {"fit": _FIT_FORMAT, "a": round(a, 3), "b": round(b, 3),
                "w": plan.width, "h": plan.height, "slots": slots}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def render_composite_chunk(plan: RenderPlan, layout: list[dict],
                           strips: dict[int, Path], durations: list[float],
                           sizes: list[tuple[int, int] | None],
                           a: float, b: float, out_path: Path) -> Path:
    """Render one time window [a, b) of the composite.

    Each slot's strip is trimmed to the window and cover-fitted into its cell
    (same rule as the piece stage), mirror slots flipped, a 1px black divider
    painted on the right edge of every slot but the last so adjacent tracks stay
    visually separated, and tracks shorter than the window frozen onto their last
    frame via tpad — including a track that ended before the window even starts,
    which shows its final frame throughout. Every chunk is encoded with identical
    settings (resolution, codec, keyframe interval) so the chunks stay
    concat-compatible for the stream-copy splice into composite.mp4."""
    cell_w, cell_h = slot_cell_size(plan.width, plan.height, len(layout))
    parts = []
    labels = []
    for i, slot in enumerate(layout):
        dur_i = durations[i]
        # Extend a short strip's last frame to the window's end before trimming,
        # so [a, b) is always fully covered (frozen picture where the track ran out).
        pre = max(0.0, b - dur_i)
        flip = ",hflip" if slot["mirror"] else ""
        tpad_pre = (f"tpad=stop_mode=clone:stop_duration={pre:.3f},"
                    if pre > 1e-6 else "")
        # A 1px black line on the right edge of every slot but the last marks
        # each boundary between adjacent tracks (the mirror-right slot is always
        # last, so its flipped copy needs no divider of its own).
        divider = ("" if i == len(layout) - 1
                   else ",drawbox=x=iw-1:y=0:w=1:h=ih:color=black:t=fill")
        parts.append(
            f"[{i}:v]{tpad_pre}trim=start={a:.3f}:end={b:.3f},"
            f"setpts=PTS-STARTPTS,{_cover_fit(sizes[i], cell_w, cell_h)},"
            f"setsar=1{divider}{flip}[s{i}]")
        labels.append(f"[s{i}]")
    if len(layout) > 1:
        parts.append("".join(labels) + f"hstack=inputs={len(layout)}[out]")

    args = ["ffmpeg", "-y"]
    for slot in layout:
        args += ["-i", str(strips[slot["track"]])]
    out_label = "[out]" if len(layout) > 1 else labels[0]
    args += ["-filter_complex", ";".join(parts), "-map", out_label,
             "-c:v", "libx264", "-crf", COMPOSITE_CRF, "-preset", PRESET,
             # Keyframe about every second: spliced chunks stay independently
             # seekable and the concat demuxer's copy path stays happy.
             "-g", f"{DEFAULT_FPS:g}", "-movflags", "+faststart", "-an"]
    _run_ffmpeg_to(args, out_path)
    if not _output_is_decodable(out_path):
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"chunk render failed validation: {out_path}")
    return out_path


def render_composite(plan: RenderPlan, base_dir: Path | None = None) -> Path:
    """Render the plan's composited preview video and return its path.

    Incremental pipeline (see the section header): per-segment pieces cached by
    content key → per-track strips spliced from those pieces with stream copy →
    time-window chunks of the composite, each cached under its own content key so
    only the windows whose segments changed re-encode → composite.mp4 spliced
    from the chunks. Every artifact passes a decode check before it is cached,
    writes are atomic (temp file + rename), and a per-path lock keeps concurrent
    callers (one scheduler per browser tab) from rendering the same key twice at
    once. Re-calling with an unchanged plan is a no-op: composite.mp4's sidecar
    records the whole-plan key, exactly as before — the frontend's freshness
    contract is untouched.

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
        pieces_dir = tracks_dir / "pieces"
        chunks_dir = root / "renders" / "composite"
        tracks_dir.mkdir(parents=True, exist_ok=True)
        chunks_dir.mkdir(parents=True, exist_ok=True)

        # Stage 1 — strips for the distinct source tracks (a mirror slot reuses
        # the left track's strip; it gets flipped during chunk rendering instead).
        # Each is a fixed-name file whose sidecar records its content key; under
        # the hood it's just a stream-copy splice of the segments' cached pieces,
        # so only edited segments re-encode.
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

        # Stage 2 — probe each strip for its real length (trim rounding can drift
        # a frame from the plan's arithmetic) and size (the cell fit needs its
        # aspect ratio); short tracks freeze onto their last frame per window.
        durations = []
        sizes = []
        for slot in layout:
            spath = strips[slot["track"]]
            d = probe_duration(spath)
            if d is None:
                d = sum(s.duration_seconds for s in plan.tracks[slot["track"]].segments)
            durations.append(d)
            sizes.append(probe_video_size(spath))

        # Stage 3 — render the timeline's windows, reusing every cached chunk
        # whose content key is unchanged. This is where staleness lives: an edit
        # only re-encodes the windows its segments touch.
        windows = _composite_windows(plan, layout)
        chunk_paths: list[tuple[str, Path]] = []
        for a, b in windows:
            ckey = _chunk_key(plan, layout, a, b)
            cpath = chunks_dir / f"{ckey}.mp4"
            with _path_lock(cpath):
                # Content-addressed name: an existing chunk is by definition the
                # right content (and complete — writes are atomic).
                if not cpath.exists():
                    render_composite_chunk(plan, layout, strips, durations, sizes,
                                           a, b, cpath)
            chunk_paths.append((ckey, cpath))

        # Stage 4 — splice the chunks into composite.mp4 with stream copy: a remux
        # of the cached windows in order, no re-encode. The fixed name and its
        # whole-plan sidecar keep the frontend's freshness contract unchanged.
        _copy_concat([p for _, p in chunk_paths], out_path)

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

    # Garbage collection — pieces and chunks are content-addressed, so old keys
    # linger as orphans once their plan edits move on; drop everything this plan
    # no longer references. (A concurrent render of a different plan can race the
    # sweep at worst costing it one re-render of a piece/chunk.)
    keep_pieces: set[str] = set()
    for t_idx in {s["track"] for s in layout}:
        width, height = _track_piece_dims(plan.tracks[t_idx])
        for seg in plan.tracks[t_idx].segments:
            keep_pieces.add(f"{_segment_piece_key(seg, width, height)}.mp4")
    if pieces_dir.exists():
        for pfile in pieces_dir.glob("*.mp4"):
            if pfile.name not in keep_pieces:
                pfile.unlink(missing_ok=True)
    keep_chunks = {f"{ckey}.mp4" for ckey, _ in chunk_paths}
    for cfile in chunks_dir.glob("*.mp4"):
        if cfile.name not in keep_chunks:
            cfile.unlink(missing_ok=True)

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
