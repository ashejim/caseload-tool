"""The viewer's 💬 Texts list: which students to scan in Mongoose, and the grid
rows built from the scan (one per student who has any texts, newest first).

Pure functions — the worker does the Mongoose reads (_mongoose_text_scan), the
launcher shows the rows. A row's ``_texts_src`` is the student's real caseload
/ cohort row, so selecting it shows the normal student view.
"""
from __future__ import annotations

from typing import Callable, Optional

from src.student_lookup import COURSE_CODE_RE

SOURCE_MINE = "Mine"
SOURCE_TEAM = "Team"
NEEDS_REPLY = "✉ Needs reply"
NEW_MARK = "●"


def _course(row: dict) -> str:
    raw = str(row.get("CourseCode") or row.get("Course Code")
              or row.get("_course") or "").strip().upper()
    m = COURSE_CODE_RE.match(raw)
    return m.group(1) if m else raw


def scan_targets(caseload_rows: list, cohort_rows: list,
                 term_for: Callable[[str, str], str]) -> tuple[list, dict]:
    """(students, src_by_key) for a text scan. ``students`` = [{key, term,
    course}] for the worker; ``src_by_key`` = {key: (row, source)}. Caseload
    students come first and win over the same student in the cohort.
    ``term_for(student_id, mobile)`` → the Mongoose search term (Contact id,
    else mobile) — cohort rows use their own Contact id."""
    students, src, seen_sids = [], {}, set()
    for rows, source in ((caseload_rows or [], SOURCE_MINE),
                         (cohort_rows or [], SOURCE_TEAM)):
        for r in rows:
            sid = str(r.get("StudentID") or r.get("Student ID") or "").strip()
            if sid and sid in seen_sids:
                continue
            term = (term_for(sid, str(r.get("MobilePhone") or ""))
                    if source == SOURCE_MINE else "")
            term = term or str(r.get("Contact id") or "").strip()
            if not term or term in src:
                continue
            if sid:
                seen_sids.add(sid)
            src[term] = (r, source)
            students.append({"key": term, "term": term, "course": _course(r)})
    return students, src


def ts_key(when: str) -> str:
    """A comparable key for a Mongoose timestamp whatever its format — 'T' or
    space, with/without fractional seconds, 'Z' or ±hh:mm (converted to UTC).
    Unparseable values compare as-is."""
    import re
    from datetime import datetime, timedelta
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})"
                 r"(?:\.(\d+))?)?\s*(Z|[+-]\d{2}:?\d{2})?", str(when or ""))
    if not m:
        return str(when or "")
    y, mo, d, h, mi, sec, frac, tz = m.groups()
    dt = datetime(int(y), int(mo), int(d), int(h), int(mi), int(sec or 0),
                  int((frac or "0")[:6].ljust(6, "0")))
    if tz and tz != "Z":
        sign = 1 if tz[0] == "+" else -1
        hh, mm = int(tz[1:3]), int(tz[-2:])
        dt -= sign * timedelta(hours=hh, minutes=mm)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")


def summarize(messages: list) -> dict:
    """{last_in, last_out, last} from a normalized thread (oldest → newest);
    last_in / last_out are the raw timestamps of the newest of each."""
    ins = [m for m in messages if str(m.get("direction", "")).startswith("in")]
    outs = [m for m in messages if not str(m.get("direction", "")).startswith("in")]
    newest = (lambda ms: max(ms, key=lambda m: ts_key(m["when"]))["when"]
              if ms else "")
    last = max(messages, key=lambda m: ts_key(m["when"])) if messages else None
    return {"last_in": newest(ins), "last_out": newest(outs), "last": last}


def needs_reply(messages: list) -> bool:
    """The student's newest text is newer than the newest outgoing one."""
    sm = summarize(messages)
    return bool(sm["last_in"]) and ts_key(sm["last_in"]) > ts_key(sm["last_out"])


def timestamp_formats(threads: dict) -> str:
    """Digits-masked timestamp formats by direction across the scan
    ('incoming 9999-99-99T99:99:99Z ×12; …') — diagnostics, no values."""
    import re
    from collections import Counter
    c: Counter = Counter()
    for th in (threads or {}).values():
        for m in th.get("messages") or []:
            d = "incoming" if str(m.get("direction", "")).startswith("in") \
                else (str(m.get("direction") or "?") or "?")
            c[(d, re.sub(r"\d", "9", str(m.get("when") or "")))] += 1
    return "; ".join(f"{d} {f or '(blank)'} ×{n}"
                     for (d, f), n in c.most_common(8))


def _short_ts(ts: str) -> str:
    """'2026-12-03T15:04:05.123Z' → '2026-12-03 15:04' (sortable as text)."""
    ts = str(ts or "").replace("T", " ")
    return ts[:16]


def build_rows(threads: dict, src_by_key: dict, seen: Optional[dict] = None,
               me: str = "") -> list:
    """Grid rows for the 💬 Texts view — one per student with any texts,
    newest activity first. Columns: Name, StudentID, CourseCode, CI, Source
    (Mine = my caseload, Team = course cohort), Reply (student wrote after
    the last outgoing text), New (an incoming text newer than the user last
    saw in the app), Last text, From, Preview."""
    seen = seen or {}
    out = []
    for key, th in (threads or {}).items():
        msgs = th.get("messages") or []
        if not msgs or key not in src_by_key:
            continue
        row, source = src_by_key[key]
        sm = summarize(msgs)
        last = sm["last"] or {}
        inbound = str(last.get("direction", "")).startswith("in")
        name = str(row.get("Name") or th.get("name") or "").strip()
        ci = (me or "me") if source == SOURCE_MINE else str(
            row.get("CourseMentor") or row.get("Assigned CI") or "").strip()
        preview = " ".join(str(last.get("text") or "").split())
        out.append({
            "Name": name,
            "StudentID": str(row.get("StudentID") or row.get("Student ID")
                             or "").strip(),
            "CourseCode": th.get("course") or _course(row),
            "CI": ci,
            "Source": source,
            "Reply": NEEDS_REPLY if needs_reply(msgs) else "",
            "New": NEW_MARK if sm["last_in"] and ts_key(sm["last_in"]) > ts_key(
                seen.get(key) or "") else "",
            "Last text": _short_ts(last.get("when")),
            "From": name if inbound else (last.get("staff") or "Staff"),
            "Preview": preview[:90] + ("…" if len(preview) > 90 else ""),
            "_texts_src": row,
            "_texts_key": key,
            "_last_in": sm["last_in"],
            "_last_ts": ts_key(last.get("when") or ""),
        })
    out.sort(key=lambda r: r["_last_ts"], reverse=True)
    return out


def _json_list(raw) -> list:
    import json
    try:
        v = json.loads(raw) if raw else []
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def should_notify(row: dict, mine: bool, team: str, courses: str) -> bool:
    """Does a new text on this Texts row match the notification settings?
    ``mine``: my caseload students. ``team``: "" none, "*" every CI, or a JSON
    list of CI names. ``courses``: JSON list of course codes ("" = all)."""
    allowed = {c.upper() for c in _json_list(courses)}
    if allowed and str(row.get("CourseCode") or "").upper() not in allowed:
        return False
    if row.get("Source") == SOURCE_MINE:
        return bool(mine)
    team = (team or "").strip()
    if not team:
        return False
    if team == "*":
        return True
    cis = {c.strip().lower() for c in _json_list(team)}
    return str(row.get("CI") or "").strip().lower() in cis
