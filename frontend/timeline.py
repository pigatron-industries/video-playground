from nicegui.element import Element


def timeline_height(visible_tracks: int) -> int:
    """Canvas height (px) the widget needs for N visible track rows.

    Mirrors the geometry constants in timeline.js (SEG_TOP + rows of SEG_H with
    ROW_GAP between them + bottom margin) so the app can size its container to
    fit exactly — the canvas is taller than a 1-track layout once more tracks
    are shown."""
    n = max(1, visible_tracks)
    return 56 + n * 64 + (n - 1) * 12 + 40


class Timeline(Element, component='timeline.js'):
    def __init__(self, *, tracks=None, segment_status=None, segment_prompts=None,
                 segment_thumbs=None, segment_audio=None, beats=None, energy=None,
                 structure=None, on_select=None, on_resize=None, on_reorder=None,
                 on_seek=None, on_clip_drop=None, on_file_drop=None,
                 on_beat_onset=None, on_boundary_move=None):
        super().__init__()
        # One row per track: {segments: [{id, duration}], hidden, kind}. Hidden
        # rows (e.g. the right video track while mirroring) stay in the list so
        # the track indices carried by events keep pointing at the right plan
        # track; ``kind`` ('video'/'audio') picks the row's label.
        self._props['tracks'] = tracks if tracks is not None else [{'segments': []}]
        self._props['segmentStatus'] = segment_status or {}    # segId -> status
        self._props['segmentPrompts'] = segment_prompts or {}  # segId -> has prompt
        self._props['segmentThumbs'] = segment_thumbs or {}    # segId -> clip URL
        # segId -> {'audio': bool, 'muted': bool} for segments whose clip carries
        # sound — the block draws a speaker icon (struck through when muted).
        self._props['segmentAudio'] = segment_audio or {}
        self._props['beats'] = beats                           # {bpm, beats: [t,...]} | None
        self._props['energy'] = energy                         # {sections: [{start,end,level}]} | None
        self._props['structure'] = structure                   # {boundaries: [t,...]} | None
        self._props['snapToBeat'] = False                      # snap resize edges to beats
        self._props['selected'] = None                         # {'track': int, 'id': str|None} | None
        self._props['cursor'] = None                           # playhead time (s) | None
        if on_select:
            self.on('select', on_select)    # e.args = {'track': int, 'id': str | None}
        if on_resize:
            self.on('resize', on_resize)    # e.args = {'track': int, 'id': str, 'duration': float}
        if on_reorder:
            self.on('reorder', on_reorder)  # e.args = {'track': int, 'src_track': int, 'from': int, 'to': int}
        if on_seek:
            self.on('seek', on_seek)        # e.args = {'t': float} — ruler scrub
        if on_clip_drop:
            self.on('clipdrop', on_clip_drop)  # e.args = {'track': int, 'id': str, 'name': str}
        if on_file_drop:
            self.on('filedrop', on_file_drop)  # e.args = {'track': int, 'id': str|None, 'names': [str], 'slot': int|None}
        if on_beat_onset:
            self.on('beatonset', on_beat_onset)  # e.args = {'index': int, 't': float} — Cmd-clicked beat tick
        if on_boundary_move:
            self.on('boundarymove', on_boundary_move)  # e.args = {'index': int, 't': float} — dragged section-change line

    def load(self, tracks, statuses, prompts, thumbs=None, audio=None):
        """Replace everything in one round trip."""
        self._props['tracks'] = tracks
        self._props['segmentStatus'] = dict(statuses)
        self._props['segmentPrompts'] = dict(prompts)
        if thumbs is not None:
            self._props['segmentThumbs'] = dict(thumbs)
        if audio is not None:
            self._props['segmentAudio'] = dict(audio)
        self.update()

    def set_tracks(self, tracks):
        self._props['tracks'] = tracks
        self.update()

    def sync_tracks(self, tracks):
        # Keep the prop in step with what the widget already has, without pushing it back.
        self._props['tracks'] = tracks

    def set_segment_statuses(self, mapping):
        self._props['segmentStatus'] = dict(mapping)
        self.update()

    def set_segment_prompts(self, mapping):
        self._props['segmentPrompts'] = dict(mapping)
        self.update()

    def set_segment_status(self, seg_id, status):
        self._props['segmentStatus'] = {**self._props['segmentStatus'], seg_id: status}
        self.update()

    def set_segment_thumb(self, seg_id, url):
        """Point one segment's timeline thumbnail at its clip ``url``; a falsy
        url clears it (the widget releases the video and repaints)."""
        thumbs = dict(self._props['segmentThumbs'])
        if url:
            thumbs[seg_id] = url
        else:
            thumbs.pop(seg_id, None)
        self._props['segmentThumbs'] = thumbs
        self.update()

    def set_segment_audio(self, mapping):
        """Replace the whole segment-audio map (``{segId: {'audio', 'muted'}}``)."""
        self._props['segmentAudio'] = dict(mapping)
        self.update()

    def set_segment_audio_for(self, seg_id, info):
        """Update one segment's speaker-icon state; ``None`` clears it (the clip
        has no sound — or none was confirmed)."""
        audio = dict(self._props['segmentAudio'])
        if info:
            audio[seg_id] = info
        else:
            audio.pop(seg_id, None)
        self._props['segmentAudio'] = audio
        self.update()

    def select(self, track_idx, seg_id=None):
        """Highlight a segment (and its track), or just the track when ``seg_id``
        is None. ``track_idx=None`` clears the highlight entirely."""
        self._props['selected'] = (None if track_idx is None
                                   else {'track': int(track_idx), 'id': seg_id})
        self.update()

    def set_cursor(self, t):
        """Move the playhead to ``t`` seconds (None hides it). While the user is
        scrubbing the ruler the widget keeps its own local value until this one
        converges with it, so pushes never make the playhead flicker back."""
        self._props['cursor'] = None if t is None else float(t)
        self.update()

    def set_beats(self, beats):
        """Push beat markers to the ruler. ``beats`` is ``{bpm, beats: [t,...]}``
        (with an optional ``onset`` index of the bar-1 beat) or None to clear
        them."""
        self._props['beats'] = beats
        self.update()

    def set_energy(self, energy):
        """Push the energy banding to the ruler's strip. ``energy`` is
        ``{sections: [{start, end, level}]}`` (level in low/mid/high) or None to
        clear it."""
        self._props['energy'] = energy
        self.update()

    def set_structure(self, structure):
        """Push structural section boundaries. ``structure`` is
        ``{boundaries: [t,...]}`` (times in seconds where the music changes) or
        None to clear them."""
        self._props['structure'] = structure
        self.update()

    def set_snap_to_beat(self, enabled: bool):
        """Turn beat snapping on/off. While on, dragging a segment's right edge
        locks it to the nearest beat within the snap radius (see timeline.js)."""
        self._props['snapToBeat'] = bool(enabled)
        self.update()