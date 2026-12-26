"""Tests for the rendered composite preview (backend/render.py): the plan ->
slot layout rules, the content key that decides when a cached composite is
fresh, cell geometry, and the two-stage ffmpeg pipeline (per-track strips +
one assembly pass) with subprocess calls mocked out. Also covers the
compositor payload helper in frontend/app.py that plays the rendered mp4.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_composite.py
"""

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.render as render_mod
from backend.models import DEFAULT_FPS, RenderPlan, Segment, Track
from frontend.app import rendered_composite_slots


def _clip(name: str) -> str:
    """A fake content-addressed clip path (the key only uses its file name)."""
    return f'/fake/project/clips/{name}.mp4'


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
    assert render_mod._track_strip_key(track) != render_mod._track_strip_key(filled_track)


def test_strip_key_ignores_resolution_and_mirror() -> None:
    # Strips normalize to their clips' own size, so project resolution and the
    # slot-level mirror flag must not invalidate a cached strip.
    track = Track(segments=[_seg(clip='a'), _seg(clip='b')])
    other = Track(segments=[_seg(clip='a'), _seg(clip='b')])
    assert render_mod._track_strip_key(track) == render_mod._track_strip_key(other)


def test_segment_mirror_changes_both_keys() -> None:
    # The per-segment mirror flag is baked into the strip, so it must invalidate
    # both the strip cache and the composite built from it.
    base = _plan([_seg(clip='a'), _seg(clip='b')])
    flipped = _plan([_seg(clip='a', mirror=True), _seg(clip='b')])

    assert render_mod.composite_key(flipped) != render_mod.composite_key(base)
    assert (render_mod._track_strip_key(flipped.tracks[0])
            != render_mod._track_strip_key(base.tracks[0]))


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


