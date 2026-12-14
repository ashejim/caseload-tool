"""Batch texts with student variables ({{preferred_name}}, {{first_name}}, …)
are sent one per student, each rendered with that student's values — a shared
group compose can't carry per-student names (it went out as a literal
'{{first_name}}'). Texts without student variables still group.
Stand-ins only — nothing is sent.

Run: python tests/test_batch_text_personal.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401

ROWS = [{"Name": "robert smith", "stuprename": "Bob", "StudentID": "1",
         "CourseCode": "C949", "Timezone": "MT", "MobilePhone": "8015550101"},
        {"Name": "ana lee", "stuprename": "", "StudentID": "2",
         "CourseCode": "C949", "Timezone": "MT", "MobilePhone": "8015550102"},
        {"Name": "cy ng", "stuprename": "", "StudentID": "3",
         "CourseCode": "C949", "Timezone": "MT", "MobilePhone": "8015550103"}]


def _groups(body):
    from scripts import launcher
    app = object.__new__(launcher.App)
    app._append_log = lambda *a, **k: None
    app._texting_optin_status = lambda row: "mongoose"
    app._text_term_for = lambda sid, mobile: mobile
    sc = types.SimpleNamespace(text=types.SimpleNamespace(
        body=body, body_file="", inbox_label="C949 Inbox",
        window_start_hour=0, window_end_hour=23))
    groups, skipped = launcher.App._build_text_review_groups(app, sc, ROWS, {})
    return groups


def test_student_variables_send_one_text_per_student():
    g = _groups("Hi {{preferred_name}}, it's Dr. Ashe, your {{course_code}} "
                "instructor.")
    bodies = sorted(x["body"] for x in g)
    assert bodies == ["Hi Ana, it's Dr. Ashe, your C949 instructor.",
                      "Hi Bob, it's Dr. Ashe, your C949 instructor.",
                      "Hi Cy, it's Dr. Ashe, your C949 instructor."], bodies
    assert all(len(x["members"]) == 1 for x in g)
    assert not any("unresolved" in i for x in g for i in x["issues"])


def test_shared_text_still_groups():
    g = _groups("Reminder: {{course_code}} office hours today.")
    assert len(g) == 1 and len(g[0]["members"]) == 3
    assert g[0]["body"] == "Reminder: C949 office hours today."


def test_assessment_score_variables():
    from scripts import launcher
    from src.ui_common import assessment_vars
    row = {"Name": "Ann Lee", "PreAFirstPct": 82, "PreALastPct": 90,
           "OALastScore": 70, "OAUsed": 2, "StudyFocus": "Recursion (base case)"}
    v = assessment_vars(row)
    assert v == {"prea_first_pct": "82%", "prea_last_pct": "90%",
                 "oa_last_score": "70%", "oa_attempts": "2",
                 "oa1_score": "", "oa2_tier": "", "oa2_tier_why": ""}
    assert assessment_vars({"PreAFirstPct": "", "OAUsed": ""}) == {
        "prea_first_pct": "", "prea_last_pct": "", "oa_last_score": "",
        "oa_attempts": "", "oa1_score": "", "oa2_tier": "", "oa2_tier_why": ""}
    ctx = launcher.App._ctx_from_csv_row(None, row)          # email variables
    assert ctx["prea_first_pct"] == "82%" and ctx["oa_attempts"] == "2"
    app = object.__new__(launcher.App)
    tv = launcher.App._text_vars_from_row(app, row)          # text variables
    assert tv["prea_first_pct"] == "82%" and tv["study_focus"].startswith("Recursion")


def test_text_with_a_score_is_flagged_in_review():
    g = _groups("Hi {{preferred_name}}, your first pre-assessment was "
                "{{prea_first_pct}}.")
    assert all(any("assessment score" in i for i in x["issues"]) for x in g)
    assert not any("assessment score" in i for x in _groups("Hi {{preferred_name}}!")
                   for i in x["issues"])


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
