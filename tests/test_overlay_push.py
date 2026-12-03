"""Learner360 overlay push: the snapshot goes to the page as ONE JSON string
(Playwright serialized the big dict item by item in pure Python, holding the
GIL — the UI froze), and the same version isn't re-sent to a page on every
tick (after a failed push, or a page that keeps resetting its copy).
Stand-in pages only — no browser.

Run: python tests/test_overlay_push.py
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401


class Page:
    def __init__(self, fail=False, keeps_resetting=False):
        self.url = "https://learner360.wgu.edu/x"
        self.fail, self.reset = fail, keeps_resetting
        self.ver, self.pushes = -1, []

    def is_closed(self):
        return False

    def evaluate(self, js, arg=None):
        if "version()" in js:
            return self.ver
        if "setData" in js:
            assert isinstance(arg, str), "snapshot must be sent as a JSON string"
            if self.fail:
                raise RuntimeError("setData blew up")
            d = json.loads(arg)
            self.pushes.append(d["v"])
            self.ver = -1 if self.reset else d["v"]
            return d["v"]
        if "takeOutbox" in js:
            return []
        return None


def _worker(pages):
    from src.browser_worker import BrowserWorker
    w = object.__new__(BrowserWorker)
    w._overlay_on = True
    w._overlay_ctx_id = None
    w._overlay_json = None
    w._overlay_push_log = {}
    w.on_overlay_actions = None
    w._overlay_snap = {"v": 3, "students": {"1": [{"name": "A", "when": time}]}}

    class Ctx:
        def __init__(self):
            self.pages = pages

        def add_init_script(self, s):
            pass
    return w, Ctx()


def test_snapshot_sent_as_json_string_once_per_version():
    ok = Page()
    w, ctx = _worker([ok])
    for _ in range(5):
        w._overlay_tick(ctx)
    assert ok.pushes == [3]                      # once; the page then has v3
    assert w._overlay_json[0] == 3


def test_failing_or_resetting_page_is_not_re_sent_every_tick():
    bad, resetting = Page(fail=True), Page(keeps_resetting=True)
    w, ctx = _worker([bad, resetting])
    for _ in range(10):
        w._overlay_tick(ctx)
    assert resetting.pushes == [3]               # throttled despite resets
    assert w._overlay_push_log[id(bad)][2] is False
    # After the back-off it is retried.
    v, t, okf = w._overlay_push_log[id(resetting)]
    w._overlay_push_log[id(resetting)] = (v, t - 31, okf)
    w._overlay_tick(ctx)
    assert resetting.pushes == [3, 3]


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
