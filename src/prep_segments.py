"""OA prep segments per course — where a student stands on the way to passing
an objective assessment, from their pre-assessment and OA history. Drives the
"Prep Segment" caseload column, success-path gates and the approval review.

C949 follows the success-path v2 spec (docs_private/C949_SUCCESS_PATH_V2_SPEC
.md, from the D:\\C949 analysis): the FIRST pre-assessment sitting is the only
pre-A signal (retakes repeat the same items); above the cut the pre-A stops
sorting readiness, so passers get a short fixed core + an unseen readiness
check (Form P); very high first scores (96+) are flagged to verify; after an
OA fail the distance to the cut sorts the next attempt, and a small first
retake gain predicts a stall.

Every threshold is a setting: COURSE_RULES holds the defaults and a course's
success path can override them with a ``params:`` block in scenarios.yaml
(``set_params``, called when the success paths load).

Pure logic, no I/O.
"""
from __future__ import annotations

from typing import Optional

# Per-course DEFAULTS (overridable via the success path's params: block).
COURSE_RULES = {
    "C949": {
        "cut": 74,                  # pre-A and OA pass mark (the data's own
                                    # cut wins when present)
        "prea_flag_at": 96,         # first pre-A ≥ → "Pre-A unverified (96+)"
        "prea_strong_at": 80,       # ≥ (and < flag) → "Strong"
        "prea_near_at": 67,         # 67–73 → "Near miss"
        "prea_focused_at": 60,      # 60–66 → "Focused"; below → "Foundations"
        "oa_near_within": 7,        # last OA within this of the cut = near
        "stall_gain": 8,            # attempt-2 minus attempt-1 below → stall
        "formp_bar": 80,            # Form P clearing score (PROVISIONAL)
        "live_appt_from_attempt": 2,  # live appointment before this attempt+
        "prea_nudge_after_days": 21,  # welcome → "take the pre-A" nudge
        "show_rate_from": 67,       # quote the band pass rate at/above this
        # pass@1 by first-pre-A segment, quoted to students (internal 2026
        # roster analysis, observational; refresh as data grows).
        "band_rates": {"Pre-A unverified (96+)": 46, "Strong": 58,
                       "Passed (close)": 57, "Near miss": 46},
        # Pre-A topics that best predict passing (readiness block).
        "key_topics": {"recursion": "20700229", "big_o": "35400256"},
        # 2nd-attempt plan tiers from the OA1 coaching report + score
        # (D:/C949 handoff 2026-12-14; PROVISIONAL — re-evaluate with data).
        #   A close miss: OA1 >= tier_a_min_score AND <= tier_a_max_below
        #     competencies below Competent AND <= tier_a_max_topics topics.
        #   C far miss: OA1 <= tier_c_max_score, OR every competency below
        #     AND >= tier_c_min_topics topics.   B: everything else.
        #   Raise one tier on a flag: first pre-A >= tier_flag_prea_at yet
        #   OA1 failed; pre-A passed only after retakes.
        "tier_a_min_score": 65, "tier_a_max_below": 2, "tier_a_max_topics": 4,
        "tier_c_max_score": 59, "tier_c_min_topics": 7,
        "tier_flag_prea_at": 96,
    },
}

_PARAMS: dict = {}          # course -> overrides from the success path


def set_params(course: str, params: Optional[dict]) -> None:
    """Install a course's ``params:`` overrides (None / {} clears them)."""
    c = str(course or "").strip().upper()
    if params:
        _PARAMS[c] = dict(params)
    else:
        _PARAMS.pop(c, None)


def rules_for(course: str) -> Optional[dict]:
    """The course's rules: defaults merged with its success-path params."""
    c = str(course or "").strip().upper()
    base = COURSE_RULES.get(c)
    if not base:
        return None
    over = _PARAMS.get(c) or {}
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = {**out[k], **v}
        elif v is not None and v != "":
            out[k] = v
    return out


def _num(v) -> Optional[float]:
    try:
        return float(str(v).strip()) if str(v).strip() != "" else None
    except (TypeError, ValueError):
        return None


def _yes(v) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes", "y", "x", "✓")


def _oa_state(a: dict) -> tuple:
    """(fails, scored failed sittings) from an assessment summary."""
    oa = a.get("oa") or {}
    sits = [t for t in oa.get("sittings") or [] if not t.get("passed")]
    return max(len(sits), int(oa.get("used") or 0)), sits


