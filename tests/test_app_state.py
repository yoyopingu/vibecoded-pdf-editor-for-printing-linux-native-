"""Shared document state and ownership of the visible tool overlay."""

from tools.app_state import AppState


def test_overlay_ownership_prevents_stale_tool_from_clearing_current_overlay():
    state = AppState()
    first, second = object(), object()
    changes = []
    state.preview_overlay_changed.connect(changes.append)
    state.set_preview_overlay(first, {'kind': 'numbers'})
    state.set_preview_overlay(second, {'kind': 'numbers'})
    state.clear_preview_overlay(first)
    assert state.preview_overlay == {'kind': 'numbers'}
    assert len(changes) == 1
    state.clear_preview_overlay(second)
    assert state.preview_overlay is None
    assert changes[-1] is None


def test_page_change_signal_is_emitted_only_when_page_changes():
    state = AppState()
    changes = []
    state.current_page_changed.connect(changes.append)
    state.current_page = 0
    state.current_page = 2
    state.current_page = 2
    assert changes == [2]
