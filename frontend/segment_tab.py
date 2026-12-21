"""The "Segment" editor tab as a standalone widget.

A segment is the unit of work: it owns the transition prompt, the start/end
frame images (shown side by side), and its render status / history. This panel
edits all of that for the currently selected segment.

It owns only its UI. Domain logic — resolving which segment is selected, saving
the plan, seeding neighbouring segments' frames, enqueuing renders — lives in
``app.py``, which drives this widget through ``set_segment`` / the small update
methods below and receives user actions via the constructor callbacks.

The Load tab's uploaders double as drop targets for clips dragged from the
Media tab (see :meth:`SegmentTab._build_media_drop_zone`): dropping one reuses
the already-stored clip for the segment instead of uploading it again.
"""

from nicegui import ui

# --- Media-tab drag & drop ---------------------------------------------------
# Clips dragged from the Media tab carry a JSON payload ({kind, name}) in
# dataTransfer (see media_tab._clip_drag_js). Quasar's uploader renders its own
# full-size drag-and-drop overlay as soon as any drag passes over it — and that
# overlay swallows drops (its handlers stop propagation), so listeners on a
# wrapper around the uploader would never see them. Instead, one document-level
# capture-phase listener (installed once per client below) intercepts Media-tab
# drags before Quasar's bubble-phase handlers run: it highlights the zone under
# the cursor and stops the dragover from reaching Quasar, so no overlay is ever
# raised for these drags. The drop then bubbles normally to each zone's Python
# 'drop' listener. DOM events can't carry custom args through NiceGUI's event
# bridge, so the payload rides along on ``window.__mediaDropPayload``, which
# app.py reads back via run_javascript. OS file drops (dataTransfer types
# include "Files") are left entirely to Quasar's own uploader handling.

_INSTALL_MEDIA_DROP_JS = """
(() => {
  if (window.__mediaDropInstalled) return;
  window.__mediaDropInstalled = true;
  const zoneUnder = (e) =>
    e.target && e.target.closest ? e.target.closest('.media-drop-zone') : null;
  // OS file drags carry a "Files" type; Media-tab drags only carry text/plain.
  const isFileDrag = (e) =>
    !!(e.dataTransfer && Array.from(e.dataTransfer.types || []).includes('Files'));
  const clearHighlights = (except) => {
    document.querySelectorAll('.media-drop-zone.media-drop-active').forEach((z) => {
      if (z !== except) z.classList.remove('media-drop-active');
    });
  };
  // Capture phase: runs before Quasar's uploader handlers, whose stopPropagation
  // would otherwise hide these events from us.
  document.addEventListener('dragover', (e) => {
    const zone = zoneUnder(e);
    if (!zone || isFileDrag(e)) return;  // file drags belong to Quasar's uploader
    e.preventDefault();
    e.stopImmediatePropagation();  // keep Quasar from raising its blocking overlay
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
    clearHighlights(zone);
    zone.classList.add('media-drop-active');
  }, true);
  document.addEventListener('dragleave', (e) => {
    const zone = zoneUnder(e);
    if (!zone || (e.relatedTarget && zone.contains(e.relatedTarget))) return;
    zone.classList.remove('media-drop-active');
  }, true);
  document.addEventListener('drop', (e) => {
    const zone = zoneUnder(e);
    if (!zone) return;
    if (isFileDrag(e)) {
      window.__mediaDropPayload = '';  // no stale payload for Quasar-handled drops
      return;
    }
    e.preventDefault();
    zone.classList.remove('media-drop-active');
    window.__mediaDropPayload = e.dataTransfer ? e.dataTransfer.getData('text/plain') : '';
  }, true);
  document.addEventListener('dragend', () => clearHighlights(null), true);
})();
"""


