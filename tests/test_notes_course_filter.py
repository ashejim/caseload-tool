"""Review notes ▸ course filter: the dropdown lists the Course Codes found in
the loaded notes (with counts, the student's current course first, plus
'(no course)'), picking one shows only that course's notes, and the course
shows in each note's meta line. Stand-ins only.

Run: python tests/test_notes_course_filter.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_course_choices_and_filter():
    import tkinter as tk
    from scripts import launcher
    root = tk.Tk()
    root.withdraw()
    try:
        p = object.__new__(launcher.CaseloadPanel)
        box = tk.Text(root)
        p._ensure_notes_text = lambda: box
        p._notes_open = set()
        p._notes_filter = ""
        p._notes_course = ""
        p._qv_row = {"CourseCode": "C949"}
        p._note_author_label = lambda nt: nt.get("author_name", "")
        p._last_notes_label = "Ann Lee"
        titles = []
        p.notes_title = types.SimpleNamespace(
            configure=lambda **k: titles.append(k["text"]))
        p._size_notes_text = lambda: None
        p.frame = types.SimpleNamespace(after_idle=lambda f: None)
        p._last_notes = [
            {"date": "2026-12-01", "type": "Email", "course": "C769",
             "subject": "Old course note", "text": "a"},
            {"date": "2026-12-02", "type": "Call", "course": "c949",
             "subject": "Current course note", "text": "b"},
            {"date": "2026-12-03", "type": "Admin", "course": "",
             "subject": "General note", "text": "c"},
            {"date": "2026-12-04", "type": "Email", "course": "C949",
             "subject": "Second C949 note", "text": "d"},
        ]
        assert p._notes_course_choices() == [
            "All courses", "C949 (2)", "C769 (1)", "(no course) (1)"]
        p._render_notes()
        text = box.get("1.0", "end")
        assert "Old course note" in text and "General note" in text
        assert "C769" in text                         # course in the meta line
        p._on_notes_course("C949 (2)")
        text = box.get("1.0", "end")
        assert "Current course note" in text and "Second C949 note" in text
        assert "Old course note" not in text and "General note" not in text
        assert titles[-1] == "Notes for Ann Lee (2 of 4)"
        p._on_notes_course("(no course) (1)")
        text = box.get("1.0", "end")
        assert "General note" in text and "Current course note" not in text
        p._on_notes_course("All courses")
        p._notes_filter = "c769"                      # text search hits course
        p._render_notes()
        assert "Old course note" in box.get("1.0", "end")
        assert "Second C949 note" not in box.get("1.0", "end")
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
