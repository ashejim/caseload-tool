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


def test_segments_follow_prep_plan():
    seg = ps.segment
    assert seg("C949", S(sittings=0)) == "No pre-A yet"
    assert seg("C949", S(first_pct=None)) == "Pre-A taken (score unknown)"
    assert seg("C949", S(82), days_since_first_pre=5) == "1A"
    assert seg("C949", S(90), days_since_first_pre=5) == "1A"
    assert seg("C949", S(90), days_since_first_pre=20) == "1A unverified"
    assert seg("C949", S(90, scheduled="2026-12-01"), days_since_first_pre=20) == "1A"
    assert seg("C949", S(84), days_since_first_pre=40) == "1A"      # <86: not unverified
    assert seg("C949", S(76)) == "1B" and seg("C949", S(74)) == "1B"
    assert seg("C949", S(70)) == "2A" and seg("C949", S(62)) == "2B"
    assert seg("C949", S(40)) == "2C"
    assert seg("C949", S(80, oa_sits=[68])) == "OA fail near"   # within 7 of 74
    assert seg("C949", S(80, oa_sits=[66])) == "OA fail far"
    assert seg("C949", S(80, oa_sits=[60, 71])) == "OA fail near"  # latest counts
    assert seg("C949", S(80, oa_sits=[None])) == "OA fail (score unknown)"
    assert seg("C949", S(80, oa_sits=[60, 65, 70])) == "Heading to 4th"
    assert seg("C949", S(80, oa_sits=[60, 65, 70, 72])) == "Attempt 4 fail"
    assert seg("C949", S(80, oa_sits=[60], passed=True)) == "Passed"
    assert seg("C769", S(80)) == "" and seg("C949", None) == ""
    for g in ("1A", "1B", "2A", "2B", "2C", "OA fail near", "OA fail far",
              "Heading to 4th", "Attempt 4 fail", "No pre-A yet", "1A unverified",
              "OA fail (score unknown)", "Pre-A taken (score unknown)", "Passed"):
        assert ps.GUIDANCE.get(g), g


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


def test_approval_suggestion_and_columns():
    req = S(82)
    req["oa"]["approval"] = "Student Requested Approval"
    assert ps.approval_pending(req) and not ps.approval_pending(S(82))
    assert ps.approval_suggestion("C949", req, days_since_first_pre=5)[0] == "Approve"
    assert ps.approval_suggestion("C949", S(70))[0] == "Check first"
    assert ps.approval_suggestion("C949", S(40))[0] == "Hold"
    assert ps.approval_suggestion("C949", S(80, oa_sits=[68]))[0] == "Approve"
    assert ps.approval_suggestion("C949", S(80, oa_sits=[60]))[0] == "Hold"
    assert ps.approval_suggestion("C949", S(80, oa_sits=[60, 65, 70, 72]))[0] == "Escalate"
    assert ps.approval_suggestion("C949", S(80, oa_sits=[60], passed=True)) == ("", "")
    assert ps.approval_suggestion("C769", S(80)) == ("", "")
    # Every placed, unpassed segment has a suggestion.
    for g in ps.GUIDANCE:
        assert g == "Passed" or ps.APPROVAL.get(g), g
    lines = ps.readiness_lines("C949", req, days_since_first_pre=5)
    assert lines[0][0].startswith("OA approval requested — suggestion: Approve")
    assert not ps.readiness_lines("C949", S(82))[0][0].startswith("OA approval")
    spec = importlib.util.spec_from_file_location(
        "launcher_ps_appr", os.path.join(ROOT, "scripts", "launcher.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    r, q = {}, {}
    L.App._apply_assess_columns(r, req, course="C949")
    L.App._apply_assess_columns(q, S(82), course="C949")
    assert r["ApprovalSuggestion"].startswith("Approve — ") and q["ApprovalSuggestion"] == ""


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
    assert r["PrepSegment"] == "OA fail far" and r["OAPointsFromCut"] == -8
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
    steps = [PathStep(id="s1", description="1A step", action="a",
                      gate=[{"column": "Prep Segment", "op": "is", "value": "1A"}],
                      skip_when=[]),
             PathStep(id="s2", description="2C step", action="b",
                      gate=[{"column": "Prep Segment", "op": "is", "value": "2C"}],
                      skip_when=[])]
    res = sp.compute_steps(steps, {"PrepSegment": "2C"}, [], {})
    assert [r["status"] for r in res] == ["blocked", "due"] and res[1]["is_next"]
    assert res[0]["gated"] and res[0]["gate_text"] == "Prep Segment is 1A"


def test_readiness_lines_best_evidence():
    R = ps.readiness_lines
    # Inflated pre-A: 100% first sitting, OA 67 then 70 → OA outweighs it.
    a = S(100, oa_sits=[67, 70])
    a["attempts"] = [{"n": 2, "comps": [{"title": "Data Structure Impact", "pct": 53},
                                        {"title": "Applies Algorithms", "pct": 80}]}]
    lines = R("C949", a, {"20700229": 100, "35400256": 100}, days_since_first_pre=22)
    txt = [t for t, _ in lines]
    assert txt[0] == "Readiness: OA fail near"
    assert any("last OA 70 (4 below the cut of 74)" in t and "looks inflated" in t for t in txt)
    assert any("Data Structure Impact (53%)" in t for t in txt)
    topic = [(t, l) for t, l in lines if t.startswith("First pre-A sitting")][0]
    assert topic[1] == "note" and "treat with caution" in topic[0]
    # No OA yet, first sitting below the cut → strongest warning sign.
    low = R("C949", S(62), {"20700229": 40, "35400256": 55})
    assert any("below the cut: the strongest" in t and l == "bad" for t, l in low)
    assert [l for t, l in low if t.startswith("First pre-A sitting")] == ["bad"]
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
    assert e["readiness"][0][0] == "Readiness: OA fail near"
    assert any("looks inflated" in t for t, _ in e["readiness"])


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
