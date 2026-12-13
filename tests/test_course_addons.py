"""Course add-ons: the `addons:` block and `email.addon` in scenarios.yaml, the
runner (JSON in on stdin, last JSON line out, attachments checked), the
addon_sends history (what each student was sent, fed back as `previous`),
and the email hook — the add-on's variables reach the template, its files are
attached, and the send is recorded. Stand-ins + temp files only; Outlook is
never touched.

Run: python tests/test_course_addons.py
"""
import json
import os
import sys
import tempfile
import textwrap
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import _real_db_guard  # noqa: E402,F401

FAKE_ADDON = textwrap.dedent('''
    import json, sys
    from pathlib import Path
    req = json.loads(sys.stdin.read())
    print("some noise from LaTeX")
    sid = req["student"]["student_id"]
    if sid == "999":
        print(json.dumps({"ok": False, "skip": "no pre-A yet"}))
        sys.exit(0)
    out = Path(__file__).parent / f"packet_{sid}.pdf"
    out.write_text("pdf")
    prev = [i for p in req["previous"] for i in p["record"]["ids"]]
    print(json.dumps({"ok": True, "attachments": [str(out)],
                      "variables": {"alt_prea_link": req["params"]["link"],
                                    "seen": str(len(prev))},
                      "record": {"ids": ["p%d" % (len(prev) + 1)]},
                      "summary": "Form P + 1 problem"}))
''')


def _setup(tmp: Path):
    script = tmp / "fake_addon.py"
    script.write_text(FAKE_ADDON, encoding="utf-8")
    yml = tmp / "scenarios.yaml"
    yml.write_text(textwrap.dedent(f'''
        scenarios: {{}}
        addons:
          c949_alt_prea:
            title: C949 alt pre-A
            course: c949
            command: ["{{python}}", "{script.as_posix()}"]
            params: {{link: "https://forms.example/p", n: 40}}
            timeout: 60
          broken: {{title: no command}}
    '''), encoding="utf-8")
    return yml


def test_config_and_email_roundtrip():
    from src import scenarios as sc
    tmp = Path(tempfile.mkdtemp())
    addons = sc.load_addons(_setup(tmp))
    assert list(addons) == ["c949_alt_prea"]           # 'broken' has no command
    a = addons["c949_alt_prea"]
    assert a.course == "C949" and a.params["n"] == 40 and a.timeout == 60
    e = sc._email_from_dict({"subject": "x", "addon": "c949_alt_prea"})
    assert e.addon == "c949_alt_prea"
    assert sc._email_to_dict(e)["addon"] == "c949_alt_prea"
    assert "addon" not in sc._email_to_dict(sc._email_from_dict({"subject": "x"}))


def test_runner_reads_last_json_line_and_checks_files():
    from src import scenarios as sc, course_addons as ca
    tmp = Path(tempfile.mkdtemp())
    spec = sc.load_addons(_setup(tmp))["c949_alt_prea"]
    prev = [{"record": {"ids": ["p1"]}}]
    res = ca.run(spec, {"student_id": "12", "full_name": "Ann Lee"}, prev)
    assert res["ok"], res
    assert res["variables"] == {"alt_prea_link": "https://forms.example/p", "seen": "1"}
    assert Path(res["attachments"][0]).name == "packet_12.pdf"
    assert ca.run(spec, {"student_id": "999"}, [])["skip"] == "no pre-A yet"
    assert ca.parse_output("noise\n", "Traceback...\nValueError: bad", 1) == {
        "ok": False, "error": "ValueError: bad"}
    gone = ca.parse_output(json.dumps({"ok": True, "attachments": ["Z:/nope.pdf"]}))
    assert gone["ok"]                                   # parse only; run() checks


def test_addon_send_history():
    from src import history
    db = Path(tempfile.mkdtemp()) / "h.db"
    assert history.addon_sends_for("a", "012", db_path=db) == []
    history.record_addon_send("a", "c949", "012", "sent", {"ids": ["x1"]}, "s1",
                              db_path=db)
    history.record_addon_send("a", "C949", "12", "drafted", {"ids": ["x2"]},
                              db_path=db)
    got = history.addon_sends_for("a", "0012", db_path=db)
    assert [g["record"]["ids"] for g in got] == [["x1"], ["x2"]]
    assert [g["status"] for g in got] == ["sent", "drafted"]


