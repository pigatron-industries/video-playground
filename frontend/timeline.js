// Timeline widget for NiceGUI (loaded via `Element, component='timeline.js'`).
//
// Python owns the state. Props in: tracks ([{segments: [{id, duration, clipDur,
// clipOff}], hidden}]) — one row per track, each an ordered list of segments laid
// end to end from t=0
// *within that row*; hidden rows (e.g. the right track while mirroring) stay in
// the array so event track indices keep pointing at the right plan track.
// segmentStatus / segmentPrompts / segmentThumbs / segmentAudio are flat maps keyed by
// segment id (ids are unique project-wide); segmentThumbs maps an id to a clip URL whose
// first frame is drawn as a small chip on the left of the block; segmentAudio maps an id
// to {audio, muted} for clips that carry sound — a speaker icon at the block's right edge
// (struck through while muted). beats carries
// {bpm, beats:[t,...], onset?} for the ruler's beat ticks — ``onset`` is the
// index of the beat that starts bar 1 (the downbeat estimate counts every 4th
// beat from it; Cmd/Option-click a tick to set it, see 'beatonset' below); energy carries
// {sections:[{start,end,level}]} for the loudness strip under the ruler;
// structure carries {boundaries:[t,...]} for the dashed section-change lines. selected is
// {track, id} or null — clicks highlight optimistically (localSelected) and the prop echo
// confirms or corrects it; Python-initiated changes (keyboard nav, stale ids) arrive here. cursor is the playhead
// time in seconds (or null to hide it) — dragging the ruler band moves it
// locally and emits 'seek' (throttled while dragging, always on release).
// Events out: 'select' ({track, id}), 'resize' ({track, id, duration}),
// 'reorder' ({track, src_track, from, to}) — 'track'/'to' are the destination
// row and slot; when a drag crosses rows, 'src_track' differs from 'track'.
// 'seek' ({t}), 'beatonset' ({index, t}) — Cmd/Option-click on a beat tick marks
// that detected beat as the onset (bar 1); Python remembers it and re-phases the
// downbeat ticks from there. 'boundarymove' ({index, t}) — a dashed section-change
// line was grabbed on the energy strip between the ruler and the track rows and
// dragged to time ``t``; Python stores the new boundary list.
// 'clipdrop' ({track, id, name}),
// 'filedrop' ({track, id, names, slot}) — names are the stored clip filenames in drop
// order; Python assigns them to the target segment and each one to its right. When
// an OS file drag hovers near a slot boundary (``slot`` set), dropping instead
// creates one new segment per file inserted at that point on the track.
// Continuous mousemove while dragging stays local to the widget; only settled
// actions (mouseup after a drag, clicking) emit events — seeks are the
// exception, streamed so the compositor preview can follow the scrub.

const PPS = 40;
const LEFT = 56;         // gutter width — room for the track labels
const RULER_Y = 28;
const SEG_TOP = 56;      // top of the first row
const SEG_H = 64;
const ROW_GAP = 12;      // vertical gap between rows
const EDGE_TOL = 10;      // grab tolerance (px) for a segment's right edge
const SNAP_TOL_PX = 12;   // beat-snap radius (px): edges within this of a beat lock to it
const ONSET_TOL_PX = 8;   // Cmd/Option-click radius (px) for grabbing a beat tick as the onset
const BND_TOL_PX = 6;     // grab tolerance (px) for a section-change line
const DROP_INSERT_TOL_PX = 12; // OS file drag within this of a slot boundary inserts new segments there
const MIN_DURATION = 0.5; // keep in sync with backend/plan_ops.py
const MIN_VISIBLE = 30;   // the ruler always spans at least this many seconds
const TAIL_PAD = 20;      // empty room after the last segment (seconds)
const SEEK_EMIT_MS = 80;  // throttle for 'seek' events streamed while scrubbing
const THUMB_MIN_W = 40;   // blocks narrower than this skip the clip thumbnail
const THUMB_W = 32;       // width of the first-frame chip inside a block
const THUMB_PAD = 4;      // inset between the chip and the block's edges
// Concurrent thumbnail video loads. Loading every clip at once meant dozens of
// <video> elements each buffering whole ~10MB files: decoder slots ran out, the
// browser stalled its media pipeline, and thumbnails — plus the preview window's
// own clips — trickled in behind the flood. A small queue keeps everything
// moving; metadata-only preload makes each fetch tiny either way.
const THUMB_MAX_ACTIVE = 4;

// Row labels by track position (index 0 = main, 1 = left/side, 2 = right/side).
const TRACK_LABELS = ['Main', 'Left', 'Right'];

const round1 = v => Math.round(v * 10) / 10;
const round3 = v => Math.round(v * 1000) / 1000;

const SEG_COLORS = {
  empty:     { fill: 'rgba(91,140,255,0.10)', stroke: 'rgba(91,140,255,0.45)', text: '#8b8b95' },
  queued:    { fill: 'rgba(224,179,65,0.15)', stroke: 'rgba(224,179,65,0.60)', text: '#e0b341' },
  rendering: { fill: 'rgba(224,179,65,0.30)', stroke: 'rgba(224,179,65,0.90)', text: '#e0b341' },
  done:      { fill: 'rgba(63,185,80,0.18)',  stroke: 'rgba(63,185,80,0.70)',  text: '#3fb950' },
  error:     { fill: 'rgba(248,81,73,0.16)',  stroke: 'rgba(248,81,73,0.70)',  text: '#f85149' },
};

// Energy banding (the strip under the ruler): a warm intensity ramp — quiet
// passages stay dim slate, loud ones glow red.
const ENERGY_COLORS = {
  low:  'rgba(100,116,139,0.45)',
  mid:  'rgba(251,146,60,0.55)',
  high: 'rgba(239,68,68,0.75)',
};
const ENERGY_BAND_H = 8;    // height of the energy strip below the ruler

