"""'Last Contacted by Me': history.my_last_contacts (your own email / text /
call notes — not admin notes, not other staff, not student messages) and
App._note_log_my_contacts (this app's email/text action fires). Synthetic
data; temp DB / temp note log only.

Run: python tests/test_my_last_contact.py
"""
import json
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401
from src import history  # noqa: E402

ME = "005ABCDEFGHIJKL"


def test_my_last_contacts_counts_only_my_outreach():
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(db).close()
        con = history._connect(db)
        with con:
            con.execute("INSERT INTO snapshots (collected_at, collected_date, "
                        "student_id, course_code, extra_json) VALUES (?,?,?,?,?)",
                        ("2026-12-01T08:00:00", "2026-12-01", "1", "C949",
                         json.dumps({"LoggedInUserId": ME + "XYZ"})))

            def note(nid, sid, cid, typ, ch, dirn, at, author):
                con.execute("INSERT INTO notes (note_id, student_id, contact_id, "
                            "type, channel, direction, created_at, author) "
                            "VALUES (?,?,?,?,?,?,?,?)",
                            (nid, sid, cid, typ, ch, dirn, at, author))
            note("a", "000111", "003A", "Email to Student", "email", "outbound",
                 "2026-11-20T10:00:00", "/" + ME)
            note("b", "000111", "003A", "Admin Note", "note", "",
                 "2026-11-28T10:00:00", "/" + ME)                    # admin
            note("c", "000111", "003A", "Email to Student", "email", "outbound",
                 "2026-11-29T10:00:00", "/005OTHERPERSON1")           # not me
            note("d", "000111", "003A", "Instant Message (IM) / Text", "text",
                 "inbound", "2026-11-30T10:00:00", "/" + ME)          # student
            note("e", "222", "003B", "Phone Call", "call", "",
                 "2026-11-25T09:00:00", "/" + ME)
        con.close()
        m = history.my_last_contacts(db_path=db)
        assert m["by_sid"]["111"] == ("2026-11-20T10:00:00", "email")
        assert m["by_cid"]["003A"] == ("2026-11-20T10:00:00", "email")
        assert m["by_sid"]["222"] == ("2026-11-25T09:00:00", "call")
    finally:
        os.remove(db)


def test_note_log_fires_of_email_or_text_actions():
    from scripts import launcher
    fd, log = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    with open(log, "w", encoding="utf-8", newline="") as f:
        f.write("timestamp,scenario,course_code,student,student_id\n"
                "2026-12-01T09:00:00,welcome,C949,A,000111\n"
                "2026-12-02T09:00:00,admin only,C949,A,000111\n"
                "2026-12-02T10:00:00,branched,C949,B,000222\n")
    real = launcher.NOTE_LOG_CSV
    try:
        launcher.NOTE_LOG_CSV = log
        app = object.__new__(launcher.App)
        S = types.SimpleNamespace
        app.scenarios = {
            "welcome": S(name="welcome", email=object(), text=None, branches=[]),
            "admin only": S(name="admin only", email=None, text=None, branches=[]),
            "branched": S(name="branched", email=None, text=None,
                          branches=[S(email=None, text=object())])}
        m = launcher.App._note_log_my_contacts(app)
        assert m == {"111": ("2026-12-01T09:00:00", "email"),
                     "222": ("2026-12-02T10:00:00", "text")}
    finally:
        launcher.NOTE_LOG_CSV = real
        os.remove(log)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