def oa_stage(a: Optional[dict]):
    """0 = no OA result yet, N = N failed attempts so far, 9 = passed; ''
    without assessment data. Lets a success path skip a stage once it's
    behind the student (e.g. the pre-A follow-up for someone who went
    straight to the OA)."""
    if not a:
        return ""
    if (a.get("oa") or {}).get("passed"):
        return 9
    return _oa_state(a)[0]


def retake_gain(a: Optional[dict]) -> Optional[int]:
    """OA attempt-2 score minus attempt-1 score (None until two scored
    attempts)."""
    _f, sits = _oa_state(a or {})
    sc = [t["score"] for t in sits if t.get("score") is not None]
    return int(round(sc[1] - sc[0])) if len(sc) >= 2 else None


def segment(course: str, a: Optional[dict], *,
            days_since_first_pre: Optional[int] = None) -> str:
    """The prep segment for one student's assessment summary ``a``
    (src/assess_summary) in ``course``; "" when the course has no rules or
    there's no data at all. ``days_since_first_pre`` is accepted for callers
    of the v1 API (v2 has no time-based segment)."""
    r = rules_for(course)
    if not r or not a:
        return ""
    oa = a.get("oa") or {}
    pre = a.get("pre") or {}
    cut = a.get("cut") or r["cut"]
    if oa.get("passed"):
        return "Passed"
    fails, sits = _oa_state(a)
    if fails:
        if fails >= 4:
            return "Attempt 4 fail"
        if fails == 3:
            return "OA fail #3"
        g = retake_gain(a)
        if fails == 2 and g is not None and g < r["stall_gain"]:
            return "Stall risk"
        last = next((t["score"] for t in reversed(sits)
                     if t.get("score") is not None), None)
        if last is None:
            return "Import data"
        side = "near" if last >= cut - r["oa_near_within"] else "far"
        return f"OA fail #{fails} {side}"
    if not pre.get("sittings"):
        return "New (no pre-A)"
    p = (pre.get("first") or {}).get("pct")
    if p is None:
        return "Import data"
    if p >= r["prea_flag_at"]:
        return "Pre-A unverified (96+)"
    if p >= r["prea_strong_at"]:
        return "Strong"
    if p >= cut:
        return "Passed (close)"
    if p >= r["prea_near_at"]:
        return "Near miss"
    if p >= r["prea_focused_at"]:
        return "Focused"
    return "Foundations"


SEGMENTS = ["New (no pre-A)", "Pre-A unverified (96+)", "Strong",
            "Passed (close)", "Near miss", "Focused", "Foundations",
            "OA fail #1 near", "OA fail #1 far", "OA fail #2 near",
            "OA fail #2 far", "Stall risk", "OA fail #3", "Attempt 4 fail",
            "Passed", "Import data"]
PREA_PASS_SEGMENTS = ("Pre-A unverified (96+)", "Strong", "Passed (close)")

# Short CI-facing guidance per segment; {placeholders} come from the rules.
_GUIDANCE = {
    "New (no pre-A)": "Work through the study guide first, then take the "
                      "pre-assessment once, closed-book — the first sitting is "
                      "the real measure.",
    "Pre-A unverified (96+)": "Scores this high often don't carry over to the "
                              "OA: confirm with Form P (≥ {formp_bar}) plus a "
                              "short recursion/Big-O conversation. Keep it "
                              "neutral — a check, not an accusation.",
    "Strong": "Above the cut the pre-A stops sorting readiness: core practice "
              "sets, then Form P (≥ {formp_bar}) before scheduling.",
    "Passed (close)": "Core practice sets + Form P (≥ {formp_bar}) before "
                      "scheduling.",
    "Near miss": "Study plan (missed × weight) + practice Forms — no pre-A "
                 "retakes. Hold approval until the practice-Forms check is "
                 "cleared.",
    "Focused": "Full focused study plan; hold approval until a readiness check "
               "is cleared.",
    "Foundations": "Prerequisite gaps first, then the study guide; CI "
                   "check-ins; hold approval.",
    "OA fail near": "Within {oa_near_within} of the cut: targeted review by "
                    "competency weight × gap (not the coaching report's "
                    "per-section list); live appointment before the next "
                    "attempt.",
    "OA fail far": "{far}+ below the cut: hold the retake; focused plan, live "
                   "appointment, practice-Forms / Form P check first.",
    "Stall risk": "Second attempt gained under {stall_gain} points (stallers "
                  "gain ~+3, eventual passers ~+10): one-to-one now — don't "
                  "wait for a third fail; CC the PM.",
    "OA fail #3": "3 fails — the last routine attempt: one-to-one + Form P + "
                  "practice Forms, live appointment.",
    "Attempt 4 fail": "Needs special permission for attempts 5–6 — individual "
                      "plan; escalate and document what was tried.",
    "Import data": "Import their assessment data (l360assess / course watch) "
                   "to place them.",
    "Passed": "Passed the OA.",
}


