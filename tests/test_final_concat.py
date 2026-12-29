"""Tests for the incremental final export (backend/render.py concat_segments):
the whole-plan key that makes an unchanged Render a no-op, the uniform-size
stream-copy path vs. the mixed-size cached-pieces path, per-segment piece reuse
when one clip changes, and garbage collection of stale pieces.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_final_concat.py
"""

from pathlib import Path
from types import SimpleNamespace

import backend.render as render_mod
from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from fake_ffmpeg import FakePopen


def _clip(name: str) -> str:
    """A fake content-addressed clip path (the key only uses its file name)."""
    return f'/fake/project/clips/{name}.mp4'


def _seg(seconds: float = 2.0, clip: str = 'a', status: str = 'done') -> Segment:
    seg = Segment(duration_frames=int(round(seconds * DEFAULT_FPS)), status=status)
    if status == 'done':
        seg.output_path = _clip(clip or seg.id)
    return seg


def _plan(*tracks: list[Segment]) -> RenderPlan:
    plan = RenderPlan(width=768, height=448)
    plan.tracks = [Track(segments=list(t)) for t in tracks] if tracks else [Track()]
    return plan


def _install_fake_ffmpeg(monkeypatch, calls: list[list[str]],
                         sizes: dict[str, tuple[int, int]] | None = None) -> None:
    """Replace the render module's probes + subprocess.run with recorders; every
    'ffmpeg' render call fakes success by writing a placeholder at its output
    path. Decode-validation passes (argv ending in '-', the null muxer) are
    answered as clean and *not* recorded — ``calls`` holds only renders. Clip
    sizes come from ``sizes`` (keyed by file name); unlisted clips probe as
    768x448."""
    def fake_run(cmd, **kwargs):
        cmd = [str(c) for c in cmd]
        if cmd[-1] == '-':  # validation pass: report a clean decode
            return SimpleNamespace(returncode=0, stderr='')
        calls.append(cmd)
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(render_mod.subprocess, 'run', fake_run)
    monkeypatch.setattr(render_mod.subprocess, 'Popen', FakePopen(calls))
    if sizes is None:
        monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    else:
        def probe(p):
            return sizes.get(Path(p).name, (768, 448))
        monkeypatch.setattr(render_mod, 'probe_video_size', probe)
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)


def _inputs_of(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == '-i']


def _is_copy_splice(cmd: list[str]) -> bool:
    """True when the call is a concat-demuxer stream-copy splice."""
    return '-f' in cmd and 'concat' in cmd and '-c' in cmd and 'copy' in cmd


# --- whole-plan key gate ------------------------------------------------------

def test_unchanged_plan_makes_render_a_noop(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b')])

    out = render_mod.concat_segments(plan)
    assert out == tmp_path / 'final.mp4'
    assert len(calls) == 1  # one stream-copy splice

    # Unchanged plan: the sidecar key matches — nothing runs.
    render_mod.concat_segments(plan)
    assert len(calls) == 1
    segs = plan.tracks[0].segments
    assert (tmp_path / 'final.key').read_text() == render_mod._final_key(
        [s.output_path for s in segs], [(768, 448)] * 2,
        [s.duration_seconds for s in segs], [0.0] * 2, [])


def test_audio_edit_invalidates_the_key(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])
    # An audio track whose segments hold audio clips.
    audio = Track(kind='audio', segments=[_seg(seconds=3.0, clip='snd')])
    audio.segments[0].output_path = _clip('snd.m4a')
    plan.tracks.append(audio)

    render_mod.concat_segments(plan)
    # Splice + audio bed encode + mux (the mux is a third ffmpeg call).
    assert len(calls) == 3

    # Swap the soundtrack: picture is untouched, but the key changes — the export
    # rebuilds (splice re-runs; the bed re-encodes under its own key; mux again).
    plan.tracks[-1].segments[0].output_path = _clip('snd2.m4a')
    render_mod.concat_segments(plan)
    assert len(calls) == 6  # +splice, +bed encode, +mux


