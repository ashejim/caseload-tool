"""Student-view text thread (💬 Texts): the worker finds the student in
Mongoose by Contact id (switching to the course's department through the API
when they aren't in the current one), reads /api/students/{id}/history
(read-only) and returns messages oldest → newest; the panel renders who sent
each message (student / which staff member) with a Reply link.
Stand-ins only — no browser, nothing sent.

Run: python tests/test_text_thread.py
"""
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401

TOKEN2 = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTYifQ.signature123"


def _worker(found_in_current: bool):
    from src import browser_worker as bwm
    calls = []
    w = object.__new__(bwm.BrowserWorker)
    w._mongoose_page = lambda ctx: object()
    w._mongoose_token = {"token": "tok1"}

    def api(page, tok, method, ep, body=None):
        calls.append((method, ep, tok))
        if ep == "/api/students/search":
            hit = found_in_current or tok == TOKEN2
            return {"status": 200, "body": json.dumps(
                [{"id": 55, "campusStudentId": "003ABC", "firstName": "Ann",
                  "lastName": "Lee", "optedOut": False}] if hit else [])}
        if ep == "/api/profile":
            return {"status": 200, "body": json.dumps(
                {"departments": [{"id": 9, "code": "C949"}, {"id": 4, "code": "C769"}]})}
        if ep == "/api/profile/changeDepartment":
            return {"status": 200, "body": json.dumps({"access_token": TOKEN2})}
        if ep.startswith("/api/students/55/history"):
            return {"status": 200, "body": json.dumps({"meta": {"total": 3}, "results": [
                {"timestamp": "2026-12-03T15:00:00", "direction": "Outgoing",
                 "staffName": "Jim Ashe", "inboxName": "C949 Inbox",
                 "message": "Hi Ann, checking in", "status": "Delivered"},
                {"timestamp": "2026-12-01T09:00:00", "direction": "Incoming",
                 "message": "Thanks!", "status": "Received"},
                {"timestamp": "2026-12-02T10:00:00", "direction": "Outgoing",
                 "message": "", "media": []}]})}
        return {"status": 404, "body": ""}
    w._mongoose_api = api
    return w, calls


def test_thread_found_in_current_department():
    w, calls = _worker(found_in_current=True)
    res = w._mongoose_thread(None, "003ABC", "C949")
    assert res["ok"] and res["student"]["name"] == "Ann Lee"
    assert [m["text"] for m in res["messages"]] == ["Thanks!", "Hi Ann, checking in"]
    assert res["messages"][1]["staff"] == "Jim Ashe" and res["total"] == 3
    assert not any(ep == "/api/profile/changeDepartment" for _m, ep, _t in calls)
    assert all(m in ("GET", "POST") for m, _e, _t in calls)


def test_thread_switches_department_when_needed():
    w, calls = _worker(found_in_current=False)
    res = w._mongoose_thread(None, "003ABC", "C949")
    assert res["ok"]
    assert ("POST", "/api/profile/changeDepartment", "tok1") in calls
    assert w._mongoose_token["token"] == TOKEN2
    hist = [t for m, ep, t in calls if "/history" in ep]
    assert hist == [TOKEN2]                        # read with the new token
    w2, _ = _worker(found_in_current=False)
    assert "isn't a Mongoose contact" in w2._mongoose_thread(None, "003ZZZ", "D999")["error"]


def test_panel_renders_thread_with_reply_link():
    import tkinter as tk
    from scripts import launcher
    root = tk.Tk()
    root.withdraw()
    try:
        p = object.__new__(launcher.CaseloadPanel)
        box = tk.Text(root)
        p._ensure_notes_text = lambda: box
        p.notes_title = types.SimpleNamespace(configure=lambda **k: p.__dict__.update(title=k["text"]))
        for n in ("_size_notes_text", "_hide_notes_filterbar", "_hide_load_all_btn",
                  "_scroll_to_notes"):
            setattr(p, n, lambda: None)
        replies = []
        p.app = types.SimpleNamespace(_compose_single_text=lambda row: replies.append(row),
                                      _load_texts=lambda row, panel: None)
        res = {"ok": True, "total": 5, "student": {"opted_out": False}, "messages": [
            {"when": "2026-12-01T09:00:00", "direction": "incoming", "staff": "",
             "inbox": "C949 Inbox", "text": "Thanks!", "status": "", "error": "",
             "cancelled": ""},
            {"when": "2026-12-03T15:00:00", "direction": "outgoing", "staff": "Jim Ashe",
             "inbox": "C949 Inbox", "text": "Checking in", "status": "Failed",
             "error": "", "cancelled": ""}],
            "scheduled": [{"when": "2026-12-20T15:00:00", "text": "Reminder",
                           "staff": "Jim Ashe"}]}
        p.show_texts("Ann Lee", res, {"Name": "Ann Lee"})
        text = box.get("1.0", "end")
        assert "💬 Reply" in text and "▸ Ann Lee" in text and "◂ Jim Ashe" in text
        assert "⏰ Scheduled — Jim Ashe" in text and "Reminder" in text
        assert "⚠ Failed" in text and p.title == "Texts with Ann Lee (2 of 5)"
        # the Reply link opens the composer for this student
        assert box.tag_ranges("lnk_reply")
        assert box.tk.call(box._w, "tag", "bind", "lnk_reply", "<Button-1>")
    finally:
        root.destroy()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
