"""C949 success path v2 plumbing: typed path-field entry
(success_path.normalize_field_value), {param} gate values (filled at load,
saved back as {param}), merge_starter's replace options, the v2 starter
routing each segment to its step, and a shared action marking only the Due
step. Synthetic data; temp files only (never the real scenarios.yaml /
success_path.db / history.db).

Run: python tests/test_success_path_v2.py
"""
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import _real_db_guard  # noqa: E402,F401
from src import prep_segments as ps, scenarios, success_path as sp  # noqa: E402


def test_normalize_field_value():
    n = sp.normalize_field_value
    assert n("number", "84") == (True, "84") and n("number", "84.5") == (True, "84.5")
    assert n("number", "abc")[0] is False
    assert n("date", "12/01/2026") == (True, "2026-12-01")
    assert n("date", "2026-12-01") == (True, "2026-12-01")
    assert n("date", "today")[0] and n("date", "soon")[0] is False
    assert n("checkbox", "yes") == (True, "true") and n("checkbox", "no") == (True, "")
    assert n("text", " ok ") == (True, "ok") and n("number", "") == (True, "")


def test_param_gate_values_fill_and_save_back():
    d = Path(tempfile.mkdtemp())
    y = d / "scenarios.yaml"
    y.write_text(
        "success_paths:\n  C949:\n    params: {prea_nudge_after_days: 14}\n"
        "    steps:\n    - id: n\n      gate:\n      - {column: welcome done, "
        "op: is on or before, value: 'today-{prea_nudge_after_days}d'}\n"
        "      - {column: X, op: is, value: '{Other Column}'}\n", encoding="utf-8")
    try:
        p = scenarios.load_success_paths(y)["C949"]
        assert p.steps[0].gate[0]["value"] == "today-14d"
        assert p.steps[0].gate[1]["value"] == "{Other Column}"   # not a param
        out = scenarios.success_path_to_dict(p)["steps"][0]["gate"]
        assert out[0]["value"] == "today-{prea_nudge_after_days}d" and "_raw" not in out[0]
    finally:
        ps.set_params("C949", None)


def test_merge_replace_options():
    import merge_starter as m
    doc = {"scenarios": {"A": {"v": 1}, "B": {"v": 1}},
           "success_paths": {"C949": {"steps": [{"id": "old"}]}}}
    log = m.merge(doc, {"scenarios": {"A": {"v": 2}, "B": {"v": 2}, "C": {"v": 2}},
                        "replace_scenarios": ["A"]})
    assert doc["scenarios"] == {"A": {"v": 2}, "B": {"v": 1}, "C": {"v": 2}}
    assert any("replaced: 1 (A)" in x for x in log)
    m.merge(doc, {"success_path": {"course": "C949", "steps": [{"id": "new"}]}})
    assert doc["success_paths"]["C949"]["steps"] == [{"id": "old"}]   # add-only
    m.merge(doc, {"success_path": {"course": "C949", "steps": [{"id": "new"}],
                                   "params": {"formp_bar": 82}},
                  "replace_success_path": True})
    assert doc["success_paths"]["C949"] == {"fields": [], "steps": [{"id": "new"}],
                                            "params": {"formp_bar": 82}}


