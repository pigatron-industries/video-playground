"""Tests for the rendered composite preview (backend/render.py): the plan ->
slot layout rules, the content key that decides when a cached composite is
fresh, cell geometry, and the two-stage ffmpeg pipeline (per-track strips +
one assembly pass) with subprocess calls mocked out. Also covers the
compositor payload helper in frontend/app.py that plays the rendered mp4.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_composite.py
"""

import os
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.render as render_mod
from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from fake_ffmpeg import FakePopen
from frontend.app import rendered_composite_slots


# Fake clips live in a real (writable) directory: the piece renderer treats a
# recorded clip that's gone from disk as black, so without files here every
# 'done' segment would render as a color source instead of its own filter chain.
# Content is irrelevant — only existence matters (and keys use file names).
_FAKE_CLIPS_DIR = Path(tempfile.mkdtemp(prefix='vp-fake-clips-'))


def _clip(name: str) -> str:
    """A fake content-addressed clip path (the key only uses its file name).

    The file is created right away: the piece renderer checks the disk before
    invoking ffmpeg, so a 'done' segment whose clip doesn't exist would render
    as black instead of exercising its own filter chain."""
    path = _FAKE_CLIPS_DIR / f'{name}.mp4'
    if not path.exists():
        path.write_bytes(b'fake')
    return str(path)


def _seg(seconds: float = 2.0, clip: str | None = 'a', status: str = 'done',
         mirror: bool = False) -> Segment:
    """A segment of the given length; 'done' ones carry a fake clip path."""
    seg = Segment(duration_frames=int(round(seconds * DEFAULT_FPS)), status=status,
                  mirror=mirror)
    if status == 'done':
        seg.output_path = _clip(clip or seg.id)
    return seg


def _plan(*tracks: list[Segment], width: int = 768, height: int = 448) -> RenderPlan:
    """A plan with one track per argument list (no arguments: one empty track)."""
    plan = RenderPlan(width=width, height=height)
    plan.tracks = [Track(segments=list(t)) for t in tracks] if tracks else [Track()]
    return plan


# --- layout -----------------------------------------------------------------

def test_single_track_layout_is_full_frame() -> None:
    plan = _plan([_seg(), _seg(clip='b')])
    assert render_mod.composite_layout(plan) == [{'track': 0, 'mirror': False}]


def test_three_tracks_order_left_main_right() -> None:
    plan = _plan([_seg(clip='m')], [_seg(clip='l')], [_seg(clip='r')])
    assert render_mod.composite_layout(plan) == [
        {'track': 1, 'mirror': False},
        {'track': 0, 'mirror': False},
        {'track': 2, 'mirror': False},
    ]


def test_mirror_replaces_right_with_flipped_left() -> None:
    plan = _plan([_seg(clip='m')], [_seg(clip='l')], [_seg(clip='r')])
    plan.tracks[1].mirror_right = True
    assert render_mod.composite_layout(plan) == [
        {'track': 1, 'mirror': False},
        {'track': 0, 'mirror': False},
        {'track': 1, 'mirror': True},   # flipped copy of the left track
    ]


def test_mirrored_right_track_is_ignored_for_readiness() -> None:
    # While mirroring, the right track is hidden — its unfinished segments must
    # not block the composite.
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    plan.tracks.append(Track(segments=[_seg(status='empty', clip=None)]))
    plan.tracks[1].mirror_right = True
    assert render_mod.composite_layout(plan) is not None


def test_clipless_segment_renders_black_instead_of_blocking() -> None:
    # A segment without a clip (empty placeholder, queued or failed render) no
    # longer holds the whole composite back on live slots — it renders as black
    # for its duration in the track strip.
    plan = _plan([_seg(clip='m'), _seg(status='queued', clip=None)])
    assert render_mod.composite_layout(plan) == [{'track': 0, 'mirror': False}]
    assert render_mod.composite_key(plan) is not None

    empty = _plan([_seg(clip='m'), _seg(seconds=1.5, status='empty', clip=None)])
    assert render_mod.composite_layout(empty) == [{'track': 0, 'mirror': False}]


def test_empty_track_blocks_composite() -> None:
    # A visible track with no segments has nothing to composite (the live
    # preview shows a placeholder for it instead).
    plan = _plan([_seg(clip='m')])
    plan.tracks.append(Track())
    assert render_mod.composite_layout(plan) is None


