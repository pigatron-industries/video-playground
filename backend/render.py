import json
import subprocess
import tempfile
from pathlib import Path
from typing import Literal, NamedTuple

from backend.models import RenderPlan, Segment
from backend.storage import project_dir, save_render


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


def _composite_still_referenced(path: str, seg_id: str, plan: RenderPlan) -> bool:
    """Whether any segment other than ``seg_id`` still points at this composite
    file (e.g. a duplicate made before it was re-rendered)."""
    return any(
        s.id != seg_id and s.render_video_path == path for s in plan.segments
    )


class CompositeSource(NamedTuple):
    """One video feeding ``render_composite``: its file, whether to flip it
    horizontally, and which slot of the layout it fills."""
    path: str
    hflip: bool
    role: Literal['left', 'center', 'right']


def composite_sources(seg: Segment) -> list[CompositeSource]:
    """The videos a composite actually renders from, in left/center/right order.

    Normally that's the left video, the center clip and the right video
    (whichever are attached). With ``seg.mirror_right_video`` set and a left
    video present, the right slot instead renders a horizontally flipped copy
    of the left one — the independently uploaded right video stays on disk
    untouched and comes back when mirroring is turned off. The flag is inert
    without a left video: an uploaded right video still renders normally.

    The same path can appear twice (mirrored), so callers must key by role or
    position, not by path."""
    sources = []
    if seg.left_video_path:
        sources.append(CompositeSource(seg.left_video_path, False, 'left'))
    if seg.output_path:
        sources.append(CompositeSource(seg.output_path, False, 'center'))
    if seg.mirror_right_video and seg.left_video_path:
        sources.append(CompositeSource(seg.left_video_path, True, 'right'))
    elif seg.right_video_path:
        sources.append(CompositeSource(seg.right_video_path, False, 'right'))
    return sources