def guidance(course: str, seg: str) -> str:
    r = rules_for(course)
    if not r or not seg:
        return ""
    key = seg
    if seg.startswith("OA fail #") and seg[-4:] in ("near", " far"):
        key = "OA fail near" if seg.endswith("near") else "OA fail far"
    t = _GUIDANCE.get(key, "")
    return t.format(**{**r, "far": r["oa_near_within"] + 1}) if t else ""


# Kept for callers that list the guided segments.
GUIDANCE = {s: s for s in SEGMENTS}


def approval_pending(a: Optional[dict]) -> bool:
    """True when an OA attempt is waiting on approval (assess_summary sets
    oa.approval to the request status)."""
    return bool(((a or {}).get("oa") or {}).get("approval"))


def approval_suggestion(course: str, a: Optional[dict], *,
                        days_since_first_pre: Optional[int] = None,
                        fields: Optional[dict] = None) -> tuple:
    """(verdict, reason) for an OA approval request: "Approve", "Check
    first", "Hold", "Escalate" or "Import data" — a suggestion for the CI,
    not a rule. Reads the success-path fields when given: formp_score (vs
    formp_bar), practice_check, live_appt_date (needed before attempt ≥
    live_appt_from_attempt) and readiness_cleared (the CI's final call).
    ("", "") for courses without rules, a passed / unplaced student, or one
    with no OA fail yet — the FIRST attempt needs no approval."""
    r = rules_for(course)
    seg = segment(course, a)
    if not r or not seg or seg == "Passed":
        return ("", "")
    f = fields or {}
    bar = r["formp_bar"]
    formp = _num(f.get("formp_score"))
    formp_ok = formp is not None and formp >= bar
    cleared, practice = _yes(f.get("readiness_cleared")), _yes(f.get("practice_check"))
    fails, _s = _oa_state(a or {})
    if not fails and seg != "Import data":
        return ("", "")
    need_live = (fails > 0 and fails + 1 >= int(r["live_appt_from_attempt"])
                 and not str(f.get("live_appt_date") or "").strip())
    fp = f"Form P {formp:g}" if formp is not None else ""
    if seg == "Attempt 4 fail":
        return ("Escalate", "attempts 5–6 need special permission")
    if seg == "Import data":
        return ("Import data", "score not imported yet")
    if need_live:
        return ("Hold", f"live appointment needed before attempt {fails + 1}")
    if cleared:
        return ("Approve", "readiness cleared" + (f" ({fp})" if fp else ""))
    if seg == "New (no pre-A)":
        return ("Hold", "work through the study guide first")
    if seg == "Pre-A unverified (96+)":
        if formp_ok:
            return ("Check first", f"{fp} ≥ {bar} — have the short "
                    "recursion/Big-O conversation")
        return ("Check first", f"verify the 96+ pre-A: Form P ≥ {bar} + a short "
                "recursion/Big-O conversation")
    if seg in ("Strong", "Passed (close)"):
        if formp_ok:
            return ("Approve", f"{fp} ≥ {bar}")
        return ("Check first", ("core practice sets + " if seg == "Passed (close)"
                                else "") + f"Form P ≥ {bar}")
    if seg == "Near miss":
        if practice:
            return ("Approve", "practice-Forms check cleared")
        return ("Hold", "until the practice-Forms check is cleared")
    if seg == "Focused":
        return ("Hold", "focused study first; readiness check before approval")
    if seg == "Foundations":
        return ("Hold", "prerequisite gaps first; check-ins")
    if seg == "OA fail #3":
        if formp_ok and practice:
            return ("Approve", f"{fp} ≥ {bar} and practice Forms cleared")
        return ("Check first", "one-to-one + Form P + practice Forms")
    if seg.startswith("OA fail #") and seg.endswith("near"):
        return ("Check first", f"last OA within {r['oa_near_within']} of the cut "
                "— targeted review, then approve")
    if seg.startswith("OA fail #"):
        return ("Hold", f"last OA {r['oa_near_within'] + 1}+ below the cut — "
                "focused plan + practice-Forms / Form P check first")
    if seg == "Stall risk":
        return ("Hold", "small retake gain — one-to-one now")
    return ("", "")


