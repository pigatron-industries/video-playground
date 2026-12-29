// Live multi-track preview compositor for NiceGUI (loaded via
// `Element, component='compositor.js'`).
//
// Python owns the plan; this widget owns playback. Props in: slots ([{label,
// mirror, segments:[{id, duration, url, status, mirror, clipStart}]})] — one slot per
// visible track in display order (left / main / right thirds), each segment
// carrying its clip URL (null until rendered), render status, per-segment
// mirror flag and clipStart (seconds into the clip file where playback starts;
// 0/absent plays from the top); audio is the soundtrack payload ({segments:[...]} | null) for
// the hidden <audio> element; frame is the project frame's dimensions
// ({width, height} | null) — when set, the slot area keeps that aspect ratio so
// the live preview crops exactly like the rendered composite; cursor is an external
// seek target {t, seq} — seq makes every push distinct so re-seeking to the
// same time still lands. Events out: 'tick' ({t}) while playing, so app.py can
// drive the timeline playhead. The widget also broadcasts its clock locally on
// window ('vp-playhead', detail {t}) on every change — playback frames, seeks,
// boundary swaps — so timeline.js can follow at 60 fps without a server round
// trip; the 'tick' event remains the authoritative (throttled) sync path.
//
// Tracks run concurrently from t=0 within their own row, so one global time
// maps directly onto every slot: find the segment whose span contains t and
// show that clip seeked to t - start. Scrubbing is instant — nothing is
// pre-rendered; crossing a segment boundary just swaps src. A track past its
// last segment freezes on its final frame. Flipping composes slot-level and
// per-segment mirror flags with XOR (two flips cancel): a mirrored segment in
// a mirror-right slot shows unflipped there while the left shows it flipped,
// so the right side stays a mirror image of the left.
//
// During playback each slot's element plays natively (video.play()) on its own
// decoder — the rAF clock only advances the playhead and corrects: it swaps src
// at segment boundaries and re-seeks an element that has drifted more than
// SEEK_EPS, so steady-state playback involves no per-frame seeking.
//
// The audio track rides along as a soundtrack payload ({segments:[...]} | null):
// one hidden <audio> element plays its clips on the same global clock — boundary
// swaps and drift correction mirror the video slots, minus any picture. The
// toolbar's mute toggle silences it without pausing playback.

const SEEK_EPS = 0.5;      // native playback only re-seeks past this much drift
const TICK_MS = 200;       // playhead-follow emit interval while playing
const TIME_TEXT_MS = 100;  // toolbar time readout refresh interval

const round3 = v => Math.round(v * 1000) / 1000;

