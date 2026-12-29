"""Tests for the per-segment clip offset (Segment.clip_offset_frames): where
playback starts within the clip file. Covers the plan_ops setter + clamping,
the content keys that must invalidate when an offset changes, the ffmpeg trim
chains in the composite pieces and final-export pieces, the stream-copy fast
path being ruled out by an offset, and the audio bed's atrim start.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_clip_offset.py
"""

from pathlib import Path
from types import SimpleNamespace

import backend.render as render_mod
from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from backend.plan_ops import set_clip_offset


def _clip(name: str) -> str:
    """A fake content-addressed clip path (the key only uses its file name)."""
    return f'/fake/project/clips/{name}.mp4'


def _seg(seconds: float = 2.0, clip: str | None = 'a', status: str = 'done',
         offset_frames: int = 0) -> Segment:
    seg = Segment(duration_frames=int(round(seconds * DEFAULT_FPS)),
                  status=status, clip_offset_frames=offset_frames)
    if status == 'done':
        seg.output_path = _clip(clip or seg.id)
    return seg


def _plan(*tracks: list[Segment]) -> RenderPlan:
    plan = RenderPlan(width=768, height=448)
    plan.tracks = [Track(segments=list(t)) for t in tracks] if tracks else [Track()]
    return plan


def _install_fake_ffmpeg(monkeypatch, calls: list[list[str]],
                         sizes: dict[str, tuple[int, int]] | None = None) -> None:
    """Record every 'ffmpeg' render call (faking success by writing a placeholder
    at the output path); decode-validation passes are answered clean and not
    recorded. Clip sizes come from ``sizes``; unlisted clips probe as 768x448."""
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
    if sizes is None:
        monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    else:
        def probe(p):
            return sizes.get(Path(p).name, (768, 448))
        monkeypatch.setattr(render_mod, 'probe_video_size', probe)
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)


# --- model + setter -----------------------------------------------------------

def test_offset_defaults_to_zero() -> None:
    assert Segment(duration_frames=48).clip_offset_frames == 0


def test_set_clip_offset_stores_frames_at_segment_fps() -> None:
    seg = _seg(seconds=2.0)
    seg.fps = 30.0
    assert set_clip_offset(seg, 1.5, clip_duration=None) is True
    assert seg.clip_offset_frames == 45  # 1.5s at 30fps


def test_set_clip_offset_clamps_to_what_fits() -> None:
    # A 2s segment on a 5s clip can slide at most 3s into the file.
    seg = _seg(seconds=2.0)
    assert set_clip_offset(seg, 10.0, clip_duration=5.0) is True
    assert seg.clip_offset_frames == int(round(3.0 * DEFAULT_FPS))


def test_set_clip_offset_floors_at_zero() -> None:
    seg = _seg(seconds=2.0, offset_frames=24)
    assert set_clip_offset(seg, -5.0, clip_duration=None) is True
    assert seg.clip_offset_frames == 0


def test_set_clip_offset_noop_when_unchanged() -> None:
    seg = _seg(seconds=2.0)
    set_clip_offset(seg, 1.0, clip_duration=5.0)
    assert set_clip_offset(seg, 1.0, clip_duration=5.0) is False


def test_set_clip_offset_unknown_duration_only_floors() -> None:
    # Without a probe the offset can't be clamped to the clip's end — it just
    # can't go negative.
    seg = _seg(seconds=2.0)
    assert set_clip_offset(seg, 8.0, clip_duration=None) is True
    assert seg.clip_offset_frames == int(round(8.0 * DEFAULT_FPS))


# --- content keys -------------------------------------------------------------

def test_composite_key_changes_with_offset() -> None:
    base = _plan([_seg(clip='a')])
    shifted = _plan([_seg(clip='a', offset_frames=48)])
    assert render_mod.composite_key(shifted) != render_mod.composite_key(base)


def test_strip_and_piece_keys_change_with_offset() -> None:
    base = Track(segments=[_seg(clip='a')])
    shifted = Track(segments=[_seg(clip='a', offset_frames=48)])
    assert (render_mod._track_strip_key(shifted, 768, 448)
            != render_mod._track_strip_key(base, 768, 448))
    assert (render_mod._segment_piece_key(shifted.segments[0], 768, 448)
            != render_mod._segment_piece_key(base.segments[0], 768, 448))