_APPROVAL_LEVEL = {"Approve": "ok", "Check first": "mid", "Hold": "bad",
                   "Escalate": "bad", "Import data": "note"}

# Display level per segment (ok / mid / bad / "") for the readiness block.
_LEVEL = {"Passed": "ok", "Strong": "ok", "Pre-A unverified (96+)": "mid",
          "Passed (close)": "mid", "Near miss": "mid", "Focused": "bad",
          "Foundations": "bad", "OA fail #1 near": "mid", "OA fail #2 near": "mid",
          "OA fail #1 far": "bad", "OA fail #2 far": "bad", "Stall risk": "bad",
          "OA fail #3": "bad", "Attempt 4 fail": "bad"}


def rate_line(course: str, a: Optional[dict]) -> str:
    """The student-facing pass-rate sentence for follow-up emails (the
    {{prea_rate_line}} variable): only before any OA, for a band with a rate,
    and when the first pre-A is at/above show_rate_from. '' otherwise —
    lower scorers get encouraging framing without a number."""
    r = rules_for(course)
    seg = segment(course, a)
    if not r or not a or seg.startswith(("OA", "Stall", "Attempt")):
        return ""
    p = (((a.get("pre") or {}).get("first")) or {}).get("pct")
    rate = (r.get("band_rates") or {}).get(seg)
    if p is None or rate is None or p < r["show_rate_from"]:
        return ""
    n = int(round(float(rate) / 10))
    return ("Students who scored in your range on their first pre-assessment "
            f"passed the exam on their first try about {n} in 10 times. The "
            "readiness check is how we make sure you're on the right side of "
            "that.")


TIER_NAMES = {"A": "close miss — polish", "B": "middle — structured revision",
              "C": "far miss — rebuild"}
_TIER_LEVEL = {"A": "mid", "B": "bad", "C": "bad"}


def oa2_tier(course: str, a: Optional[dict]) -> tuple:
    """(tier, reasons) for a student preparing their 2nd OA attempt (exactly
    one failed OA, no pass) — 'A' / 'B' / 'C' from the OA1 coaching report
    (competencies below Competent, suggested topics) and score, raised one
    tier by a flag. ('', []) otherwise / for courses without rules."""
    r = rules_for(course)
    if not r or not a or "tier_a_min_score" not in r:
        return "", []
    oa = a.get("oa") or {}
    if oa.get("passed"):
        return "", []
    sits = [t for t in (a.get("attempts") or oa.get("sittings") or [])
            if not t.get("passed")]
    if len(sits) != 1 or (oa.get("used") or len(sits)) != 1:
        return "", []
    t1 = sits[0]
    score = t1.get("score")
    if score is None:
        # Known only from the roster (no imported result): no tier — the
        # plan would quote a blank score and the worksheet has no report.
        return "", ["no OA1 score yet — refresh the assessment record "
                    "(↻ in the Assessments box)"]
    comps = t1.get("comps") or []
    below = sum(1 for c in comps
                if str(c.get("rating") or "") not in ("Competent", "Exemplary"))
    n_topics = len(t1.get("topics") or [])
    why = []
    if score is not None:
        why.append(f"OA1 {score}")
    if comps:
        why.append(f"{below} of {len(comps)} competencies below Competent")
        why.append(f"{n_topics} suggested topic(s)")
    else:
        why.append("no OA1 coaching report yet")
    if (score is not None and score <= r["tier_c_max_score"]) or (
            comps and below == len(comps) and n_topics >= r["tier_c_min_topics"]):
        tier = "C"
    elif (score is not None and score >= r["tier_a_min_score"] and comps
          and below <= r["tier_a_max_below"]
          and n_topics <= r["tier_a_max_topics"]):
        tier = "A"
    else:
        tier = "B"
    pre = a.get("pre") or {}
    flags = []
    fp = (pre.get("first") or {}).get("pct")
    if fp is not None and fp >= r["tier_flag_prea_at"]:
        flags.append(f"first pre-A {fp}% yet OA1 failed")
    if pre.get("retake_pass"):
        flags.append("pre-A passed only after retakes")
    if flags and tier != "C":
        raised = {"A": "B", "B": "C"}[tier]
        why.append(f"raised {tier}→{raised}: " + "; ".join(flags))
        tier = raised
    elif flags:
        why.append("flag: " + "; ".join(flags))
    return tier, why