export default {
  template: `
    <div style="width:100%;height:100%;display:flex;flex-direction:column;
                background:#1a1a1e;box-sizing:border-box">
      <div style="display:flex;align-items:center;gap:6px;padding:4px 8px;
                  border-bottom:1px solid #34343c;flex-shrink:0">
        <button @click="togglePlay" :title="playing ? 'Pause' : 'Play'"
                style="background:#2b2b31;color:#c9c9d2;border:1px solid #3a3a42;
                       border-radius:6px;width:30px;height:24px;font-size:10px;
                       cursor:pointer;line-height:1;padding:0">
          {{ playing ? '❚❚' : '▶' }}
        </button>
        <button @click="loop = !loop" title="Loop playback"
                style="background:#2b2b31;border:1px solid #3a3a42;border-radius:6px;
                       width:30px;height:24px;font-size:13px;cursor:pointer;line-height:1;padding:0"
                :style="{color: loop ? '#4dd0e1' : '#c9c9d2',
                         borderColor: loop ? '#4dd0e1' : '#3a3a42'}">↻</button>
        <button v-if="hasAudio" @click="toggleMute" :title="muted ? 'Unmute' : 'Mute'"
                style="background:#2b2b31;border:1px solid #3a3a42;border-radius:6px;
                       width:30px;height:24px;font-size:12px;cursor:pointer;line-height:1;padding:0"
                :style="{color: muted ? '#55555e' : '#c9c9d2'}">
          {{ muted ? '🔇' : '🔊' }}
        </button>
        <span style="margin-left:auto;color:#8b8b95;font-size:12px;
                     font-variant-numeric:tabular-nums">{{ timeText }}</span>
      </div>
      <!-- The soundtrack: no picture, just sound on the same global clock. -->
      <audio ref="audio" preload="auto" style="display:none"
             @loadedmetadata="onAudioMeta"></audio>
      <div v-if="!slotList.length"
           style="flex:1;display:flex;align-items:center;justify-content:center;
                  color:#55555e;font-size:13px">
        Open a project to preview it here.
      </div>
      <div v-else style="flex:1;display:flex;align-items:center;justify-content:center;
                          min-height:0;padding:6px;background:#000">
        <!-- The slot area keeps the project frame's aspect ratio (letterboxed in
             black when the panel doesn't match), so each slot's cover crop
             matches what the rendered composite will show. Without a frame it
             fills the panel as before. -->
        <div :style="frameStyle"
             style="display:flex;gap:1px;background:#000">
          <div v-for="(slot, i) in slotList" :key="i"
               style="position:relative;flex:1 1 0;min-width:0;display:flex;
                      background:#000;border-radius:4px;overflow:hidden">
            <video ref="videos" muted playsinline preload="auto"
                   @loadedmetadata="onMeta"
                   :style="{width:'100%',height:'100%',objectFit:'cover',
                            transform: flips[i] ? 'scaleX(-1)' : 'none'}"></video>
            <div v-if="overlays[i]"
                 style="position:absolute;inset:0;display:flex;align-items:center;
                       justify-content:center;color:#8b8b95;font-size:12px;text-align:center;
                       padding:8px;background:rgba(17,17,17,0.72)">
              {{ overlays[i] }}
            </div>
            <div style="position:absolute;top:4px;left:6px;color:#c9c9d2;font-size:10px;
                        background:rgba(0,0,0,0.55);padding:1px 6px;border-radius:8px;
                        pointer-events:none">
              {{ slot.label }}
            </div>
          </div>
        </div>
      </div>
    </div>
  `,

  props: {
    slots:  { type: Array,  default: () => [] },  // [{label, mirror, segments}]
    audio:  { type: Object, default: null },      // {segments:[...]} | null — soundtrack
    cursor: { type: Object, default: null },      // {t, seq} | null — external seek target
    frame:  { type: Object, default: null },      // {width, height} | null — project frame dims
  },

  data() {
    return {
      playing: false,
      loop: false,
      muted: false,               // soundtrack mute toggle (toolbar button)
      t: 0,                       // the one global playhead time (seconds)
      timeText: '0.0s / 0.0s',
      overlays: [],               // per-slot placeholder text (null = show video)
      flips: [],                  // per-slot horizontal-flip state (XOR of slot + segment mirror)
      lastCursorSeq: -1,          // highest cursor.seq already applied
      _frameGen: 0,               // playback-loop generation (see togglePlay)
    };
  },

  computed: {
    slotList() { return this.slots || []; },
    // The soundtrack's segments laid end to end — same shape as a video slot's.
    audioLayout() {
      const segs = (this.audio && this.audio.segments) || [];
      return segs.length ? this.layoutOf({ segments: segs }) : [];
    },
    hasAudio() { return this.audioLayout.length > 0; },
    // Playback runs until the longest track ends — picture or sound.
    maxEnd() {
      let m = 0;
      for (const s of this.slotList) m = Math.max(m, this.endOf(s));
      const al = this.audioLayout;
      if (al.length) m = Math.max(m, al[al.length - 1].end);
      return m;
    },
    // Sizing for the slot area: with a project frame it keeps that aspect ratio
    // inside the panel — height fills first and width follows the ratio, clamped
    // by max-width (the browser transfers the clamp back through the ratio), so
    // the box always fits and stays centered. Without one it fills the panel.
    frameStyle() {
      const f = this.frame;
      if (!f || !f.width || !f.height) return { width: '100%', height: '100%' };
      return { aspectRatio: `${f.width} / ${f.height}`,
               height: '100%', maxWidth: '100%' };
    },
  },

  watch: {
    slots: {
      handler(v) {
        const next = JSON.stringify(v || []);
        if (next === this._slotsJson) return;  // echo guard — nothing actually changed
        this._slotsJson = next;
        // Content can shrink under the playhead (deletes, shorter segments):
        // pull it back so the preview doesn't sit past the end.
        if (this.t > this.maxEnd) { this.t = this.maxEnd; this.broadcastTime(); }
        // Watchers run *before* the re-render, so the video elements for a new
        // slot count don't exist yet — apply once the DOM has caught up.
        this.$nextTick(() => this.applyAll(true));
        this.refreshTimeText();
      },
      immediate: true,
      deep: true,
    },
    audio() {
      // Soundtrack-only change (slots untouched): re-apply so a new clip or a
      // resized segment lands under the playhead right away.
      this.applyAudio(true);
    },
    cursor(v) {
      if (!v || v.seq === undefined || v.seq <= this.lastCursorSeq) return;
      this.lastCursorSeq = v.seq;
      const t = Math.max(0, Math.min(Number(v.t) || 0, this.maxEnd));
      if (Math.abs(t - this.t) < 0.01 && !this.playing) return;  // already there
      this.t = t;
      this.broadcastTime();  // timeline follows the seek immediately
      this.$nextTick(() => this.applyAll(true));  // see the slots watcher note
      this.refreshTimeText();
    },
  },

  mounted() {
    this.applyAll(true);
    this.refreshTimeText();
  },

  beforeUnmount() {
    this.stopPlayback(false);
  },

  methods: {
    // ---- layout -----------------------------------------------------------
    // One slot's segments laid end to end from t=0 within that track.
    layoutOf(slot) {
      let t = 0;
      return (slot.segments || []).map(s => {
        const start = t;
        t = round3(t + s.duration);
        return { ...s, start, end: t };
      });
    },

    endOf(slot) {
      const l = this.layoutOf(slot);
      return l.length ? l[l.length - 1].end : 0;
    },

    // The segment of one slot covering global time t (with its local offset),
    // or null when t is past the track's end.
    targetFor(slot, t) {
      for (const s of this.layoutOf(slot)) {
        if (t >= s.start && t < s.end - 1e-6) return { ...s, offset: t - s.start };
      }
      return null;
    },

    // ---- applying time to the video elements ------------------------------
    blank(v) {
      v.pause();
      if (v._curSrc) {
        v.removeAttribute('src');
        v.load();
        v._curSrc = null;
        v._pendingSeek = null;
      }
    },

    applyAll(hard) {
      const vids = this.$refs.videos || [];
      const overlays = [];
      const flips = [];
      this.slotList.forEach((slot, i) => {
        const v = vids[i];
        if (!v) { overlays.push(null); flips.push(false); return; }
        const segs = slot.segments || [];
        if (!segs.length) {
          this.blank(v);
          overlays.push('No segments');
          flips.push(Boolean(slot.mirror));
          return;
        }
        const target = this.targetFor(slot, this.t);
        // Effective flip: the slot's mirror flag composed with the shown
        // segment's own mirror flag (XOR — two flips cancel). A mirrored
        // segment in a mirror-right slot therefore shows unflipped there and
        // flipped on the left, keeping the right side a mirror image of the
        // left. Past the track's end the frozen last frame decides.
        const shown = target || segs[segs.length - 1];
        flips.push(Boolean(slot.mirror) !== Boolean(shown && shown.mirror));
        if (target == null) {
          // Past this track's end: freeze on the last frame when it was showing
          // something, otherwise stay blank.
          if (!v._curSrc) overlays.push('—');
          else { v.pause(); overlays.push(null); }
          return;
        }
        if (!target.url) {
          this.blank(v);
          const st = target.status;
          overlays.push(st === 'queued' || st === 'rendering' ? 'Rendering…'
                        : st === 'error' ? 'Render failed' : 'No clip yet');
          return;
        }
        overlays.push(null);
        // Where playback starts within the clip file (its per-segment offset),
        // added to the position inside this segment on the timeline.
        const base = Number(target.clipStart) || 0;
        if (v._curSrc !== target.url) {
          // Boundary crossed (or a fresh clip): swap src and seek once the new
          // file's metadata lands.
          v.setAttribute('src', target.url);
          v._curSrc = target.url;
          v._pendingSeek = Math.max(0, Math.min(base + target.offset, target.duration));
          v.load();
        } else {
          const want = Math.max(0, Math.min(base + target.offset, target.duration));
          if (hard || Math.abs(v.currentTime - want) > SEEK_EPS) {
            if (v.readyState >= 1) v.currentTime = want;
            else v._pendingSeek = want;
          }
        }
        if (this.playing) {
          // Native playback: resume anything that should be running but isn't.
          // Freshly swapped srcs are handled by onMeta instead — playing an
          // unloaded element would flash frame 0 before the pending seek lands.
          // Ended clips stay frozen until the boundary swap replaces them (a
          // clip can run a frame short of its segment's duration).
          if (v._curSrc === target.url && !v.ended && v.paused && v.readyState >= 1) {
            v.play().catch(() => {});
          }
        } else {
          v.pause();
        }
      });
      // Only replace the overlay/flip arrays when they actually changed — this
      // runs every animation frame during playback.
      const nextJson = JSON.stringify(overlays);
      if (nextJson !== this._overlayJson) {
        this._overlayJson = nextJson;
        this.overlays = overlays;
      }
      const flipsJson = JSON.stringify(flips);
      if (flipsJson !== this._flipsJson) {
        this._flipsJson = flipsJson;
        this.flips = flips;
      }
      // The soundtrack follows the same clock — boundary swaps, drift
      // correction and play/pause all happen here too.
      this.applyAudio(hard);
    },

    onMeta(e) {
      // A seek requested before the new clip's metadata existed can land now.
      const v = e.target;
      if (v._pendingSeek != null) {
        try { v.currentTime = Math.min(v._pendingSeek, v.duration || Infinity); } catch (_) { /* not seekable yet */ }
        v._pendingSeek = null;
      }
      // A boundary swap during playback lands here: start the new clip at the
      // offset the global clock expects.
      if (this.playing && v.paused) v.play().catch(() => {});
    },

    // ---- soundtrack ---------------------------------------------------------
    // The audio track plays on one hidden <audio> element driven by the same
    // global clock as the video slots: boundary src swaps, drift correction and
    // play/pause all mirror applyAll's per-slot logic, minus any picture.
    // Muting just flips the element's muted flag — its position stays in step
    // with the clock either way, so unmuting is instant.
    applyAudio(hard) {
      const a = this.$refs.audio;
      if (!a) return;
      const segs = (this.audio && this.audio.segments) || [];
      if (!segs.length) { this.blank(a); return; }
      const target = this.targetFor({ segments: segs }, this.t);
      if (target == null) {
        // Past the soundtrack's end: silence (src kept, so resuming is instant).
        a.pause();
        return;
      }
      if (!target.url) { this.blank(a); return; }  // no clip yet — silence
      // Same clip-offset rule as the video slots: start inside the file at the
      // segment's offset plus its position on the timeline.
      const base = Number(target.clipStart) || 0;
      if (a._curSrc !== target.url) {
        // Boundary crossed (or a fresh clip): swap src and seek once the new
        // file's metadata lands.
        a.setAttribute('src', target.url);
        a._curSrc = target.url;
        a._pendingSeek = Math.max(0, Math.min(base + target.offset, target.duration));
        a.load();
      } else {
        const want = Math.max(0, Math.min(base + target.offset, target.duration));
        if (hard || Math.abs(a.currentTime - want) > SEEK_EPS) {
          if (a.readyState >= 1) a.currentTime = want;
          else a._pendingSeek = want;
        }
      }
      if (this.playing) {
        // Resume anything that should be running but isn't. Ended clips stay
        // silent until the boundary swap replaces them (a clip can run short of
        // its segment's duration).
        if (a._curSrc === target.url && !a.ended && a.paused && a.readyState >= 1) {
          a.play().catch(() => {});
        }
      } else {
        a.pause();
      }
    },

    onAudioMeta(e) {
      // Same as onMeta for the video slots: land a pre-metadata seek, then
      // resume if playback is running.
      const a = e.target;
      if (a._pendingSeek != null) {
        try { a.currentTime = Math.min(a._pendingSeek, a.duration || Infinity); } catch (_) { /* not seekable yet */ }
        a._pendingSeek = null;
      }
      if (this.playing && a.paused) a.play().catch(() => {});
    },

    toggleMute() {
      this.muted = !this.muted;
      const a = this.$refs.audio;
      if (a) a.muted = this.muted;
    },

    // ---- playback ----------------------------------------------------------
    // Broadcast the global clock locally so timeline.js can follow at frame
    // rate without waiting for the throttled 'tick' → Python → prop round trip.
    broadcastTime() {
      window.dispatchEvent(new CustomEvent('vp-playhead', { detail: { t: this.t } }));
    },

    togglePlay() {
      if (this.playing) { this.stopPlayback(true); return; }
      if (!this.maxEnd) return;  // nothing to play
      if (this.t >= this.maxEnd - 1e-6) {  // finished earlier — replay from the top
        this.t = 0;
        this.broadcastTime();
        this.applyAll(true);
      }
      this.playing = true;
      this._lastFrame = performance.now();
      this._lastTick = 0;
      // Start/resume every slot's element now rather than waiting for the first
      // animation frame (applyAll plays anything that should be running).
      this.applyAll(false);
      // The playback clock rides a timer, not requestAnimationFrame: Firefox
      // throttles rAF to a few Hz on this page (while setInterval keeps firing
      // at ~60Hz), and the playhead is only as smooth as this clock. A 16ms
      // interval also runs at display-ish rate in Chrome (~62Hz).
      //
      // Generation guard: every start bumps _frameGen and stamps it into the
      // scheduled callback. If two loops ever end up running (a stale interval
      // from a previous session, or a second component instance), only the one
      // carrying the current generation advances the clock — older ones return
      // immediately and stop rescheduling, so t can never be driven twice.
      const gen = ++this._frameGen;
      clearInterval(this._frameTimer);
      this._frameTimer = setInterval(() => {
        if (gen !== this._frameGen) return;  // superseded — drop this loop
        this._frame(performance.now());
      }, 16);
    },

    _frame(now) {
      if (!this.playing) return;
      const dt = (now - this._lastFrame) / 1000;
      this._lastFrame = now;
      this.t += dt;
      if (this.t >= this.maxEnd) {
        if (this.loop) {
          this.t = 0;
          this.applyAll(true);
        } else {
          this.t = this.maxEnd;
          this.stopPlayback(true);
          return;
        }
      }
      // Elements play natively; this only swaps src at segment boundaries,
      // corrects elements that drifted past SEEK_EPS, and resumes paused ones.
      this.applyAll(false);
      // The timeline playhead follows this clock locally every frame — no
      // server round trip (the throttled 'tick' below stays the sync path).
      this.broadcastTime();
      if (now - (this._lastText || 0) > TIME_TEXT_MS) {
        this.refreshTimeText();
        this._lastText = now;
      }
      if (now - this._lastTick > TICK_MS) {
        this._lastTick = now;
        this.$emit('tick', { t: round3(this.t) });
      }
      // Driven by _frameTimer (setInterval), not rAF — see togglePlay.
    },

    stopPlayback(emitFinal) {
      const wasPlaying = this.playing;
      this.playing = false;
      // Bump the generation so any stale loop still holding an old handle drops
      // out on its next tick instead of keeping the clock (and broadcasts) alive.
      this._frameGen = (this._frameGen || 0) + 1;
      clearInterval(this._frameTimer);
      for (const v of this.$refs.videos || []) v.pause();
      const a = this.$refs.audio;
      if (a) a.pause();
      this.refreshTimeText();
      this.broadcastTime();  // settle the timeline playhead on the final position
      if (emitFinal && wasPlaying) this.$emit('tick', { t: round3(this.t) });
    },

    refreshTimeText() {
      this.timeText = `${this.t.toFixed(1)}s / ${this.maxEnd.toFixed(1)}s`;
    },
  },
};