"""Success path ▸ 'Due actions' column (sp:<course>:@due): the actions bound to
a student's currently-Due steps, so ONE batch filter ('contains <action>')
covers an action bound to several situation steps; firing the action drops it
from the column at once (no re-pick before the next recompute). Stand-ins
only — the success-path DB reads are stubbed.

Run: python tests/test_sp_due_actions.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401

A = "C949 alt pre-A + practice"


def _path():
    from src.scenarios import PathStep, SuccessPath
    oa = lambda op, v: {"column": "OA Stage", "op": op, "value": v}  # noqa: E731
    return SuccessPath(course="C949", steps=[
        PathStep(id="rc_first_pass", action=A, stage="Readiness check sent",
                 gate=[{"column": "Pre-A First %", "op": "at least", "value": "74"}],
                 skip_when=[oa("at least", "1")]),
        PathStep(id="rc_oa_fail_1", action=A, stage="Retest after OA fail #1",
                 gate=[oa("is", "1")], skip_when=[oa("at least", "2")]),
        PathStep(id="other", action="C949 OA follow-up", stage="OA fail #1",
                 gate=[oa("is", "1")]),
    ])


def test_due_actions_column_and_batch_filter():
    from scripts import launcher
    from src import success_path as sp, caseload_filter as cf
    saved = (sp.all_step_status, sp.all_field_values, sp.all_step_done_dates)
    sp.all_step_status = lambda **k: {}
    sp.all_field_values = lambda **k: {}
    sp.all_step_done_dates = lambda **k: {}
    try:
        app = object.__new__(launcher.App)
        app._success_paths = lambda: {"C949": _path()}
        rows = [{"StudentID": "1", "CourseCode": "C949", "Pre-A First %": "85",
                 "OA Stage": "0"},
                {"StudentID": "2", "CourseCode": "C949", "Pre-A First %": "85",
                 "OA Stage": "1"},
                {"StudentID": "3", "CourseCode": "C949", "Pre-A First %": "60",
                 "OA Stage": "0"}]
        app._inject_success_path_columns(rows)
        col = "sp:C949:@due"
        assert rows[0][col] == A
        assert rows[1][col] == f"{A} | C949 OA follow-up"
        assert rows[2][col] == ""
        flt = [{"column": col, "op": "contains", "value": A}]
        assert [r["StudentID"] for r in cf.apply_filters(flt, rows)] == ["1", "2"]

        # firing the action marks the due step done AND drops it from @due
        app._caseload_rows = rows
        app.success_paths = {"C949": _path()}
        app._append_log = lambda *a, **k: None
        app._refresh_success_path_if_shown = lambda sid: None
        app._due_step_ids = lambda sid, course, path: {"rc_oa_fail_1", "other"}
        logged = []
        real = (sp.step_status, sp.log_step)
        sp.step_status = lambda sid, course: {}
        sp.log_step = lambda *a, **k: logged.append(a[2]) or True
        try:
            app._log_path_step_done(A, "2", "C949")
        finally:
            sp.step_status, sp.log_step = real
        assert logged == ["rc_oa_fail_1"]
        assert rows[1][col] == "C949 OA follow-up"
        assert [r["StudentID"] for r in cf.apply_filters(flt, rows)] == ["1"]
    finally:
        sp.all_step_status, sp.all_field_values, sp.all_step_done_dates = saved


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
