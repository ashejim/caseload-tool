"""Cut-off notes shown in full: Salesforce's Notes History table only carries a
~255-character preview (ShortText__c); Learner360 has the whole note.
note_text.fill_truncated, history._truncated_of / full_note_bodies /
l360_wgu_id, the L360 import upgrading a stored preview, and a re-scrape
NOT downgrading it again. Synthetic data; temp DB only.

Run: python tests/test_full_note_text.py
"""
import os
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401
from src import history, note_text  # noqa: E402

FULL = ("Call with student to go over the worksheet as part of their study "
        "plan. " * 6).strip() + " Next steps: continue on the next call."
PREVIEW = FULL[:254]
URL = "https://srm.my.salesforce.com/a16S600000nIdA3IAK"


def test_fill_truncated_swaps_only_true_cutoffs():
    notes = [{"text": PREVIEW}, {"text": "short note"},
             {"text": "Different " + PREVIEW[10:]}]
    assert note_text.looks_truncated(PREVIEW)
    assert note_text.fill_truncated(notes, ["unrelated " * 40, FULL]) == 1
    assert notes[0]["text"] == FULL and notes[0]["full_text"]
    assert notes[1]["text"] == "short note" and "full_text" not in notes[2]
    assert history._truncated_of(PREVIEW, FULL)
    assert not history._truncated_of(FULL, FULL) and not history._truncated_of("hi", FULL)


def test_l360_import_upgrades_preview_and_rescrape_keeps_it():
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(db).close()
        note = {"url": URL, "type": "Phone Call", "text": PREVIEW,
                "course": "C949", "date": "2026-11-20T15:00:00",
                "author": "A CI", "subject": "call"}
        history.persist_notes([note], student_id="012345", contact_id="003X",
                              db_path=db)
        assert history.full_note_bodies("12345", db_path=db) == []
        r = history.persist_l360_notes(
            {"12345": [{"created_at": "2026-11-20T15:00:00", "body": FULL,
                        "type": "Phone Call", "author": "A CI", "l360_id": "n1"}]},
            contact_ids={"12345": "003X"}, mark_done=False, db_path=db)
        assert r.get("full_text") == 1, r
        assert history.full_note_bodies("012345", db_path=db) == [FULL]
        # Viewing the notes again (Salesforce preview) must not cut it back.
        history.persist_notes([note], student_id="012345", contact_id="003X",
                              db_path=db)
        assert history.full_note_bodies("", "003X", db_path=db) == [FULL]
    finally:
        os.remove(db)


def test_l360_wgu_id_from_ids_or_cohort():
    fd, db = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(db).close()
        con = history._connect(db)
        with con:
            con.execute("INSERT INTO l360_cohort (course, student_id, wgu_id) "
                        "VALUES ('C949', '777', 'uuid-777')")
        con.close()
        assert history.l360_wgu_id("000777", db_path=db) == "uuid-777"
        assert history.l360_wgu_id("888", db_path=db) == ""
    finally:
        os.remove(db)


def test_review_notes_fetches_l360_only_when_still_cut_off():
    from scripts import launcher
    calls = []
    app = object.__new__(launcher.App)
    app.worker = types.SimpleNamespace(
        ready_event=types.SimpleNamespace(is_set=lambda: True),
        submit_l360_notes_fetch=lambda t, cb, **k: calls.append(t))
    real = launcher.history.l360_wgu_id
    launcher.history.l360_wgu_id = lambda sid: "uuid-1"
    try:
        launcher.App._fetch_full_notes_l360(app, [{"text": "short"}], "0123", "003X",
                                            "L", None)
        assert calls == []
        launcher.App._fetch_full_notes_l360(app, [{"text": PREVIEW}], "0123", "003X",
                                            "L", None)
        assert calls == [[("uuid-1", "123")]]
    finally:
        launcher.history.l360_wgu_id = real


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
