"""Before a course-assessment-aware action (C949) routes or sends, the
students' OA / pre-A positions are re-imported so routing sees where they are
NOW — a student who failed the OA since the last import must not get the
pre-A follow-up. Also: '<stage> done' dates on the success path, and add-ons
sharing one send history. Stand-ins only; no browser, no real DB.

Run: python tests/test_positions_refresh.py
"""
import os
import sys
import tempfile
import textwrap
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_stage_done_date_is_any_step_of_the_stage():
    from src import success_path as spm
    from src.scenarios import PathStep
    steps = [PathStep(id="near", stage="OA fail #1", gate=[{"column": "OA Stage", "op": "is", "value": "1"}]),
             PathStep(id="far", stage="OA fail #1", gate=[{"column": "OA Stage", "op": "is", "value": "1"}]),
             PathStep(id="retest", stage="Retest", gate=[
                 {"column": "OA fail #1 done", "op": "is on or before", "value": "today-7d"}])]
    st = lambda dates: {x["id"]: x["status"] for x in spm.compute_steps(  # noqa: E731
        steps, {"OA Stage": "1"}, {}, dates=dates)}
    assert st({})["retest"] == "blocked"
    assert st({"far": "2000-01-01"})["retest"] == "due"          # either branch
    assert st({"near": "2000-01-01", "far": "2999-01-01"})["retest"] == "blocked"  # latest


def test_addon_history_key_defaults_to_name_and_can_be_shared():
    from src import scenarios as sc
    yml = Path(tempfile.mkdtemp()) / "s.yaml"
    yml.write_text(textwrap.dedent('''
        addons:
          a: {command: [x]}
          b: {command: [x], history: a}
    '''), encoding="utf-8")
    ad = sc.load_addons(yml)
    assert ad["a"].history == "a" and ad["b"].history == "a"


def _app(rows, fetch_res, stored_after):
    from scripts import launcher
    app = object.__new__(launcher.App)
    app._caseload_rows = rows
    app._append_log = lambda msg, **k: app.__dict__.setdefault("logs", []).append(msg)
    app._pump_while = lambda busy, timeout=0: None
    app._refresh_caseload_panel = lambda: None
    app._assess_target = lambda sid, course: ("w" + sid, sid, "p" + sid)
    calls = []

    def fetch(course, targets, on_done, known=None):
        calls.append((course, [t[1] for t in targets]))
        on_done(fetch_res)
    app.worker = types.SimpleNamespace(submit_course_assess_fetch=fetch)

    def derived():
        for r in rows:
            r.update(stored_after.get(r["StudentID"], {}))
    app._apply_derived_columns_to_rows = derived
    return app, calls


def test_refresh_moves_a_student_who_failed_the_oa():
    from scripts import launcher
    from src import history
    saved = (history.course_assess_known, history.persist_course_assess,
             history.course_assess_recent)
    history.course_assess_known = lambda course: {}
    history.course_assess_recent = lambda course, days=2: {"99"}   # 99: stored recently
    persisted = []
    history.persist_course_assess = lambda course, by: persisted.append((course, by)) or {}
    try:
        rows = [{"StudentID": "12", "Name": "Ann Lee", "CourseCode": "C949",
                 "OAStage": "0", "PrepSegment": "Strong"},
                {"StudentID": "13", "Name": "Bo Kim", "CourseCode": "C769",
                 "OAStage": "", "PrepSegment": ""},
                {"StudentID": "99", "Name": "Cy Day", "CourseCode": "C949",
                 "OAStage": "0", "PrepSegment": "Strong"}]
        app, calls = _app(rows, {"ok": True, "by_student": {"12": {}}},
                          {"12": {"OAStage": "1", "PrepSegment": "OA fail #1 near"}})
        app._refresh_positions(rows, "test")
        assert calls == [("C949", ["12"])]                 # C949 only (course rules)
        assert persisted and rows[0]["PrepSegment"] == "OA fail #1 near"
        assert any("1 changed" in m and "OA fail #1 near" in m for m in app.logs)
        app.logs.clear()
        app._refresh_positions(rows, "again")              # fresh → not re-fetched
        assert calls == [("C949", ["12"])] and not app.logs
    finally:
        (history.course_assess_known, history.persist_course_assess,
         history.course_assess_recent) = saved


def test_refresh_failure_keeps_stored_positions():
    from src import history
    saved = (history.course_assess_known, history.persist_course_assess,
             history.course_assess_recent)
    history.course_assess_known = lambda course: {}
    history.course_assess_recent = lambda course, days=2: set()
    history.persist_course_assess = lambda course, by: (_ for _ in ()).throw(
        AssertionError("must not persist"))
    try:
        rows = [{"StudentID": "12", "Name": "Ann", "CourseCode": "C949",
                 "OAStage": "0", "PrepSegment": "Strong"}]
        app, _calls = _app(rows, {"error": "portal not open"}, {})
        app._refresh_positions(rows, "test")
        assert rows[0]["PrepSegment"] == "Strong"
        assert any("using the stored ones" in m for m in app.logs)
    finally:
        (history.course_assess_known, history.persist_course_assess,
         history.course_assess_recent) = saved


def test_refresh_one_joins_a_running_import():
    """↻ on one student while the course watch runs: the student goes next
    in the running import (not a 'try again' refusal) and the views update
    when it finishes."""
    from scripts import launcher
    app = object.__new__(launcher.App)
    logs = []
    app._append_log = lambda msg, **k: logs.append(msg)
    app._assess_target = lambda sid, course: ("w", "12000001", "p")
    st = {"course": "C949", "targets": [("a", "1", "x"), ("b", "2", "y"), ("c", "3", "z")],
          "i": 1, "dry": False}
    app._cabg = st
    app._start_course_assess = lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not start a second import"))
    app._refresh_one_assess("012000001", "c949")
    assert st["targets"][1][1] == "12000001" and len(st["targets"]) == 4
    assert len(st["also_finish"]) == 1 and "goes next" in logs[-1]
    fired = []

    class Root:
        def after(self, ms, fn):
            fired.append(fn)
    launcher._run_on_finish(Root(), st)
    assert fired == [st.get("also_finish") or fired[0]] or len(fired) == 1
    assert "also_finish" not in st


def test_row_matches_scenario_course():
    from scripts import launcher
    from src import scenarios as sc
    app = object.__new__(launcher.App)
    scn = sc.ScenarioConfig(name="x", hotkey="", close_tab_after=False, branches=[
        sc.BranchConfig(title="b", conditions=[{"column": "Course Code", "op": "is",
                                                "value": "C949"}])])
    assert app._row_matches_scenario_course(scn, {"CourseCode": "C949"})
    assert not app._row_matches_scenario_course(scn, {"CourseCode": "C769"})
    # an action that names no course (e.g. 'Remaining CUs is D502') never
    # triggers the C949 position check
    d502 = sc.ScenarioConfig(name="D502 welcome", hotkey="", close_tab_after=False,
                             batch=sc.BatchConfig(filters=[
                                 {"column": "Remaining CUs", "op": "is", "value": "D502"}]))
    assert not app._row_matches_scenario_course(d502, {"CourseCode": "C949"})


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
