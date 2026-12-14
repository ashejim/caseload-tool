"""Load scenario definitions from scenarios.yaml and run them against an
open note panel. Each scenario is one or more NoteData entries filed in
sequence, optionally followed by closing the Salesforce workspace tab.
"""
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml
from playwright.sync_api import Page

from typing import Callable, Optional

from src.config import SCENARIOS_YAML, NOTES_YAML
from src.note_form import NoteData, close_workspace_tab, fill_note

# Note-body limits when clipboard is appended (total, including body).
MAX_BODY_LINES = 200
MAX_BODY_CHARS = 25_000
TRIM_MARKER = "\n[trimmed]"


def combine_with_clipboard(body: str, clipboard: str) -> tuple[str, bool]:
    """Return (combined, was_trimmed). Caps the result at MAX_BODY_LINES
    and MAX_BODY_CHARS so a giant paste can't crash the rich-text editor
    or get rejected by Salesforce."""
    combined = body + ("\n" + clipboard if clipboard else "")
    trimmed = False
    lines = combined.splitlines()
    if len(lines) > MAX_BODY_LINES:
        combined = "\n".join(lines[:MAX_BODY_LINES])
        trimmed = True
    if len(combined) > MAX_BODY_CHARS:
        room = MAX_BODY_CHARS - len(TRIM_MARKER)
        combined = combined[:room]
        trimmed = True
    if trimmed:
        combined += TRIM_MARKER
    return combined, trimmed


@dataclass
class Prompt:
    """One at-fire-time input. The user is asked for a value when
    the scenario fires; the value is then bound to `{{var}}` in
    every email and note body / subject / to-field that references
    it. Generalizes the per-note `enter_additional_text` checkbox
    for cases where the same input should reach multiple destinations
    (e.g. a call summary that lands in both the email body and the
    Salesforce note).

    For batch scenarios, prompts are asked ONCE before the loop and
    the same value is applied to every student in the batch."""
    var: str
    label: str = ""
    multiline: bool = True
    prefill: str = ""


@dataclass
class EmailConfig:
    """Outlook email step config for a scenario.

    `inline_images` is a list of image filenames living in the user's
    templates directory. Each image's CID (referenced in the HTML body
    as `<img src="cid:NAME">`) is auto-derived from the filename stem
    — e.g. `signature.png` → CID `signature`.

    `to` is an optional override of the recipient address. If left
    empty, the email goes to `{{student_email}}` from the caseload
    row. Otherwise the string is rendered with the same variables as
    the subject/body — useful for test mode, e.g.
    `to: "test{{first_name}}{{last_name}}@wgu.edu"`.

    `signature_file` is the filename stem (no `.htm`) of one of the
    user's Outlook signatures, used for **auto-sent batch emails**
    only (the interactive Display() flow captures the signature via
    Outlook directly). If empty, the launcher falls back to the
    user's default new-mail signature; if none can be detected,
    auto-sent emails go without a signature."""
    subject: str = ""
    body_html_file: str = ""
    to: str = ""
    signature_file: str = ""
    inline_images: list[str] = field(default_factory=list)
    cc_pm: bool = True     # CC the Program Mentor — the default (PMs see all academic activity)
    # CC the student's ASSIGNED course instructor (ACI) — for course-cohort
    # actions, whose students belong to other CIs. The ACI's email comes from
    # the local directory (asked once per CI, Settings ▸ Manage ACI emails).
    cc_aci: bool = False
    # When True, the user is asked to pick which template (and confirm the
    # subject) at fire time, instead of always using `body_html_file`.
    # Lets one "send email" scenario cover many templates.
    pick_template: bool = False
    # Font of the SENT message. Empty family or size=0 means "use
    # Outlook's compose default" (no CSS injection). When both are
    # set, the rendered HTML body is wrapped in an inline-styled div
    # before going to Outlook.
    font_family: str = ""
    font_size: int = 0
    # Course add-on (top-level `addons:` name) run per student before the
    # email: it returns attachments + extra {{variables}} (see
    # src/course_addons.py). Empty = none.
    addon: str = ""


@dataclass
class TextConfig:
    """Mongoose ("Cadence") text-message step for a scenario.

    The body is a plain-text template with the same `{{vars}}` as email
    (first_name / preferred_name / course_code / ...). It's sent via the
    Mongoose compose driver in src/text_message.py.

    Texts are ALWAYS scheduled (Mongoose can't name/batch immediate texts).
    - `window_start_hour`..`window_end_hour` is the acceptable send window in
      the STUDENT's local tz. The text is scheduled ASAP inside it (>= now + a
      lead time), rolling to the window's start the next day if it's already too
      late today. e.g. 10..16 = "any time 10 AM-4 PM their time".
    - `inbox_label` overrides which Mongoose inbox to compose from. Empty =
      derive "<course> Inbox" from the student's course code.
    - `commit=False` stops at the confirm/schedule step for the user to review
      and click Send/Schedule themselves (mirrors a note's submit=False)."""
    body: str = ""
    body_file: str = ""        # optional template filename in the templates dir
    schedule: bool = True      # texts are always scheduled (Mongoose limitation)
    window_start_hour: int = 10   # earliest acceptable local hour (student tz)
    window_end_hour: int = 16     # latest acceptable local hour
    inbox_label: str = ""
    commit: bool = False


