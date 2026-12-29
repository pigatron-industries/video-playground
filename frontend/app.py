"""
NiceGUI page for the keyframe app.

The plan is a list of tracks (backend/models.py); each track is an ordered list
of segments laid end to end from t=0 *within that row*. All plan edits live in
backend/plan_ops.py — this module wires the UI to them. Selection is a pair:
the selected track plus, optionally, a segment on it; Insert/Duplicate/Delete
act on that selection.

The timeline is a native NiceGUI element (frontend/timeline.py + timeline.js).
Python owns the state: the widget receives tracks, statuses, prompts and the
selection as props, and reports back with `select`, `resize` and `reorder` —
each carrying the track index it happened on.

Page layout (three sections):
  - top-left   : the selected segment / project editor
  - top-right  : a video/image preview window
  - bottom     : the timeline, full page width, scrolls horizontally
"""

import asyncio
import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from nicegui import run, ui

from backend.models import AUDIO_EXTS, MAX_TRACKS, RenderPlan, Segment, Track
from backend.plan_ops import (
    DEFAULT_DURATION,
    add_segment,
    assign_clip,
    duplicate_segment,
    fill_track,
    insert_segments,
    move_segment,
    move_segment_across_tracks,
    remove_clip,
    remove_segment,
    resnap_after_resize,
    resize_segment,
    set_clip_offset,
    snap_track_to_beats,
)
from backend.queue import render_queue
from backend.render import (
    clip_has_audio,
    composite_is_fresh,
    composite_key,
    concat_segments,
    extract_audio_clip,
    probe_duration,
    render_composite,
)
from backend.beats import (analyze_beats, audio_items_from_plan, beat_snapped_duration,
                           load_cached_beats, save_beat_onset, save_structure_boundaries)
from backend.storage import (
    active_folder,
    load_plan,
    save_clip,
    save_image,
    save_plan,
    set_active_folder,
)
from frontend.compositor import Compositor
from frontend.media_tab import MediaTab
from frontend.project_tab import ProjectTab
from frontend.render_queue_tab import RenderQueueTab
from frontend.segment_tab import SegmentTab
from frontend.timeline import Timeline, timeline_height

# Single source of truth for the local server port — launch.py imports this
# for ui.run.
PORT = 8099

LEGACY_IMAGE_PREFIX = '/api/projects/images/'

# Common generation resolutions offered in the Project tab dropdown, as
# {display label: (width, height)}. The plan stores width/height separately so
# generate.py can pass [width, height] straight to the workflow API.
RESOLUTIONS = {
    'Landscape · 768 × 448': (768, 448),
    'Landscape · 1344 × 768': (1344, 768),
    'Landscape · 1920 × 1080': (1920, 1080),
    'Portrait · 448 × 768': (448, 768),
    'Portrait · 768 × 1344': (768, 1344),
}
DEFAULT_RESOLUTION_LABEL = 'Landscape · 768 × 448'
RES_BY_SIZE = {(w, h): label for label, (w, h) in RESOLUTIONS.items()}

# Track-count choices offered in the Project tab dropdown, as {count: label}.
# The labels name the rows by position (see backend/models.py Track).
TRACK_OPTIONS = {
    1: 'Main only',
    2: 'Main + Left',
    3: 'Main + Left + Right',
}

# Rendered-composite preview: once the plan has carried a renderable content key
# for this long without changing, ffmpeg renders the composited timeline to an
# mp4 (backend/render.py). The preview auto-switches to it when a fresh one
# exists and falls back to live slots while it's missing or rendering.
COMPOSITE_DEBOUNCE_S = 1.5
# Backoff after a failed composite render, so a bad clip can't spin ffmpeg in a loop.
COMPOSITE_RETRY_AFTER_S = 15.0


def set_track_count(plan: RenderPlan, count: int) -> str | None:
    """Grow or shrink the plan to ``count`` *video* tracks (clamped to
    1..MAX_TRACKS). The optional audio track (if present) trails the video rows
    and is untouched here — :func:`set_audio_track` owns it.

    Growing appends empty video tracks; shrinking drops trailing video tracks
    only when they are *empty* — segments would otherwise vanish silently.
    Returns an error message when a non-empty track would be dropped, else None
    on success."""
    count = max(1, min(MAX_TRACKS, int(count)))
    audio = [t for t in plan.tracks if t.kind == 'audio']
    video = [t for t in plan.tracks if t.kind == 'video']
    if count < len(video):
        doomed = [
            i + count + 1  # 1-based position, for the message
            for i, t in enumerate(video[count:])
            if t.segments
        ]
        if doomed:
            labels = ', '.join(f'track {n}' for n in doomed)
            return (f'Can’t reduce to {count} tracks — {labels} still '
                    f'{"has" if len(doomed) == 1 else "have"} segments. '
                    'Delete them first.')
        video = video[:count]
    while len(video) < count:
        video.append(Track())
    # Video rows keep their leading positions; the audio row (if any) stays last.
    plan.tracks = video + audio
    return None


def set_audio_track(plan: RenderPlan, enabled: bool) -> str | None:
    """Add or remove the plan's trailing audio track (Project tab switch).

    Removing an audio track that still holds segments is refused — they'd
    vanish silently. Returns an error message when removal was refused, else
    None on success."""
    if enabled:
        if plan.audio_track is None:
            plan.tracks.append(Track(kind='audio'))
        return None
    audio = plan.audio_track
    if audio is not None and audio.segments:
        return ('Can’t remove the audio track — it still has segments. '
                'Delete them first.')
    if audio is not None:
        plan.tracks.remove(audio)
    return None


def mirror_flag(plan: RenderPlan) -> bool:
    """The stored mirror-right flag (a property of the second *video* track)."""
    video = plan.video_tracks
    return bool(video[1].mirror_right) if len(video) > 1 else False


def audio_flag(plan: RenderPlan) -> bool:
    """Whether the project has an audio track (Project tab switch state)."""
    return plan.audio_track is not None


def _clip_kind(path: Path) -> str | None:
    """'audio' / 'video' for a file in clips/, None for anything else — decides
    how the Media panel labels a row. A video clip dropped on an audio segment
    is allowed (its sound gets extracted); an audio clip on a video segment is
    still refused, since there's no picture to strip out."""
    ext = Path(path).suffix.lower()
    if ext in AUDIO_EXTS:
        return 'audio'
    if ext in {'.mp4', '.mov', '.webm', '.mkv'}:
        return 'video'
    return None


# ---------------------------------------------------------------------------
# Plan <-> widget conversion (pure functions)
# ---------------------------------------------------------------------------
def _image_name(path: str | None) -> str | None:
    """Frame images are stored as bare filenames; strip the legacy URL prefix."""
    if not path:
        return None
    return path.removeprefix(LEGACY_IMAGE_PREFIX)


def _image_url(name: str | None) -> str | None:
    return f'{LEGACY_IMAGE_PREFIX}{name}' if name else None


def all_segments(plan: RenderPlan) -> list[Segment]:
    """Every segment across all tracks (main track first)."""
    return [s for t in plan.tracks for s in t.segments]


def track_hidden(track_idx: int, plan: RenderPlan) -> bool:
    """The right *video* track is redundant while the left one mirrors it — keep
    it in the payload (so event indices stay aligned with plan tracks) but hide
    its row. The audio track is never hidden."""
    if track_idx >= len(plan.tracks) or plan.tracks[track_idx].kind != 'video':
        return False
    video = plan.video_tracks
    # Hidden when this row is the third video track and mirror-right is on.
    return (len(video) > 2 and video[2] is plan.tracks[track_idx]
            and bool(video[1].mirror_right))


def visible_track_indices(plan: RenderPlan) -> list[int]:
    """Plan track indices whose rows are shown on the timeline, in display order."""
    return [i for i in range(len(plan.tracks)) if not track_hidden(i, plan)]


def tracks_payload(plan: RenderPlan) -> list[dict]:
    """RenderPlan -> the timeline widget's track format: one entry per track,
    each ``{segments: [{id, duration, clipDur, clipOff}], hidden, kind}``.
    Durations are sent as *seconds* (converted from each segment's stored frame
    count at its own fps): the canvas lays blocks out in pixels-per-second, so
    it needs seconds to get block widths right. ``kind`` ('video'/'audio') picks
    the row's label. ``clipDur``/``clipOff`` describe the clip content available
    to a segment — its clip's length and where playback starts within it (both
    in seconds; ``clipDur`` is None when there's no clip or it can't be probed)
    — so an edge-resize drag can cap at ``clipDur - clipOff`` instead of letting
    the segment outlast its clip."""
    return [
        {
            'hidden': track_hidden(i, plan),
            'kind': t.kind,
            'segments': [{
                'id': s.id,
                'duration': s.duration_seconds,
                'clipDur': clip_duration(s),
                'clipOff': round(s.clip_offset_frames / s.fps, 3) if s.fps else 0.0,
            } for s in t.segments],
        }
        for i, t in enumerate(plan.tracks)
    ]


def statuses_payload(plan: RenderPlan) -> dict[str, str]:
    return {s.id: s.status for s in all_segments(plan)}


def prompts_payload(plan: RenderPlan) -> dict[str, bool]:
    return {s.id: bool(s.prompt) for s in all_segments(plan)}


def thumbs_payload(plan: RenderPlan) -> dict[str, str]:
    """Segment id -> clip URL for every segment that has a current clip — the
    timeline draws each one's first frame as a dim thumbnail inside its block."""
    return {s.id: url for s in all_segments(plan) if (url := clip_url(s))}


def segment_audio_info(seg: Segment, keep_clip_audio: bool) -> dict | None:
    """Speaker-icon state for one timeline block: None when the project doesn't
    keep clip sound, the segment has no finished clip, or its clip carries no
    confirmed audio stream (no icon in any of those cases), else
    ``{'audio': True, 'muted': bool}`` — the mute flag draws the struck-through
    speaker. The probe is cached per clip path (clips are content-addressed)."""
    if not keep_clip_audio:
        return None
    if seg.status != 'done' or not seg.output_path:
        return None
    if not clip_has_audio(seg.output_path):
        return None
    return {'audio': True, 'muted': bool(seg.muted)}


def segment_audio_payload(plan: RenderPlan) -> dict[str, dict]:
    """Segment id -> speaker-icon state for every segment whose clip has sound
    (only while the project keeps original clip audio)."""
    if not plan.keep_clip_audio:
        return {}
    out = {}
    for s in all_segments(plan):
        info = segment_audio_info(s, True)
        if info is not None:
            out[s.id] = info
    return out


def layout_key(plan: RenderPlan) -> str:
    """Compact fingerprint of everything the timeline canvas draws. The live
    refresh timer compares it against the last pushed state, so edits made
    outside this page's handlers (e.g. through the REST API by an AI client)
    are noticed and redrawn — while internal pushes update it themselves and
    never trigger a redundant reload."""
    return json.dumps([tracks_payload(plan), statuses_payload(plan),
                       thumbs_payload(plan), segment_audio_payload(plan)],
                      sort_keys=True)


def clip_url(seg: Segment) -> str | None:
    """URL of a segment's rendered/uploaded clip, or None when it has none yet.
    Clips are content-addressed (<sha256>.mp4); fall back to the legacy
    segment-id name for takes rendered before that scheme."""
    if seg.status == 'done' and seg.output_path:
        name = Path(seg.output_path).name or f'{seg.id}.mp4'
        return f'/api/projects/clips/{name}'
    return None


