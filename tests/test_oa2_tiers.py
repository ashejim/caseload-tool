"""C949 OA follow-ups by attempt: the 2nd-attempt tier (A/B/C) from the OA1
coaching report + score with the raise-a-tier flags, the {{oa1_score}} /
{{oa2_tier}} variables, and PLACEHOLDER actions (3rd / 4th attempt) that find
students and alert loudly but send nothing. Stand-ins only.

Run: python tests/test_oa2_tiers.py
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


def _a(score, comps, topics, pre_first=70, retake=False, used=1):
    return {"oa": {"used": used, "passed": False,
                   "sittings": [{"n": 1, "score": score, "passed": False}]},
            "attempts": [{"n": 1, "score": score, "passed": False,
                          "comps": [{"rating": r} for r in comps],
                          "topics": ["t"] * topics}],
            "pre": {"first": {"pct": pre_first}, "retake_pass": retake}}


def test_tiers_follow_the_handoff_rules():
    from src import prep_segments as ps
    C, A_ = "Competent", "Approaching"
    t = lambda *x, **k: ps.oa2_tier("C949", _a(*x, **k))[0]  # noqa: E731
    assert t(70, [C, C, A_], 3) == "A"
    assert t(65, [C, A_, A_], 4) == "A"                   # boundaries inclusive
    assert t(64, [C, C, A_], 3) == "B"                    # score below A
    assert t(70, [C, A_, A_], 5) == "B"                   # too many topics
    assert t(59, [C, C, A_], 2) == "C"                    # far score
    assert t(70, [A_, A_, A_], 7) == "C"                  # all below + 7 topics
    assert t(70, [C, C, A_], 3, pre_first=97) == "B"      # flag raises A→B
    assert t(66, [C, A_, A_], 5, retake=True) == "C"      # flag raises B→C
    assert t(71, [], 0) == "B"                            # no report yet
    tier, why = ps.oa2_tier("C949", _a(None, [], 0))      # roster-only fail
    assert tier == "" and "no OA1 score yet" in why[0]
    assert ps.oa2_tier("C949", _a(70, [C], 1, used=2)) == ("", [])  # not 2nd attempt
    assert ps.oa2_tier("C769", _a(70, [C], 1)) == ("", [])          # no rules


def test_assessment_vars_carry_the_tier():
    from src.ui_common import assessment_vars
    v = assessment_vars({"OA1Score": "63", "OA2Tier": "B", "OA2TierWhy": "OA1 63"})
    assert v["oa1_score"] == "63%" and v["oa2_tier"] == "B" and v["oa2_tier_why"] == "OA1 63"
    assert assessment_vars({"OAScores": "58 / 66"})["oa1_score"] == "58%"


def test_placeholder_parses_and_alerts_without_sending():
    from scripts import launcher
    from src import scenarios as sc
    yml = Path(tempfile.mkdtemp()) / "s.yaml"
    yml.write_text(textwrap.dedent('''
        scenarios:
          C949 3rd-attempt plan:
            hotkey: ''
            placeholder: Not built yet.
            batch: {filters: [{column: OA Stage, op: is, value: '2'}]}
    '''), encoding="utf-8")
    scn = sc.load_scenarios(yml)["C949 3rd-attempt plan"]
    assert scn.placeholder == "Not built yet." and scn.notes == [] and scn.email is None
    assert launcher.App._action_display_name(scn).startswith("🚧")

    app = object.__new__(launcher.App)
    logs, dialogs = [], []
    app._append_log = lambda msg, **k: logs.append((msg, k.get("error")))
    app.root = None
    saved = launcher.ask_yes_no_topmost
    launcher.ask_yes_no_topmost = lambda root, title, msg, **k: dialogs.append(msg) or True
    try:
        app._placeholder_alert(scn, [{"Name": "Ann Lee"}, {"Name": "Bo Kim"}])
        app._placeholder_alert(scn, [])
    finally:
        launcher.ask_yes_no_topmost = saved
    assert "Ann Lee" in dialogs[0] and "Nothing was sent" in dialogs[0] and len(dialogs) == 1
    assert logs[0][1] is True and "PLACEHOLDER" in logs[0][0]
    assert "no students found" in logs[1][0]


def test_selection_fire_on_a_placeholder_only_alerts():
    from scripts import launcher
    from src import scenarios as sc
    app = object.__new__(launcher.App)
    app._armed_batch = None
    app._is_busy = False
    app._task_scrape_running = False
    app.worker = types.SimpleNamespace(ready_event=types.SimpleNamespace(is_set=lambda: True))
    app._refresh_positions = lambda rows, what="": None
    found = []
    app._placeholder_alert = lambda scn, rows, who="": found.append([r["Name"] for r in rows])
    app._append_log = lambda *a, **k: None
    scn = sc.ScenarioConfig(name="ph", hotkey="", close_tab_after=False,
                            placeholder="x", batch=sc.BatchConfig(filters=[
                                {"column": "OA Stage", "op": "is", "value": "2"}]))
    app._fire_on_selected(scn, [{"Name": "Ann", "OAStage": "2"},
                                {"Name": "Bo", "OAStage": "1"}])
    assert found == [["Ann"]]


def test_branch_with_nobody_ready_moves_on_but_cancel_stops():
    from scripts import launcher
    from src import scenarios as sc
    app = object.__new__(launcher.App)
    app.course_var = types.SimpleNamespace(get=lambda: "")
    app._collect_prompt_vars = lambda eff: {}
    app._is_text_only = lambda eff: False
    app._append_log = lambda *a, **k: None
    eff = sc.ScenarioConfig(name="plan", hotkey="", close_tab_after=False,
                            email=sc.EmailConfig(subject="x", body_html_file="x.html"))

    def review_none_ready(e, rows, pv, summary):
        app._addon_none_ready = True
        return e, None, {}, {}, set()

    def review_cancel(e, rows, pv, summary):
        app._addon_none_ready = False
        return e, None, {}, {}, set()
    app._review_emails = review_none_ready
    assert app._run_branch_group(eff, [{"Name": "A"}], "batch") is True
    app._review_emails = review_cancel
    assert app._run_branch_group(eff, [{"Name": "A"}], "batch") is False


def test_off_caseload_student_gets_a_routable_row():
    """An off-caseload / cohort student has no caseload row; a course action
    builds one from their stored assessment record so it can route them
    (OA Stage, OA2 Tier) and fill {{oa1_score}}."""
    from scripts import launcher
    from src import assess_summary, success_path, scenarios as sc
    from src.ui_common import assessment_vars
    a = _a(61, ["Approaching", "Competent", "Approaching"], 6, retake=True)
    a["oa"]["sittings"][0]["score"] = 61
    saved = (assess_summary.load, success_path.get_fields)
    assess_summary.load = lambda ids, only=None: {"assess": {"12000001": {"C949": a}}}
    success_path.get_fields = lambda sid, course: {}
    try:
        app = object.__new__(launcher.App)
        app._refresh_positions = lambda rows, what="": None
        app._inject_success_path_columns = lambda rows: None
        app.success_paths = {}
        plan = sc.ScenarioConfig(name="C949 2nd-attempt plan", hotkey="",
                                 close_tab_after=False, branches=[sc.BranchConfig(
                                     title="Tier C", conditions=[
                                         {"column": "Course Code", "op": "is", "value": "C949"},
                                         {"column": "OA2 Tier", "op": "is", "value": "C"}])])
        row = app._synthetic_row("012000001", "Ann Lee", plan)
        assert row["CourseCode"] == "C949" and row["OAStage"] == 1
        assert row["OA2Tier"] == "C" and assessment_vars(row)["oa1_score"] == "61%"
        branch, _i = app._match_branch(plan, row)
        assert branch is not None and branch.title == "Tier C"
        none = sc.ScenarioConfig(name="flup", hotkey="", close_tab_after=False,
                                 notes=[])
        assert app._synthetic_row("012000001", "Ann", none) is None   # no course
    finally:
        assess_summary.load, success_path.get_fields = saved


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