@dataclass
class BatchConfig:
    """Batch-mode config for a scenario. When present, find_first is
    ignored — the batch driver picks students by applying `filters`
    against the live Caseload rows.

    Each filter dict has keys: `column`, `op`, and (for most ops)
    `value`. See `src/caseload_filter.py` for the operator vocabulary
    and date/number value formats. Filters AND together."""
    filters: list[dict] = field(default_factory=list)
    preview: bool = True  # show review/confirm dialog before running
    # Where the students come from: "caseload" (my caseload, the default) or
    # "cohort" — my team's students in `courses` (the 👥 Course cohort view:
    # Learner360 team roster + assessment data), e.g. ["C949"].
    source: str = "caseload"
    courses: list[str] = field(default_factory=list)


@dataclass
class BranchConfig:
    """One conditional branch of a branched action. On fire, each target student
    is routed to the FIRST branch (top-to-bottom) whose `conditions` they match,
    and THAT branch's email/text/notes fire for them. A branch with no
    conditions matches everyone (a catch-all 'else' — put it last). `conditions`
    use the same filter shape + engine as BatchConfig.filters."""
    title: str = ""
    conditions: list[dict] = field(default_factory=list)
    email: Optional[EmailConfig] = None
    text: Optional[TextConfig] = None
    notes: list[NoteData] = field(default_factory=list)
    # Optional tab color (hex string) shown in the editor's branch strip. Purely
    # cosmetic — no effect on fire routing. Empty = default blue/gray scheme.
    color: str = ""
    # Success-path STAGES this branch's outreach also covers: when it fires,
    # the student's Due step(s) in these stages are marked done too (e.g. a
    # 'welcome — OA attempted' branch also completes the 'OA fail #N' step,
    # so the path doesn't recommend a second, overlapping email).
    completes_stages: list[str] = field(default_factory=list)


@dataclass
class ScenarioConfig:
    name: str
    hotkey: str
    close_tab_after: bool
    find_first: bool = False
    email: Optional[EmailConfig] = None
    text: Optional[TextConfig] = None
    batch: Optional[BatchConfig] = None
    prompts: list[Prompt] = field(default_factory=list)
    notes: list[NoteData] = field(default_factory=list)
    # When True, this scenario appears in the caseload panel's
    # "Fire scenario" menus (row right-click + selection action bar).
    # Batch scenarios can't be panel actions — the panel's batch-style
    # workflow is "filter the view → select rows → apply a single action",
    # so the editor disables this for batch scenarios. If NO scenario sets
    # it, the panel falls back to listing every non-batch scenario.
    panel_action: bool = False
    # Record-only support: when True the action fires NO channels (no note,
    # email, or text) — it just logs the bound success-path SUPPORT as done for
    # the student. Used to record a support delivered another way (and to safely
    # test the success-path logging without sending anything). `marks_step`
    # names the step id to record (in the student's course path); empty = record
    # steps whose `action` equals this scenario's name.
    record_only: bool = False
    marks_step: str = ""
    # Placeholder action (a plan not built yet): firing it — single, selection
    # or batch — sends / files / marks NOTHING; it loudly reports the students
    # it found, with this message ("a 3rd-attempt plan is needed").
    placeholder: str = ""
    # Single-action filtering: when non-empty, firing this action on a student
    # (or a hand-picked selection) GATES each student by these filter conditions
    # — students who don't match are reported + skipped, matching ones fire.
    # Same filter shape as BatchConfig.filters. Mutually exclusive with `batch`
    # (batch SELECTS students; fire_filters GATES the ones you're firing on).
    fire_filters: list[dict] = field(default_factory=list)
    # Branched action: conditional sub-actions. When non-empty, firing routes
    # each student to the first branch whose conditions match (see BranchConfig)
    # and fires that branch's content instead of the top-level email/text/notes.
    branches: list[BranchConfig] = field(default_factory=list)
    # Former names this action was renamed from (newest-first is fine; order
    # doesn't matter). Recorded automatically on rename so historical records
    # filed under an old name — note_log rows, and success-path step bindings —
    # still resolve to this action. Used by success-path completion backfill and
    # log-on-fire matching. See launcher `_save_yaml` rename handling.
    aliases: list[str] = field(default_factory=list)


@dataclass
class Group:
    """User-defined grouping of scenarios in the launcher UI. Groups
    have a display name + a color (hex string) that scenarios in
    the group adopt for their button background. Scenarios are
    referenced by name; ones not in any group render as "ungrouped"
    at the top of the launcher's scenario list.

    Stored in scenarios.yaml under a top-level `groups:` block parallel
    to `scenarios:`. Order matters — groups display top-to-bottom
    in the order they appear in the list.

    `short_name` is an optional abbreviated label shown on the group's tab when
    horizontal space is tight; empty means fall back to (an ellipsized) `name`."""
    name: str
    short_name: str = ""
    color: str = "#7a7a7a"
    scenarios: list[str] = field(default_factory=list)


