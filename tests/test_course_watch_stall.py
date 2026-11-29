"""Course watch stall detection: a run whose step callback never came back no
longer blocks every later start (App._start_course_watch / _cw_touch). Stubs
only — no browser, no DB.

Run: python tests/test_course_watch_stall.py
"""
import importlib.util
import os
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _app():
    spec = importlib.util.spec_from_file_location(
        "launcher_cw_test", os.path.join(ROOT, "scripts", "launcher.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    logs, started = [], []
    a = types.SimpleNamespace(
        _append_log=lambda m, **kw: logs.append(m),
        _offline=False,
        worker=types.SimpleNamespace(ready_event=types.SimpleNamespace(is_set=lambda: True)),
        settings=types.SimpleNamespace(course_watch_courses="C949, C769"),
        _my_caseload_courses=lambda: ["C769"],
        _cw_next=lambda: started.append(True),
        _CW_STALL_S=L.App._CW_STALL_S)
    a._parse_courses = L.App._parse_courses
    a._cw_touch = L.App._cw_touch.__get__(a)
    return L, a, logs, started


def test_running_watch_reports_progress():
    L, a, logs, started = _app()
    a._cw = {"courses": ["C949", "C769"], "i": 0, "t0": time.time() - 600,
             "summary": [], "manual": False}
    a._cw_touch("assessments")
    assert L.App._start_course_watch(a, manual=True) is False
    assert "on C949 (assessments, course 1 of 2)" in logs[-1], logs
    assert "10 min so far" in logs[-1] and not started


def test_stuck_watch_is_cleared_and_restarted():
    L, a, logs, started = _app()
    old = time.time() - L.App._CW_STALL_S - 120
    a._cw = {"courses": ["C769"], "i": 0, "t0": old, "t_last": old,
             "stage": "roster", "summary": [], "manual": False}
    assert L.App._start_course_watch(a, manual=True) is True
    assert any("looked stuck (C769, roster" in m for m in logs), logs
    assert a._cw["courses"] == ["C949", "C769"] and started == [True]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