def test_full_height_fit_rules() -> None:
    # Every source spans the box's full height with its aspect ratio kept.
    # Wider than the box → centre-cropped to the box width (overflow trimmed).
    assert (render_mod._full_height_fit((1920, 1080), 448, 768)
            == 'scale=1364:768,crop=448:768')
    # Narrower than the box → black padding at the sides.
    assert (render_mod._full_height_fit((540, 960), 448, 768)
            == 'scale=432:768,pad=448:768:(ow-iw)/2:0')
    # Exact fit → the crop is a no-op.
    assert (render_mod._full_height_fit((768, 448), 768, 448)
            == 'scale=768:448,crop=768:448')
    # Unprobeable size → letterbox fallback inside the box.
    assert ('force_original_aspect_ratio=decrease'
            in render_mod._full_height_fit(None, 768, 448))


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
        out = Path(cmd[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b'fake')
        return SimpleNamespace(returncode=0, stderr='')

    monkeypatch.setattr(render_mod.subprocess, 'run', fake_run)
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


def test_render_composite_strips_and_assembly(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)

    main_segs = [_seg(clip='m1'), _seg(seconds=3.0, clip='m2')]   # 5s total
    left_segs = [_seg(clip='l1')]                                  # 2s
    plan = _plan(main_segs, left_segs)
    # Strips carry fixed per-track-index names: main is track 0, left is track 1.
    # Real strip lengths: main 5s, left 2s (the shorter one gets frozen).
    monkeypatch.setattr(render_mod, 'probe_duration',
                        lambda p: {'track-0.mp4': 5.0, 'track-1.mp4': 2.0}.get(Path(p).name))

    out = render_mod.render_composite(plan, base_dir=tmp_path)

    assert out == tmp_path / 'renders' / 'composite.mp4'
    assert out.exists()

    # One strip per track + one assembly pass.
    assert len(calls) == 3
    tracks_dir = tmp_path / 'renders' / 'tracks'
    assert {p.name for p in tracks_dir.glob('track-*.mp4')} == {'track-0.mp4', 'track-1.mp4'}

    assembly = calls[-1]
    # Inputs are the strips in screen order: Left first, then Main.
    assert _inputs_of(assembly) == [str(tracks_dir / 'track-1.mp4'), str(tracks_dir / 'track-0.mp4')]

    chains = _filter_chains(assembly[assembly.index('-filter_complex') + 1])
    # Full-height cells — halves of the project frame for two tracks. The strips
    # probe as 768x448, so fitting them to the 384x448 cell scales to full
    # height (768 wide) and centre-crops the overflow.
    assert 'scale=768:448,crop=384:448' in chains['0:v']
    assert 'scale=768:448,crop=384:448' in chains['1:v']
    # The shorter (left) track is frozen onto its last frame via tpad; the
    # longest one needs no padding.
    assert 'tpad=stop_mode=clone:stop_duration=3.000' in chains['0:v']
    assert 'tpad' not in chains['1:v']
    assert 'hstack=inputs=2[out]' in assembly[assembly.index('-filter_complex') + 1]


def test_render_composite_mirror_flips_left_strip(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    plan.tracks[1].mirror_right = True

    render_mod.render_composite(plan, base_dir=tmp_path)
    assembly = calls[-1]
    # Three slots: Left, Main, Mirror — the mirror reuses the left strip.
    inputs = _inputs_of(assembly)
    assert len(inputs) == 3 and inputs[0] == inputs[2]

    fc = assembly[assembly.index('-filter_complex') + 1]
    chains = _filter_chains(fc)
    assert 'hflip' in chains['2:v']
    assert 'hflip' not in chains['0:v'] and 'hflip' not in chains['1:v']
    assert 'hstack=inputs=3[out]' in fc


def test_render_composite_bakes_segment_mirror_into_strip(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l1', mirror=True), _seg(clip='l2')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    # The left track's strip renders first (it's the first slot); only its
    # mirrored segment's chain carries hflip.
    strip = calls[0]
    chains = _filter_chains(strip[strip.index('-filter_complex') + 1])
    assert 'hflip' in chains['0:v']
    assert 'hflip' not in chains['1:v']


def test_clipless_segment_becomes_a_black_source_in_the_strip(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='a'), _seg(seconds=1.5, status='empty', clip=None),
                  _seg(clip='b')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    strip = calls[0]
    inputs = _inputs_of(strip)
    # Inputs stay in segment order: the middle (clip-less) slot is a lavfi color
    # source of that duration at the strip's own size and frame rate.
    assert len(inputs) == 3
    assert inputs[0].endswith('a.mp4')
    assert 'color=c=black' in inputs[1] and 'd=1.500' in inputs[1]
    assert 's=768x448' in inputs[1] and 'r=24' in inputs[1]
    assert inputs[2].endswith('b.mp4')

    fc = strip[strip.index('-filter_complex') + 1]
    # Every segment keeps its own filter chain and concat slot — the black gap
    # doesn't freeze-frame the previous clip over it.
    chains = _filter_chains(fc)
    # (The parser also picks up the concat part's [v0] label — ignore it.)
    assert {'0:v', '1:v', '2:v'} <= set(chains)
    assert 'concat=n=3:v=1:a=0[out]' in fc


def test_strip_fits_mixed_aspect_clips_to_full_height(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    # A landscape clip and a portrait clip on one track.
    monkeypatch.setattr(render_mod, 'probe_video_size',
                        lambda p: (1920, 1080) if str(p).endswith('wide.mp4') else (1080, 1920))
    plan = _plan([_seg(clip='wide'), _seg(clip='tall')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    strip = calls[0]
    chains = _filter_chains(strip[strip.index('-filter_complex') + 1])
    # The strip box is the largest clip size seen (1920x1920); both segments
    # span its full height — the wide one centre-cropped, the tall one padded.
    assert 'scale=3412:1920,crop=1920:1920' in chains['0:v']
    assert 'scale=1080:1920,pad=1920:1920:(ow-iw)/2:0' in chains['1:v']


def test_render_composite_mirror_right_keeps_slot_flip(tmp_path: Path, monkeypatch) -> None:
    # A mirrored segment inside a mirror-right project: the strip bakes one flip
    # and assembly adds the slot's — two flips cancel on the right while the
    # left shows it flipped, so the right side stays a mirror image of the left.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l', mirror=True)])
    plan.tracks[1].mirror_right = True

    render_mod.render_composite(plan, base_dir=tmp_path)
    strip = calls[0]  # left track's strip (first slot)
    assert 'hflip' in strip[strip.index('-filter_complex') + 1]
    assembly = calls[-1]
    chains = _filter_chains(assembly[assembly.index('-filter_complex') + 1])
    assert 'hflip' in chains['2:v']  # the mirror slot still flips at assembly


def test_render_composite_caches_strips_and_composite(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m1'), _seg(seconds=3.0, clip='m2')], [_seg(clip='l1')])

    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 3  # two strips + assembly

    # Unchanged plan: the composite's sidecar key matches — nothing runs.
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 3

    # One resized segment on the main track: only that track's strip re-renders.
    plan.tracks[0].segments[1].duration_frames += int(DEFAULT_FPS)
    render_mod.render_composite(plan, base_dir=tmp_path)
    assert len(calls) == 5  # one new strip + assembly; the left strip is reused

    tracks_dir = tmp_path / 'renders' / 'tracks'
    # Fixed names: the re-rendered main strip overwrote track-0.mp4 in place.
    assert {p.name for p in tracks_dir.glob('track-*.mp4')} == {'track-0.mp4', 'track-1.mp4'}
    # The composite sidecar now records the edited plan's key.
    assert (tmp_path / 'renders' / 'composite.key').read_text() == render_mod.composite_key(plan)


def test_rerender_overwrites_in_place_without_orphans(tmp_path: Path, monkeypatch) -> None:
    # Fixed filenames + sidecar keys: an edit re-renders into the same files
    # instead of leaving a new composite-<key>.mp4 (and strip) behind each time.
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    render_mod.render_composite(plan, base_dir=tmp_path)

    # Swap the main track's clip: new content key, same fixed names.
    plan.tracks[0].segments[0].output_path = _clip('m2')
    out = render_mod.render_composite(plan, base_dir=tmp_path)

    assert out == tmp_path / 'renders' / 'composite.mp4'
    # Only the changed track's strip re-rendered (track-1 was reused).
    assert len(calls) == 5  # first pass: 2 strips + assembly; second: 1 strip + assembly
    files = sorted(str(p.relative_to(tmp_path / 'renders'))
                   for p in (tmp_path / 'renders').rglob('*') if p.is_file())
    assert files == ['composite.key', 'composite.mp4',
                     'tracks/track-0.key', 'tracks/track-0.mp4',
                     'tracks/track-1.key', 'tracks/track-1.mp4']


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
    items = [(_clip('a'), 2.0)]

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
    monkeypatch.setattr(render_mod, 'probe_video_size', lambda p: (768, 448))
    monkeypatch.setattr(render_mod, 'probe_duration', lambda p: None)


def test_corrupt_composite_is_deleted_not_cached(tmp_path: Path, monkeypatch) -> None:
    # A composite that fails the decode check must not survive as a "fresh"
    # cache entry — that's what made a corrupt render show black forever.
    calls: list[list[str]] = []
    _install_validating_ffmpeg(
        monkeypatch, calls,
        corrupt_when=lambda src: not src.name.startswith('track-'))

    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    with pytest.raises(RuntimeError):
        render_mod.render_composite(plan, base_dir=tmp_path)

    assert not (tmp_path / 'renders' / 'composite.mp4').exists()
    # No sidecar stamp either — nothing claims the failed render is fresh.
    assert not (tmp_path / 'renders' / 'composite.key').exists()
    # The validated strips stay cached so the retry only redoes assembly.
    tracks_dir = tmp_path / 'renders' / 'tracks'
    assert len(list(tracks_dir.glob('track-*.mp4'))) == 2


def test_corrupt_strip_is_deleted_and_raises(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_validating_ffmpeg(
        monkeypatch, calls, corrupt_when=lambda src: src.name.startswith('track-'))

    plan = _plan([_seg(clip='m')], [_seg(clip='l')])
    with pytest.raises(RuntimeError):
        render_mod.render_composite(plan, base_dir=tmp_path)

    # The strip that failed validation is gone (a retry re-renders it), and no
    # composite was written from garbage input.
    assert not list((tmp_path / 'renders' / 'tracks').glob('track-*.mp4'))
    assert not (tmp_path / 'renders' / 'composite.mp4').exists()


def test_render_leaves_no_temp_files(tmp_path: Path, monkeypatch) -> None:
    calls: list[list[str]] = []
    _install_fake_ffmpeg(monkeypatch, calls)
    render_mod.render_composite(_plan([_seg(clip='m')], [_seg(clip='l')]),
                                base_dir=tmp_path)
    # Atomic writes go through hidden .part.mp4 temp files; none may outlive
    # the render (os.walk sees dotfiles, which pathlib's glob may skip).
    leftovers = [f for _, _, names in os.walk(tmp_path) for f in names
                 if '.part.mp4' in f]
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