def _note_from_dict(d: dict) -> NoteData:
    return NoteData(
        interaction_format=d.get("interaction_format", "Single Interaction"),
        interaction_type=d.get("interaction_type", ""),
        course_code="",  # supplied at runtime
        course_code_override=str(d.get("course_code_override", "") or "").strip(),
        subject=d.get("subject", ""),
        academic_activities=list(d.get("academic_activities", [])),
        body=d.get("body", ""),
        submit=bool(d.get("submit", True)),
        append_clipboard=bool(d.get("append_clipboard", False)),
        enter_additional_text=bool(d.get("enter_additional_text", False)),
        note_template=str(d.get("note_template", "") or "").strip(),
    )


def _email_from_dict(d: Optional[dict]) -> Optional[EmailConfig]:
    if not d:
        return None
    try:
        font_size = int(d.get("font_size", 0) or 0)
    except (TypeError, ValueError):
        font_size = 0
    return EmailConfig(
        subject=d.get("subject", ""),
        body_html_file=d.get("body_html_file", ""),
        to=d.get("to", ""),
        signature_file=d.get("signature_file", ""),
        inline_images=list(d.get("inline_images") or []),
        cc_pm=bool(d.get("cc_pm", True)),
        cc_aci=bool(d.get("cc_aci", False)),
        pick_template=bool(d.get("pick_template", False)),
        font_family=str(d.get("font_family", "") or ""),
        font_size=font_size,
        addon=str(d.get("addon", "") or "").strip(),
    )


def _text_from_dict(d: Optional[dict]) -> Optional[TextConfig]:
    if not d:
        return None

    def _hour(key: str, default: int) -> int:
        try:
            return int(d.get(key, default) or default)
        except (TypeError, ValueError):
            return default

    # Legacy: a single `target_hour` becomes the window START (end defaults 4 PM).
    legacy_start = _hour("target_hour", 10) if "target_hour" in d else 10
    return TextConfig(
        body=str(d.get("body", "") or ""),
        body_file=str(d.get("body_file", "") or ""),
        schedule=bool(d.get("schedule", True)),
        window_start_hour=_hour("window_start_hour", legacy_start),
        window_end_hour=_hour("window_end_hour", 16),
        inbox_label=str(d.get("inbox_label", "") or ""),
        commit=bool(d.get("commit", False)),
    )


def _branches_from_list(items) -> list["BranchConfig"]:
    out: list[BranchConfig] = []
    for d in (items or []):
        if not isinstance(d, dict):
            continue
        out.append(BranchConfig(
            title=str(d.get("title", "") or "").strip(),
            conditions=list(d.get("conditions") or []),
            email=_email_from_dict(d.get("email")),
            text=_text_from_dict(d.get("text")),
            notes=[_note_from_dict(n) for n in (d.get("notes") or [])],
            color=str(d.get("color", "") or "").strip(),
            completes_stages=[str(x).strip() for x in
                              (d.get("completes_stages") or []) if str(x).strip()],
        ))
    return out


# --- config objects → plain dicts (inverse of the *_from_dict family) ------
# Used by the scenario editor to hydrate its in-memory working copy of a
# branch/note/email/text before the user edits it.

def _email_to_dict(e: Optional[EmailConfig]) -> Optional[dict]:
    if e is None:
        return None
    return {
        "subject": e.subject, "body_html_file": e.body_html_file, "to": e.to,
        "signature_file": e.signature_file,
        "inline_images": list(e.inline_images or []),
        "cc_pm": e.cc_pm, "pick_template": e.pick_template,
        **({"cc_aci": True} if e.cc_aci else {}),
        "font_family": e.font_family, "font_size": e.font_size,
        **({"addon": e.addon} if e.addon else {}),
    }


def _text_to_dict(t: Optional[TextConfig]) -> Optional[dict]:
    if t is None:
        return None
    return {
        "body": t.body, "body_file": t.body_file, "schedule": True,
        "window_start_hour": t.window_start_hour,
        "window_end_hour": t.window_end_hour,
        "inbox_label": t.inbox_label, "commit": t.commit,
    }


def _note_to_dict(n: NoteData) -> dict:
    d = {
        "interaction_format": n.interaction_format,
        "interaction_type": n.interaction_type,
        "body": n.body,
        "academic_activities": list(n.academic_activities or []),
        "submit": n.submit,
        "append_clipboard": n.append_clipboard,
        "enter_additional_text": n.enter_additional_text,
    }
    if getattr(n, "course_code_override", ""):
        d["course_code_override"] = n.course_code_override
    if n.subject:
        d["subject"] = n.subject
    return d


