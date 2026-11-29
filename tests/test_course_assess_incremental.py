"""Incremental course assessment import: the change signature
(src/course_assess.assess_sig), what's already stored
(history.course_assess_known), carrying unchanged parts over
(persist_course_assess keep_* flags) and the worker skipping the degree-plan,
pre-A and coaching calls for unchanged students. Synthetic data; temp DB only
(never the real history.db). No browser — the portal calls are faked.

Run: python tests/test_course_assess_incremental.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401
from src import course_assess as ca, history, learner360 as l3  # noqa: E402


def _feed(oa_atts, pre_atts=({"attemptNumber": 1, "passed": True, "score": "90",
                              "resultDateStr": "2026-10-01"},)):
    return {"assessment": [
        {"isPreAssessment": True, "assessmentCode": "PRE", "assessmentId": "5",
         "history": {"attempts": list(pre_atts)}},
        {"assessmentType": "Objective", "assessmentCode": "OA",
         "assessmentId": "9", "history": {"attempts": list(oa_atts)}}]}


FAIL1 = {"attemptNumber": 1, "passed": False, "score": "61",
         "resultDateStr": "2026-10-12"}
REQ2 = {"attemptNumber": 2, "passed": False, "score": "",
        "lastApprovalStatus": "Student Requested Approval", "pendingApproval": True}
FAIL2 = {"attemptNumber": 2, "passed": False, "score": "70",
         "resultDateStr": "2026-11-20"}


def test_sig_ignores_scheduling_and_approval():
    a = l3.parse_assessments(_feed([FAIL1]))
    b = l3.parse_assessments(_feed([FAIL1, REQ2]))
    c = l3.parse_assessments(_feed([FAIL1, FAIL2]))
    assert ca.assess_sig(a) == ca.assess_sig(b)
    assert ca.assess_sig(a)["oa"] != ca.assess_sig(c)["oa"]
    assert ca.assess_sig(a)["preA"] == ca.assess_sig(c)["preA"]


class FakeWorker:
    """Just enough of BrowserWorker for _course_assess_fetch."""

    def __init__(self, feeds):
        from src.browser_worker import BrowserWorker
        self.fetch = BrowserWorker._course_assess_fetch.__get__(self)
        self.feeds, self.calls = feeds, []

    def _portal_route(self, host, ctx=None):
        return object(), {}

    def _l360_session(self, ctx, surface=False, reuse=False):
        return (None, {}, None, None)

    def _portal_get(self, host, url):
        self.calls.append(url)
        if "assessmentsWithUiState" in url:
            pidm = url.split("/students/")[1].split("/")[0]
            return {"status": 200, "json": self.feeds[pidm]}
        if "coachingreport" in url:
            return {"status": 200, "json": {"assessments": []}}
        return {"status": 200, "json": None}


def _run(worker, targets, known):
    real = l3.api

    def fake_api(page, headers, method, path, body=None):
        worker.calls.append(path)
        if path.startswith(l3.PLAN_V1_PATH):
            return {"status": 200, "json": {"termCourses": [
                {"code": "C949", "courseVersionId": "CV1"}]}}
        return {"status": 200, "json": {}}
    l3.api = fake_api
    try:
        return worker.fetch(None, "C949", targets, known=known)
    finally:
        l3.api = real


def test_worker_skips_unchanged_and_fetches_changed():
    tg = [("w1", "111", "P1"), ("w2", "222", "P2"), ("w3", "333", "P3")]
    w = FakeWorker({"P1": _feed([FAIL1]), "P2": _feed([FAIL1]),
                    "P3": _feed([FAIL1])})
    first = _run(w, tg, known=None)
    assert first["ok"] and sum("degree-plan" in c for c in w.calls) == 6
    sigs = {s: json.loads(r["assessments"]["_sig"])
            for s, r in first["by_student"].items()}
    # Next run: 111 unchanged (approval requested only), 222 has a new OA
    # result, 333 never had a signature stored (e.g. approval check rewrote it).
    w.feeds.update(P1=_feed([FAIL1, REQ2]), P2=_feed([FAIL1, FAIL2]))
    w.calls = []
    known = {"111": {"cv": "CV1", "sig": sigs["111"]},
             "222": {"cv": "CV1", "sig": sigs["222"]},
             "333": {"cv": "CV1", "sig": None}}
    res = _run(w, tg, known=known)
    by, cnt = res["by_student"], res["counts"]
    assert not any("degree-plan" in c for c in w.calls)       # cv reused
    p1 = [c for c in w.calls if "/P1/" in c]
    assert len(p1) == 2, p1                                   # feed + engagement
    assert by["111"]["keep_pre"] and by["111"]["keep_coaching"]
    assert by["222"]["keep_pre"] and not by["222"].get("keep_coaching")
    assert any("coachingreport" in c and "/P2/" in c for c in w.calls)
    assert not by["333"].get("keep_pre") and not by["333"].get("keep_coaching")
    assert cnt["plan_reused"] == 3 and cnt["coaching_unchanged"] == 1


def test_no_coaching_call_before_a_result_and_404_is_final():
    w = FakeWorker({"P1": _feed([REQ2]), "P2": _feed([FAIL1]), "P3": _feed([FAIL1])})
    orig = w._portal_get

    def pg(host, url):
        if "coachingreport" in url:
            w.calls.append(url)
            return {"status": 404 if "/P2/" in url else 500, "json": None}
        return orig(host, url)
    w._portal_get = pg
    res = _run(w, [("w1", "111", "P1"), ("w2", "222", "P2"), ("w3", "333", "P3")],
               known=None)
    by = res["by_student"]
    assert not any("coachingreport" in c and "/P1/" in c for c in w.calls)
    assert res["counts"]["coaching_none_yet"] == 1
    assert "_sig" in by["111"]["assessments"]      # checked: nothing to fetch
    assert "_sig" in by["222"]["assessments"]      # 404 = no report, final
    assert "_sig" not in by["333"]["assessments"]  # 500 → re-ask next run


def test_stale_course_version_refetches_plan():
    w = FakeWorker({"P1": {"assessment": []}})
    w.feeds_by_cv = None
    orig = w._portal_get

    def pg(host, url):
        if "assessmentsWithUiState" in url and "/OLD/" not in url:
            w.calls.append(url)
            return {"status": 200, "json": _feed([FAIL1])}
        return orig(host, url)
    w._portal_get = pg
    res = _run(w, [("w1", "111", "P1")], known={"111": {"cv": "OLD", "sig": {}}})
    assert res["by_student"]["111"]["cv"] == "CV1"
    assert res["counts"]["plan_refreshed"] == 1
    assert res["by_student"]["111"]["assessments"]["oa"]["attempts"]


def test_portal_opener_skips_learners_without_a_course_version():
    from src.browser_worker import BrowserWorker
    opened, status = [], []

    class Pg:
        def goto(self, url, **k):
            opened.append(url)

        def wait_for_timeout(self, ms):
            pass

    class Ctx:
        def new_page(self):
            return Pg()

    w = FakeWorker({})
    w.on_status = status.append
    w._assess_auth = {h: {"ts": 1} for h in l3.ASSESS_HOSTS}
    opener = BrowserWorker._open_portal_course_page.__get__(w)
    # First learner left the course (no stored version, plan has no C949);
    # the second has a stored version → used without a plan lookup.
    real = l3.api
    l3.api = lambda *a, **k: {"status": 200, "json": {"termCourses": []}}
    try:
        opener(Ctx(), "C949", [("w1", "111", "P1"), ("w2", "222", "P2")],
               known={"222": {"cv": "CV2"}})
        assert opened == ["https://my.wgu.edu/courses/course/CV2/for/P2"]
        opened.clear()
        opener(Ctx(), "C949", [("w1", "111", "P1")], known={})
        assert opened == [] and "no learner" in status[-1]
    finally:
        l3.api = real


def test_persist_keeps_stored_parts_and_known_reads_them():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(path).close()
        sig = json.dumps(ca.assess_sig(l3.parse_assessments(_feed([FAIL1]))))
        history.persist_course_assess("C949", {"111": {
            "pidm": "P1", "cv": "CV1", "preA_code": "PVXO",
            "assessments": dict(l3.parse_assessments(_feed([FAIL1])), _sig=sig),
            "coaching": [{"date": "2026-10-13"}],
            "plan_history": {"prior": ["C950"]}}}, db_path=path)
        k = history.course_assess_known("C949", db_path=path)
        assert k["111"]["cv"] == "CV1" and k["111"]["sig"]["oa"]
        assert k["111"]["passed"] is False
        history.persist_course_assess("C949", {"111": {
            "pidm": "P1", "cv": "CV1", "keep_plan": True, "keep_pre": True,
            "keep_coaching": True,
            "assessments": l3.parse_assessments(_feed([FAIL1, REQ2]))}},
            db_path=path)
        r = history.load_course_assess("C949", db_path=path)["111"]
        assert r["coaching"] == [{"date": "2026-10-13"}]
        assert r["plan_history"] == {"prior": ["C950"]}
        assert len(r["assessments"]["oa"]["attempts"]) == 2
        assert history.course_assess_known("C949", db_path=path)["111"]["sig"] is None
    finally:
        os.remove(path)


def test_failed_fetch_keeps_stored_row_and_resume_retries_empty_rows():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        history._connect(path).close()
        good = {"pidm": "P1", "cv": "CV1",
                "assessments": l3.parse_assessments(_feed([FAIL1])),
                "coaching": [{"date": "2026-10-13"}]}
        history.persist_course_assess("C949", {"111": good, "222": {
            "pidm": "P2", "cv": ""}}, db_path=path)   # 222: failed, nothing stored
        r = history.persist_course_assess("C949", {"111": {"pidm": "P1", "cv": "CV1"}},
                                          db_path=path)
        assert r["kept_stored"] == 1
        assert history.load_course_assess("C949", db_path=path)["111"]["coaching"]
        assert history.course_assess_recent("C949", db_path=path) == {"111"}
    finally:
        os.remove(path)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
