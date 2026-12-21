"""Tests for loop-aware clip swapping in frontend/preview_tab.py.

While a clip is playing in loop mode, a requested swap (e.g. an arrow-key
navigation) must not cut the running iteration short — it is queued and applied
at the end of the loop instead. The decision lives in ``defer_swap``; these
tests cover its truth table, the widget's queue/apply behavior, and the
boundary waiter's hold/apply decisions — all headless (no browser needed).

No test framework is installed in this project, so run directly with the
project venv:

    .venv/bin/python tests/test_preview_swap.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from frontend.preview_tab import PreviewTab, defer_swap  # noqa: E402


def _tab_with_looping_clip() -> PreviewTab:
    """A preview with a loaded clip and loop mode on (i.e. 'playing in loop')."""
    tab = PreviewTab()
    tab.show_clip('/clips/first.mp4')  # immediate load (loop off)
    tab._loop = True                   # user turns loop on; the clip is playing
    return tab


def _children(tab: PreviewTab) -> int:
    return len(tab.video_box.default_slot.children)


def _stub_js_bridge(tab: PreviewTab) -> None:
    """Pretend page JS is available but deliver it nowhere (headless)."""
    tab._js_available = lambda: True
    tab._js = lambda code: None

    async def fake_probe(expr):
        return {'ended': True, 'playing': False}  # boundary already reached

    tab._probe = fake_probe


def test_defer_swap_truth_table() -> None:
    assert not defer_swap(False, False)  # nothing loaded — apply now
    assert not defer_swap(True, False)   # no loop — apply now
    assert not defer_swap(False, True)   # no video to let run out — apply now
    assert defer_swap(True, True)        # playing in a loop — wait for the boundary


def test_show_clip_defers_while_looping() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    before = _children(tab)
    _stub_js_bridge(tab)

    async def main():
        tab.show_clip('/clips/second.mp4')
        assert tab._pending == ('clip', '/clips/second.mp4')  # queued, not cut short
        assert _children(tab) == before
        await asyncio.sleep(0.25)  # let the waiter poll and apply at the boundary

    asyncio.run(main())
    assert tab._pending is None and _children(tab) == 1


def test_show_clip_immediate_without_loop() -> None:
    tab = _tab_with_looping_clip()
    tab._loop = False
    tab.show_clip('/clips/second.mp4')
    assert tab._pending is None
    assert tab._video_el is not None  # swapped in place


def test_latest_request_wins() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    _stub_js_bridge(tab)

    async def main():
        tab.show_clip('/clips/b.mp4')
        tab.show_clip('/clips/c.mp4')
        assert tab._pending == ('clip', '/clips/c.mp4')  # latest wins before any poll
        await asyncio.sleep(0.25)

    asyncio.run(main())
    assert tab._pending is None and _children(tab) == 1


def test_clear_defers_while_looping() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    before = _children(tab)
    _stub_js_bridge(tab)

    async def main():
        tab.clear()
        assert tab._pending == ('clear', None)  # queued, not cut short yet
        assert _children(tab) == before
        await asyncio.sleep(0.25)

    asyncio.run(main())
    assert tab._pending is None and _children(tab) == 0 and tab._video_el is None


def test_apply_queued_clip_at_boundary() -> None:
    tab = _tab_with_looping_clip()
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping
    action, tab._pending = tab._pending, None
    tab._apply(action, autoplay=True)  # what the waiter does once _ended is seen
    assert tab._video_el is not None and tab._pending is None


def test_apply_queued_clear() -> None:
    tab = _tab_with_looping_clip()
    tab._pending = ('clear', None)  # queued while looping
    action, tab._pending = tab._pending, None
    tab._apply(action)
    assert tab._video_el is None and _children(tab) == 0


def test_applied_clip_inherits_stored_end_cap() -> None:
    tab = _tab_with_looping_clip()
    tab.set_end(4.0)
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping
    action, tab._pending = tab._pending, None
    tab._apply(action)
    assert tab._end == 4.0 and tab._video_el is not None


def test_set_end_during_pending_stores_for_incoming() -> None:
    # The outgoing element keeps its own cap for the final iteration; the new
    # duration is only remembered for the clip that will be swapped in.
    tab = _tab_with_looping_clip()
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping
    tab.set_end(6.5)
    assert tab._end == 6.5 and tab._pending == ('clip', '/clips/second.mp4')


def test_waiter_holds_until_boundary_then_applies() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping
    state = {'polls': 0}

    async def fake_probe(expr):
        state['polls'] += 1
        if state['polls'] < 3:
            return {'ended': False, 'playing': True}   # mid-iteration — hold
        return {'ended': True, 'playing': False}       # boundary reached

    tab._probe = fake_probe
    asyncio.run(tab._wait_for_boundary())
    assert state['polls'] >= 3          # waited through the running iteration
    assert tab._pending is None and tab._video_el is not None


def test_waiter_applies_immediately_when_paused() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping

    async def fake_probe(expr):
        return {'ended': False, 'playing': False}      # paused — no boundary coming

    tab._probe = fake_probe
    asyncio.run(tab._wait_for_boundary())
    assert tab._pending is None and tab._video_el is not None


def test_boundary_apply_autoplays_in_loop_mode() -> None:
    import asyncio
    tab = _tab_with_looping_clip()  # loop on — the handoff should keep playing
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping

    async def fake_probe(expr):
        return {'ended': True, 'playing': False}       # boundary reached

    tab._probe = fake_probe
    asyncio.run(tab._wait_for_boundary())
    assert tab._video_el is not None and tab._video_el._props.get('autoplay') is True


def test_paused_apply_does_not_autoplay() -> None:
    import asyncio
    tab = _tab_with_looping_clip()
    tab._pending = ('clip', '/clips/second.mp4')  # queued while looping

    async def fake_probe(expr):
        return {'ended': False, 'playing': False}      # paused in the meantime

    tab._probe = fake_probe
    asyncio.run(tab._wait_for_boundary())
    assert tab._video_el is not None and not tab._video_el._props.get('autoplay')


def test_js_bridge_routes_through_element_client() -> None:
    """JS must go through the client captured from our own element, so it works
    from any task context (the boundary waiter is a spawned task)."""
    tab = PreviewTab()
    sent = []

    class _SpyClient:
        def run_javascript(self, code, **kw):
            sent.append(code)

    tab._toolbar.client = _SpyClient()
    tab._js_available = lambda: True
    tab._arm()
    assert len(sent) == 1 and '_armed' in sent[0]


def test_probe_uses_captured_client_not_context() -> None:
    """Awaiting a probe must not depend on the current task's slot stack — this
    is what broke when the boundary waiter (a spawned task) ran it."""
    import asyncio
    tab = PreviewTab()

    class _SpyClient:
        def run_javascript(self, code, **kw):
            async def _result():
                return {'ended': True, 'playing': False}
            return _result()

    tab._toolbar.client = _SpyClient()
    state = asyncio.run(tab._probe('v?1:0'))
    assert state == {'ended': True, 'playing': False}


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_') and callable(v)]
    for t in tests:
        t()
        print(f'ok  {t.__name__}')
    print(f'{len(tests)} tests passed')


if __name__ == '__main__':
    main()
