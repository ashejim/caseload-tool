"""Mongoose inbox discovery ('inboxdiscover:'): endpoint paths with ids
masked, query VALUES dropped, and JSON reduced to its SHAPE (field names,
list sizes, types) — no message text, names or numbers reach the file.
Stand-in responses; writes only to a temp config dir.

Run: python tests/test_inbox_discovery.py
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


def test_mask_and_shape_and_dump():
    from src import browser_worker as bwm
    BW = bwm.BrowserWorker
    assert BW._mask_path("https://sms-api.mongooseresearch.com/api/sharedinboxes/6903"
                         "/conversations?page=2&search=Ann%20Lee") == \
        "/api/sharedinboxes/{id}/conversations?page=…&search=…"
    shape = BW._json_shape({"items": [{"body": "hi Ann", "from": "+18015550101",
                                       "unread": True}], "total": 7})
    assert shape == {"items": [{"body": "str", "from": "str", "unread": "bool"},
                               "len=1"], "total": "int"}
    payload = {"items": [{"body": "SECRET text for Ann", "mobile": "8015550101"}]}

    class Resp:
        request = types.SimpleNamespace(method="GET")

        def text(self):
            return json.dumps(payload)
    sink = [{"kind": "resp", "status": 200, "_resp": Resp(),
             "url": "https://sms-api.mongooseresearch.com/api/sharedinboxes/6903/messages"},
            {"kind": "resp", "status": 200, "_resp": Resp(),
             "url": "https://sms-api.mongooseresearch.com/api/sharedinboxes/6905/messages"}]
    d = Path(tempfile.mkdtemp())
    import src.config as cfg
    real = cfg.USER_CONFIG_DIR
    cfg.USER_CONFIG_DIR = d
    try:
        w = object.__new__(BW)
        res = w._dump_inbox_discovery(sink)
    finally:
        cfg.USER_CONFIG_DIR = real
    assert res["endpoints"] == ["GET /api/sharedinboxes/{id}/messages -> 200 x2"]
    text = (d / "mongoose_inbox_probe.txt").read_text(encoding="utf-8")
    assert "SECRET" not in text and "8015550101" not in text and "Ann" not in text
    assert '"body": "str"' in text


def test_websocket_and_other_hosts_are_summarized_without_values():
    from src import browser_worker as bwm
    BW = bwm.BrowserWorker

    class Resp:
        request = types.SimpleNamespace(method="GET")

        def text(self):
            return json.dumps([{"threadId": 5, "lastMessage": "SECRET hi"}])
    frame = (json.dumps({"type": 1, "target": "ReceiveMessage",
                         "arguments": [{"body": "SECRET reply", "studentId": 9}]})
             + "\x1e" + json.dumps({"type": 6}) + "\x1e")
    sink = [{"kind": "resp", "status": 200, "_resp": Resp(),
             "url": "https://inbox.mongooseresearch.com/v1/threads?page=1"},
            {"kind": "ws_open", "url": "wss://sms-api.mongooseresearch.com/hub"},
            {"kind": "ws", "dir": "in",
             "url": "wss://sms-api.mongooseresearch.com/hub", "payload": frame}]
    d = Path(tempfile.mkdtemp())
    import src.config as cfg
    real = cfg.USER_CONFIG_DIR
    cfg.USER_CONFIG_DIR = d
    try:
        res = object.__new__(BW)._dump_inbox_discovery(sink)
    finally:
        cfg.USER_CONFIG_DIR = real
    eps = res["endpoints"]
    assert "GET inbox.mongooseresearch.com/v1/threads?page=… -> 200 x1" in eps
    assert any(e.startswith("WS in sms-api.mongooseresearch.com ReceiveMessage")
               for e in eps), eps
    text = (d / "mongoose_inbox_probe.txt").read_text(encoding="utf-8")
    assert "SECRET" not in text and '"studentId": "int"' in text


def test_auto_discovery_opens_inboxes_and_replays_history_read_only():
    from src import browser_worker as bwm
    BW = bwm.BrowserWorker
    calls, visited = [], []

    class Resp:
        def __init__(self, body):
            self.request = types.SimpleNamespace(method="GET")
            self._b = body

        def text(self):
            return self._b

    class Page:
        url = "https://sms.mongooseresearch.com/legacy-dashboard"

        def goto(self, url, **k):
            visited.append(url)
            _SINK.append({"kind": "resp", "status": 200, "url":
                          "https://sms-api.mongooseresearch.com/api/students/77/",
                          "_resp": Resp(json.dumps({"id": 77, "firstName": "SECRET"}))})

        def wait_for_timeout(self, ms):
            pass
    w = object.__new__(BW)
    w._mongoose_page = lambda ctx: Page()
    w._mongoose_token = {"token": "t"}
    w.on_status = lambda m: None

    def api(page, tok, method, ep, body=None):
        calls.append((method, ep))
        if ep == "/api/sharedinboxes":                 # ids nested anywhere
            return {"status": 200, "body": json.dumps(
                {"inboxes": [{"id": 6903, "name": "SECRET C769"}, {"id": 6905}]})}
        if ep == "/api/groupaccounts":
            return {"status": 200, "body": json.dumps([{"id": 3088}])}
        return {"status": 200, "body": json.dumps(
            {"results": [{"body": "SECRET text", "direction": "in"}], "total": 1})}
    w._mongoose_api = api

    # The recorder: the page's captured responses land in the worker's sink.
    w._arm_text_send_capture = lambda page, sink: (
        globals().__setitem__("_SINK", sink) or (lambda: None))
    d = Path(tempfile.mkdtemp())
    import src.config as cfg
    real = cfg.USER_CONFIG_DIR
    cfg.USER_CONFIG_DIR = d
    try:
        res = w._inbox_discovery_auto(None)
    finally:
        cfg.USER_CONFIG_DIR = real
    assert visited == ["https://sms.mongooseresearch.com/shared/6903/inbox",
                       "https://sms.mongooseresearch.com/shared/6905/inbox"]
    assert ("GET", "/api/students/77/history?skip=0&take=20") in calls
    assert all(m == "GET" for m, _ in calls)    # read-only (no search needed)
    assert res["inboxes"] == 2 and res["history_replayed"]
    text = (d / "mongoose_inbox_probe.txt").read_text(encoding="utf-8")
    assert "/api/students/{id}/history" in text and "SECRET" not in text
    assert "GET /api/sharedinboxes" in text and '"name": "str"' in text
    assert '"direction": "str"' in text


def test_auto_discovery_finds_a_student_by_contact_id():
    from src import browser_worker as bwm
    calls = []

    class Page:
        url = "https://sms.mongooseresearch.com/shared/3088/inbox"

        def goto(self, url, **k):
            pass

        def wait_for_timeout(self, ms):
            pass
    w = object.__new__(bwm.BrowserWorker)
    w._mongoose_page = lambda ctx: Page()
    w._mongoose_token = {"token": "t"}
    w.on_status = lambda m: None
    w._arm_text_send_capture = lambda page, sink: (lambda: None)

    def api(page, tok, method, ep, body=None):
        calls.append((method, ep, (body or {}).get("searchText")))
        if ep == "/api/groupaccounts":
            return {"status": 200, "body": json.dumps([{"id": 3088}])}
        if ep == "/api/students/search":
            return {"status": 200, "body": json.dumps(
                [{"id": 55}] if (body or {}).get("searchText") == "003B" else [])}
        if "/history" in ep:
            return {"status": 200, "body": json.dumps({"results": []})}
        return {"status": 404, "body": ""}
    w._mongoose_api = api
    d = Path(tempfile.mkdtemp())
    import src.config as cfg
    real = cfg.USER_CONFIG_DIR
    cfg.USER_CONFIG_DIR = d
    try:
        res = w._inbox_discovery_auto(None, ["003A", "003B", "003C"])
    finally:
        cfg.USER_CONFIG_DIR = real
    assert ("GET", "/api/students/55/history?skip=0&take=20", None) in calls
    assert ("POST", "/api/students/search", "003C") not in calls   # stops at a hit
    assert res["history_replayed"]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
