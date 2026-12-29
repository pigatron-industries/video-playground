"""Tests for keeping the video clips' original sound in the final mix.

Covers the project-level ``RenderPlan.keep_clip_audio`` switch, the per-segment
``Segment.muted`` flag, the second audio bed (renders/clip-audio.m4a) that
concat_segments builds and mixes alongside the audio track's bed, the cache-key
invalidation when either changes, and the timeline's speaker-icon payload.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_clip_audio.py
"""

from pathlib import Path
from types import SimpleNamespace

import backend.render as render_mod
from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from fake_ffmpeg import FakePopen
from frontend.app import segment_audio_info, segment_audio_payload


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
                         has_audio: bool = True) -> None:
    """Record every ffmpeg render call (faking success by writing a placeholder
    at the output path) and stub the audio-stream probe to ``has_audio``."""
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
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)
    # The probe cache is process-wide; start each test from a clean slate.
    render_mod._audio_probe_cache.clear()
    monkeypatch.setattr(render_mod, 'clip_has_audio', lambda p: has_audio)


def _inputs_of(cmd: list[str]) -> list[str]:
    return [cmd[i + 1] for i, a in enumerate(cmd) if a == '-i']


# --- model -------------------------------------------------------------------

def test_defaults_and_round_trip() -> None:
    """Older project files load with both flags off; new ones round-trip."""
    plan = RenderPlan(tracks=[Track(segments=[Segment(duration_frames=24)])])
    assert plan.keep_clip_audio is False
    assert plan.tracks[0].segments[0].muted is False

    plan.keep_clip_audio = True
    plan.tracks[0].segments[0].muted = True
    data = RenderPlan.model_validate_json(plan.model_dump_json())
    assert data.keep_clip_audio is True
    assert data.tracks[0].segments[0].muted is True


# --- concat_segments: the clip-audio bed --------------------------------------

def test_keep_clip_audio_builds_second_bed_and_mixes(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a'), _seg(seconds=3.0, clip='b')])
    plan.keep_clip_audio = True

    render_mod.concat_segments(plan)
    # Splice + clip-audio bed encode + mux (amix of the single bed).
    assert len(calls) == 3
    bed_call = calls[1]
    # The bed encodes atomically (a .part.m4a temp renamed into place).
    assert 'clip-audio' in str(bed_call[-1])
    assert _inputs_of(bed_call) == ['/fake/project/clips/a.mp4',
                                    '/fake/project/clips/b.mp4']
    mux = calls[2]
    # One bed maps straight through (amix only mixes several beds together).
    assert '-map' in mux and '0:a:0' in mux

    # The bed file exists under the fixed name.
    assert (tmp_path / 'renders' / 'clip-audio.m4a').exists()


def test_clip_audio_off_leaves_single_bed_pipeline(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])  # keep_clip_audio defaults to False

    render_mod.concat_segments(plan)
    assert len(calls) == 1  # just the stream-copy splice — no bed at all
    assert not (tmp_path / 'renders' / 'clip-audio.m4a').exists()


def test_two_beds_mix_with_amix(tmp_path: Path, monkeypatch) -> None:
    """Audio track + kept clip sound: both beds are built and mixed together."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    snd = _seg(seconds=3.0, clip='snd')
    snd.output_path = '/fake/project/clips/snd.m4a'
    plan = _plan([_seg(clip='a')])
    plan.tracks.append(Track(kind='audio', segments=[snd]))
    plan.keep_clip_audio = True

    render_mod.concat_segments(plan)
    # Splice + audio bed + clip-audio bed + mux.
    assert len(calls) == 4
    mux = calls[3]
    assert any('amix=inputs=2' in a for a in mux)


def test_muted_segment_drops_out_of_the_bed(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    segs = [_seg(clip='a'), _seg(seconds=3.0, clip='b')]
    segs[1].muted = True
    plan = _plan(segs)
    plan.keep_clip_audio = True

    render_mod.concat_segments(plan)
    bed_call = calls[1]
    # Only the unmuted segment's clip feeds the bed.
    assert _inputs_of(bed_call) == ['/fake/project/clips/a.mp4']


def test_clip_without_audio_stream_is_skipped(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls, has_audio=False)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])
    plan.keep_clip_audio = True

    render_mod.concat_segments(plan)
    assert len(calls) == 1  # no bed for a silent clip


def test_mute_toggle_invalidates_the_final_key(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])
    plan.keep_clip_audio = True

    render_mod.concat_segments(plan)
    assert len(calls) == 3  # splice + bed + mux

    # Muting the only segment empties the clip-audio bed: picture is untouched,
    # but the key changes — the export rebuilds (splice re-runs; no bed now).
    plan.tracks[0].segments[0].muted = True
    render_mod.concat_segments(plan)
    assert len(calls) == 4  # +splice only


def test_audio_track_mute_still_applies(tmp_path: Path, monkeypatch) -> None:
    """The per-segment mute flag also silences audio-track segments."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    snd = _seg(seconds=3.0, clip='snd')
    snd.output_path = '/fake/project/clips/snd.m4a'
    snd.muted = True
    plan = _plan([_seg(clip='a')])
    plan.tracks.append(Track(kind='audio', segments=[snd]))

    render_mod.concat_segments(plan)
    # Splice only — the muted audio segment contributes no bed.
    assert len(calls) == 1