def test_v2_starter_routes_each_segment():
    # The local v2 starter (docs_private/c949_v2_starter.yaml); skipped where
    # the private file isn't present.
    import yaml
    f = Path(ROOT) / "docs_private" / "c949_v2_starter.yaml"
    if not f.exists():
        return
    d = Path(tempfile.mkdtemp())
    y = d / "scenarios.yaml"
    st = yaml.safe_load(f.read_text(encoding="utf-8"))
    y.write_text(yaml.safe_dump({"success_paths": {"C949": {
        k: st["success_path"][k] for k in ("params", "fields", "steps")}}}),
        encoding="utf-8")
    try:
        p = scenarios.load_success_paths(y)["C949"]
        acts = set(st["scenarios"]) | {"C949 approval review", "C949 2B focused plan",
                                       "C949 2C foundations plan", "C949 4th attempt prep",
                                       "C949 attempt 4 escalation"}
        assert all(s.action in acts for s in p.steps), [s.action for s in p.steps]
        want = {"": "welcome", "New (no pre-A)": "welcome",
                "Pre-A unverified (96+)": "prea_unverified", "Strong": "prea_strong",
                "Passed (close)": "prea_close", "Near miss": "prea_near",
                "Focused": "prea_focused", "Foundations": "prea_foundations",
                "OA fail #1 near": "oa_fail1_near", "OA fail #2 far": "oa_fail2_far",
                "Stall risk": "oa_stall_risk", "OA fail #3": "oa_fail3",
                "Attempt 4 fail": "attempt4_escalate"}
        for seg, step in want.items():
            c = sp.compute_steps(p.steps, {"PrepSegment": seg}, {}, {})
            assert next(x["id"] for x in c if x["is_next"]) == step, seg
        c = sp.compute_steps(p.steps, {"PrepSegment": "Passed", "OAPassed": "Yes",
                                       "OAStage": 9}, {}, {})
        assert [x["id"] for x in c if x["status"] == "due"] == ["oa_pass"]
        assert all(x["status"] == "skipped" for x in c if x["id"] != "oa_pass")
        # Straight to the OA, now on retake 2: earlier stages are skipped.
        c = {x["id"]: x["status"] for x in sp.compute_steps(
            p.steps, {"PrepSegment": "OA fail #2 near", "OAStage": 2}, {}, {})}
        assert c["prea_strong"] == c["readiness_check"] == c["oa_fail1_near"] == "skipped"
        assert c["welcome"] == "skipped" and c["oa_fail2_near"] == "due"
        assert c["oa_fail3"] == "blocked"
        # Every Prep Segment value a gate names is a real v2 segment.
        vals = {v.strip() for s in p.steps for g in s.gate
                if g.get("column") == "Prep Segment"
                for v in str(g.get("value")).split(",")}
        assert vals <= set(ps.SEGMENTS), vals - set(ps.SEGMENTS)
    finally:
        ps.set_params("C949", None)


def test_stages_load_save_and_group():
    from scripts import launcher
    d = Path(tempfile.mkdtemp())
    y = d / "scenarios.yaml"
    y.write_text("success_paths:\n  C949:\n    steps:\n"
                 "    - {id: a, stage: Pre-A result, description: A}\n"
                 "    - {id: b, stage: Pre-A result, description: B}\n"
                 "    - {id: c, description: C}\n", encoding="utf-8")
    p = scenarios.load_success_paths(y)["C949"]
    assert [s.stage for s in p.steps] == ["Pre-A result", "Pre-A result", ""]
    out = scenarios.success_path_to_dict(p)["steps"]
    assert out[0]["stage"] == "Pre-A result" and "stage" not in out[2]
    c = sp.compute_steps(p.steps, {}, {}, {})
    assert [x["stage"] for x in c] == ["Pre-A result", "Pre-A result", ""]
    g = launcher.CaseloadPanel._sp_stage_groups(c)
    assert [(s, [x["id"] for x in sts]) for s, sts in g] == [
        ("Pre-A result", ["a", "b"]), ("", ["c"])]