def _branch_to_dict(bc: "BranchConfig") -> dict:
    """One BranchConfig -> the editor's in-memory branch dict."""
    return {
        "title": bc.title or "",
        "conditions": list(bc.conditions or []),
        "email": _email_to_dict(bc.email),
        "text": _text_to_dict(bc.text),
        "notes": [_note_to_dict(n) for n in (bc.notes or [])],
        "color": getattr(bc, "color", "") or "",
        "completes_stages": list(getattr(bc, "completes_stages", []) or []),
    }


def _batch_from_dict(d: Optional[dict]) -> Optional[BatchConfig]:
    if d is None:  # `batch:` key absent — not a batch scenario
        return None
    src = str(d.get("source", "") or "caseload").strip().lower()
    return BatchConfig(
        filters=list(d.get("filters") or []),
        preview=bool(d.get("preview", True)),
        source="cohort" if src == "cohort" else "caseload",
        courses=[str(c).strip().upper() for c in (d.get("courses") or [])
                 if str(c).strip()],
    )


def _groups_from_list(items: Optional[list]) -> list[Group]:
    """Parse the `groups:` block from notes.yaml. Drops entries
    without a name (the only required field). Color falls back to
    neutral gray for entries that don't specify one. Scenario
    references are NOT validated against the scenarios dict at
    load time — the launcher resolves them lazily so a typoed name
    or a since-deleted scenario doesn't crash startup."""
    if not items:
        return []
    out: list[Group] = []
    for d in items:
        if not isinstance(d, dict):
            continue
        name = str(d.get("name", "") or "").strip()
        if not name:
            continue
        out.append(Group(
            name=name,
            short_name=str(d.get("short_name", "") or "").strip(),
            color=(str(d.get("color", "") or "#7a7a7a").strip()
                   or "#7a7a7a"),
            scenarios=[
                str(s).strip()
                for s in (d.get("scenarios") or [])
                if s and str(s).strip()
            ],
        ))
    return out


def load_groups(path: Path = SCENARIOS_YAML) -> list[Group]:
    """Read `groups:` from scenarios.yaml. Returns an empty list if the
    file has no groups block (the launcher then shows every
    scenario as ungrouped). Failure to read / parse returns an
    empty list rather than raising — groups are a UI feature and
    shouldn't block startup."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    return _groups_from_list(raw.get("groups"))


# ----------------------------------------------------------------------
# Success paths — per-course checklists driving the "recommended action".
# Definitions are CONFIG (here, in scenarios.yaml under `success_paths:`);
# the per-student state lives in success_path.db. See src/success_path.py.
# ----------------------------------------------------------------------
@dataclass
class PathField:
    """A course-scoped data field the user enters by hand (and actions may
    set) — feeds success-path gate/skip conditions. Stored per student in
    ``success_path.field_values`` under ``name``."""
    name: str
    label: str = ""
    type: str = "text"        # text | date | checkbox | number


@dataclass
class PathStep:
    """One step on a course's success path (a checklist item).

    ``id`` is the stable key recorded in ``success_path.step_log``. ``action``
    optionally binds a scenario/action that fulfils the step. ``gate`` and
    ``skip_when`` are filter-predicate lists (same ``{column, op, value}``
    shape as ``BatchConfig.filters``), evaluated by the recommendation engine:
    an empty ``gate`` means 'previous step done' (linear default); an empty
    ``skip_when`` means 'never auto-skip' (the step is mandatory)."""
    id: str
    description: str = ""
    action: str = ""
    gate: list[dict] = field(default_factory=list)
    skip_when: list[dict] = field(default_factory=list)
    # Optional stage name: consecutive steps sharing one are BRANCHES of a
    # single situation (e.g. "Pre-A result" → six alternatives) and the
    # viewer shows them as one group with the branch that applies.
    stage: str = ""


@dataclass
class SuccessPath:
    """A course's success path: an ordered list of steps plus the data fields
    its conditions reference. One per course code."""
    course: str
    steps: list[PathStep] = field(default_factory=list)
    fields: list[PathField] = field(default_factory=list)
    # Adjustable thresholds for the course's prep segments / approval
    # suggestions (src/prep_segments rules), e.g. {formp_bar: 80}.
    params: dict = field(default_factory=dict)


def _path_field_from_dict(d) -> Optional[PathField]:
    if not isinstance(d, dict):
        return None
    name = str(d.get("name", "") or "").strip()
    if not name:
        return None
    return PathField(
        name=name,
        label=str(d.get("label", "") or name),
        type=(str(d.get("type", "text") or "text").strip() or "text"),
    )


def _path_step_from_dict(d) -> Optional[PathStep]:
    if not isinstance(d, dict):
        return None
    sid = str(d.get("id", "") or "").strip()
    if not sid:
        return None
    return PathStep(
        id=sid,
        description=str(d.get("description", "") or ""),
        action=str(d.get("action", "") or ""),
        gate=[g for g in (d.get("gate") or []) if isinstance(g, dict)],
        skip_when=[g for g in (d.get("skip_when") or []) if isinstance(g, dict)],
        stage=str(d.get("stage", "") or "").strip(),
    )


def load_success_paths(path: Path = SCENARIOS_YAML) -> dict[str, SuccessPath]:
    """Read ``success_paths:`` (a mapping course-code -> {fields, steps}) from
    scenarios.yaml, keyed by course. Empty / missing / parse-error -> {} — it's
    an optional feature block and must never block startup. Step + field order
    is preserved."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    sp = raw.get("success_paths") or {}
    if not isinstance(sp, dict):
        return {}
    out: dict[str, SuccessPath] = {}
    for course, cfg in sp.items():
        course = str(course or "").strip()
        if not course or not isinstance(cfg, dict):
            continue
        steps = [s for s in (_path_step_from_dict(x)
                             for x in (cfg.get("steps") or [])) if s]
        fields = [f for f in (_path_field_from_dict(x)
                              for x in (cfg.get("fields") or [])) if f]
        params = cfg.get("params") if isinstance(cfg.get("params"), dict) else {}
        out[course] = SuccessPath(course=course, steps=steps, fields=fields,
                                  params=dict(params))
    # The prep-segment rules read each course's params (thresholds), and a
    # gate / skip value may name one as {param} (e.g. 'today-{prea_nudge_
    # after_days}d') — filled in here from the course's rules.
    try:
        from src import prep_segments
        for c in prep_segments.COURSE_RULES:
            prep_segments.set_params(c, (out.get(c) or out.get(c.lower())
                                         or SuccessPath(course=c)).params)
        for c, p in out.items():
            rules = prep_segments.rules_for(c) or {}
            scal = {k: v for k, v in rules.items()
                    if isinstance(v, (int, float, str))}
            for st in p.steps:
                for pred in list(st.gate) + list(st.skip_when):
                    v = pred.get("value")
                    if isinstance(v, str) and "{" in v:
                        raw = v
                        for k, x in scal.items():
                            v = v.replace("{" + k + "}", str(x))
                        if v != raw:
                            pred["value"], pred["_raw"] = v, raw
    except Exception:
        pass
    return out


