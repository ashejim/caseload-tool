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


# Suggested answer to an OA approval request, per segment (from GUIDANCE /
# the prep plan). A suggestion for the CI, not a rule: "Approve", "Check
# first" (close — clear a short readiness check, then approve), "Hold" (study
# first), "Escalate" (attempts 5–6 need special permission) or "Import data".
APPROVAL = {
    "1A": ("Approve", "strong first pre-A"),
    "OA fail near": ("Approve", "last OA within 7 of the cut — retake soon"),
    "1A unverified": ("Check first", "high pre-A not yet confirmed — timed "
                      "recursion + Big-O check"),
    "1B": ("Check first", "passed the first pre-A narrowly"),
    "2A": ("Check first", "near miss on the first pre-A"),
    "Heading to 4th": ("Check first", "last routine attempt — one-to-one + "
                       "readiness check"),
    "2B": ("Hold", "first pre-A well below the cut — focused study first"),
    "2C": ("Hold", "prerequisite gaps — don't approve until a readiness "
           "check is cleared"),
    "OA fail far": ("Hold", "last OA 8+ below the cut — study first"),
    "No pre-A yet": ("Hold", "no pre-assessment yet — take it first"),
    "Attempt 4 fail": ("Escalate", "attempts 5–6 need special permission"),
    "Pre-A taken (score unknown)": ("Import data", "pre-A report not imported"),
    "OA fail (score unknown)": ("Import data", "OA score not imported"),
}


def approval_pending(a: Optional[dict]) -> bool:
    """True when an OA attempt is waiting on approval (assess_summary sets
    oa.approval to the request status)."""
    return bool(((a or {}).get("oa") or {}).get("approval"))


def approval_suggestion(course: str, a: Optional[dict], *,
                        days_since_first_pre: Optional[int] = None) -> tuple:
    """(verdict, reason) for an OA approval request — see APPROVAL. ("", "")
    for courses without rules or a passed / unplaced student."""
    seg = segment(course, a, days_since_first_pre=days_since_first_pre)
    return APPROVAL.get(seg, ("", ""))


_APPROVAL_LEVEL = {"Approve": "ok", "Check first": "mid", "Hold": "bad",
                   "Escalate": "bad", "Import data": "note"}


# Display level per segment (ok / mid / bad / "") for the readiness block.
_LEVEL = {"Passed": "ok", "1A": "ok", "1A unverified": "mid", "1B": "mid",
          "2A": "mid", "2B": "bad", "2C": "bad", "OA fail near": "mid",
          "OA fail far": "bad", "Heading to 4th": "bad", "Attempt 4 fail": "bad"}


def readiness_lines(course: str, a: Optional[dict], topics: Optional[dict] = None,
                    *, days_since_first_pre: Optional[int] = None) -> list:
    """The best readiness evidence for one student, as [(text, level)] for the
    Assessments box (level: ok / mid / bad / "" / "note"). Per the C949
    analysis: the FIRST pre-A sitting sorts readiness below the cut but not
    above it; retake passes predict nothing; once there are OA attempts the OA
    score outweighs the pre-A. [] for courses without rules."""
    rules = rules_for(course)
    if not rules or not a:
        return []
    cut = a.get("cut") or rules["cut"]
    seg = segment(course, a, days_since_first_pre=days_since_first_pre)
    out = []
    if approval_pending(a):
        v, why = APPROVAL.get(seg, ("", ""))
        out.append(("OA approval requested" + (f" — suggestion: {v} ({why})"
                                               if v else ""),
                    _APPROVAL_LEVEL.get(v, "mid")))
    if seg:
        out.append((f"Readiness: {seg}", _LEVEL.get(seg, "")))
        if GUIDANCE.get(seg):
            out.append((GUIDANCE[seg], "note"))
    pre = a.get("pre") or {}
    oa = a.get("oa") or {}
    first = pre.get("first") or {}
    p = first.get("pct")
    scored = [t for t in oa.get("sittings") or [] if t.get("score") is not None]
    inflated = False
    if scored and not oa.get("passed"):
        last = scored[-1]["score"]
        d = last - cut
        line = (f"OA evidence outweighs the pre-A: last OA {last} "
                f"({abs(d)} {'above' if d >= 0 else 'below'} the cut of {cut})")
        if p is not None and p >= rules["unverified_at"] and last < cut:
            inflated = True
            line += (f"; first pre-A {p}% vs OA "
                     f"{'/'.join(str(t['score']) for t in scored)} — the pre-A "
                     "looks inflated for this student")
        out.append((line, "mid" if d >= -rules["near_within"] else "bad"))
        # Better evidence after an OA: the latest coaching report.
        att = [t for t in a.get("attempts") or [] if t.get("comps")]
        if att:
            rank = {"unsat": 1, "appro": 2, "compe": 3, "exemp": 4}
            w = min(att[-1]["comps"], key=lambda x: (
                x["pct"] if x.get("pct") is not None
                else 25 * rank.get(str(x.get("rating") or "")[:5].lower(), 0)))
            val = (f"{w['pct']}%" if w.get("pct") is not None
                   else str(w.get("rating") or ""))
            out.append((f"Weakest on the latest OA coaching report: "
                        f"{w.get('title') or w.get('num')} ({val})", "bad"))
    elif p is not None and not oa.get("passed"):
        when = f" on {first['date']}" if first.get("date") else ""
        if p < cut:
            out.append((f"First pre-A {p}%{when} — below the cut: the strongest "
                        "pre-A warning sign", "bad"))
        else:
            txt = (f"First pre-A {p}%{when} — above the cut the pre-A stops "
                   "sorting readiness; confirm with the recursion/Big-O check")
            if p >= 80 and days_since_first_pre is not None:
                txt += (f" · {days_since_first_pre} days since (test within "
                        f"~{rules['unverified_days']} days of a strong pre-A)")
            out.append((txt, "mid" if p < 80 else "ok"))
        if pre.get("retake_pass"):
            out.append(("Passed the pre-A only on a retake — retake passes "
                        "repeat the same items and don't predict the OA", "bad"))
    kt = rules.get("key_topics") or {}
    topics = topics or {}
    r, b = topics.get(kt.get("recursion", "-")), topics.get(kt.get("big_o", "-"))
    if r is not None or b is not None:
        parts = [f"recursion {r}%" if r is not None else "",
                 f"Big-O {b}%" if b is not None else ""]
        weak = min(x for x in (r, b) if x is not None) < cut
        txt = ("First pre-A sitting: " + " · ".join(x for x in parts if x)
               + " (the topics that best predict passing)")
        if inflated:
            out.append((txt + " — same pre-A, treat with caution", "note"))
        else:
            out.append((txt, "bad" if weak else "ok"))
    return out