def test_empty_plan_blocks_composite() -> None:
    assert render_mod.composite_layout(RenderPlan()) is None
    assert render_mod.composite_key(None) is None


# --- content key -------------------------------------------------------------

def test_key_is_stable_for_identical_plans() -> None:
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    twin = plan.model_copy(deep=True)
    assert render_mod.composite_key(plan) == render_mod.composite_key(twin)


def test_key_shape_is_short_hex() -> None:
    key = render_mod.composite_key(_plan([_seg(clip='m')]))
    assert isinstance(key, str) and len(key) == 16
    int(key, 16)  # parses as hex


def test_key_changes_with_every_pixel_relevant_edit() -> None:
    base = _plan([_seg(clip='m')], [_seg(clip='l')])
    k0 = render_mod.composite_key(base)

    longer = _plan([_seg(seconds=3.0, clip='m')], [_seg(clip='l')])
    assert render_mod.composite_key(longer) != k0          # duration change

    swapped = _plan([_seg(clip='m2')], [_seg(clip='l')])
    assert render_mod.composite_key(swapped) != k0          # different clip

    mirrored = _plan([_seg(clip='m')], [_seg(clip='l')])
    mirrored.tracks[1].mirror_right = True
    assert render_mod.composite_key(mirrored) != k0         # mirror flag

    resized = _plan([_seg(clip='m')], [_seg(clip='l')], width=1344, height=768)
    assert render_mod.composite_key(resized) != k0          # resolution change


def test_key_changes_with_segment_order() -> None:
    ab = _plan([_seg(clip='a'), _seg(clip='b')])
    ba = _plan([_seg(clip='b'), _seg(clip='a')])
    assert render_mod.composite_key(ab) != render_mod.composite_key(ba)


def test_key_tracks_clipless_segments() -> None:
    # A clip-less segment contributes null in place of a clip name (it renders
    # as black); assigning it a clip or resizing the gap must change the key so
    # the composite re-renders.
    plan = _plan([_seg(clip='a'), _seg(status='empty', clip=None)])
    k0 = render_mod.composite_key(plan)

    filled = _plan([_seg(clip='a'), _seg(clip='b')])
    assert render_mod.composite_key(filled) != k0          # black → real picture

    longer = _plan([_seg(clip='a'), _seg(seconds=3.0, status='empty', clip=None)])
    assert render_mod.composite_key(longer) != k0          # resized black gap

    # The strip key distinguishes them too (the flip/duration rules aside).
    track = Track(segments=[_seg(clip='a'), _seg(status='empty', clip=None)])
    filled_track = Track(segments=[_seg(clip='a'), _seg(clip='b')])
    assert (render_mod._track_strip_key(track, 384, 448)
            != render_mod._track_strip_key(filled_track, 384, 448))


def test_strip_key_tracks_cell_size_but_not_slot_mirror() -> None:
    # Pieces are fitted straight to their slot's cell, so the cell dimensions
    # are part of the strip key (a resolution or slot-count change re-fits every
    # piece); the slot-level mirror flag — applied at chunk time — is not.
    track = Track(segments=[_seg(clip='a'), _seg(clip='b')])
    other = Track(segments=[_seg(clip='a'), _seg(clip='b')])
    assert (render_mod._track_strip_key(track, 384, 448)
            == render_mod._track_strip_key(other, 384, 448))
    assert (render_mod._track_strip_key(track, 384, 448)
            != render_mod._track_strip_key(track, 256, 448))


def test_segment_mirror_changes_both_keys() -> None:
    # The per-segment mirror flag is baked into the strip, so it must invalidate
    # both the strip cache and the composite built from it.
    base = _plan([_seg(clip='a'), _seg(clip='b')])
    flipped = _plan([_seg(clip='a', mirror=True), _seg(clip='b')])

    assert render_mod.composite_key(flipped) != render_mod.composite_key(base)
    assert (render_mod._track_strip_key(flipped.tracks[0], 384, 448)
            != render_mod._track_strip_key(base.tracks[0], 384, 448))


def test_segment_mirror_does_not_change_key_when_unchanged() -> None:
    # Sanity: the flag is part of the key, but an untouched plan stays stable.
    plan = _plan([_seg(clip='a', mirror=True)])
    assert render_mod.composite_key(plan) == render_mod.composite_key(
        plan.model_copy(deep=True))


# --- geometry -----------------------------------------------------------------