def _pred_out(pred: dict) -> dict:
    """A gate / skip predicate as saved: a value filled in from a {param}
    goes back to its {param} form."""
    if "_raw" not in pred:
        return dict(pred)
    out = {k: v for k, v in pred.items() if k != "_raw"}
    out["value"] = pred["_raw"]
    return out


def success_path_to_dict(p: SuccessPath) -> dict:
    """Serialize a SuccessPath's body for scenarios.yaml (the course code is
    the mapping key, so it isn't repeated inside the value)."""
    return {
        "fields": [
            {"name": f.name, "label": f.label, "type": f.type}
            for f in p.fields
        ],
        "steps": [
            {
                "id": s.id,
                "description": s.description,
                "action": s.action,
                "gate": [_pred_out(g) for g in s.gate],
                "skip_when": [_pred_out(g) for g in s.skip_when],
                **({"stage": s.stage} if s.stage else {}),
            }
            for s in p.steps
        ],
        **({"params": dict(p.params)} if p.params else {}),
    }


# ----------------------------------------------------------------------
# Note templates — reusable structured note bodies. A template is an ordered
# list of fill-in FIELDS (label + default + widget kind) the user tabs through
# at fire time; the result renders into the note body. `courses` +
# `interaction_type` drive the fire-time picker's auto-suggest (which templates
# float to the top for the student's course). Definitions are CONFIG, stored in
# scenarios.yaml under a top-level `note_templates:` list (parallel to `groups`
# / `success_paths`). See launcher's note-template editor + fire dialog.
# ----------------------------------------------------------------------
NOTE_FIELD_KINDS = ("text", "multiline", "dropdown", "date")


@dataclass
class NoteTemplateField:
    """One fill-in field of a NoteTemplate.

    Renders as ``Label: value`` — except a ``multiline`` field, which puts its
    label on its own line with the (possibly multi-line) value beneath. ``kind``
    drives the fire-time widget: ``text`` = single-line entry, ``multiline`` =
    text box, ``dropdown`` = editable combobox seeded with ``choices`` (still
    free-typeable), ``date`` = an editable combobox (``choices`` act as relative
    quick-picks like "1 week") plus a 📅 calendar button for a concrete date.
    ``default`` pre-fills the field (e.g. ``"N/A"``). ``var`` is a reserved hook
    for FUTURE auto-fill — the name of a student/caseload variable whose value
    seeds the field; unused for now, just persisted."""
    label: str
    default: str = ""
    kind: str = "text"          # one of NOTE_FIELD_KINDS
    choices: list[str] = field(default_factory=list)
    var: str = ""


