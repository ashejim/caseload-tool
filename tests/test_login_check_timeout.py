"""Sign-in checks before a fire don't wait forever: no answer from the
browser worker in time → abort (nothing sent) with a message saying what the
worker is busy with (BrowserWorker.activity). Stand-ins only — no browser.

Run: python tests/test_login_check_timeout.py
"""
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_worker_activity_words():
    from src.browser_worker import BrowserWorker
    w = object.__new__(BrowserWorker)
    w.q = types.SimpleNamespace(qsize=lambda: 2)
    w._current_cmd = ("COURSE_ASSESS", time.time() - 40)
    w._signin_wait_t0 = None
    a = w.activity()
    assert "busy with an assessment import batch (4" in a and "2 more queued" in a
    w._current_cmd, w._signin_wait_t0 = None, time.time() - 5
    w.q = types.SimpleNamespace(qsize=lambda: 0)
    assert w.activity().startswith("waiting for a sign-in page")
    w._signin_wait_t0 = None
    assert w.activity() == "not reporting any work"
    assert "SALESFORCE_LOGIN_CHECK" in BrowserWorker._SIGNIN_SAFE_CMDS


def test_restart_jumps_the_queue_and_interrupts():
    import queue
    import threading
    from src.browser_worker import BrowserWorker
    w = object.__new__(BrowserWorker)
    w.q = queue.Queue()
    w._interrupt = threading.Event()
    w._restart_cb = None
    w.q.put(("COURSE_ASSESS", "C949", [], None))        # already queued
    cb = lambda res: None
    w.submit_restart_browser(cb)
    assert w.interrupted() and w._restart_cb is cb       # running job stops
    assert w.q.qsize() == 2                              # wake-up tuple queued
    w._interrupt.clear()
    w.request_interrupt()
    assert w.interrupted()


def test_stop_also_interrupts_the_browser_job():
    import threading
    from scripts import launcher
    app = object.__new__(launcher.App)
    app._is_busy = True
    app._stop_event = threading.Event()
    hits = []
    app.worker = types.SimpleNamespace(request_interrupt=lambda: hits.append(1))
    app._append_log = lambda *a, **k: None
    try:
        launcher.App._request_stop(app)
    except Exception:
        pass                       # later UI bits need widgets; not under test
    assert app._stop_event.is_set() and hits == [1]


def test_user_commands_run_before_background_jobs():
    import queue
    import threading
    from src import browser_worker as bwm
    q = bwm._PriorityCmdQueue()
    q.put(("REFRESH_ROSTER", []))
    q.put(("L360_MOMI_STEP", 1))
    q.put(("MONGOOSE_LOGIN_CHECK", True, None))
    q.put(("APPROVAL_CHECK", []))
    q.put(("SEND_TEXT_API", {}))
    order = [q.get_nowait()[0] for _ in range(5)]
    assert order == ["MONGOOSE_LOGIN_CHECK", "SEND_TEXT_API",       # user first,
                     "REFRESH_ROSTER", "L360_MOMI_STEP", "APPROVAL_CHECK"]  # FIFO
    try:
        q.get_nowait()
        assert False
    except queue.Empty:
        pass
    # A user command arriving mid-background-job asks the job to yield.
    w = object.__new__(bwm.BrowserWorker)
    w._interrupt = threading.Event()
    w.q = bwm._PriorityCmdQueue()
    w.q.on_put = w._on_cmd_put
    w._current_cmd = ("REFRESH_ROSTER", time.time())
    w.q.put(("COURSE_ASSESS", "C949", [], None))        # background: no yield
    assert not w._interrupt.is_set()
    w.q.put(("MONGOOSE_LOGIN_CHECK", True, None))
    assert w._interrupt.is_set()
    # …but not when the running command is itself a user command.
    w._interrupt.clear()
    w._current_cmd = ("SEND_TEXT_API", time.time())
    w.q.put(("SALESFORCE_LOGIN_CHECK", True, None))
    assert not w._interrupt.is_set()


def test_mongoose_check_times_out_with_reason():
    import customtkinter as ctk
    from scripts import launcher
    root = ctk.CTk()
    root.withdraw()
    try:
        app = object.__new__(launcher.App)
        app.root = root
        logs = []
        app._append_log = lambda m, error=None, **k: logs.append(m)
        app.worker = types.SimpleNamespace(
            ready_event=types.SimpleNamespace(is_set=lambda: True),
            submit_mongoose_login_check=lambda cb: None,      # never answers
            activity=lambda: "busy with the OA approval check (12 s)")
        app._waiting = lambda *a, **k: __import__("contextlib").nullcontext()
        real = launcher.App._wait_or_timeout
        launcher.App._wait_or_timeout = lambda self, v, s: real(self, v, 0.2)
        try:
            t0 = time.time()
            assert launcher.App._ensure_mongoose_logged_in(app) is False
            assert time.time() - t0 < 5
        finally:
            launcher.App._wait_or_timeout = real
        assert any("no answer" in m and "OA approval check" in m for m in logs)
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
