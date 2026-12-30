import hashlib
import json
import os
import select
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable
from pathlib import Path

from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from backend.storage import project_dir, save_clip


def _detached(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run with the child's stdin detached from any terminal.

    ffmpeg checks whether its stdin is a TTY and, when it is, switches into
    interactive key-reading mode — launched from the app's own terminal that can
    deadlock an encode (the main thread parks in sch_wait forever while every
    decoder idles). DEVNULL stdin keeps every render non-interactive; -nostdin
    says so explicitly for ffmpeg commands (ffprobe doesn't know that flag)."""
    kwargs.setdefault("stdin", subprocess.DEVNULL)
    if cmd and Path(cmd[0]).name == "ffmpeg":
        cmd = [cmd[0], "-nostdin", *cmd[1:]]
    return subprocess.run(cmd, **kwargs)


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
    _detached(cmd, check=True, capture_output=True)


def detect_fps(video_path: Path | str) -> float | None:
    """Probe a video file's frame rate with ffprobe and return it as a float.

    Best-effort: returns None (rather than raising) if ffprobe is missing, the
    file can't be read, or no usable frame-rate field is present — callers then
    keep their existing/default fps."""
    try:
        out = _detached(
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
        out = _detached(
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
        out = _detached(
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


# Audio-stream probe results, keyed by path. Clips are content-addressed
# (immutable files), so a probe result stays valid for the process lifetime —
# this keeps the timeline's speaker icons and the final mix from re-probing on
# every refresh tick.
_audio_probe_cache: dict[str, bool] = {}


def clip_has_audio(video_path: Path | str) -> bool:
    """True when ``video_path`` carries at least one audio stream (ffprobe).

    Best-effort like the other probes here: returns False (rather than raising)
    if ffprobe is missing or the file can't be read — a clip whose sound can't
    be confirmed simply stays out of the mix."""
    key = str(video_path)
    if key in _audio_probe_cache:
        return _audio_probe_cache[key]
    try:
        out = _detached(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type",
             "-of", "json", str(video_path)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        data = json.loads(out.stdout)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired,
            FileNotFoundError, json.JSONDecodeError):
        return False
    has = bool(data.get("streams"))
    _audio_probe_cache[key] = has
    return has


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
        _detached(
            ["ffmpeg", "-y", "-i", str(src), "-vn",
             "-c:a", "aac", "-b:a", "192k", str(tmp_path)],
            check=True, capture_output=True,
        )
        return save_clip(tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _final_key(sources: list[str | None], sizes: list[tuple[int, int] | None],
               durations: list[float], offsets: list[float],
               audio_items: list[tuple[str, float, float]],
               clip_audio_items: list[tuple[str, float, float]] | None = None) -> str:
    """Content key for the final export — the source clip identities in concat
    order (``None`` for a black placeholder), their lengths and where playback
    starts within each clip, the letterbox target box they're fitted to, the
    audio bed's clip identities + lengths + offsets and (when the project keeps
    original clip sound) the video clips' own audio bed. Recorded beside
    final.mp4 as a .key sidecar, so an unchanged plan (picture *and* sound) makes
    Render a no-op."""
    known_sizes = [s for s in sizes if s is not None]
    width = max((w for w, _ in known_sizes), default=768)
    height = max((h for _, h in known_sizes), default=448)
    material = {"sources": [[Path(p).name if p else None, round(d, 3), round(o, 3)]
                            for p, d, o in zip(sources, durations, offsets)],
                "w": _even(width), "h": _even(height),
                "audio": [[Path(p).name, round(dur, 3), round(off, 3)]
                          for p, dur, off in audio_items],
                # The resolved clip-audio bed (empty when the project doesn't keep
                # clip sound): muting a segment or flipping the project switch
                # changes this list, which rebuilds the export.
                "clip_audio": [[Path(p).name, round(dur, 3), round(off, 3)]
                               for p, dur, off in (clip_audio_items or [])]}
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


def concat_segments(plan: RenderPlan,
                    on_progress: Callable[[float], None] | None = None) -> Path:
    """Render the plan's full video into final.mp4 and mux the audio track's
    clips (if any) in as the soundtrack.

    ``on_progress``, if given, is called with a 0.0–1.0 completion fraction as
    work finishes — one unit per segment piece on the cached-pieces path, or the
    composite pipeline's own piece/chunk accounting on the composited path (the
    stages that dominate export time). The cheap stream-copy splices and bed mux
    aren't tracked; it always ends at 1.0 when the picture is done.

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
    bed and muxed onto the picture with -shortest. With the project's keep-clip-
    sound setting on, the video clips' own audio joins in as a second bed (same
    trimming rules, muted segments left out) and the two are mixed together."""
    root = project_dir()
    final_path = root / "final.mp4"
    layout = composite_layout(plan)

    # (clip path, segment length in seconds, offset into the clip): each clip is
    # trimmed to its segment's slot — starting at the segment's clip offset — so
    # an over-long upload can't bleed into the next one. Muted segments drop out;
    # with keep-clip-sound on, the video clips' own sound joins as a second bed.
    audio_items, clip_audio_items = _soundtrack_items(plan)
    video_segs_all = [s for t in plan.video_tracks for s in t.segments]

    def _mux_final_beds(final: Path) -> None:
        """Build whichever sound beds this export needs and mux them onto it."""
        beds = _soundtrack_beds(plan, project_dir())
        if beds:
            _mux_beds(final, beds)

    # Compositing path: several slots on screen -> final.mp4 is the composited
    # picture plus the audio bed. The composite pipeline is incremental and a
    # no-op when nothing changed, so an unchanged Render click stays cheap; the
    # sidecar key covers both the picture content and the soundtrack, so either
    # changing rebuilds (and re-muxes) the export.
    if layout and len(layout) > 1:
        # scale=1.0 to match the full-resolution render below — the export's key
        # must reflect the picture it actually remuxes, not the preview's.
        ckey = composite_key(plan, 1.0)
        key = hashlib.sha256(json.dumps(
            {"composite": ckey, "audio": _audio_strip_key(audio_items),
             "clip_audio": _audio_strip_key(clip_audio_items)},
            sort_keys=True).encode("utf-8")).hexdigest()[:16]
        with _path_lock(final_path):
            if _sidecar_matches(final_path, key):
                return final_path
            # The composite itself is cached window-by-window; this call only
            # re-renders what changed (or nothing at all when it's fresh). Full
            # resolution — the export is the deliverable, not a preview. Its
            # progress accounting (pieces + chunks) doubles as the export's.
            picture = render_composite(plan, root, scale=1.0,
                                       on_progress=on_progress)
            # Remux the preview file into the fixed export name — a copy, not a
            # rename, so composite.mp4 stays where the live preview expects it.
            # A direct stream-copy remux (not the concat demuxer): with one input
            # there's nothing to splice, and the demuxer's timestamp rewriting
            # shifts the video start off zero and can collide duplicate DTS at
            # the tail — which fails the decode validation below.
            _run_ffmpeg_to(["ffmpeg", "-y", "-i", str(picture),
                            "-c", "copy", "-movflags", "+faststart"], final_path)
            if not _output_is_decodable(final_path):
                # Never cache a corrupt export: without the sidecar stamp nothing
                # claims it is fresh, and deleting lets the next Render retry.
                final_path.unlink(missing_ok=True)
                raise RuntimeError(f"final concat failed validation: {final_path}")
            _sidecar(final_path).write_text(key)
        _mux_final_beds(final_path)
        return final_path

    # Single-slot path: every video segment contributes its own clip, main track
    # first — a plain end-to-end splice of the timeline. A segment without a clip
    # (empty placeholder, queued or failed render) contributes a black piece of
    # its own duration instead, so the export keeps the timeline's shape.
    video_segs = video_segs_all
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

    key = _final_key(sources, sizes, durations, offsets, audio_items,
                     clip_audio_items)
    with _path_lock(final_path):
        # An existing final.mp4 only counts as fresh when its sidecar records
        # this exact plan's key — picture order and soundtrack included.
        if _sidecar_matches(final_path, key):
            return final_path

        pieces_dir = root / "renders" / "final" / "pieces"
        if uniform:
            # Lossless stream-copy splice of the source clips — already just a
            # remux, so there are no pieces to cache. The clips' own audio is
            # dropped here (-an): whatever sound ends up in the export rides
            # through the bed pipeline below, which honours the keep-clip-sound
            # setting and the per-segment mute flags (a stream-copy splice can't).
            _copy_concat([Path(p) for p in sources], final_path, extra_args=["-an"])
        else:
            pieces_dir.mkdir(parents=True, exist_ok=True)
            piece_paths: list[Path] = []
            n_pieces = len(sources)
            for i, (src, dur, off) in enumerate(zip(sources, durations, offsets)):
                ppath = pieces_dir / f"{_final_piece_key(src, width, height, dur, off)}.mp4"
                with _path_lock(ppath):
                    # Content-addressed name: an existing file is by definition
                    # the right content (and complete — writes are atomic).
                    if not ppath.exists():
                        render_final_piece(src, width, height, dur, off, ppath)
                piece_paths.append(ppath)
                if on_progress is not None and n_pieces:
                    # Cached pieces count too — they're part of the work's shape.
                    on_progress((i + 1) / n_pieces)
            _copy_concat(piece_paths, final_path)

        if not _output_is_decodable(final_path):
            # Never cache a corrupt export: without the sidecar stamp nothing
            # claims it is fresh, and deleting lets the next Render retry.
            final_path.unlink(missing_ok=True)
            raise RuntimeError(f"final concat failed validation: {final_path}")

        # Stamp only after the video is on disk and validated; a crash in between
        # leaves a mismatch that triggers a re-render.
        _sidecar(final_path).write_text(key)

    _mux_final_beds(final_path)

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


def _build_audio_bed(items: list[tuple[str, float, float]], bed_path: Path) -> None:
    """Concatenate audio clips into one bed at ``bed_path`` (cached).

    Each clip is trimmed to its segment's length — starting at the segment's clip
    offset — so the bed lines up with the picture timeline; inputs are resampled
    to a common rate before concatenation because uploaded clips can differ in
    codec/sample layout. The bed keeps a fixed name with a .key sidecar recording
    the clip identities + lengths + offsets it was built from, so an unchanged
    track isn't re-encoded on every concat and edits overwrite the old bed instead
    of leaving orphans."""
    key = _audio_strip_key(items)
    with _path_lock(bed_path):
        if not _sidecar_matches(bed_path, key):
            parts = []
            for i, (clip, dur, off) in enumerate(items):
                start = f"start={off:.3f}:" if off > 1e-6 else ""
                parts.append(f"[{i}:a]atrim={start}end={dur:.3f},asetpts=PTS-STARTPTS,"
                             f"aformat=sample_rates=48000:channel_layouts=stereo[a{i}]")
            parts.append("".join(f"[a{i}]" for i in range(len(items)))
                         + f"concat=n={len(items)}:v=0:a=1[out]")
            args = ["ffmpeg", "-y"]
            for clip, _dur, _off in items:
                args += ["-i", str(clip)]
            args += ["-filter_complex", ";".join(parts), "-map", "[out]",
                     "-c:a", "aac", "-b:a", "192k"]
            _run_ffmpeg_to(args, bed_path)
            # Stamp only after the encode succeeded; a crash in between leaves a
            # mismatch that triggers a re-render.
            _sidecar(bed_path).write_text(key)


def _mux_beds(video_path: Path, bed_paths: list[Path]) -> None:
    """Mux one or more audio beds onto ``video_path``'s picture (stream copy).

    A single bed is mapped straight through; several (the audio track's bed plus
    the video clips' own sound) are mixed with amix at equal weight — levels kept
    as-is (normalize=0) so neither source is attenuated by the other's presence.
    -shortest trims whichever of picture/sound runs longer."""
    tmp = video_path.with_name(f".final-muxed-{os.getpid()}.mp4")
    try:
        args = ["ffmpeg", "-y"]
        for bed in bed_paths:
            args += ["-i", str(bed)]
        if len(bed_paths) == 1:
            args += ["-i", str(video_path),
                     "-map", "1:v:0", "-map", "0:a:0"]
        else:
            inputs = "".join(f"[{i}:a]" for i in range(len(bed_paths)))
            args += ["-i", str(video_path),
                     "-filter_complex",
                     f"{inputs}amix=inputs={len(bed_paths)}:"
                     f"duration=longest:normalize=0[mx]",
                     "-map", f"{len(bed_paths)}:v:0", "-map", "[mx]"]
        args += ["-c:v", "copy", "-c:a", "aac",
                 "-movflags", "+faststart",
                 "-shortest", str(tmp)]
        _detached(args, check=True, capture_output=True)
        os.replace(tmp, video_path)
    finally:
        tmp.unlink(missing_ok=True)  # a no-op once the rename succeeded


def _mux_audio_bed(video_path: Path, audio_items: list[tuple[str, float, float]]) -> None:
    """Concatenate the audio track's clips into one bed and mux it onto
    ``video_path`` (see :func:`_build_audio_bed` / :func:`_mux_beds`)."""
    root = project_dir()
    _build_audio_bed(audio_items, root / "renders" / "audio.m4a")
    _mux_beds(video_path, [root / "renders" / "audio.m4a"])


# ---------------------------------------------------------------------------
# Composited preview rendering
#
# The live compositor widget (frontend/compositor.js) plays each track's clips
# directly in the browser. This is the pre-rendered version of the same thing,
# built incrementally so an edit only re-encodes what actually changed:
#
#   1. pieces    — every segment is rendered once into a normalized clip cached
#                  under renders/tracks/pieces/<content-key>.mp4 (trim → fixed
#                  frame rate → cover fit to its slot's cell size, mirror baked
#                  in; clip-less segments render as black). Fitting straight to
#                  the final cell geometry crops each clip exactly once.
#   2. strips    — each track's strip is one continuous encode of its cached
#                  pieces (renders/tracks/track-<n>.mp4; see _filter_concat for
#                  why not a stream-copy remux): an edited segment still costs
#                  only one small piece render plus the strip pass, not whole
#                  new clips.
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

# The auto-rendered preview runs at this fraction of the project resolution:
# encode cost scales with pixel count, so half size is ~4x faster than full and
# still sharp in the (small) preview widget. The final export renders at 1.0 —
# its own cache keys keep the two resolutions' artifacts apart.
PREVIEW_SCALE = 0.5

# The final export's mixed-size fallback encode (letterboxed pieces): the same
# settings the whole-timeline re-encode has always used, now cached per segment.
FINAL_CRF = "21"

# Format marker mixed into the strip and composite content keys: bump it when
# the pixel layout changes in a way the segment list doesn't capture (e.g. the
# switch from letterboxed to full-height fitting), so caches rendered under the
# old rules invalidate themselves instead of being served stale.
_FIT_FORMAT = "cover-7"  # v7: pieces freeze-pad short source clips to their nominal duration and strips splice as one continuous encode (no per-piece IDRs reconfiguring the decoder mid-trim) — everything rebuilds once so strips sit exactly on the plan's timeline (v6: window bounds snap to the frame grid, trim bounds at full precision; v5: PREVIEW_SCALE pipeline; v4: single cover fit per clip)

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


def _progress_fraction(line: str, duration_hint: float) -> float | None:
    """Parse one ffmpeg ``-progress`` line into a 0.0–1.0 fraction of an output
    expected to last ``duration_hint`` seconds — None for lines without timing
    (before the first frame lands the value is 'N/A')."""
    for key, divisor in (("out_time_us=", 1e6), ("out_time_ms=", 1e3)):
        if line.startswith(key):
            try:
                raw = int(line[len(key):].strip())
            except ValueError:
                return None
            return min(1.0, max(0.0, (raw / divisor) / duration_hint))
    return None


def _run_ffmpeg_to(args: list[str], out_path: Path,
                   duration_hint: float | None = None,
                   on_fraction: Callable[[float], None] | None = None) -> None:
    """Run ffmpeg (``args`` excludes the output file), writing to a temp file
    beside ``out_path`` and atomically renaming it into place.

    Readers — the browser fetching renders/, or the assembly pass reading strips
    — only ever see a complete mp4: os.replace is atomic within one filesystem,
    so an interrupted render leaves the previous file (or nothing) behind, never
    a half-written one that 'exists' would otherwise treat as fresh.

    The temp name keeps ffmpeg's output suffix on purpose: ffmpeg chooses the
    muxer from the output extension, and a bare '.part' fails with EINVAL
    (exit 234) before writing anything.

    With ``duration_hint`` (the expected output length in seconds) *and*
    ``on_fraction`` given, ffmpeg runs with its -progress pipe and the callback
    receives this operation's own 0.0–1.0 completion as it encodes — a long
    render can then report continuously instead of only when it finishes.

    The per-call ceiling scales with ``duration_hint`` when given: a deadlocked
    encode should be killed and retried quickly (the scheduler backs off and the
    cached artifacts make the retry cheap), not parked for the full half-hour —
    a two-second window that hangs costs at most a couple of minutes either way,
    but a stalled long chunk shouldn't wait thirty before the retry."""
    tmp = out_path.with_name(
        f".{out_path.stem}.{os.getpid()}-{uuid.uuid4().hex[:8]}.part"
        f"{out_path.suffix or '.mp4'}")
    timeout = _FFMPEG_TIMEOUT_S
    if duration_hint and duration_hint > 0 and on_fraction is not None:
        timeout = min(timeout, max(120.0, duration_hint * 30))
    try:
        if on_fraction is None or not duration_hint or duration_hint <= 0:
            _detached([*args, str(tmp)], check=True, capture_output=True,
                      timeout=timeout)
        else:
            import time as _time
            deadline = _time.monotonic() + timeout
            with subprocess.Popen([*args[:1], "-nostdin", *args[1:],
                                   "-progress", "pipe:1", str(tmp)],
                                  stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True) as proc:
                # Read the progress pipe against a deadline: ffmpeg 8.x can
                # intermittently deadlock its filtergraph on multi-input jobs
                # (all threads idle, nothing written). A bare readline() parks
                # here forever once the encoder goes silent — past the deadline
                # this loop exists to enforce — so each read first waits (via
                # select) for data or EOF within the remaining budget. stderr
                # goes to devnull: nobody reads it, and a full pipe buffer would
                # block the encoder.
                stream = getattr(proc, 'stdout', None)
                while True:
                    remaining = deadline - _time.monotonic()
                    if remaining <= 0:
                        proc.kill()
                        proc.wait()
                        raise subprocess.TimeoutExpired([*args, str(tmp)], timeout)
                    if stream is not None and hasattr(stream, 'fileno'):
                        ready, _, _ = select.select([stream], [], [],
                                                    min(remaining, 1.0))
                        if not ready:
                            continue  # re-check the deadline; keep waiting
                    line = (stream.readline() if stream is not None
                            else proc.readline())
                    if not line:  # EOF — ffmpeg exited (or closed the pipe)
                        break
                    frac = _progress_fraction(line.strip(), duration_hint)
                    if frac is not None:
                        on_fraction(frac)
                rc = proc.wait(timeout=max(1.0, deadline - _time.monotonic()))
            if rc != 0:
                raise subprocess.CalledProcessError(rc, [*args, str(tmp)])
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
        proc = _detached(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
            capture_output=True, text=True, timeout=300)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False
    return proc.returncode == 0 and not (proc.stderr or "").strip()


def _even(n: float) -> int:
    """Round down to an even integer ≥ 2 (yuv420p needs even dimensions)."""
    return max(2, int(n) - int(n) % 2)


def _ts(v: float) -> str:
    """Format a seconds value for ffmpeg filter arguments at full round-trip
    precision.

    Composite window bounds sit on the strips' frame grid (k/DEFAULT_FPS), and
    frames are compared against them by timestamp: formatting with fewer digits
    than the grid needs rounds a bound *off* its frame — 511/24 = 21.291667
    becomes '21.292' at three decimals, which is past that frame's own
    timestamp, so a one-frame window trims to nothing and encodes an empty mp4.
    repr() is the shortest decimal that parses back to the identical double, so
    grid points compare equal to the frames they name."""
    return repr(float(v))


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


def _soundtrack_items(plan: RenderPlan) -> tuple[list[tuple[str, float, float]],
                                                 list[tuple[str, float, float]]]:
    """The plan's two soundtrack ingredient lists, as (clip path, segment length
    in seconds, offset into the clip):

    - the audio track's segments (muted ones drop out), and
    - the video clips' own sound — every unmuted, finished segment whose clip
      actually carries an audio stream, but only while the project keeps
      original clip sound (:attr:`RenderPlan.keep_clip_audio`)."""
    audio_track = plan.audio_track
    audio_items = ([(s.output_path, s.duration_seconds,
                     s.clip_offset_frames / s.fps if s.fps else 0.0)
                    for s in audio_track.segments if not s.muted]
                   if audio_track is not None else [])

    clip_audio_items: list[tuple[str, float, float]] = []
    if plan.keep_clip_audio:
        for t in plan.video_tracks:
            for s in t.segments:
                if s.muted or s.status != 'done' or not s.output_path:
                    continue
                if not clip_has_audio(s.output_path):
                    continue
                clip_audio_items.append((s.output_path, s.duration_seconds,
                                         s.clip_offset_frames / s.fps if s.fps else 0.0))
    return audio_items, clip_audio_items


def _soundtrack_beds(plan: RenderPlan, root: Path) -> list[Path]:
    """Build the plan's sound beds (the audio track's and the kept clip sound's)
    under renders/ and return their paths — empty when the plan has no
    soundtrack. Each bed is cached by its own content key (see
    :func:`_build_audio_bed`), so an unchanged soundtrack isn't re-encoded."""
    audio_items, clip_audio_items = _soundtrack_items(plan)
    beds: list[Path] = []
    if audio_items:
        bed = root / "renders" / "audio.m4a"
        _build_audio_bed(audio_items, bed)
        beds.append(bed)
    if clip_audio_items:
        bed = root / "renders" / "clip-audio.m4a"
        _build_audio_bed(clip_audio_items, bed)
        beds.append(bed)
    return beds


def composite_key(plan: RenderPlan | None, scale: float = PREVIEW_SCALE) -> str | None:
    """Short content key for the plan's composited preview video.

    Built from what actually changes the rendered picture *and* soundtrack: each
    visible slot's source track (clip file names — clips are content-addressed,
    so a name is a content identity — plus trimmed durations and per-segment
    mirror flags; clip-less segments contribute ``null`` in place of a name since
    they render as black), the slot mirror flag, the project resolution, the
    render scale (the preview runs at :data:`PREVIEW_SCALE` while the export
    renders at 1.0 — without this the two would share one key and the export
    would silently reuse the low-res preview file) and the soundtrack (the audio
    track's bed items and, when kept, the video clips' own sound). Returns None
    when the plan isn't renderable yet (see :func:`composite_layout`)."""
    layout = composite_layout(plan)
    if not layout:
        return None
    audio_items, clip_audio_items = _soundtrack_items(plan)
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
        "scale": round(scale, 3),
        # The muxed soundtrack: flipping the keep-clip-sound setting or muting a
        # segment changes this, which re-muxes composite.mp4 (the picture stages
        # stay cached — their keys don't cover sound).
        "audio": [[Path(p).name, round(dur, 3), round(off, 3)]
                  for p, dur, off in audio_items],
        "clip_audio": [[Path(p).name, round(dur, 3), round(off, 3)]
                       for p, dur, off in clip_audio_items],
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


def _track_strip_key(track: Track, width: int, height: int) -> str:
    """Content key for one track's concat strip — clip identities, durations,
    per-segment mirror flags (the flip is baked into the strip itself) and the
    cell dimensions its pieces are fitted to; a clip-less segment contributes
    ``null`` in place of a name (it renders as black).

    The piece size travels with the key because it *is* the strip's geometry:
    changing the project resolution or the slot count re-fits every piece, so
    the old strip must not be reused."""
    material = {"fit": _FIT_FORMAT, "w": width, "h": height,
                "segs": [[Path(s.output_path).name if s.output_path else None,
                          round(s.duration_seconds, 3), bool(s.mirror),
                          round(s.clip_offset_frames / s.fps if s.fps else 0.0, 3)]
                         for s in track.segments]}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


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
        # A clip shorter than its segment (the user dragged a beat boundary past
        # the clip's end) used to render as a short piece: the strip then came up
        # that much under the plan's timeline, and every later segment on the
        # track played early against the audio bed — the drift grew toward the
        # end of the file, and because each track ran out at its own boundary the
        # centre and side cells desynced from each other too. tpad clones the
        # clip's last frame across the missing span *before* the trim, so the
        # piece always covers its full nominal duration (a freeze-frame tail);
        # clips long enough for the segment are untouched by it.
        args += ["-i", str(seg.output_path),
                 "-vf", (f"fps={DEFAULT_FPS:g},"
                         f"tpad=stop_mode=clone:stop_duration={_ts(dur)},"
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


def _copy_concat(sources: list[Path], out_path: Path,
                 extra_args: list[str] | None = None) -> None:
    """Splice ``sources`` end to end into ``out_path`` with stream copy — a remux,
    no re-encode. The inputs must share codec parameters; the render pipeline
    guarantees that by encoding them itself (pieces fit one track's size, chunks
    share the cell geometry and encoder settings). ``extra_args`` are inserted
    before the output (e.g. ``["-an"]`` to drop the sources' audio streams).
    Written atomically like :func:`_run_ffmpeg_to`."""
    list_path = out_path.with_name(f".{out_path.stem}-concat.txt")
    list_path.write_text("\n".join(f"file '{p}'" for p in sources))
    tmp = out_path.with_name(
        f".{out_path.stem}.{os.getpid()}-{uuid.uuid4().hex[:8]}.part.mp4")
    try:
        _detached(["ffmpeg", "-y", "-f", "concat", "-safe", "0",
                   "-i", str(list_path), "-c", "copy",
                   *(extra_args or []),
                   # Stream-copy remux: still moves moov to the front so
                   # the browser can stream composite.mp4 / final.mp4.
                   "-movflags", "+faststart", str(tmp)],
                  check=True, capture_output=True,
                  timeout=_FFMPEG_TIMEOUT_S)
        os.replace(tmp, out_path)
    finally:
        list_path.unlink(missing_ok=True)
        tmp.unlink(missing_ok=True)  # a no-op once the rename succeeded


def _filter_concat(sources: list[Path], out_path: Path) -> None:
    """Splice ``sources`` end to end into one continuous encode.

    Unlike :func:`_copy_concat` this re-encodes, and that is the point for track
    strips: a stream-copy concat leaves every piece's own IDR in place, so the
    decoder meets a fresh sequence header at each piece boundary. ffmpeg reacts
    to those by reconfiguring the decode→filter chain mid-stream, which re-latches
    ``setpts=PTS-STARTPTS`` — a trimmed window spanning a boundary then saw its
    timestamps restart from zero (a sawtooth), and hstack/trim dropped every frame
    between the two runs (a 43-frame window came out as 34). One continuous encode
    has a single SPS/PPS and an even keyframe interval, so windows trim cleanly no
    matter how many piece boundaries they span."""
    args = ["ffmpeg", "-y"]
    for p in sources:
        args += ["-i", str(p)]
    inputs = "".join(f"[{i}:v]" for i in range(len(sources)))
    args += ["-filter_complex",
             f"{inputs}concat=n={len(sources)}:v=1:a=0[cv]", "-map", "[cv]",
             "-c:v", "libx264", "-crf", STRIP_CRF, "-preset", PRESET,
             # Keyframe about every second, like the chunks: keeps the strip
             # seekable for window trims that start mid-GOP.
             "-g", f"{DEFAULT_FPS:g}", "-movflags", "+faststart", "-an"]
    _run_ffmpeg_to(args, out_path)


def render_track_strip(track: Track, width: int, height: int, out_path: Path,
                       on_piece: Callable[[], None] | None = None) -> Path:
    """Assemble one track's concat strip from its cached per-segment pieces.

    Each segment is first rendered (once per content key) into a normalized piece
    under renders/tracks/pieces/ — trim → fixed frame rate → cover fit to the
    slot's cell size ``width``×``height``, mirror baked in; clip-less segments
    render as black. Fitting pieces straight to their final cell geometry means
    each clip is cropped exactly once (no compounded crops from a second fit at
    chunk time), and the strip itself — one continuous encode of those pieces
    (:func:`_filter_concat`) — arrives with the cell's aspect ratio, so an edit
    re-encodes only the segments that changed instead of the whole track.
    ``on_piece``, if given, is called after each segment's piece is accounted for
    (rendered or already cached) — the progress hook :func:`render_composite`
    uses to report completion."""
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
        if on_piece is not None:
            on_piece()

    _filter_concat(piece_paths, out_path)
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
    just its own window instead of the whole preview.

    Boundaries are snapped to the strips' frame grid (pieces resample to
    DEFAULT_FPS and start at zero, so every strip's frames sit exactly on
    k/DEFAULT_FPS). Rounding them to plain decimals instead could land a cut
    *between* two frame timestamps: when two tracks' boundaries fell within one
    frame of each other, the window between them contained no frame at all, its
    trim encoded an empty mp4 and failed decode validation — killing the whole
    composite render (and every retry, since the plan hadn't changed). Snapping
    also merges boundaries from different tracks that land on the same frame."""
    bounds = {0.0}
    for t_idx in sorted({s["track"] for s in layout}):
        t = 0.0
        for seg in plan.tracks[t_idx].segments:
            t += seg.duration_seconds
            grid = round(t * DEFAULT_FPS) / DEFAULT_FPS
            if grid > 1e-6:
                bounds.add(grid)
    ordered = sorted(bounds)
    return [(ordered[i], ordered[i + 1]) for i in range(len(ordered) - 1)]


def _chunk_key(plan: RenderPlan, layout: list[dict], a: float, b: float,
               width: int | None = None, height: int | None = None) -> str:
    """Content key for the composite window [a, b): its bounds, the rendered
    resolution (the project's by default; the preview pipeline passes its scaled
    size) and — per slot — the segments overlapping the window (clip name or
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
                "w": width if width is not None else plan.width,
                "h": height if height is not None else plan.height,
                "slots": slots}
    return hashlib.sha256(json.dumps(material).encode("utf-8")).hexdigest()[:16]


def render_composite_chunk(plan: RenderPlan, layout: list[dict],
                           strips: dict[int, Path], durations: list[float],
                           sizes: list[tuple[int, int] | None],
                           a: float, b: float, out_path: Path,
                           width: int | None = None, height: int | None = None,
                           on_progress: Callable[[float], None] | None = None) -> Path:
    """Render one time window [a, b) of the composite.

    ``width``/``height`` give the rendered frame size (the project's by default;
    the preview pipeline passes its scaled-down size). Each slot's strip is
    trimmed to the window and cover-fitted into its cell (a no-op for fresh
    strips — pieces already render at the cell size), mirror
    slots flipped, a 1px black divider
    painted on the right edge of every slot but the last so adjacent tracks stay
    visually separated, and tracks shorter than the window frozen onto their last
    frame via tpad — including a track that ended before the window even starts,
    which shows its final frame throughout. Every chunk is encoded with identical
    settings (resolution, codec, keyframe interval) so the chunks stay
    concat-compatible for the stream-copy splice into composite.mp4.

    ``on_progress``, if given, receives this chunk's own 0.0–1.0 completion as
    it encodes (streamed from ffmpeg's progress pipe against the window's
    length), so a long encode reports continuously instead of only at its end."""
    cell_w, cell_h = slot_cell_size(width if width is not None else plan.width,
                                    height if height is not None else plan.height,
                                    len(layout))
    parts = []
    labels = []
    for i, slot in enumerate(layout):
        dur_i = durations[i]
        # Extend a short strip's last frame to the window's end before trimming,
        # so [a, b) is always fully covered (frozen picture where the track ran out).
        pre = max(0.0, b - dur_i)
        flip = ",hflip" if slot["mirror"] else ""
        tpad_pre = (f"tpad=stop_mode=clone:stop_duration={_ts(pre)},"
                    if pre > 1e-6 else "")
        # A 1px black line on the right edge of every slot but the last marks
        # each boundary between adjacent tracks (the mirror-right slot is always
        # last, so its flipped copy needs no divider of its own).
        divider = ("" if i == len(layout) - 1
                   else ",drawbox=x=iw-1:y=0:w=1:h=ih:color=black:t=fill")
        # Full-precision bounds (_ts): the window edges sit on the strips' frame
        # grid, and a decimal-rounded bound can fall past the frame it names —
        # see _ts for why that empties short windows.
        parts.append(
            f"[{i}:v]{tpad_pre}trim=start={_ts(a)}:end={_ts(b)},"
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
    _run_ffmpeg_to(args, out_path, duration_hint=b - a, on_fraction=on_progress)
    if not _output_is_decodable(out_path):
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"chunk render failed validation: {out_path}")
    return out_path


def render_composite(plan: RenderPlan, base_dir: Path | None = None,
                     scale: float = PREVIEW_SCALE,
                     on_progress: Callable[[float], None] | None = None) -> Path:
    """Render the plan's composited preview video and return its path.

    ``scale`` is the fraction of the project resolution the whole pipeline runs
    at (pieces → strips → chunks): encode cost scales with pixel count, so the
    auto-rendered preview defaults to :data:`PREVIEW_SCALE` for speed while the
    final export passes 1.0. The rendered size travels through every content key,
    so the two resolutions' caches never collide.

    ``on_progress``, if given, is called with a 0.0–1.0 completion fraction as
    work finishes: one unit per segment piece (rendered or already cached) plus
    one per composite window chunk — the two stages that dominate render time.
    The strip splices and final splice aren't tracked, so progress jumps slightly
    at those boundaries; it always ends at 1.0.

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
    # The scale travels with the key: the preview (PREVIEW_SCALE) and the export
    # (1.0) share the fixed composite.mp4 name, so without it an unchanged plan
    # would let the export find the preview's sidecar fresh and remux the
    # low-res file into final.mp4.
    key = composite_key(plan, scale)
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
        # the hood it's one continuous encode of the segments' cached pieces (see
        # _filter_concat), so only edited segments re-encode. Pieces are fitted straight to their
        # slot's cell size — every layout slot shares one cell geometry — so each
        # clip is cover-fitted exactly once and the strips arrive cell-shaped.
        # The whole pipeline runs at ``scale`` of the project resolution (the
        # preview trades pixels for speed; the export renders at 1.0). Pieces and
        # strips render at the scaled *cell* size; the composite frame is the
        # cells side by side, so the chunk stage sees width = n × cell width.
        cell_w, cell_h = slot_cell_size(plan.width, plan.height, len(layout))
        pw, ph = max(2, _even(cell_w * scale)), max(2, _even(cell_h * scale))

        # Progress accounting: one unit per segment piece (across the distinct
        # source tracks — a mirror slot reuses its track's strip) plus one per
        # composite window. The strip and final splices aren't counted.
        windows = _composite_windows(plan, layout)
        total_units = sum(len(plan.tracks[s["track"]].segments)
                          for s in {slot["track"]: slot for slot in layout}.values())
        total_units += len(windows)
        done_units = 0

        def _report() -> None:
            nonlocal done_units
            done_units += 1
            if on_progress is not None and total_units:
                on_progress(done_units / total_units)

        strips: dict[int, Path] = {}
        for slot in layout:
            t_idx = slot["track"]
            if t_idx not in strips:
                track = plan.tracks[t_idx]
                skey = _track_strip_key(track, pw, ph)
                spath = tracks_dir / f"track-{t_idx}.mp4"
                with _path_lock(spath):
                    if not _sidecar_matches(spath, skey):
                        render_track_strip(track, pw, ph, spath, on_piece=_report)
                        # Stamp only a validated strip (render_track_strip raises
                        # on a failed decode check), so a corrupt one is retried.
                        _sidecar(spath).write_text(skey)
                    else:
                        # Cached strip: its pieces are all accounted for already.
                        for _ in track.segments:
                            _report()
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
        chunk_paths: list[tuple[str, Path]] = []
        frame_w, frame_h = pw * len(layout), ph
        for a, b in windows:
            ckey = _chunk_key(plan, layout, a, b, width=frame_w, height=frame_h)
            cpath = chunks_dir / f"{ckey}.mp4"
            with _path_lock(cpath):
                # Content-addressed name: an existing chunk is by definition the
                # right content (and complete — writes are atomic).
                if not cpath.exists():
                    # Stream this encode's own progress into the global fraction:
                    # everything before it is done_units, and one unit of span is
                    # this window. Without this a long chunk would leave the bar
                    # frozen between completions. Cached chunks below just tick.
                    base = done_units / total_units if total_units else 0.0

                    def _chunk_report(frac: float, _base: float = base) -> None:
                        if on_progress is not None and total_units:
                            on_progress(min(1.0, _base + frac / total_units))

                    render_composite_chunk(plan, layout, strips, durations, sizes,
                                           a, b, cpath, width=frame_w, height=frame_h,
                                           on_progress=_chunk_report)
            _report()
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

        # Stage 5 — mux the plan's soundtrack onto the picture so the preview
        # matches the final export: the audio track's bed plus, while the project
        # keeps original clip sound, the video clips' own sound. The chunks are
        # video-only (-an), so this is where sound enters composite.mp4; the
        # whole-plan key covers the soundtrack, so a sound-only edit re-runs just
        # this cheap remux (the picture stages stay cached).
        beds = _soundtrack_beds(plan, root)
        if beds:
            _mux_beds(out_path, beds)

        # Stamp the sidecar only after the video is on disk and validated, so a
        # crash in between leaves a mismatch that triggers a re-render.
        _sidecar(out_path).write_text(key)

    if on_progress is not None:
        on_progress(1.0)

    # Garbage collection — pieces and chunks are content-addressed, so old keys
    # linger as orphans once their plan edits move on; drop everything this plan
    # no longer references. (A concurrent render of a different plan can race the
    # sweep at worst costing it one re-render of a piece/chunk.)
    keep_pieces: set[str] = set()
    for t_idx in {s["track"] for s in layout}:
        for seg in plan.tracks[t_idx].segments:
            keep_pieces.add(f"{_segment_piece_key(seg, pw, ph)}.mp4")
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
