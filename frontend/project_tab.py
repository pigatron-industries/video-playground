"""The "Project" editor tab as a standalone widget.

Holds project-wide settings: the generation resolution and the track layout —
how many timeline rows (1-3) the project uses, plus the mirror-right option on
the second video track and the optional audio track. The list of presets stays
in ``app.py`` (single source of truth); this widget is handed the option labels
to display and reports the user's choices back via its callbacks.

Track-count changes are *validated* by app.py (shrinking below a non-empty
track is refused); when that happens it calls :meth:`set_tracks` to snap the
controls back to what's actually stored.
"""

from nicegui import ui


class ProjectTab:
    """Project settings panel — resolution dropdown, track count + mirror + audio."""

    def __init__(
        self,
        *,
        options=None,
        default_value=None,
        track_options=None,
        on_resolution_change=None,
        on_track_count_change=None,
        on_mirror_toggle=None,
        on_audio_toggle=None,
        on_keep_clip_audio_change=None,
    ) -> None:
        self._on_resolution_change_cb = on_resolution_change
        self._on_track_count_change_cb = on_track_count_change
        self._on_mirror_toggle_cb = on_mirror_toggle
        self._on_audio_toggle_cb = on_audio_toggle
        self._on_keep_clip_audio_change_cb = on_keep_clip_audio_change

        with ui.column().classes('gap-2 w-full').style(
            'height: 100%; overflow-y: auto; padding: 10px'
        ):
            ui.label('Project Settings').classes('text-subtitle2 text-grey')
            ui.label(
                'Resolution used when generating video clips.'
            ).classes('text-caption text-grey')
            self.resolution_select = ui.select(
                options=options or [],
                value=default_value,
            ).props('dense outlined dark').classes('w-full')

            # ---- track layout ------------------------------------------
            ui.label('Tracks').classes('text-subtitle2 text-grey q-mt-md')
            ui.label(
                'Timeline rows. Each track holds its own segments; side tracks '
                'play alongside the main video.'
            ).classes('text-caption text-grey')
            self.track_count_select = ui.select(
                options=track_options or {},
                value=None,
                label='Track count',
            ).props('dense outlined dark').classes('w-full')

            # Mirror-right only makes sense with at least two tracks (it turns
            # the right side into a flipped copy of the left one); hidden below
            # that. The switch is bound to the *second* track's flag.
            with ui.row().classes('items-center w-full gap-2') as self.mirror_row:
                self.mirror_switch = ui.switch(
                    'Mirror right video',
                    value=False,
                    on_change=self._emit_mirror,
                ).props('dense')
            self.mirror_row.visible = False

            # The audio track is an extra trailing row holding audio-only
            # segments (music, narration). Its clips are muxed into the final
            # export; it never appears in the picture composite.
            ui.label(
                'An extra timeline row for audio-only segments — its clips are '
                'mixed into the final video.'
            ).classes('text-caption text-grey')
            self.audio_switch = ui.switch(
                'Audio track',
                value=False,
                on_change=self._emit_audio,
            ).props('dense')

            # ---- sound ---------------------------------------------------
            # Keeping the clips' original sound mixes their audio tracks into
            # the final export alongside the audio track's bed; individual
            # segments can still be muted in the Segment tab's Edit panel.
            ui.label('Sound').classes('text-subtitle2 text-grey q-mt-md')
            ui.label(
                'Keep the original sound of the video clips in the final mix — '
                'each clip’s audio is mixed in alongside the audio track.'
            ).classes('text-caption text-grey')
            self.keep_clip_audio_switch = ui.switch(
                'Keep clip sound',
                value=False,
                on_change=self._emit_keep_clip_audio,
            ).props('dense')

        # Setting these fires the handlers below; app.py guards redundant saves.
        self.resolution_select.on_value_change(self._emit_resolution)
        self.track_count_select.on_value_change(self._emit_track_count)

    def _emit_resolution(self, e) -> None:
        if self._on_resolution_change_cb is not None:
            self._on_resolution_change_cb(e.value)

    def _emit_track_count(self, e) -> None:
        # Keep the mirror row in step with the new count right away; app.py may
        # still refuse the change and snap everything back via set_tracks().
        if isinstance(e.value, int):
            self.mirror_row.visible = e.value >= 2
        if self._on_track_count_change_cb is not None:
            self._on_track_count_change_cb(e.value)

    def _emit_mirror(self, e) -> None:
        if self._on_mirror_toggle_cb is not None:
            self._on_mirror_toggle_cb(bool(e.value))

    def _emit_audio(self, e) -> None:
        if self._on_audio_toggle_cb is not None:
            self._on_audio_toggle_cb(bool(e.value))

    def _emit_keep_clip_audio(self, e) -> None:
        # Setting keep_clip_audio_switch.value fires this too; app.py no-ops when
        # the stored flag already matches, so loading a project is safe.
        if self._on_keep_clip_audio_change_cb is not None:
            self._on_keep_clip_audio_change_cb(bool(e.value))

    def set_keep_clip_audio(self, value: bool) -> None:
        """Reflect the stored keep-clip-sound flag (e.g. on project load)."""
        self.keep_clip_audio_switch.value = bool(value)

    @property
    def resolution_value(self):
        return self.resolution_select.value

    def set_resolution(self, label: str) -> None:
        """Reflect a stored resolution in the dropdown (e.g. on project load)."""
        self.resolution_select.value = label

    def set_tracks(self, track_count: int, mirror_right: bool,
                   has_audio: bool | None = None) -> None:
        """Reflect the stored track layout (e.g. on project load, or to snap the
        controls back after app.py refused a change). Setting the values fires
        the callbacks; app.py no-ops when they match what's stored. ``has_audio``
        is optional — pass None to leave the audio switch untouched."""
        self.track_count_select.value = track_count
        self.mirror_row.visible = track_count >= 2
        self.mirror_switch.value = bool(mirror_right) and track_count >= 2
        if has_audio is not None:
            self.audio_switch.value = bool(has_audio)