# --- uniform-size stream-copy path --------------------------------------------

def test_uniform_sizes_splice_sources_directly(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1920, 1080)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b')])

    render_mod.concat_segments(plan)
    assert len(calls) == 1
    splice = calls[0]
    # Stream-copy concat of the source clips themselves — no re-encode, no pieces.
    assert _is_copy_splice(splice)
    assert not (tmp_path / 'renders' / 'final' / 'pieces').exists()


# --- mixed-size cached-pieces path --------------------------------------------

def test_mixed_sizes_render_and_cache_pieces(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'wide.mp4': (1920, 1080),
                                                     'tall.mp4': (1080, 1920)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='wide'), _seg(clip='tall')])

    render_mod.concat_segments(plan)
    # Two piece renders + one splice.
    assert len(calls) == 3
    pieces_dir = tmp_path / 'renders' / 'final' / 'pieces'
    assert len(list(pieces_dir.glob('*.mp4'))) == 2

    # Each piece is letterbox-fitted into the largest dimensions seen (1920x1920).
    piece_calls = [c for c in calls if '-vf' in c]
    vfs = [c[c.index('-vf') + 1] for c in piece_calls]
    assert any('scale=1920:1920:force_original_aspect_ratio=decrease,'
               'pad=1920:1920:(ow-iw)/2:(oh-ih)/2' in vf for vf in vfs)

    # The splice is a stream-copy concat of the cached pieces.
    splice = calls[-1]
    assert _is_copy_splice(splice)


def test_changing_one_clip_only_reencodes_its_piece(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1080, 1920),
                                                     'c.mp4': (640, 360)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b'), _seg(clip='c')])

    render_mod.concat_segments(plan)
    assert len(calls) == 4  # three pieces + splice

    # Swap the middle clip for another portrait one (same box: max is still
    # 1920x1920): only its piece re-renders; the other two are reused.
    plan.tracks[0].segments[1].output_path = _clip('b2')
    monkeypatch.setattr(render_mod, 'probe_video_size',
                        lambda p: {'a.mp4': (1920, 1080), 'b2.mp4': (1080, 1920),
                                   'c.mp4': (640, 360)}.get(Path(p).name))
    render_mod.concat_segments(plan)
    assert len(calls) == 6  # +1 piece, +splice

    pieces_dir = tmp_path / 'renders' / 'final' / 'pieces'
    pieces = sorted(p.name for p in pieces_dir.glob('*.mp4'))
    assert len(pieces) == 3  # a, b2, c — the old b piece was swept


def test_stale_pieces_are_garbage_collected(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1080, 1920)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b')])

    render_mod.concat_segments(plan)
    pieces_dir = tmp_path / 'renders' / 'final' / 'pieces'
    assert len(list(pieces_dir.glob('*.mp4'))) == 2

    # Drop one segment *and* replace the other with a same-size clip so the box
    # stays mixed (1920x1920) — then only the dropped segment's piece is swept.
    plan.tracks[0].segments = [_seg(clip='a'), _seg(clip='c')]
    monkeypatch.setattr(render_mod, 'probe_video_size',
                        lambda p: {'a.mp4': (1920, 1080), 'c.mp4': (1080, 1920)}.get(Path(p).name))
    render_mod.concat_segments(plan)
    pieces = sorted(p.name for p in pieces_dir.glob('*.mp4'))
    assert len(pieces) == 2  # a + c; the old b piece was swept


def test_switching_to_uniform_sizes_sweeps_pieces(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1080, 1920)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b')])

    render_mod.concat_segments(plan)
    pieces_dir = tmp_path / 'renders' / 'final' / 'pieces'
    assert len(list(pieces_dir.glob('*.mp4'))) == 2

    # Replace the tall clip with another landscape one: now every source shares
    # one size, so the export splices them directly and the old pieces are swept.
    plan.tracks[0].segments[1].output_path = _clip('c.mp4')
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (1920, 1080))
    render_mod.concat_segments(plan)
    splice = calls[-1]
    assert _is_copy_splice(splice)
    assert not pieces_dir.exists() or len(list(pieces_dir.glob('*.mp4'))) == 0


