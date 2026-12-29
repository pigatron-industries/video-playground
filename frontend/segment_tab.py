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
        on_remove_frame=None,
        on_copy_prev_end=None,
        on_copy_start_to_end=None,
        on_generate=None,
        on_history_select=None,
        on_duration_change=None,
        on_media_drop=None,
        on_remove_clip=None,
        on_mirror_toggle=None,
        on_analyze_beats=None,
        on_expand_clip=None,
        on_clip_offset_change=None,
        on_mute_toggle=None,
    ) -> None:
        self._on_prompt_change_cb = on_prompt_change
        self._on_frame_upload_cb = on_frame_upload
        self._on_clip_upload_cb = on_clip_upload
        self._on_remove_frame_cb = on_remove_frame
        self._on_copy_prev_end_cb = on_copy_prev_end
        self._on_copy_start_to_end_cb = on_copy_start_to_end
        self._on_generate_cb = on_generate
        self._on_history_select_cb = on_history_select
        self._on_duration_change_cb = on_duration_change
        self._on_media_drop_cb = on_media_drop
        self._on_remove_clip_cb = on_remove_clip
        self._on_mirror_toggle_cb = on_mirror_toggle
        self._on_analyze_beats_cb = on_analyze_beats
        self._on_expand_clip_cb = on_expand_clip
        self._on_clip_offset_change_cb = on_clip_offset_change
        self._on_mute_toggle_cb = on_mute_toggle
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
                    # Kept as attributes: audio segments hide the Generate tab
                    # (no frames/prompt to render) and land on Load instead.
                    self.gen_tab = gen_tab = ui.tab('Generate')
                    self.load_tab = load_tab = ui.tab('Load')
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
                        # Preview of the segment's current clip (first frame), so
                        # it's visible what the uploader below would replace.
                        # Hidden while the segment has no clip; app.py feeds the
                        # URL through set_segment(). The relative wrapper anchors
                        # the corner remove button over the preview.
                        with ui.element('div').style('position: relative; width: 100%'):
                            self.clip_preview = ui.html('').classes('w-full')
                            self.clip_preview.visible = False
                            # Top-left corner: detach this segment's clip (it moves
                            # to the Edit tab's "Earlier renders" history). Only
                            # shown while a clip is loaded — visibility set in
                            # set_segment().
                            self.clip_delete = ui.button(
                                icon='close',
                                on_click=self._emit_remove_clip,
                            ).props('flat dense round color=white size=sm').style(
                                'position: absolute; top: 4px; left: 4px;'
                            )
                            self.clip_delete.visible = False

                        # Upload a video (or audio, for audio-track segments)
                        # directly as this segment's clip — the alternative to
                        # generating one from frames on the other tab. The
                        # uploader also accepts clips dragged in from the Media
                        # tab, which reuse an already-stored file. app.py checks
                        # the uploaded kind against the track's before assigning.
                        with self._build_media_drop_zone():
                            self.clip_upload = ui.upload(
                                label='Clip',
                                auto_upload=True,
                                on_upload=self._on_clip_upload,
                            ).props('dense accept=.mp4,.mov,.m4v,.webm,.mkv,.avi,'
                                    '.mp3,.wav,.m4a,.aac,.ogg,.flac').classes('w-full')

                        # Clip actions: stretch this segment to its clip's full
                        # media length instead of the trimmed duration (any kind),
                        # plus beat analysis onto the timeline ruler (audio only —
                        # visibility set in set_segment).
                        with ui.row().classes('items-center w-full no-wrap').style(
                            'gap: 4px'
                        ) as self.clip_actions_row:
                            self.analyze_beats_button = ui.button(
                                'Analyze Beats', icon='music_note',
                                on_click=self._on_analyze_beats,
                            ).props('dense outlined dark')
                            self.expand_clip_button = ui.button(
                                'Expand to Full Length', icon='unfold_more',
                                on_click=self._on_expand_clip,
                            ).props('dense outlined dark')
                        self.analyze_beats_button.visible = False  # audio segments only

                    # ---- Edit tab: rendering / editing info ---------------
                    with ui.tab_panel(edit_tab):
                        # Toolbar: per-segment edit actions. Mirror flips this
                        # segment's video horizontally (preview + composite);
                        # a mirror-right slot still shows its mirror image.
                        # Hidden for audio segments — sound has no orientation.
                        with ui.row().classes('items-center w-full no-wrap').style(
                            'gap: 4px'
                        ) as self.mirror_row:
                            self.mirror_switch = ui.switch(
                                'Mirror',
                                value=False,
                                on_change=self._emit_mirror_toggle,
                            )

                        # Mute keeps this segment's clip sound out of the final
                        # mix (while the project keeps original clip audio — see
                        # the Project tab). Shown for every segment: audio-track
                        # clips are sound too.
                        with ui.row().classes('items-center w-full no-wrap').style(
                            'gap: 4px'
                        ) as self.mute_row:
                            self.mute_switch = ui.switch(
                                'Mute clip sound',
                                value=False,
                                on_change=self._emit_mute_toggle,
                            )

                        # Clip offset: where playback starts within the loaded clip
                        # (the segment keeps its length; it just shows a later span
                        # of the file). The slider's range is 0..(clip duration −
                        # segment duration), set by app.py in set_segment(); hidden
                        # while there's no video clip or nothing left to slide. The
                        # preview below shows the frame the segment will start on —
                        # it seeks as the slider moves (see set_clip_offset).
                        with ui.column().classes('w-full gap-1') as self.offset_section:
                            ui.label('Clip start offset').classes('text-caption')
                            with ui.row().classes('items-center w-full no-wrap').style(
                                'gap: 8px'
                            ):
                                self.clip_offset_slider = ui.slider(
                                    min=0, max=10, step=0.1, value=0,
                                ).props('dense').classes('flex-1')
                                self.clip_offset_label = ui.label('0.0s').classes(
                                    'text-caption'
                                )
                            self.offset_preview = ui.html('').classes('w-full')
                        self.offset_section.visible = False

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
        # Dragging the offset slider fires this continuously; app.py no-ops when
        # the frame-snapped value already matches, so loading a selection is safe.
        self.clip_offset_slider.on_value_change(self._emit_clip_offset_change)
        self.duration_input.on_value_change(self._emit_duration_change)
        self.duration_input.on('keydown.up.prevent', lambda: self._step_duration(+1))
        self.duration_input.on('keydown.down.prevent', lambda: self._step_duration(-1))

        # Install the Media-tab drag & drop listeners once for this client. The
        # message is queued until the socket connects, like any element update;
        # the listeners resolve zones at event time, so they work no matter when
        # the Load tab's panels mount.
        ui.run_javascript(_INSTALL_MEDIA_DROP_JS)

    def _build_media_drop_zone(self):
        """Wrap the Load tab's uploader in a drop target for clips dragged from
        the Media tab.

        The wrapper carries the ``media-drop-zone`` class that the document-
        level capture listeners (see :data:`_INSTALL_MEDIA_DROP_JS`) use to find
        the zone under a drag and highlight it; the Python listener then lets
        app.py assign the dropped clip to the segment. OS file drops are
        unaffected: Quasar's own uploader handling takes care of those."""
        zone = ui.element('div').classes('w-full media-drop-zone')
        zone.on('drop', lambda: self._on_media_drop())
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

    async def _on_media_drop(self) -> None:
        """A clip dragged from the Media tab was dropped on the Load-tab uploader."""
        if self._on_media_drop_cb is not None:
            result = self._on_media_drop_cb()
            # app.py's handler reads the drop payload back from the client; run it.
            if hasattr(result, '__await__'):
                await result

    def _emit_remove_clip(self) -> None:
        """The corner X on the Load-tab clip preview was clicked."""
        if self._on_remove_clip_cb is not None:
            self._on_remove_clip_cb()

    def _emit_remove_frame(self, which: str) -> None:
        if self._on_remove_frame_cb is not None:
            self._on_remove_frame_cb(which)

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

    def _emit_mirror_toggle(self, e) -> None:
        # Setting mirror_switch.value fires this too; app.py no-ops when the
        # stored flag already matches, so loading a selection is safe.
        if self._on_mirror_toggle_cb is not None:
            self._on_mirror_toggle_cb(bool(e.value))

    def _emit_mute_toggle(self, e) -> None:
        # Setting mute_switch.value fires this too; app.py no-ops when the
        # stored flag already matches, so loading a selection is safe.
        if self._on_mute_toggle_cb is not None:
            self._on_mute_toggle_cb(bool(e.value))

    def _emit_clip_offset_change(self, e) -> None:
        # Setting clip_offset_slider.value fires this too; app.py no-ops when the
        # frame-snapped offset already matches, so loading a selection is safe.
        if self._on_clip_offset_change_cb is not None and e.value is not None:
            self._on_clip_offset_change_cb(float(e.value))

    async def _on_analyze_beats(self) -> None:
        """Run the audio track's beat analysis (app.py's handler awaits it)."""
        if self._on_analyze_beats_cb is not None:
            result = self._on_analyze_beats_cb()
            # app.py's handler runs librosa off the event loop; await it.
            if hasattr(result, '__await__'):
                await result

    async def _on_expand_clip(self) -> None:
        """Stretch this segment to its clip's full media length."""
        if self._on_expand_clip_cb is not None:
            result = self._on_expand_clip_cb()
            # app.py's handler probes the file with ffprobe; await it.
            if hasattr(result, '__await__'):
                await result

    # -- public API -------------------------------------------------------
    @staticmethod
    def _set_thumb(img, url: str | None) -> None:
        # NiceGUI's image component crashes on a null src (compute_src calls
        # .startsWith), so clear to the empty-string default instead of None.
        img.source = url or ''
        img.visible = bool(url)

    def _set_clip_preview(self, url: str | None, mirror: bool = False,
                          kind: str = 'video') -> None:
        """Show the segment's current clip above the Load-tab uploader.

        Video clips get a first-frame thumbnail (preload="metadata" — no full
        download, same trick as the Media tab's video rows); audio clips get a
        native player instead, since there's no picture to show. Empty content
        when there's no clip, so a stale preview can't linger (and stop loading)
        after switching segments. A mirrored segment previews flipped, like
        everywhere else."""
        if url and kind == 'audio':
            self.clip_preview.content = (
                f'<audio controls src="{url}" '
                f'style="width:100%; background:#1a1a1e; border-radius:4px"></audio>'
            )
        elif url:
            flip = 'transform:scaleX(-1);' if mirror else ''
            self.clip_preview.content = (
                f'<video src="{url}" preload="metadata" muted playsinline '
                f'style="width:100%; height:140px; object-fit:contain; {flip}'
                f'background:#1a1a1e; border:1px solid #34343c"></video>'
            )
        else:
            self.clip_preview.content = ''
        self.clip_preview.visible = bool(url)

    def _set_offset_preview(self, url: str | None, offset: float,
                            mirror: bool = False) -> None:
        """Show the frame the segment will *start* on at the given clip offset —
        the loaded clip seeked to ``offset`` seconds via the media fragment
        (``#t=``), so no full download and no scripting needed for the initial
        load. Mirrored segments preview flipped, like everywhere else."""
        if url:
            flip = 'transform:scaleX(-1);' if mirror else ''
            self.offset_preview.content = (
                f'<video id="vp-offset-preview" src="{url}#t={offset:.3f}" '
                f'preload="metadata" muted playsinline '
                f'style="width:100%; height:140px; object-fit:contain; {flip}'
                f'background:#1a1a1e; border:1px solid #34343c"></video>'
            )
        else:
            self.offset_preview.content = ''

    def set_clip_offset(self, seconds: float) -> None:
        """Reflect the (frame-snapped) clip offset in the Edit tab: update the
        readout and seek the first-frame preview to it. The slider itself is
        already where the user dragged it; app.py calls this after saving so the
        preview lands on exactly the stored frame."""
        self.clip_offset_label.text = f'{seconds:.2f}s'
        ui.run_javascript(
            "(() => { const v = document.getElementById('vp-offset-preview');"
            f" if (v && v.readyState >= 1) v.currentTime = {seconds:.3f}; }})();"
        )

    def set_segment(self, view: dict) -> None:
        """Show the panel and populate it from a plain ``view`` dict.

        Expected keys (all optional): ``prompt``,
        ``start_image_url``, ``end_image_url``, ``clip_url``, ``status_text``,
        ``generate_busy``, ``history_options`` ({path: label}),
        ``show_start_copy``, ``show_end_copy``, ``duration``, ``mirror``,
        ``muted`` (the Edit tab's mute switch),
        ``kind`` ('video'/'audio' — the segment's track; audio segments hide
        the Generate tab and the mirror switch), ``clip_offset`` (seconds into
        the clip where playback starts) and ``clip_max_offset`` (the largest
        offset that still fits — None/0 hides the slider).
        """
        self.panel.visible = True

        # Audio-track segments have nothing to generate from (no frames, no
        # prompt): hide that tab entirely and make sure Load is the visible one.
        is_audio = view.get('kind') == 'audio'
        self.gen_tab.visible = not is_audio
        if is_audio and self.inner_tabs.value == self.gen_tab:
            self.inner_tabs.value = self.load_tab

        self._fps = view.get('fps') or 24.0
        if view.get('duration') is not None:
            self.duration_input.value = view['duration']

        # Setting this fires on_value_change; app.py no-ops when unchanged.
        self.prompt_input.value = view.get('prompt') or ''

        start_url = view.get('start_image_url')
        end_url = view.get('end_image_url')
        self._set_thumb(self.start_thumb, start_url)
        self._set_thumb(self.end_thumb, end_url)
        # The Load tab's preview shows the segment's current clip (if any),
        # flipped when the segment is mirrored. Setting mirror_switch.value
        # fires on_value_change; app.py no-ops when it already matches.
        has_clip = bool(view.get('clip_url'))
        self._set_clip_preview(view.get('clip_url'), bool(view.get('mirror')),
                               view.get('kind') or 'video')
        # The corner remove button only makes sense while a clip is loaded.
        self.clip_delete.visible = has_clip
        self.mirror_row.visible = not is_audio
        self.mirror_switch.value = bool(view.get('mirror'))
        # Setting this fires on_value_change; app.py no-ops when it already matches.
        self.mute_switch.value = bool(view.get('muted'))
        # Edit tab's clip-offset slider: only meaningful while a video clip is
        # loaded and the clip has more media than the segment shows. Setting the
        # value fires on_value_change; app.py no-ops when it already matches.
        max_offset = float(view.get('clip_max_offset') or 0)
        offset = min(float(view.get('clip_offset') or 0), max_offset)
        show_offset = (not is_audio and bool(view.get('clip_url'))
                       and max_offset > 1e-6)
        self.offset_section.visible = show_offset
        if show_offset:
            self.clip_offset_slider.min = 0
            self.clip_offset_slider.max = round(max_offset, 3)
            self.clip_offset_slider.value = offset
            self._set_offset_preview(view.get('clip_url'), offset,
                                     bool(view.get('mirror')))
            self.clip_offset_label.text = f'{offset:.2f}s'
        else:
            self.offset_preview.content = ''
        # Beat analysis only makes sense for audio segments; the full-length
        # expand works on any clip.
        self.analyze_beats_button.visible = is_audio
        # Corner delete buttons only make sense when a frame is set; the copy
        # buttons only when there is something to copy.
        self.start_delete.visible = bool(start_url)
        self.end_delete.visible = bool(end_url)
        self.start_copy.visible = bool(view.get('show_start_copy'))
        self.end_copy.visible = bool(view.get('show_end_copy'))

        history_opts = view.get('history_options') or {}
        self.history_select.options = history_opts
        self.history_select.value = None
        self.history_select.visible = bool(history_opts)

        self.set_status_text(view.get('status_text', 'Status: empty'))
        self.update_generate_button(bool(view.get('generate_busy')))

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
        }
        uploads[which].reset()

    def hide(self) -> None:
        self.panel.visible = False
