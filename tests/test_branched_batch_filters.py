"""A branched action fired as a batch applies the action's own batch filters
BEFORE branch routing (e.g. C949 welcome: 'Course Code is C949' + 'welcome
step is none of done, skipped'), so a re-run doesn't re-target students it
already reached and a catch-all branch can't match other courses.
Stand-ins only — no browser.

Run: python tests/test_branched_batch_filters.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


def test_branched_batch_honours_batch_filters():
    from scripts import launcher
    from src.scenarios import BatchConfig, BranchConfig, ScenarioConfig
    app = object.__new__(launcher.App)
    logs = []
    app._append_log = lambda m, **k: logs.append(m)
    app._warn_if_caseload_stale = lambda *a: None
    app._branched_preflight = lambda *a, **k: False   # stop right after routing
    seen = {}

    def resolve(scenario, rows):
        seen["rows"] = [r["StudentID"] for r in rows]
        return [(scenario.branches[0], rows)]
    app._resolve_branch_groups = resolve
    app._caseload_rows = [
        {"StudentID": "1", "CourseCode": "C949", "sp:C949:welcome": "due"},
        {"StudentID": "2", "CourseCode": "C949", "sp:C949:welcome": "done"},
        {"StudentID": "3", "CourseCode": "C769", "sp:C949:welcome": "off-path"}]
    real_age = launcher.caseload_csv.csv_age_human
    launcher.caseload_csv.csv_age_human = lambda p: "now"
    try:
        sc = ScenarioConfig(
            name="C949 welcome", hotkey="", close_tab_after=True,
            batch=BatchConfig(filters=[
                {"column": "CourseCode", "op": "is", "value": "C949"},
                {"column": "sp:C949:welcome", "op": "is none of",
                 "value": "done, skipped"}]),
            branches=[BranchConfig(title="Already started")])   # catch-all
        launcher.App._fire_branched_batch(app, sc, "")
        assert seen["rows"] == ["1"], seen             # not the welcomed / C769
        assert any("keep 1 of 3" in m for m in logs)
        # Without batch filters: unchanged (all rows go to routing).
        sc2 = ScenarioConfig(name="x", hotkey="", close_tab_after=True,
                             branches=[BranchConfig(title="all")])
        launcher.App._fire_branched_batch(app, sc2, "")
        assert seen["rows"] == ["1", "2", "3"]
    finally:
        launcher.caseload_csv.csv_age_human = real_age


def test_conditions_every_branch_shares_are_a_precondition():
    """No batch block (the action editor drops it for branched actions): the
    conditions every branch shares narrow the caseload first, so students the
    action isn't for never reach the 'don't match any branch' prompt."""
    from scripts import launcher
    from src.scenarios import BranchConfig, ScenarioConfig
    app = object.__new__(launcher.App)
    logs = []
    app._append_log = lambda m, **k: logs.append(m)
    app._warn_if_caseload_stale = lambda *a: None
    groups = {}

    def preflight(scenario, batch=True):
        return False                           # stop after routing
    app._branched_preflight = preflight
    real_resolve = launcher.App._resolve_branch_groups

    def resolve(scenario, rows):
        g = real_resolve(app, scenario, rows)
        groups["g"] = [(b.title, [r["StudentID"] for r in rs]) for b, rs in g]
        return g
    app._resolve_branch_groups = resolve
    app._route_unmatched = lambda *a: (_ for _ in ()).throw(
        AssertionError("unmatched prompt should not appear"))
    app._row_name_and_query = lambda r: (r.get("StudentID"), r.get("StudentID"))
    guard = [{"column": "CourseCode", "op": "is", "value": "C949"},
             {"column": "sp:C949:welcome", "op": "is none of",
              "value": "done, skipped"}]
    sc = ScenarioConfig(name="C949 welcome", hotkey="", close_tab_after=True,
                        branches=[
                            BranchConfig(title="New", conditions=guard + [
                                {"column": "PathSegment", "op": "is",
                                 "value": "New (no pre-A)"}]),
                            BranchConfig(title="Already started",
                                         conditions=list(guard))])
    assert [c["column"] for c in launcher.App._shared_branch_conditions(sc)] == \
        ["CourseCode", "sp:C949:welcome"]
    app._caseload_rows = [
        {"StudentID": "1", "CourseCode": "C949", "sp:C949:welcome": "due",
         "PathSegment": "New (no pre-A)"},
        {"StudentID": "2", "CourseCode": "C949", "sp:C949:welcome": "done",
         "PathSegment": "Strong"},
        {"StudentID": "3", "CourseCode": "C769", "sp:C949:welcome": "off-path",
         "PathSegment": ""},
        {"StudentID": "4", "CourseCode": "C949", "sp:C949:welcome": "due",
         "PathSegment": ""}]
    real_age = launcher.caseload_csv.csv_age_human
    launcher.caseload_csv.csv_age_human = lambda p: "now"
    try:
        launcher.App._fire_branched_batch(app, sc, "")
    finally:
        launcher.caseload_csv.csv_age_human = real_age
    assert groups["g"] == [("New", ["1"]), ("Already started", ["4"])], groups
    assert any("2 of 4 student(s) meet what every branch requires" in m
               for m in logs)
    # A catch-all with no conditions means nothing is shared.
    sc2 = ScenarioConfig(name="x", hotkey="", close_tab_after=True,
                         branches=[BranchConfig(title="a", conditions=guard),
                                   BranchConfig(title="else")])
    assert launcher.App._shared_branch_conditions(sc2) == []


def test_unmatched_students_inside_the_precondition_are_left_out_quietly():
    from scripts import launcher
    from src.scenarios import BranchConfig, ScenarioConfig
    app = object.__new__(launcher.App)
    logs = []
    app._append_log = lambda m, **k: logs.append(m)
    app._route_unmatched = lambda *a: (_ for _ in ()).throw(
        AssertionError("no prompt when the action has a precondition"))
    course = {"column": "CourseCode", "op": "is", "value": "C949"}
    sc = ScenarioConfig(name="C949 pre-A follow-up", hotkey="", close_tab_after=True,
                        branches=[BranchConfig(title="Strong", conditions=[
                            course, {"column": "PathSegment", "op": "is",
                                     "value": "Strong"}])])
    rows = [{"StudentID": "1", "CourseCode": "C949", "PathSegment": "Strong"},
            {"StudentID": "2", "CourseCode": "C949", "PathSegment": "OA fail #1 far"}]
    g = launcher.App._resolve_branch_groups(app, sc, rows)
    assert [(b.title, [r["StudentID"] for r in rs]) for b, rs in g] == [("Strong", ["1"])]
    assert any("1 student(s) fit none" in m for m in logs)
    # Without a shared precondition the prompt still guards unmatched rows.
    asked = []
    app._route_unmatched = lambda s, u: asked.append(len(u)) or {}
    sc2 = ScenarioConfig(name="x", hotkey="", close_tab_after=True,
                         branches=[BranchConfig(title="Strong", conditions=[
                             {"column": "PathSegment", "op": "is", "value": "Strong"}]),
                             BranchConfig(title="Near", conditions=[
                                 {"column": "PathSegment", "op": "is",
                                  "value": "Near miss"}])])
    launcher.App._resolve_branch_groups(app, sc2, rows)
    assert asked == [1]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
