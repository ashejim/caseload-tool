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


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