def test_cell_sizes() -> None:
    assert render_mod.slot_cell_size(768, 448, 1) == (768, 448)
    assert render_mod.slot_cell_size(768, 448, 2) == (384, 448)
    assert render_mod.slot_cell_size(768, 448, 3) == (256, 448)
    # Awkward widths round down to even; the composite ends up a few px narrower.
    w, h = render_mod.slot_cell_size(448, 768, 3)
    assert w % 2 == 0 and w * 3 <= 448 and h == 768


def test_cover_fit_rules() -> None:
    # Every source covers the whole box with its aspect ratio kept, then gets
    # centre-cropped to it — no black bars at the sides.
    # Wider than the box → full-height fit, sides cropped (the old rule).
    assert (render_mod._cover_fit((1920, 1080), 448, 768)
            == 'scale=1364:768,crop=448:768')
    # Narrower than the box → scaled up to span its full width, top/bottom cropped.
    assert (render_mod._cover_fit((540, 960), 448, 768)
            == 'scale=448:796,crop=448:768')
    # Exact fit → the crop is a no-op.
    assert (render_mod._cover_fit((768, 448), 768, 448)
            == 'scale=768:448,crop=768:448')
    # Unprobeable size → ffmpeg's runtime cover scale.
    assert ('force_original_aspect_ratio=increase'
            in render_mod._cover_fit(None, 768, 448))


# --- ffmpeg pipeline (mocked subprocess) --------------------------------------

def _install_fake_ffmpeg(monkeypatch, calls: list[list[str]]) -> None:
    """Replace the render module's probes + subprocess.run with recorders; every
    'ffmpeg' render call fakes success by writing a placeholder at its output
    path. Decode-validation passes (argv ending in '-', the null muxer) are
    answered as clean and *not* recorded — ``calls`` holds only renders."""
    def fake_run(cmd, **kwargs):
        cmd = [str(c) for c in cmd]
        if cmd[-1] == '-':  # validation pass: report a clean decode
            return SimpleNamespace(returncode=0, stderr='')
        calls.append(cmd)
        # Materialize file inputs (lavfi color sources excluded) so the piece
        # renderer's missing-clip fallback doesn't kick in for 'done' segments.
        for i, arg in enumerate(cmd[:-1]):
            if arg == '-i' and not cmd[i + 1].startswith('color='):
                src = Path(cmd[i + 1])
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(b'fake')
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(render_mod.subprocess, 'run', fake_run)
    monkeypatch.setattr(render_mod.subprocess, 'Popen', FakePopen(calls))
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)


def _filter_chains(filter_complex: str) -> dict[str, str]:
    """Parse an ffmpeg filter graph into {source label: chain text}, e.g.
    {'0:v': 'scale=...[s0]'}."""
    chains = {}
    for part in filter_complex.split(';'):
        src, rest = part.split(']', 1)
        chains[src.lstrip('[')] = rest
    return chains


def _inputs_of(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == '-i']


