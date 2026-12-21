import json
import subprocess
from pathlib import Path

from backend.models import RenderPlan, Segment
from backend.storage import project_dir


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


def concat_segments(plan: RenderPlan) -> Path:
    clips_dir = project_dir() / "clips"
    concat_list = clips_dir / "concat.txt"
    # Every segment contributes its own clip, main track first. (Multi-track
    # compositing is not wired up yet — side tracks are stored but don't play.)
    sources = [s.output_path for t in plan.tracks for s in t.segments]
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
    return final_path
