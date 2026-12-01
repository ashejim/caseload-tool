"""Quit shows a 'Closing CaseloadNotes' window naming each step (so a slow
close isn't force-quit), runs the vault lock in a thread while the window
keeps drawing, and stops new Tk timers once closing starts. No real vault,
browser or data files — stand-ins only.

Run: python tests/test_closing_window.py
"""
import os
import sys
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_close_shows_steps_and_locks_in_a_thread():
    import customtkinter as ctk
    from scripts import launcher
    root = ctk.CTk()
    root.withdraw()
    seen, late = [], []
    app = object.__new__(launcher.App)
    app.root = root
    app._is_busy = False
    app._save_window_state = lambda: None
    app.hotkey_listener = None
    app.caseload_window = None
    app.caseload_panel = None

    class Worker:
        thread = threading.Thread(target=lambda: time.sleep(0.2), daemon=True)

        def shutdown(self):
            self.thread.start()
    app.worker = Worker()

    class Managed:
        def lock_all(self, progress=None):
            assert threading.current_thread().name == "lock-on-exit"
            progress("history.db", 5 * 1_048_576)
            time.sleep(0.3)
            return []
    app._managed = Managed()
    app._vault = types.SimpleNamespace(is_unlocked=True)
    real_say = launcher.App._show_closing_window

    def spy(self):
        say = real_say(self)

        def wrapped(t):
            if not seen or seen[-1] != t:
                seen.append(t)
            # A worker callback arriving mid-close must not run.
            self.root.after(0, lambda: late.append(1))
            say(t)
        return wrapped
    launcher.App._show_closing_window = spy
    real_exit = launcher.os._exit
    launcher.os._exit = lambda code: None
    try:
        launcher.App._on_close(app)
    finally:
        launcher.App._show_closing_window = real_say
        launcher.os._exit = real_exit
    assert seen[0] == "Saving your layout…"
    assert "Closing the automation browser…" in seen
    assert "Encrypting history.db (5 MB)…" in seen
    assert seen[-1] == "Done — closing." and late == []


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