class SegmentTab:
    """Prompt, start/end frame uploaders, render status, history + generate."""

    def __init__(
        self,
        *,
        on_prompt_change=None,
        on_frame_upload=None,
        on_clip_upload=None,
        on_side_upload=None,
        on_remove_frame=None,
        on_remove_side_video=None,
        on_mirror_toggle=None,
        on_render_composite=None,
        on_copy_prev_end=None,
        on_copy_start_to_end=None,
        on_generate=None,
        on_history_select=None,
        on_duration_change=None,
        on_media_drop=None,
    ) -> None:
        self._on_prompt_change_cb = on_prompt_change
        self._on_frame_upload_cb = on_frame_upload
        self._on_clip_upload_cb = on_clip_upload
        self._on_side_upload_cb = on_side_upload
        self._on_remove_frame_cb = on_remove_frame
        self._on_remove_side_video_cb = on_remove_side_video
        self._on_mirror_toggle_cb = on_mirror_toggle
        self._on_render_composite_cb = on_render_composite
        self._on_copy_prev_end_cb = on_copy_prev_end
        self._on_copy_start_to_end_cb = on_copy_start_to_end
        self._on_generate_cb = on_generate
        self._on_history_select_cb = on_history_select
        self._on_duration_change_cb = on_duration_change
        self._on_media_drop_cb = on_media_drop
        self._fps = 24.0

        with ui.column().classes('gap-2 w-full').style(
            'height: 100%; overflow-y: auto; padding: 10px'
        ):
            # ``panel`` is the show/hide container — hidden until a segment is
            # selected (the "nothing selected" hint takes its place).
            with ui.column().classes('w-full gap-2') as self.panel:
                self.panel.visible = False

                # Split the form into generation settings, loading an existing
                # video, and rendering/editing info. Each tab carries its own
                # action toolbar; live render status stays visible below so it's
                # readable from any tab.
                with ui.tabs().classes('w-full') as self.inner_tabs:
                    gen_tab = ui.tab('Generate')
                    load_tab = ui.tab('Load')
                    edit_tab = ui.tab('Edit')

                with ui.tab_panels(self.inner_tabs, value=gen_tab).classes('w-full'):
                    # ---- Generate tab: generation settings --------------
                    with ui.tab_panel(gen_tab):
                        # Toolbar: the primary action for this tab (render it).
                        with ui.row().classes('items-center w-full no-wrap').style('gap: 4px'):
                            self.generate_button = ui.button(
                                'Generate', icon='movie', on_click=self._on_generate
                            )

                        self.duration_input = ui.number(
                            'Duration (s)', value=5, min=0, format='%.3f'
                        ).props('dense outlined debounce=500 step=any').classes('w-32')

                        with ui.row().classes('w-full gap-3 items-start'):
                            # ---- start frame column ------------------------------
                            with ui.column().classes('flex-1 items-center gap-1 min-w-0'):
                                # Relative wrapper so the corner buttons can sit on the
                                # thumbnail; min-height keeps them anchored even before a
                                # start frame exists (the image is hidden).
                                with ui.element('div').style(
                                    'position: relative; width: 100%; min-height: 140px'
                                ):
                                    self.start_thumb = ui.image().style(
                                        'width: 100%; height: 140px; '
                                        'background:#1a1a1e; border: 1px solid #34343c'
                                    ).props('fit=contain')
                                    self.start_thumb.visible = False
                                    self.start_delete = ui.button(
                                        icon='close',
                                        on_click=lambda: self._emit_remove_frame('start'),
                                    ).props('flat dense round color=white size=sm').style(
                                        'position: absolute; top: 4px; right: 4px;'
                                    )
                                    self.start_delete.visible = False
                                    # Top-left corner: pull the previous segment's end
                                    # frame in as this segment's start frame.
                                    self.start_copy = ui.button(
                                        icon='arrow_right',
                                        on_click=self._on_copy_prev_end,
                                    ).props('flat dense round color=white size=sm').style(
                                        'position: absolute; top: 4px; left: 4px;'
                                    )
                                    self.start_copy.visible = False
                                self.start_upload = ui.upload(
                                    label='Start frame',
                                    auto_upload=True,
                                    on_upload=self._on_start_upload,
                                ).props('dense').classes('w-full')

                            # ---- end frame column --------------------------------
                            with ui.column().classes('flex-1 items-center gap-1 min-w-0'):
                                # Same relative wrapper as the start column so the corner
                                # buttons have a stable anchor even before an end frame
                                # exists (the image is hidden).
                                with ui.element('div').style(
                                    'position: relative; width: 100%; min-height: 140px'
                                ):
                                    self.end_thumb = ui.image().style(
                                        'width: 100%; height: 140px; '
                                        'background:#1a1a1e; border: 1px solid #34343c'
                                    ).props('fit=contain')
                                    self.end_thumb.visible = False
                                    self.end_delete = ui.button(
                                        icon='close',
                                        on_click=lambda: self._emit_remove_frame('end'),
                                    ).props('flat dense round color=white size=sm').style(
                                        'position: absolute; top: 4px; right: 4px;'
                                    )
                                    self.end_delete.visible = False
                                    # Top-left corner: duplicate this segment's start
                                    # frame into its end slot.
                                    self.end_copy = ui.button(
                                        icon='arrow_right',
                                        on_click=self._on_copy_start_to_end,
                                    ).props('flat dense round color=white size=sm').style(
                                        'position: absolute; top: 4px; left: 4px;'
                                    )
                                    self.end_copy.visible = False
                                self.end_upload = ui.upload(
                                    label='End frame',
                                    auto_upload=True,
                                    on_upload=self._on_end_upload,
                                ).props('dense').classes('w-full')

                        self.prompt_input = ui.textarea('Transition prompt').props(
                            'dense outlined debounce=400'
                        ).classes('w-full')

                    # ---- Load tab: bring in an existing video -------------
                    with ui.tab_panel(load_tab):
                        # Upload a video directly as this segment's center (main)
                        # clip — the alternative to generating one from frames on
                        # the other tab. The uploader also accepts clips dragged
                        # in from the Media tab, which reuse an already-stored file.
                        with self._build_media_drop_zone('center'):
                            self.clip_upload = ui.upload(
                                label='Center video',
                                auto_upload=True,
                                on_upload=self._on_clip_upload,
                            ).props('dense accept=.mp4,.mov,.m4v,.webm,.mkv,.avi').classes('w-full')

                        # Landscape projects only: optional left/right videos to
                        # attach alongside the center one (a left/center/right
                        # trio). Hidden for portrait projects via set_landscape().
                        with ui.row().classes('w-full gap-3 items-start') as self.side_row:
                            self._side_slots = {
                                which: self._build_side_slot(which)
                                for which in ('left', 'right')
                            }
                        self.side_row.visible = False

                        # Mirror option: render the right slot as a horizontally
                        # flipped copy of the left video instead of an
                        # independently uploaded one. Landscape-only, like the
                        # slots; the hint explains when there's nothing to mirror.
                        with ui.row().classes('items-center w-full gap-2') as self.mirror_row:
                            self.mirror_switch = ui.switch(
                                'Mirror right video',
                                value=False,
                                on_change=self._on_mirror_toggle,
                            ).props('dense')
                            self.mirror_hint = ui.label('').classes(
                                'text-caption text-grey'
                            )
                        self.mirror_row.visible = False

                        # The trio is composited into a single preview clip
                        # automatically whenever its videos change; this row
                        # shows that render's state and offers a manual re-render
                        # (e.g. after a failure). Landscape-only, like the slots.
                        with ui.row().classes('items-center w-full gap-2') as self.composite_row:
                            self.composite_label = ui.label('').classes('text-caption text-grey')
                            self.composite_button = ui.button(
                                'Render trio preview', icon='auto_awesome',
                                on_click=self._on_render_composite,
                            ).props('dense outline size=sm')
                        self.composite_row.visible = False

                    # ---- Edit tab: rendering / editing info ---------------
                    with ui.tab_panel(edit_tab):
                        # Toolbar (reserved for edit-tab actions).
                        with ui.row().classes('items-center w-full no-wrap').style('gap: 4px'):
                            pass

                        # Earlier takes of this segment (content-addressed, newest first) —
                        # pick one to preview it.
                        self.history_select = ui.select(
                            options={},
                            label='Earlier renders',
                        ).props('dense outlined dark').classes('w-full')
                        self.history_select.visible = False

                # Always visible: live render status (applies to whichever tab is open).
                self.status_label = ui.label('Status: empty').classes('text-caption')

        # Setting ``prompt_input.value`` fires this; app.py no-ops when the value
        # already matches the segment, so loading a selection is safe.
        self.prompt_input.on_value_change(self._emit_prompt_change)
        # Setting ``history_select.value`` fires this (app.py guards on selection).
        self.history_select.on_value_change(self._emit_history_select)
        self.duration_input.on_value_change(self._emit_duration_change)
        self.duration_input.on('keydown.up.prevent', lambda: self._step_duration(+1))
        self.duration_input.on('keydown.down.prevent', lambda: self._step_duration(-1))

        # Install the Media-tab drag & drop listeners once for this client. The
        # message is queued until the socket connects, like any element update;
        # the listeners resolve zones at event time, so they work no matter when
        # the Load tab's panels mount.
        ui.run_javascript(_INSTALL_MEDIA_DROP_JS)

    def _build_side_slot(self, which: str) -> dict:
        """Build one optional side-video slot for the Load tab (landscape
        projects only): a preview of the attached clip with a corner delete
        button, plus its uploader. Returns the elements ``set_segment`` updates;
        stored on ``self._side_slots`` keyed by 'left' / 'right'."""
        label = f'{which.capitalize()} video'
        with ui.column().classes('flex-1 items-center gap-1 min-w-0'):
            # Relative wrapper so the delete button can sit on the thumbnail;
            # hidden entirely while no side video is attached.
            with ui.element('div').style(
                'position: relative; width: 100%; min-height: 90px'
            ) as wrapper:
                thumb = ui.html('').style('width: 100%')
                delete = ui.button(
                    icon='close',
                    on_click=lambda w=which: self._emit_remove_side_video(w),
                ).props('flat dense round color=white size=sm').style(
                    'position: absolute; top: 4px; right: 4px;'
                )
            # Same Media-tab drop target as the center uploader: dropping a clip
            # here attaches it as this segment's side video.
            with self._build_media_drop_zone(which):
                upload = ui.upload(
                    label=label,
                    auto_upload=True,
                    on_upload=lambda e: self._on_side_upload(which, e),
                ).props('dense accept=.mp4,.mov,.m4v,.webm,.mkv,.avi').classes('w-full')
        return {'wrapper': wrapper, 'thumb': thumb, 'delete': delete, 'upload': upload}

    def _build_media_drop_zone(self, which: str):
        """Wrap one of the Load tab's uploaders in a drop target for clips
        dragged from the Media tab. ``which`` is 'center' / 'left' / 'right'.

        The wrapper carries the ``media-drop-zone`` class that the document-
        level capture listeners (see :data:`_INSTALL_MEDIA_DROP_JS`) use to find
        the zone under a drag and highlight it; the Python listener then lets
        app.py assign the dropped clip to the segment. OS file drops are
        unaffected: Quasar's own uploader handling takes care of those."""
        zone = ui.element('div').classes('w-full media-drop-zone')
        zone.on('drop', lambda: self._on_media_drop(which))
        return zone

    def _step_duration(self, direction: int) -> None:
        """Arrow keys move the duration by exactly one frame."""
        current = self.duration_input.value or 0
        frames = max(1, round(current * self._fps) + direction)
        self.duration_input.value = frames / self._fps

    def set_duration(self, seconds: float) -> None:
        """Reflect a (snapped) duration in the input."""
        self.duration_input.value = seconds

    # -- internal emitters ------------------------------------------------
    def _emit_prompt_change(self, e) -> None:
        if self._on_prompt_change_cb is not None:
            self._on_prompt_change_cb(e.value)

    async def _on_start_upload(self, e) -> None:
        await self._emit_frame_upload('start', e)

    async def _on_end_upload(self, e) -> None:
        await self._emit_frame_upload('end', e)

    async def _emit_frame_upload(self, which: str, e) -> None:
        if self._on_frame_upload_cb is None:
            return
        result = self._on_frame_upload_cb(which, e)
        # app.py's handler may be a coroutine (it awaits file I/O); run it.
        if hasattr(result, '__await__'):
            await result

    async def _on_clip_upload(self, e) -> None:
        if self._on_clip_upload_cb is not None:
            result = self._on_clip_upload_cb(e)
            # app.py's handler awaits file I/O; run it.
            if hasattr(result, '__await__'):
                await result

    async def _on_side_upload(self, which: str, e) -> None:
        if self._on_side_upload_cb is not None:
            result = self._on_side_upload_cb(which, e)
            # app.py's handler awaits file I/O; run it.
            if hasattr(result, '__await__'):
                await result

    async def _on_media_drop(self, which: str) -> None:
        """A clip dragged from the Media tab was dropped on a Load-tab uploader."""
        if self._on_media_drop_cb is not None:
            result = self._on_media_drop_cb(which)
            # app.py's handler reads the drop payload back from the client; run it.
            if hasattr(result, '__await__'):
                await result

    def _emit_remove_frame(self, which: str) -> None:
        if self._on_remove_frame_cb is not None:
            self._on_remove_frame_cb(which)

    async def _emit_remove_side_video(self, which: str) -> None:
        if self._on_remove_side_video_cb is not None:
            result = self._on_remove_side_video_cb(which)
            # app.py's handler re-composites the trio (file I/O); run it.
            if hasattr(result, '__await__'):
                await result

    async def _on_mirror_toggle(self, e) -> None:
        if self._on_mirror_toggle_cb is not None:
            result = self._on_mirror_toggle_cb(e.value)
            # app.py's handler re-composites the trio (file I/O); run it.
            if hasattr(result, '__await__'):
                await result

    async def _on_render_composite(self) -> None:
        """Manual trio re-render; keep the button disabled while it runs."""
        if self._on_render_composite_cb is None:
            return
        self.composite_button.disable()
        try:
            result = self._on_render_composite_cb()
            # app.py's handler awaits ffmpeg; run it.
            if hasattr(result, '__await__'):
                await result
        finally:
            self.composite_button.enable()

    def _on_copy_prev_end(self) -> None:
        if self._on_copy_prev_end_cb is not None:
            self._on_copy_prev_end_cb()

    def _on_copy_start_to_end(self) -> None:
        if self._on_copy_start_to_end_cb is not None:
            self._on_copy_start_to_end_cb()

    def _on_generate(self) -> None:
        if self._on_generate_cb is not None:
            result = self._on_generate_cb()
            # generate_selected_segment is async; schedule it without blocking.
            if hasattr(result, '__await__'):
                import asyncio
                asyncio.ensure_future(result)

    def _emit_history_select(self, e) -> None:
        if self._on_history_select_cb is not None and e.value:
            self._on_history_select_cb(e.value)

    def _emit_duration_change(self, e) -> None:
        if self._on_duration_change_cb is not None and e.value is not None:
            self._on_duration_change_cb(e.value)

    # -- public API -------------------------------------------------------
    @staticmethod
    def _set_thumb(img, url: str | None) -> None:
        img.source = url
        img.visible = bool(url)

    def set_segment(self, view: dict) -> None:
        """Show the panel and populate it from a plain ``view`` dict.

        Expected keys (all optional): ``prompt``,
        ``start_image_url``, ``end_image_url``, ``status_text``,
        ``generate_busy``, ``history_options`` ({path: label}),
        ``show_start_copy``, ``show_end_copy``, ``duration``,
        ``left_video_url``, ``right_video_url``, ``mirror_right``,
        ``composite_rendered``.
        """
        self.panel.visible = True

        self._fps = view.get('fps') or 24.0
        if view.get('duration') is not None:
            self.duration_input.value = view['duration']

        # Setting this fires on_value_change; app.py no-ops when unchanged.
        self.prompt_input.value = view.get('prompt') or ''

        start_url = view.get('start_image_url')
        end_url = view.get('end_image_url')
        self._set_thumb(self.start_thumb, start_url)
        self._set_thumb(self.end_thumb, end_url)
        # Corner delete buttons only make sense when a frame is set; the copy
        # buttons only when there is something to copy.
        self.start_delete.visible = bool(start_url)
        self.end_delete.visible = bool(end_url)
        self.start_copy.visible = bool(view.get('show_start_copy'))
        self.end_copy.visible = bool(view.get('show_end_copy'))

        # Optional left/right videos (landscape projects): show a thumbnail of
        # whatever is attached; the slot's delete button appears with it. With
        # mirroring on, the right slot instead previews the left video flipped —
        # no independent upload/delete for it while that's the case.
        mirror = bool(view.get('mirror_right')) and bool(view.get('left_video_url'))
        self.mirror_switch.value = bool(view.get('mirror_right'))
        if view.get('left_video_url'):
            self.mirror_hint.text = (
                'Right slot shows a flipped copy of the left video.'
                if mirror else 'Mirrors the left video into the right slot.'
            )
        else:
            self.mirror_hint.text = 'Attach a left video to mirror it.'
        for which in ('left', 'right'):
            slot = self._side_slots[which]
            url = view.get(f'{which}_video_url')
            if which == 'right' and mirror:
                # Mirrored preview of the left clip, flipped via CSS.
                url = view.get('left_video_url')
            if url:
                flip = ';transform:scaleX(-1)' if (which == 'right' and mirror) else ''
                # preload="metadata" makes the browser fetch just enough to paint
                # the first frame as a thumbnail — no full clip download.
                slot['thumb'].content = (
                    f'<video src="{url}" preload="metadata" muted playsinline '
                    f'style="width:100%;height:90px;object-fit:cover;'
                    f'border-radius:4px;background:#111{flip}"></video>'
                )
            else:
                slot['thumb'].content = ''
            # While mirroring, the right slot has no file of its own to delete
            # or replace — hide both controls.
            hidden_by_mirror = which == 'right' and mirror
            slot['wrapper'].visible = bool(url) and not hidden_by_mirror
            slot['delete'].visible = bool(url) and not hidden_by_mirror
            slot['upload'].visible = not hidden_by_mirror

        # Trio preview state (Load tab): the composited left/center/right clip.
        self.composite_label.text = (
            'Trio preview: rendered' if view.get('composite_rendered')
            else 'Trio preview: none yet'
        )

        history_opts = view.get('history_options') or {}
        self.history_select.options = history_opts
        self.history_select.value = None
        self.history_select.visible = bool(history_opts)

        self.set_status_text(view.get('status_text', 'Status: empty'))
        self.update_generate_button(bool(view.get('generate_busy')))

    def set_landscape(self, landscape: bool) -> None:
        """Show/hide the optional left/right video slots, the mirror toggle and
        the trio-preview row on the Load tab. They only make sense for landscape
        projects (a left/center/right trio); portrait projects keep just the
        center upload."""
        self.side_row.visible = bool(landscape)
        self.mirror_row.visible = bool(landscape)
        self.composite_row.visible = bool(landscape)

    def set_status_text(self, text: str) -> None:
        self.status_label.text = text

    def update_generate_button(self, busy: bool) -> None:
        """Disable Generate while the segment is queued or rendering."""
        if busy:
            self.generate_button.disable()
        else:
            self.generate_button.enable()

    def reset_upload(self, which: str) -> None:
        """Clear an uploader's file list after its upload was handled."""
        uploads = {
            'start': self.start_upload,
            'end': self.end_upload,
            'clip': self.clip_upload,
            'left': self._side_slots['left']['upload'],
            'right': self._side_slots['right']['upload'],
        }
        uploads[which].reset()

    def hide(self) -> None:
        self.panel.visible = False