def test_render_composite_pieces_strips_chunks_and_splice(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)

    main_segs = [_seg(clip='m1'), _seg(seconds=3.0, clip='m2')]   # 5s total
    left_segs = [_seg(clip='l1')]                                  # 2s
    plan = _plan(main_segs, left_segs)
    # Real strip lengths: main 5s, left 2s (the shorter one freezes in later windows).
    monkeypatch.setattr(render_mod, 'probe_duration',
                        lambda p: {'track-0.mp4': 5.0, 'track-1.mp4': 2.0}.get(Path(p).name))

    progress: list[float] = []
    out = render_mod.render_composite(plan, base_dir=tmp_path, on_progress=progress.append)

    assert out == tmp_path / 'renders' / 'composite.mp4'
    assert out.exists()

    # Call order: slot order is Left then Main — piece(l1), strip splice(track-1),
    # pieces(m1, m2), strip splice(track-0), two window chunks ((0,2) and (2,5)),
    # final chunk splice.
    assert len(calls) == 8

    tracks_dir = tmp_path / 'renders' / 'tracks'
    assert {p.name for p in tracks_dir.glob('track-*.mp4')} == {'track-0.mp4', 'track-1.mp4'}
    # One cached piece per segment, content-addressed under tracks/pieces/.
    pieces = sorted(p.name for p in (tracks_dir / 'pieces').glob('*.mp4'))
    assert len(pieces) == 3

    # The strips are one continuous encode of the track's pieces (a filter concat,
    # not a stream-copy remux — see _filter_concat): every piece is an input and
    # the graph joins them with concat=n=<piece count>. A stream-copy splice would
    # leave each piece's IDR in place; the decoder reconfigures on those mid-trim
    # and windows spanning a boundary lose their frames.
    strip_calls = [c for c in calls if '-filter_complex' in c
                   and 'concat=n=' in c[c.index('-filter_complex') + 1]]
    assert len(strip_calls) == 2
    assert all('libx264' in c for c in strip_calls)
    # Each strip's inputs are that track's cached pieces.
    assert all(any('pieces' in a for a in c) for c in strip_calls)

    # Window chunks: inputs are the strips in screen order (Left first, then Main).
    chunk_calls = calls[-3:-1]
    assert len(chunk_calls) == 2
    assert _inputs_of(chunk_calls[0]) == [str(tracks_dir / 'track-1.mp4'),
                                          str(tracks_dir / 'track-0.mp4')]

    # First window (0,2): both strips cover it — no freeze padding needed.
    # Trim bounds carry full round-trip precision (repr), not fixed decimals:
    # window edges sit on the frame grid and a rounded bound can fall past the
    # frame it names, emptying short windows.
    chains = _filter_chains(chunk_calls[0][chunk_calls[0].index('-filter_complex') + 1])
    assert 'trim=start=0.0:end=2.0' in chains['0:v']
    assert 'tpad' not in chains['0:v'] and 'tpad' not in chains['1:v']
    # The preview renders at PREVIEW_SCALE (half) of the project resolution: two
    # tracks → 192x224 cells. The strips probe as 768x448, so fitting them to the
    # cell scales to full height (384 wide) and centre-crops the overflow. Every
    # slot but the last carries a 1px black divider on its right edge.
    assert 'scale=384:224,crop=192:224' in chains['0:v']
    assert 'drawbox=x=iw-1:y=0:w=1:h=ih:color=black:t=fill' in chains['0:v']
    assert 'drawbox' not in chains['1:v']
    assert 'hstack=inputs=2[out]' in chunk_calls[0][chunk_calls[0].index('-filter_complex') + 1]

    # Second window (2,5): the left track ended at 2s — frozen onto its last
    # frame across the rest of the window via tpad before trimming.
    chains = _filter_chains(chunk_calls[1][chunk_calls[1].index('-filter_complex') + 1])
    assert 'tpad=stop_mode=clone:stop_duration=3.0' in chains['0:v']
    assert 'trim=start=2.0:end=5.0' in chains['0:v']
    assert 'tpad' not in chains['1:v']

    # The final splice is a stream-copy concat of the cached chunks.
    final = calls[-1]
    assert '-c' in final and 'copy' in final
    chunk_files = sorted((tmp_path / 'renders' / 'composite').glob('*.mp4'))
    assert len(chunk_files) == 2
    # The composite sidecar records the whole-plan key (frontend contract).
    assert (tmp_path / 'renders' / 'composite.key').read_text() == render_mod.composite_key(plan)

    # Progress: one unit per segment piece (3) + one per window chunk (2), each
    # reported as it completes; the final splice/stamp adds a closing 1.0 report.
    # Each uncached chunk also streams its own encode progress between those
    # completion ticks (the fake Popen reports half-way through a 2s window, so
    # +0.5/2.0 of one unit on top of the base fraction).
    assert progress == [0.2, 0.4, 0.6,          # three pieces complete
                        0.6 + 0.25 / 5,         # chunk (0,2) streaming halfway
                        0.8,                    # chunk (0,2) completes
                        0.8 + (0.5 / 3.0) / 5,  # chunk (2,5) streaming halfway
                        1.0,                    # chunk (2,5) completes
                        1.0]                    # splice/stamp closes out