@dataclass
class NoteTemplate:
    """A reusable structured note body. ``fields`` are filled at fire time and
    rendered into the note text. ``courses`` (course codes) and
    ``interaction_type`` (a free "what was done / discussed" tag) drive the
    picker's auto-suggest — an empty ``courses`` means the template applies to
    any course. ``note_type`` optionally presets the Salesforce interaction type
    (the note-form dropdown) and ``subject`` the note's Subject when the
    template is chosen."""
    name: str
    fields: list[NoteTemplateField] = field(default_factory=list)
    courses: list[str] = field(default_factory=list)
    interaction_type: str = ""
    note_type: str = ""
    subject: str = ""


def _note_field_from_dict(d) -> Optional[NoteTemplateField]:
    if not isinstance(d, dict):
        return None
    label = str(d.get("label", "") or "").strip()
    if not label:
        return None
    kind = str(d.get("kind", "text") or "text").strip().lower()
    if kind not in NOTE_FIELD_KINDS:
        kind = "text"
    return NoteTemplateField(
        label=label,
        default=str(d.get("default", "") or ""),
        kind=kind,
        choices=[str(c).strip() for c in (d.get("choices") or [])
                 if str(c).strip()],
        var=str(d.get("var", "") or "").strip(),
    )


def _note_template_from_dict(d) -> Optional[NoteTemplate]:
    if not isinstance(d, dict):
        return None
    name = str(d.get("name", "") or "").strip()
    if not name:
        return None
    fields = [f for f in (_note_field_from_dict(x)
                          for x in (d.get("fields") or [])) if f]
    return NoteTemplate(
        name=name,
        fields=fields,
        courses=[str(c).strip() for c in (d.get("courses") or [])
                 if str(c).strip()],
        interaction_type=str(d.get("interaction_type", "") or "").strip(),
        note_type=str(d.get("note_type", "") or "").strip(),
        subject=str(d.get("subject", "") or "").strip(),
    )


def _note_field_to_dict(f: NoteTemplateField) -> dict:
    """Serialize a field, omitting empty/default keys to keep the YAML tidy."""
    d: dict = {"label": f.label}
    if f.default:
        d["default"] = f.default
    if f.kind and f.kind != "text":
        d["kind"] = f.kind
    if f.choices:
        d["choices"] = list(f.choices)
    if f.var:
        d["var"] = f.var
    return d


def note_template_to_dict(t: NoteTemplate) -> dict:
    """Serialize a NoteTemplate for the scenarios.yaml `note_templates:` list."""
    d: dict = {"name": t.name}
    if t.courses:
        d["courses"] = list(t.courses)
    if t.interaction_type:
        d["interaction_type"] = t.interaction_type
    if t.note_type:
        d["note_type"] = t.note_type
    if t.subject:
        d["subject"] = t.subject
    d["fields"] = [_note_field_to_dict(f) for f in t.fields]
    return d


def load_note_templates(path: Path = SCENARIOS_YAML) -> list[NoteTemplate]:
    """Read the top-level ``note_templates:`` list from scenarios.yaml. Optional
    feature block — missing / empty / parse-error returns ``[]`` (never blocks
    startup). Templates without a name or with no valid fields are dropped;
    order is preserved."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    items = raw.get("note_templates")
    if not isinstance(items, list):
        return []
    return [t for t in (_note_template_from_dict(x) for x in items) if t]


# ----------------------------------------------------------------------
# Playlists — saved, ordered sets of batch actions the user loads into the
# Action Queue in one step (e.g. a "Welcome" playlist = the C769 + D502 + C964
# welcome batches). Stored in scenarios.yaml under a top-level `playlists:`
# block, parallel to `groups:`/`note_templates:`.
# ----------------------------------------------------------------------
@dataclass
class Playlist:
    """A named, ordered list of action names to load into the queue together.

    Actions are referenced by name (scenarios are unique by name). A name that
    no longer resolves to a queueable batch action is skipped at load time and
    reported — never silently dropped. Order is the order they enter the queue."""
    name: str
    actions: list[str] = field(default_factory=list)


def playlist_to_dict(p: Playlist) -> dict:
    """Serialize a Playlist for the scenarios.yaml `playlists:` list."""
    return {"name": p.name, "actions": list(p.actions)}


def _playlist_from_dict(d) -> Optional[Playlist]:
    if not isinstance(d, dict):
        return None
    name = str(d.get("name", "") or "").strip()
    if not name:
        return None
    raw = d.get("actions")
    actions = ([str(a).strip() for a in raw if str(a).strip()]
               if isinstance(raw, list) else [])
    return Playlist(name=name, actions=actions)


def load_playlists(path: Path = SCENARIOS_YAML) -> list[Playlist]:
    """Read the top-level ``playlists:`` list from scenarios.yaml. Optional
    feature block — missing / empty / parse-error returns ``[]`` (never blocks
    startup). Playlists without a name are dropped; order is preserved."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return []
    if not isinstance(raw, dict):
        return []
    items = raw.get("playlists")
    if not isinstance(items, list):
        return []
    return [p for p in (_playlist_from_dict(x) for x in items) if p]