def test_branch_choice_overrides_the_gates():
    from src.scenarios import PathStep
    G = lambda v: [{"column": "Prep Segment", "op": "is", "value": v}]
    steps = [PathStep(id="near", stage="Pre-A result", gate=G("Near miss")),
             PathStep(id="found", stage="Pre-A result", gate=G("Foundations")),
             PathStep(id="f1", stage="OA fail #1", gate=G("OA fail #1 near"),
                      skip_when=[{"column": "OA Stage", "op": "at least", "value": "1"}]),
             PathStep(id="after", gate=G("x"))]
    row = {"PrepSegment": "Foundations"}
    st = lambda fields, r=row: {x["id"]: (x["status"], x["chosen"], x["overridden"])
                                for x in sp.compute_steps(steps, r, {}, fields)}
    auto = st({})
    assert auto["found"] == ("due", False, False) and auto["near"][0] == "blocked"
    pick = st({sp.branch_field("Pre-A result"): "near"})
    assert pick["near"] == ("due", True, False)
    assert pick["found"] == ("blocked", False, True)
    assert pick["f1"][0] == "blocked" and pick["after"][0] == "blocked"   # untouched
    # A stale / unknown choice is ignored; skip rules still win over a choice.
    assert st({sp.branch_field("Pre-A result"): "gone"}) == auto
    past = st({sp.branch_field("OA fail #1"): "f1"}, {"PrepSegment": "x", "OAStage": 2})
    assert past["f1"][0] == "skipped"


def test_path_segment_follows_branch_choice():
    from src.scenarios import PathStep
    G = lambda v: [{"column": "Prep Segment", "op": "is", "value": v}]
    steps = [PathStep(id="near", stage="Pre-A result", gate=G("Near miss")),
             PathStep(id="found", stage="Pre-A result", gate=G("Foundations")),
             PathStep(id="f1n", stage="OA fail #1", gate=G("OA fail #1 near")),
             PathStep(id="f1f", stage="OA fail #1", gate=G("OA fail #1 far"))]
    pick = {sp.branch_field("Pre-A result"): "near"}
    assert sp.path_segment(steps, "Foundations", {}) == "Foundations"
    assert sp.path_segment(steps, "Foundations", pick) == "Near miss"
    # The choice only applies while the student is in that stage.
    assert sp.path_segment(steps, "OA fail #1 far", pick) == "OA fail #1 far"
    both = dict(pick, **{sp.branch_field("OA fail #1"): "f1n"})
    assert sp.path_segment(steps, "OA fail #1 far", both) == "OA fail #1 near"
    assert sp.path_segment(steps, "Foundations",
                           {sp.branch_field("Pre-A result"): "gone"}) == "Foundations"


def test_merge_retire_moves_actions_to_a_group():
    import merge_starter as m
    doc = {"scenarios": {"old1": {}, "old2": {}, "keep": {}},
           "groups": [{"name": "C949", "scenarios": ["old1", "old2", "keep"]}]}
    log = m.merge(doc, {"scenarios": {"new": {}}, "group": {"name": "C949"},
                        "retire_scenarios": ["old1", "old2", "missing"],
                        "retire_group": "C949 (retired)"})
    g = {x["name"]: x["scenarios"] for x in doc["groups"]}
    assert g["C949"] == ["keep", "new"] and g["C949 (retired)"] == ["old1", "old2"]
    assert set(doc["scenarios"]) == {"old1", "old2", "keep", "new"}   # not deleted
    assert any("retired to 'C949 (retired)': 2" in x for x in log)


def test_branch_completes_stages_round_trip():
    from scripts import launcher
    bcs = scenarios._branches_from_list([{"title": "OA", "completes_stages":
                                          ["OA fail #1", " OA fail #2 ", ""]}])
    assert bcs[0].completes_stages == ["OA fail #1", "OA fail #2"]
    d = scenarios._branch_to_dict(bcs[0])
    assert d["completes_stages"] == ["OA fail #1", "OA fail #2"]
    assert launcher.ScenarioEditor._clean_branch(d)["completes_stages"] == \
        ["OA fail #1", "OA fail #2"]
    assert "completes_stages" not in launcher.ScenarioEditor._clean_branch(
        {"title": "x", "completes_stages": []})