def test_short_clip_piece_freeze_pads_to_the_nominal_duration(
        tmp_path: Path, monkeypatch) -> None:
    # A clip shorter than its segment (a beat boundary dragged past the clip's
    # end) used to render as a short piece: the strip then came up under the
    # plan's timeline by exactly the missing span, and every later segment on
    # the track played early against the audio bed — the drift grew toward the
    # end of the file, and since each track ran out at its own boundary the
    # centre and side cells desynced from each other too. The piece now
    # freeze-pads the missing span (tpad clone) before trimming, so it always
    # covers its full nominal duration.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'fake')
    seg = Segment(duration_frames=86, output_path=str(clip))  # 3.583s nominal

    render_mod.render_segment_piece(seg, 128, 224, tmp_path / 'piece.mp4')

    vf = calls[0][calls[0].index('-vf') + 1]
    dur = round(86 / DEFAULT_FPS, 3)
    # The pad covers the whole nominal span and rides between the fps resample
    # and the trim — clips long enough for the segment are untouched by it.
    assert f'tpad=stop_mode=clone:stop_duration={dur!r}' in vf
    assert vf.index('tpad') < vf.index('trim=')
    assert f'trim=duration={dur:.3f}' in vf


def test_subframe_window_between_track_boundaries_keeps_its_frame(
        tmp_path: Path, monkeypatch) -> None:
    # Two tracks whose segment boundaries land on adjacent frames (511/24 and
    # 512/24): the window between them is exactly one frame wide. Rounding the
    # bounds to three decimals used to push both edges off their frames —
    # [21.292, 21.333) contains no frame timestamp at all — so the chunk encoded
    # an empty mp4 that failed decode validation and killed the whole composite
    # render (retried forever, since the plan never changed).
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(seconds=512 / DEFAULT_FPS, clip='m')],
                 [_seg(seconds=511 / DEFAULT_FPS, clip='l'),
                  _seg(seconds=1.0, clip='l2')])

    windows = render_mod._composite_windows(plan, render_mod.composite_layout(plan))
    assert (511 / DEFAULT_FPS, 512 / DEFAULT_FPS) in windows

    render_mod.render_composite(plan, base_dir=tmp_path)
    # The one-frame window's chunk trims on the exact frame-grid timestamps —
    # full round-trip precision, so the bounds compare equal to the frames.
    subframe = [c for c in calls
                if f'trim=start={511 / DEFAULT_FPS!r}:end={512 / DEFAULT_FPS!r}'
                in ' '.join(c)]
    assert len(subframe) == 1


def test_silent_encoder_deadlock_is_killed_at_the_deadline(
        tmp_path: Path, monkeypatch) -> None:
    # ffmpeg 8.x can intermittently deadlock its filtergraph mid-encode: the
    # process stays alive but writes nothing more to the progress pipe. The
    # reader must enforce its deadline anyway — a bare readline() parks here
    # forever once the encoder goes silent, freezing the render with the badge
    # stuck at its last fraction (the hang this test reproduces).
    import subprocess as sp
    import time

    monkeypatch.setattr(render_mod, '_FFMPEG_TIMEOUT_S', 2.0)
    procs = []

    class SilentPopen:
        """A process whose stdout pipe stays open but silent — the deadlock."""
        def __init__(self, cmd, **kwargs):
            self.cmd = [str(c) for c in cmd]
            r, w = os.pipe()
            self.stdout = os.fdopen(r, 'r')
            self._w = w
            self.killed = False
            procs.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.stdout.close()
            os.close(self._w)
            return False

        def kill(self):
            self.killed = True

        def wait(self, timeout=None):
            return -9

    monkeypatch.setattr(render_mod.subprocess, 'Popen', SilentPopen)

    t0 = time.monotonic()
    with pytest.raises(sp.TimeoutExpired):
        render_mod._run_ffmpeg_to(['ffmpeg', '-y', '-i', 'in.mp4'],
                                  tmp_path / 'chunk.mp4',
                                  duration_hint=1.7, on_fraction=lambda f: None)
    # Killed at the (scaled-down for the test) deadline, not parked forever —
    # and well inside the half-hour default ceiling a short window gets scaled to.
    assert procs[0].killed
    assert time.monotonic() - t0 < 10