# --- composite preview soundtrack ------------------------------------------------

def test_composite_preview_carries_clip_audio(tmp_path: Path, monkeypatch) -> None:
    """The rendered composite (the Preview tab's mp4) gets the clip-sound bed
    muxed on, so the preview matches the final export."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])
    plan.keep_clip_audio = True

    out = render_mod.render_composite(plan, base_dir=tmp_path)
    assert out == tmp_path / 'renders' / 'composite.mp4'
    # The clip-audio bed was built...
    assert any('clip-audio' in str(c[-1]) for c in calls)
    # ...and muxed onto composite.mp4 (the mux's video input is the composite).
    muxes = [c for c in calls if '0:a:0' in c]
    assert len(muxes) == 1
    assert str(out) in _inputs_of(muxes[0])


def test_composite_preview_silent_without_keep(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])  # keep_clip_audio off

    render_mod.render_composite(plan, base_dir=tmp_path)
    assert not any('clip-audio' in str(c[-1]) for c in calls)
    assert not (tmp_path / 'renders' / 'clip-audio.m4a').exists()


def test_composite_preview_remuxes_on_mute_toggle(tmp_path: Path, monkeypatch) -> None:
    """Muting a segment changes the composite's key (sound is part of it), so a
    re-render re-muxes — without touching the cached picture chunks."""
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    monkeypatch.setattr(render_mod, 'project_dir', lambda: tmp_path)
    plan = _plan([_seg(clip='a')])
    plan.keep_clip_audio = True

    render_mod.render_composite(plan, base_dir=tmp_path)
    n = len(calls)

    # Unchanged plan: nothing re-runs.
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == n

    # Mute the only segment: the bed empties — key changes, so the composite
    # rebuilds. The picture stages stay cached (strip/chunk keys don't cover
    # sound), and with no segments left to hear there's no bed or mux either:
    # just the chunk splice re-runs.
    plan.tracks[0].segments[0].muted = True
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == n + 1


# --- timeline speaker-icon payload --------------------------------------------

def test_segment_audio_info_and_payload(monkeypatch) -> None:
    monkeypatch.setattr('frontend.app.clip_has_audio', lambda p: True)
    loud = _seg(clip='a')
    silent = _seg(seconds=3.0, clip='b')
    pending = Segment(duration_frames=24)  # not rendered yet

    assert segment_audio_info(loud, True) == {'audio': True, 'muted': False}
    loud.muted = True
    assert segment_audio_info(loud, True) == {'audio': True, 'muted': True}
    assert segment_audio_info(pending, True) is None  # no finished clip — no icon
    # Project not keeping clip sound: no icons at all.
    assert segment_audio_info(loud, False) is None

    monkeypatch.setattr('frontend.app.clip_has_audio', lambda p: False)
    assert segment_audio_info(silent, True) is None  # silent clip — no icon

    monkeypatch.setattr('frontend.app.clip_has_audio', lambda p: True)
    plan = _plan([loud, silent, pending])
    payload = segment_audio_payload(plan)
    # keep_clip_audio defaults to False — the payload stays empty.
    assert payload == {}

    plan.keep_clip_audio = True
    payload = segment_audio_payload(plan)
    # Both finished clips carry sound (only the unrendered one is left out);
    # loud's mute flag shows through.
    assert payload == {loud.id: {'audio': True, 'muted': True},
                       silent.id: {'audio': True, 'muted': False}}


def test_layout_key_covers_speaker_state(monkeypatch) -> None:
    """The live-refresh fingerprint includes the audio map, so a mute made via
    the REST API redraws the timeline."""
    import frontend.app as app_mod
    monkeypatch.setattr(app_mod, 'clip_has_audio', lambda p: True)
    seg = _seg(clip='a')
    plan = _plan([seg])
    # With clip sound kept, both the mute flag and the project switch change
    # the fingerprint (icons appear/disappear with it).
    plan.keep_clip_audio = True
    before = app_mod.layout_key(plan)
    seg.muted = True
    assert app_mod.layout_key(plan) != before
    seg.muted = False
    before = app_mod.layout_key(plan)
    plan.keep_clip_audio = False
    assert app_mod.layout_key(plan) != before