def render_note_template(template: NoteTemplate, values: dict) -> str:
    """Render a filled template into note-body text.

    ``values`` maps field label -> the user's entered string; a label missing
    from ``values`` falls back to that field's ``default``. Each field becomes a
    ``Label: value`` line, except a ``multiline`` field, which puts its label on
    its own line with the value beneath. An empty value keeps the bare
    ``Label:`` so the form skeleton survives (matching how these session-note
    forms are filed)."""
    lines: list[str] = []
    for f in template.fields:
        val = values.get(f.label, f.default)
        val = "" if val is None else str(val)
        if f.kind == "multiline":
            lines.append(f"{f.label}:")
            if val:
                lines.append(val)
        else:
            lines.append(f"{f.label}: {val}".rstrip())
    return "\n".join(lines)


def parse_note_template_text(text: str) -> list[NoteTemplateField]:
    """Turn a pasted ``Label: default`` block into fields — the fast way to
    author a template (paste the cloud-team form and go). Each non-blank line
    splits on its FIRST colon: left = label, right (trimmed) = default (e.g.
    ``N/A``). A line with no colon becomes a label-only field. Blank lines are
    skipped. Widget kinds default to ``text``; upgrade to multiline/dropdown in
    the editor afterward."""
    out: list[NoteTemplateField] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        label, _sep, default = line.partition(":")
        label = label.strip()
        if not label:
            continue
        out.append(NoteTemplateField(label=label, default=default.strip()))
    return out


def _prompts_from_list(items: Optional[list]) -> list[Prompt]:
    if not items:
        return []
    out: list[Prompt] = []
    for d in items:
        if not isinstance(d, dict):
            continue
        var = str(d.get("var", "")).strip()
        if not var:
            continue
        out.append(Prompt(
            var=var,
            label=str(d.get("label", "") or var),
            multiline=bool(d.get("multiline", True)),
            prefill=str(d.get("prefill", "")),
        ))
    return out


@dataclass
class AddonSpec:
    """A course add-on (scenarios.yaml top-level ``addons:``): a program run
    once per student before an email that sets `addon:`. ``command`` is the
    argv ("{python}" = the app's Python); ``params`` are passed through to it
    (links, sizes — kept in the user's own scenarios.yaml, not the repo)."""
    name: str
    title: str = ""
    course: str = ""
    command: list = field(default_factory=list)
    params: dict = field(default_factory=dict)
    timeout: int = 180
    # Send-history key: add-ons sharing one see each other's sends as
    # `previous` (e.g. never repeat a practice problem across two C949
    # add-ons). Defaults to the add-on's own name.
    history: str = ""


def load_addons(path: Path = SCENARIOS_YAML) -> dict[str, AddonSpec]:
    """Read the top-level ``addons:`` mapping (name → spec). Missing / bad →
    {} (never blocks startup)."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    items = raw.get("addons") if isinstance(raw, dict) else None
    if not isinstance(items, dict):
        return {}
    out: dict[str, AddonSpec] = {}
    for name, d in items.items():
        if not isinstance(d, dict):
            continue
        cmd = d.get("command")
        if isinstance(cmd, str):
            cmd = [cmd]
        if not cmd:
            continue
        try:
            timeout = int(d.get("timeout") or 180)
        except (TypeError, ValueError):
            timeout = 180
        out[str(name)] = AddonSpec(
            name=str(name), title=str(d.get("title") or name),
            course=str(d.get("course") or "").strip().upper(),
            command=[str(x) for x in cmd],
            params=dict(d.get("params") or {}) if isinstance(d.get("params"), dict) else {},
            timeout=timeout,
            history=str(d.get("history") or name).strip())
    return out


def load_scenarios(path: Path = SCENARIOS_YAML) -> dict[str, ScenarioConfig]:
    """Load all scenarios from scenarios.yaml, keyed by name."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    sections = raw.get("scenarios", {})
    if not isinstance(sections, dict):
        raise ValueError(
            f"{path}: 'scenarios' must be a mapping of name -> config"
        )
    out: dict[str, ScenarioConfig] = {}
    for name, cfg in sections.items():
        notes = [_note_from_dict(n) for n in cfg.get("notes", [])]
        text = _text_from_dict(cfg.get("text"))
        # A scenario needs at least one channel. Notes are the usual one, but a
        # scenario can be email-only or text-only too — OR record-only (no
        # channel, just logs a success-path support).
        if (not notes and cfg.get("email") is None and text is None
                and not cfg.get("record_only") and not cfg.get("branches")
                and not cfg.get("placeholder")):
            raise ValueError(
                f"Scenario {name!r} has no notes, email, text, or branches "
                "defined")
        out[name] = ScenarioConfig(
            name=name,
            hotkey=cfg.get("hotkey", ""),
            close_tab_after=bool(cfg.get("close_tab_after", True)),
            find_first=bool(cfg.get("find_first", False)),
            email=_email_from_dict(cfg.get("email")),
            text=text,
            batch=_batch_from_dict(cfg.get("batch")),
            prompts=_prompts_from_list(cfg.get("prompts")),
            notes=notes,
            panel_action=bool(cfg.get("panel_action", False)),
            record_only=bool(cfg.get("record_only", False)),
            marks_step=str(cfg.get("marks_step", "") or "").strip(),
            placeholder=str(cfg.get("placeholder", "") or "").strip(),
            fire_filters=list(cfg.get("fire_filters") or []),
            branches=_branches_from_list(cfg.get("branches")),
            aliases=[str(a).strip() for a in (cfg.get("aliases") or [])
                     if str(a).strip()],
        )
    return out


