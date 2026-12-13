"""Window drag-resize 'freeze': heavy panes are hidden during a resize and
restored after. Only GRID-managed panes may be frozen — the action editor's
editor_content is a PanedWindow pane, and grid_remove()/grid() on it re-attached
it with grid at the PanedWindow's top-left (a small box over the action list).

Run: python tests/test_resize_freeze_panes.py
"""
import os
import sys
import tkinter as tk

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_paned_pane_is_left_alone_grid_pane_is_frozen_and_restored():
    from scripts import launcher
    root = tk.Tk()
    root.withdraw()
    try:
        paned = tk.PanedWindow(root)
        paned.pack(fill="both", expand=True)
        left, editor_content = tk.Frame(paned), tk.Frame(paned)
        paned.add(left)
        paned.add(editor_content)
        holder = tk.Frame(root)
        holder.pack()
        detail = tk.Frame(holder, width=50, height=50)
        detail.grid(row=0, column=0)
        root.deiconify()
        root.update()

        app = object.__new__(launcher.App)
        app.editor_content = editor_content
        app._editor_visible = True
        app.caseload_panel = type("P", (), {"detail_scroll": detail})()
        app._freeze_panes_for_resize()
        assert app._frozen_panes == [detail]
        assert editor_content.winfo_manager() == "panedwindow"
        app._resize_frozen = True
        app._unfreeze_panes_after_resize()
        root.update()
        assert editor_content.winfo_manager() == "panedwindow"
        assert detail.winfo_manager() == "grid" and detail.winfo_ismapped()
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
