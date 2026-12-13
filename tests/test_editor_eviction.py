"""Action editor: only the most recently opened editors stay alive.

Each editor is a big widget tree (~300-500 Windows USER handles); keeping every
opened one hit Windows' per-process limit and the next editor drew half-empty
("No more menus can be allocated"). App._evict_old_editors drops the least
recently opened beyond _MAX_LIVE_EDITORS — never the current one, and never
while there are unsaved edits — then re-takes the unsaved-edits baseline.
Stand-ins only.

Run: python tests/test_editor_eviction.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def _app(n_open, dirty=False):
    from scripts import launcher
    app = object.__new__(launcher.App)
    destroyed = []

    def ed(name):
        return types.SimpleNamespace(frame=types.SimpleNamespace(
            destroy=lambda: destroyed.append(name)))
    names = [f"a{i}" for i in range(n_open)]
    app.scenario_editors = {n: ed(n) for n in names}
    app._editor_lru = list(names)                # a0 oldest … newest last
    app._current_scenario = names[-1]
    app._editor_is_dirty = lambda: dirty
    app._editor_signature = lambda: "sig:" + ",".join(app.scenario_editors)
    app._editor_baseline = "old"
    return app, destroyed


def test_drops_oldest_beyond_cap_and_rebaselines():
    app, destroyed = _app(9)
    cap = app._MAX_LIVE_EDITORS
    app._evict_old_editors(keep="a8")
    assert len(app.scenario_editors) == cap
    assert destroyed == [f"a{i}" for i in range(9 - cap)]   # oldest first
    assert "a8" in app.scenario_editors
    assert app._editor_lru == [n for n in app._editor_lru if n in app.scenario_editors]
    assert app._editor_baseline == "sig:" + ",".join(app.scenario_editors)


def test_keeps_current_and_keep_even_if_oldest():
    app, destroyed = _app(8)
    app._current_scenario = "a0"                 # oldest but on screen
    app._evict_old_editors(keep="a1")
    assert "a0" in app.scenario_editors and "a1" in app.scenario_editors
    assert len(app.scenario_editors) == app._MAX_LIVE_EDITORS


def test_nothing_dropped_with_unsaved_edits_or_under_cap():
    app, destroyed = _app(9, dirty=True)
    app._evict_old_editors(keep="a8")
    assert destroyed == [] and len(app.scenario_editors) == 9
    assert app._editor_baseline == "old"
    app, destroyed = _app(3)
    app._evict_old_editors(keep="a2")
    assert destroyed == []


def test_editors_built_outside_the_tab_strip_count_as_oldest():
    app, destroyed = _app(7)
    app._editor_lru = ["a3", "a4", "a5", "a6"]   # a0-a2 built at save time
    app._evict_old_editors(keep="a6")
    assert destroyed == ["a0"]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