export default {
  template: `
    <div ref="wrap"
         style="width:100%;height:100%;overflow-x:auto;overflow-y:hidden;
                display:flex;align-items:center;background:#1a1a1e;box-sizing:border-box"
         @dragover.capture="onDragOver" @dragleave.capture="onDragLeave" @drop.capture="onDrop">
      <div ref="stage" style="position:relative;flex-shrink:0;line-height:0">
        <!-- The playhead is drawn into this canvas via a narrow strip redraw
             (drawPlayheadCanvas) — see the drawing section below. -->
        <canvas ref="canvas"
                style="display:block;cursor:default"
                @mousedown="onDown" @mousemove="onMove" @click="onClick"></canvas>
      </div>
    </div>
  `,

  props: {
    tracks:         { type: Array,  default: () => [] },   // [{segments:[{id,duration,clipDur,clipOff}], hidden}]
    segmentStatus:  { type: Object, default: () => ({}) }, // segment id -> status
    segmentPrompts: { type: Object, default: () => ({}) }, // segment id -> has prompt
    segmentThumbs:  { type: Object, default: () => ({}) }, // segment id -> clip URL (thumbnail)
    segmentAudio:   { type: Object, default: () => ({}) }, // segment id -> {audio, muted} — speaker icon at the block's right edge
    beats:          { type: Object, default: null },       // {bpm, beats:[t,...]} | null
    energy:         { type: Object, default: null },       // {sections:[{start,end,level}]} | null
    structure:      { type: Object, default: null },       // {boundaries:[t,...]} | null
    snapToBeat:     { type: Boolean, default: false },     // snap resize edges to beats
    selected:       { type: Object, default: null },       // {track, id} | null
    cursor:         { type: Number, default: null },       // playhead time (s) | null
  },

  data() {
    return {
      trackList: [],         // local working copy (mirrors props.tracks)
      // Edge-resize drag: the segment whose right edge is grabbed.
      resizeId: null,
      resizeTrack: -1,       // plan index of the track being resized
      resizeStart: 0,        // that segment's start time (fixed while resizing)
      resizeOffsetX: 0,
      resizeMoved: false,
      // Reorder drag: a block is grabbed (segDragFrom >= 0) and becomes
      // "engaged" once the pointer moves past a small threshold (so a plain
      // click still selects). dropIndex is the boundary the pointer is nearest
      // on the target row (insertion indicator); dropTo is the slot it will
      // occupy there. Moving the pointer onto another row turns the drag into
      // a cross-track move: dropTrack follows the hovered row, and the segment
      // lands between that row's segments (pushing them right).
      segDragFrom: -1,
      segDragTrack: -1,
      segDragEngaged: false,
      dropTrack: -1,
      dropIndex: -1,
      dropTo: -1,
      // Section-change line drag: the index of the dashed boundary being moved
      // (-1 when none), its locally-dragged time, and whether it actually moved
      // (a plain click on a line shouldn't emit). The dragged line is drawn at
      // ``bndDragT`` until Python echoes the settled boundaries back.
      bndDragIdx: -1,
      bndDragT: null,
      bndMoved: false,
      bndOffsetX: 0,
      downX: 0,
      downY: 0,
      suppressNextClick: false,
      // Playhead scrub (ruler band): the locally-dragged time. Kept until the
      // cursor prop catches up with it, so the playhead never flickers back to
      // a stale value between mouseup and the server echo.
      scrubbing: false,
      scrubT: null,
      lastSeekEmit: 0,
      // Media-tab clip drop: {track, id} of the block currently highlighted as
      // a drop target while a dragged clip hovers it (null when not hovering).
      clipDrop: null,
      // Number of files in the OS drag currently over the timeline (1 unless a
      // multi-file Finder drag is hovered) — drives how many blocks to the
      // right of the drop target get the dashed highlight.
      fileDropCount: 1,
      // Track index whose empty tail an OS file drag hovers past its last block
      // (null otherwise) — dropping there appends one new segment per file.
      appendDropTrack: null,
      // Slot boundary an OS file drag hovers near ({track, slot} — insert at
      // that point) or null: dropping creates one new segment per file between
      // the two existing segments (slot is the index to insert before; the last
      // boundary appends).
      fileInsert: null,
      // Index of the beat marked as the onset (bar 1) — synced from the beats
      // prop's ``onset`` field when Python pushes new beats. The downbeat ticks
      // count every 4th beat from here; Cmd/Option-click a tick sets it.
      onsetIdx: 0,
      // Optimistic selection: set locally on click so the highlight appears
      // immediately, without waiting for the server echo of 'select'. Kept in
      // step with the ``selected`` prop by its watcher — the echo confirms (or
      // corrects, e.g. a stale id) whatever was assumed here.
      localSelected: null,
      // Locally-broadcast playhead time from compositor.js ('vp-playhead'):
      // follows playback at frame rate instead of waiting for the throttled
      // tick → Python → cursor-prop round trip. Cleared when a prop push lands
      // far enough away to be a real move (see the ``cursor`` watcher).
      localCursor: null,
    };
  },

  watch: {
    // Python pushed new tracks -> replace the working copy and redraw.
    // Skipped mid-resize, and when nothing changed, so echoes can't clobber a drag.
    tracks: {
      handler(v) {
        if (this.resizeId !== null) return;
        const next = v.map(t => ({
          hidden: !!t.hidden,
          // clipDur/clipOff (seconds) describe the segment's clip content — its
          // length and where playback starts within it. Kept on the local copy so
          // an edge-resize can cap at clipDur - clipOff (null clipDur = uncapped).
          segments: t.segments.map(s => ({ id: s.id, duration: s.duration,
                                           clipDur: s.clipDur != null ? s.clipDur : null,
                                           clipOff: s.clipOff || 0 })),
        }));
        if (JSON.stringify(next) === JSON.stringify(this.trackList)) return;
        this.trackList = next;
        this.resize();
      },
      immediate: true,
      deep: true,
    },
    segmentStatus:  { handler() { this.invalidate(); }, deep: true },
    segmentPrompts: { handler() { this.invalidate(); }, deep: true },
    // New clip URLs start loading off-screen; finished frames repaint the blocks.
    segmentThumbs:  { handler() { this.syncThumbs(); this.invalidate(); }, deep: true, immediate: true },
    // Speaker-icon state (clip has sound / is muted) — a plain repaint suffices.
    segmentAudio:   { handler() { this.invalidate(); }, deep: true },
    // New beats may carry a manually chosen onset index — adopt it (default 0)
    // so the downbeat ticks re-phase from there. immediate: on page refresh
    // Python pushes the cached beats while the page is still being built, so
    // they arrive as the prop's *initial* value — without this the watcher
    // never fires and onsetIdx would stay 0 instead of the stored choice.
    beats:          { handler(v) { this.onsetIdx = (v && v.onset) || 0; this.invalidate(); },
                      immediate: true },
    energy:         { handler() { this.invalidate(); } },
    structure:      { handler() { this.invalidate(); } },
    // The server echo of a selection (or any Python-initiated change, e.g.
    // keyboard navigation) is authoritative: adopt it into the optimistic local
    // copy so clicks feel instant while pushes still win.
    selected:       { handler(v) { this.localSelected = v ? { track: v.track, id: v.id } : null; this.invalidate(); },
                      deep: true, immediate: true },
    cursor(v) {
      // A prop push far from the locally-scrubbed time takes over (playhead
      // follow during playback, selection jumps); anything close is just the
      // echo of our own seek — keep the local value until it converges.
      if (this.scrubT != null && v != null && Math.abs(v - this.scrubT) >= 0.15) {
        this.scrubT = null;
      }
      // Same idea for the compositor's locally-broadcast clock: while it is
      // broadcasting (playback, seeks) that value wins and close echoes are
      // ignored; a push far from it — with no recent broadcast to vouch for the
      // local one — is a real move (segment select, keyboard nav) and takes over.
      if (this.localCursor != null && v != null) {
        const fresh = performance.now() - (this._lastPlayheadAt || 0) < 300;
        if (!fresh && Math.abs(v - this.localCursor) >= 0.75) {
          this.localCursor = null;
        }
      } else if (v == null) {
        this.localCursor = null;  // playhead explicitly hidden
      }
      this.draw();
    },
  },

  computed: {
    // The playhead time to draw: the locally-scrubbed value while dragging,
    // otherwise the compositor's locally-broadcast clock (frame-rate playback
    // follow), otherwise whatever Python pushed. Null hides the playhead.
    effCursor() {
      if (this.scrubT != null) return this.scrubT;
      if (this.localCursor != null) return this.localCursor;
      return this.cursor != null ? this.cursor : null;
    },
  },

  mounted() {
    this.ctx = this.$refs.canvas.getContext('2d');
    window.addEventListener('mouseup', this.onUp);
    // dragend fires on the drag *source* and doesn't bubble — a capture-phase
    // document listener catches it so a cancelled (or elsewhere-dropped) drag
    // still clears the timeline's drop highlight.
    this._onDragEnd = () => {
      if (this.clipDrop || this.appendDropTrack != null || this.fileInsert) {
        this.clipDrop = null; this.fileDropCount = 1;
        this.appendDropTrack = null; this.fileInsert = null; this.invalidate();
      }
    };
    document.addEventListener('dragend', this._onDragEnd, true);
    // Document-level capture listeners for OS file drags. Some drag sources
    // (XnViewMP multi-select) don't deliver dragover/drop to elements the way
    // normal ones do, so we intercept at the document: when the cursor is over
    // our canvas, claim the drag (preventDefault + highlight) and handle the
    // drop ourselves using canvas geometry. Runs before any element handler.
    this._onDocDragOver = (e) => this.docFileDragOver(e);
    this._onDocDrop = (e) => this.docFileDrop(e);
    document.addEventListener('dragover', this._onDocDragOver, true);
    document.addEventListener('drop', this._onDocDrop, true);
    this._ro = new ResizeObserver(() => this.resize());
    this._ro.observe(this.$refs.wrap);
    // The compositor broadcasts its clock on window while it plays/seeks —
    // follow it locally at frame rate (compositor.js broadcastTime). A ruler
    // scrub owns the playhead, so broadcasts are ignored mid-scrub.
    this._onPlayhead = (e) => {
      if (this.scrubbing) return;
      const t = e.detail && e.detail.t;
      if (t == null) return;
      this.localCursor = t;
      this._lastPlayheadAt = performance.now();
      // A broadcast supersedes a stale scrub: after a ruler scrub ends,
      // scrubT lingers (waiting for the cursor-prop echo to converge), but if
      // the compositor is actively broadcasting — playback or a seek — that
      // clock is authoritative. Without this, effCursor keeps returning the
      // old scrubT and the visible playhead sits frozen while video advances,
      // only "catching up" once echoes finally clear scrubT seconds later.
      if (this.scrubT != null) this.scrubT = null;
      this.draw();  // composite + playhead strip — static layer untouched
    };
    window.addEventListener('vp-playhead', this._onPlayhead);
    this.resize();
  },

  beforeUnmount() {
    if (this._invTimer) clearTimeout(this._invTimer);
    window.removeEventListener('mouseup', this.onUp);
    window.removeEventListener('vp-playhead', this._onPlayhead);
    document.removeEventListener('dragend', this._onDragEnd, true);
    document.removeEventListener('dragover', this._onDocDragOver, true);
    document.removeEventListener('drop', this._onDocDrop, true);
    if (this._ro) this._ro.disconnect();
    this.disposeThumbs();
  },

  methods: {
    // ---- geometry ---------------------------------------------------------
    timeToX(t) { return LEFT + t * PPS; },
    xToTime(x) { return Math.max(0, (x - LEFT) / PPS); },

    // Visible rows in draw order: {tIdx (plan index), top}. Hidden tracks are
    // skipped but keep their plan index, so events always carry the real one.
    visRows() {
      const rows = [];
      let top = SEG_TOP;
      this.trackList.forEach((t, i) => {
        if (t.hidden) return;
        rows.push({ tIdx: i, top });
        top += SEG_H + ROW_GAP;
      });
      return rows;
    },

    // The visible row whose band contains y (gaps between rows are inert).
    rowAt(y) {
      for (const r of this.visRows()) {
        if (y >= r.top && y <= r.top + SEG_H) return r;
      }
      return null;
    },

    // One track's segments laid end to end from t=0 within that track.
    layoutOf(tIdx) {
      const segs = this.trackList[tIdx] ? this.trackList[tIdx].segments : [];
      let t = 0;
      return segs.map(s => {
        const start = t;
        t = round3(t + s.duration);
        return { id: s.id, start, end: t };
      });
    },

    // Ruler and canvas span the longest visible track (+ tail room).
    maxTotal() {
      let m = 0;
      for (const r of this.visRows()) {
        const l = this.layoutOf(r.tIdx);
        if (l.length) m = Math.max(m, l[l.length - 1].end);
      }
      return m;
    },

    // Slot boundaries of one track: [0, end0, end1, ...] -> segments + 1.
    boundsOf(tIdx) {
      return [0, ...this.layoutOf(tIdx).map(s => s.end)];
    },

    // The beat time nearest to ``t`` when it lies within SNAP_TOL_PX of one and
    // beat snapping is on; null otherwise (no beats analyzed, toggle off, or no
    // beat close enough). Beat times are sorted, so the scan can stop early.
    nearestBeat(t) {
      if (!this.snapToBeat || !this.beats || !this.beats.beats
          || this.beats.beats.length === 0) return null;
      const tol = SNAP_TOL_PX / PPS;
      let best = null, bestD = Infinity;
      for (const b of this.beats.beats) {
        if (b > t + tol) break;          // sorted — nothing closer beyond here
        const d = Math.abs(b - t);
        if (d < bestD) { bestD = d; best = b; }
      }
      return bestD <= tol ? best : null;
    },

    resize() {
      const c = this.$refs.canvas;
      const w = this.$refs.wrap;
      if (!c || !w) return;
      const newW = Math.max(w.clientWidth, this.timeToX(this.maxTotal() + TAIL_PAD) + LEFT);
      const rows = this.visRows();
      // Height fits the visible rows plus a bottom margin (mirrored by
      // timeline.timeline_height on the Python side).
      const newH = rows.length ? rows[rows.length - 1].top + SEG_H + 40 : SEG_TOP;
      // Assigning canvas width/height resets the bitmap even when the value is
      // unchanged — during an edge-resize drag (which calls this on every
      // mousemove) that cleared the whole timeline each move, leaving blank or
      // half-drawn frames until the coalesced redraw timer fired: visible
      // flicker. Only touch the dimensions when they actually change, and
      // repaint synchronously in the same event so no empty frame is painted.
      if (c.width !== newW || c.height !== newH) {
        c.width = newW;
        c.height = newH;
        this._bgDirty = true;  // cached layer no longer matches — re-render it
        this.draw();           // synchronous: the cleared surface is refilled now
      } else {
        this.invalidate();     // size unchanged — coalesced repaint is enough
      }
    },

    // The right edge of a segment within EDGE_TOL of x (inside that row's band).
    // Dragging it resizes the segment; later segments on the track ripple.
    findResizeHandleAt(x, y) {
      const row = this.rowAt(y);
      if (!row) return null;
      let best = null, bestD = Infinity;
      for (const s of this.layoutOf(row.tIdx)) {
        const d = Math.abs(this.timeToX(s.end) - x);
        if (d < bestD && d <= EDGE_TOL) { best = { ...s, track: row.tIdx }; bestD = d; }
      }
      return best;
    },

    // The section-change line (dashed vertical) nearest x within grab tolerance,
    // or null. Grabbing only works on the energy strip between the ruler and the
    // track rows — that band is the handle for moving boundaries; elsewhere the
    // lines are just dividers (the ruler strip above stays for scrubbing and
    // onset clicks). ``index`` points into structure.boundaries.
    findBoundaryAt(x, y) {
      if (!this.structure || !this.structure.boundaries
          || this.structure.boundaries.length === 0) return null;
      // The energy strip's band (bandTop = RULER_Y + 18, ENERGY_BAND_H tall),
      // with a couple of px of slack on each side.
      const top = RULER_Y + 16;
      const bottom = RULER_Y + 18 + ENERGY_BAND_H + 2;
      if (y < top || y > bottom) return null;
      let best = -1, bestD = Infinity;
      for (let i = 0; i < this.structure.boundaries.length; i++) {
        const d = Math.abs(this.timeToX(this.structure.boundaries[i]) - x);
        if (d < bestD) { bestD = d; best = i; }
      }
      return bestD <= BND_TOL_PX ? { index: best, t: this.structure.boundaries[best] } : null;
    },

    findSegAt(x, y) {
      const row = this.rowAt(y);
      if (!row) return null;
      for (const s of this.layoutOf(row.tIdx)) {
        if (x >= this.timeToX(s.start) && x <= this.timeToX(s.end)) {
          return { ...s, track: row.tIdx };
        }
      }
      return null;
    },

    // ---- drawing ----------------------------------------------------------
    roundRect(ctx, x, y, w, h, r) {
      r = Math.min(r, w / 2, h / 2);
      ctx.beginPath();
      ctx.moveTo(x + r, y);
      ctx.arcTo(x + w, y, x + w, y + h, r);
      ctx.arcTo(x + w, y + h, x, y + h, r);
      ctx.arcTo(x, y + h, x, y, r);
      ctx.arcTo(x, y, x + w, y, r);
      ctx.closePath();
    },

    draw() {
      const ctx = this.ctx;
      const canvas = this.$refs.canvas;
      if (!ctx || !canvas) return;
      // Everything except the playhead (ruler, beats, energy strip, track rows,
      // structure lines, drag highlights) is cached in an off-screen canvas and
      // only re-rendered when something it depends on changes (invalidate()).
      // The playhead is drawn on top via a narrow strip redraw (drawPlayheadCanvas),
      // so playback follow never re-renders the whole static layer.
      if (!this._bg || this._bg.width !== canvas.width || this._bg.height !== canvas.height) {
        this._bg = document.createElement('canvas');
        this._bg.width = canvas.width;
        this._bg.height = canvas.height;
        this._bgDirty = true;
      }
      if (this._bgDirty) {
        const bctx = this._bg.getContext('2d');
        bctx.clearRect(0, 0, this._bg.width, this._bg.height);
        this.renderStatic(bctx);
        ctx.clearRect(0, 0, canvas.width, canvas.height);
        ctx.drawImage(this._bg, 0, 0);
        this._bgDirty = false;
        this._lastPhX = null;  // fresh surface — old playhead strip is gone
      }
      // The playhead is drawn into the canvas (strip redraw) so the browser
      // commits it on the next paint. Firefox was committing a DOM-overlay
      // transform seconds late during playback; canvas draws don't have that
      // lazy-layer deferral.
      this.drawPlayheadCanvas();
    },

    // Draw the playhead into the canvas: a thin vertical line plus the ruler
    // dot, over the cached static layer. Only the strip around the previous
    // position is restored from _bg, so per-frame cost stays ~constant no
    // matter how wide the timeline is — and unlike the DOM overlay, a canvas
    // draw is committed by the browser on the next paint without lazy-layer
    // deferral (Firefox was committing the overlay's transform seconds late).
    drawPlayheadCanvas() {
      const ctx = this.ctx;
      const canvas = this.$refs.canvas;
      if (!ctx || !canvas) return;
      const t = this.effCursor;
      const x = t == null ? null : this.timeToX(t);
      // Restore the strip where the old playhead was, from the cached layer.
      const PH_PAD = 8;
      if (this._lastPhX != null) {
        const sx = Math.max(0, Math.round(this._lastPhX - PH_PAD));
        const w = Math.min(canvas.width - sx, PH_PAD * 2);
        ctx.clearRect(sx, 0, w, canvas.height);
        if (this._bg) ctx.drawImage(this._bg, sx, 0, w, canvas.height, sx, 0, w, canvas.height);
      }
      this._lastPhX = x;
      if (x == null) return;
      const rows = this.visRows();
      const bottom = rows.length ? rows[rows.length - 1].top + SEG_H : RULER_Y;
      ctx.save();
      ctx.strokeStyle = '#4dd0e1';
      ctx.fillStyle = '#4dd0e1';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(x, 6);
      ctx.lineTo(x, bottom + 8);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(x, RULER_Y, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    },

    // Mark the cached static layer stale and repaint — every change to tracks,
    // statuses, beats, selection or drag highlights goes through here.
    //
    // Coalesced on a timer (not rAF: Firefox starves rAF to ~0Hz on this page
    // under load, which would freeze the static layer for seconds). Bursts of
    // invalidates — e.g. a wave of prop pushes during playback — collapse into
    // one re-render. While the compositor is broadcasting (playback), the
    // window stretches to ~2.5Hz: status/thumbnail pushes don't need
    // frame-accurate repaints, and each full static render is expensive.
    invalidate() {
      this._bgDirty = true;
      if (this._invTimer) return;
      const playing = performance.now() - (this._lastPlayheadAt || 0) < 300;
      this._invTimer = setTimeout(() => {
        this._invTimer = null;
        if (this._bgDirty) this.draw();
      }, playing ? 400 : 0);
    },

    renderStatic(ctx) {
      const canvas = this.$refs.canvas;

      // Ruler: baseline + a tick and label every 5s.
      const rulerEnd = Math.max(MIN_VISIBLE, this.maxTotal() + TAIL_PAD);
      ctx.strokeStyle = '#34343c';
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(LEFT, RULER_Y);
      ctx.lineTo(this.timeToX(rulerEnd), RULER_Y);
      ctx.stroke();

      ctx.fillStyle = '#8b8b95';
      ctx.font = '10px -apple-system, sans-serif';
      for (let t = 0; t <= rulerEnd; t += 5) {
        const x = this.timeToX(t);
        ctx.beginPath();
        ctx.moveTo(x, RULER_Y - 4);
        ctx.lineTo(x, RULER_Y + 4);
        ctx.stroke();
        ctx.fillText(t + 's', x - 8, RULER_Y - 10);
      }

      // Beat markers: thin ticks at each beat time, stronger every 4th from the
      // onset beat (the downbeat estimate). The onset itself — set by
      // Cmd/Option-clicking a tick — gets a bright marker with a small triangle.
      if (this.beats && this.beats.beats && this.beats.beats.length > 0) {
        ctx.save();
        ctx.strokeStyle = 'rgba(77,208,225,0.6)';  // cyan-ish to match playhead
        ctx.lineWidth = 1;
        const beatTimes = this.beats.beats;
        const onset = this.onsetIdx;
        for (let i = 0; i < beatTimes.length; i++) {
          const t = beatTimes[i];
          if (t > rulerEnd) break;  // beats beyond the visible range
          const x = this.timeToX(t);
          const isOnset = (i === onset);
          // Downbeats count every 4th beat from the onset (mod keeps it positive
          // for beats before the onset, which share its phase).
          const isDownbeat = (((i - onset) % 4) + 4) % 4 === 0;
          if (isOnset) {
            ctx.strokeStyle = '#4dd0e1';
            ctx.lineWidth = 3;
            ctx.beginPath();
            ctx.moveTo(x, RULER_Y - 11);
            ctx.lineTo(x, RULER_Y + 11);
            ctx.stroke();
            // Small triangle above the ruler pointing down at the onset beat.
            ctx.fillStyle = '#4dd0e1';
            ctx.beginPath();
            ctx.moveTo(x - 5, RULER_Y - 18);
            ctx.lineTo(x + 5, RULER_Y - 18);
            ctx.lineTo(x, RULER_Y - 12);
            ctx.closePath();
            ctx.fill();
            ctx.strokeStyle = '#4dd0e1';
          } else {
            ctx.strokeStyle = 'rgba(77,208,225,0.6)';
            ctx.lineWidth = isDownbeat ? 2 : 1;
            ctx.beginPath();
            ctx.moveTo(x, RULER_Y - (isDownbeat ? 8 : 5));
            ctx.lineTo(x, RULER_Y + (isDownbeat ? 8 : 5));
            ctx.stroke();
          }
        }
        // BPM label near the start of the ruler.
        if (this.beats.bpm) {
          ctx.fillStyle = 'rgba(77,208,225,0.9)';
          ctx.font = '11px -apple-system, sans-serif';
          ctx.fillText(Math.round(this.beats.bpm) + ' BPM', LEFT + 4, RULER_Y + 16);
        }
        ctx.restore();
      }

      // Energy banding: a thin strip under the ruler colouring each section by
      // its loudness level (low/mid/high), so drops and builds are visible at a
      // glance. Sits below the BPM label and above the first track row.
      if (this.energy && this.energy.sections && this.energy.sections.length > 0) {
        ctx.save();
        const bandTop = RULER_Y + 18;
        const bandRight = this.timeToX(rulerEnd);
        for (const sec of this.energy.sections) {
          const x1 = Math.max(LEFT, this.timeToX(sec.start));
          const x2 = Math.min(bandRight, this.timeToX(sec.end));
          if (x2 <= x1) continue;  // section outside the visible range
          ctx.fillStyle = ENERGY_COLORS[sec.level] || ENERGY_COLORS.mid;
          ctx.fillRect(x1, bandTop, x2 - x1, ENERGY_BAND_H);
        }
        // Thin dividers where one section hands over to the next.
        ctx.strokeStyle = 'rgba(26,26,30,0.9)';
        ctx.lineWidth = 1;
        for (const sec of this.energy.sections) {
          const x = this.timeToX(sec.start);
          if (x < LEFT || x > bandRight) continue;
          ctx.beginPath();
          ctx.moveTo(x, bandTop);
          ctx.lineTo(x, bandTop + ENERGY_BAND_H);
          ctx.stroke();
        }
        // Gutter label so the strip's meaning is clear.
        ctx.fillStyle = '#8b8b95';
        ctx.font = '10px -apple-system, sans-serif';
        ctx.fillText('Energy', 8, bandTop + ENERGY_BAND_H - 1);
        ctx.restore();
      }

      for (const row of this.visRows()) {
        this.drawTrackRow(ctx, row.tIdx, row.top);
      }

      // Structural section boundaries: thin dashed verticals across all rows at
      // each time the music changes (verse→chorus, drop, …). Drawn over the
      // blocks so they read as dividers between segments. The line being dragged
      // follows ``bndDragT`` instead of its stored time until Python echoes back.
      if (this.structure && this.structure.boundaries && this.structure.boundaries.length > 0) {
        ctx.save();
        const rows = this.visRows();
        const bottom = rows.length ? rows[rows.length - 1].top + SEG_H : RULER_Y;
        for (let i = 0; i < this.structure.boundaries.length; i++) {
          const dragging = i === this.bndDragIdx && this.bndDragT != null;
          const t = dragging ? this.bndDragT : this.structure.boundaries[i];
          if (t > rulerEnd) break;  // boundaries beyond the visible range
          const x = this.timeToX(t);
          ctx.strokeStyle = dragging ? '#e6e6ea' : 'rgba(230,230,234,0.45)';
          ctx.lineWidth = dragging ? 1.5 : 1;
          ctx.setLineDash([3, 3]);
          ctx.beginPath();
          ctx.moveTo(x, RULER_Y);
          ctx.lineTo(x, bottom + 4);
          ctx.stroke();
          // Grab knob where the line crosses the energy strip — that band is the
          // drag handle for moving the boundary (see findBoundaryAt).
          ctx.setLineDash([]);
          ctx.strokeStyle = dragging ? '#4dd0e1' : 'rgba(230,230,234,0.85)';
          ctx.lineWidth = 3;
          ctx.beginPath();
          ctx.moveTo(x, RULER_Y + 19);
          ctx.lineTo(x, RULER_Y + 17 + ENERGY_BAND_H);
          ctx.stroke();
        }
        // While the dragged line is locked to a beat (snapping on), mark it with
        // the bright cyan snap indicator used for resize edges.
        if (this.bndDragIdx >= 0 && this.snapToBeat && this.bndDragT != null
            && this.nearestBeat(this.bndDragT) != null) {
          const x = this.timeToX(this.bndDragT);
          ctx.strokeStyle = '#4dd0e1';
          ctx.lineWidth = 2;
          ctx.setLineDash([4, 3]);
          ctx.beginPath();
          ctx.moveTo(x, RULER_Y);
          ctx.lineTo(x, bottom + 4);
          ctx.stroke();
        }
        ctx.restore();
      }

      // While edge-resizing with beat snapping on and the dragged edge is locked
      // to a beat, mark it with a bright cyan line so the snap is visible.
      if (this.resizeId !== null && this.snapToBeat) {
        const segs = this.layoutOf(this.resizeTrack);
        const s = segs.find(seg => seg.id === this.resizeId);
        if (s && this.nearestBeat(s.end) != null) {
          const rows = this.visRows();
          const row = rows.find(r => r.tIdx === this.resizeTrack);
          if (row) {
            ctx.save();
            ctx.strokeStyle = '#4dd0e1';
            ctx.lineWidth = 2;
            ctx.setLineDash([4, 3]);
            const x = this.timeToX(s.end);
            ctx.beginPath();
            ctx.moveTo(x, RULER_Y);
            ctx.lineTo(x, row.top + SEG_H);
            ctx.stroke();
            ctx.restore();
          }
        }
      }
    },

    // Vertical playhead line across all rows + a knob on the ruler baseline.
    drawTrackRow(ctx, tIdx, top) {
      const canvas = this.$refs.canvas;
      ctx.font = '10px -apple-system, sans-serif';

      const sel = this.localSelected || {};
      const isSelTrack = sel.track === tIdx;

      // Faint tint marks the selected track's whole row.
      if (isSelTrack) {
        ctx.save();
        ctx.fillStyle = 'rgba(91,140,255,0.07)';
        ctx.fillRect(0, top - 3, canvas.width, SEG_H + 6);
        ctx.restore();
      }

      // Track label in the gutter (brighter when its track is selected). The
      // audio row (kind='audio', always trailing) gets its own label; video rows
      // keep their positional names since they always lead the plan.
      ctx.textAlign = 'left';
      ctx.fillStyle = isSelTrack ? '#e6e6ea' : '#8b8b95';
      const trackKind = (this.tracks[tIdx] || {}).kind;
      const label = trackKind === 'audio' ? 'Audio'
        : (TRACK_LABELS[tIdx] || ('Track ' + (tIdx + 1)));
      ctx.fillText(label, 8, top + SEG_H / 2 + 3);

      const segs = this.layoutOf(tIdx);
      if (segs.length === 0) {
        ctx.save();
        ctx.strokeStyle = '#34343c';
        ctx.setLineDash([4, 4]);
        ctx.lineWidth = 1;
        ctx.strokeRect(LEFT, top, this.timeToX(MIN_VISIBLE) - LEFT, SEG_H);
        ctx.restore();
        ctx.fillStyle = '#55555e';
        ctx.fillText('No segments on this track — press Insert', LEFT + 12, top + SEG_H / 2 + 3);
        return;
      }

      // While a reorder drag is engaged on this row, the grabbed block renders "lifted".
      const liftedId =
        this.segDragEngaged && this.segDragTrack === tIdx && segs[this.segDragFrom]
          ? segs[this.segDragFrom].id
          : null;

      // Index of the block a clip/file drag hovers on this row (-1 when the
      // hover is elsewhere). A multi-file OS drag outlines every block from it
      // rightward that will receive one (up to fileDropCount blocks).
      const dropFrom = this.clipDrop && this.clipDrop.track === tIdx
        ? segs.findIndex(s => s.id === this.clipDrop.id)
        : -1;

      for (const s of segs) {
        const x1 = this.timeToX(s.start) + 2;
        const w = Math.max(2, this.timeToX(s.end) - x1 - 2);
        const status = (this.segmentStatus && this.segmentStatus[s.id]) || 'empty';
        const colors = SEG_COLORS[status] || SEG_COLORS.empty;
        const isSelected = isSelTrack && sel.id === s.id;
        const lifted = s.id === liftedId;

        ctx.save();
        if (lifted) {
          ctx.globalAlpha = 0.35;
          ctx.setLineDash([5, 4]);
        }
        this.roundRect(ctx, x1, top, w, SEG_H, 6);
        ctx.fillStyle = colors.fill;
        ctx.fill();

        // Clip thumbnail: the segment's first frame as a small chip on the left
        // of the block (cover-cropped), so its content is recognizable at a
        // glance without covering the status fill or the labels.
        const thumb = w >= THUMB_MIN_W ? this.thumbFor(s.id) : null;
        let chip = null;  // {x, y, w, h} of the drawn chip — label layout uses it
        if (thumb) {
          chip = { x: x1 + THUMB_PAD, y: top + THUMB_PAD,
                   w: Math.min(THUMB_W, w - 2 * THUMB_PAD), h: SEG_H - 2 * THUMB_PAD };
          ctx.save();
          this.roundRect(ctx, chip.x, chip.y, chip.w, chip.h, 4);
          ctx.clip();
          this.drawImageCover(ctx, thumb, chip.x, chip.y, chip.w, chip.h);
          ctx.restore();
        }

        // Re-trace the block's outline before stroking: save/restore doesn't
        // preserve the current path, so after the chip's clip the stroke would
        // otherwise trace the chip's rectangle instead of the whole block.
        this.roundRect(ctx, x1, top, w, SEG_H, 6);
        ctx.lineWidth = isSelected ? 2 : 1;
        ctx.strokeStyle = isSelected ? '#e6e6ea' : colors.stroke;
        ctx.stroke();

        // Speaker icon at the block's right edge: this segment's clip carries
        // sound (struck through in red while muted — its sound stays out of the
        // final mix). Narrow blocks skip it rather than crowd the label.
        const audioInfo = this.segmentAudio && this.segmentAudio[s.id];
        const showSpeaker = !!audioInfo && w >= 30;

        // Labels center in the space left of the thumbnail chip (and right of the
        // speaker icon); a block too narrow for a readable label beside it shows
        // just the chip.
        const labelLeft = chip ? chip.x + chip.w : x1;
        const labelRight = x1 + w - (showSpeaker ? 16 : 0);
        if (w >= 36 && labelRight - labelLeft >= 30) {
          const cx = (labelLeft + labelRight) / 2;
          const cy = top + SEG_H / 2;
          const dur = (s.end - s.start).toFixed(1) + 's';
          ctx.textAlign = 'center';
          if (w >= 90 && status !== 'empty') {
            ctx.fillStyle = '#c9c9d2';
            ctx.fillText(dur, cx, cy - 2);
            ctx.fillStyle = colors.text;
            ctx.fillText(status, cx, cy + 10);
          } else {
            ctx.fillStyle = '#c9c9d2';
            ctx.fillText(dur, cx, cy + 3);
          }
        }

        // Small blue corner dot: this segment has a transition prompt set.
        if (w >= 16 && this.segmentPrompts && this.segmentPrompts[s.id]) {
          ctx.fillStyle = '#5b8cff';
          ctx.beginPath();
          ctx.arc(x1 + w - 8, top + 8, 3, 0, Math.PI * 2);
          ctx.fill();
        }

        // Speaker glyph at the right edge, vertically centered (the prompt dot
        // sits in the corner, so the two never collide).
        if (showSpeaker) {
          this.drawSpeaker(ctx, x1 + w - 10, top + SEG_H / 2, !!audioInfo.muted);
        }

        // Dashed cyan outline while a Media-tab clip or OS file drag hovers this
        // block (matches the .media-drop-active highlight used by the Load tab).
        // For a multi-file drag, every block from the hovered one rightward that
        // will receive a file gets the same outline.
        if (dropFrom >= 0) {
          const k = segs.indexOf(s);
          const covered = this.fileDropCount > 1
            ? (k >= dropFrom && k < dropFrom + this.fileDropCount)
            : s.id === this.clipDrop.id;
          if (covered) {
            this.roundRect(ctx, x1, top, w, SEG_H, 6);
            ctx.setLineDash([5, 4]);
            ctx.lineWidth = 2;
            ctx.strokeStyle = '#4dd0e1';
            ctx.stroke();
          }
        }
        ctx.restore();
      }

      // Dashed cyan hint while an OS file drag hovers this row's empty tail,
      // past its last block — dropping there appends one new segment per file.
      if (this.appendDropTrack === tIdx) {
        const x1 = segs.length ? this.timeToX(segs[segs.length - 1].end) + 2 : LEFT;
        ctx.save();
        this.roundRect(ctx, x1, top, 180, SEG_H, 6);
        ctx.setLineDash([5, 4]);
        ctx.lineWidth = 2;
        ctx.strokeStyle = '#4dd0e1';
        ctx.stroke();
        ctx.restore();
      }

      // Dashed cyan insertion line while an OS file drag hovers near this row's
      // slot boundary — dropping there creates one new segment per file between
      // the two existing segments (pushing them right).
      if (this.fileInsert && this.fileInsert.track === tIdx) {
        const bx = this.timeToX(this.boundsOf(tIdx)[this.fileInsert.slot]);
        ctx.save();
        ctx.strokeStyle = '#4dd0e1';
        ctx.fillStyle = '#4dd0e1';
        ctx.lineWidth = 2;
        ctx.setLineDash([5, 4]);
        ctx.beginPath();
        ctx.moveTo(bx, top - 6);
        ctx.lineTo(bx, top + SEG_H + 6);
        ctx.stroke();
        // Arrow head pointing down at the boundary from above.
        ctx.setLineDash([]);
        ctx.beginPath();
        ctx.moveTo(bx - 5, top - 13);
        ctx.lineTo(bx + 5, top - 13);
        ctx.lineTo(bx, top - 6);
        ctx.closePath();
        ctx.fill();
        ctx.restore();
      }

      this.drawReorderIndicator(ctx, tIdx, top);
    },

    // Small speaker glyph centered at (cx, cy): cone + sound waves, or a red
    // strike-through when the segment's clip sound is muted.
    drawSpeaker(ctx, cx, cy, muted) {
      ctx.save();
      const body = muted ? '#8b8b95' : '#d5d5de';
      ctx.fillStyle = body;
      ctx.beginPath();
      ctx.moveTo(cx - 6, cy - 2.5);
      ctx.lineTo(cx - 3, cy - 2.5);
      ctx.lineTo(cx + 0.5, cy - 6);
      ctx.lineTo(cx + 0.5, cy + 6);
      ctx.lineTo(cx - 3, cy + 2.5);
      ctx.lineTo(cx - 6, cy + 2.5);
      ctx.closePath();
      ctx.fill();
      if (muted) {
        ctx.strokeStyle = '#ff7a7a';
        ctx.lineWidth = 1.6;
        ctx.beginPath();
        ctx.moveTo(cx - 6, cy + 6);
        ctx.lineTo(cx + 8, cy - 6);
        ctx.stroke();
      } else {
        ctx.strokeStyle = body;
        ctx.lineWidth = 1.4;
        for (const r of [3.5, 6]) {
          ctx.beginPath();
          ctx.arc(cx + 1.5, cy, r, -0.9, 0.9);
          ctx.stroke();
        }
      }
      ctx.restore();
    },

    // Insertion indicator for the engaged reorder drag — drawn on the target
    // row (the one under the pointer, which may differ from the source row).
    drawReorderIndicator(ctx, tIdx, top) {
      if (!this.segDragEngaged || this.dropTrack !== tIdx) return;
      if (this.dropIndex < 0) return;
      // Within one track, landing back in the original slot is a no-op.
      if (tIdx === this.segDragTrack && this.dropTo === this.segDragFrom) return;
      const bx = this.timeToX(this.boundsOf(tIdx)[this.dropIndex]);

      ctx.save();
      ctx.strokeStyle = '#5b8cff';
      ctx.lineWidth = 3;
      ctx.beginPath();
      ctx.moveTo(bx, top - 8);
      ctx.lineTo(bx, top + SEG_H + 8);
      ctx.stroke();
      const cy = top - 13;
      ctx.fillStyle = '#5b8cff';
      ctx.beginPath();
      ctx.moveTo(bx, cy - 6);
      ctx.lineTo(bx + 6, cy);
      ctx.lineTo(bx, cy + 6);
      ctx.lineTo(bx - 6, cy);
      ctx.closePath();
      ctx.fill();
      ctx.restore();
    },

    // ---- clip thumbnails ----------------------------------------------------
    // Each segment's clip URL (segmentThumbs prop) is loaded into an off-screen
    // <video>; once a frame is decoded it's blitted into the block's left-hand
    // chip by draw().
    // The videos live in a hidden host div — some browsers only decode frames
    // for attached elements. The cache is keyed by URL, so a clip shared between
    // segments loads exactly once. Underscore-prefixed on purpose: kept out of
    // Vue's reactivity so the video elements are never proxied.

    thumbHost() {
      if (!this._thumbHost) {
        this._thumbHost = document.createElement('div');
        this._thumbHost.style.cssText =
          'position:absolute;left:-99999px;top:0;width:1px;height:1px;' +
          'overflow:hidden;pointer-events:none';
        document.body.appendChild(this._thumbHost);
      }
      return this._thumbHost;
    },

    syncThumbs() {
      if (!this._thumbCache) this._thumbCache = {};
      if (!this._thumbQueue) this._thumbQueue = [];
      const wanted = new Set(Object.values(this.segmentThumbs || {}));
      // Release videos whose clip is no longer referenced (deleted segment,
      // replaced clip), then start loading anything not cached yet.
      for (const url of Object.keys(this._thumbCache)) {
        if (!wanted.has(url)) this.disposeThumb(url);
      }
      for (const url of wanted) this.ensureThumb(url);
    },

    ensureThumb(url) {
      if (this._thumbCache[url]) return;
      const entry = { ready: false };
      this._thumbCache[url] = entry;
      // Queue instead of starting immediately. Firing every clip's <video> at
      // once meant dozens of simultaneous ~10MB downloads and H.264 decoders:
      // the browser ran out of decoder slots, stalled its media pipeline, and
      // thumbnails — plus the preview window's own clips — trickled in behind
      // the flood. A small queue keeps everything moving.
      this._thumbQueue.push({ url, entry });
      this.pumpThumbs();
    },

    pumpThumbs() {
      if (this._thumbActive === undefined) this._thumbActive = 0;
      while (this._thumbActive < THUMB_MAX_ACTIVE && this._thumbQueue.length) {
        const job = this._thumbQueue.shift();
        // The clip may have been disposed while it sat in the queue — skip it.
        if (this._thumbCache[job.url] !== job.entry) continue;
        this.startThumb(job);
      }
    },

    startThumb({ url, entry }) {
      this._thumbActive++;
      const v = document.createElement('video');
      v.muted = true;
      v.playsInline = true;
      v.preload = 'auto';  // local server — cheap, and guarantees a decodable frame
      entry.video = v;
      // Free the slot once this clip's frame is decoded (or it fails) so the
      // next queued clip can start. Guarded: a late 'error' must not release
      // the same slot twice.
      let released = false;
      const releaseSlot = () => {
        if (released) return;
        released = true;
        this._thumbActive--;
        this.pumpThumbs();
      };
      v.addEventListener('loadeddata', () => {
        // Seek just past zero so browsers that only paint frames after a seek
        // (Firefox/Safari) decode one for the canvas. A zero/unknown duration
        // leaves nothing to seek to — use whatever frame is already decoded.
        const d = v.duration;
        const t = Number.isFinite(d) && d > 0 ? Math.min(0.1, d * 0.25) : 0;
        if (t <= 0) { this.markThumbReady(entry); releaseSlot(); return; }
        try { v.currentTime = t; } catch (_) { this.markThumbReady(entry); releaseSlot(); }
      });
      // 'seeked' means the frame is decoded — markThumbReady releases the slot.
      v.addEventListener('seeked', () => { this.markThumbReady(entry); releaseSlot(); });
      // A clip that fails to load simply keeps its status-colored block.
      v.addEventListener('error', releaseSlot);
      this.thumbHost().appendChild(v);
      v.src = url;
    },

    markThumbReady(entry) {
      if (entry.ready) return;
      entry.ready = true;
      // Snapshot the decoded frame into an ImageBitmap once. Blitting from a
      // <video> element goes through Firefox's media pipeline on every draw —
      // with several segments that made each full static render ~80ms and
      // saturated the main thread during playback. A bitmap is a plain texture
      // and blits in microseconds; downscaled to roughly chip size so memory
      // stays small. Until it lands, draws fall back to the video element.
      const v = entry.video;
      if (v && v.videoWidth && typeof createImageBitmap === 'function') {
        try {
          const w = Math.min(v.videoWidth, 512);
          const h = Math.max(1, Math.round(w * v.videoHeight / v.videoWidth));
          createImageBitmap(v, { resizeWidth: w, resizeHeight: h, resizeQuality: 'low' })
            .then((bmp) => {
              entry.bitmap = bmp;
              // The frame is captured — drop the <video> so it stops buffering
              // the rest of the file and frees its decoder slot. (If the bitmap
              // can't be made, the video element stays as the draw fallback.)
              this.releaseThumbVideo(entry);
              this.invalidate();
            })
            .catch(() => { /* keep blitting from the video element */ });
        } catch (_) { /* older browsers — video-element fallback */ }
      }
      this.invalidate();  // repaint so the freshly decoded frame shows up
    },

    // Detach a thumbnail's <video> once its frame lives in entry.bitmap: aborts
    // any remaining fetch and frees the decoder. Best-effort throughout.
    releaseThumbVideo(entry) {
      const v = entry.video;
      if (!v) return;
      try { v.pause(); } catch (_) { /* never played */ }
      v.removeAttribute('src');
      try { v.load(); } catch (_) { /* reset is best-effort */ }  // abort fetch, free buffer
      if (v.parentNode) v.parentNode.removeChild(v);
      entry.video = null;
    },

    disposeThumb(url) {
      const entry = this._thumbCache && this._thumbCache[url];
      if (!entry) return;
      if (entry.bitmap && entry.bitmap.close) {
        try { entry.bitmap.close(); } catch (_) { /* best-effort */ }
      }
      this.releaseThumbVideo(entry);  // no-op if already released
      delete this._thumbCache[url];
    },

    disposeThumbs() {
      for (const url of Object.keys(this._thumbCache || {})) this.disposeThumb(url);
      if (this._thumbQueue) this._thumbQueue.length = 0;
      this._thumbActive = 0;
      if (this._thumbHost && this._thumbHost.parentNode) {
        this._thumbHost.parentNode.removeChild(this._thumbHost);
      }
      this._thumbHost = null;
    },

    // The decoded frame for a segment (ImageBitmap once snapshotted, else the
    // video element), or null while it has no clip / hasn't finished loading.
    thumbFor(segId) {
      const url = this.segmentThumbs && this.segmentThumbs[segId];
      if (!url) return null;
      const entry = this._thumbCache && this._thumbCache[url];
      if (!entry || !entry.ready) return null;
      return entry.bitmap || entry.video;
    },

    // Draw a frame filling (x, y, w, h), cover-cropped like object-fit:cover.
    // Accepts an ImageBitmap (.width/.height) or a <video> element
    // (.videoWidth/.videoHeight).
    drawImageCover(ctx, src, x, y, w, h) {
      const vw = src.videoWidth || src.width, vh = src.videoHeight || src.height;
      if (!vw || !vh) return;
      const scale = Math.max(w / vw, h / vh);
      const dw = vw * scale, dh = vh * scale;
      ctx.drawImage(src, x + (w - dw) / 2, y + (h - dh) / 2, dw, dh);
    },

    // ---- events out -------------------------------------------------------
    emitSelect(track, id) { this.$emit('select', { track, id }); },
    emitResize(track, id, duration) { this.$emit('resize', { track, id, duration }); },
    emitReorder(track, srcTrack, from, to) {
      this.$emit('reorder', { track, src_track: srcTrack, from, to });
    },
    emitClipDrop(track, id, name) { this.$emit('clipdrop', { track, id, name }); },
    emitFileDrop(track, id, names, slot = null) {
      this.$emit('filedrop', { track, id, names, slot });
    },

    // ---- Media-tab clip drops ----------------------------------------------
    // Video rows in the Media tab are HTML5 drag sources carrying a small JSON
    // payload ({kind, name}) as text/plain (see media_tab._clip_drag_js). While
    // one is dragged over a block, that block gets a dashed highlight; dropping
    // emits 'clipdrop' and Python assigns the stored clip to the segment. OS
    // file drags are handled too: every dropped file is uploaded — as multipart
    // File objects when present (Finder), or by path via /api/projects/files/
    // from-path for uri-list / plain-text representations (XnViewMP) — then one
    // 'filedrop' event carries all stored names in drop order; Python assigns
    // them to the target segment and each following segment on its track.

    // A uri-list entry or plain-text line -> an absolute filesystem path the
    // server can read directly. Accepts file:// URLs (including XnViewMP's
    // file://localhost/... style) and bare POSIX paths; null for anything else.
    uriToPath(s) {
      s = (s || '').trim();
      if (!s || s.startsWith('#')) return null;  // skip blank lines / comments
      if (s.startsWith('file://')) {
        let p = decodeURIComponent(s.replace('file://', ''));
        // Strip 'localhost/' prefix if present (XnViewMP style).
        if (p.startsWith('localhost/')) {
          p = '/' + p.slice('localhost/'.length);
        }
        return p;
      }
      if (s.startsWith('/')) return s;
      return null;
    },

    // Resolve a drop point to its target: the block under (x, y) when there is
    // one; in a row's empty tail past the last block, append mode ({id: null} —
    // Python appends one new segment per file) when allowAppend; otherwise the
    // row's nearest segment. Null when the point isn't over any track row.
    dropTargetAt(x, y, allowAppend = false) {
      const seg = this.findSegAt(x, y);
      if (seg) return { track: seg.track, id: seg.id };
      const row = this.rowAt(y);
      if (!row) return null;
      const layout = this.layoutOf(row.tIdx);
      if (allowAppend && (!layout.length
          || x > this.timeToX(layout[layout.length - 1].end))) {
        return { track: row.tIdx, id: null };  // past the end — append there
      }
      const nearest = layout.reduce((best, s) => {
        const d = Math.min(Math.abs(x - this.timeToX(s.start)),
                           Math.abs(x - this.timeToX(s.end)));
        return (!best || d < best.d) ? { ...s, track: row.tIdx, d } : best;
      }, null);
      return nearest ? { track: nearest.track, id: nearest.id } : null;
    },

    // True when an OS file drag hovers past this row's last block — the tail
    // where dropping appends fresh segments (drawn as a dashed hint).
    _pastRowEnd(tIdx, x) {
      const layout = this.layoutOf(tIdx);
      return !layout.length || x > this.timeToX(layout[layout.length - 1].end);
    },

    // An OS file drag hovering within DROP_INSERT_TOL_PX of a slot boundary on
    // the row under (x, y) -> {track, slot}: dropping there creates one new
    // segment per file at that point — before the segment at ``slot``, pushing
    // it and everything after it right (the last boundary appends). Null over
    // an empty row (its append hint covers that case) or when not over any row.
    fileInsertTargetAt(x, y) {
      const row = this.rowAt(y);
      if (!row) return null;
      const layout = this.layoutOf(row.tIdx);
      if (!layout.length) return null;  // empty row: the append hint handles it
      const bounds = this.boundsOf(row.tIdx);
      let best = -1, bestD = Infinity;
      for (let k = 0; k < bounds.length; k++) {
        const d = Math.abs(this.timeToX(bounds[k]) - x);
        if (d < bestD) { bestD = d; best = k; }
      }
      return bestD <= DROP_INSERT_TOL_PX ? { track: row.tIdx, slot: best } : null;
    },

    onDragOver(e) {
      // Claim any drag over a block: OS file managers vary in how they present
      // drags (Files, uri-list, or plain-text paths — XnViewMP differs between
      // single and multi selection), and the payload can't be read until drop.
      // Media-tab drags are told apart there by their JSON text/plain payload.
      const { x, y } = this.pos(e);
      // An OS file drag near a slot boundary switches to insertion mode: the
      // drop creates one new segment per file between the two existing ones.
      if (this._isOsFileDrag(e)) {
        const ins = this.fileInsertTargetAt(x, y);
        if (ins) {
          e.preventDefault();
          if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
          const changed = this.clipDrop || this.appendDropTrack != null
            || !this.fileInsert || this.fileInsert.track !== ins.track
            || this.fileInsert.slot !== ins.slot;
          this.clipDrop = null;
          this.appendDropTrack = null;
          this.fileInsert = ins;
          if (changed) this.invalidate();
          return;
        }
      }
      if (this.fileInsert) { this.fileInsert = null; this.invalidate(); }
      const seg = this.findSegAt(x, y);
      if (!seg) {
        // A row's empty tail still claims the drag so a drop there fires (OS
        // file drags append new segments past the track's end). Only file-ish
        // drags get the append hint; media-tab drags just claim silently.
        const row = this.rowAt(y);
        if (!row) {
          if (this.clipDrop || this.appendDropTrack != null) {
            this.clipDrop = null; this.appendDropTrack = null; this.invalidate();
          }
          return;  // not over a track row: don't claim the drag — no drop here
        }
        e.preventDefault();  // allow dropping in the tail
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
        const types = Array.from((e.dataTransfer && e.dataTransfer.types) || []);
        const isFileDrag = types.includes('Files') || types.includes('text/uri-list');
        const appendTrack = isFileDrag && this._pastRowEnd(row.tIdx, x)
          ? row.tIdx : null;
        if (this.clipDrop || this.appendDropTrack !== appendTrack) {
          this.clipDrop = null;
          this.appendDropTrack = appendTrack;
          this.invalidate();
        }
        return;
      }
      e.preventDefault();  // allow dropping on this block
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      // An OS file drag may carry several files; remember how many so draw()
      // can highlight every block from the target rightward that will receive
      // one. Media-tab drags and uri-list drags (no File objects yet) count 1.
      const files = e.dataTransfer && e.dataTransfer.files;
      this.fileDropCount = files && files.length > 0 ? files.length : 1;
      if (this.appendDropTrack != null) this.appendDropTrack = null;
      if (!this.clipDrop || this.clipDrop.id !== seg.id) {
        this.clipDrop = { track: seg.track, id: seg.id };
        this.invalidate();
      }
    },

    onDragLeave() {
      if (this.clipDrop || this.appendDropTrack != null || this.fileInsert) {
        this.clipDrop = null; this.fileDropCount = 1;
        this.appendDropTrack = null; this.fileInsert = null; this.invalidate();
      }
    },

    onDrop(e) {
      // Resolve the target fresh from the cursor position — dragover state can
      // be stale (or never set, if the pointer entered over a gap). A drop in
      // a row's empty tail past its last block appends new segments there;
      // otherwise fall back to whatever block was last highlighted.
      const dt = e.dataTransfer;
      const files = dt ? dt.files : null;
      const uriList = dt ? (dt.getData('text/uri-list') || '') : '';
      const text = dt ? (dt.getData('text/plain') || '') : '';
      // Only OS file drags append past the track's end; a media-tab clip drag
      // still needs an existing segment to land on.
      const hasFilePayload = (files && files.length > 0) || !!uriList.trim();
      const { x, y } = this.pos(e);
      // An OS file drag dropped near a slot boundary inserts new segments there
      // instead of assigning onto the block under the cursor — resolved fresh,
      // like the target below (dragover state can be stale).
      const ins = this._isOsFileDrag(e) ? this.fileInsertTargetAt(x, y) : null;
      let target = ins ? { track: ins.track, id: null }
                       : this.dropTargetAt(x, y, hasFilePayload);
      if (!target) target = this.clipDrop;
      this.clipDrop = null;
      this.fileDropCount = 1;
      this.appendDropTrack = null;
      this.fileInsert = null;
      this.invalidate();
      e.preventDefault();
      if (!target) return;

      // Media-tab drag: a JSON payload ({kind, name}) on text/plain, with no
      // file representations alongside it.
      if ((!files || files.length === 0) && !uriList && text) {
        let data = null;
        try { data = JSON.parse(text); } catch (_) { /* not our payload */ }
        if (data && (data.kind === 'video' || data.kind === 'audio') && data.name) {
          this.emitClipDrop(target.track, target.id, String(data.name));
          return;
        }
      }

      this.processFileDrop(target, files, uriList, text, ins ? ins.slot : null);
    },

    // Upload every dropped file (real File objects via multipart, or paths from
    // a uri-list / plain-text payload read server-side) and emit one 'filedrop'
    // carrying all stored names in drop order. ``slot`` (when set) tells Python
    // to create one new segment per file at that track slot instead of assigning
    // onto existing segments. Shared by the element-level and document-level
    // drop paths.
    processFileDrop(target, files, uriList, text, slot = null) {
      const uploads = [];
      if (files && files.length > 0) {
        for (const file of Array.from(files)) {
          const form = new FormData();
          form.append('file', file, file.name);
          uploads.push(fetch('/api/projects/files', { method: 'POST', body: form })
            .then(resp => {
              if (!resp.ok) throw new Error(`upload failed: ${resp.status}`);
              return resp.json();
            })
            .then(data => String(data.name)));
        }
      } else {
        const paths = [];
        for (const line of [...uriList.split('\n'), ...text.split('\n')]) {
          const p = this.uriToPath(line);
          if (p && !paths.includes(p)) paths.push(p);
        }
        for (const p of paths) {
          uploads.push(fetch('/api/projects/files/from-path', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ path: p }),
          })
            .then(resp => {
              if (!resp.ok) throw new Error(`upload failed: ${resp.status}`);
              return resp.json();
            })
            .then(data => String(data.name)));
        }
      }

      Promise.all(uploads).then(names => {
        names = names.filter(Boolean);
        if (names.length) this.emitFileDrop(target.track, target.id, names, slot);
      }).catch(err => {
        console.error('file drop upload failed:', err);
      });
    },

    // ---- document-level OS file drag interception -------------------------
    // Catches drags that never reach the element handlers (XnViewMP multi-select
    // and similar). Only acts when the cursor is over our canvas.
    _canvasPos(e) {
      const c = this.$refs.canvas;
      if (!c) return null;
      const r = c.getBoundingClientRect();
      // Outside the canvas box entirely — not ours to handle.
      if (e.clientX < r.left || e.clientX > r.right
          || e.clientY < r.top || e.clientY > r.bottom) return null;
      return { x: e.clientX - r.left, y: e.clientY - r.top };
    },

    _isOsFileDrag(e) {
      const types = Array.from((e.dataTransfer && e.dataTransfer.types) || []);
      return types.includes('Files') || types.includes('text/uri-list');
    },

    docFileDragOver(e) {
      if (!this._isOsFileDrag(e)) return;       // media-tab / other drags: leave alone
      const pos = this._canvasPos(e);
      if (!pos) return;                          // cursor not over the timeline canvas
      // Near a slot boundary -> insertion mode: dropping creates one new segment
      // per file between the two existing segments.
      const ins = this.fileInsertTargetAt(pos.x, pos.y);
      if (ins) {
        e.preventDefault();
        e.stopPropagation();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
        const changed = this.clipDrop || this.appendDropTrack != null
          || !this.fileInsert || this.fileInsert.track !== ins.track
          || this.fileInsert.slot !== ins.slot;
        this.clipDrop = null;
        this.appendDropTrack = null;
        this.fileInsert = ins;
        if (changed) this.invalidate();
        return;
      }
      if (this.fileInsert) { this.fileInsert = null; this.invalidate(); }
      const seg = this.findSegAt(pos.x, pos.y);
      if (!seg) {
        // Past the track's last block but still within its row: claim the drag
        // and show the append hint — dropping there creates new segments.
        const row = this.rowAt(pos.y);
        if (!row) {
          if (this.clipDrop || this.appendDropTrack != null) {
            this.clipDrop = null; this.appendDropTrack = null; this.invalidate();
          }
          return;
        }
        e.preventDefault();
        e.stopPropagation();
        if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
        const appendTrack = this._pastRowEnd(row.tIdx, pos.x) ? row.tIdx : null;
        if (this.clipDrop || this.appendDropTrack !== appendTrack) {
          this.clipDrop = null;
          this.appendDropTrack = appendTrack;
          this.invalidate();
        }
        return;
      }
      e.preventDefault();
      e.stopPropagation();                      // don't let element handlers double-claim
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      const files = e.dataTransfer && e.dataTransfer.files;
      this.fileDropCount = files && files.length > 0 ? files.length : 1;
      if (this.appendDropTrack != null) this.appendDropTrack = null;
      if (!this.clipDrop || this.clipDrop.id !== seg.id) {
        this.clipDrop = { track: seg.track, id: seg.id };
        this.invalidate();
      }
    },

    docFileDrop(e) {
      if (!this._isOsFileDrag(e)) return;
      const pos = this._canvasPos(e);
      if (!pos) return;
      e.preventDefault();
      e.stopPropagation();

      // Resolve the target: a slot boundary near the cursor inserts new segments
      // there; else the block under it, append mode past the row's last segment,
      // or the row's nearest segment.
      const ins = this.fileInsertTargetAt(pos.x, pos.y);
      let target = ins ? { track: ins.track, id: null }
                       : this.dropTargetAt(pos.x, pos.y, true);
      if (!target) target = this.clipDrop;
      this.clipDrop = null;
      this.fileDropCount = 1;
      this.appendDropTrack = null;
      this.fileInsert = null;
      this.invalidate();
      if (!target) return;

      const dt = e.dataTransfer;
      const files = dt ? dt.files : null;
      const uriList = dt ? (dt.getData('text/uri-list') || '') : '';
      const text = dt ? (dt.getData('text/plain') || '') : '';
      this.processFileDrop(target, files, uriList, text, ins ? ins.slot : null);
    },

    // Scrub seeks stream to Python (throttled while dragging) so the
    // compositor preview follows the playhead; `force` bypasses the throttle.
    clampScrub(x) {
      return Math.min(this.xToTime(x), Math.max(this.maxTotal(), 0));
    },
    emitSeek(force) {
      const now = performance.now();
      if (!force && now - this.lastSeekEmit < SEEK_EMIT_MS) return;
      this.lastSeekEmit = now;
      this.$emit('seek', { t: round3(this.scrubT != null ? this.scrubT : 0) });
    },

    // ---- mouse handling ---------------------------------------------------
    pos(e) {
      const r = this.$refs.canvas.getBoundingClientRect();
      return { x: e.clientX - r.left, y: e.clientY - r.top };
    },

    onDown(e) {
      const { x, y } = this.pos(e);
      this.downX = x;
      this.downY = y;
      this.resizeMoved = false;

      // Cmd/Option-click on a beat tick -> mark that beat as the onset (bar 1).
      // Checked before scrubbing so the modifier click doesn't also seek.
      if (y < SEG_TOP - 6 && (e.metaKey || e.altKey)
          && this.beats && this.beats.beats && this.beats.beats.length > 0) {
        const tol = ONSET_TOL_PX / PPS;
        let bestIdx = -1, bestD = Infinity;
        for (let i = 0; i < this.beats.beats.length; i++) {
          if (this.beats.beats[i] > this.xToTime(x) + tol) break;  // sorted
          const d = Math.abs(this.timeToX(this.beats.beats[i]) - x);
          if (d < bestD) { bestD = d; bestIdx = i; }
        }
        if (bestIdx >= 0 && bestD <= ONSET_TOL_PX) {
          this.onsetIdx = bestIdx;
          this.$emit('beatonset', { index: bestIdx, t: this.beats.beats[bestIdx] });
          this.invalidate();
          return;
        }
      }

      // Grabbed a section-change line -> drag it to a new time (snapping to a
      // beat when the toggle is on). Checked before resize/reorder so the thin
      // dashed line wins over whatever block edge or interior sits under it.
      const b = this.findBoundaryAt(x, y);
      if (b) {
        this.bndDragIdx = b.index;
        this.bndDragT = b.t;
        this.bndOffsetX = this.timeToX(b.t) - x;
        this.bndMoved = false;
        return;
      }

      // Ruler band (above the rows) -> scrub the playhead. Starts immediately
      // so a plain click seeks too; dragging streams 'seek' events.
      if (y < SEG_TOP - 6) {
        this.scrubbing = true;
        this.scrubT = this.clampScrub(x);
        this.lastSeekEmit = 0;
        this.emitSeek(true);
        this.draw();  // playhead-only: the static layer is unchanged
        if (this.$refs.canvas) this.$refs.canvas.style.cursor = 'ew-resize';
        return;
      }

      // Grabbed a segment's right edge -> resize it (selection is unchanged).
      const h = this.findResizeHandleAt(x, y);
      if (h) {
        this.resizeId = h.id;
        this.resizeTrack = h.track;
        this.resizeStart = h.start;
        this.resizeOffsetX = this.timeToX(h.end) - x;
        return;
      }

      // Grabbed a block interior -> potential reorder drag (engages on movement).
      const seg = this.findSegAt(x, y);
      if (seg) {
        const idx = this.layoutOf(seg.track).findIndex(s => s.id === seg.id);
        if (idx >= 0) {
          this.segDragFrom = idx;
          this.segDragTrack = seg.track;
          this.segDragEngaged = false;
          this.dropTrack = seg.track;  // follows the pointer once engaged
          this.dropIndex = -1;
          this.dropTo = -1;
        }
      }
    },

    onMove(e) {
      const { x, y } = this.pos(e);
      const canvas = this.$refs.canvas;

      if (this.scrubbing) {
        this.scrubT = this.clampScrub(x);
        this.emitSeek(false);  // throttled — the preview follows along
        this.draw();  // playhead-only: the static layer is unchanged
        return;
      }

      if (this.resizeId !== null) {
        this.resizeMoved = true;
        const track = this.trackList[this.resizeTrack];
        const seg = track ? track.segments.find(s => s.id === this.resizeId) : null;
        if (seg) {
          const end = this.xToTime(x + this.resizeOffsetX);
          // Beat snapping: lock the dragged edge to a nearby beat so segment
          // boundaries land on the music. Snapped durations keep full precision
          // (round1 would pull them off the beat).
          const snapped = this.nearestBeat(end);
          let dur = snapped != null ? snapped - this.resizeStart
                                    : round1(end - this.resizeStart);
          // Cap at the clip's remaining content — its length minus where playback
          // starts within it (the Edit tab's offset) — so a segment never outlasts
          // its clip and loops it. Segments without a known clip length stay
          // uncapped; the floor keeps the cap above MIN_DURATION for tiny clips.
          if (seg.clipDur != null) {
            dur = Math.min(dur, seg.clipDur - seg.clipOff);
          }
          seg.duration = Math.max(MIN_DURATION, dur);
          this.resize(); // local only — grows the canvas if needed, then redraws
        }
        canvas.style.cursor = 'ew-resize';
        return;
      }

      if (this.bndDragIdx >= 0) {
        this.bndMoved = true;
        const t = Math.max(0, this.xToTime(x + this.bndOffsetX));
        // Beat snapping: lock the line to a nearby beat so section changes land
        // on the music (same radius as resize edges). Unsnapped times keep full
        // precision — round1 would pull them off the grid.
        const snapped = this.nearestBeat(t);
        this.bndDragT = snapped != null ? snapped : round3(t);
        this.invalidate();  // the dragged line moved (static layer)
        canvas.style.cursor = 'ew-resize';
        return;
      }

      if (this.segDragFrom >= 0) {
        if (!this.segDragEngaged) {
          if (Math.hypot(x - this.downX, y - this.downY) <= 4) return;
          this.segDragEngaged = true;
        }
        // The target row follows the pointer: hovering another row turns the
        // drag into a cross-track move. Over a gap between rows (or above /
        // below them) the last hovered row stays the target.
        const row = this.rowAt(y);
        if (row) this.dropTrack = row.tIdx;
        const crossTrack = this.dropTrack !== this.segDragTrack;
        // Snap to the nearest slot boundary *on the target row*. Dropping at
        // boundary b inserts before original slot b, so within one track a
        // segment dragged from an earlier slot lands one to the left ("release
        // just past itself" is a no-op); across tracks there's nothing to
        // adjust for — the destination slots are counted without the dragged
        // segment. An empty target row still accepts the drop at its only
        // boundary (slot 0).
        const bounds = this.boundsOf(this.dropTrack);
        const n = bounds.length;
        if (crossTrack || n >= 3) {
          let best = -1, bestD = Infinity;
          for (let k = 0; k < n; k++) {
            const d = Math.abs(this.timeToX(bounds[k]) - x);
            if (d < bestD) { bestD = d; best = k; }
          }
          this.dropIndex = best;
          const to = crossTrack ? best : best - (this.segDragFrom < best ? 1 : 0);
          this.dropTo = Math.max(0, Math.min(n - (crossTrack ? 1 : 2), to));
        } else {
          this.dropIndex = -1;
          this.dropTo = -1;
        }
        this.invalidate();  // lifted block + insertion indicator moved
        canvas.style.cursor = 'grabbing';
        return;
      }

      if (this.findBoundaryAt(x, y)) canvas.style.cursor = 'ew-resize';  // energy-strip handle
      else if (y < SEG_TOP - 6) canvas.style.cursor = 'ew-resize';  // ruler band: scrubbable
      else if (this.findResizeHandleAt(x, y)) canvas.style.cursor = 'ew-resize';
      else if (this.findSegAt(x, y)) canvas.style.cursor = 'grab';
      else canvas.style.cursor = 'default';
    },

    onUp() {
      if (this.scrubbing) {
        this.scrubbing = false;
        this.emitSeek(true);  // the settled position always lands
        // The click that follows a scrub must not select whatever row band the
        // pointer happens to be over. scrubT stays until the cursor prop echo
        // converges (see the watcher), so the playhead doesn't flicker back.
        this.suppressNextClick = true;
        if (this.$refs.canvas) this.$refs.canvas.style.cursor = 'default';
        return;
      }

      if (this.bndDragIdx >= 0) {
        const idx = this.bndDragIdx;
        const t = this.bndDragT;
        this.bndDragIdx = -1;
        this.bndDragT = null;
        // Only a real move emits — a plain click on the line changes nothing.
        // Python echoes the settled boundaries back via the structure prop.
        if (this.bndMoved && t != null) {
          this.$emit('boundarymove', { index: idx, t: round3(t) });
          this.suppressNextClick = true;  // swallow the click that follows the drag
        }
        this.invalidate();
      }

      if (this.resizeId !== null) {
        const id = this.resizeId;
        const track = this.resizeTrack;
        this.resizeId = null;
        this.resizeTrack = -1;
        if (this.resizeMoved) {
          const t = this.trackList[track];
          const seg = t ? t.segments.find(s => s.id === id) : null;
          if (seg) this.emitResize(track, id, seg.duration); // settled
        }
      }

      if (this.segDragFrom >= 0) {
        let didReorder = false;
        const crossTrack = this.dropTrack !== this.segDragTrack;
        // A same-track drop back into the original slot is a no-op; across
        // tracks any slot is a real move.
        const noop = !crossTrack && this.dropTo === this.segDragFrom;
        if (this.segDragEngaged && this.dropTo >= 0 && !noop) {
          this.emitReorder(this.dropTrack, this.segDragTrack,
                           this.segDragFrom, this.dropTo);
          didReorder = true;
        }
        this.segDragFrom = -1;
        this.segDragTrack = -1;
        this.segDragEngaged = false;
        this.dropTrack = -1;
        this.dropIndex = -1;
        this.dropTo = -1;
        if (didReorder) this.suppressNextClick = true; // swallow the click that follows
        else this.invalidate();                        // clear indicator + lifted styling
      }

      if (this.$refs.canvas) this.$refs.canvas.style.cursor = 'default';
    },

    onClick(e) {
      // A completed drag ends with a click too — ignore it.
      if (this.resizeMoved) { this.resizeMoved = false; return; }
      if (this.suppressNextClick) { this.suppressNextClick = false; return; }

      const { x, y } = this.pos(e);
      const row = this.rowAt(y);
      if (!row) return; // above/below the rows or in a gap: inert

      const seg = this.findSegAt(x, y);
      // Clicking a segment selects it (and its track); clicking anywhere else in
      // the row — empty space or the gutter label — selects just that track.
      // Highlight optimistically so feedback is instant; the 'select' event's
      // server echo confirms (or corrects) it via the ``selected`` watcher.
      const next = { track: row.tIdx, id: seg ? seg.id : null };
      if (!this.localSelected || this.localSelected.track !== next.track
          || this.localSelected.id !== next.id) {
        this.localSelected = next;
        this.invalidate();  // selection tint is part of the static layer
      }
      this.emitSelect(row.tIdx, seg ? seg.id : null);
    },
  },
};