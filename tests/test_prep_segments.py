"""OA prep segments (src/prep_segments — C949 prep plan rules), first-sitting
pre-A topic % (history.prea_first_topic_pct) and the C949 caseload columns
(App._apply_assess_columns). Synthetic data; temp DB only.

Run: python tests/test_prep_segments.py
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401
from src import history, prep_segments as ps  # noqa: E402


def S(first_pct=None, sittings=1, oa_sits=(), passed=False, used=None,
      scheduled="", cut=74):
    pre = {"sittings": sittings,
           "first": ({"n": 1, "date": "2026-11-01", "pct": first_pct,
                      "passed": (first_pct or 0) >= 74} if sittings else {})}
    sits = [{"n": i + 1, "score": sc, "passed": False} for i, sc in enumerate(oa_sits)]
    return {"cut": cut, "pre": pre,
            "oa": {"used": used if used is not None else len(sits),
                   "passed": passed, "sittings": sits,
                   "next": {"scheduled": scheduled} if scheduled else None}}


def test_segments_follow_v2_spec():
    seg = ps.segment
    assert seg("C949", S(sittings=0)) == "New (no pre-A)"
    assert seg("C949", S(first_pct=None)) == "Import data"
    assert seg("C949", S(100)) == seg("C949", S(96)) == "Pre-A unverified (96+)"
    assert seg("C949", S(95)) == seg("C949", S(80)) == "Strong"
    assert seg("C949", S(79)) == seg("C949", S(74)) == "Passed (close)"
    assert seg("C949", S(73)) == seg("C949", S(67)) == "Near miss"
    assert seg("C949", S(66)) == seg("C949", S(60)) == "Focused"
    assert seg("C949", S(59)) == "Foundations"
    assert seg("C949", S(80, oa_sits=[68])) == "OA fail #1 near"     # within 7
    assert seg("C949", S(80, oa_sits=[66])) == "OA fail #1 far"
    assert seg("C949", S(80, oa_sits=[60, 71])) == "OA fail #2 near"  # gain 11
    assert seg("C949", S(80, oa_sits=[50, 60])) == "OA fail #2 far"   # gain 10
    assert seg("C949", S(80, oa_sits=[65, 70])) == "Stall risk"       # gain 5 < 8
    assert seg("C949", S(80, oa_sits=[None])) == "Import data"
    assert seg("C949", S(80, oa_sits=[60, 65, 70])) == "OA fail #3"
    assert seg("C949", S(80, oa_sits=[60, 65, 70, 72])) == "Attempt 4 fail"
    assert seg("C949", S(80, oa_sits=[60], passed=True)) == "Passed"
    assert seg("C769", S(80)) == "" and seg("C949", None) == ""
    for g in ps.SEGMENTS:
        assert ps.guidance("C949", g), g
    assert ps.retake_gain(S(80, oa_sits=[65, 70])) == 5
    assert ps.oa_stage(S(80)) == 0 and ps.oa_stage(S(80, oa_sits=[60, 65])) == 2
    assert ps.oa_stage(S(80, oa_sits=[60], passed=True)) == 9 and ps.oa_stage(None) == ""
    assert ps.retake_gain(S(80, oa_sits=[65])) is None


def test_params_override_thresholds():
    try:
        ps.set_params("C949", {"prea_flag_at": 90, "stall_gain": 4,
                               "band_rates": {"Strong": 70}})
        assert ps.segment("C949", S(92)) == "Pre-A unverified (96+)"
        assert ps.segment("C949", S(80, oa_sits=[65, 70])) == "OA fail #2 near"
        r = ps.rules_for("C949")
        assert r["band_rates"]["Strong"] == 70 and r["band_rates"]["Near miss"] == 46
        assert "Form P (≥ 80)" in ps.guidance("C949", "Strong")
    finally:
        ps.set_params("C949", None)
    assert ps.rules_for("C949")["prea_flag_at"] == 96


def test_first_sitting_topic_pct():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(path).close()                     # create the schema
        con = sqlite3.connect(path)
        con.executemany("INSERT INTO preA_item (assessment_code, item_code, competency,"
                        " topic, item_type, text_json, first_seen_at) VALUES (?,?,?,?,?,?,?)",
                        [("PVXO", f"R{i}", "4048.4.4", "20700229", "MC", "{}", "x") for i in range(4)]
                        + [("PVXO", f"B{i}", "4048.4.4", "35400256", "MC", "{}", "x") for i in range(2)])
        rows = []
        for n, rc, bc in ((2, 4, 2), (1, 1, 0)):            # sitting 1: 1/4 rec, 0/2 big-O
            rows += [("C949", "000111", "PVXO", n, "2026-11-0%d" % n, 0, f"R{i}", "4048.4.4",
                      1 if i < rc else 0, "A") for i in range(4)]
            rows += [("C949", "000111", "PVXO", n, "2026-11-0%d" % n, 0, f"B{i}", "4048.4.4",
                      1 if i < bc else 0, "A") for i in range(2)]
        con.executemany("INSERT INTO preA_response (course, student_id, assessment_code,"
                        " attempt_n, attempt_date, passed, item_code, competency, correct,"
                        " answer) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()
        got = history.prea_first_topic_pct("C949", ["20700229", "35400256"], db_path=path)
        assert got == {"111": {"20700229": 25, "35400256": 0}}, got   # FIRST sitting only
        assert history.prea_first_topic_pct("C949", [], db_path=path) == {}
        assert history.prea_first_topic_pct("C949", ["20700229"], ["999"], db_path=path) == {}
    finally:
        os.remove(path)


def test_params_load_from_yaml_and_round_trip():
    from pathlib import Path
    from src import scenarios
    d = Path(tempfile.mkdtemp())
    y = d / "scenarios.yaml"
    y.write_text("success_paths:\n  C949:\n    params: {formp_bar: 85}\n"
                 "    steps:\n    - {id: a, description: x}\n", encoding="utf-8")
    try:
        paths = scenarios.load_success_paths(y)
        assert paths["C949"].params == {"formp_bar": 85}
        assert ps.rules_for("C949")["formp_bar"] == 85
        assert scenarios.success_path_to_dict(paths["C949"])["params"] == {"formp_bar": 85}
        y.write_text("success_paths: {}\n", encoding="utf-8")
        scenarios.load_success_paths(y)
        assert ps.rules_for("C949")["formp_bar"] == 80          # cleared
    finally:
        ps.set_params("C949", None)


def test_approval_suggestion_and_columns():
    A = ps.approval_suggestion
    # The FIRST OA attempt needs no approval: no suggestion before a fail.
    for pre in (S(82), S(100), S(70), S(40), S(sittings=0)):
        assert A("C949", pre) == ("", "")
    req = S(80, oa_sits=[68])                       # OA fail #1 near, retake asked
    req["oa"]["approval"] = "Student Requested Approval"
    assert ps.approval_pending(req) and not ps.approval_pending(S(82))
    # A live appointment is required from attempt 2.
    assert A("C949", req)[0] == "Hold" and "live appointment" in A("C949", req)[1]
    assert A("C949", req, fields={"live_appt_date": "2026-12-01"})[0] == "Check first"
    assert A("C949", req, fields={"live_appt_date": "2026-12-01",
                                  "readiness_cleared": "1"})[0] == "Approve"
    far = S(80, oa_sits=[60])
    assert A("C949", far, fields={"live_appt_date": "x"})[0] == "Hold"
    third = S(80, oa_sits=[60, 65, 70])
    assert ps.segment("C949", third) == "OA fail #3"
    assert A("C949", third, fields={"live_appt_date": "x"})[0] == "Check first"
    assert A("C949", third, fields={"live_appt_date": "x", "formp_score": "85",
                                    "practice_check": "true"})[0] == "Approve"
    assert A("C949", S(80, oa_sits=[60, 65, 70, 72]))[0] == "Escalate"
    assert A("C949", S(80, oa_sits=[60], passed=True)) == ("", "")
    assert A("C769", S(80)) == ("", "")
    lines = ps.readiness_lines("C949", req)
    assert lines[0][0].startswith("OA approval requested — suggestion: Hold")
    assert not ps.readiness_lines("C949", S(82))[0][0].startswith("OA approval")
    # Rate line: shown at/above 67 before any OA; never below or after an OA.
    assert "about 6 in 10" in ps.rate_line("C949", S(82))
    assert "about 5 in 10" in ps.rate_line("C949", S(70))
    assert ps.rate_line("C949", S(62)) == "" and ps.rate_line("C949", req) == ""
    spec = importlib.util.spec_from_file_location(
        "launcher_ps_appr", os.path.join(ROOT, "scripts", "launcher.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    r, q, pa = {}, {}, {}
    L.App._apply_assess_columns(r, req, course="C949",
                                fields={"live_appt_date": "2026-12-01",
                                        "readiness_cleared": "true"})
    L.App._apply_assess_columns(q, S(80, oa_sits=[65, 70]), course="C949")
    L.App._apply_assess_columns(pa, S(82), course="C949")
    assert r["ApprovalSuggestion"].startswith("Approve — ") and q["ApprovalSuggestion"] == ""
    assert q["OARetakeGain"] == 5 and r["OARetakeGain"] == ""
    assert "6 in 10" in pa["PreARateLine"] and q["PreARateLine"] == ""
    assert L.App._ctx_from_csv_row(None, {"Name": "A B", "PreARateLine": "x"})[
        "prea_rate_line"] == "x"

def test_c949_views_filter_the_right_rows():
    # The local starter views (docs_private/c949_views.yaml) against the real
    # filter engine. Skipped where the private file isn't present.
    import yaml
    from src import caseload_csv, caseload_filter as cf
    p = os.path.join(ROOT, "docs_private", "c949_views.yaml")
    if not os.path.exists(p):
        return
    views = {v["name"]: v for v in yaml.safe_load(open(p, encoding="utf-8"))["views"]}
    base = {"Name": "", "CourseCode": "C949", "OAApprovalRequested": "",
            "DaysSinceFirstPreA": "", "OANextScheduled": "", "OAPassed": "",
            "PrepSegment": "", "ApprovalSuggestion": ""}
    rows = [dict(base, Name="pending", OAApprovalRequested="Yes"),
            dict(base, Name="stalled", DaysSinceFirstPreA=20),
            dict(base, Name="booked", DaysSinceFirstPreA=20, OANextScheduled="2026-12-02"),
            dict(base, Name="recent", DaysSinceFirstPreA=3),
            dict(base, Name="passed", DaysSinceFirstPreA=40, OAPassed="Yes"),
            dict(base, Name="other", CourseCode="C769", OAApprovalRequested="Yes")]
    hdr = list(base)

    def names(view):
        fl = [cf.resolve_filter_columns(f, hdr) for f in views[view]["filters"]]
        return [r["Name"] for r in cf.apply_filters(fl, rows)]
    assert names("C949 · approval pending") == ["pending"]
    assert names("C949 · stall risk") == ["stalled"]
    assert len(names("C949 · by segment")) == 5
    known = set(caseload_csv.DISPLAY_TO_CSV.values())
    for v in views.values():
        for c in v["visible"]:
            assert c in known, c
        for f in v["filters"]:
            assert f["column"] in caseload_csv.DISPLAY_TO_CSV, f


def test_merge_views_adds_by_name_only():
    sys.path.insert(0, os.path.join(ROOT, "scripts"))
    import merge_starter as m
    views, log = m.merge_views([{"name": "mine", "visible": ["Name"]}],
                               {"views": [{"name": "mine", "visible": ["X"]},
                                          {"name": "C949 · new", "visible": ["Name"],
                                           "filters": [{"column": "Course Code",
                                                        "op": "is", "value": "C949"}]}]})
    assert [v["name"] for v in views] == ["mine", "C949 · new"]
    assert views[0]["visible"] == ["Name"]                 # existing untouched
    assert "kept existing view: mine" in log[0] and log[-1] == "  views added: 1"


def test_c949_caseload_columns():
    spec = importlib.util.spec_from_file_location(
        "launcher_ps_test", os.path.join(ROOT, "scripts", "launcher.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    a = S(70, sittings=3, oa_sits=[66])
    a["pre"]["retake_pass"] = True
    a["attempts"] = [{"n": 1, "comps": [
        {"title": "Explains Algorithms", "pct": 40},
        {"title": "Applies Algorithms", "rating": "COMPETENT"}]}]
    r = {}
    L.App._apply_assess_columns(r, a, course="C949",
                                topics={"20700229": 25, "35400256": 0})
    assert r["PrepSegment"] == "OA fail #1 far" and r["OAPointsFromCut"] == -8
    assert r["OAScores"] == "66" and r["OA1Score"] == 66 and r["OA2Score"] == ""
    assert r["PreAFirstDate"] == "2026-11-01" and r["PreARetakePass"] == "Yes"
    assert r["WeakestCompetency"] == "Explains Algorithms"
    assert r["PreARecursionPct"] == 25 and r["PreABigOPct"] == 0
    assert isinstance(r["DaysSinceFirstPreA"], int)
    other = {}
    L.App._apply_assess_columns(other, S(80), course="C769")
    assert other["PrepSegment"] == "" and other["PreARecursionPct"] == ""
    from src import caseload_csv
    assert caseload_csv.display_for_column("PrepSegment") == "Prep Segment"


def test_segment_steps_report_not_now():
    from src import success_path as sp
    from src.scenarios import PathStep
    steps = [PathStep(id="s1", description="Strong step", action="a",
                      gate=[{"column": "Prep Segment", "op": "is", "value": "Strong"}],
                      skip_when=[]),
             PathStep(id="s2", description="Foundations step", action="b",
                      gate=[{"column": "Prep Segment", "op": "is",
                             "value": "Foundations"}],
                      skip_when=[])]
    res = sp.compute_steps(steps, {"PrepSegment": "Foundations"}, [], {})
    assert [r["status"] for r in res] == ["blocked", "due"] and res[1]["is_next"]
    assert res[0]["gated"] and res[0]["gate_text"] == "Prep Segment is Strong"


def test_step_done_dates_gate_a_nudge():
    from datetime import date
    from src import success_path as sp
    from src.scenarios import PathStep
    nudge = PathStep(id="nudge", description="n", action="a", gate=[
        {"column": "Prep Segment", "op": "is", "value": "New (no pre-A)"},
        {"column": "welcome done", "op": "is on or before", "value": "today-21d"}],
        skip_when=[])
    row = {"PrepSegment": "New (no pre-A)"}
    today = date(2026, 12, 30)
    due = sp.compute_steps([nudge], row, {}, {}, today=today,
                           dates={"welcome": "2026-12-01"})
    early = sp.compute_steps([nudge], row, {}, {}, today=today,
                             dates={"welcome": "2026-12-20"})
    never = sp.compute_steps([nudge], row, {}, {}, today=today)
    assert due[0]["status"] == "due"
    assert early[0]["status"] == never[0]["status"] == "blocked"


def test_readiness_lines_best_evidence():
    R = ps.readiness_lines
    # Inflated pre-A: 100% first sitting, OA 67 then 70 → OA outweighs it,
    # and a +3 retake gain is a stall.
    a = S(100, oa_sits=[67, 70])
    a["attempts"] = [{"n": 2, "comps": [{"title": "Data Structure Impact", "pct": 53},
                                        {"title": "Applies Algorithms", "pct": 80}]}]
    lines = R("C949", a, {"20700229": 100, "35400256": 100})
    txt = [t for t, _ in lines]
    assert txt[0] == "Readiness: Stall risk"
    assert any("last OA 70 (4 below the cut of 74)" in t and "looks inflated" in t for t in txt)
    assert any(t.startswith("Retake gain +3") for t in txt)
    assert any("Data Structure Impact (53%)" in t for t in txt)
    topic = [(t, l) for t, l in lines if t.startswith("First pre-A sitting")][0]
    assert topic[1] == "note" and "treat with caution" in topic[0]
    # No OA yet, first sitting below the cut → strongest warning sign.
    low = R("C949", S(62), {"20700229": 40, "35400256": 55})
    assert any("below the cut: the strongest" in t and l == "bad" for t, l in low)
    assert [l for t, l in low if t.startswith("First pre-A sitting")] == ["bad"]
    # 96+ first sitting → verify; Form P from the path fields is shown.
    hi = R("C949", S(98), fields={"formp_score": "84", "formp_date": "2026-12-01"})
    assert any("verify with Form P" in t for t, _ in hi)
    assert any(t.startswith("Form P 84 on 2026-12-01") and l == "ok" for t, l in hi)
    # Retake-only pass is flagged.
    rp = S(60); rp["pre"]["retake_pass"] = True
    assert any("only on a retake" in t for t, _ in R("C949", rp))
    assert R("C769", S(80)) == [] and R("C949", None) == []


def test_snapshot_carries_readiness():
    from src import l360_overlay
    rows = [{"StudentID": "000111", "Name": "A", "CourseCode": "C949"}]
    ex = {"assess": {"111": {"C949": S(100, oa_sits=[67, 70])}},
          "prea_topics": {"C949": {"111": {"20700229": 100, "35400256": 100}}}}
    e = l360_overlay.build_snapshot(rows, {}, version=1, extras=ex)["students"]["111"][0]
    assert e["readiness"][0][0] == "Readiness: Stall risk"
    assert any("looks inflated" in t for t, _ in e["readiness"])


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