# Clip durations probed with ffprobe, keyed by path. Clips are content-addressed
# (immutable files), so a probe result stays valid for the process lifetime —
# this keeps the Segment tab's offset slider from re-probing on every selection.
_clip_duration_cache: dict[str, float] = {}


def clip_duration(seg: Segment) -> float | None:
    """The selected segment's current clip length in seconds (ffprobe, cached),
    or None when it has no clip or the file can't be probed."""
    if not seg.output_path:
        return None
    key = str(seg.output_path)
    if key not in _clip_duration_cache:
        dur = probe_duration(key)
        if dur is None:
            return None
        _clip_duration_cache[key] = dur
    return _clip_duration_cache[key]


def clamp_duration_to_clip(seg: Segment, duration: float) -> float:
    """Cap a requested segment length at the clip content available to it — the
    clip's length minus where playback starts within it (the Edit tab's offset),
    in seconds. Returns ``duration`` unchanged when the segment has no clip or
    it can't be probed, so uncapped segments keep whatever they asked for."""
    clip_dur = clip_duration(seg)
    if clip_dur is None:
        return duration
    off = seg.clip_offset_frames / seg.fps if seg.fps else 0.0
    return min(duration, max(0.0, clip_dur - off))


def compositor_slots(plan: RenderPlan | None) -> list[dict]:
    """RenderPlan -> the compositor widget's slot payload, in screen order.

    Video tracks are positional (0 Main, 1 Left, 2 Right — see models.Track), so
    the slots run [Left, Main, Right]; a one-track project gets a single
    full-width Main slot. With mirror-right on, the right slot is a flipped copy
    of the left track's clips instead of an independent third track (the timeline
    hides that row for the same reason). The audio track never gets a slot — it
    contributes sound to the final export, not picture. Each segment carries its
    clip URL (null until rendered), render status and per-segment mirror flag so
    the widget can show placeholders and flip individual clips."""
    if not plan or not plan.video_tracks:
        return []

    def seg_list(track: Track) -> list[dict]:
        return [
            {'id': s.id, 'duration': round(s.duration_seconds, 3),
             'url': clip_url(s), 'status': s.status, 'mirror': bool(s.mirror),
             # Where playback starts within the clip file (the Edit tab's offset).
             # camelCase: NiceGUI passes prop keys through verbatim, and the
             # widget reads target.clipStart.
             'clipStart': round(s.clip_offset_frames / s.fps if s.fps else 0.0, 3)}
            for s in track.segments
        ]

    video = plan.video_tracks
    left = video[1] if len(video) >= 2 else None
    right = video[2] if len(video) >= 3 and not mirror_flag(plan) else None
    slots: list[dict] = []
    if left is not None:
        slots.append({'label': 'Left', 'mirror': False, 'segments': seg_list(left)})
    slots.append({'label': 'Main', 'mirror': False, 'segments': seg_list(video[0])})
    if mirror_flag(plan):
        # Flipped copy of the left track — same clips, CSS-mirrored by the widget.
        slots.append({'label': 'Mirror', 'mirror': True, 'segments': seg_list(left)})
    elif right is not None:
        slots.append({'label': 'Right', 'mirror': False, 'segments': seg_list(right)})
    return slots


def audio_payload(plan: RenderPlan | None) -> dict | None:
    """The compositor's soundtrack payload: the audio track's segments laid end
    to end from t=0 — the same layout contract a video slot uses — each with its
    clip URL and status. The widget plays them on a hidden <audio> element
    synced to the preview clock (works in both live and rendered-composite
    modes; the composite mp4 itself carries no sound). None when there's
    nothing to hear, so the widget stays silent and hides its mute button."""
    if not plan:
        return None
    track = plan.audio_track
    if track is None or not track.segments:
        return None
    return {
        'segments': [
            {'id': s.id, 'duration': round(s.duration_seconds, 3),
             'url': clip_url(s), 'status': s.status,
             # Where playback starts within the audio file (the Edit tab's
             # offset) — camelCase to match the widget's prop contract.
             'clipStart': round(s.clip_offset_frames / s.fps if s.fps else 0.0, 3)}
            for s in track.segments
        ],
    }


def rendered_composite_slots(plan: RenderPlan, key: str) -> list[dict]:
    """The compositor payload for the *rendered* composite: one full-width slot
    playing the assembled mp4 (renders/composite.mp4) as a single segment
    spanning the whole timeline. The widget's seek/boundary logic degenerates to
    a plain scrub of that file — same playhead contract as live slots."""
    name = 'composite.mp4'
    return [{
        'label': 'Composite', 'mirror': False,
        # ?v=<key> busts the browser cache when a re-render overwrites the
        # fixed filename with new content.
        'segments': [{'id': name, 'duration': round(plan.duration, 3),
                      'url': f'/api/projects/renders/{name}?v={key}',
                      'status': 'done'}],
    }]


def selection_target(ordered_ids: list[str], current_id: str | None, direction: int) -> str | None:
    """Which segment an arrow-key press should select.

    ``ordered_ids`` is the timeline's segments in order; ``current_id`` is the
    selected segment (or None when nothing is); ``direction`` is +1 for right /
    next and -1 for left / previous. Returns the id to select, or None when there
    is no valid target — an empty timeline, a selection that is no longer on the
    timeline, or already sitting at that boundary (so the selection stays put).

    With nothing selected yet, right jumps to the first segment and left to the
    last, so navigation works from any starting state."""
    n = len(ordered_ids)
    if n == 0:
        return None
    if current_id is None:
        return ordered_ids[0] if direction > 0 else ordered_ids[-1]
    try:
        i = ordered_ids.index(current_id)
    except ValueError:
        return None
    j = i + direction
    if not (0 <= j < n):
        return None
    return ordered_ids[j]


def track_target(visible_indices: list[int], current_track: int | None, direction: int) -> int | None:
    """Which plan track an up/down arrow press should select.

    ``visible_indices`` lists the shown tracks' *plan* indices in display order
    (hidden rows are skipped); ``current_track`` is the selected track or None;
    ``direction`` is +1 for down / next and -1 for up / previous. Returns a plan
    track index, or None when there is nowhere to go — no visible tracks, or
    already at that boundary (so the selection stays put).

    With nothing selected yet, down jumps to the first visible track and up to
    the last, mirroring ``selection_target``'s from-anywhere behaviour."""
    if not visible_indices:
        return None
    if current_track is None or current_track not in visible_indices:
        return visible_indices[0] if direction > 0 else visible_indices[-1]
    i = visible_indices.index(current_track)
    j = i + direction
    if not (0 <= j < len(visible_indices)):
        return None
    return visible_indices[j]


