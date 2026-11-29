"""Study plan (src/study_plan + scripts/build_study_map + history.
prea_first_missed + the email variables). Synthetic resources and temp DB
only — no real study map, no real DB.

Run: python tests/test_study_plan.py
"""
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))

import _real_db_guard  # noqa: E402,F401
from src import history, study_plan  # noqa: E402

QMAP = {
    "G1": {"q": 1, "topic": "Recursion", "concept": "Base case", "effort": "M",
           "minutes": 20, "gap": 14.0, "practice": "Recursion: 1, 2",
           "reading": [{"label": "21.2 Recursive functions", "url": "https://x/21/2"}]},
    "G2": {"q": 2, "topic": "Recursion", "concept": "Recursive call", "effort": "L",
           "minutes": 10, "gap": 10.0, "practice": "",
           "reading": [{"label": "21.2 Recursive functions", "url": "https://x/21/2"}]},
    "G3": {"q": 3, "topic": "Vocabulary", "concept": "Definiteness", "effort": "L",
           "minutes": 10, "gap": 2.0, "practice": "",
           "reading": [{"label": "1.2 Algorithms Overview", "url": "https://x/1/2"}]},
    "G4": {"q": 4, "topic": "Big-O", "concept": "Upper bound", "effort": "L",
           "minutes": 10, "gap": 12.0, "practice": "",
           "reading": [{"label": "11.6 Big O notation", "url": "https://x/11/6"}]},
}


def test_plan_orders_by_effort_then_payoff_per_minute():
    acts = study_plan.plan("C949", ["G1.A.V1", "G2.A.V1", "G3.A.V1", "G4.A.V1",
                                    "G4.B.V1", "ZZZ"], qmap=QMAP)
    assert [a["topic"] for a in acts] == ["Big-O", "Vocabulary", "Recursion"]
    rec = acts[2]
    assert rec["effort"] == "M" and rec["minutes"] == 30 and rec["questions"] == [1, 2]
    assert rec["concepts"] == ["Base case", "Recursive call"]
    assert [r["label"] for r in rec["reading"]] == ["21.2 Recursive functions"]  # deduped
    assert study_plan.focus_text(acts, 2) == "Big-O (Upper bound); Vocabulary (Definiteness)"
    assert study_plan.reading_text(acts, 2) == "11.6 Big O notation; 1.2 Algorithms Overview"
    assert study_plan.plan("C949", [], qmap=QMAP) == [] and study_plan.plan("X", ["G1"], qmap={}) == []


def test_build_study_map_from_resources():
    import build_study_map as b
    d = Path(tempfile.mkdtemp())
    (d / "post_preA_guide").mkdir()
    (d / "preA_question_numbers.json").write_text(json.dumps({"4048.4.4-01.15x": 1}))
    (d / "preA_zybooks_map.json").write_text(json.dumps({"4048.4.4-01.15x": {"links": [
        {"label": "1.2 Algorithms Overview", "sec": "1.2", "crid": "99"},
        {"label": "Ext article", "url": "https://elsewhere"}]}}))
    (d / "post_preA_guide" / "item_tags.csv").write_text(
        "question,topic,concept,effort,minutes,OA gap (pts),practice (set: problems),zyBooks\n"
        "1,Algorithm Fundamentals,Top-down design,L,10,7.6,\"Sorting: 9\",1.2 Algorithms Overview\n",
        encoding="utf-8")
    m = b.build("c949", d)
    e = m["questions"]["4048.4.4-01.15x"]
    assert m["course"] == "C949" and e["q"] == 1 and e["gap"] == 7.6 and e["effort"] == "L"
    assert e["reading"] == [{"label": "1.2 Algorithms Overview",
                             "url": "https://learn.zybooks.com/zybook/WGUC949v5/chapter/1/"
                                    "section/2?content_resource_id=99"}]  # external links skipped


def test_first_sitting_misses_only():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(path).close()
        con = sqlite3.connect(path)
        rows = [("C949", "000111", "PVXO", 1, "d1", 0, "G1.A.V1", "c", 0, "A"),
                ("C949", "000111", "PVXO", 1, "d1", 0, "G2.A.V1", "c", 1, "A"),
                ("C949", "000111", "PVXO", 2, "d2", 1, "G3.A.V1", "c", 0, "A"),   # retake
                ("C949", "000222", "PVXO", 1, "d1", 1, "G1.A.V1", "c", 1, "A")]   # no misses
        con.executemany("INSERT INTO preA_response (course, student_id, assessment_code,"
                        " attempt_n, attempt_date, passed, item_code, competency, correct,"
                        " answer) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()
        assert history.prea_first_missed("C949", db_path=path) == {"111": ["G1.A.V1"]}
        assert history.prea_first_missed("C949", ["999"], db_path=path) == {}
    finally:
        os.remove(path)


def test_email_variables_from_row():
    spec = importlib.util.spec_from_file_location(
        "launcher_sp_test", os.path.join(ROOT, "scripts", "launcher.py"))
    L = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(L)
    ctx = L.App._ctx_from_csv_row(None, {"Name": "Ann A", "StudyFocus": "Big-O (Upper bound)",
                                         "StudyReading": "11.6 Big O notation"})
    assert ctx["study_focus"] == "Big-O (Upper bound)"
    assert ctx["study_reading"] == "11.6 Big O notation"
    assert L.App._ctx_from_csv_row(None, {"Name": "Bo"})["study_focus"] == ""


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