# --- corrupt-output resilience -------------------------------------------------

def test_corrupt_final_is_deleted_not_cached(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        cmd = [str(c) for c in cmd]
        if cmd[-1] == '-':  # validation pass over its -i input
            src = Path(cmd[cmd.index('-i') + 1])
            bad = src.name == 'final.mp4'
            return SimpleNamespace(returncode=0, stderr='corrupt' if bad else '')
        calls.append(cmd)
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(render_mod.subprocess, 'run', fake_run)
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])

    import pytest
    with pytest.raises(RuntimeError):
        render_mod.concat_segments(plan)

    assert not (tmp_path / 'final.mp4').exists()
    # No sidecar stamp either — nothing claims the failed export is fresh.
    assert not (tmp_path / 'final.key').exists()


# --- clip-less segments render as black -----------------------------------------

def test_clipless_segment_exports_as_black_piece(tmp_path: Path, monkeypatch) -> None:
    """A segment without a finished clip (empty placeholder / queued render) no
    longer blocks the export: it contributes a black piece of its own duration,
    spliced in place so the timeline keeps its shape."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(seconds=1.5, status='empty', clip=None),
                  _seg(clip='b')])

    out = render_mod.concat_segments(plan)
    assert out == tmp_path / 'final.mp4'

    # Three pieces (the black one included) + the splice.
    assert len(calls) == 4
    black_calls = [c for c in calls if 'color=c=black' in ' '.join(c)]
    assert len(black_calls) == 1
    # The black piece is sized to the export box (largest dimensions seen:
    # 1920 wide x 1080 tall) and lasts the segment's duration.
    black_cmd = ' '.join(black_calls[0])
    assert 'color=c=black:s=1920x1080' in black_cmd
    assert 'd=1.500' in black_cmd

    pieces_dir = tmp_path / 'renders' / 'final' / 'pieces'
    assert len(list(pieces_dir.glob('*.mp4'))) == 3


def test_clipless_segment_in_uniform_track_forces_pieces(tmp_path: Path, monkeypatch) -> None:
    """Even when every real clip shares one size, a single clip-less segment
    pushes the export onto the cached-pieces path (the stream-copy splice has no
    way to represent black)."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                      'b.mp4': (1920, 1080)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(seconds=1.0, status='queued', clip=None),
                  _seg(clip='b')])

    render_mod.concat_segments(plan)
    # Three piece renders + splice — no direct source splice.
    assert len(calls) == 4
    assert not any(_is_copy_splice(c) and '/fake/project/clips/' in ' '.join(c)
                   for c in calls)


# --- multi-slot composited export ----------------------------------------------

def _two_track_plan() -> RenderPlan:
    """Main + left video track (two on-screen slots) plus an audio track."""
    plan = _plan([_seg(clip='m1'), _seg(clip='m2')],   # main (track 0)
                 [_seg(clip='l1')])                     # left (track 1)
    audio = Track(kind='audio', segments=[_seg(seconds=3.0, clip='snd')])
    audio.segments[0].output_path = _clip('snd.m4a')
    plan.tracks.append(audio)
    return plan