def build_page() -> None:
    @ui.page('/')
    def index():
        # Reset the default body margins so 100vh truly fills the viewport
        # and the sections line up edge to edge.
        ui.add_head_html('<style>html,body{margin:0;padding:0}</style>')
        ui.add_css(
            """
            .q-page-container { height: 100vh; }
            .q-page { height: 100%; }
            .nicegui-content { height: 100%; padding: 0; gap: 0; }
            /* Keep the start/end frame uploaders compact — the file list is
               redundant since the thumbnail above each already shows the image. */
            .q-uploader__list { display: none; }
            /* Compact tab bars (Quasar's default 48px eats vertical space). */
            .q-tabs .q-tab { min-height: 32px; font-size: 13px; }
            /* Let each tab panel fill its flex-sized container so the inner
               columns can scroll instead of overflowing past the viewport. */
            .q-tab-panel { height: 100%; min-height: 0; }
            /* Highlight for the Load tab's uploaders while a clip dragged from
               the Media tab hovers over them (see segment_tab drop zones). */
            .media-drop-active { outline: 2px dashed #4dd0e1; outline-offset: -2px;
                                 border-radius: 6px; background: rgba(77, 208, 225, 0.08); }
            """
        )

        # Per-page working state: just the selection (track + optional segment),
        # plus a dedupe blob for the compositor payload. The segments themselves
        # live in the plan (storage.load_plan()).
        state = {
            'sel_track': None,  # selected track index, or None
            'sel_id': None,     # selected segment id on that track, or None
            'comp_blob': None,  # last slots+audio payload sent to the compositor (JSON)
            # Rendered-composite preview bookkeeping (see schedule_composite_render):
            # comp_wait is the pending {'key', 'since'} debounce timer,
            # comp_rendering guards against overlapping ffmpeg jobs, and
            # comp_retry_after backs off failures so a bad clip can't spin.
            'comp_wait': None,
            'comp_rendering': False,
            'comp_progress': None,   # 0.0–1.0 completion of the running render job
            'comp_retry_after': 0.0,
            # Final-export progress (see concat_final / refresh_export_dialog):
            # export_active keeps the modal open while the ffmpeg job runs, and
            # export_progress carries its 0.0–1.0 fraction from the worker thread.
            'export_active': False,
            'export_progress': None,
            'badge_text': None,  # last mode badge text pushed (dedupe)
            'snap_beats': False,     # beat snapping for edge-resize (toolbar toggle)
            'beats': None,           # beats currently on the ruler ({bpm, beats} | None)
            'energy': None,          # energy banding on the ruler strip ({sections} | None)
            'structure': None,       # structural section boundaries ({boundaries} | None)
            # Fingerprints of what's been pushed to the widgets (see layout_key
            # and push_beats): the live refresh timer compares them against the
            # current state so edits made outside this page — through the REST
            # API, e.g. by an AI client — show up without any handler wiring.
            'layout_blob': None,
            'beats_blob': None,
        }

        def is_open() -> bool:
            return active_folder() is not None

        # One full-viewport flex column: header (fixed) / top (form + preview,
        # flex-grow) / timeline toolbar + timeline (fixed at the bottom).
        with ui.column().classes('w-full').style(
            'height: 100vh; overflow: hidden; background:#1a1a1e'
        ):

            # ---- header --------------------------------------------------
            with ui.row().classes('items-center w-full').style(
                'height: 56px; padding: 0 16px; background:#232328; flex-shrink: 0; gap: 8px'
            ):
                ui.label('Keyframe Timeline').classes('text-subtitle2')
                folder_label = ui.label('No project open').classes('text-caption text-grey')
                ui.space()
                ui.button('Open Project', icon='folder_open', on_click=lambda: open_project()).props('outline')
                ui.button('Save', icon='save', on_click=lambda: do_save())
                ui.button('Render', icon='movie', on_click=lambda: concat_final())

            # ---- top: editor form (left) + preview window (right) --------
            with ui.row().classes('w-full no-wrap').style(
                'flex: 1 1 auto; min-height: 0; overflow: hidden'
            ):
                # top-left: editor — "Segment" edits the selected segment (the
                # unit of work: duration, prompt, start/end frames, render);
                # "Project" holds project-wide settings such as resolution. The
                # Segment tab only shows while a segment is selected.
                with ui.column().classes('w-full no-wrap').style(
                    'flex: 1 1 0; min-width: 0; border-right: 1px solid #34343c; background:#232328'
                ):
                    with ui.tabs().classes('w-full') as left_tabs:
                        segment_tab = ui.tab('Segment')
                        project_tab = ui.tab('Project')

                    no_selection_label = ui.label(
                        'Click a video segment in the timeline.'
                    ).classes('text-caption text-grey w-full').style('padding: 8px 10px')

                    with ui.tab_panels(left_tabs, value=project_tab).style(
                        'flex: 1 1 auto; min-height: 0'
                    ).classes('w-full'):
                        with ui.tab_panel(segment_tab).style('padding: 0px'):
                            segment_widget = SegmentTab(
                                on_prompt_change=lambda value: on_seg_prompt_change(value),
                                on_duration_change=lambda value: on_seg_duration_change(value),
                                on_frame_upload=lambda which, e: handle_frame_upload(which, e),
                                on_clip_upload=lambda e: handle_clip_upload(e),
                                on_remove_frame=lambda which: remove_frame(which),
                                on_copy_prev_end=lambda: copy_prev_end_frame(),
                                on_copy_start_to_end=lambda: copy_start_to_end_frame(),
                                on_generate=lambda: generate_selected_segment(),
                                on_history_select=lambda path: on_history_select(path),
                                on_media_drop=lambda: handle_media_drop(),
                                on_remove_clip=lambda: remove_selected_clip(),
                                on_mirror_toggle=lambda value: handle_segment_mirror(value),
                                on_analyze_beats=lambda: analyze_project_beats(),
                                on_expand_clip=lambda: expand_selected_clip(),
                                on_clip_offset_change=lambda value: handle_clip_offset(value),
                                on_mute_toggle=lambda value: handle_segment_mute(value),
                            )

                        with ui.tab_panel(project_tab):
                            project_widget = ProjectTab(
                                options=list(RESOLUTIONS),
                                default_value=DEFAULT_RESOLUTION_LABEL,
                                track_options=dict(TRACK_OPTIONS),
                                on_resolution_change=lambda value: on_resolution_change(value),
                                on_track_count_change=lambda count: on_track_count_change(count),
                                on_mirror_toggle=lambda value: handle_mirror_toggle(value),
                                on_audio_toggle=lambda value: handle_audio_toggle(value),
                                on_keep_clip_audio_change=lambda value: handle_keep_clip_audio(value),
                            )

                # top-right: tabbed panel — Preview / Render Queue / Media.
                with ui.column().classes('w-full no-wrap').style(
                    'flex: 1 1 0; min-width: 0; border-right: 1px solid #34343c; background:#232328; height: 100%; overflow: hidden'
                ):
                    with ui.tabs().classes('w-full') as preview_tabs:
                        preview_tab = ui.tab('Preview')
                        queue_tab = ui.tab('Render Queue')
                        media_tab = ui.tab('Media')

                    with ui.tab_panels(preview_tabs, value=preview_tab).style(
                        'flex: 1 1 auto; min-height: 0;'
                    ).classes('w-full'):
                        with ui.tab_panel(preview_tab).style('position: relative'):
                            # Small mode badge over the preview's corner: which of
                            # the three preview modes is showing — live slots, a
                            # render in flight, or the rendered composite.
                            comp_badge = ui.label('').classes('text-caption text-grey').style(
                                'position:absolute; bottom:10px; right:12px; z-index:5;'
                                'background:rgba(26,26,30,0.78); padding:1px 8px;'
                                'border-radius:8px; pointer-events:none'
                            )
                            # Sized like the timeline widget: the panel is a
                            # flex box, so the component fills it explicitly.
                            compositor = Compositor().style(
                                'width: 100%; height: 100%; min-width: 0;')
                        with ui.tab_panel(queue_tab):
                            queue_widget = RenderQueueTab()
                        with ui.tab_panel(media_tab):
                            media_widget = MediaTab()

            # ---- timeline toolbar ----------------------------------------
            with ui.row().classes('items-center w-full no-wrap').style(
                'height: 44px; padding: 0 16px; background:#232328; flex-shrink: 0; gap: 8px; '
                'border-top: 1px solid #34343c'
            ):
                ui.button(
                    'Duplicate', icon='content_copy',
                    on_click=lambda: duplicate_selected_segment(),
                ).props('dense outlined dark')
                # Insert a fresh segment before the selected one, or at the end
                # of the timeline when nothing is selected.
                ui.button(
                    'Insert', icon='add',
                    on_click=lambda: insert_segment(),
                ).props('dense outlined dark')
                ui.button(
                    'Delete', icon='delete',
                    on_click=lambda: delete_selected_segment(),
                ).props('dense outlined dark')
                # Fill the selected track's empty tail — from its last segment up
                # to the end of the audio track — with new segments.
                ui.button(
                    'Fill', icon='auto_awesome',
                    on_click=lambda: fill_selected_track(),
                ).props('dense outlined dark')
                # Beat snapping: while on, dragging a segment's right edge locks
                # it to the nearest beat (needs beats analyzed — see push_beats).
                snap_beats_btn = ui.button(
                    'Snap to Beat', icon='music_note',
                    on_click=lambda: toggle_snap_to_beat(),
                ).props('dense outlined dark')
                ui.space()
                total_label = ui.label('Total 0.0s').classes('text-caption text-grey')

            # ---- bottom: the timeline widget -----------------------------
            # Height fits however many track rows are visible (see
            # timeline.timeline_height); starts at one row and push_timeline
            # re-applies this style with the right height as tracks change.
            with ui.column().classes('w-full').style(
                f'height: {timeline_height(1)}px; flex-shrink: 0; overflow: hidden; '
                'border-top: 1px solid #34343c; background:#1a1a1e'
            ) as timeline_box:
                timeline = Timeline().style('width: 100%; height: 100%; min-width: 0;')

        def set_timeline_box_height(plan: RenderPlan) -> None:
            """Size the timeline container to fit its visible track rows exactly."""
            n = max(1, len(visible_track_indices(plan)))
            timeline_box.style(
                f'height: {timeline_height(n)}px; flex-shrink: 0; overflow: hidden; '
                'border-top: 1px solid #34343c; background:#1a1a1e'
            )

        def push_beats(beats) -> None:
            """Push beat markers to the timeline ruler and remember them — the
            Snap to Beat toggle uses this for its hint, and Insert uses the beat
            times to size new segments (4 beats when snapping is on). The energy
            banding and structural boundaries that ride along with the analysis
            (``beats['energy']`` / ``beats['structure']``, if present) go to the
            ruler's strip and the section-divider lines at the same time."""
            state['beats'] = beats if (beats and beats.get('beats')) else None
            # A manually chosen onset (bar 1) travels with the project file, so
            # it survives cache invalidation — re-analyzing after an audio edit
            # writes no onset of its own. The cached result may carry one too;
            # the plan's choice wins when both exist.
            if state['beats']:
                idx = load_plan().beat_onset if is_open() else None
                if idx is not None and 0 <= idx < len(state['beats']['beats']):
                    state['beats'] = {**state['beats'], 'onset': int(idx)}
            timeline.set_beats(state['beats'])
            energy = beats.get('energy') if beats else None
            state['energy'] = energy if (energy and energy.get('sections')) else None
            timeline.set_energy(state['energy'])
            structure = beats.get('structure') if beats else None
            # Manually dragged section-change lines (stored in the project file)
            # take precedence over the analysis result — same rule as beat_onset,
            # so tweaks survive a re-analysis after an audio edit.
            manual_bounds = load_plan().section_boundaries if is_open() else None
            if manual_bounds:
                structure = {'boundaries': [round(float(b), 3) for b in manual_bounds]}
            state['structure'] = (structure
                                  if (structure and structure.get('boundaries')) else None)
            timeline.set_structure(state['structure'])
            # Record what was pushed so the live refresh timer can tell whether
            # the analysis cache changed underneath us (e.g. an API-triggered
            # re-analysis) without pushing the same result twice.
            state['beats_blob'] = json.dumps(beats, sort_keys=True) if beats else None

        def _analysis_summary(result: dict, verb: str) -> str:
            """One-line summary of an analysis result for the notify toast."""
            parts = []
            if result.get('beats'):
                bpm = result.get('bpm')
                parts.append(f'{len(result["beats"])} beats'
                             + (f' at {bpm:.0f} BPM' if bpm else ''))
            sections = (result.get('energy') or {}).get('sections') or []
            if sections:
                parts.append(f'{len(sections)} energy sections')
            bounds = (result.get('structure') or {}).get('boundaries') or []
            if bounds:
                parts.append(f'{len(bounds)} section changes')
            return f'Audio analysis {verb}: ' + ', '.join(parts) + '.'

        def set_snap_ui(on: bool) -> None:
            """Apply the Snap to Beat state to the timeline widget and toolbar
            button. No persistence here — callers decide whether to save it."""
            state['snap_beats'] = on
            timeline.set_snap_to_beat(on)
            # props() merges rather than replaces, so each branch must remove
            # the other state's keys — otherwise cyan/unelevated would stick
            # around after toggling off and the button would look stuck on.
            if on:
                snap_beats_btn.props('dense unelevated dark color=cyan',
                                     remove='outlined')
            else:
                snap_beats_btn.props('dense outlined dark color=primary',
                                     remove='unelevated')

        def toggle_snap_to_beat() -> None:
            """Flip beat snapping for edge-resize (timeline toolbar button)."""
            on = not state['snap_beats']
            set_snap_ui(on)
            # The preference travels with the project file, so reopening it
            # restores the toggle.
            if is_open():
                plan = load_plan()
                plan.snap_to_beats = on
                save_plan(plan)
            if on and not state['beats']:
                ui.notify('No beats yet — analyze the audio track first '
                          '(select an audio segment → Load tab).', type='info')

        def on_beat_onset(e) -> None:
            """Cmd/Option-click on a beat tick marks that detected beat as the
            onset (bar 1). librosa's first detection isn't always the true
            downbeat — picking it re-phases the ruler's every-4th-beat estimate.
            The choice is stored in the project file (``beat_onset``) so
            reopening the project restores it, even after an audio edit forces
            a fresh analysis."""
            beats = state.get('beats')
            if not beats:
                return
            idx = int(e.args.get('index', 0))
            beats['onset'] = idx
            timeline.set_beats(beats)  # echo back so the prop stays in step
            # Persist in two places: the analysis cache (fast path when nothing
            # about the audio changed) and the project file itself, which is what
            # actually survives re-analysis after an audio edit.
            base = active_folder()
            if base is not None:
                save_beat_onset(base, idx)
            if is_open():
                plan = load_plan()
                plan.beat_onset = idx
                save_plan(plan)
            ui.notify(f'Onset set to beat {idx + 1} of {len(beats["beats"])}.',
                      type='positive')

        def on_boundary_move(e) -> None:
            """A dashed section-change line was dragged to a new time. The list is
            re-sorted (lines can cross), pushed back to the widget, and persisted
            in two places — mirroring ``on_beat_onset``: the analysis cache (fast
            path when nothing about the audio changed) and the project file, which
            is what actually survives re-analysis after an audio edit."""
            idx = int(e.args.get('index', -1))
            t = float(e.args.get('t', 0.0))
            st = state.get('structure')
            if not st or idx < 0 or idx >= len(st['boundaries']):
                return  # stale index — the boundary list changed mid-drag
            bounds = sorted(round(max(0.0, b), 3) for b in st['boundaries'])
            bounds[idx] = round(max(0.0, t), 3)
            bounds.sort()
            new_struct = {'boundaries': bounds}
            state['structure'] = new_struct
            timeline.set_structure(new_struct)  # echo back so the prop stays in step
            base = active_folder()
            if base is not None:
                save_structure_boundaries(base, bounds)
            if is_open():
                plan = load_plan()
                plan.section_boundaries = bounds
                save_plan(plan)

        # ------------------------------------------------------------------
        # State helpers
        # ------------------------------------------------------------------
        def find_segment(seg_id: str | None) -> Segment | None:
            if not is_open() or not seg_id:
                return None
            return load_plan().find(seg_id)

        def current_segment() -> Segment | None:
            return find_segment(state['sel_id'])

        def neighbor(seg: Segment, offset: int) -> Segment | None:
            """The segment ``offset`` slots away from ``seg`` *on its own track*
            (-1 previous, +1 next)."""
            if not is_open():
                return None
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            if t_idx is None:
                return None
            track = plan.tracks[t_idx]
            i = track.index_of(seg.id)
            j = i + offset
            return track.segments[j] if 0 <= j < len(track.segments) else None

        def range_text_for(seg: Segment) -> str:
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            if t_idx is None:
                return ''
            span = plan.tracks[t_idx].span_of(seg.id)
            if span is None:
                return ''
            return f'{span[0]:.1f}s → {span[1]:.1f}s · {seg.duration_seconds:.1f}s'

        def push_compositor(plan: RenderPlan | None) -> None:
            """Send the compositor its slot + soundtrack payloads — skipped when
            nothing in them changed, so it is cheap enough to call from every
            refresh path.

            Prefers the rendered composite when a fresh one exists for this plan
            (the fixed-name mp4 in renders/ whose sidecar records this plan's
            content key); otherwise falls back to live per-track slots. The corner
            badge names whichever mode shows."""
            if plan is not None and is_open():
                key = composite_key(plan)
                if key is not None and composite_is_fresh(key):
                    slots = rendered_composite_slots(plan, key)
                    mode = 'rendered'
                else:
                    slots = compositor_slots(plan)
                    mode = ('rendering'
                            if state['comp_rendering'] or state['comp_wait']
                            else 'live')
            else:
                slots = compositor_slots(plan)
                mode = 'live'
            # The soundtrack rides along with the slots in one change check —
            # audio edits (assign, resize, remove track) refresh it too. The
            # project frame's dimensions ride along as well: they set the
            # preview area's aspect ratio so live slots crop like the render.
            audio = audio_payload(plan)
            frame = ([plan.width, plan.height]
                     if plan is not None and is_open() else None)
            blob = json.dumps([slots, audio, frame], sort_keys=True)
            if blob != state['comp_blob']:
                state['comp_blob'] = blob
                compositor.set_slots(slots)
                compositor.set_audio(audio)
                compositor.set_frame(*(frame or (None, None)))
            # While rendering, the badge shows live progress (the render job
            # reports a 0–1 fraction; None until its first report lands).
            if mode == 'rendering' and state['comp_progress'] is not None:
                pct = round(state['comp_progress'] * 100)
                badge = f'Rendering… {pct}%'
            else:
                badge = {'live': 'Live', 'rendering': 'Rendering…',
                         'rendered': 'Rendered'}[mode]
            if badge != state['badge_text']:
                state['badge_text'] = badge
                comp_badge.text = badge

        def schedule_composite_render(plan: RenderPlan | None) -> None:
            """Debounced auto-render of the composited preview.

            Called from the live-refresh timer: once the plan has carried a
            renderable content key for ~COMPOSITE_DEBOUNCE_S without changing, an
            ffmpeg job is spawned in the background (live slots keep showing until
            its mp4 lands). Any edit changes the key and restarts the settle
            timer; failures back off so a bad clip can't spin ffmpeg."""
            if not is_open() or state['comp_rendering']:
                return
            key = composite_key(plan) if plan is not None else None
            if key is None or composite_is_fresh(key):
                state['comp_wait'] = None
                return
            now = time.monotonic()
            wait = state['comp_wait']
            if wait is None or wait['key'] != key:
                # First sighting, or the plan changed — restart the settle timer.
                state['comp_wait'] = {'key': key, 'since': now}
                return
            if (now - wait['since'] < COMPOSITE_DEBOUNCE_S
                    or now < state['comp_retry_after']):
                return
            state['comp_wait'] = None
            # Snapshot plan + folder: the job runs on a worker thread while edits
            # keep mutating the shared plan, and switching projects must not
            # redirect its output.
            asyncio.create_task(
                _render_composite_job(plan.model_copy(deep=True), active_folder()))

        async def _render_composite_job(plan: RenderPlan, base: Path | None) -> None:
            """Run one composite render off the event loop; failures are logged
            (the live preview keeps working) and retried after a backoff. The
            render reports its completion fraction as it goes — push_compositor
            picks it up on the next refresh tick and shows it in the badge."""
            state['comp_rendering'] = True
            state['comp_progress'] = None

            def _report(fraction: float) -> None:
                # Called from the worker thread; a plain dict write is enough —
                # push_compositor reads it on the event loop's refresh tick.
                state['comp_progress'] = fraction

            try:
                # on_progress must stay a keyword argument: positionally it would
                # land in render_composite's ``scale`` parameter.
                await run.io_bound(render_composite, plan, base,
                                   on_progress=_report)
            except Exception as exc:  # noqa: BLE001 — one bad composite must not break the page
                print(f'composite preview render failed: {exc}')
                state['comp_retry_after'] = time.monotonic() + COMPOSITE_RETRY_AFTER_S
            finally:
                state['comp_rendering'] = False
                state['comp_progress'] = None

        def push_timeline(plan: RenderPlan) -> None:
            """Python-initiated change: send the whole layout to the widget."""
            state['layout_blob'] = layout_key(plan)
            timeline.load(
                tracks_payload(plan),
                statuses=statuses_payload(plan),
                prompts=prompts_payload(plan),
                thumbs=thumbs_payload(plan),
                audio=segment_audio_payload(plan),
            )
            set_timeline_box_height(plan)
            total_label.text = f'Total {plan.duration:.1f}s'
            push_compositor(plan)

        # ------------------------------------------------------------------
        # Selection -> sidebar
        # ------------------------------------------------------------------
        def select(track_idx: int | None, seg_id: str | None = None) -> None:
            """Select a track (and optionally a segment on it). ``track_idx=None``
            clears the selection entirely. Selecting a real segment also moves
            the playhead to its start, so the preview shows what's selected."""
            state['sel_track'] = track_idx
            state['sel_id'] = seg_id if track_idx is not None else None
            timeline.select(track_idx, seg_id)
            show_selection()
            if track_idx is not None and seg_id is not None:
                plan = load_plan()
                span = plan.tracks[track_idx].span_of(seg_id) if \
                    0 <= track_idx < len(plan.tracks) else None
                if span is not None:
                    compositor.seek(span[0])
                    timeline.set_cursor(span[0])

        def show_selection() -> None:
            seg = find_segment(state['sel_id'])

            if seg is None:
                # Nothing (valid) selected — hide the Segment tab, fall back to
                # the Project tab, and show the hint. A stale segment id clears
                # the whole selection; a track-only selection keeps its highlight.
                if state['sel_id'] is not None:
                    select(None)
                    return  # select() re-enters this branch with sel_id=None
                segment_tab.visible = False
                left_tabs.set_value(project_tab)
                segment_widget.hide()
                no_selection_label.visible = True
                return

            segment_tab.visible = True
            left_tabs.set_value(segment_tab)
            no_selection_label.visible = False

            prev_seg = neighbor(seg, -1)
            # Offer earlier takes of this segment (newest first).
            history_opts = {
                p: ('Previous render' if i == 0 else f'Earlier render {i + 1}')
                for i, p in enumerate(seg.history or [])
            }
            err = f' — {seg.error}' if seg.error else ''
            # The segment's track kind: audio segments hide the Generate tab and
            # mirror switch (see SegmentTab.set_segment).
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            track_kind = plan.tracks[t_idx].kind if t_idx is not None else 'video'
            # Edit tab's clip offset: how far into the clip playback may start.
            # A shorter clip (swap) or a longer segment can leave the stored
            # offset past what fits — clamp it so the slider and renders agree.
            clip_dur = clip_duration(seg)
            max_offset = (max(0.0, clip_dur - seg.duration_seconds)
                          if clip_dur is not None else 0.0)
            current_off = seg.clip_offset_frames / seg.fps if seg.fps else 0.0
            if set_clip_offset(seg, current_off, clip_dur):
                save_plan(plan)
            segment_widget.set_segment({
                'range_text': range_text_for(seg),
                'duration': seg.duration_seconds,
                'fps': seg.fps,
                'kind': track_kind,
                'prompt': seg.prompt or '',
                'start_image_url': _image_url(_image_name(seg.start_image_path)),
                'end_image_url': _image_url(_image_name(seg.end_image_path)),
                # Load tab: preview of the segment's current clip, if it has one.
                'clip_url': clip_url(seg),
                'mirror': bool(seg.mirror),
                # Edit tab: whether this segment's clip sound is muted.
                'muted': bool(seg.muted),
                # Edit tab: where playback starts within the clip + how far it
                # can slide (0/None hides the slider — no clip or no room).
                'clip_offset': seg.clip_offset_frames / seg.fps if seg.fps else 0.0,
                'clip_max_offset': max_offset,
                'status_text': f'Status: {seg.status}{err}',
                'generate_busy': seg.status in ('queued', 'rendering'),
                'history_options': history_opts,
                # Corner copy buttons only make sense when there is something to
                # copy (the previous segment's end frame for start, this segment's
                # own start frame for end).
                'show_start_copy': bool(prev_seg and prev_seg.end_image_path),
                'show_end_copy': bool(seg.start_image_path),
            })
            timeline.set_segment_status(seg.id, seg.status)
            # Clip swaps (upload / history pick) land here — refresh the block's
            # thumbnail so it shows what the segment now points at.
            timeline.set_segment_thumb(seg.id, clip_url(seg))
            # ...and its speaker icon (a swapped-in clip may carry sound or not).
            timeline.set_segment_audio_for(
                seg.id, segment_audio_info(seg, bool(plan.keep_clip_audio)))

        def refresh_status(seg_id: str) -> None:
            """Mirror a segment's render status onto its canvas block and, if it's the
            selected segment, the sidebar label + Generate button state."""
            seg = find_segment(seg_id)
            status = seg.status if seg else 'empty'
            timeline.set_segment_status(seg_id, status)
            # A finished render (or a re-render with new content) changes the clip
            # URL — keep the block's thumbnail in step. Cheap no-op otherwise:
            # the widget caches videos by URL and only repaints on real change.
            timeline.set_segment_thumb(seg_id, clip_url(seg) if seg else None)
            # A finished render may bring sound with it — keep the speaker icon in step.
            keep = load_plan().keep_clip_audio if is_open() else False
            timeline.set_segment_audio_for(
                seg_id, segment_audio_info(seg, bool(keep)) if seg else None)
            if state['sel_id'] == seg_id:
                segment_widget.update_generate_button(status in ('queued', 'rendering'))
                err = f' — {seg.error}' if seg and seg.error else ''
                segment_widget.set_status_text(f'Status: {status}{err}')

        def refresh_queue_panel() -> None:
            """Rebuild the Render Queue tab from render_queue.pending(). The widget
            only touches the DOM when the list actually changed."""
            items = []
            plan = load_plan() if is_open() else None
            for seg_id in render_queue.pending():
                seg = plan.find(seg_id) if plan else None
                status = seg.status if seg else 'queued'
                t_idx = plan.track_index_of(seg_id) if plan else None
                span = (plan.tracks[t_idx].span_of(seg_id)
                        if plan and t_idx is not None else None)
                label = f'{seg_id}  ({span[0]:.1f}s – {span[1]:.1f}s)' if span else seg_id
                items.append((label, status))
            queue_widget.set_items(items)

        def _media_usage_counts(plan: RenderPlan) -> tuple[dict[str, int], dict[str, int]]:
            """How many distinct segments reference each image / clip file."""
            images: dict[str, int] = {}
            clips: dict[str, int] = {}
            for seg in all_segments(plan):
                img_names = {Path(p).name for p in (seg.start_image_path, seg.end_image_path) if p}
                for name in img_names:
                    images[name] = images.get(name, 0) + 1
                clip_names = set()
                if seg.output_path:
                    clip_names.add(Path(seg.output_path).name)
                for take in seg.history or []:
                    clip_names.add(Path(take).name)
                for name in clip_names:
                    clips[name] = clips.get(name, 0) + 1
            return images, clips

        def refresh_media_panel() -> None:
            """Rebuild the Media tab from the project's images/ and clips/ folders."""
            if not is_open():
                media_widget.set_items([])
                return
            folder = active_folder()
            image_counts, clip_counts = _media_usage_counts(load_plan())
            # Only real media files — skips macOS .DS_Store and other junk.
            image_exts = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}

            items = [
                {'kind': 'image', 'name': p.name,
                 'url': f'/api/projects/images/{p.name}', 'uses': image_counts.get(p.name, 0)}
                for p in sorted((folder / 'images').glob('*'))
                if p.is_file() and p.suffix.lower() in image_exts
            ] + [
                {'kind': kind, 'name': p.name,
                 'url': f'/api/projects/clips/{p.name}', 'uses': clip_counts.get(p.name, 0)}
                for p in sorted((folder / 'clips').glob('*'))
                if p.is_file() and (kind := _clip_kind(p)) is not None
            ]
            media_widget.set_items(items)

        # ------------------------------------------------------------------
        # Widget events — each carries the track index it happened on.
        # ------------------------------------------------------------------
        def on_select(e) -> None:
            select(int(e.args['track']), e.args['id'])

        def on_resize(e) -> None:
            """An edge drag settled: the segment got a new duration, later ones
            *on its track* ripple. With beat snapping on and beats loaded, each
            later segment also keeps the number of beats it spanned — its end is
            re-locked to the beat that many intervals after its new start."""
            if not is_open():
                return
            plan = load_plan()
            seg_id = e.args['id']
            duration = float(e.args['duration'])
            # Cap at the clip's remaining content (length − start offset), like
            # the widget does mid-drag: frame quantization or beat snapping could
            # otherwise settle a hair past what the clip can actually play.
            seg = plan.find(seg_id)
            if seg is not None:
                duration = clamp_duration_to_clip(seg, duration)
            if state['snap_beats'] and state.get('beats'):
                changed = resnap_after_resize(plan, seg_id, duration,
                                              state['beats']['beats'])
            else:
                changed = resize_segment(plan, seg_id, duration)
            if not changed:
                return
            save_plan(plan)
            timeline.sync_tracks(tracks_payload(plan))  # keep the prop in sync, no echo
            set_timeline_box_height(plan)
            total_label.text = f'Total {plan.duration:.1f}s'
            show_selection()  # the selected segment's range may have shifted

        def on_reorder(e) -> None:
            """A segment was drag-reordered — within its track, or across tracks
            when the drop landed on another row (e.args carries the destination
            track/slot plus the source track and slot). Ids are stable, so
            queued/rendering jobs are unaffected."""
            if not is_open():
                return
            plan = load_plan()
            t_idx = int(e.args['track'])          # destination track
            from_idx = int(e.args['from'])        # slot on the source track
            to_idx = int(e.args['to'])            # slot on the destination track
            src_idx = int(e.args.get('src_track', t_idx))
            if not (0 <= src_idx < len(plan.tracks) and 0 <= t_idx < len(plan.tracks)):
                return
            src_segments = plan.tracks[src_idx].segments
            if not (0 <= from_idx < len(src_segments)):
                return  # stale slot — the source track changed mid-drag
            seg_id = src_segments[from_idx].id
            if src_idx != t_idx:
                moved = move_segment_across_tracks(plan, src_idx, seg_id, t_idx, to_idx)
            else:
                moved = move_segment(plan, t_idx, from_idx, to_idx)
            if not moved:
                return
            # Beat snapping: with the toggle on and beats loaded, re-lock the
            # boundaries so the moved segment (and everything it shifted) lands
            # back on the music in its new position. On a same-track move that's
            # one track from the first affected slot; across tracks both rows are
            # re-snapped — the destination from the insertion slot, the source
            # from where the gap closed. Slots before those keep their durations.
            if state['snap_beats'] and state.get('beats'):
                beats = state['beats']['beats']
                if t_idx != src_idx:
                    snap_track_to_beats(plan, src_idx, beats, start_idx=from_idx)
                    snap_track_to_beats(plan, t_idx, beats, start_idx=to_idx)
                else:
                    snap_track_to_beats(plan, t_idx, beats,
                                        start_idx=min(from_idx, to_idx))
            save_plan(plan)
            push_timeline(plan)
            select(t_idx, plan.tracks[t_idx].segments[to_idx].id)

        def on_seek(e) -> None:
            """Ruler scrub: move the preview playhead. The selection stays put —
            with concurrent tracks there isn't a single segment 'under' the
            cursor, and scrubbing shouldn't steal focus from what's edited."""
            compositor.seek(float(e.args['t']))

        async def extract_audio_from(src: Path) -> str | None:
            """Strip a video file's picture track and store just the sound as a
            new audio clip in clips/ (content-addressed, so extracting the same
            video twice reuses one file). Returns the stored path, or None when
            ffmpeg finds no usable audio stream — that failure is notified here."""
            try:
                return str(await run.io_bound(extract_audio_clip, src))
            except (subprocess.CalledProcessError, FileNotFoundError):
                ui.notify('Couldn’t extract audio from that video.', type='negative')
                return None

        async def on_clip_drop(e) -> None:
            """A clip dragged from the Media tab onto a timeline block: point that
            segment at the already-stored file (no re-upload; the previous take
            moves to history like any other assignment), then select it so the
            sidebar, thumbnail and preview all follow. A video dropped on an
            audio segment has its sound extracted into a new audio clip first."""
            if not is_open():
                ui.notify('Open a project folder before adding clips.', type='warning')
                return
            args = e.args or {}
            seg = find_segment(args.get('id'))
            if seg is None:
                return  # stale id — the segment went away mid-drag
            name = Path(str(args.get('name', ''))).name  # basename only — no traversal
            clip_path = active_folder() / 'clips' / name
            if not name or not clip_path.is_file():
                ui.notify('That clip is no longer in the project.', type='negative')
                return
            # Kind rules: an audio clip can't stand in for picture, but a video
            # dropped on an audio segment is fine — its sound gets extracted and
            # stored as an audio clip instead.
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            track_kind = plan.tracks[t_idx].kind if t_idx is not None else None
            clip_kind = _clip_kind(clip_path)
            if track_kind != clip_kind and \
                    not (track_kind == 'audio' and clip_kind == 'video'):
                ui.notify('That clip type doesn’t match this segment’s track.',
                          type='warning')
                return
            # A queued/in-flight render would overwrite the assignment when it lands.
            if seg.status in ('queued', 'rendering'):
                ui.notify('Wait for this segment to finish rendering first.', type='warning')
                return
            stripped = False
            if track_kind == 'audio' and clip_kind == 'video':
                converted = await extract_audio_from(clip_path)
                if converted is None:
                    return  # no audio stream — already notified
                clip_path = Path(converted)
                stripped = True
            assign_clip(seg, str(clip_path))
            save_plan(load_plan())
            push_compositor(load_plan())  # the reused clip shows in the preview at once
            select(int(args.get('track', 0)), seg.id)
            ui.notify('Audio extracted from that video.' if stripped
                      else "Reused as this segment's clip.", type='positive')

        async def on_file_drop(e) -> None:
            """Files dropped from Finder onto the timeline: the client already
            uploaded them via /api/projects/files and stored them content-addressed
            in clips/. Where they land depends on the drop point:

            - **On a segment** — the first file goes to that segment, each
              following file to the next segment to its right on that track;
              files beyond the track's end get fresh segments appended there.
            - **On a slot boundary between two segments** (``slot`` set) — every
              file becomes a brand-new segment inserted at that point, pushing
              the existing ones right.
            - **Past the track's last segment** (id is null) — one fresh segment
              per file appended at the end.

            New segments span 4 beats ending on a beat when snap-to-beat is on
            and beats are loaded (same rule as Insert/Fill); after an insertion
            between existing segments, the track's boundaries from that point on
            are re-locked to beats so the shifted ones stay on the music. Kind
            rules match on_clip_drop (video → audio segment extracts sound;
            audio can't stand in for picture); a file whose target is skipped
            leaves that slot untouched."""
            if not is_open():
                ui.notify('Open a project folder before adding clips.', type='warning')
                return
            args = e.args or {}
            names = [Path(str(n)).name for n in (args.get('names') or [])]
            if not names and args.get('name'):  # single-file fallback
                names = [Path(str(args['name'])).name]
            if not names:
                ui.notify('No readable files in that drop.', type='warning')
                return
            plan = load_plan()
            insert_at = args.get('slot')
            slot: int | None = None
            if insert_at is not None:
                # Insertion mode — the drop landed on a boundary between two
                # segments; every file becomes a new segment there.
                t_idx = int(args.get('track', 0))
                if not (0 <= t_idx < len(plan.tracks)):
                    return
                track = plan.tracks[t_idx]
                insert_at = max(0, min(int(insert_at), len(track.segments)))
            elif args.get('id'):
                seg = find_segment(args['id'])
                if seg is None:
                    return  # stale id — the segment went away mid-drag
                t_idx = plan.track_index_of(seg.id)
                if t_idx is None:
                    return
                track = plan.tracks[t_idx]
                slot = track.index_of(seg.id)
                if slot is None:
                    return
            else:
                # Dropped in the empty tail past the track's last segment —
                # every file gets a brand-new segment appended at the end.
                t_idx = int(args.get('track', 0))
                if not (0 <= t_idx < len(plan.tracks)):
                    return
                track = plan.tracks[t_idx]
                slot = len(track.segments)
            # Beat-snapped length for new segments (Insert/Fill rule): with the
            # toggle on and beats loaded, each spans 4 beats ending on the
            # nearest detected beat from its start time.
            beats = (state['beats']['beats']
                     if (state['snap_beats'] and state.get('beats')) else None)

            # Validate every file first (still stored? kind matches?), extracting
            # a video's sound when it lands on the audio track — skipped files
            # never reach the timeline.
            valid: list[tuple[str, Path]] = []
            skipped: list[str] = []
            for name in names:
                clip_path = active_folder() / 'clips' / name
                if not name or not clip_path.is_file():
                    skipped.append(f'{name}: no longer in the project')
                    continue
                clip_kind = _clip_kind(clip_path)
                if track.kind != clip_kind and \
                        not (track.kind == 'audio' and clip_kind == 'video'):
                    skipped.append(f'{name}: type doesn’t match this track')
                    continue
                # Kind rules: an audio clip can't stand in for picture, but a video
                # dropped on the audio track is fine — its sound gets extracted and
                # stored as an audio clip instead. Done before picking targets so
                # a video without a usable stream doesn't leave an empty segment.
                if track.kind == 'audio' and clip_kind == 'video':
                    converted = await extract_audio_from(clip_path)
                    if converted is None:
                        skipped.append(f'{name}: no audio stream')
                        continue
                    clip_path = Path(converted)
                valid.append((name, clip_path))

            assigned = 0
            first_target: Segment | None = None
            if insert_at is not None and valid:
                # One new segment per file between the existing ones. Each starts
                # where its predecessor ends; with beats loaded each spans 4 beats
                # ending on a beat.
                durations = []
                start = sum(s.duration_seconds for s in track.segments[:insert_at])
                for _ in valid:
                    duration = DEFAULT_DURATION
                    if beats:
                        snapped = beat_snapped_duration(beats, start)
                        if snapped is not None:
                            duration = snapped
                    durations.append(duration)
                    start += duration
                created = insert_segments(plan, t_idx, insert_at, durations)
                for (_, clip_path), target in zip(valid, created):
                    assign_clip(target, str(clip_path))
                assigned = len(created)
                first_target = created[0] if created else None
                # The insertion pushed everything from ``insert_at`` right —
                # re-lock those boundaries to beats so they stay on the music.
                if assigned and beats:
                    snap_track_to_beats(plan, t_idx, beats, start_idx=insert_at)
            elif valid:
                for i, (name, clip_path) in enumerate(valid):
                    # Positional mapping: file i lands on the segment ``i`` slots
                    # to the right of the drop target; files beyond the track's end
                    # get fresh segments appended there.
                    if slot + i < len(track.segments):
                        target = track.segments[slot + i]
                        # A queued/in-flight render would overwrite the assignment
                        # when it lands.
                        if target.status in ('queued', 'rendering'):
                            skipped.append(f'{name}: {target.id} is still rendering')
                            continue
                    else:
                        duration = DEFAULT_DURATION
                        if beats:
                            start = sum(s.duration_seconds for s in track.segments)
                            snapped = beat_snapped_duration(beats, start)
                            if snapped is not None:
                                duration = snapped
                        target = add_segment(plan, t_idx, before_id=None,
                                             duration=duration)
                        if target is None:
                            break
                    assign_clip(target, str(clip_path))
                    assigned += 1
                    if first_target is None:
                        first_target = target

            if assigned == 0:
                for reason in skipped:
                    ui.notify(reason, type='warning')
                return
            save_plan(plan)
            push_timeline(load_plan())  # new segments may have been inserted/appended
            select(t_idx, (first_target or track.segments[slot]).id)
            if insert_at is not None:
                where = 'inserted between the existing segments.'
            elif not args.get('id'):
                where = 'appended at the end of the track.'
            else:
                where = 'starting at the dropped segment.'
            ui.notify(
                f'Assigned {assigned} {"clip" if assigned == 1 else "clips"} '
                + where, type='positive')
            for reason in skipped:
                ui.notify(reason, type='warning')

        def on_tick(e) -> None:
            """Playback position reported by the compositor while it plays —
            keep the timeline playhead in step with it."""
            timeline.set_cursor(float(e.args['t']))

        timeline.on('select', on_select)
        timeline.on('resize', on_resize)
        timeline.on('reorder', on_reorder)
        timeline.on('seek', on_seek)
        timeline.on('clipdrop', on_clip_drop)
        timeline.on('filedrop', on_file_drop)
        timeline.on('beatonset', on_beat_onset)
        timeline.on('boundarymove', on_boundary_move)
        compositor.on('tick', on_tick)

        # ------------------------------------------------------------------
        # Keyboard navigation — left/right arrows move the segment selection
        # within its track; up/down switch to the adjacent visible track. Both
        # work from any starting state (a selected segment, a bare track, or none).
        # ------------------------------------------------------------------
        def nav_track_idx(plan: RenderPlan) -> int | None:
            """The track left/right arrows navigate: the selected one when it's
            still valid and visible, else the main track."""
            t_idx = state['sel_track']
            if t_idx is not None and 0 <= t_idx < len(plan.tracks) and not track_hidden(t_idx, plan):
                return t_idx
            return 0

        def move_selection(direction: int) -> None:
            """Left/right arrow press: previous (-1) / next (+1) segment on the
            current track."""
            if not is_open():
                return
            plan = load_plan()
            t_idx = nav_track_idx(plan)
            ids = [s.id for s in plan.tracks[t_idx].segments]
            target = selection_target(ids, state['sel_id'], direction)
            if target is None:
                return  # empty track, stale selection, or already at a boundary
            select(t_idx, target)

        def move_track(direction: int) -> None:
            """Up/down arrow press: switch to the adjacent visible track, keeping
            the same slot position when there's a segment selected."""
            if not is_open():
                return
            plan = load_plan()
            t_idx = track_target(visible_track_indices(plan), state['sel_track'], direction)
            if t_idx is None:
                return  # nowhere to go (single track, or already at a boundary)
            seg = current_segment()
            track = plan.tracks[t_idx]
            if seg is not None and track.segments:
                src_t_idx = plan.track_index_of(seg.id)
                slot = plan.tracks[src_t_idx].index_of(seg.id)
                select(t_idx, track.segments[min(slot, len(track.segments) - 1)].id)
            else:
                select(t_idx, None)

        def on_key(e) -> None:
            if not e.action.keydown:
                return
            if e.key.arrow_right:
                move_selection(+1)
            elif e.key.arrow_left:
                move_selection(-1)
            elif e.key.arrow_down:
                move_track(+1)
            elif e.key.arrow_up:
                move_track(-1)

        # Global listener bound to this client. The default ignore list keeps the
        # arrows from hijacking cursor movement while a form field is focused.
        ui.keyboard(on_key=on_key)

        # ------------------------------------------------------------------
        # Form -> state
        # ------------------------------------------------------------------
        def on_seg_duration_change(value) -> None:
            seg = current_segment()
            if seg is None or value is None:
                return
            plan = load_plan()
            if resize_segment(plan, seg.id, float(value)):
                save_plan(plan)
                push_timeline(plan)
            # Show the frame-snapped value (also covers clamping to MIN_DURATION).
            segment_widget.set_duration(seg.duration_seconds)

        def on_seg_prompt_change(value) -> None:
            seg = current_segment()
            if seg is None or (value or '') == (seg.prompt or ''):
                return
            seg.prompt = value or ''
            plan = load_plan()
            save_plan(plan)
            timeline.set_segment_prompts(prompts_payload(plan))

        def handle_segment_mirror(value: bool) -> None:
            """Flip the selected segment's video horizontally (Edit tab switch).

            The live preview updates at once; a rendered composite re-renders
            because each segment's mirror flag is part of its content key. With
            mirror-right on, the right slot stays a mirror image of the left —
            its slot-level flip composes with this per-segment one."""
            seg = current_segment()
            if seg is None or bool(seg.mirror) == bool(value):
                return  # no selection, or the switch echo from set_segment()
            seg.mirror = bool(value)
            save_plan(load_plan())
            push_compositor(load_plan())

        def handle_segment_mute(value: bool) -> None:
            """Mute/unmute the selected segment's clip sound (Edit tab switch).

            The flag only matters while the project keeps original clip audio
            (Project tab), but it's stored either way so flipping that setting on
            later restores the per-segment choices. The timeline block's speaker
            icon updates at once; a rendered export rebuilds because the mute
            flags are part of its cache key."""
            seg = current_segment()
            if seg is None or bool(seg.muted) == bool(value):
                return  # no selection, or the switch echo from set_segment()
            seg.muted = bool(value)
            plan = load_plan()
            save_plan(plan)
            timeline.set_segment_audio_for(
                seg.id, segment_audio_info(seg, bool(plan.keep_clip_audio)))

        def handle_clip_offset(seconds) -> None:
            """Move where the selected segment's clip playback starts (Edit tab
            slider). The value is seconds into the clip file, clamped so the whole
            segment still fits inside it, and stored as a frame count at the
            segment's fps. The live preview re-seeks at once; a rendered composite
            re-renders because the offset is part of every content key."""
            if seconds is None:
                return
            seg = current_segment()
            if seg is None:
                return
            clip_dur = clip_duration(seg)
            if not set_clip_offset(seg, float(seconds), clip_dur):
                return  # no selection change, or the slider echo from set_segment()
            save_plan(load_plan())
            push_compositor(load_plan())
            # Snap the readout + first-frame preview to the stored frame.
            segment_widget.set_clip_offset(
                seg.clip_offset_frames / seg.fps if seg.fps else 0.0)

        def on_history_select(path) -> None:
            """Make an earlier take of the selected segment its current clip —
            the compositor then previews it in place. Non-destructive: the take
            that was current moves to the front of the history."""
            if not path or state['sel_id'] is None:
                return
            seg = current_segment()
            if seg is None:
                return
            assign_clip(seg, str(path))
            save_plan(load_plan())
            push_compositor(load_plan())
            show_selection()  # status text + history options reflect the swap

        def on_resolution_change(value) -> None:
            """Persist the project's generation resolution (Project tab)."""
            if not is_open() or value not in RESOLUTIONS:
                return
            w, h = RESOLUTIONS[value]
            plan = load_plan()
            if (w, h) == (plan.width, plan.height):
                return
            plan.width, plan.height = w, h
            save_plan(plan)

        def on_track_count_change(count) -> None:
            """Grow/shrink the project's *video* tracks (Project tab dropdown).
            Shrinking below a non-empty track is refused and the control snaps
            back; the audio row (if any) trails independently of this count."""
            if not is_open() or count is None:
                return
            plan = load_plan()
            n_video = len(plan.video_tracks)
            if int(count) == n_video:
                return
            err = set_track_count(plan, int(count))
            if err is not None:
                ui.notify(err, type='warning')
                # Snap the dropdown (and mirror row) back to what's stored.
                project_widget.set_tracks(n_video, mirror_flag(plan), audio_flag(plan))
                return
            save_plan(plan)
            push_timeline(plan)
            # A removed track can't hold the selection any more.
            if state['sel_track'] is not None and state['sel_track'] >= len(plan.tracks):
                select(None)

        def handle_audio_toggle(value: bool) -> None:
            """Turn the audio track on/off (Project tab switch). Removing it with
            segments still on it is refused and the switch snaps back."""
            if not is_open():
                return
            plan = load_plan()
            if audio_flag(plan) == bool(value):
                return
            err = set_audio_track(plan, bool(value))
            if err is not None:
                ui.notify(err, type='warning')
                project_widget.set_tracks(len(plan.video_tracks), mirror_flag(plan),
                                          audio_flag(plan))
                return
            save_plan(plan)
            push_timeline(plan)

        def handle_keep_clip_audio(value: bool) -> None:
            """Keep the video clips' original sound in the final mix (Project tab
            switch). Per-segment mute flags stay stored either way, so turning it
            back on restores them."""
            if not is_open():
                return
            plan = load_plan()
            if bool(plan.keep_clip_audio) == bool(value):
                return  # the switch echo from set_keep_clip_audio()
            plan.keep_clip_audio = bool(value)
            save_plan(plan)
            # Speaker icons only show while clip sound is kept — redraw them.
            push_timeline(plan)

        async def analyze_project_beats() -> None:
            """Analyze the audio track's beats and energy banding, and push them
            to the timeline ruler.

            Runs librosa in a background thread; failures are logged and the user
            is notified. Results are cached until the audio bed changes."""
            if not is_open():
                ui.notify('Open a project folder first.', type='warning')
                return
            plan = load_plan()
            items = audio_items_from_plan(plan)
            if not items:
                ui.notify('No rendered audio clips to analyze — add some to the audio track first.',
                          type='warning')
                return

            base = active_folder()
            if base is None:
                return

            # Check cache first — fast path.
            cached = load_cached_beats(base, items)
            if cached is not None:
                push_beats(cached)
                ui.notify(_analysis_summary(cached, 'loaded from cache'), type='positive')
                return

            # Run analysis off the event loop.
            ui.notify('Analyzing audio…', type='info')
            try:
                result = await run.io_bound(analyze_beats, items, base)
            except Exception as exc:  # noqa: BLE001
                print(f'beat analysis failed: {exc}')
                ui.notify(f'Beat analysis failed: {exc}', type='negative')
                return

            if result is None:
                ui.notify('No beats or energy detected in the audio.', type='warning')
                push_beats(None)
                return

            push_beats(result)
            ui.notify(_analysis_summary(result, 'done'), type='positive')

        async def expand_selected_clip() -> None:
            """Stretch the selected segment (video or audio) to its clip's full
            media length.

            Uploads and renders land trimmed to the segment's current duration;
            this sets the duration to what ffprobe reports for the file, so the
            whole clip plays (later segments on the track shift accordingly)."""
            seg = current_segment()
            if seg is None:
                return
            plan = load_plan()
            if not seg.output_path:
                ui.notify('This segment has no clip loaded yet.', type='warning')
                return

            # ffprobe is a subprocess — keep it off the event loop.
            full = await run.io_bound(probe_duration, str(seg.output_path))
            if full is None or full <= 0:
                ui.notify('Could not read the clip\'s duration.', type='negative')
                return

            if resize_segment(plan, seg.id, float(full)):
                save_plan(plan)
                push_timeline(plan)
                # An audio-track change invalidates any beats on the ruler.
                t_idx = plan.track_index_of(seg.id)
                if t_idx is not None and plan.tracks[t_idx].kind == 'audio':
                    push_beats(None)
                ui.notify(f'Segment expanded to {full:.1f}s.', type='positive')
            segment_widget.set_duration(seg.duration_seconds)

        def handle_mirror_toggle(value: bool) -> None:
            """Turn mirror-right on/off (Project tab switch — a property of the
            second *video* track). With it on, the right row is hidden: its video
            would just be a flipped copy of the left one."""
            if not is_open():
                return
            plan = load_plan()
            if len(plan.video_tracks) < 2 or mirror_flag(plan) == bool(value):
                return
            plan.video_tracks[1].mirror_right = bool(value)
            save_plan(plan)
            push_timeline(plan)
            # The right row just appeared/disappeared — don't leave the selection
            # pointing at a hidden track.
            if state['sel_track'] is not None and track_hidden(state['sel_track'], plan):
                select(None)

        async def handle_frame_upload(which: str, e) -> None:
            if not is_open():
                ui.notify('Open a project folder before adding images.', type='warning')
                return
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            # NiceGUI 1.x/2.x: e.name + e.content. On 3.x use e.file.name /
            # `await e.file.read()` instead.
            stored = save_image(Path(e.name).name, e.content.read())
            filename = stored.name  # content-addressed; may differ from the upload's name
            if which == 'start':
                seg.start_image_path = filename
            else:
                seg.end_image_path = filename
                # The next segment starts where this one ends — if it has no
                # start frame yet, seed it with this image so they line up.
                nxt = neighbor(seg, +1)
                if nxt is not None and not nxt.start_image_path:
                    nxt.start_image_path = filename
                    ui.notify("Also set as the start frame of the next segment.", type='positive')
            segment_widget.reset_upload(which)
            save_plan(load_plan())
            show_selection()

        async def handle_clip_upload(e) -> None:
            """Upload a video directly as this segment's clip — the alternative
            to generating one from frames. Stored content-addressed in clips/
            like rendered takes; the previous take moves to history."""
            if not is_open():
                ui.notify('Open a project folder before adding clips.', type='warning')
                return
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            # A queued/in-flight render would overwrite the upload when it lands.
            if seg.status in ('queued', 'rendering'):
                ui.notify('Wait for this segment to finish rendering first.', type='warning')
                return
            # Kind rules: an audio file can't stand in for picture, but a video
            # uploaded to an audio segment is fine — its sound gets extracted and
            # stored as an audio clip. Only known audio extensions count as
            # audio; anything else stays a video-ish upload (and extracts too).
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            is_audio_file = Path(e.name).suffix.lower() in AUDIO_EXTS
            track_is_audio = t_idx is not None and plan.tracks[t_idx].kind == 'audio'
            if t_idx is None or (not track_is_audio and is_audio_file):
                ui.notify('That file type doesn’t match this segment’s track.',
                          type='warning')
                return
            suffix = Path(e.name).suffix.lower() or '.mp4'
            stripped = False
            with tempfile.NamedTemporaryFile(prefix='clip-upload-', suffix=suffix) as tmp:
                shutil.copyfileobj(e.content, tmp)
                tmp.flush()  # save_clip / extract_audio_clip read it from disk below
                if track_is_audio and not is_audio_file:
                    stored = await extract_audio_from(Path(tmp.name))
                    stripped = True
                else:
                    stored = await run.io_bound(save_clip, Path(tmp.name))
                if stored is None:
                    return  # extraction failed — already notified
            assign_clip(seg, str(stored))
            segment_widget.reset_upload('clip')
            save_plan(load_plan())
            push_compositor(load_plan())  # the new clip shows in the preview at once
            show_selection()
            ui.notify('Uploaded — audio extracted.' if stripped
                      else "Uploaded as this segment's clip.", type='positive')

        async def handle_media_drop() -> None:
            """A clip dragged from the Media tab onto the Load tab's uploader.
            The file already lives in clips/, so this just points the selected
            segment at it — no re-upload, and the previous take moves to history
            like any other assignment."""
            if not is_open():
                ui.notify('Open a project folder before adding clips.', type='warning')
                return
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            # The document-level capture listener installed by segment_tab
            # stashed the drag payload (JSON with the clip's kind + filename) on
            # the client; read it back now.
            payload = await ui.run_javascript('return window.__mediaDropPayload || ""')
            try:
                data = json.loads(payload) if payload else None
            except ValueError:
                data = None
            if not isinstance(data, dict) or data.get('kind') not in ('video', 'audio'):
                # Not a Media-tab drag (e.g. an OS file drop — the uploader's own
                # handling takes care of those), so stay out of the way.
                return
            # Kind rules: an audio clip can't stand in for picture, but a video
            # dragged onto an audio segment is fine — its sound gets extracted.
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            track_is_audio = t_idx is not None and plan.tracks[t_idx].kind == 'audio'
            if t_idx is None or (not track_is_audio and data['kind'] == 'audio'):
                ui.notify('That clip type doesn’t match this segment’s track.',
                          type='warning')
                return
            name = Path(str(data.get('name', ''))).name  # basename only — no traversal
            clip_path = active_folder() / 'clips' / name
            if not name or not clip_path.is_file():
                ui.notify('That clip is no longer in the project.', type='negative')
                return
            # A queued/in-flight render would overwrite the assignment when it lands.
            if seg.status in ('queued', 'rendering'):
                ui.notify('Wait for this segment to finish rendering first.', type='warning')
                return
            stripped = False
            if track_is_audio and data['kind'] == 'video':
                converted = await extract_audio_from(clip_path)
                if converted is None:
                    return  # no audio stream — already notified
                clip_path = Path(converted)
                stripped = True
            assign_clip(seg, str(clip_path))
            save_plan(load_plan())
            push_compositor(load_plan())  # the reused clip shows in the preview at once
            show_selection()
            ui.notify('Audio extracted from that video.' if stripped
                      else "Reused as this segment's clip.", type='positive')

        def remove_frame(which: str) -> None:
            """Clear this segment's start/end frame slot and its uploader. Only the
            reference is cleared — the image file stays on disk (it may be shared)."""
            seg = current_segment()
            if seg is None:
                return
            if which == 'start':
                seg.start_image_path = None
            else:
                seg.end_image_path = None
            segment_widget.reset_upload(which)
            save_plan(load_plan())
            show_selection()

        def remove_selected_clip() -> None:
            """Detach the selected segment's clip (Load tab's corner X). The take
            moves to the front of its history, so it stays reachable via the Edit
            tab's "Earlier renders"; only the reference is cleared — the file
            stays in clips/."""
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            # A queued/in-flight render would reassign the clip when it lands.
            if seg.status in ('queued', 'rendering'):
                ui.notify('Wait for this segment to finish rendering first.', type='warning')
                return
            if not remove_clip(seg):
                ui.notify('This segment has no clip loaded yet.', type='warning')
                return
            segment_widget.reset_upload('clip')  # don't leave a stale file listed
            save_plan(load_plan())
            push_compositor(load_plan())  # the preview drops back to a placeholder
            show_selection()
            ui.notify("Clip removed — it's in this segment's render history.", type='positive')

        def copy_prev_end_frame() -> None:
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            prev = neighbor(seg, -1)
            if prev is None or not prev.end_image_path:
                ui.notify('No end frame to copy from the previous segment.', type='negative')
                return
            seg.start_image_path = prev.end_image_path
            save_plan(load_plan())
            show_selection()
            ui.notify("Copied the previous segment's end frame as this segment's start frame.", type='positive')

        def copy_start_to_end_frame() -> None:
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            if not seg.start_image_path:
                ui.notify('No start frame to copy from yet.', type='negative')
                return
            seg.end_image_path = seg.start_image_path
            save_plan(load_plan())
            show_selection()
            ui.notify("Copied this segment's start frame as its end frame.", type='positive')

        # ------------------------------------------------------------------
        # Timeline toolbar actions
        # ------------------------------------------------------------------
        def duplicate_selected_segment() -> None:
            """Insert a copy (prompt, frames, clip) right after the selected segment."""
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            plan = load_plan()
            copy = duplicate_segment(plan, seg.id)
            if copy is None:
                ui.notify('That segment no longer exists on the timeline.', type='negative')
                return
            save_plan(plan)
            push_timeline(plan)
            select(plan.track_index_of(copy.id), copy.id)
            ui.notify('Duplicated — the copy sits right after the original.', type='positive')

        def insert_segment() -> None:
            """Insert a fresh segment on the *selected* track: before the selected
            one when there is one, otherwise at that track's end. With no track
            selected it goes to the main track. When beat snapping is on and beats
            are loaded, the new segment spans exactly 4 beats instead of the
            default duration."""
            if not is_open():
                ui.notify('Open a project folder first.', type='warning')
                return
            plan = load_plan()
            t_idx = state['sel_track']
            if t_idx is None or not (0 <= t_idx < len(plan.tracks)):
                t_idx = 0
            seg = current_segment()
            before_id = seg.id if seg else None

            # Beat-snapped length: the insertion boundary's start time is the sum
            # of the durations before it on this track (segments run end-to-end).
            duration = DEFAULT_DURATION
            beats = state.get('beats')
            if state['snap_beats'] and beats:
                track = plan.tracks[t_idx]
                idx = track.index_of(before_id) if before_id else len(track.segments)
                if idx is None:  # stale selection — add_segment will report it
                    idx = len(track.segments)
                start = sum(s.duration_seconds for s in track.segments[:idx])
                snapped = beat_snapped_duration(beats['beats'], start)
                if snapped is not None:
                    duration = snapped

            new_seg = add_segment(plan, t_idx, before_id, duration)
            if new_seg is None:
                ui.notify('That segment no longer exists on the timeline.', type='negative')
                return
            save_plan(plan)
            push_timeline(plan)
            select(t_idx, new_seg.id)
            where = 'before the selected one' if seg is not None else 'at the end of this track'
            ui.notify(f'Inserted a {duration:.1f}s segment {where}.', type='positive')

        def fill_selected_track() -> None:
            """Fill the *selected* track's remaining space — everything from its
            last segment up to the end of the audio track — with new segments.
            With beat snapping on and beats loaded, each segment spans 4 beats
            ending on a beat; the final one is trimmed so the track ends exactly
            at the audio's end."""
            if not is_open():
                ui.notify('Open a project folder first.', type='warning')
                return
            plan = load_plan()
            t_idx = state['sel_track']
            if t_idx is None or not (0 <= t_idx < len(plan.tracks)):
                t_idx = 0  # no track selected — fill the main one, like Insert
            audio = plan.audio_track
            if audio is None:
                ui.notify('Add an audio track first — Fill extends to its end.',
                          type='warning')
                return
            target_end = sum(s.duration_seconds for s in audio.segments)
            beats = state['beats']['beats'] if (state['snap_beats'] and state['beats']) else None
            added = fill_track(plan, t_idx, target_end, beats=beats)
            if not added:
                ui.notify('This track already reaches the end of the audio.', type='info')
                return
            save_plan(plan)
            push_timeline(plan)
            select(t_idx, added[0].id)  # start working from the first new segment
            total = sum(s.duration_seconds for s in added)
            ui.notify(f'Filled {total:.1f}s with {len(added)} '
                      f'{"segment" if len(added) == 1 else "segments"}.', type='positive')

        def delete_selected_segment() -> None:
            """Delete the selected segment; later segments *on its track* move back
            to fill its time."""
            seg = current_segment()
            if seg is None:
                ui.notify('Select a video segment first.', type='warning')
                return
            # A queued/in-flight render holds a reference to this segment.
            if seg.status in ('queued', 'rendering') or seg.id in render_queue.pending():
                ui.notify('Wait for this segment to finish rendering first.', type='warning')
                return
            plan = load_plan()
            t_idx = plan.track_index_of(seg.id)
            idx = remove_segment(plan, seg.id)
            if idx is None or t_idx is None:
                ui.notify('That segment no longer exists on the timeline.', type='negative')
                return
            save_plan(plan)
            push_timeline(plan)
            track = plan.tracks[t_idx]
            if track.segments:
                # Select whatever now occupies the deleted slot (or the new last one).
                select(t_idx, track.segments[min(idx, len(track.segments) - 1)].id)
            else:
                # Track emptied — keep it selected so Insert lands back on it.
                select(t_idx, None)
            ui.notify('Deleted — later segments moved back to fill its time.', type='positive')

        # ------------------------------------------------------------------
        # Generate / concat / save
        # ------------------------------------------------------------------
        async def generate_selected_segment() -> None:
            seg_id = state['sel_id']
            if not seg_id:
                ui.notify('Select a video segment in the timeline first.', type='warning')
                return
            if not is_open():
                ui.notify('Open a project folder before generating.', type='warning')
                return

            plan = load_plan()
            seg = plan.find(seg_id)
            if seg is None:
                ui.notify('That segment is not in the plan.', type='negative')
                return
            t_idx = plan.track_index_of(seg.id)
            if t_idx is not None and plan.tracks[t_idx].kind == 'audio':
                # Audio segments hold uploaded clips — there's nothing to generate.
                ui.notify('Audio segments don’t generate video — upload a clip instead.',
                          type='warning')
                return
            if seg.status in ('queued', 'rendering'):
                ui.notify('This segment is already generating.', type='warning')
                return

            # Push onto the backend queue; a single worker thread drains it in
            # order. Status transitions are written on the shared in-memory plan,
            # so we just keep refreshing until this segment reaches a terminal state.
            seg.status = 'queued'
            seg.error = None
            save_plan(plan)
            refresh_status(seg_id)
            render_queue.enqueue(seg_id)
            refresh_queue_panel()

            while True:
                await asyncio.sleep(0.5)
                refresh_status(seg_id)
                seg = find_segment(seg_id)
                if seg is None or seg.status in ('done', 'error'):
                    break

            seg = find_segment(seg_id)
            if seg and seg.status == 'done':
                push_compositor(load_plan())  # the fresh clip is previewable at once
                if state['sel_id'] == seg_id:
                    show_selection()
                ui.notify('Segment rendered.', type='positive')
            else:
                ui.notify(
                    f"Render failed: {(seg.error if seg else None) or 'unknown error'}",
                    type='negative',
                )

        async def concat_final() -> None:
            if not is_open():
                ui.notify('Open a project folder first.', type='warning')
                return
            plan = load_plan()
            segments = all_segments(plan)
            if not segments:
                ui.notify('Nothing to concat — add a segment first.', type='warning')
                return
            if not any(t.segments for t in plan.video_tracks):
                # An audio-only project has no picture to mux onto.
                ui.notify('Nothing to concat — the video tracks have no segments.',
                          type='warning')
                return
            # Segments without a finished clip (empty placeholders, queued or
            # failed renders) export as black for their duration — the same rule
            # the composite preview follows — so they no longer block Render.
            # Only a video track with nothing on it at all has no picture.
            # Ask where to export before rendering: browse to any folder and
            # type a file name, defaulting to the project folder's own name.
            from frontend.path_picker import pick_save_path

            folder = active_folder()
            default_name = (folder.name if folder else 'final') + '.mp4'
            dest = await pick_save_path(str(folder) if folder else '', default_name)
            if not dest:
                return  # cancelled — nothing rendered
            # A modal progress bar so a long export doesn't look like a hang.
            # The job reports its fraction from the worker thread into state;
            # refresh_export_dialog mirrors it onto the dialog on the event
            # loop's tick (same pattern as the composite render badge).
            state['export_active'] = True
            state['export_progress'] = None
            export_dialog.open()

            def _report(fraction: float) -> None:
                state['export_progress'] = fraction

            try:
                try:
                    final_path = await run.io_bound(concat_segments, plan,
                                                    on_progress=_report)
                except Exception as exc:  # noqa: BLE001 — surface ffmpeg failures
                    ui.notify(f'Concat failed: {exc}', type='negative')
                    return
                # The export is always built (and cached) as <project>/final.mp4;
                # hand the user a copy at wherever they asked for it.
                dest_path = Path(dest)
                if dest_path != final_path:
                    export_label.text = 'Copying…'
                    try:
                        dest_path.parent.mkdir(parents=True, exist_ok=True)
                        await run.io_bound(shutil.copyfile, final_path, dest_path)
                    except OSError as exc:  # noqa: BLE001 — surface copy failures
                        ui.notify(f'Export failed: {exc}', type='negative')
                        return
                ui.notify(f'Final video: {dest_path}')
            finally:
                state['export_active'] = False
                export_dialog.close()

        def do_save() -> None:
            if not is_open():
                ui.notify('Open a project folder before saving.', type='warning')
                return
            save_plan(load_plan())
            ui.notify('Saved.', type='positive')

        # ------------------------------------------------------------------
        # Project open / restore
        # ------------------------------------------------------------------
        def load_project_into_ui() -> None:
            plan = load_plan()
            folder_label.text = str(active_folder())
            # Reflect the stored resolution in the dropdown. If it isn't one of
            # the offered presets, snap to the default and normalize the plan.
            res_label = RES_BY_SIZE.get((plan.width, plan.height))
            if res_label is None:
                w, h = RESOLUTIONS[DEFAULT_RESOLUTION_LABEL]
                plan.width, plan.height = w, h
                save_plan(plan)
                res_label = DEFAULT_RESOLUTION_LABEL
            project_widget.set_resolution(res_label)
            project_widget.set_tracks(len(plan.video_tracks), mirror_flag(plan),
                                      audio_flag(plan))
            # The keep-clip-sound preference travels with the project file too.
            project_widget.set_keep_clip_audio(bool(plan.keep_clip_audio))
            push_timeline(plan)
            select(None)
            # The Snap to Beat preference travels with the project file —
            # restore whatever it stored (off for older projects).
            set_snap_ui(bool(plan.snap_to_beats))
            # A fresh project starts with the playhead at zero.
            compositor.seek(0.0)
            timeline.set_cursor(0.0)
            # Load cached beats if available (fast path — no analysis).
            items = audio_items_from_plan(plan)
            base = active_folder()
            if items and base is not None:
                cached = load_cached_beats(base, items)
                if cached is not None:
                    push_beats(cached)

        async def open_project() -> None:
            # Server-side folder dialog (see path_picker.py) — the browser can't
            # expose real filesystem paths, so we walk the server's own tree.
            from frontend.path_picker import pick_folder

            folder = active_folder()
            path = await pick_folder(str(folder) if folder else '')
            if not path:
                return
            folder = set_active_folder(path)
            load_project_into_ui()
            ui.notify(f'Opened project: {folder}', type='positive')

        # Keep the Render Queue and Media tabs live (each widget only rebuilds
        # when its list actually changes, so this is cheap while idle), give the
        # compositor the same treatment — it dedupes on the payload, so a render
        # finishing in the background shows up here without any handler — and run
        # the debounced composite-preview scheduler (see schedule_composite_render).
        # Also watch for edits made outside this page: the REST API mutates the
        # same shared plan (e.g. an AI client inserting segments), so a changed
        # layout fingerprint redraws the timeline, and a changed/missing beat
        # cache re-syncs the ruler.
        def refresh_live_panels() -> None:
            refresh_queue_panel()
            refresh_media_panel()
            plan = load_plan() if is_open() else None
            if plan is not None:
                key = layout_key(plan)
                if key != state['layout_blob']:
                    push_timeline(plan)  # external edit — redraw the canvas
            base = active_folder()
            items = audio_items_from_plan(plan) if plan is not None else []
            cached = load_cached_beats(base, items) if items and base is not None else None
            blob = json.dumps(cached, sort_keys=True) if cached is not None else None
            if blob != state['beats_blob']:
                push_beats(cached)  # analysis appeared/changed/cleared elsewhere
            schedule_composite_render(plan)
            push_compositor(plan)

        ui.timer(0.5, refresh_live_panels)

        # ---- export progress modal ---------------------------------------
        # Persistent (blocks interaction until the job ends) so a multi-minute
        # full-res export reads as active work, not a hung button. The worker
        # thread only writes state['export_progress']; this timer mirrors it.
        with ui.dialog().props('persistent') as export_dialog:
            with ui.column().classes('gap-3').style(
                    'min-width: 380px; padding: 24px; background:#232328;'
                    'border-radius: 8px'):
                export_label = ui.label('Exporting…').classes('text-subtitle1')
                export_bar = ui.linear_progress(value=0.0)

        def refresh_export_dialog() -> None:
            """Mirror the running export's progress into the modal — a no-op
            between exports."""
            if not state['export_active']:
                return
            frac = state['export_progress']
            if frac is None:
                # No reports yet (e.g. a fast stream-copy splice): animate the
                # bar instead of showing a frozen zero.
                export_bar.props('indeterminate')
                export_label.text = 'Exporting…'
            else:
                if 'indeterminate' in export_bar._props:
                    del export_bar._props['indeterminate']
                export_bar.value = min(1.0, max(0.0, frac))
                export_bar.update()
                export_label.text = f'Exporting… {round(frac * 100)}%'

        ui.timer(0.25, refresh_export_dialog)

        # Restore on page load / browser refresh if the server already has a
        # project open; otherwise just put the editor in its "nothing selected" state.
        if is_open():
            load_project_into_ui()
        else:
            show_selection()