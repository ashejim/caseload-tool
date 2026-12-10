"""💬 Texts list: which students get scanned (caseload first, then the cohort),
the rows built from a scan (newest first, Needs-reply / New flags), the
worker's batched read-only scan (search once per student per session, then
history), scheduled-message parsing in whatever shape Mongoose returns, and
the 'seen' store. Stand-ins and a temp DB only — no browser, nothing sent.

Run: python tests/test_texts_view.py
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


def _msg(when, direction, text="hi", staff=""):
    return {"when": when, "direction": direction, "text": text, "staff": staff,
            "inbox": "", "status": "", "error": "", "cancelled": ""}


def test_scan_targets_caseload_wins_and_cohort_uses_contact_id():
    from src import texts_view as tv
    caseload = [{"StudentID": "1", "Name": "Ann Lee", "CourseCode": "C949 - DS",
                 "MobilePhone": "(801) 555-0101"},
                {"StudentID": "2", "Name": "No Way", "CourseCode": "C949"}]
    cohort = [{"StudentID": "1", "Name": "Ann Lee", "CourseCode": "C949",
               "Contact id": "003AAA"},
              {"StudentID": "3", "Name": "Bo Kim", "CourseCode": "C950",
               "Contact id": "003BBB", "CourseMentor": "Pat Doe"}]
    term_for = lambda sid, mob: {"1": "003ANN"}.get(sid, "")
    students, src = tv.scan_targets(caseload, cohort, term_for)
    assert students == [{"key": "003ANN", "term": "003ANN", "course": "C949"},
                        {"key": "003BBB", "term": "003BBB", "course": "C950"}]
    assert src["003ANN"][1] == "Mine" and src["003BBB"][1] == "Team"


def test_build_rows_flags_and_order():
    from src import texts_view as tv
    a = {"StudentID": "1", "Name": "Ann Lee", "CourseCode": "C949"}
    b = {"StudentID": "3", "Name": "Bo Kim", "CourseCode": "C950",
         "CourseMentor": "Pat Doe"}
    threads = {
        "k1": {"course": "C949", "messages": [
            _msg("2026-12-01T09:00:00", "outgoing", staff="Jim"),
            _msg("2026-12-02T10:00:00", "incoming", "Can you   help?")]},
        "k2": {"course": "C950", "messages": [
            _msg("2026-12-01T08:00:00", "incoming", "thanks"),
            _msg("2026-12-03T08:00:00", "outgoing", "sure", staff="Pat Doe")]},
        "k3": {"course": "C949", "messages": []},
    }
    rows = tv.build_rows(threads, {"k1": (a, "Mine"), "k2": (b, "Team"),
                                   "k3": (a, "Mine")},
                         seen={"k2": "2026-12-01T08:00:00"}, me="me")
    assert [r["Name"] for r in rows] == ["Bo Kim", "Ann Lee"]   # newest first
    bo, ann = rows
    assert ann["Reply"] == tv.NEEDS_REPLY and ann["New"] == tv.NEW_MARK
    assert ann["From"] == "Ann Lee" and ann["Preview"] == "Can you help?"
    assert ann["CI"] == "me" and ann["_texts_src"] is a
    assert bo["Reply"] == "" and bo["New"] == ""                # seen + answered
    assert bo["CI"] == "Pat Doe" and bo["From"] == "Pat Doe"
    assert bo["Last text"] == "2026-12-03 08:00"


def test_worker_scan_batches_and_caches_ids():
    from src import browser_worker as bwm
    w = object.__new__(bwm.BrowserWorker)
    w._mongoose_page = lambda ctx: object()
    w._mongoose_token = {"token": "t"}
    w._interrupt = types.SimpleNamespace(is_set=lambda: False)
    w._mongoose_switch_department = lambda page, tok, course: tok
    batches = []

    def many(page, tok, reqs, conc=6):
        batches.append([(m, e) for m, e, _b in reqs])
        out = []
        for m, e, b in reqs:
            if e == "/api/students/search":
                hit = [{"id": 55, "campusStudentId": "003A", "firstName": "Ann",
                        "lastName": "Lee"}] if b["searchText"] == "003A" else []
                out.append({"status": 200, "body": json.dumps(hit)})
            else:
                out.append({"status": 200, "body": json.dumps({
                    "meta": {"total": 1}, "results": [
                        {"timestamp": "2026-12-02T10:00:00", "direction": "Incoming",
                         "message": "hello"}]})})
        return out
    w._mongoose_api_many = many
    studs = [{"key": "003A", "term": "003A", "course": "C949"},
             {"key": "003Z", "term": "003Z", "course": "C949"}]
    res = w._mongoose_text_scan(None, studs)
    assert res["ok"] and list(res["threads"]) == ["003A"] and res["not_found"] == 1
    assert res["threads"]["003A"]["messages"][0]["text"] == "hello"
    assert batches[0] == [("POST", "/api/students/search")] * 2
    assert batches[1] == [("GET", "/api/students/55/history?skip=0&take=20")]
    batches.clear()
    w._mongoose_text_scan(None, studs)            # ids cached → no searches
    assert batches == [[("GET", "/api/students/55/history?skip=0&take=20")]]
    assert all(m in ("GET", "POST") for b in batches for m, _e in b)


def test_scheduled_parsing_shapes_and_student_match():
    from src import browser_worker as bwm
    BW = bwm.BrowserWorker
    assert BW._sched_days_with_counts({"5": 2, "6": 0, "x": 3}) == [5]
    assert BW._sched_days_with_counts([{"day": 9, "count": 1},
                                       {"date": "2026-12-11T00:00:00", "count": 2},
                                       {"day": 12, "count": 0}]) == [9, 11]
    assert BW._sched_days_with_counts({"counts": [{"day": 3, "total": 1}]}) == [3]
    recs = BW._sched_records({"results": [{"id": 1}], "meta": {}})
    assert recs == [{"id": 1}]
    item = {"id": 900, "message": "Reminder", "scheduledDate": "2026-12-20T15:00:00",
            "recipients": [{"studentId": 55}]}
    assert BW._sched_is_for(item, "55", "003A")
    assert not BW._sched_is_for({"id": 55, "message": "x"}, "55", "")  # bare id
    assert BW._sched_is_for({"campusStudentId": "003a"}, "", "003A")


def test_scheduled_for_reads_days_and_records_shapes_only():
    from src import browser_worker as bwm
    from datetime import date
    w = object.__new__(bwm.BrowserWorker)
    today = date.today()
    calls = []

    def many(page, tok, reqs, conc=6):
        out = []
        for m, e, _b in reqs:
            calls.append(e)
            if "counts" in e:
                ok = "scheduledMessageFilter=Mine" in e
                out.append({"status": 200 if ok else 400, "body": json.dumps(
                    [{"day": today.day, "count": 1}]) if ok else ""})
            else:
                out.append({"status": 200, "body": json.dumps([
                    {"message": "SECRET reminder", "scheduledDate": "2099-01-01T10:00",
                     "staffName": "Jim", "studentId": 55},
                    {"message": "other", "studentId": 77}])})
        return out
    w._mongoose_api_many = many
    d = Path(tempfile.mkdtemp())
    import src.config as cfg
    real = cfg.USER_CONFIG_DIR
    cfg.USER_CONFIG_DIR = d
    try:
        got = w._mongoose_scheduled_for(None, "tok", {"id": 55})
    finally:
        cfg.USER_CONFIG_DIR = real
    assert got == [{"when": "2099-01-01T10:00", "text": "SECRET reminder",
                    "staff": "Jim"}]
    assert w._mg_sched_filter == "Mine"
    assert any("/api/scheduledmessages/messages?scheduledMessageFilter=Mine"
               f"&month={today.month}&year={today.year}&day={today.day}" in c
               for c in calls)
    probe = (d / "mongoose_scheduled_probe.txt").read_text(encoding="utf-8")
    assert "SECRET" not in probe and '"message": "str"' in probe


def test_scheduled_refresh_sees_new_text_real_shape():
    """Mongoose's real reply shape (counts = [{date, count}] per day;
    messages = {meta, messages:[{messageText, scheduleDate, recipients:[id],
    wasProcessed}]}). A second read with the SAME token must see a text
    scheduled since the first (no cache); already-sent ones are left out."""
    from src import browser_worker as bwm
    from datetime import date
    w = object.__new__(bwm.BrowserWorker)
    w._mg_sched_recorded = True                      # no probe file
    today = date.today()
    state = {"msgs": []}

    def many(page, tok, reqs, conc=6):
        out = []
        for m, e, _b in reqs:
            if "counts" in e:
                out.append({"status": 200, "body": json.dumps(
                    [{"date": f"{today:%Y-%m-%d}T00:00:00",
                      "count": len(state["msgs"])}])})
            else:
                out.append({"status": 200, "body": json.dumps(
                    {"meta": {"total": len(state["msgs"])},
                     "messages": state["msgs"]})})
        return out
    w._mongoose_api_many = many
    assert w._mongoose_scheduled_for(None, "tok", {"id": 55}) == []
    state["msgs"] = [
        {"id": 1, "messageText": "TEST", "scheduleDate": "2099-01-01T10:00:00",
         "recipients": [55], "wasProcessed": False, "staffId": 3},
        {"id": 2, "messageText": "sent already", "scheduleDate": "2099-01-01T09:00",
         "recipients": [55], "wasProcessed": True}]
    got = w._mongoose_scheduled_for(None, "tok", {"id": 55})
    assert got == [{"when": "2099-01-01T10:00:00", "text": "TEST", "staff": ""}]


def test_should_notify_levels():
    from src import texts_view as tv
    mine = {"Source": "Mine", "CI": "me", "CourseCode": "C949"}
    bob = {"Source": "Team", "CI": "Bob Branch", "CourseCode": "C949"}
    sue = {"Source": "Team", "CI": "Sue Park", "CourseCode": "C950"}
    assert tv.should_notify(mine, True, "", "")
    assert not tv.should_notify(mine, False, "*", "")
    assert not tv.should_notify(bob, True, "", "")              # team off
    assert tv.should_notify(bob, True, "*", "")                 # every CI
    only_bob = json.dumps(["bob branch"])
    assert tv.should_notify(bob, False, only_bob, "")
    assert not tv.should_notify(sue, False, only_bob, "")
    c949 = json.dumps(["C949"])
    assert not tv.should_notify(sue, True, "*", c949)           # course filter
    assert tv.should_notify(mine, True, "", c949)


def test_scheduled_staff_name_from_staff_list():
    from src import browser_worker as bwm
    w = object.__new__(bwm.BrowserWorker)
    w._mongoose_scheduled_all = lambda page, tok, days: [
        {"id": 1, "messageText": "TEST", "scheduleDate": "2099-01-01T10:00:00",
         "recipients": [55], "staffId": 3}]
    calls = []

    def api(page, tok, method, ep, body=None):
        calls.append((method, ep))
        return {"status": 200, "body": json.dumps(
            [{"id": 3, "displayName": "Jim Ashe"}, {"id": 4, "firstName": "Bob",
                                                    "lastName": "Branch"}])}
    w._mongoose_api = api
    got = w._mongoose_scheduled_for(None, "tok", {"id": 55})
    assert got[0]["staff"] == "Jim Ashe"
    w._mongoose_scheduled_for(None, "tok", {"id": 55})
    assert calls == [("GET", "/api/staff?includeDeleted=true")]   # cached


def test_discovery_records_request_body_shape_and_id_relation():
    from src import browser_worker as bwm
    sink = [{"kind": "req", "method": "POST",
             "url": "https://sms-api.mongooseresearch.com/api/groupaccounts/3088/read",
             "page": "https://sms.mongooseresearch.com/shared/3088/inbox/551",
             "post_data": json.dumps({"studentIds": [551], "note": "SECRET"})}]
    lines = "\n".join(bwm.BrowserWorker._request_body_lines(sink))
    assert "REQ POST /api/groupaccounts/{id}/read" in lines
    assert '"studentIds": ["int", "len=1"]' in lines and "SECRET" not in lines
    assert "path id #1 = the page's id" in lines
    assert "a body value = the page's id" in lines


def test_needs_reply_with_mixed_timestamp_formats():
    """A space-separated timestamp must not lose to a 'T' one just by
    character order; offsets are converted to UTC."""
    from src import texts_view as tv
    msgs = [_msg("2026-12-08T09:00:00", "incoming"),
            _msg("2026-12-08 10:00:00.1234567", "outgoing", staff="Bob")]
    assert not tv.needs_reply(msgs)
    assert tv.ts_key("2026-12-08T17:00:00-07:00") == tv.ts_key("2026-12-09T00:00:00Z")
    assert tv.summarize(msgs)["last"]["staff"] == "Bob"
    fm = tv.timestamp_formats({"k": {"messages": msgs}})
    assert "incoming 9999-99-99T99:99:99 ×1" in fm and "2026" not in fm


def test_viewing_does_not_clear_new_only_mark_read_does():
    import tkinter as tk
    from scripts import launcher
    from src import texts_view as tv
    root = tk.Tk()
    root.withdraw()
    try:
        p = object.__new__(launcher.CaseloadPanel)
        box = tk.Text(root)
        p._ensure_notes_text = lambda: box
        p.notes_title = types.SimpleNamespace(configure=lambda **k: None)
        for n in ("_size_notes_text", "_hide_notes_filterbar", "_hide_load_all_btn",
                  "_scroll_to_notes"):
            setattr(p, n, lambda: None)
        p.tree = types.SimpleNamespace(__getitem__=lambda *a: ())
        p._row_by_iid = {}
        src = {"StudentID": "1", "Name": "Ann Lee"}
        th = {"messages": [_msg("2026-12-02T10:00:00", "incoming")]}
        seen_calls = []
        p.app = types.SimpleNamespace(
            _texts_threads={"k": th}, _compose_single_text=lambda r: None,
            _load_texts=lambda r, panel: None,
            _mark_texts_seen=lambda k, ts: seen_calls.append((k, ts)))
        p._texts_mode = True
        p._texts_rows = tv.build_rows({"k": th}, {"k": (src, "Mine")})
        p._show_cached_texts(src)
        assert p._texts_rows[0]["New"] == tv.NEW_MARK and seen_calls == []
        assert "✓ Mark read" in box.get("1.0", "end")
        p._mark_text_read(src)
        assert p._texts_rows[0]["New"] == "" and seen_calls == [
            ("k", "2026-12-02T10:00:00")]
    finally:
        root.destroy()


def test_scan_reports_only_notified_arrivals():
    from scripts import launcher
    from src import history
    real_seen = history.texts_seen
    history.texts_seen = lambda **k: {}
    try:
        app = object.__new__(launcher.App)
        logs, toasts = [], []
        app._append_log = lambda msg, **k: logs.append(msg)
        app._show_text_toast = lambda rows: toasts.append(rows)
        app.settings = types.SimpleNamespace(
            texts_notify_mine=True, texts_notify_team="", texts_notify_courses="",
            texts_notify_sound=False)
        app.caseload_panel = types.SimpleNamespace(refresh_texts_rows=lambda: None)
        mine = {"StudentID": "1", "Name": "Ann Lee", "CourseCode": "C949"}
        team = {"StudentID": "2", "Name": "Bo Kim", "CourseCode": "C949",
                "CourseMentor": "Bob Branch"}
        team2 = {"StudentID": "3", "Name": "Cy Day", "CourseCode": "C949",
                 "CourseMentor": "Bob Branch"}
        app._texts_src_by_key = {"m": (mine, "Mine"), "t": (team, "Team"),
                                 "t2": (team2, "Team")}
        old = lambda: {"messages": [_msg("2026-12-01T09:00:00.1Z", "incoming")]}
        app._on_text_scan({"ok": True, "threads": {"m": old(), "t": old()}},
                          manual=False)                 # first scan: no news
        new = lambda: {"messages": [_msg("2026-12-02T09:00:00.1234567Z", "incoming")]}
        logs.clear()
        app._on_text_scan({"ok": True, "threads": {
            "m": new(), "t": new(), "t2": new()}}, manual=False)
        assert [x for x in logs if x.startswith("💬 New text")] == [
            "💬 New text from Ann Lee (C949) — open 💬 Texts."]
        assert any("1 other new text(s)" in x for x in logs)   # t2 first seen
        assert [r["Name"] for r in toasts[0]] == ["Ann Lee"]
    finally:
        history.texts_seen = real_seen


def test_texts_seen_store():
    from src import history
    db = Path(tempfile.mkdtemp()) / "h.db"
    assert history.texts_seen(db_path=db) == {}
    history.mark_texts_seen("003A", "2026-12-02T10:00:00", db_path=db)
    history.mark_texts_seen("003A", "2026-12-01T00:00:00", db_path=db)  # older
    assert history.texts_seen(db_path=db) == {"003A": "2026-12-02T10:00:00"}


def test_texts_mode_rows_map_to_the_real_student_row():
    import tkinter as tk
    from tkinter import ttk
    from scripts import launcher
    from src import texts_view as tv
    root = tk.Tk()
    root.withdraw()
    try:
        p = object.__new__(launcher.CaseloadPanel)
        p.tree = ttk.Treeview(root)
        p.empty_lbl = types.SimpleNamespace(grid_remove=lambda: None)
        p._sort_col, p._sort_reverse, p._query = None, False, ""
        p._checked_ids, p._active_filters = set(), []
        p._batch_scope_ids = None
        p._chk_img = lambda checked: ""
        p._after_selection_change = lambda: None
        p.update_freshness = lambda **k: None
        p._task_cell_value = lambda r, h, tc: str(r.get(h, ""))
        src = {"StudentID": "1", "Name": "Ann Lee", "CourseCode": "C949"}
        p._texts_mode = True
        p._texts_rows = tv.build_rows(
            {"k": {"messages": [_msg("2026-12-02T10:00:00", "incoming")]}},
            {"k": (src, "Mine")})
        p.populate()
        assert "Preview" in p.tree["columns"] and "_texts_src" not in p.tree["columns"]
        (iid,) = p.tree.get_children()
        assert p._row_by_iid[iid] is src
        assert p._texts_row_for(src)["Reply"] == tv.NEEDS_REPLY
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
