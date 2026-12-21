"""Tests for the composited trio preview (backend/render.render_composite):
the model field's persistence in timeline.json, the ffmpeg composite renders
against real clips, and the "one rendered video per segment" cleanup rules.

The ffmpeg-dependent tests generate tiny lavfi test clips, so they need
ffmpeg/ffprobe on PATH and are skipped otherwise.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_composite.py
"""

import shutil
import subprocess
from pathlib import Path

import pytest

from backend.models import RenderPlan, Segment
from backend.plan_ops import duplicate_segment
from backend.render import (composite_sources, concat_segments, probe_video_size,
                            render_composite)
from backend.storage import set_active_folder

needs_ffmpeg = pytest.mark.skipif(
    shutil.which('ffmpeg') is None or shutil.which('ffprobe') is None,
    reason='ffmpeg/ffprobe not installed',
)


def make_clip(path: Path, size: str, seconds: float) -> None:
    """Generate a small test clip with ffmpeg's lavfi source."""
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
         '-i', f'testsrc2=size={size}:rate=24:duration={seconds}',
         str(path)],
        check=True, capture_output=True, timeout=60,
    )


def make_solid_clip(path: Path, color: str, size: str, seconds: float) -> None:
    """A solid-color clip — lets pixel sampling tell composited layers apart."""
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
         '-i', f'color={color}:size={size}:rate=24:duration={seconds}',
         str(path)],
        check=True, capture_output=True, timeout=60,
    )


def make_stripe_clip(path: Path, size: str, seconds: float) -> None:
    """A black clip with a red vertical stripe on its *left* edge — an
    asymmetric pattern that makes horizontal flips visible to pixel sampling."""
    subprocess.run(
        ['ffmpeg', '-y', '-loglevel', 'error', '-f', 'lavfi',
         '-i', f'color=black:size={size}:rate=24:duration={seconds}',
         '-vf', 'drawbox=x=0:y=0:w=80:h=ih:color=red:t=fill',
         str(path)],
        check=True, capture_output=True, timeout=60,
    )


def clip_duration(path: Path) -> float:
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
         '-of', 'csv=p=0', str(path)],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return float(out.stdout.strip())


