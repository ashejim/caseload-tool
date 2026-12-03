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


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
