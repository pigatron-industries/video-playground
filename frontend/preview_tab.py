"""The "Preview" panel as a standalone widget.

Shows the rendered clip for the selected segment (or an earlier take). It owns
only the video element + loop toggle + status line; deciding *which* clip to
show — and the cache-busting timestamp so re-renders actually reload — is done
here, while the decision of *when* to swap clips stays in ``app.py``.

A swap requested while the current clip is still playing in loop mode does not
cut that iteration short: it is queued (see ``defer_swap``) and applied at the
moment the running loop reaches its end, so arrow-key navigation hands off
seamlessly from one segment to the next.
"""

import asyncio
import logging
import time

from nicegui import core as _ng_core
from nicegui import ui

log = logging.getLogger(__name__)


def defer_swap(has_video: bool, loop_on: bool) -> bool:
    """Whether a clip swap should wait for the current iteration to finish.

    Only an active preview in loop mode keeps playing past the request; with no
    video loaded or loop off there is nothing left to run out, so the swap (or
    clear) applies immediately."""
    return has_video and loop_on


class PreviewTab:
    """Video preview box + loop toggle + a one-line status caption."""

    _VIDEO_CLASS = 'preview-clip'
    _BTN_CLASS = 'loop-toggle-btn'
    _POLL_SECONDS = 0.1

    def __init__(self, *, initial_message='Select a video segment to preview its rendered clip here.') -> None:
        self._video_el: ui.video | None = None
        self._loop = False
        self._end: float | None = None  # playback cap remembered for every element we create
        self._pending: tuple[str, str | None] | None = None  # ('clip', src) or ('clear', None)
        self._waiter: asyncio.Task | None = None
        with ui.column().classes('items-stretch gap-2 w-full').style(
            'height: 100%; overflow-y: auto; padding: 10px'
        ):
            # Toolbar (rebuilt on toggle so Quasar renders correct state from scratch)
            self._toolbar = ui.row().classes('items-center w-full no-wrap').style('gap: 4px')
            self._build_loop_btn()
            self.video_box = ui.column().classes('w-full')

    def _build_loop_btn(self) -> None:
        """(Re)create the loop button with props matching the current state."""
        self._toolbar.clear()
        with self._toolbar:
            if self._loop:
                ui.button(icon='repeat', on_click=self._toggle_loop).props(
                    'round dense color=positive text-color=white'
                ).tooltip('Loop playback (on)')
            else:
                ui.button(icon='repeat', on_click=self._toggle_loop).props(
                    'round dense flat'
                ).tooltip('Loop playback (off)')

    def _toggle_loop(self) -> None:
        """Flip the loop state, rebuild the button, and sync the video element."""
        self._loop = not self._loop
        self._build_loop_btn()
        self._sync_loop()

    # -- page JS helpers ------------------------------------------------------
    @property
    def _video_js(self) -> str:
        """JS preamble that resolves this panel's live <video> node (or null)."""
        return (f'var c=document.querySelector(".{self._VIDEO_CLASS}");'
                f'v=c&&(c.tagName==="VIDEO"?c:c.querySelector("video"));')

    def _client(self):
        """The client that owns this panel, resolved from an element we own.

        JS must go through it directly rather than ``ui.run_javascript``: the
        context-based form resolves against the *current task's* slot stack,
        which a spawned waiter task does not have."""
        return self._toolbar.client

    def _js_available(self) -> bool:
        """Whether page JS can actually run (a live NiceGUI loop must exist)."""
        return _ng_core.loop is not None

    def _js(self, code: str) -> None:
        """Fire-and-forget page JS; a no-op when there is no live client (tests)."""
        if not self._js_available():
            return  # headless — nothing to run the JS against
        self._client().run_javascript(code)

    async def _probe(self, expr: str):
        js = f'(function(){{{self._video_js}return {expr};}})();'
        return await self._client().run_javascript(js)

    def _sync_loop(self) -> None:
        """Apply the current loop state to the loaded <video> node in place."""
        if self._video_el is None:
            return
        val = 'true' if self._loop else 'false'
        self._js(f'(function(){{{self._video_js}if(v)v.loop={val};}})();')

    # -- playback cap + boundary watcher ---------------------------------------
    def set_end(self, end: float | None) -> None:
        """Cap playback at ``end`` seconds without touching the file.

        The cap is remembered so every element we create inherits it; while a
        swap is pending the outgoing element keeps its own cap for that final
        iteration."""
        self._end = end
        if self._video_el is None or self._pending is not None:
            return
        self._bind_end()

    def _bind_end(self) -> None:
        """Apply the stored cap + boundary watcher to the current <video> node.

        The rAF watcher marks ``v._ended`` at the moment an iteration ends — at
        the ``_end`` cap, or when a native loop wraps because the clip file is
        shorter than the cap — but only while armed by a queued swap."""
        if self._video_el is None:
            return
        val = 'null' if self._end is None else f'{self._end:.3f}'
        self._js(f'''(function(){{
      {self._video_js}
      if(!v) return;
      v._end={val};
      if(v._limitBound) return;
      v._limitBound=true;
      var last=v.currentTime;
      (function tick(){{
        if(v.loop && v._armed && v.currentTime < last - 0.25){{ v._ended=true; }}
        last=v.currentTime;
        if(v._end!=null && v.currentTime>=v._end){{
          if(v._armed){{ v._ended=true; v.pause(); }}
          else if(v.loop){{ v.currentTime=0; v.play(); }}
          else {{ v.pause(); v.currentTime=v._end; }}
        }}
        requestAnimationFrame(tick);
      }})();
    }})();''')

    def _arm(self) -> None:
        """Tell the live element a swap is queued so its next boundary reports it."""
        self._js(f'(function(){{{self._video_js}if(v){{v._armed=true; v._ended=false;}}}})();')

    # -- public surface ---------------------------------------------------------
    def show_clip(self, src: str) -> None:
        """Replace the preview with a freshly-loaded video at ``src`` — now, or
        at the end of the running loop iteration when one is playing (see
        ``defer_swap``). A cache-busting query string is appended so the browser
        fetches the new file instead of replaying a previously rendered clip."""
        if defer_swap(self._video_el is not None, self._loop) and self._js_available():
            self._pending = ('clip', src)
            self._arm()
            if not self._ensure_waiter():
                self._apply(('clip', src))  # can't wait — swap now rather than strand it
            return
        self._pending = None
        self._show_now(src)

    def clear(self) -> None:
        """Empty the preview — now, or at the end of the running loop iteration."""
        if defer_swap(self._video_el is not None, self._loop) and self._js_available():
            self._pending = ('clear', None)
            self._arm()
            if not self._ensure_waiter():
                self._apply(('clear', None))  # can't wait — apply now rather than strand it
            return
        self._pending = None
        self.video_box.clear()
        self._video_el = None

    # -- deferred swap ------------------------------------------------------------
    def _show_now(self, src: str, *, autoplay: bool = False) -> None:
        self.video_box.clear()
        with self.video_box:
            v = ui.video(f'{src}?t={int(time.time())}').classes(self._VIDEO_CLASS).style(
                'width:100%; aspect-ratio:16/9; background:#111'
            )
            if self._loop:
                v.props('loop')
            if autoplay:
                v.props('autoplay')
        self._video_el = v
        self._bind_end()

    def _ensure_waiter(self) -> bool:
        """Start the boundary waiter (idempotent while one is still running)."""
        if self._waiter is not None and not self._waiter.done():
            return True
        try:
            self._waiter = asyncio.get_running_loop().create_task(self._wait_for_boundary())
        except RuntimeError:
            return False  # no event loop (headless) — caller applies immediately
        return True

    async def _wait_for_boundary(self) -> None:
        """Apply the queued swap once the running iteration ends.

        The rAF watcher sets ``_ended`` at the cap or on a native loop wrap; we
        poll for it, and also apply right away if playback is paused in the
        meantime (there would be no boundary coming to wait for)."""
        try:
            while self._pending is not None:
                await asyncio.sleep(self._POLL_SECONDS)
                state = await self._probe('v?{ended:!!v._ended,playing:!v.paused&&!v.ended}:null')
                if self._pending is None:
                    return
                if state is None:
                    # element gone — no boundary will ever come; apply now
                    action, self._pending = self._pending, None
                    self._apply(action, autoplay=self._loop)
                    return
                if not (state['ended'] or not state['playing']):
                    continue  # still mid-iteration — keep waiting
                action, self._pending = self._pending, None
                # A boundary means it was playing up to that point — keep the
                # flow going; a pause in the meantime should be respected.
                self._apply(action, autoplay=self._loop if state['ended'] else False)
        except Exception:  # noqa: BLE001 — don't strand the queued swap silently
            log.exception('preview boundary wait failed')
            if self._pending is not None:
                action, self._pending = self._pending, None
                self._apply(action, autoplay=self._loop)

    def _apply(self, action: tuple[str, str | None], *, autoplay: bool = False) -> None:
        kind, payload = action
        if kind == 'clear':
            self.video_box.clear()
            self._video_el = None
            return
        self._show_now(payload, autoplay=autoplay)
