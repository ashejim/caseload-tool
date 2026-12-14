"""Viewer grid: switching to an EMPTY list (e.g. 💬 Texts before any texts were
read) must not crash. The grid had a 'shown columns' list (displaycolumns) from
the previous view; dropping the columns without resetting it raised a TclError.

Run: python tests/test_viewer_empty_rows.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_populate_empty_after_a_view_with_shown_columns():
    import tkinter as tk
    from tkinter import ttk
    from scripts import launcher
    root = tk.Tk()
    root.withdraw()
    try:
        p = object.__new__(launcher.CaseloadPanel)
        p.tree = ttk.Treeview(root, columns=("Name", "StudentID", "Course"))
        p.tree["displaycolumns"] = ("Name", "Course")     # previous view's layout
        p._source_rows = lambda: []
        shown = []
        p.empty_lbl = types.SimpleNamespace(grid=lambda **k: shown.append(True))
        p.update_freshness = lambda **k: None
        p.populate()                                      # used to raise TclError
        assert tuple(p.tree["columns"]) in ((), ("",)) and shown == [True]
    finally:
        root.destroy()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
