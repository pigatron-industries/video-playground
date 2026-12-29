from nicegui.element import Element


class Compositor(Element, component='compositor.js'):
    """Live multi-track preview: one video slot per visible track (left / main
    / right thirds), all driven by a single global playhead time.

    Python owns the plan and pushes slot payloads (see app.slots_payload);
    the widget owns playback — seeking, boundary src swaps, mirror flipping and
    the play/pause/loop toolbar are all client-side. The only event it emits is
    ``tick {t}`` while playing, which app.py forwards to the timeline so the
    playhead follows along.

    The audio track rides along as a soundtrack payload (see app.audio_payload):
    a hidden <audio> element plays its clips on the same global clock — no
    picture slot, just sound synced to the preview."""

    def __init__(self) -> None:
        super().__init__()
        self._props['slots'] = []
        # {segments:[...]} | None — the soundtrack payload (app.audio_payload).
        self._props['audio'] = None
        # {width, height} | None — the project frame's dimensions; the widget
        # letterboxes its slot area to this aspect ratio so the live preview
        # crops exactly like the rendered composite. None fills the panel.
        self._props['frame'] = None
        # {t, seq}: seq makes every seek push distinct, so re-seeking to a time
        # the widget already sits at still lands (its internal clock may have
        # moved on via playback since).
        self._seek_seq = 0
        self._props['cursor'] = {'t': 0.0, 'seq': 0}

    def load(self, slots, cursor: float | None = None) -> None:
        """Replace the slot payload (and optionally re-seek) in one round trip."""
        self._props['slots'] = list(slots)
        if cursor is not None:
            self.seek(cursor)
        else:
            self.update()

    def set_slots(self, slots) -> None:
        """Push a fresh slot payload — e.g. after a clip finished rendering."""
        self._props['slots'] = list(slots)
        self.update()

    def set_audio(self, audio) -> None:
        """Push the soundtrack payload (app.audio_payload): None silences it."""
        self._props['audio'] = audio
        self.update()

    def set_frame(self, width: int | None, height: int | None) -> None:
        """Push the project frame's dimensions so the preview area keeps its
        aspect ratio; (None, None) lets it fill the panel instead."""
        if width and height:
            self._props['frame'] = {'width': int(width), 'height': int(height)}
        else:
            self._props['frame'] = None
        self.update()

    def seek(self, t: float) -> None:
        """Move the playhead to ``t`` seconds (clamped client-side to the
        longest track)."""
        self._seek_seq += 1
        self._props['cursor'] = {'t': round(float(t), 3), 'seq': self._seek_seq}
        self.update()