def readiness_lines(course: str, a: Optional[dict], topics: Optional[dict] = None,
                    *, days_since_first_pre: Optional[int] = None,
                    fields: Optional[dict] = None) -> list:
    """The best readiness evidence for one student, as [(text, level)] for the
    Assessments box (level: ok / mid / bad / "" / "note"). The FIRST pre-A
    sitting sorts readiness below the cut but not above it; retake passes
    predict nothing; once there are OA attempts the OA score outweighs the
    pre-A. [] for courses without rules."""
    rules = rules_for(course)
    if not rules or not a:
        return []
    cut = a.get("cut") or rules["cut"]
    seg = segment(course, a)
    out = []
    if approval_pending(a):
        v, why = approval_suggestion(course, a, fields=fields)
        out.append(("OA approval requested" + (f" — suggestion: {v} ({why})"
                                               if v else ""),
                    _APPROVAL_LEVEL.get(v, "mid")))
    tier, tier_why = oa2_tier(course, a)
    if tier:
        out.append((f"2nd-attempt plan: Tier {tier} ({TIER_NAMES[tier]}) — "
                     + "; ".join(tier_why), _TIER_LEVEL[tier]))
    elif tier_why:
        out.append(("2nd-attempt plan: no tier yet — " + "; ".join(tier_why),
                    "mid"))
    if seg:
        out.append((f"Readiness: {seg}", _LEVEL.get(seg, "")))
        g = guidance(course, seg)
        if g:
            out.append((g, "note"))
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
        if p is not None and p >= rules["prea_flag_at"] and last < cut:
            inflated = True
            line += (f"; first pre-A {p}% vs OA "
                     f"{'/'.join(str(t['score']) for t in scored)} — the pre-A "
                     "looks inflated for this student")
        out.append((line, "mid" if d >= -rules["oa_near_within"] else "bad"))
        gain = retake_gain(a)
        if gain is not None:
            out.append((f"Retake gain {gain:+d} (eventual passers gain ~+10; "
                        f"under +{rules['stall_gain']} predicts a stall)",
                        "bad" if gain < rules["stall_gain"] else "ok"))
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
        elif p >= rules["prea_flag_at"]:
            out.append((f"First pre-A {p}%{when} — very high first scores often "
                        "don't reflect a closed-book sitting; verify with Form P",
                        "mid"))
        else:
            out.append((f"First pre-A {p}%{when} — above the cut the pre-A stops "
                        "sorting readiness; the readiness check (Form P) decides",
                        "mid" if p < rules["prea_strong_at"] else "ok"))
        if pre.get("retake_pass"):
            out.append(("Passed the pre-A only on a retake — retake passes "
                        "repeat the same items and don't predict the OA", "bad"))
    f = fields or {}
    if _num(f.get("formp_score")) is not None:
        fs = _num(f["formp_score"])
        out.append((f"Form P {fs:g}" + (f" on {f['formp_date']}"
                                        if f.get("formp_date") else "")
                    + f" (bar {rules['formp_bar']}, provisional)",
                    "ok" if fs >= rules["formp_bar"] else "bad"))
    kt = rules.get("key_topics") or {}
    topics = topics or {}
    r, b = topics.get(kt.get("recursion", "-")), topics.get(kt.get("big_o", "-"))
    if r is not None or b is not None:
        parts = [f"recursion {r}%" if r is not None else "",
                 f"Big-O {b}%" if b is not None else ""]
        weak = min(x for x in (r, b) if x is not None) < cut
        txt = ("First pre-A sitting: " + " · ".join(x for x in parts if x))
        if inflated:
            out.append((txt + " — same pre-A, treat with caution", "note"))
        else:
            out.append((txt, "bad" if weak else "note"))
    return out