def test_email_hook_attaches_fills_and_records():
    import tkinter as tk
    from scripts import launcher
    from src import history, outlook_email, scenarios as sc
    tmp = Path(tempfile.mkdtemp())
    yml = _setup(tmp)
    tpl_dir = tmp / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "alt.html").write_text(
        "<p>Hi {{first_name}}, take {{alt_prea_link}}</p>", encoding="utf-8")
    sent, recorded = [], []
    saved = (launcher.SCENARIOS_YAML, launcher.templates_dir,
             outlook_email.compose_email, outlook_email.get_user_info,
             history.addon_sends_for, history.record_addon_send)
    launcher.SCENARIOS_YAML = yml
    launcher.templates_dir = lambda: tpl_dir
    outlook_email.compose_email = lambda **k: sent.append(k)
    outlook_email.get_user_info = lambda: {"name": "Jim", "email": "j@x"}
    history.addon_sends_for = lambda name, sid: []
    history.record_addon_send = lambda *a, **k: recorded.append(a)
    root = tk.Tk()
    root.withdraw()
    try:
        app = object.__new__(launcher.App)
        app.root = root
        logs = []
        app._append_log = lambda msg, **k: logs.append(msg)
        app._resolve_inline_images = lambda body, imgs: {}
        cfg = sc.EmailConfig(subject="Your readiness check",
                             body_html_file="alt.html", addon="c949_alt_prea")
        ctx = {"student_id": "12", "full_name": "Ann Lee", "first_name": "Ann",
               "student_email": "ann@x", "course_code": "C949"}
        assert app._send_scenario_email(cfg, ctx, auto_send=True) is True
        assert "https://forms.example/p" in sent[0]["html_body"]
        assert [Path(a).name for a in sent[0]["attachments"]] == ["packet_12.pdf"]
        assert recorded[0][:4] == ("c949_alt_prea", "C949", "12", "sent")
        assert recorded[0][4] == {"ids": ["p1"]}
        # a skip sends nothing and records nothing
        sent.clear()
        ctx2 = dict(ctx, student_id="999")
        assert app._send_scenario_email(cfg, ctx2, auto_send=True) is False
        assert sent == [] and len(recorded) == 1
        assert any("skipped" in m and "no pre-A yet" in m for m in logs)
    finally:
        (launcher.SCENARIOS_YAML, launcher.templates_dir,
         outlook_email.compose_email, outlook_email.get_user_info,
         history.addon_sends_for, history.record_addon_send) = saved
        root.destroy()


def test_prepared_before_review_preview_shows_it_send_reuses_it():
    """The add-on runs BEFORE the email review: the preview renders its
    variables and lists its attachments, skipped students are left out, and
    the send reuses the prepared result (no second build)."""
    import tkinter as tk
    from scripts import launcher
    from src import history, outlook_email, scenarios as sc
    tmp = Path(tempfile.mkdtemp())
    tpl_dir = tmp / "templates"
    tpl_dir.mkdir()
    (tpl_dir / "alt.html").write_text("<p>{{alt_prea_intro}} {{alt_prea_link}}</p>",
                                      encoding="utf-8")
    pdf = tmp / "packet.pdf"
    pdf.write_text("pdf")
    runs, sent = [], []
    saved = (launcher.templates_dir, outlook_email.compose_email,
             outlook_email.get_user_info, history.record_addon_send)
    launcher.templates_dir = lambda: tpl_dir
    outlook_email.compose_email = lambda **k: sent.append(k)
    outlook_email.get_user_info = lambda: {"name": "Jim", "email": "j@x"}
    history.record_addon_send = lambda *a, **k: None
    root = tk.Tk()
    root.withdraw()
    try:
        app = object.__new__(launcher.App)
        app.root = root
        app._append_log = lambda msg, **k: None
        app._resolve_inline_images = lambda body, imgs: {}

        def fake_run(name, ctx, interactive=False):
            runs.append(ctx["student_id"])
            if ctx["student_id"] == "999":
                return None
            return {"ok": True, "attachments": [str(pdf)], "summary": "Form B1",
                    "variables": {"alt_prea_intro": "You scored 85%.",
                                  "alt_prea_link": "https://f/B1"},
                    "record": {"ids": ["x"]}}
        app._run_email_addon = fake_run
        app._ctx_from_csv_row = lambda r: {"student_id": r["StudentID"],
                                           "full_name": r["Name"],
                                           "student_email": "s@x"}
        scn = sc.ScenarioConfig(name="alt", hotkey="", close_tab_after=False, email=sc.EmailConfig(
            subject="Check", body_html_file="alt.html", addon="c949_alt_prea"))
        rows = [{"StudentID": "12", "Name": "Ann"}, {"StudentID": "999", "Name": "Bo"}]
        ready = app._prepare_addon_rows(scn, rows)
        assert [r["StudentID"] for r in ready] == ["12"] and "_addon_res" not in rows[0]
        prev = app._build_email_preview_data(scn, ready[0], {}, {"name": "Jim"})
        assert "You scored 85%." in prev["body_html"] and "https://f/B1" in prev["body_html"]
        assert prev["attachments"] == ["packet.pdf"] and prev["addon_summary"] == "Form B1"
        assert not prev["issues"]
        # re-entry (review 'back') doesn't run it again
        assert app._prepare_addon_rows(scn, ready) == ready and runs == ["12", "999"]
        # the send uses the prepared packet — no third run
        assert app._send_scenario_email(scn.email, {"student_id": "012",
                                                    "student_email": "s@x",
                                                    "full_name": "Ann"},
                                        auto_send=True) is True
        assert runs == ["12", "999"]
        assert [Path(a).name for a in sent[0]["attachments"]] == ["packet.pdf"]
        assert "You scored 85%." in sent[0]["html_body"]
    finally:
        (launcher.templates_dir, outlook_email.compose_email,
         outlook_email.get_user_info, history.record_addon_send) = saved
        root.destroy()


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"All {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