def _substitute_vars(text: str, variables: Optional[dict]) -> str:
    """Plain-text `{{var}}` substitution for note bodies. No HTML
    escaping (note bodies go into Salesforce's editor as text).
    Unknown placeholders are left in place. Returns input unchanged
    if variables is None/empty."""
    if not variables or not text:
        return text
    import re
    pat = re.compile(r"\{\{\s*(\w+)\s*\}\}")
    def replace(m):
        name = m.group(1)
        if name in variables:
            return str(variables[name] or "")
        return m.group(0)
    return pat.sub(replace, text)


def run_scenario(
    target: Page,
    scenario: ScenarioConfig,
    course_code: str,
    clipboard: str = "",
    custom_bodies: Optional[dict[int, str]] = None,
    prompt_vars: Optional[dict[str, str]] = None,
    on_status: Optional[Callable[[str], None]] = None,
    api_save: Optional[Callable[["NoteData", int], bool]] = None,
) -> bool:
    """Fill (and optionally submit) every note in the scenario against
    the active student.

    - `api_save`, when given, is tried for each fully-built note BEFORE the
      on-page form. It returns True if it filed the note through Salesforce's
      note-save endpoint (so the form is skipped) or False to fall back to
      `fill_note`. The caller owns eligibility (Contact id, creds, opt-in
      setting, submit/EA gating) and any status logging.

    - `custom_bodies` maps note-index -> body text. When present, that
      body replaces the template's body for that note (the user
      supplied it via the 'Enter additional text' dialog at fire time).
    - `prompt_vars` is the dict of `{{var}}` substitutions from the
      scenario's `prompts:` block (collected on the main thread at
      fire time). Applied to note bodies AFTER any custom_bodies
      replacement so placeholders inside custom text get resolved too.
    - `clipboard` is appended after the body for any note that has
      append_clipboard=True.
    - The size cap (MAX_BODY_LINES / MAX_BODY_CHARS) applies whenever
      the body grew at fire time (custom dialog or clipboard append).
      Templates that go through unchanged are not capped, preserving
      pre-existing behavior.

    Returns True only if every note had submit=True."""
    all_submitted = True
    custom_bodies = custom_bodies or {}
    for i, template in enumerate(scenario.notes):
        base_body = custom_bodies.get(i, template.body)
        # Substitute prompt vars (e.g. {{summary}}) — applies whether
        # the body came from the template OR from custom_bodies.
        base_body = _substitute_vars(base_body, prompt_vars)
        # Per-note course-code override wins over the auto-detected
        # value when set. Falls back to the detected code otherwise.
        # Lets a single scenario file notes against multiple courses
        # by pinning each note to its own.
        per_note_code = template.course_code_override or course_code
        is_custom = i in custom_bodies
        # When the note has a custom body (the user edited it at fire time),
        # the clipboard was already folded into that text during review —
        # don't append it again here.
        will_append_clip = (
            template.append_clipboard and clipboard and not is_custom)
        if will_append_clip or is_custom:
            combined, trimmed = combine_with_clipboard(
                base_body, clipboard if will_append_clip else "",
            )
            if trimmed and on_status:
                on_status(
                    f"Note body trimmed (max {MAX_BODY_LINES} lines / "
                    f"{MAX_BODY_CHARS} chars)."
                )
            note = replace(template, course_code=per_note_code, body=combined,
                           subject=_substitute_vars(template.subject, prompt_vars))
        else:
            note = replace(template, course_code=per_note_code, body=base_body,
                           subject=_substitute_vars(template.subject, prompt_vars))
        # Prefer Salesforce's note-save endpoint when the caller offers it and
        # the note is eligible — this avoids the form's cold-start Academic-
        # Activity gate. On anything but a confirmed True, fall through to the
        # proven on-page form.
        filed_via_api = False
        if api_save is not None:
            try:
                filed_via_api = bool(api_save(note, i))
            except Exception:
                filed_via_api = False
        if not filed_via_api:
            fill_note(target, note)
        if not template.submit:
            all_submitted = False
            if on_status:
                on_status(
                    f"Note {i + 1} filled but NOT submitted — "
                    "'Submit when filled' is unchecked in the scenario "
                    "editor. Click Submit in Salesforce to save the "
                    "note, or check the box and re-fire."
                )
    if scenario.close_tab_after and all_submitted:
        close_workspace_tab(target)
    return all_submitted
