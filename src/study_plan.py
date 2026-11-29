"""Per-student "what to study" from the FIRST pre-assessment sitting, using a
course's local study map (scripts/build_study_map.py →
<user config>/study_maps/<COURSE>.json).

Method (the C949 project's post-pre-A plan): group the missed questions by
topic; per group, the concepts, the main zyBook section of each question,
practice problems and estimated minutes; order by EFFORT first (recall →
recognise/trace → analysis), then by PAYOFF per minute, where payoff is the
question's measured OA gap (how much better first-OA passers did on it).

Names concepts and reading sections only — never pre-A items or answers.
Pure logic + a cached file read; no DB access.
"""
from __future__ import annotations

import json
from typing import Optional

_cache: dict = {}
_STEP = {"L": 1, "M": 2, "H": 3}


def _path(course: str):
    from src.config import USER_CONFIG_DIR
    return USER_CONFIG_DIR / "study_maps" / f"{str(course or '').upper()}.json"


def load_map(course: str) -> Optional[dict]:
    """The course's study map ({code: {...}}), or None when there is none."""
    p = _path(course)
    try:
        mt = p.stat().st_mtime
    except OSError:
        return None
    hit = _cache.get(p)
    if hit and hit[0] == mt:
        return hit[1]
    try:
        qs = (json.loads(p.read_text(encoding="utf-8")) or {}).get("questions") or {}
    except (OSError, ValueError):
        qs = {}
    _cache[p] = (mt, qs or None)
    return qs or None


def _entry(qmap: dict, code: str) -> Optional[dict]:
    """Map an item code (e.g. '4048.4.4-01.15x.A.V1') to its question group."""
    if code in qmap:
        return qmap[code]
    for g, v in qmap.items():
        if str(code).startswith(g):
            return v
    return None


def plan(course: str, missed_codes, qmap: Optional[dict] = None) -> list:
    """Ordered study actions for the missed item codes of a first pre-A
    sitting: [{topic, concepts, questions, minutes, payoff, effort, reading:
    [{label, url}], practice}]. [] without a study map or misses."""
    qmap = qmap if qmap is not None else load_map(course)
    if not qmap:
        return []
    groups: dict = {}
    seen = set()
    for code in missed_codes or []:
        e = _entry(qmap, code)
        if not e or e["q"] in seen:
            continue
        seen.add(e["q"])
        g = groups.setdefault(e["topic"] or "Other", {
            "topic": e["topic"] or "Other", "concepts": [], "questions": [],
            "minutes": 0, "payoff": 0.0, "effort": "L", "reading": [],
            "practice": []})
        if e["concept"] and e["concept"] not in g["concepts"]:
            g["concepts"].append(e["concept"])
        g["questions"].append(e["q"])
        g["minutes"] += int(e.get("minutes") or 10)
        g["payoff"] += max(1.0, float(e.get("gap") or 0) or 8.0)
        if _STEP.get(e.get("effort"), 1) > _STEP.get(g["effort"], 1):
            g["effort"] = e["effort"]
        for r in (e.get("reading") or [])[:1]:          # the main section only
            if r["label"] not in {x["label"] for x in g["reading"]}:
                g["reading"].append(r)
        if e.get("practice") and e["practice"] not in g["practice"]:
            g["practice"].append(e["practice"])
    acts = list(groups.values())
    acts.sort(key=lambda g: (_STEP.get(g["effort"], 1),
                             -g["payoff"] / max(1, g["minutes"])))
    return acts


def focus_text(acts: list, n: int = 3) -> str:
    """'Recursion (base cases, recursive calls); Big-O (…)' — top n topics."""
    return "; ".join(
        f"{a['topic']} ({', '.join(a['concepts'][:3])})" if a["concepts"] else a["topic"]
        for a in acts[:n])


def reading_text(acts: list, n: int = 3) -> str:
    """'21.2 Recursive functions; 11.6 Big O notation' — top n topics' main
    zyBook sections (plain text: email variables are HTML-escaped)."""
    labels = []
    for a in acts[:n]:
        for r in a["reading"]:
            if r["label"] not in labels:
                labels.append(r["label"])
    return "; ".join(labels)
