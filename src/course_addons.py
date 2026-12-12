"""Course add-ons: course-specific programs an email action runs per student.

An add-on is declared in scenarios.yaml (top-level ``addons:``) and attached
to an action's email with ``addon: <name>``. Before each student's email the
app runs the add-on's command with a JSON request on stdin:

    {"addon", "course", "student": {student_id, name, first_name,
     preferred_name, course_code, student_email}, "params": {...},
     "previous": [{date, status, summary, record}, ...]}

and reads ONE JSON object from the last line of stdout:

    {"ok": true, "attachments": [paths], "variables": {name: value},
     "record": {...}, "summary": "..."}
    {"ok": false, "skip": "why"}   /   {"ok": false, "error": "..."}

``variables`` become {{name}} in the email; ``attachments`` are attached;
``record`` is stored (history.addon_sends) once the email goes out and comes
back as ``previous`` next time — e.g. which practice problems were sent.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

STUDENT_KEYS = ("student_id", "name", "full_name", "first_name", "preferred_name",
                "course_code", "student_email")


def python_exe() -> str:
    """The Python to run "{python}" add-ons with: the app's own interpreter,
    or (frozen build) the one on PATH."""
    if not getattr(sys, "frozen", False):
        return sys.executable
    return shutil.which("python") or shutil.which("py") or "python"


def build_request(spec, student_ctx: dict, previous: list) -> dict:
    stu = {k: str(student_ctx.get(k) or "") for k in STUDENT_KEYS}
    if not stu["name"]:
        stu["name"] = stu["full_name"]
    return {"addon": spec.name, "course": spec.course, "student": stu,
            "params": dict(spec.params or {}), "previous": list(previous or [])}


def parse_output(stdout: str, stderr: str = "", returncode: int = 0) -> dict:
    """The add-on's answer: the last stdout line that is a JSON object."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                res = json.loads(line)
            except ValueError:
                continue
            if isinstance(res, dict):
                return res
    tail = (stderr or "").strip().splitlines()
    return {"ok": False, "error": (tail[-1] if tail else
                                   f"no answer from the add-on (exit {returncode})")}


def run(spec, student_ctx: dict, previous: list) -> dict:
    """Run the add-on for one student (blocking — call it off the UI thread).
    Attachments that don't exist are dropped with an error."""
    cmd = [python_exe() if c == "{python}" else os.path.expandvars(c)
           for c in spec.command]
    req = build_request(spec, student_ctx, previous)
    try:
        r = subprocess.run(
            cmd, input=json.dumps(req), capture_output=True, text=True,
            encoding="utf-8", timeout=spec.timeout,
            cwd=str(Path(cmd[-1]).parent) if len(cmd) > 1 else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {spec.timeout}s"}
    except OSError as e:
        return {"ok": False, "error": f"couldn't run {cmd[0]}: {e}"}
    res = parse_output(r.stdout, r.stderr, r.returncode)
    if res.get("ok"):
        files = [str(a) for a in res.get("attachments") or []]
        missing = [f for f in files if not Path(f).is_file()]
        if missing:
            return {"ok": False, "error": "attachment not found: " + missing[0]}
        res["attachments"] = files
        res["variables"] = {str(k): str(v) for k, v in
                            (res.get("variables") or {}).items()}
    return res