def test_chunk_key_changes_with_offset() -> None:
    plan = _plan([_seg(clip='a')])
    layout = render_mod.composite_layout(plan)
    k0 = render_mod._chunk_key(plan, layout, 0.0, 2.0)
    plan.tracks[0].segments[0].clip_offset_frames = 48
    assert render_mod._chunk_key(plan, layout, 0.0, 2.0) != k0


# --- ffmpeg chains ------------------------------------------------------------

def test_segment_piece_trims_from_the_offset(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    # render_segment_piece checks the clip exists on disk — give it a real file.
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'fake')
    seg = Segment(duration_frames=48, output_path=str(clip),
                  clip_offset_frames=int(round(1.5 * DEFAULT_FPS)))

    render_mod.render_segment_piece(seg, 768, 448, tmp_path / 'piece.mp4')

    vf = calls[0][calls[0].index('-vf') + 1]
    assert f'trim=start=1.500:end={1.5 + 2.0:.3f}' in vf
    assert 'setpts=PTS-STARTPTS' in vf


def test_segment_piece_without_offset_trims_from_zero(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    clip = tmp_path / 'clip.mp4'
    clip.write_bytes(b'fake')
    seg = Segment(duration_frames=48, output_path=str(clip))

    render_mod.render_segment_piece(seg, 768, 448, tmp_path / 'piece.mp4')

    vf = calls[0][calls[0].index('-vf') + 1]
    assert 'trim=duration=2.0' in vf


def test_final_piece_trims_from_the_offset(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    src = tmp_path / 'clip.mp4'
    src.write_bytes(b'fake')

    render_mod.render_final_piece(str(src), 768, 448, 2.0, 1.5,
                                  tmp_path / 'piece.mp4')

    vf = calls[0][calls[0].index('-vf') + 1]
    assert 'trim=start=1.500:end=3.500' in vf
    assert 'setpts=PTS-STARTPTS' in vf
    # The letterbox fit still follows the trim.
    assert 'force_original_aspect_ratio=decrease' in vf


def test_offset_rules_out_the_stream_copy_fast_path(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, sizes={'a.mp4': (1920, 1080),
                                                     'b.mp4': (1920, 1080)})
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    # Uniform sizes would normally splice the sources directly — but an offset
    # means the clip must be trimmed, forcing the cached-pieces path.
    plan = _plan([_seg(clip='a'), _seg(clip='b', offset_frames=48)])

    render_mod.concat_segments(plan)

    piece_calls = [c for c in calls if '-vf' in c]
    assert len(piece_calls) == 2
    vfs = [c[c.index('-vf') + 1] for c in piece_calls]
    # Only the offset segment trims into its clip; the other starts at zero.
    assert any('trim=start=2.000:end=4.000' in vf for vf in vfs)
    assert any('trim=start=' not in vf for vf in vfs)


def test_audio_bed_trims_from_the_offset(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    (tmp_path / 'renders').mkdir(parents=True)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    items = [(_clip('snd'), 2.0, 1.5)]

    render_mod._mux_audio_bed(tmp_path / 'final.mp4', items)

    bed_call = calls[0]
    fc = bed_call[bed_call.index('-filter_complex') + 1]
    assert 'atrim=start=1.500:end=2.000' in fc


def test_audio_strip_key_changes_with_offset() -> None:
    base = [(_clip('snd'), 2.0, 0.0)]
    shifted = [(_clip('snd'), 2.0, 1.5)]
    assert (render_mod._audio_strip_key(shifted)
            != render_mod._audio_strip_key(base))


# --- live-preview payload contract ---------------------------------------------

def test_compositor_slots_carry_clip_start_under_the_widget_key() -> None:
    # compositor.js reads target.clipStart — NiceGUI passes prop keys through
    # verbatim, so the payload must use that exact camelCase name or the live
    # preview silently ignores every offset.
    from frontend.app import compositor_slots

    plan = _plan([_seg(clip='a', offset_frames=int(round(1.5 * DEFAULT_FPS)))])
    seg = compositor_slots(plan)[0]['segments'][0]
    assert seg['clipStart'] == 1.5


def test_audio_payload_carries_clip_start_under_the_widget_key() -> None:
    from frontend.app import audio_payload

    plan = _plan([_seg(clip='snd', offset_frames=int(round(2.0 * DEFAULT_FPS)))])
    plan.tracks[0].kind = 'audio'
    seg = audio_payload(plan)['segments'][0]
    assert seg['clipStart'] == 2.0
