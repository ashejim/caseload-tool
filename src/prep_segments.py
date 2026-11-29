"""OA prep segments per course — where a student stands on the way to passing
an objective assessment, from their pre-assessment and OA history. Drives the
"Prep Segment" caseload column, success-path gates and the approval review.

The C949 rules follow the C949 prep plan (D:\\C949\\data_analysis\\reports\\
c949_prep_plan_20261115.md): readiness is set by the FIRST pre-assessment
sitting (retakes repeat the same items), and after an OA fail the distance to
the cut sorts the next attempt. Courses without rules get no segment.

Pure logic, no I/O.
"""
from __future__ import annotations

from typing import Optional

# Per-course rules. `bands`: (minimum first pre-A %, segment), highest first.
COURSE_RULES = {
    "C949": {
        "cut": 74,                      # OA + pre-A cut score (the data's own
                                        # cut wins when present)
        "near_within": 7,               # OA fail within 7 of the cut = near
        "bands": [(80, "1A"), (74, "1B"), (67, "2A"), (60, "2B"), (0, "2C")],
        "unverified_at": 86,            # 86+ with no OA booked after 15 days
        "unverified_days": 15,
        # Pre-A topics that best predict passing (finding 1 / 17).
        "key_topics": {"recursion": "20700229", "big_o": "35400256"},
    },
}

# Short guidance per segment (CI-facing; from the prep plan).
GUIDANCE = {
    "No pre-A yet": "Ask them to take the pre-assessment once, closed-book — "
                    "the first sitting is the real measure.",
    "Pre-A taken (score unknown)": "Import their pre-assessment report "
                                   "(l360assess) to place them.",
    "1A": "Ready: schedule the OA within ~2 weeks after a quick recursion + "
          "Big-O check; don't send them to the full learning resource.",
    "1A unverified": "86+ but no OA after 15+ days — treat the score as "
                     "unverified: short timed recursion + Big-O check before "
                     "approval.",
    "1B": "Close: Module 1 + vocabulary + reading-list sections for weak "
          "topics (missed × exam weight), then a check before scheduling.",
    "2A": "Near miss: targeted Module 1 + vocabulary + weak-topic reading, "
          "short cycle, then a fresh readiness check (not a pre-A retake).",
    "2B": "Full focused study: Module 1 lesson + practice set, vocabulary, "
          "reading-list sections for flagged topics; readiness check after.",
    "2C": "Start with prerequisite gaps (vocabulary, basic data structures), "
          "then Module 1; CI check-ins at each milestone. Don't approve the "
          "OA until a readiness check is cleared.",
    "OA fail near": "Within 7 of the cut: targeted review of exam-weighted "
                      "gaps, retake reasonably soon (no broad study).",
    "OA fail far": "8+ below the cut: hold the retake; focused study and a "
                     "readiness check first.",
    "OA fail (score unknown)": "Import their assessment data (l360assess / "
                               "course watch) to see how far below the cut "
                               "they were.",
    "Heading to 4th": "3 fails — the last routine attempt: one-to-one session "
                      "on recursion + Big-O and the weakest competency; clear "
                      "a readiness check before approval.",
    "Attempt 4 fail": "Needs special permission for attempts 5–6 — individual "
                      "plan; escalate and document what was tried.",
    "Passed": "Passed the OA.",
}


def rules_for(course: str) -> Optional[dict]:
    return COURSE_RULES.get(str(course or "").strip().upper())


def segment(course: str, a: Optional[dict], *,
            days_since_first_pre: Optional[int] = None) -> str:
    """The prep segment for one student's assessment summary ``a``
    (src/assess_summary) in ``course``; "" when the course has no rules or
    there's no data at all."""
    rules = rules_for(course)
    if not rules or not a:
        return ""
    oa = a.get("oa") or {}
    pre = a.get("pre") or {}
    cut = a.get("cut") or rules["cut"]
    if oa.get("passed"):
        return "Passed"
    sits = [t for t in oa.get("sittings") or [] if not t.get("passed")]
    fails = max(len(sits), int(oa.get("used") or 0))
    if fails:
        if fails >= 4:
            return "Attempt 4 fail"
        if fails == 3:
            return "Heading to 4th"
        last = next((t["score"] for t in reversed(sits)
                     if t.get("score") is not None), None)
        if last is None:
            return "OA fail (score unknown)"
        return ("OA fail near" if last >= cut - rules["near_within"]
                else "OA fail far")
    first = pre.get("first") or {}
    if not pre.get("sittings"):
        return "No pre-A yet"
    p = first.get("pct")
    if p is None:
        return "Pre-A taken (score unknown)"
    if p >= rules["unverified_at"] and not (oa.get("next") or {}).get("scheduled") \
            and days_since_first_pre is not None \
            and days_since_first_pre > rules["unverified_days"]:
        return "1A unverified"
    for floor, seg in rules["bands"]:
        if p >= floor:
            return seg
    return rules["bands"][-1][1]