def render_composite(seg: Segment, plan: RenderPlan) -> str | None:
    """Composite the segment's attached videos into its single preview clip.

    Every composite lives on one fixed screen — the project's resolution
    (``plan.width × plan.height``). With a center clip attached (the normal
    case) it fits inside that screen keeping its aspect and is padded with
    black wherever it doesn't reach the edges; each side video then overlays at
    a fixed spot — scaled into its third of the frame on its own side,
    vertically centered — landing on the black padding when present. With
    ``seg.mirror_right_video`` set the right slot renders a horizontally
    flipped copy of the left video instead (see ``composite_sources``). Without
    a center clip there is no base frame, so attached videos stack side by side
    at a common height (the tallest input's) and the strip is fitted onto the
    screen the same way.

    Either way the result is trimmed/padded to the segment's duration so it
    lines up with the timeline, stored content-addressed in renders/ and linked
    via ``seg.render_video_path``; the source clips stay separate on disk.

    Only one composite is kept per segment: a previous one is deleted once the
    new render lands, unless another segment still references it. With fewer
    than two videos attached there is nothing to combine — any existing
    composite is cleared and None is returned.

    Raises ``ValueError`` if an input's dimensions can't be probed, or
    ``subprocess.CalledProcessError`` if ffmpeg fails; the previous composite
    stays linked in both cases so the segment keeps playing something."""
    sources = composite_sources(seg)
    trio = [s.path for s in sources]
    # Key by role, not path: with mirroring the same file feeds two slots.
    by_role = {s.role: i for i, s in enumerate(sources)}
    old = seg.render_video_path

    if len(trio) < 2:
        # Nothing to combine — drop the stale composite unless a duplicate
        # still plays it.
        if old and not _composite_still_referenced(old, seg.id, plan):
            Path(old).unlink(missing_ok=True)
        seg.render_video_path = None
        return None

    sizes: dict[int, tuple[int, int]] = {}
    for i, path in enumerate(trio):
        size = probe_video_size(path)
        if size is None:
            raise ValueError(f'Could not read video dimensions of {path}')
        sizes[i] = size

    # Every branch is padded (tpad clones its last frame) past the segment's
    # duration, so -t below always cuts at exactly that length — inputs shorter
    # than the segment freeze on their last frame instead of ending the output
    # early. Longer inputs are simply trimmed.
    dur = f"{seg.duration_seconds:.3f}"

    # The fixed screen every composite lives on (evened for libx264/yuv420p).
    width = plan.width - plan.width % 2
    height = plan.height - plan.height % 2
    box_w = width // 3
    box_w -= box_w % 2

    if seg.output_path:
        # One rule covers every case with a center clip, one side or two: the
        # center fits inside the screen keeping its aspect and is padded with
        # black wherever it doesn't reach the edges; each attached side video
        # overlays at a fixed spot — scaled into its third of the frame on its
        # own side, vertically centered — landing on that padding when present.
        center_i = by_role['center']
        graph = (
            f'[{center_i}:v]scale={width}:{height}:'
            f'force_original_aspect_ratio=decrease,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,'
            f'tpad=stop_mode=clone:stop_duration={dur}[bg]'
        )
        sides = [(role, x) for role, x in (('left', '0'),
                                           ('right', 'main_w-overlay_w'))
                 if role in by_role]
        prev = 'bg'
        for n, (role, x_expr) in enumerate(sides):
            # Only the last overlay's output is [out]; chained overlays get
            # intermediate labels. A mirrored side flips horizontally after
            # scaling so it fills its box either way.
            i = by_role[role]
            flip = ',hflip' if sources[i].hflip else ''
            out_label = 'out' if n == len(sides) - 1 else f'mix{n}'
            graph += (
                f';[{i}:v]scale={box_w}:{height}:'
                f'force_original_aspect_ratio=decrease:force_divisible_by=2{flip}[ov]'
                f';[{prev}][ov]overlay=x={x_expr}:y=(main_h-overlay_h)/2[{out_label}]'
            )
            prev = out_label
        filter_graph = graph
    else:
        # No center clip — no base frame, so the attached videos stack side by
        # side at a common height (the tallest input's), then the strip is
        # fitted onto the screen with black padding like everything else. A
        # mirrored right slot still flips its copy of the left video here.
        h = max(size[1] for size in sizes.values())
        h -= h % 2

        branches = [
            f'[{i}:v]scale=-2:{h}' + (',hflip' if sources[i].hflip else '')
            + f',tpad=stop_mode=clone:stop_duration={dur}[v{i}]'
            for i in range(len(trio))
        ]
        stack = ''.join(f'[v{i}]' for i in range(len(trio)))
        filter_graph = ';'.join(branches + [
            f'{stack}hstack=inputs={len(trio)}[strip]',
            f'[strip]scale={width}:{height}:force_original_aspect_ratio=decrease,'
            f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2[out]',
        ])

    with tempfile.NamedTemporaryFile(prefix='composite-', suffix='.mp4') as tmp:
        subprocess.run(
            ["ffmpeg", "-y",
             *[arg for path in trio for arg in ("-i", path)],
             "-filter_complex", filter_graph,
             "-map", "[out]", "-an",
             # Line the composite up with the timeline (see the tpad note above).
             "-t", dur,
             "-c:v", "libx264", "-crf", "21", "-preset", "fast",
             "-pix_fmt", "yuv420p",
             tmp.name],
            check=True, capture_output=True,
        )
        stored = save_render(Path(tmp.name))

    seg.render_video_path = str(stored)
    # One rendered video per segment: delete the previous composite now that
    # the new one is safely stored — unless another segment still plays it.
    if old and old != seg.render_video_path \
            and not _composite_still_referenced(old, seg.id, plan):
        Path(old).unlink(missing_ok=True)
    return str(stored)


def concat_segments(plan: RenderPlan) -> Path:
    clips_dir = project_dir() / "clips"
    concat_list = clips_dir / "concat.txt"
    # Prefer each segment's composited preview when it has one, so the final
    # video shows the same layout as the segment previews do.
    sources = [s.render_video_path or s.output_path for s in plan.segments]
    concat_list.write_text("\n".join(f"file '{p}'" for p in sources))

    # The concat demuxer's stream-copy mode needs identical video parameters on
    # every input. Composites can differ in size (their width depends on the
    # attached clips' aspects), so probe first: uniform sizes keep the fast
    # copy path; mixed sizes fall back to a letterboxed re-encode at the
    # largest dimensions seen, which never distorts any clip.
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
    return final_path