def test_branch_fire_completes_its_stages_due_step():
    from scripts import launcher
    from src.scenarios import BranchConfig, PathStep, SuccessPath
    real = {k: getattr(sp, k) for k in ("step_status", "step_status_detail",
                                         "get_fields", "log_step")}
    logged = []
    try:
        sp.step_status = lambda s, c: {}
        sp.step_status_detail = lambda s, c: {}
        sp.get_fields = lambda s, c: {}
        sp.log_step = lambda s, c, step, ev, source="": logged.append(step) or True
        app = object.__new__(launcher.App)
        app._append_log = lambda *a, **k: None
        app._refresh_success_path_if_shown = lambda sid: None
        G = lambda v: [{"column": "Prep Segment", "op": "is", "value": v}]
        steps = [PathStep(id="welcome", action="W", stage="Welcome"),
                 PathStep(id="f1n", stage="OA fail #1", gate=G("OA fail #1 near")),
                 PathStep(id="f1f", stage="OA fail #1", gate=G("OA fail #1 far")),
                 PathStep(id="live", stage="Before the next attempt",
                          gate=G("OA fail #1 far"))]
        app.success_paths = {"C949": SuccessPath(course="C949", steps=steps)}
        oa = BranchConfig(title="OA attempted", conditions=G("OA fail #1 far"),
                          completes_stages=["OA fail #1"])
        new = BranchConfig(title="New", conditions=G("New (no pre-A)"))
        app.scenarios = {"W": types.SimpleNamespace(name="W", branches=[new, oa])}
        row = {"StudentID": "1", "CourseCode": "C949", "PrepSegment": "OA fail #1 far",
               "sp:C949:f1f": "due", "sp:C949:live": "due"}
        app._caseload_rows = [row]
        launcher.App._log_branch_stages_done(app, "W", "1", "C949")
        assert logged == ["f1f"], logged          # not 'live' (other stage)
        assert row["sp:C949:f1f"] == "done" and row["sp:C949:live"] == "due"
        # A branch without completes_stages marks nothing extra.
        logged.clear()
        row["PrepSegment"] = "New (no pre-A)"
        launcher.App._log_branch_stages_done(app, "W", "1", "C949")
        assert logged == []
    finally:
        for k, v in real.items():
            setattr(sp, k, v)


def test_shared_action_marks_only_the_due_step():
    from scripts import launcher
    from src.scenarios import PathStep, SuccessPath
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    os.remove(db)
    real = {k: getattr(sp, k) for k in ("step_status", "step_status_detail",
                                         "get_fields", "log_step")}
    logged = []
    try:
        sp.step_status = lambda s, c: {}
        sp.step_status_detail = lambda s, c: {}
        sp.get_fields = lambda s, c: {}
        sp.log_step = lambda s, c, step, ev, source="": logged.append(step) or True
        app = object.__new__(launcher.App)
        app._append_log = lambda *a, **k: None
        app._refresh_success_path_if_shown = lambda sid: None
        steps = [PathStep(id="f1", action="near", gate=[
                     {"column": "Prep Segment", "op": "is", "value": "OA fail #1 near"}]),
                 PathStep(id="f2", action="near", gate=[
                     {"column": "Prep Segment", "op": "is", "value": "OA fail #2 near"}])]
        app.success_paths = {"C949": SuccessPath(course="C949", steps=steps)}
        app._caseload_rows = [{"StudentID": "1", "CourseCode": "C949",
                               "PrepSegment": "OA fail #1 near",
                               "sp:C949:f1": "due", "sp:C949:f2": "blocked"}]
        launcher.App._log_path_step_done(app, "near", "1", "C949")
        assert logged == ["f1"], logged
        # The loaded row flips at once (a 'step not done' batch filter can't
        # pick the student again before the next reload).
        assert app._caseload_rows[0]["sp:C949:f1"] == "done"
        assert app._caseload_rows[0]["sp:C949:f2"] == "blocked"
    finally:
        for k, v in real.items():
            setattr(sp, k, v)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