def test_multi_track_export_uses_composite_pipeline(tmp_path: Path, monkeypatch) -> None:
    """With several slots on screen the export is the composited picture: the
    composite pipeline renders pieces/strips/chunks, and final.mp4 is a remux of
    composite.mp4 with the audio bed muxed in."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _two_track_plan()

    out = render_mod.concat_segments(plan)
    assert out == tmp_path / 'final.mp4'
    assert (tmp_path / 'final.key').exists()
    # The composite preview was produced alongside the export.
    assert (tmp_path / 'renders' / 'composite.mp4').exists()
    # final.mp4 is a stream-copy remux of the composited picture — a direct
    # -c copy (not the concat demuxer), written atomically through a hidden
    # .part temp beside it...
    assert any('-c' in c and 'copy' in c and '-f' not in c
               and '.final.' in Path(c[-1]).name for c in calls)
    # ...and the audio bed was muxed onto it (bed encode + mux).
    assert any('-shortest' in c for c in calls)


def test_export_renders_full_res_after_preview(tmp_path: Path, monkeypatch) -> None:
    """The preview scheduler renders composite.mp4 at PREVIEW_SCALE; clicking
    Render must not find that sidecar fresh and remux the low-res file into
    final.mp4 — the whole-plan key covers the scale, so the export re-renders
    its chunks at full resolution."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _two_track_plan()  # 768x448, two slots -> full-res cells are 384x448

    # The preview pass (what the scheduler runs automatically), at half scale.
    render_mod.render_composite(plan, base_dir=tmp_path)
    n = len(calls)
    assert not any('s=384x448' in ' '.join(c) for c in calls)

    # The export: same plan, full resolution — must re-render, not no-op.
    render_mod.concat_segments(plan)
    assert len(calls) > n
    # Full-res pieces were encoded (the fake harness renders clip-less-size
    # placeholders at the cell size: 384x448 unscaled vs 192x224 for preview).
    assert any('s=384x448' in ' '.join(c) for c in calls[n:])


def test_export_reports_progress(tmp_path: Path, monkeypatch) -> None:
    """concat_segments forwards progress to its callback: the composite path
    inherits render_composite's piece/chunk accounting."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _two_track_plan()

    fractions: list[float] = []
    render_mod.concat_segments(plan, on_progress=fractions.append)
    assert fractions, 'no progress reported'
    assert all(0.0 <= f <= 1.0 for f in fractions)


def test_export_pieces_path_reports_per_piece(tmp_path: Path, monkeypatch) -> None:
    """The single-slot mixed-size path reports one fraction per segment piece."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'b.mp4': (1280, 720)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(clip='b')])  # mixed sizes -> pieces path

    fractions: list[float] = []
    render_mod.concat_segments(plan, on_progress=fractions.append)
    assert fractions == [0.5, 1.0]


def test_multi_track_export_unchanged_is_a_noop(tmp_path: Path, monkeypatch) -> None:
    """An unchanged Render click runs nothing: both the composite and the export
    sidecars record their keys."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _two_track_plan()

    render_mod.concat_segments(plan)
    n = len(calls)
    assert n > 0

    render_mod.concat_segments(plan)
    assert len(calls) == n  # nothing re-ran


def test_multi_track_audio_edit_rebuilds_export(tmp_path: Path, monkeypatch) -> None:
    """Swapping the soundtrack changes the export key even though the picture is
    untouched — final.mp4 rebuilds while composite.mp4 keeps its cached chunks."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _two_track_plan()

    render_mod.concat_segments(plan)
    n = len(calls)

    plan.tracks[-1].segments[0].output_path = _clip('snd2.m4a')
    render_mod.concat_segments(plan)
    # The composite's key covers the soundtrack now: its splice re-runs (+1),
    # its bed re-encodes (+1) and muxes onto composite.mp4 (+1) — no chunk work,
    # since the picture stages stay cached. Then final.mp4 remuxes the composite
    # (+1) and muxes the (already-built) bed onto it (+1).
    assert len(calls) == n + 5


def test_render_leaves_no_temp_files(tmp_path: Path, monkeypatch) -> None:
    import os
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1080, 1920)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    render_mod.concat_segments(_plan([_seg(clip='a'), _seg(clip='b')]))
    # Atomic writes go through hidden .part.mp4 temp files and the concat splices
    # through hidden list files; none may outlive the render.
    leftovers = [f for _, _, names in os.walk(tmp_path) for f in names
                 if '.part.mp4' in f or '-concat.txt' in f]
    assert not leftovers
