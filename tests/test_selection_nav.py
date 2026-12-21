"""Tests for arrow-key selection navigation in frontend/app.py.

The left/right arrows move the timeline's segment selection to the previous /
next segment *within its track*; up/down switch to the adjacent visible track.
The pure decisions live in ``selection_target`` and ``track_target``; this
exercises their edge cases.

Run with pytest from the project root:

    .venv/bin/python -m pytest tests/test_selection_nav.py
"""

from frontend.app import selection_target, track_target


IDS = ['a', 'b', 'c']


def test_right_from_none_selects_first() -> None:
    assert selection_target(IDS, None, +1) == 'a'


def test_left_from_none_selects_last() -> None:
    assert selection_target(IDS, None, -1) == 'c'


def test_right_moves_to_next() -> None:
    assert selection_target(IDS, 'a', +1) == 'b'
    assert selection_target(IDS, 'b', +1) == 'c'


def test_left_moves_to_previous() -> None:
    assert selection_target(IDS, 'c', -1) == 'b'
    assert selection_target(IDS, 'b', -1) == 'a'


def test_right_at_last_stays_put() -> None:
    # No segment beyond the last — the selection should not move.
    assert selection_target(IDS, 'c', +1) is None


def test_left_at_first_stays_put() -> None:
    assert selection_target(IDS, 'a', -1) is None


def test_empty_timeline_is_noop() -> None:
    assert selection_target([], None, +1) is None
    assert selection_target([], None, -1) is None


def test_stale_selection_is_noop() -> None:
    # The selected id is no longer on the timeline (e.g. it was deleted).
    assert selection_target(IDS, 'zzz', +1) is None
    assert selection_target(IDS, 'zzz', -1) is None


def test_single_segment_boundaries() -> None:
    # From nothing selected, either arrow lands on the only segment...
    assert selection_target(['only'], None, +1) == 'only'
    assert selection_target(['only'], None, -1) == 'only'
    # ...but once it is selected there is nowhere further to go.
    assert selection_target(['only'], 'only', +1) is None
    assert selection_target(['only'], 'only', -1) is None


# --- track_target: up/down arrow track switching -----------------------------

def test_down_from_none_selects_first_track() -> None:
    assert track_target([0, 1, 2], None, +1) == 0


def test_up_from_none_selects_last_track() -> None:
    assert track_target([0, 1, 2], None, -1) == 2


def test_down_moves_to_next_track() -> None:
    assert track_target([0, 1, 2], 0, +1) == 1
    assert track_target([0, 1, 2], 1, +1) == 2


def test_up_moves_to_previous_track() -> None:
    assert track_target([0, 1, 2], 2, -1) == 1
    assert track_target([0, 1, 2], 1, -1) == 0


def test_at_boundaries_stays_put() -> None:
    assert track_target([0, 1, 2], 2, +1) is None
    assert track_target([0, 1, 2], 0, -1) is None


def test_single_track_is_noop() -> None:
    assert track_target([0], 0, +1) is None
    assert track_target([0], 0, -1) is None


def test_no_visible_tracks_is_noop() -> None:
    assert track_target([], None, +1) is None
    assert track_target([], 0, -1) is None


def test_hidden_track_skipped_via_indices() -> None:
    # The right track (2) hidden while mirroring: down from the left track
    # lands back on main — there is no row in between.
    visible = [0, 1]
    assert track_target(visible, 1, +1) is None
    assert track_target(visible, 0, -1) is None


def test_stale_track_falls_back_to_boundary() -> None:
    # A selection pointing at a track that no longer exists (or is hidden):
    # down behaves like "nothing selected" and lands on the first visible one.
    assert track_target([0, 1], 5, +1) == 0