def frame_pixel(path: Path, width: int, height: int, t: float,
                x: int, y: int) -> tuple[int, int, int]:
    """Decode the frame at time ``t`` and return its RGB value at (x, y)."""
    out = subprocess.run(
        ['ffmpeg', '-v', 'error', '-ss', f'{t}', '-i', str(path),
         '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
        check=True, capture_output=True, timeout=30,
    ).stdout
    idx = (y * width + x) * 3
    return out[idx], out[idx + 1], out[idx + 2]


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    """A temporary open project folder (not persisted to the app config)."""
    return set_active_folder(str(tmp_path / 'proj'), persist=False)


# -- model / save file ------------------------------------------------------

def test_composite_field_round_trips_through_save_file() -> None:
    """timeline.json carries render_video_path, so the linked trio preview
    survives a save + reload."""
    plan = RenderPlan(segments=[Segment(
        id='seg1', duration_frames=48,
        render_video_path='/proj/clips/composite.mp4',
    )])
    reloaded = RenderPlan.model_validate_json(plan.model_dump_json())
    seg = reloaded.get('seg1')
    assert seg is not None
    assert seg.render_video_path == '/proj/clips/composite.mp4'


def test_render_composite_clears_when_too_few_videos() -> None:
    """Fewer than two attached videos means nothing to combine: the field is
    cleared (and a stale file dropped) without invoking ffmpeg."""
    seg = Segment(id='seg1', duration_frames=48,
                  render_video_path='/nowhere/old-composite.mp4')
    plan = RenderPlan(segments=[seg])
    assert render_composite(seg, plan) is None
    assert seg.render_video_path is None


# -- composite source resolution ---------------------------------------------

def _as_pairs(seg: Segment) -> list[tuple[str, bool, str]]:
    return [(s.path, s.hflip, s.role) for s in composite_sources(seg)]


def test_composite_sources_plain_order() -> None:
    """Without mirroring the attached videos render as-is, left/center/right."""
    seg = Segment(duration_frames=24, left_video_path='/l.mp4',
                  output_path='/c.mp4', right_video_path='/r.mp4')
    assert _as_pairs(seg) == [('/l.mp4', False, 'left'),
                              ('/c.mp4', False, 'center'),
                              ('/r.mp4', False, 'right')]


def test_composite_sources_mirror_reuses_left_flipped() -> None:
    """With mirroring on the right slot renders a flipped copy of the left
    video — the uploaded right video is not used (but stays referenced)."""
    seg = Segment(duration_frames=24, left_video_path='/l.mp4',
                  output_path='/c.mp4', right_video_path='/r.mp4',
                  mirror_right_video=True)
    assert _as_pairs(seg) == [('/l.mp4', False, 'left'),
                              ('/c.mp4', False, 'center'),
                              ('/l.mp4', True, 'right')]


def test_composite_sources_mirror_without_left_is_inert() -> None:
    """Mirroring needs a left video to mirror; without one the flag does
    nothing and an uploaded right video still renders normally."""
    seg = Segment(duration_frames=24, output_path='/c.mp4',
                  right_video_path='/r.mp4', mirror_right_video=True)
    assert _as_pairs(seg) == [('/c.mp4', False, 'center'),
                              ('/r.mp4', False, 'right')]


# -- ffmpeg rendering -------------------------------------------------------

@needs_ffmpeg
def test_render_composite_overlays_trio_on_full_frame_center(project: Path) -> None:
    """With a center clip matching the screen's aspect the layout is full-frame
    — even for the whole trio: the center fills the screen edge to edge and each
    side video overlays in its own third. Output is trimmed/padded to the
    segment's duration."""
    src = project / 'src'
    src.mkdir()
    make_solid_clip(src / 'left.mp4', 'red', '320x240', 1.0)     # shorter than segment
    make_solid_clip(src / 'center.mp4', 'blue', '640x360', 1.0)  # shorter than segment
    make_solid_clip(src / 'right.mp4', 'green', '960x540', 3.0)  # longer: gets trimmed

    seg = Segment(
        id='seg1', duration_frames=48,  # 2.0 s at the default 24 fps
        output_path=str(src / 'center.mp4'),
        left_video_path=str(src / 'left.mp4'),
        right_video_path=str(src / 'right.mp4'),
    )
    # Screen matches the center clip's aspect: it fills edge to edge.
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    assert seg.render_video_path == stored
    out = Path(stored)
    # Stored content-addressed in the project's renders/ folder (kept separate
    # from raw clips/).
    assert out.exists() and out.parent == project / 'renders'

    # The composite is exactly screen-sized.
    assert probe_video_size(out) == (640, 360)

    # Each side overlays in its third of the frame, vertically centered: sample
    # inside both boxes and at top-center where only the background shows.
    r, g, b = frame_pixel(out, 640, 360, 0.5, 40, 180)
    assert r > 100 and g < 100 and b < 100, f'left (red) overlay missing: {(r, g, b)}'
    r, g, b = frame_pixel(out, 640, 360, 0.5, 600, 180)
    assert g > 100 and r < 100 and b < 100, f'right (green) overlay missing: {(r, g, b)}'
    r, g, b = frame_pixel(out, 640, 360, 0.5, 320, 20)
    assert b > 100 and r < 100 and g < 100, f'center background missing: {(r, g, b)}'

    # Lined up with the timeline (2 s): shorter inputs freeze on their last
    # frame, the longer one is trimmed.
    assert 1.9 <= clip_duration(out) <= 2.1


@pytest.mark.parametrize('side', ['left', 'right'])
@needs_ffmpeg
def test_center_narrower_than_screen_pads_black_under_overlays(
        project: Path, side: str) -> None:
    """A center clip that doesn't reach the screen's full width is padded with
    black to the edges (keeping its aspect), and the side video overlays at its
    fixed spot — landing on the black padding."""
    src = project / 'src'
    src.mkdir()
    # 4:3 center on a 16:9 screen: pillarboxed, 80px black bars each side.
    make_solid_clip(src / 'center.mp4', 'blue', '480x360', 1.0)
    make_solid_clip(src / 'side.mp4', 'red', '320x240', 1.0)

    seg = Segment(id='seg1', duration_frames=24, output_path=str(src / 'center.mp4'))
    if side == 'left':
        seg.left_video_path = str(src / 'side.mp4')
    else:
        seg.right_video_path = str(src / 'side.mp4')
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    out = Path(stored)
    # Always screen-sized, whatever the inputs' aspects.
    assert probe_video_size(out) == (640, 360)

    # The side video sits in its third of the frame (212px box), vertically
    # centered (y ≈ 101–259): sample inside it...
    on_overlay = (40, 180) if side == 'left' else (600, 180)
    r, g, b = frame_pixel(out, 640, 360, 0.5, *on_overlay)
    assert r > 100 and g < 100 and b < 100, f'{side} overlay missing: {(r, g, b)}'

    # ...at the center clip's own area (uncovered by the overlay)...
    r, g, b = frame_pixel(out, 640, 360, 0.5, 320, 180)
    assert b > 100 and r < 100 and g < 100, f'center clip missing: {(r, g, b)}'

    # ...and above the overlay, where only the black padding shows.
    pad_x = 40 if side == 'left' else 600
    r, g, b = frame_pixel(out, 640, 360, 0.5, pad_x, 30)
    assert max(r, g, b) < 64, f'black padding missing at ({pad_x}, 30): {(r, g, b)}'


@needs_ffmpeg
def test_composite_without_center_fits_strip_to_screen(project: Path) -> None:
    """With no center clip there is no base frame: the videos stack side by
    side and the strip is fitted onto the screen with black padding."""
    src = project / 'src'
    src.mkdir()
    make_solid_clip(src / 'left.mp4', 'red', '320x180', 1.0)
    make_solid_clip(src / 'right.mp4', 'blue', '640x360', 1.0)

    seg = Segment(
        id='seg1', duration_frames=24,
        left_video_path=str(src / 'left.mp4'),
        right_video_path=str(src / 'right.mp4'),
    )
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    out = Path(stored)
    # Screen-sized; the 1280x360 strip scales to 640x180 and letterboxes.
    assert probe_video_size(out) == (640, 360)

    # Strip content vertically centered (y ≈ 90–270): red left half, blue right
    # half, black padding above.
    r, g, b = frame_pixel(out, 640, 360, 0.5, 100, 180)
    assert r > 100 and g < 100 and b < 100, f'left strip half missing: {(r, g, b)}'
    r, g, b = frame_pixel(out, 640, 360, 0.5, 500, 180)
    assert b > 100 and r < 100 and g < 100, f'right strip half missing: {(r, g, b)}'
    r, g, b = frame_pixel(out, 640, 360, 0.5, 320, 20)
    assert max(r, g, b) < 64, f'black padding missing: {(r, g, b)}'


@pytest.mark.parametrize('side', ['left', 'right'])
@needs_ffmpeg
def test_single_side_overlays_full_frame_center(project: Path, side: str) -> None:
    """With one side video the center clip fills the whole screen edge to edge
    (its aspect matches here) and the side overlays it at a fixed spot in its
    own third — not a narrow two-panel hstack strip. Solid-color sources let
    pixel sampling tell the background from the overlay."""
    src = project / 'src'
    src.mkdir()
    make_solid_clip(src / 'center.mp4', 'blue', '640x360', 1.0)
    make_solid_clip(src / 'side.mp4', 'red', '320x240', 1.0)

    seg = Segment(id='seg1', duration_frames=24, output_path=str(src / 'center.mp4'))
    if side == 'left':
        seg.left_video_path = str(src / 'side.mp4')
    else:
        seg.right_video_path = str(src / 'side.mp4')
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    out = Path(stored)
    # Screen-sized; the center clip fills it edge to edge.
    assert probe_video_size(out) == (640, 360)

    # The side video scales into its third of the frame (212px wide box for a
    # 640px screen), vertically centered: y ≈ 101–259. Sample well inside it,
    # and at the opposite corner where only the center clip shows.
    if side == 'left':
        on_overlay, off_overlay = (40, 180), (600, 20)
    else:
        on_overlay, off_overlay = (600, 180), (40, 20)

    r, g, b = frame_pixel(out, 640, 360, 0.5, *on_overlay)
    assert r > 100 and b < 100, f'{side} overlay missing at {on_overlay}: {(r, g, b)}'
    r, g, b = frame_pixel(out, 640, 360, 0.5, *off_overlay)
    assert b > 100 and r < 100, f'center background missing at {off_overlay}: {(r, g, b)}'


@needs_ffmpeg
def test_mirror_right_renders_flipped_copy_of_left(project: Path) -> None:
    """With mirroring on and no right upload, the right slot renders a
    horizontally flipped copy of the left video. The stripe clip's red band sits
    at its left edge; after flipping it appears at the right edge of each box —
    so both slots show red on their *outer* edges."""
    src = project / 'src'
    src.mkdir()
    make_solid_clip(src / 'center.mp4', 'blue', '640x360', 1.0)
    make_stripe_clip(src / 'left.mp4', '320x240', 1.0)

    seg = Segment(
        id='seg1', duration_frames=24, output_path=str(src / 'center.mp4'),
        left_video_path=str(src / 'left.mp4'), mirror_right_video=True,
    )
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    out = Path(stored)
    assert probe_video_size(out) == (640, 360)

    # Left slot: stripe unflipped at the box's left edge (x ≈ 0–53 of [0,212)).
    r, g, b = frame_pixel(out, 640, 360, 0.5, 20, 180)
    assert r > 100 and g < 100 and b < 100, f'left stripe missing: {(r, g, b)}'
    # Mirrored right slot (box x ≈ 428–640): the flip moves the stripe to the
    # box's right edge — red near the screen's right border.
    r, g, b = frame_pixel(out, 640, 360, 0.5, 620, 180)
    assert r > 100 and g < 100 and b < 100, f'mirrored stripe missing: {(r, g, b)}'
    # Both boxes are covered by the (black-backgrounded) side clip, not the
    # blue center — sample away from each stripe.
    for x in (150, 470):
        r, g, b = frame_pixel(out, 640, 360, 0.5, x, 180)
        assert max(r, g, b) < 64, f'side clip background missing at x={x}: {(r, g, b)}'


@needs_ffmpeg
def test_mirror_without_left_falls_back_to_uploaded_right(project: Path) -> None:
    """Mirroring is inert without a left video: the uploaded right video still
    renders normally — stripe on its box's *left* edge, not flipped."""
    src = project / 'src'
    src.mkdir()
    make_solid_clip(src / 'center.mp4', 'blue', '640x360', 1.0)
    make_stripe_clip(src / 'right.mp4', '320x240', 1.0)

    seg = Segment(
        id='seg1', duration_frames=24, output_path=str(src / 'center.mp4'),
        right_video_path=str(src / 'right.mp4'), mirror_right_video=True,
    )
    plan = RenderPlan(segments=[seg], width=640, height=360)

    stored = render_composite(seg, plan)
    assert stored is not None
    out = Path(stored)

    # Right box spans x ≈ 428–640; unflipped stripe sits at its left edge.
    r, g, b = frame_pixel(out, 640, 360, 0.5, 450, 180)
    assert r > 100 and g < 100 and b < 100, f'stripe missing: {(r, g, b)}'
    # ...and the box's right edge shows the clip's black background instead.
    r, g, b = frame_pixel(out, 640, 360, 0.5, 620, 180)
    assert max(r, g, b) < 64, f'expected black background: {(r, g, b)}'


@needs_ffmpeg
def test_recomposite_deletes_previous_composite(project: Path) -> None:
    """One rendered video per segment: when the trio changes, the old composite
    file is deleted once the new render lands."""
    src = project / 'src'
    src.mkdir()
    make_clip(src / 'left.mp4', '640x360', 1.0)
    make_clip(src / 'center.mp4', '640x360', 1.0)

    seg = Segment(
        id='seg1', duration_frames=24,
        output_path=str(src / 'center.mp4'),
        left_video_path=str(src / 'left.mp4'),
    )
    plan = RenderPlan(segments=[seg])

    first = render_composite(seg, plan)
    assert first is not None and Path(first).exists()

    # Swap the left video for a different one and re-composite.
    make_clip(src / 'left2.mp4', '320x180', 1.0)
    seg.left_video_path = str(src / 'left2.mp4')
    second = render_composite(seg, plan)

    assert second is not None and second != first
    assert Path(second).exists()
    assert not Path(first).exists(), 'stale composite should be deleted'


@needs_ffmpeg
def test_recomposite_keeps_composite_still_referenced(project: Path) -> None:
    """A duplicate segment shares the composite file; re-rendering the original
    must not delete it out from under the copy."""
    src = project / 'src'
    src.mkdir()
    make_clip(src / 'left.mp4', '640x360', 1.0)
    make_clip(src / 'center.mp4', '640x360', 1.0)

    seg = Segment(
        id='seg1', duration_frames=24,
        output_path=str(src / 'center.mp4'),
        left_video_path=str(src / 'left.mp4'),
    )
    plan = RenderPlan(segments=[seg])
    first = render_composite(seg, plan)
    assert first is not None

    copy = duplicate_segment(plan, 'seg1')
    assert copy is not None and copy.render_video_path == first

    # Re-composite the original with a changed input.
    make_clip(src / 'left2.mp4', '320x180', 1.0)
    seg.left_video_path = str(src / 'left2.mp4')
    second = render_composite(seg, plan)

    assert second is not None and second != first
    # The old file survives — the duplicate still plays it.
    assert Path(first).exists()


@needs_ffmpeg
def test_concat_prefers_composites_and_handles_mixed_sizes(project: Path) -> None:
    """The final concat uses each segment's composite when present, and mixed
    video sizes fall back to a letterboxed re-encode instead of failing."""
    src = project / 'src'
    src.mkdir()
    make_clip(src / 'left.mp4', '640x360', 1.0)
    make_clip(src / 'center.mp4', '640x360', 1.0)
    # A differently sized clip: mixed sizes must fall back to a letterboxed
    # re-encode rather than failing the stream-copy concat.
    make_clip(src / 'small.mp4', '320x180', 1.0)

    trio_seg = Segment(
        id='trio', duration_frames=24, status='done',
        output_path=str(src / 'center.mp4'),
        left_video_path=str(src / 'left.mp4'),
    )
    plain_seg = Segment(
        id='plain', duration_frames=24, status='done',
        output_path=str(src / 'small.mp4'),
    )
    plan = RenderPlan(segments=[trio_seg, plain_seg], width=640, height=360)
    assert render_composite(trio_seg, plan) is not None

    final = concat_segments(plan)

    assert final.exists() and final.name == 'final.mp4'
    # Letterboxed to the largest input's dimensions (the composite's frame).
    assert probe_video_size(final) == (640, 360)
    # Both segments contribute ~1 s each.
    assert 1.8 <= clip_duration(final) <= 2.2