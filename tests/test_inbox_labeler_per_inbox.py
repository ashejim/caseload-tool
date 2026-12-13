"""Inbox labeler ▸ per-inbox settings: each inbox tags only ITS courses, and
the CI first-name tag can be turned off per inbox (e.g. the BSCS Application
inbox: course tags only; UG Capstone: course + CI). Legacy settings (one
folder list + one course list) still work. Stand-in Outlook, temp roster /
state — no COM, no real history.db.

Run: python tests/test_inbox_labeler_per_inbox.py
"""
import json
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401

from src import inbox_labeler as il  # noqa: E402


def test_settings_json_and_legacy_fallback():
    s = types.SimpleNamespace(inbox_labeler_inboxes=json.dumps([
        {"folder": "UG Capstone IT", "courses": ["c769", "C964"], "tag_ci": True},
        {"folder": "BSCS Application", "courses": ["C949"], "tag_ci": False},
        {"folder": "", "courses": ["X"]}]))
    ibs = il.inboxes_from_settings(s)
    assert ibs == [{"folder": "UG Capstone IT", "courses": ["C769", "C964"], "tag_ci": True},
                   {"folder": "BSCS Application", "courses": ["C949"], "tag_ci": False}]
    assert il.labeler_courses(s) == ["C769", "C964", "C949"]
    legacy = types.SimpleNamespace(inbox_labeler_inboxes="",
                                   inbox_labeler_folders="A, B",
                                   inbox_labeler_courses="C769")
    assert il.inboxes_from_settings(legacy) == [
        {"folder": "A", "courses": ["C769"], "tag_ci": True},
        {"folder": "B", "courses": ["C769"], "tag_ci": True}]
    broken = types.SimpleNamespace(inbox_labeler_inboxes="{not json",
                                   inbox_labeler_folders="", inbox_labeler_courses="")
    assert il.inboxes_from_settings(broken)[0]["folder"] == il.DEFAULT_FOLDERS[0]


def test_without_ci_keeps_course_tags_only():
    r = {"method": "email", "confident": True,
         "categories": ["C949", "Pat", "C769", "Unassigned"],
         "students": [{"course": "C949", "ci": "Pat Rivera"},
                      {"course": "C769", "ci": ""}]}
    assert il.without_ci(r)["categories"] == ["C949", "C769"]
    none = {"method": "none", "categories": ["Unidentified"], "students": []}
    assert il.without_ci(none) is none


def test_run_pass_tags_per_inbox():
    from src import history, outlook_inbox
    tmp = Path(tempfile.mkdtemp())
    roster = tmp / "roster.json"
    roster.write_text(json.dumps([
        {"StudentID": "1", "Name": "Ann Lee", "StudentEmail": "ann@my.wgu.edu",
         "CourseCode": "C769", "CourseMentor": "Tawnya Lee"},
        {"StudentID": "2", "Name": "Bo Kim", "StudentEmail": "bo@my.wgu.edu",
         "CourseCode": "C949", "CourseMentor": "Pat Rivera"}]), encoding="utf-8")
    mail = {"UG Capstone IT": [("m1", "ann@my.wgu.edu"), ("m2", "bo@my.wgu.edu")],
            "BSCS Application": [("m3", "bo@my.wgu.edu")]}
    applied = {}
    saved = (outlook_inbox.open_folder, outlook_inbox.iter_messages,
             outlook_inbox.apply_categories, history.load_l360_team_roster,
             il.STATE_PATH, il.LOG_PATH)
    outlook_inbox.open_folder = lambda name: name
    outlook_inbox.iter_messages = lambda folder, since=None: [
        ({"message_key": k, "sender_smtp": e, "sender_name": "", "subject": "",
          "received": "", "categories": ""}, k) for k, e in mail[folder]]
    outlook_inbox.apply_categories = lambda msg, cats, remove=None: (
        applied.__setitem__(msg, list(cats)) or True)
    history.load_l360_team_roster = lambda **k: ([], "")
    il.STATE_PATH, il.LOG_PATH = tmp / "state.json", tmp / "log.jsonl"
    try:
        s = il.run_pass(lookback_days=1, roster_path=roster, inboxes=[
            {"folder": "UG Capstone IT", "courses": ["C769"], "tag_ci": True},
            {"folder": "BSCS Application", "courses": ["C949"], "tag_ci": False}])
    finally:
        (outlook_inbox.open_folder, outlook_inbox.iter_messages,
         outlook_inbox.apply_categories, history.load_l360_team_roster,
         il.STATE_PATH, il.LOG_PATH) = saved
    assert applied["m1"] == ["C769", "Tawnya"]          # UG: course + CI
    assert applied["m2"] == ["Unidentified"]            # C949 isn't UG's course
    assert applied["m3"] == ["C949"]                    # BSCS: course only
    assert s["scanned"] == 3 and s["labeled"] == 3


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
