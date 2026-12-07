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


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