def test_render_composite_mirror_flips_left_strip(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    plan.tracks[1].mirror_right = True

    render_mod.render_composite(plan, base_dir=tmp_path)
    # Three slots: Left, Main, Mirror — the mirror reuses the left strip. One
    # window (both tracks are 2s), so one chunk call carries the hstack.
    chunk = calls[-2]
    inputs = _inputs_of(chunk)
    assert len(inputs) == 3 and inputs[0] == inputs[2]

    fc = chunk[chunk.index('-filter_complex') + 1]
    chains = _filter_chains(fc)
    assert 'hflip' in chains['2:v']
    assert 'hflip' not in chains['0:v'] and 'hflip' not in chains['1:v']
    # Dividers between the three slots; the mirrored (last) slot has none.
    assert 'drawbox' in chains['0:v'] and 'drawbox' in chains['1:v']
    assert 'drawbox' not in chains['2:v']
    assert 'hstack=inputs=3[out]' in fc


def test_render_composite_bakes_segment_mirror_into_piece(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l1', mirror=True), _seg(clip='l2')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    # The left track's pieces render first (it's the first slot); only its
    # mirrored segment's piece carries hflip in its filter chain.
    piece_calls = [c for c in calls if '-vf' in c]

    def vf_of(clip: str) -> str:
        call = next(c for c in piece_calls if _inputs_of(c)[0].endswith(f'{clip}.mp4'))
        return call[call.index('-vf') + 1]

    assert 'hflip' in vf_of('l1')
    assert 'hflip' not in vf_of('l2')


def test_clipless_segment_becomes_a_black_piece(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='a'), _seg(seconds=1.5, status='empty', clip=None),
                  _seg(clip='b')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    piece_calls = [c for c in calls if '-vf' in c]
    # Inputs stay per-segment: the middle (clip-less) segment's piece is a lavfi
    # color source of that duration at the track's own size and frame rate.
    black = next(c for c in piece_calls
                 if any('color=c=black' in a for a in _inputs_of(c)))
    inputs = _inputs_of(black)
    assert 'color=c=black' in inputs[0] and 'd=1.500' in inputs[0]
    # Single track → the cell is the full frame, halved by PREVIEW_SCALE: 384x224.
    assert 's=384x224' in inputs[0] and 'r=24' in inputs[0]

    # The strip splice keeps the timeline's shape: three pieces concatenated.
    strip = next(c for c in calls if '-f' in c and 'concat' in c)
    assert '-c' in strip and 'copy' in strip


def test_strip_cover_fits_mixed_aspect_clips(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    # A landscape clip and a portrait clip on one track.
    monkeypatch.setattr(render_mod, 'probe_video_size',
                        lambda p: (1920, 1080) if str(p).endswith('wide.mp4') else (1080, 1920))
    plan = _plan([_seg(clip='wide'), _seg(clip='tall')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    piece_calls = [c for c in calls if '-vf' in c]
    # Pieces are fitted straight to their slot's cell — here a single track gets
    # the full frame, halved by PREVIEW_SCALE (384x224). Each clip is cover-fitted
    # exactly once: the wide one keeps its height and loses its sides, the tall
    # one scales up to the full width and loses its top/bottom. No black padding,
    # no second crop at chunk time (the strip already arrives cell-shaped).
    vfs = [c[c.index('-vf') + 1] for c in piece_calls]
    assert any('scale=398:224,crop=384:224' in vf for vf in vfs)
    assert any('scale=384:682,crop=384:224' in vf for vf in vfs)


def test_render_composite_mirror_right_keeps_slot_flip(tmp_path: Path, monkeypatch) -> None:
    # A mirrored segment inside a mirror-right project: the piece bakes one flip
    # and chunk rendering adds the slot's — two flips cancel on the right while
    # the left shows it flipped, so the right side stays a mirror image of the left.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l', mirror=True)])
    plan.tracks[1].mirror_right = True

    render_mod.render_composite(plan, base_dir=tmp_path)
    piece_calls = [c for c in calls if '-vf' in c]
    l_piece = next(c for c in piece_calls if _inputs_of(c)[0].endswith('l.mp4'))
    assert 'hflip' in l_piece[l_piece.index('-vf') + 1]
    chunk = calls[-2]
    chains = _filter_chains(chunk[chunk.index('-filter_complex') + 1])
    assert 'hflip' in chains['2:v']  # the mirror slot still flips at chunk time


def test_render_composite_caches_pieces_strips_and_chunks(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m1'), _seg(seconds=3.0, clip='m2')], [_seg(clip='l1')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 8  # three pieces + two strip splices + two chunks + final splice

    # Unchanged plan: the composite's sidecar key matches — nothing runs.
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 8

    # One resized segment on the main track: only its piece re-renders, the main
    # strip is re-spliced, and only the windows whose content moved are new —
    # window (0,2) still holds just m1 + l1, so it's reused; (2,5) became (2,6).
    plan.tracks[0].segments[1].duration_frames += int(DEFAULT_FPS)
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 12  # +1 piece, +1 strip splice, +1 chunk, +1 final splice

    tracks_dir = tmp_path / 'renders' / 'tracks'
    # Fixed names: the re-spliced main strip overwrote track-0.mp4 in place.
    assert {p.name for p in tracks_dir.glob('track-*.mp4')} == {'track-0.mp4', 'track-1.mp4'}
    # The stale piece and chunk were garbage-collected; only current content remains.
    pieces = sorted(p.name for p in (tracks_dir / 'pieces').glob('*.mp4'))
    assert len(pieces) == 3  # m1, resized m2, l1 — the old m2 piece is gone
    chunks = sorted((tmp_path / 'renders' / 'composite').glob('*.mp4'))
    assert len(chunks) == 2  # (0,2) reused + new (2,6); the old (2,5) chunk is gone
    # The composite sidecar now records the edited plan's key.
    assert (tmp_path / 'renders' / 'composite.key').read_text() == render_mod.composite_key(plan)


def test_untouched_windows_reuse_cached_chunks(tmp_path: Path, monkeypatch) -> None:
    # Swapping a clip in the middle of one track re-encodes only that segment's
    # piece and its own window — every other chunk is reused byte-for-byte.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='a'), _seg(seconds=2.0, clip='b'), _seg(clip='c')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 8  # three pieces + strip splice + three chunks + final splice

    plan.tracks[0].segments[1].output_path = _clip('b2')
    render_mod.render_composite(plan, base_dir=tmp_path)
    # One new piece (b2), one re-spliced strip, one stale chunk ((2,4)), one
    # final splice — the chunks around it are untouched.
    assert len(calls) == 12

    chunks = sorted((tmp_path / 'renders' / 'composite').glob('*.mp4'))
    assert len(chunks) == 3  # stale chunk GC'd, three current windows remain


def test_rerender_overwrites_in_place_without_orphans(tmp_path: Path, monkeypatch) -> None:
    # Fixed filenames + sidecar keys + content-addressed pieces/chunks with a GC
    # sweep: an edit re-renders into the same files instead of piling up orphans.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    render_mod.render_composite(plan, base_dir=tmp_path)

    # Swap the main track's clip: new content key, same fixed names.
    plan.tracks[0].segments[0].output_path = _clip('m2')
    out = render_mod.render_composite(plan, base_dir=tmp_path)

    assert out == tmp_path / 'renders' / 'composite.mp4'
    layout = render_mod.composite_layout(plan)
    # Two tracks → each slot's cell is half the frame (384x448), halved again by
    # PREVIEW_SCALE: 192x224 pieces, a 384x224 composite frame.
    chunk_key = render_mod._chunk_key(plan, layout, 0.0, 2.0, width=384, height=224)
    files = sorted(str(p.relative_to(tmp_path / 'renders'))
                   for p in (tmp_path / 'renders').rglob('*') if p.is_file())
    # composite + its key, two strips + their keys, exactly one piece per current
    # segment (the old m piece was swept), exactly one chunk (the old one swept).
    assert files == sorted([
        'composite.key', 'composite.mp4',
        f'composite/{chunk_key}.mp4',
        'tracks/pieces/' + render_mod._segment_piece_key(
            plan.tracks[0].segments[0], 192, 224) + '.mp4',
        'tracks/pieces/' + render_mod._segment_piece_key(
            plan.tracks[1].segments[0], 192, 224) + '.mp4',
        'tracks/track-0.key', 'tracks/track-0.mp4',
        'tracks/track-1.key', 'tracks/track-1.mp4'])


def test_removed_track_strip_is_cleaned_up(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert (tmp_path / 'renders' / 'tracks' / 'track-1.mp4').exists()

    # Drop the left track: its fixed-name strip is removed so renders/ stays clean.
    plan.tracks.pop()
    render_mod.render_composite(plan, base_dir=tmp_path)
    tracks_dir = tmp_path / 'renders' / 'tracks'
    assert {p.name for p in tracks_dir.glob('track-*.mp4')} == {'track-0.mp4'}
    assert not (tracks_dir / 'track-1.key').exists()


def test_audio_bed_uses_a_fixed_name(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    (tmp_path / 'renders').mkdir(parents=True)
    # The bed lands in the active project's renders/ — point that at tmp_path.
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    items = [(_clip('a'), 2.0, 0.0)]

    render_mod._mux_audio_bed(tmp_path / 'final.mp4', items)

    assert (tmp_path / 'renders' / 'audio.m4a').exists()
    assert (tmp_path / 'renders' / 'audio.key').read_text() == render_mod._audio_strip_key(items)


def test_render_composite_requires_visible_segments(tmp_path: Path) -> None:
    # Only a plan whose visible video tracks are all empty has nothing to
    # composite — clip-less segments render as black instead.
    with pytest.raises(ValueError):
        render_mod.render_composite(_plan(), base_dir=tmp_path)


# --- corrupt-output resilience -------------------------------------------------

def _install_validating_ffmpeg(monkeypatch, calls: list[list[str]],
                               corrupt_when) -> None:
    """Like :func:`_install_fake_ffmpeg`, but decode-validation passes consult
    ``corrupt_when(src_path)`` to decide whether the file being checked decodes
    cleanly — letting tests simulate a corrupt artifact landing on disk."""
    def fake_run(cmd, **kwargs):
        cmd = [str(c) for c in cmd]
        if cmd[-1] == '-':  # validation pass over its -i input
            src = Path(cmd[cmd.index('-i') + 1])
            bad = corrupt_when(src)
            return SimpleNamespace(returncode=0, stderr='corrupt' if bad else '')
        calls.append(cmd)
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(render_mod.subprocess, 'run', fake_run)
    monkeypatch.setattr(render_mod.subprocess, 'Popen', FakePopen(calls))
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)


def test_corrupt_composite_is_deleted_not_cached(tmp_path: Path, monkeypatch) -> None:
    # A composite that fails the decode check must not survive as a "fresh"
    # cache entry — that's what made a corrupt render show black forever.
    calls: list[list[str]] = []
    _install_validating_ffmpeg(
        monkeypatch, calls,
        corrupt_when=lambda src: src.name == 'composite.mp4')

    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    with pytest.raises(RuntimeError):
        render_mod.render_composite(plan, base_dir=tmp_path)

    assert not (tmp_path / 'renders' / 'composite.mp4').exists()
    # No sidecar stamp either — nothing claims the failed render is fresh.
    assert not (tmp_path / 'renders' / 'composite.key').exists()
    # The validated pieces, strips and chunks stay cached so the retry only
    # redoes the final splice.
    tracks_dir = tmp_path / 'renders' / 'tracks'
    assert len(list(tracks_dir.glob('track-*.mp4'))) == 2
    assert len(list((tracks_dir / 'pieces').glob('*.mp4'))) == 2
    assert len(list((tmp_path / 'renders' / 'composite').glob('*.mp4'))) == 1


def test_corrupt_strip_is_deleted_and_raises(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_validating_ffmpeg(
        monkeypatch, calls, corrupt_when=lambda src: src.name.startswith('track-'))

    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    with pytest.raises(RuntimeError):
        render_mod.render_composite(plan, base_dir=tmp_path)

    # The strip that failed validation is gone (a retry re-splices it from its
    # cached pieces), and no composite was written from garbage input.
    assert not list((tmp_path / 'renders' / 'tracks').glob('track-*.mp4'))
    assert not (tmp_path / 'renders' / 'composite.mp4').exists()


def test_render_leaves_no_temp_files(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    render_mod.render_composite(_plan([_seg(clip='m')], [_seg(clip='l')]),
                                base_dir=tmp_path)
    # Atomic writes go through hidden .part.mp4 temp files and the concat splices
    # through hidden list files; none may outlive the render (os.walk sees
    # dotfiles, which pathlib's glob may skip).
    leftovers = [f for _, _, names in os.walk(tmp_path) for f in names
                 if '.part.mp4' in f or '-concat.txt' in f]
    assert not leftovers


# --- frontend payload ----------------------------------------------------------

def test_rendered_composite_slots_payload() -> None:
    plan = _plan([_seg(seconds=2.5, clip='m')])
    slots = rendered_composite_slots(plan, 'deadbeefcafe1234')
    assert len(slots) == 1
    slot = slots[0]
    assert slot['mirror'] is False
    seg = slot['segments'][0]
    # The URL must match the /api/projects/renders/{filename} route; ?v=<key>
    # busts the browser cache when a re-render overwrites the fixed name.
    assert seg['url'] == '/api/projects/renders/composite.mp4?v=deadbeefcafe1234'
    assert seg['duration'] == 2.5
    assert seg['status'] == 'done'